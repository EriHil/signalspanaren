"""TETRA-nedlänk: π/4-DQPSK-demodulator och avkodning av synkblocket (BSCH).

Demodulatorn tar kanalens IQ och ger bitar (18 000 symboler/s, 2 bitar per symbol) i det format som
osmo-tetras tetra-rx läser (en bit per byte). Synkblocket avkodas här i Python och ger nätets identitet
(MCC/MNC), färgkod och tidslucka – det sänds alltid okrypterat, även i krypterade nät.

Kedja: grov bärvågscentrering → RRC-filter (α 0,35) → differentiell detektering (y[n]·y*[n−T]) →
symboltakt (maximal koherens i fjärde potensen) → frekvensfel ur fjärde potensen → bitar.
Förlaga: cropinghigh/sdrpp-tetra-demodulator och osmo-tetra (burststruktur, scrambling, interleaving).
"""
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time

import numpy as np

log = logging.getLogger("signalspanaren")

SYMBOLTAKT = 18000
ALFA = 0.35

# Synkburstens träningssekvens (38 bitar) och normal träningssekvens 1 och 2 (22 bitar), EN 300 392-2 kap. 9.4.4.3
Y_BITS = np.array([1,1, 0,0, 0,0, 0,1, 1,0, 0,1, 1,1, 0,0, 1,1, 1,0, 1,0, 0,1, 1,1, 0,0, 0,0, 0,1, 1,0, 0,1, 1,1], np.int8)
N_BITS = np.array([1,1, 0,1, 0,0, 0,0, 1,1, 1,0, 1,0, 0,1, 1,1, 0,1, 0,0], np.int8)
P_BITS = np.array([0,1, 1,1, 1,0, 1,0, 0,1, 0,0, 0,0, 1,1, 0,1, 1,1, 1,0], np.int8)

SLOT_BITAR = 510             # en tidslucka
SB1_BITAR = 120              # synkblock 1 ligger precis före träningssekvensen i synkbursten

LANDER = {240: "Sverige", 242: "Norge", 238: "Danmark", 244: "Finland"}
NAT = {(240, 11): "SL (Storstockholms Lokaltrafik)"}


def rrc(sps, span=8, alfa=ALFA):
    """Root raised cosine, span symboler åt varje håll."""
    n = np.arange(-span * sps, span * sps + 1, dtype=np.float64) / sps
    h = np.empty_like(n)
    for i, t in enumerate(n):
        if abs(t) < 1e-9:
            h[i] = 1 - alfa + 4 * alfa / math.pi
        elif abs(abs(t) - 1 / (4 * alfa)) < 1e-9:
            h[i] = alfa / math.sqrt(2) * ((1 + 2 / math.pi) * math.sin(math.pi / (4 * alfa))
                                          + (1 - 2 / math.pi) * math.cos(math.pi / (4 * alfa)))
        else:
            h[i] = (math.sin(math.pi * t * (1 - alfa)) + 4 * alfa * t * math.cos(math.pi * t * (1 + alfa))) / \
                   (math.pi * t * (1 - (4 * alfa * t) ** 2))
    return (h / h.sum()).astype(np.float32)


class Demodulator:
    """Strömmande π/4-DQPSK-demodulator. fs måste vara en heltalsmultipel av 18 000 (minst 4 sampel/symbol).
    feed(x) tar komplex basbands-IQ med bärvågen i mitten och ger bitar (uint8, 0/1)."""

    BLOCK_SYMB = 900          # 50 ms per block
    TROG = 0.9                # glömskefaktor per block för takt- och frekvensskattningen

    def __init__(self, fs):
        self.sps = int(round(fs / SYMBOLTAKT))
        if abs(self.sps * SYMBOLTAKT - fs) > 1 or self.sps < 4:
            raise ValueError("samplingstakten måste vara n × 18 000 Hz, n ≥ 4")
        self.h = rrc(self.sps)
        self._rest = np.zeros(len(self.h) - 1, np.complex64)     # filtrets svans
        self._buf = np.zeros(0, np.complex64)                     # filtrerade sampel som väntar
        self._fas = 0                                             # symbolens läge i sampel (0…sps−1)
        self._fasf = 0.0
        self._m_takt = np.zeros(self.sps, np.complex128)         # tröga summor (τ ≈ 0,5 s) för takt …
        self._e_takt = np.zeros(self.sps, np.float64)
        self._m_frek = 0j                                         # … och frekvensfel
        self.frekvensfel = 0.0     # Hz
        self.kvalitet = 0.0        # 0…1: koherens i fjärde potensen (≈1 = ren konstellation)
        self.konstellation = np.zeros(0, np.complex64)

    def feed(self, x):
        x = np.asarray(x, np.complex64)
        y = np.convolve(np.concatenate((self._rest, x)), self.h, "valid").astype(np.complex64)
        self._rest = np.concatenate((self._rest, x))[-(len(self.h) - 1):]
        self._buf = np.concatenate((self._buf, y))
        sps, B = self.sps, self.BLOCK_SYMB
        ut = []
        behov = (B + 2) * sps + sps
        while len(self._buf) >= behov:
            seg = self._buf[:behov]
            d = seg[sps:] * np.conj(seg[:-sps])                   # differentiell detektering, alla lägen
            d4 = d[:(B + 1) * sps].reshape(B + 1, sps) ** 4
            m = d4.sum(axis=0)                                    # koherens per symbolläge
            eff = (np.abs(d[:(B + 1) * sps].reshape(B + 1, sps)) ** 4).sum(axis=0) + 1e-30
            # Vid svag signal är 50 ms för lite: enstaka block ger fel takt och ±2 kHz fel frekvens.
            # Summorna glöms därför långsamt (0,9 per block ≈ 0,5 s), stark signal påverkas inte.
            self._m_takt = self.TROG * self._m_takt + m
            self._e_takt = self.TROG * self._e_takt + eff
            koh = np.abs(self._m_takt) / self._e_takt
            basta = int(np.argmax(koh))
            # följ takten mjukt: högst ett sampel per block, kortaste vägen runt
            fel = ((basta - self._fas + sps // 2) % sps) - sps // 2
            self._fas = (self._fas + int(np.sign(fel))) % sps if koh[basta] > 0.15 else self._fas
            k = self._fas
            sym = d[k::sps][:B]
            m4 = (sym ** 4).sum()
            self.kvalitet = float(np.abs(m4) / ((np.abs(sym) ** 4).sum() + 1e-30))
            self._m_frek = self.TROG * self._m_frek + m4 / ((np.abs(sym) ** 4).sum() + 1e-30)
            theta = np.angle(-self._m_frek) / 4.0                 # fasvridning per symbol av frekvensfelet
            self.frekvensfel = float(theta * SYMBOLTAKT / (2 * math.pi))
            sym = sym * np.exp(-1j * theta)
            self.konstellation = sym[:256] / (np.abs(sym).mean() + 1e-30)
            b = np.empty(2 * len(sym), np.uint8)
            b[0::2] = sym.imag < 0                                # tecknet: 1 = negativ fasändring
            b[1::2] = sym.real < 0                                # storleken: 1 = ±3π/4
            ut.append(b)
            # gå fram exakt B symboler; taktjusteringen ovan flyttar läget inom symbolen utan att tappa någon
            self._buf = self._buf[B * sps:]
        return np.concatenate(ut) if ut else np.zeros(0, np.uint8)


def skatta_barvag(z, fs, max_hz=90000.0, steg=6000.0, langs=0.45):
    """Grov bärvågsoffset för en TETRA-kanal, med träningssekvenserna som facit.

    Behövs när bärvågen inte hamnar i mitten av kanalen (frekvenstonen i dongeln kan ligga tiotals
    kHz fel, och en IQ-fil kan vara inspelad med fel mittfrekvens). RRC-filtret släpper bara igenom
    ±12 kHz, så en bärvåg 50 kHz fel demoduleras annars med 30–40 dB dämpning: synkbursten (som har
    Viterbi och CRC) går fortfarande igenom, men vanliga burstar blir skräp.

    Konstellationskvaliteten räcker inte som mått – en inspelning kan innehålla spegelbilder av
    samma signal – så varje kandidat poängsätts med antalet träningssekvenser (Y/N/P) i bästa
    bitläge. z är kanal-IQ vid fs (multipel av 18 000). Ger (offset_Hz, poäng, kvalitet 0…1)."""
    sps = int(round(fs / SYMBOLTAKT))
    n_behov = (Demodulator.BLOCK_SYMB + 3) * sps
    if len(z) > int(fs * langs):
        z = z[-int(fs * langs):]
    if len(z) < n_behov:
        return 0.0, 0, 0.0
    z = np.asarray(z, np.complex64)
    t = np.arange(len(z), dtype=np.float32)

    def prov(off):
        y = z if off == 0.0 else (z * np.exp(-2j * np.pi * off * t / fs)).astype(np.complex64)
        d = Demodulator(fs)
        b = d.feed(y)
        if not len(b):
            return 0, 0.0
        return max(synkpoang(rotera_bitar(b, r)) for r in range(4)), d.kvalitet

    grov = np.arange(-max_hz, max_hz + 1e-6, steg)
    ut = [prov(float(o)) for o in grov]
    po = np.array([u[0] for u in ut])
    i = int(np.argmax(po))
    if po[i] <= 0:
        return 0.0, 0, 0.0
    fin = np.arange(grov[i] - steg, grov[i] + steg + 1e-6, steg / 4.0)
    ut2 = [prov(float(o)) for o in fin]
    po2 = np.array([u[0] for u in ut2])
    j = int(np.argmax(po2))
    return float(fin[j]), int(po2[j]), float(ut2[j][1])


# ── synkblocket (BSCH) ──
def _scrambling(init, n):
    """TETRA:s scramblingsekvens (EN 300 392-2 kap. 8.2.5), som i osmo-tetra."""
    lfsr = init & 0xFFFFFFFF
    ut = np.empty(n, np.uint8)
    tappar = (32, 26, 23, 22, 16, 12, 11, 10, 8, 7, 5, 4, 2, 1)
    for i in range(n):
        bit = 0
        for t in tappar:
            bit ^= (lfsr >> (32 - t)) & 1
        lfsr = (lfsr >> 1) | (bit << 31)
        ut[i] = bit
    return ut


_SCR_SB1 = _scrambling(3, SB1_BITAR)
_G = ((1, 1, 0, 0, 1), (1, 0, 1, 1, 1), (1, 1, 1, 0, 1), (1, 1, 0, 1, 1))     # G1…G4 (1, D, D², D³, D⁴)


def _viterbi(mjuk, n):
    """Moderkod 1/4, K=5. mjuk: n×4 med 0/1 eller −1 för punkterad bit. Ger n avkodade bitar."""
    INF = 10 ** 9
    met = [0] + [INF] * 15
    vag = []
    ut_tab = [[None, None] for _ in range(16)]
    for st in range(16):
        reg = [(st >> 3) & 1, (st >> 2) & 1, (st >> 1) & 1, st & 1]     # D, D², D³, D⁴
        for b in (0, 1):
            x = [b] + reg
            ut_tab[st][b] = ([sum(g[i] & x[i] for i in range(5)) & 1 for g in _G], ((b << 3) | (st >> 1)))
    for k in range(n):
        ny = [INF] * 16
        bak = [0] * 16
        r = mjuk[k]
        for st in range(16):
            if met[st] >= INF:
                continue
            for b in (0, 1):
                o, ns = ut_tab[st][b]
                c = met[st] + sum(1 for i in range(4) if r[i] >= 0 and r[i] != o[i])
                if c < ny[ns]:
                    ny[ns] = c
                    bak[ns] = (st, b)
        met = ny
        vag.append(bak)
    st = 0 if met[0] < INF else int(np.argmin(met))      # svansbitarna för tillbaka koden till läge 0
    bitar = []
    for k in range(n - 1, -1, -1):
        st, b = vag[k][st]
        bitar.append(b)
    return np.array(bitar[::-1], np.uint8), met[0]


def _crc16(bitar):
    crc = 0xFFFF
    for b in bitar:
        crc ^= (int(b) & 1) << 15
        crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _tal(bitar):
    v = 0
    for b in bitar:
        v = (v << 1) | int(b)
    return v


def avkoda_sb1(typ5):
    """120 bitar ur synkburstens block 1 → ordlista med nätets identitet, eller None om CRC inte stämmer."""
    typ4 = np.asarray(typ5, np.uint8)[:SB1_BITAR] ^ _SCR_SB1
    typ3 = np.empty(SB1_BITAR, np.uint8)
    for i in range(1, SB1_BITAR + 1):                    # blockavflätning K=120, a=11
        typ3[i - 1] = typ4[(11 * i) % SB1_BITAR]
    mor = -np.ones(320, np.int8)                         # avpunktering 2/3: bit 1, 2 och 5 av varje 8
    P = (0, 1, 2, 5)
    for j in range(1, SB1_BITAR + 1):
        k = 8 * ((j - 1) // 3) + P[j - 3 * ((j - 1) // 3)]
        mor[k - 1] = typ3[j - 1]
    typ2, _ = _viterbi(mor.reshape(80, 4).tolist(), 80)
    if _crc16(typ2[:76]) != 0x1D0F:
        return None
    b = typ2
    mcc, mnc = _tal(b[31:41]), _tal(b[41:55])
    return {"mcc": mcc, "mnc": mnc, "fargkod": _tal(b[4:10]), "tn": _tal(b[10:12]) + 1, "fn": _tal(b[12:17]),
            "mn": _tal(b[17:23]), "nat": NAT.get((mcc, mnc)) or LANDER.get(mcc, "")}


def hitta_synk(bitar, max_fel=3):
    """Lägen i bitströmmen där synkburstens träningssekvens börjar."""
    b = np.asarray(bitar, np.int8) * 2 - 1
    if len(b) < len(Y_BITS):
        return np.zeros(0, int)
    k = np.correlate(b, (Y_BITS * 2 - 1).astype(np.int8), "valid")
    return np.nonzero(k >= len(Y_BITS) - 2 * max_fel)[0]


def rotera_bitar(bitar, r):
    """Roterar differentialkonstellationen 90°·r. Demodulatorn kan inte skilja dessa fyra lägen
    (fjärde potensen gör det), så r måste väljas med träningssekvenserna som facit."""
    if r % 4 == 0:
        return bitar
    b = np.asarray(bitar, np.uint8).reshape(-1, 2)
    if r % 4 == 1:
        return np.stack((b[:, 1], 1 - b[:, 0]), axis=1).ravel()
    if r % 4 == 2:
        return 1 - np.asarray(bitar, np.uint8)
    return np.stack((1 - b[:, 1], b[:, 0]), axis=1).ravel()


def synkpoang(bitar):
    """Vägt antal träningssekvenser i bitströmmen – mått på om bitläget är rätt. Y väger tyngst:
    N- och P-sekvenserna (22 bitar) kan råka stämma även i ett felaktigt bitläge."""
    bb = np.asarray(bitar, np.int8) * 2 - 1
    s = 0
    for seq, vikt in ((Y_BITS, 4), (N_BITS, 1), (P_BITS, 1)):
        if len(bb) < len(seq):
            continue
        k = np.correlate(bb, (seq * 2 - 1).astype(np.int8), "valid")
        s += vikt * int((k >= len(seq) - 4).sum())
    return s


class Synkavkodare:
    """Samlar bitar från demodulatorn och avkodar varje synkblock som dyker upp."""

    def __init__(self):
        self._b = np.zeros(0, np.uint8)
        self.senaste = None
        self.antal_ok = 0
        self.antal_fel = 0
        self.traning = 0          # antal normala bursts (träningssekvens 1/2) sedan start

    def feed(self, bitar):
        self._b = np.concatenate((self._b, bitar))
        ut = []
        if len(self._b) < 4 * SLOT_BITAR:
            return ut
        sok = self._b[:-SLOT_BITAR]
        for p in hitta_synk(sok):
            if p < SB1_BITAR:
                continue
            r = avkoda_sb1(self._b[p - SB1_BITAR:p])
            if r:
                self.antal_ok += 1
                self.senaste = r
                ut.append(r)
            else:
                self.antal_fel += 1
        bb = sok.astype(np.int8) * 2 - 1
        for seq in (N_BITS, P_BITS):
            self.traning += int((np.correlate(bb, (seq * 2 - 1).astype(np.int8), "valid") >= 20).sum())
        self._b = self._b[len(sok) - (SB1_BITAR + len(Y_BITS)):]
        return ut


def beskriv(r):
    if not r:
        return "Ingen TETRA-synk"
    namn = f" – {r['nat']}" if r.get("nat") else ""
    return f"TETRA MCC {r['mcc']} MNC {r['mnc']}{namn} · färgkod {r['fargkod']}"


class Omsamplare:
    """Strömmande rationell omsampling (upp/ner) med polyfasfilter – t.ex. 384 kHz → 144 kHz (3/8)."""

    def __init__(self, upp, ner, fs_in, band=14000.0, tappar_per_fas=24):
        from scipy.signal import firwin
        self.upp, self.ner = upp, ner
        h = firwin(upp * tappar_per_fas, band, fs=fs_in * upp) * upp
        self.hp = [h[p::upp].astype(np.float32) for p in range(upp)]
        self.L = tappar_per_fas
        self._svans = np.zeros(self.L - 1, np.complex64)
        self._n0 = 0                     # antal insampel hittills
        self._m = 0                      # nästa utsampel

    def feed(self, x):
        x = np.asarray(x, np.complex64)
        buf = np.concatenate((self._svans, x))
        n1 = self._n0 + len(x)
        m1 = -(-n1 * self.upp // self.ner)            # första utsampel som hör till nästa block
        m = np.arange(self._m, m1)
        ut = np.empty(len(m), np.complex64)
        u = m * self.ner
        n, fas = u // self.upp - self._n0, u % self.upp
        for p in range(self.upp):
            sel = fas == p
            if sel.any():
                c = np.convolve(buf, self.hp[p], "valid")      # c[i] hör till insampel i i blocket
                ut[sel] = c[n[sel]]
        self._svans = buf[-(self.L - 1):]
        self._n0, self._m = n1, m1
        return ut


BYGG = os.path.expanduser("~/.cache/signalspanaren-bygg/osmo-tetra")


def _hitta(namn, env, extra):
    for k in [os.environ.get(env), shutil.which(namn), os.path.join(BYGG, extra, namn),
              os.path.expanduser("~/.local/bin/" + namn), "/usr/local/bin/" + namn]:
        if k and os.access(k, os.X_OK):
            return k
    return None


def hitta_tetra_rx():
    """Sökväg till osmo-tetras tetra-rx, eller None."""
    return _hitta("tetra-rx", "SIGNALSPANAREN_TETRA_RX", "src")


def hitta_kodek():
    """(cdecoder, sdecoder) ur ETSI:s referenskodek, eller None om någon saknas."""
    c = _hitta("cdecoder", "SIGNALSPANAREN_TETRA_CDECODER", "codec/c-code")
    d = _hitta("sdecoder", "SIGNALSPANAREN_TETRA_SDECODER", "codec/c-code")
    return (c, d) if c and d else None


_SYSINFO = re.compile(r"BNCH SYSINFO \(DL (\d+) Hz, UL (\d+) Hz\)")
_ANV = re.compile(r"ACCESS-ASSIGN PDU: DL_USAGE: (\w+)")
_TID = re.compile(r"TMV-UNITDATA\.ind (\d+)/(\d+)/(\d)/")
_RES = re.compile(r"RESOURCE Encr=(\d)")
_TRAFIKFIL = re.compile(r"traffic_(\d+)_(\d+)\.out$")
RAM = 690 * 2                  # en trafikram från tetra-rx (690 ord) = två talramar à 30 ms
AF = 48000


class Mottagare:
    """Hela TETRA-kedjan för en kanal: omsampling → demodulator → synkavkodning → tetra-rx → talkodek.
    feed(y) anropas från DSP-tråden med kanalens IQ; read(n) ger avkodat tal; status() är för gränssnittet."""

    FS = 144000                # 8 sampel per symbol

    def __init__(self, fs_in, on_event=None):
        g = math.gcd(int(fs_in), self.FS)
        # Bredden måste rymma hela kanalen även när bärvågen ligger tiotals kHz fel: annars kan
        # bärvågsskattningen aldrig hitta den (RRC-filtret tar sedan hand om grannkanalerna).
        self.oms = Omsamplare(self.FS // g, int(fs_in) // g, fs_in, band=62000.0, tappar_per_fas=192)
        self.demod = Demodulator(self.FS)
        self.synk = Synkavkodare()
        self.on_event = on_event
        self.lage = {}
        self._senaste_nyckel = None
        self._trafik_t = [0.0] * 4       # senaste trafik per tidslucka (nedlänk)
        self._trafik_sist = [0.0] * 4
        self._trafik_n = [0] * 4
        self._tn = 0
        self.proc = None
        self._kor = True
        self._lock = threading.Lock()
        self._ko = []
        self._ev = threading.Event()
        self._ut = np.zeros(0, np.float32)
        self._sista = 0.0
        self._buffrar = True
        self.talramar = 0
        self.ljud_s = 0.0
        self.bfi_tot = 0
        self.bfi_fel = 0
        self.aach_n = 0
        self.aach_trafik = 0
        self._res_logg_tid = 0.0
        self._bitfil = None
        self._barvag = 0.0           # korrigerad bärvågsförskjutning (Hz)
        self._barvag_ph = 0.0
        self._barvag_prov = np.zeros(0, np.complex64)
        self._barvag_prov_n = 0
        self._barvag_trad = None
        self._barvag_sist = 0.0
        self._barvag_forsok = 0
        self._rot = 0                # 90°-rotation av differentialkonstellationen (0…3)
        self._rot_prov = np.zeros(0, np.uint8)
        self._rot_tid = 0.0
        self._rot_poang = 0
        bp = os.environ.get("SIGNALSPANAREN_TETRA_BITS")
        if bp:
            try:
                self._bitfil = open(bp, "wb")
                log.info("tetra-bitdump: %s", bp)
            except OSError as ex:
                log.warning("kunde inte öppna tetra-bitdump %s: %s", bp, ex)
        self.kodek = hitta_kodek()
        self._dump = tempfile.mkdtemp(prefix="signalspanaren-tetra-")
        exe = hitta_tetra_rx()
        if exe:
            try:
                stdbuf = shutil.which("stdbuf")
                cmd = ([stdbuf, "-oL", "-eL"] if stdbuf else []) + [exe, "-d", self._dump, "/dev/stdin"]
                self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.STDOUT, cwd=self._dump)
                for fn in (self._skriv, self._las, self._tal):
                    threading.Thread(target=fn, daemon=True, name="tetra-" + fn.__name__).start()
                log.info("tetra-rx startad: %s (talkodek: %s)", exe, "ja" if self.kodek else "saknas")
            except OSError as ex:
                log.error("tetra-rx kunde inte startas: %s", ex)
                self.proc = None

    def stop(self):
        self._kor = False
        self._ev.set()
        if self._bitfil is not None:
            try:
                self._bitfil.close()
            except OSError:
                pass
            self._bitfil = None
        p, self.proc = self.proc, None
        if p is not None:
            for steg in (lambda: p.stdin.close(), p.terminate, lambda: p.wait(timeout=2)):
                try:
                    steg()
                except Exception:
                    pass
            if p.poll() is None:
                p.kill()
            log.info("tetra-rx stoppad")
        shutil.rmtree(self._dump, ignore_errors=True)

    # ── trådar ──
    def _skriv(self):
        p = self.proc
        while self._kor and p is not None and p.poll() is None:
            self._ev.wait(0.5)
            self._ev.clear()
            with self._lock:
                data, self._ko = b"".join(self._ko), []
            if data:
                try:
                    p.stdin.write(data)
                    p.stdin.flush()
                except (OSError, ValueError):
                    return

    def _las(self):
        p = self.proc
        try:
            for rad in p.stdout:
                if not self._kor:
                    break
                rad = rad.decode("utf-8", "replace")
                m = _TID.search(rad)
                if m:
                    self._tn = int(m.group(3))
                m = _SYSINFO.search(rad)
                if m:
                    self.lage["huvud_dl"] = int(m.group(1))
                    self.lage["huvud_ul"] = int(m.group(2))
                m = _ANV.search(rad)
                if m:
                    self.aach_n += 1
                    if m.group(1) == "Traffic":
                        self.aach_trafik += 1
                        if 1 <= self._tn <= 4:
                            # AACH saknar kontrollsumma: brus ger enstaka falska "Traffic". Kräv flera i rad.
                            nu = time.monotonic()
                            self._trafik_n[self._tn - 1] = self._trafik_n[self._tn - 1] + 1 \
                                if nu - self._trafik_sist[self._tn - 1] < 0.5 else 1
                            self._trafik_sist[self._tn - 1] = nu
                            if self._trafik_n[self._tn - 1] >= 4:
                                self._trafik_t[self._tn - 1] = nu
                m = _RES.search(rad)
                if m:
                    self.lage["samtalskrypto"] = int(m.group(1))
                    nu = time.monotonic()
                    if nu - self._res_logg_tid > 2.0:
                        self._res_logg_tid = nu
                        log.info("TETRA RESOURCE: %s", rad.strip()[:300])
                if "Air encryption: 1" in rad:
                    self.lage["luftkryptering"] = True
                elif "Air encryption: 0" in rad:
                    self.lage["luftkryptering"] = False
        except (OSError, ValueError):
            pass

    def _tal(self):
        """Läser nya trafikramar ur tetra-rx dumpfiler och kör dem genom ETSI-kodeken (kanal- och talavkodare)."""
        if not self.kodek:
            return
        cdec, sdec = self.kodek
        last = {}
        n = 0
        while self._kor:
            time.sleep(0.12)
            try:
                filer = [f for f in os.listdir(self._dump) if _TRAFIKFIL.search(f)]
            except OSError:
                return
            for f in filer:
                sokvag = os.path.join(self._dump, f)
                try:
                    storlek = os.path.getsize(sokvag) // RAM * RAM
                    if storlek <= last.get(f, 0):
                        continue
                    with open(sokvag, "rb") as fh:
                        fh.seek(last.get(f, 0))
                        data = fh.read(storlek - last.get(f, 0))
                    last[f] = storlek
                    n += 1
                    a, b, c = (os.path.join(self._dump, f"t{n}.{x}") for x in ("in", "mid", "raw"))
                    with open(a, "wb") as fh:
                        fh.write(data)
                    subprocess.run([cdec, a, b], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                    subprocess.run([sdec, b, c], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
                    pcm = np.fromfile(c, "<i2").astype(np.float32) / 32768.0
                    mid = np.fromfile(b, "<i2")
                    if len(mid) >= 138:
                        bfi = mid[0::138]
                        self.bfi_tot += len(bfi)
                        self.bfi_fel += int(np.count_nonzero(bfi))
                        self.ljud_s += 0.03 * int(np.count_nonzero(bfi == 0))
                    for x in (a, b, c):
                        try:
                            os.remove(x)
                        except OSError:
                            pass
                except (OSError, subprocess.SubprocessError):
                    continue
                if not len(pcm):
                    continue
                self.talramar += len(data) // RAM
                x = np.concatenate(([self._sista], pcm))
                self._sista = float(pcm[-1])
                t = np.arange(1, len(pcm) * 6 + 1, dtype=np.float32) / 6            # 8 → 48 kHz
                y = np.interp(t, np.arange(len(x), dtype=np.float32), x).astype(np.float32)
                with self._lock:
                    if len(self._ut) > AF * 4:
                        self._ut = self._ut[-AF:]
                    self._ut = np.concatenate((self._ut, y))

    # ── från DSP-tråden ──
    def _starta_barvag(self):
        """Startar en bakgrundsskattning av bärvågens läge när det finns nog med sampel."""
        if self._barvag_trad is not None or self._barvag_forsok >= 6:
            return
        if self._barvag_prov_n < int(self.FS * 2.5):     # tunern svänger in första sekunderna
            return
        if len(self._barvag_prov) < int(self.FS * 0.45):
            return
        nu = time.monotonic()
        if self._barvag_sist and nu - self._barvag_sist < 8.0:
            return
        if self._barvag_sist and self.demod.kvalitet > 0.45 and self._rot_poang >= 4:
            return                      # bra mottagning: ingen anledning att leta
        self._barvag_sist, self._barvag_forsok = nu, self._barvag_forsok + 1
        self._barvag_trad = threading.Thread(target=self._hitta_barvag,
                                             args=(self._barvag_prov.copy(),),
                                             daemon=True, name="tetra-barvag")
        self._barvag_trad.start()

    def _hitta_barvag(self, z):
        try:
            off, poang, k = skatta_barvag(z, self.FS)
        except Exception as ex:                              # aldrig fälla DSP-tråden
            log.warning("bärvågsskattning misslyckades: %s", ex)
            off, poang, k = 0.0, 0, 0.0
        self._barvag_trad = None
        if abs(off) >= 500 and poang >= 8:
            self._barvag, self._barvag_ph = off, 0.0
            log.info("TETRA bärvåg: tar bort %+.0f Hz (%d träningar, kvalitet %.0f%%)", off, poang, k * 100)
            if self.on_event:
                self.on_event(self.status())
        else:
            log.info("TETRA bärvåg: ligger rätt (fel %+.0f Hz, %d träningar, kvalitet %.0f%%)", off, poang, k * 100)

    def _rot_till(self, bitar):
        """Väljer bitläge med träningssekvenserna som facit och ger bitarna i det läget."""
        if not len(bitar):
            return bitar
        self._rot_prov = np.concatenate((self._rot_prov, bitar))[-36000:]
        nu = time.monotonic()
        if len(self._rot_prov) >= 18000 and nu - self._rot_tid > 3.0:
            self._rot_tid = nu
            self._valj_rot()
        return rotera_bitar(bitar, self._rot)

    def _valj_rot(self):
        b = self._rot_prov
        poang = [synkpoang(rotera_bitar(b, r)) for r in range(4)]
        basta = int(np.argmax(poang))
        self._rot_poang = poang[basta]
        if basta != self._rot and poang[basta] >= 6 and poang[basta] > 2 * poang[self._rot] + 2:
            log.info("TETRA bitläge: rotation %d → %d (%s)", self._rot, basta, poang)
            self._rot = basta
            self._rot_prov = np.zeros(0, np.uint8)

    def feed(self, y):
        z = self.oms.feed(y)
        if len(z):
            self._barvag_prov = np.concatenate((self._barvag_prov, z))[-int(self.FS * 0.5):]
            self._barvag_prov_n += len(z)
            self._starta_barvag()
            if self._barvag:
                m = np.arange(len(z), dtype=np.float32)
                z = (z * np.exp(-1j * (self._barvag_ph + 2 * np.pi * self._barvag * m / self.FS))).astype(np.complex64)
                self._barvag_ph = (self._barvag_ph + 2 * np.pi * self._barvag * len(z) / self.FS) % (2 * np.pi)
        bitar = self._rot_till(self.demod.feed(z))
        if len(bitar):
            if self._bitfil is not None:
                try:
                    self._bitfil.write(bitar.astype(np.uint8, copy=False).tobytes())
                    self._bitfil.flush()
                except (OSError, ValueError):
                    self._bitfil = None
            for r in self.synk.feed(bitar):
                self.lage.update(r)
            if self.proc is not None:
                with self._lock:
                    if sum(len(b) for b in self._ko) < 2_000_000:
                        self._ko.append(bitar.tobytes())
                self._ev.set()
        l = self.lage
        nyckel = (l.get("mcc"), l.get("mnc"), l.get("fargkod"), l.get("huvud_dl"))
        if nyckel != self._senaste_nyckel and l.get("mcc") is not None:
            self._senaste_nyckel = nyckel
            if self.on_event:
                self.on_event(self.status())

    def read(self, n):
        """n sampel avkodat tal (48 kHz). Tystnad när inget finns."""
        with self._lock:
            har = len(self._ut)
            if har == 0:
                self._buffrar = True
                return np.zeros(n, np.float32)
            if self._buffrar and har < int(AF * 0.3):
                return np.zeros(n, np.float32)
            self._buffrar = False
            ut, self._ut = self._ut[:n], self._ut[n:]
        if len(ut) < n:
            ut = np.concatenate((ut, np.zeros(n - len(ut), np.float32)))
        return ut

    def status(self):
        l = dict(self.lage)
        nu = time.monotonic()
        l["kvalitet"] = self.demod.kvalitet
        l["frekvensfel"] = self.demod.frekvensfel
        l["synk_ok"] = self.synk.antal_ok
        l["aktiva_luckor"] = [i + 1 for i, t in enumerate(self._trafik_t) if t and nu - t < 2.0]
        l["tetra_rx"] = self.proc is not None
        l["kodek"] = bool(self.kodek)
        l["talramar"] = self.talramar
        l["ljud_s"] = self.ljud_s
        l["bfi_tot"] = self.bfi_tot
        l["bfi_fel"] = self.bfi_fel
        l["aach_n"] = self.aach_n
        l["aach_trafik"] = self.aach_trafik
        l["traning"] = self.synk.traning
        l["barvag"] = self._barvag
        l["bitrotation"] = self._rot
        return l


def beskriv_status(l):
    if l.get("mcc") is None:
        k = l.get("kvalitet", 0.0)
        return f"Söker TETRA-synk … (signalkvalitet {k:.0%})" if k > 0.3 else "Ingen TETRA-signal"
    d = [beskriv(l)]
    if l.get("huvud_dl"):
        d.append(f"huvudbärvåg {l['huvud_dl'] / 1e6:.4f} MHz")
    if l.get("aktiva_luckor"):
        d.append("trafik i lucka " + ",".join(str(x) for x in l["aktiva_luckor"]))
    d.append(f"kvalitet {l.get('kvalitet', 0):.0%}, fel {l.get('frekvensfel', 0):+.0f} Hz")
    if abs(l.get("barvag", 0.0)) >= 500:
        d.append(f"bärvåg flyttad {l['barvag'] / 1000:+.1f} kHz")
    if not l.get("tetra_rx"):
        d.append("tetra-rx saknas (bara nätidentitet)")
    elif not l.get("kodek"):
        d.append("talkodek saknas")
    if l.get("luftkryptering") is True:
        d.append("nätet uppger luftkryptering")
    elif l.get("luftkryptering") is False:
        d.append("nätet uppger ingen luftkryptering")
    if l.get("samtalskrypto") == 0:
        d.append("senaste anropet okrypterat (Encr=0)")
    elif l.get("samtalskrypto") == 1:
        d.append("senaste anropet krypterat (Encr=1)")
    if l.get("ljud_s", 0.0) >= 0.1:
        d.append(f"tal {l['ljud_s']:.1f} s")
    elif l.get("bfi_tot"):
        d.append(f"talramar underkända i CRC (BFI=1, {l.get('bfi_fel', 0)}/{l['bfi_tot']})")
    return " · ".join(d)


# ── svep: sök TETRA-bärvågor på de band där nedlänken får ligga ──
# (namn, start Hz, stopp Hz). Nedlänken (basstationerna) ligger 10 MHz över upplänken i 400-banden.
BAND = [
    ("390–395 MHz (blåljus, t.ex. Rakel)", 390e6, 395e6),
    ("395–400 MHz (försvar m.fl.)", 395e6, 400e6),
    ("420–430 MHz (civila nät, t.ex. SL)", 420e6, 430e6),
    ("460–470 MHz (civila nät)", 460e6, 470e6),
    ("915–921 MHz (civila nät)", 915e6, 921e6),
]
RASTER = 6250.0               # TETRA-bärvågor ligger på 25 kHz-raster med 0, ±6,25 eller 12,5 kHz förskjutning
KANAL = 18000.0               # upptagen bredd


def svepplan(lo, hi, fs, andel=0.8):
    """Mittfrekvenser som täcker lo–hi när ±andel/2 av samplingstakten används kring varje mitt."""
    steg = fs * andel
    n = max(1, int(math.ceil((hi - lo) / steg)))
    return [lo + (hi - lo) * (k + 0.5) / n for k in range(n)]


def hitta_barvagor(x, fs, mitt, lo=None, hi=None, troskel=6.0, andel=0.8):
    """Letar ~20 kHz breda bärvågor i bredbandig IQ. Ger [(frekvens Hz på rastret, dB över brusgolvet)]."""
    n = 4096
    seg = x[:len(x) // n * n].reshape(-1, n)
    if len(seg) > 64:
        seg = seg[::max(1, len(seg) // 64)]
    p = np.fft.fftshift((np.abs(np.fft.fft(seg * np.hanning(n).astype(np.float32), axis=1)) ** 2).mean(axis=0))
    bin_hz = fs / n
    k = max(3, int(round(KANAL / bin_hz)))
    kan = np.convolve(p, np.ones(k) / k, "same")                      # effekt per kanalbredd
    w = int(round(300e3 / bin_hz)) | 1
    pad = np.pad(kan, (w // 2, w // 2), mode="edge")
    golv = np.median(np.lib.stride_tricks.sliding_window_view(pad, w)[::8], axis=1)
    golv = np.interp(np.arange(len(kan)), np.arange(len(golv)) * 8, golv)
    d = 10 * np.log10(kan / (golv + 1e-30) + 1e-30)
    halv = int(round(12500 / bin_hz))
    f = mitt + (np.arange(n) - n / 2) * bin_hz
    ut = {}
    for i in np.nonzero(d > troskel)[0]:
        if i < halv or i >= n - halv or abs(f[i] - mitt) > fs * andel / 2:
            continue
        if d[i] < d[i - halv // 2:i + halv // 2 + 1].max():           # bara lokala toppar
            continue
        fr = round(f[i] / RASTER) * RASTER
        if (lo is not None and fr < lo) or (hi is not None and fr > hi):
            continue
        if fr not in ut or d[i] > ut[fr]:
            ut[fr] = float(d[i])
    return sorted(ut.items())


def identifiera(x, fs, mitt, f):
    """Demodulerar bärvågen f ur bredbandig IQ (mitt = IQ:ns mittfrekvens) och avkodar synkblocket.
    Ger en ordlista med f, kvalitet, frekvensfel och – om synkblocket gick att läsa – mcc, mnc, färgkod."""
    from scipy.signal import resample_poly
    t = np.arange(len(x), dtype=np.float64)
    y = (x * np.exp(-2j * np.pi * (f - mitt) / fs * t)).astype(np.complex64)
    g = math.gcd(int(fs), Mottagare.FS)
    y = resample_poly(y, Mottagare.FS // g, int(fs) // g).astype(np.complex64)
    dem, synk = Demodulator(Mottagare.FS), Synkavkodare()
    kval, fel = [], []
    for i in range(0, len(y), 32768):
        b = dem.feed(y[i:i + 32768])
        if len(b):
            synk.feed(b)
            kval.append(dem.kvalitet)
            fel.append(dem.frekvensfel)
    r = {"f": float(f), "kvalitet": float(np.median(kval)) if kval else 0.0,
         "frekvensfel": float(np.median(fel)) if fel else 0.0, "synk_ok": synk.antal_ok}
    if synk.senaste:
        r.update(synk.senaste)
    return r


def svep_block(x, fs, mitt, lo=None, hi=None, min_kvalitet=0.35):
    """Ett steg i svepet: hittar bärvågor i ett IQ-block (minst ~1 s) och identifierar dem.
    Tar bara med sådant som ser ut som TETRA (läst synkblock eller tydlig π/4-DQPSK-konstellation)."""
    ut = []
    for f, snr in hitta_barvagor(x, fs, mitt, lo, hi):
        r = identifiera(x, fs, mitt, f)
        r["snr"] = snr
        if r.get("mcc") is not None or r["kvalitet"] >= min_kvalitet:
            ut.append(r)
    # samma bärvåg kan hamna på två rasterpunkter: behåll den med bäst kvalitet inom 12,5 kHz
    ut.sort(key=lambda r: (-(r.get("mcc") is not None), -r["kvalitet"]))
    kvar = []
    for r in ut:
        if all(abs(r["f"] - q["f"]) > 12500 for q in kvar):
            kvar.append(r)
    return sorted(kvar, key=lambda r: r["f"])


def beskriv_barvag(r):
    if r.get("mcc") is not None:
        namn = f" – {r['nat']}" if r.get("nat") else ""
        vad = f"MCC {r['mcc']} MNC {r['mnc']}{namn}, färgkod {r['fargkod']}"
    else:
        vad = "TETRA-lik signal, synkblocket gick inte att läsa"
    return f"{r['f'] / 1e6:9.4f} MHz  {r.get('snr', 0):4.1f} dB  kvalitet {r['kvalitet']:.0%}  {vad}"
