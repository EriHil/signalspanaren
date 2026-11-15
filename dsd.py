"""Digitalt tal via DSD-FME (DMR, P25, NXDN, D-STAR, YSF, dPMR, ProVoice/EDACS, M17).

DSD-FME körs som underprocess. Signalspanaren skickar FM-diskriminatorns råa utsignal (48 kHz, 16 bitar,
mono) över en lokal TCP-anslutning – samma gränssnitt som SDR++ använder – och får tillbaka det avkodade
talet som UDP-paket (8 kHz, 16 bitar; 640 byte = stereo med en tidslucka per kanal, 320 byte = mono).
Det DSD-FME skriver på konsolen tolkas till händelser (system, talgrupp, radio-ID, kryptering).

Krypterad trafik går inte att lyssna på; då syns bara metadata.
"""
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time

import numpy as np

log = logging.getLogger("signalspanaren")

AF = 48000
UT = 8000                    # DSD-FME:s talutgång
UPP = AF // UT

# (nyckel, namn i menyn, flaggor till dsd-fme, kanalbredd Hz)
SYSTEM = [
    ("auto", "Automatiskt (DMR, P25, YSF, D-STAR)", ["-fa"], 12500),
    ("dmr", "DMR", ["-fs"], 12500),
    ("p25", "P25 fas 1", ["-f1"], 12500),
    ("p25p2", "P25 fas 2", ["-f2"], 12500),
    ("nxdn96", "NXDN96 (12,5 kHz)", ["-fn"], 12500),
    ("nxdn48", "NXDN48 / IDAS (6,25 kHz)", ["-fi"], 6250),
    ("dstar", "D-STAR", ["-fd"], 10000),
    ("ysf", "YSF (Fusion)", ["-fy"], 12500),
    ("dpmr", "dPMR", ["-fm"], 6250),
    ("m17", "M17", ["-fz"], 12500),
    ("provoice", "ProVoice", ["-fp"], 12500),
    ("edacs", "EDACS / ProVoice", ["-fh"], 12500),
]
SYSTEM_NYCKLAR = [s[0] for s in SYSTEM]
SYSTEM_NAMN = [s[1] for s in SYSTEM]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_SYNK = re.compile(r"Sync:\s*([+-]?[A-Za-z0-9]+)")
_INGEN = re.compile(r"Sync:\s*no sync", re.I)
_CC = re.compile(r"Color Code=(\w+)")
_NAC = re.compile(r"NAC/CC:\s*([0-9A-Fa-f]+)")
_RAN = re.compile(r"\bRAN\s+(\d+)")
_SLOT = re.compile(r"SLOT\s+(\d)")
_TGT = re.compile(r"(?:TGT=|Group\s+|Dst/TG=|Target[:=]\s*)(\d+)")
_SRC = re.compile(r"(?:SRC=|Source\s+|Src=)(\d+)")
_ALG = re.compile(r"ALG ID:\s*0x([0-9A-Fa-f]+)")
_KRYPT = re.compile(r"\b(Encrypted|ENC\b|Privacy|Scrambler|AES|ARC4|RC4|DES)", re.I)


def hitta():
    """Sökväg till dsd-fme, eller None."""
    p = os.environ.get("SIGNALSPANAREN_DSD") or shutil.which("dsd-fme")
    if p:
        return p
    for d in ("/usr/local/bin", "/usr/bin", os.path.expanduser("~/.local/bin")):
        q = os.path.join(d, "dsd-fme")
        if os.access(q, os.X_OK):
            return q
    return None


def _stabil(lage, nyckel, varde, krav):
    """Sätter lage[nyckel] först när samma värde setts krav gånger i rad (första värdet gäller direkt)."""
    if nyckel not in lage:
        lage[nyckel] = varde
        return
    if varde == lage[nyckel]:
        lage.pop("_k_" + nyckel, None)
        return
    kand, n = lage.get("_k_" + nyckel, (None, 0))
    n = n + 1 if kand == varde else 1
    if n >= krav:
        lage[nyckel] = varde
        lage.pop("_k_" + nyckel, None)
    else:
        lage["_k_" + nyckel] = (varde, n)


def tolka_rad(rad, lage):
    """Uppdaterar lägesordlistan från en konsolrad. Returnerar True om något ändrades."""
    rad = _ANSI.sub("", rad).strip()
    if not rad:
        return False
    fore = {k: v for k, v in lage.items() if not k.startswith("_") and k != "t_synk"}
    if _INGEN.search(rad):
        lage["synk"] = False
    else:
        m = _SYNK.search(rad)
        if m:
            lage["synk"] = True
            lage["t_synk"] = time.time()
            _stabil(lage, "system", m.group(1).lstrip("+-"), 3)     # falsk synk på brus ger enstaka fel system
    for nyckel, rx in (("cc", _CC), ("nac", _NAC), ("ran", _RAN)):
        m = rx.search(rad)
        if m and m.group(1) != "XX":
            _stabil(lage, nyckel, m.group(1), 3)                    # bitfel ger enstaka felaktiga värden
    m = _SLOT.search(rad)
    if m:
        lage["slot"] = m.group(1)
    if "Group Call" in rad or "Group Voice" in rad:
        lage["typ"] = "gruppsamtal"
    elif "Private Call" in rad or "Unit to Unit" in rad or "Individual Call" in rad:
        lage["typ"] = "privatsamtal"
    m = _TGT.search(rad)
    if m and ("TGT=" in rad or "Group" in rad or "Dst/TG" in rad):
        lage["tgt"] = m.group(1)
    m = _SRC.search(rad)
    if m:
        lage["src"] = m.group(1)
    m = _ALG.search(rad)
    if m:                                   # P25: 0x80 = okrypterat
        lage["krypterat"] = m.group(1).upper() != "80"
        lage["alg"] = m.group(1).upper()
    elif _KRYPT.search(rad) and "ALG ID" not in rad and "Sync:" not in rad:
        lage["krypterat"] = True
    return {k: v for k, v in lage.items() if not k.startswith("_") and k != "t_synk"} != fore


def beskriv(lage):
    """Kort text för statusraden."""
    if not lage.get("system"):
        return "Söker digital signal …"
    d = [lage["system"]]
    if lage.get("cc") and lage["cc"] != "XX":
        d.append(f"CC {lage['cc']}")
    if lage.get("nac"):
        d.append(f"NAC {lage['nac']}")
    if lage.get("ran"):
        d.append(f"RAN {lage['ran']}")
    if lage.get("tgt"):
        d.append(f"TG {lage['tgt']}")
    if lage.get("src"):
        d.append(f"ID {lage['src']}")
    if lage.get("krypterat"):
        d.append("KRYPTERAT")
    if not lage.get("synk"):
        d.append("(ingen synk)")
    return " · ".join(d)


class DsdFme:
    """En dsd-fme-process med TCP in och UDP ut. feed() och read() anropas från DSP-tråden."""

    def __init__(self, system="auto", on_event=None):
        self.system = system if system in SYSTEM_NYCKLAR else "auto"
        self.on_event = on_event          # on_event(lage: dict) när system/samtal ändras
        self.lage = {}
        self.fel = None
        self.proc = None
        self._srv = self._udp = self._conn = None
        self._kor = False
        self._lock = threading.Lock()
        self._ut = np.zeros(0, np.float32)      # avkodat tal, 48 kHz
        self._sista = 0.0                       # sista 8 kHz-sampel (för interpolationen)
        self._sand = []                         # väntande diskriminatordata (bytes)
        self._sand_n = 0
        self._sand_ev = threading.Event()
        self._buffrar = False                   # jitterbuffert: vänta in lite tal innan uppspelning
        self._senaste_ev = None
        self._dc = 0.0
        self.paket = 0

    # ── start/stopp ──
    def start(self):
        exe = hitta()
        if not exe:
            self.fel = "DSD-FME är inte installerat (kommandot dsd-fme saknas)"
            return False
        try:
            self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind(("127.0.0.1", 0))
            self._srv.listen(1)
            self._srv.settimeout(8.0)
            self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp.bind(("127.0.0.1", 0))
            self._udp.settimeout(0.3)
            flaggor = next(s[2] for s in SYSTEM if s[0] == self.system)
            cmd = [exe] + flaggor + ["-i", f"tcp:127.0.0.1:{self._srv.getsockname()[1]}",
                                     "-o", f"udp:127.0.0.1:{self._udp.getsockname()[1]}"]
            # dsd-fme skriver samtalsraderna (TGT/SRC) på stdout, som buffras i block när den går till ett rör –
            # då kommer talgrupp och ID flera sekunder för sent. stdbuf ger radbuffring.
            stdbuf = shutil.which("stdbuf")
            if stdbuf:
                cmd = [stdbuf, "-oL", "-eL"] + cmd
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT, cwd=os.path.expanduser("~"))
        except OSError as ex:
            self.fel = f"DSD-FME kunde inte startas: {ex}"
            self.stop()
            return False
        self._kor = True
        log.info("DSD-FME startad (%s): %s", self.system, " ".join(cmd))
        for fn in (self._las_konsol, self._las_udp, self._skicka):
            threading.Thread(target=fn, daemon=True, name="dsd-" + fn.__name__).start()
        return True

    def stop(self):
        self._kor = False
        self._sand_ev.set()
        for s in (self._conn, self._srv, self._udp):
            try:
                if s is not None:
                    s.close()
            except OSError:
                pass
        self._conn = self._srv = self._udp = None
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            log.info("DSD-FME stoppad")

    @property
    def igang(self):
        return self._kor and self.proc is not None and self.proc.poll() is None

    # ── trådar ──
    def _skicka(self):
        try:
            conn, _ = self._srv.accept()
        except (OSError, AttributeError):
            if self._kor:
                self.fel = "DSD-FME anslöt inte"
                log.error(self.fel)
            return
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._conn = conn
        while self._kor:
            self._sand_ev.wait(0.5)
            self._sand_ev.clear()
            with self._lock:
                data, self._sand, self._sand_n = b"".join(self._sand), [], 0
            if not data:
                continue
            try:
                conn.sendall(data)
            except OSError:
                if self._kor:
                    self.fel = "Anslutningen till DSD-FME bröts"
                    log.error(self.fel)
                return

    def _las_konsol(self):
        p = self.proc
        try:
            for rad in p.stdout:
                if not self._kor:
                    break
                try:
                    if tolka_rad(rad.decode("utf-8", "replace"), self.lage):
                        self._handelse()
                except Exception:
                    log.exception("DSD-FME: kunde inte tolka konsolrad")
        except (OSError, ValueError):
            pass
        if self._kor and p.poll() is not None:
            self.fel = f"DSD-FME avslutades (kod {p.returncode})"
            log.error(self.fel)

    def _handelse(self):
        l = self.lage
        nyckel = (l.get("system"), l.get("tgt"), l.get("src"), l.get("krypterat"))
        if nyckel != self._senaste_ev and l.get("system"):
            self._senaste_ev = nyckel
            if self.on_event:
                try:
                    self.on_event(dict(l))
                except Exception:
                    log.exception("DSD-FME: händelsemottagaren gav fel")

    def _las_udp(self):
        u = self._udp
        while self._kor:
            try:
                d = u.recv(65536)
            except socket.timeout:
                continue
            except (OSError, AttributeError):
                return
            if len(d) < 4:
                continue
            a = np.frombuffer(d[:len(d) // 2 * 2], "<i2").astype(np.float32) / 32768.0
            if len(d) == 640 and len(a) % 2 == 0:            # stereo: tidslucka 1 och 2
                a = a[0::2] + a[1::2]
            # 8 → 48 kHz med linjär interpolation (talet är redan bandbegränsat till ~3,4 kHz)
            x = np.concatenate(([self._sista], a))
            self._sista = float(a[-1])
            t = np.arange(1, len(a) * UPP + 1, dtype=np.float32) / UPP
            y = np.interp(t, np.arange(len(x), dtype=np.float32), x).astype(np.float32)
            with self._lock:
                self.paket += 1
                if len(self._ut) > AF * 3:                    # ingen hämtar: släng det äldsta
                    self._ut = self._ut[-AF:]
                self._ut = np.concatenate((self._ut, y))

    # ── från DSP-tråden ──
    def feed(self, disk):
        """disk: FM-diskriminatorns utsignal i radianer per sampel (48 kHz)."""
        # Frekvensfel (fel inställd kanal, ppm-fel) ger en likspänning i diskriminatorn som förskjuter
        # symbolnivåerna. Digitalt tal är symmetriskt kring noll, så medelvärdet över ~0,5 s dras bort.
        m = float(np.mean(disk))
        k = min(1.0, len(disk) / (AF * 0.5))
        self._dc += (m - self._dc) * k
        disk = disk - self._dc
        pcm = (np.clip(disk * (9800.0 / 0.3927), -32767, 32767)).astype("<i2").tobytes()   # ±3 kHz ≈ ±9800
        with self._lock:
            if self._sand_n > AF * 2 * 2:                     # DSD hinner inte med: släng det äldsta
                self._sand, self._sand_n = [], 0
            self._sand.append(pcm)
            self._sand_n += len(pcm)
        self._sand_ev.set()

    def read(self, n):
        """n sampel avkodat tal (48 kHz, −1…1). Tystnad när inget finns."""
        with self._lock:
            har = len(self._ut)
            if har == 0:
                self._buffrar = True
                return np.zeros(n, np.float32)
            if self._buffrar and har < int(AF * 0.12):        # ca 120 ms jitterbuffert
                return np.zeros(n, np.float32)
            self._buffrar = False
            ut = self._ut[:n]
            self._ut = self._ut[n:]
        if len(ut) < n:
            ut = np.concatenate((ut, np.zeros(n - len(ut), np.float32)))
        return ut
