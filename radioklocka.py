"""Radioklocka: avkodar tidssignaler på långvåg (DCF77, MSF, TDF, WWVB och JJY).

Tidskoderna (bitpositioner, BCD, paritet och sommartid) följer stationernas beskrivningar och
SDRangels Radio Clock-plugin (plugins/channelrx/radioclock/radioclocksink.cpp, (C) 2021–2024
Edouard Griffiths F4EXB och Jon Beniston M7RCE, GPL-3 eller senare). Signalbehandlingen är egen och
blockbaserad i stället för SDRangels sampelvisa tillståndsmaskiner:

  1. Bärvågen (komplext basband) decimeras till 1 kHz, bärvågsfelet skattas och tas bort.
  2. På/av-stationerna (DCF77, MSF, WWVB, JJY) använder envelopen i 10 ms-steg, TDF fasen i 1 ms-steg.
  3. Sekundfasen hittas genom att vika signalen över de senaste 40 sekunderna.
  4. Varje sekund klassas efter hur länge bärvågen är sänkt (eller om TDF:s faspuls finns).
  5. Minutmarkören hittas (DCF77/TDF: sekund 59 utan puls, MSF: 500 ms tyst, WWVB/JJY: två markörer
     i rad) och tidskoden kontrolleras med paritet och fasta bitar innan den visas.

RBU (66,67 kHz, GOST) och PCSK-225 är inte med.

Avvikelse mot SDRangel: JJY sänder japansk tid (JST, UTC+9), inte UTC.
"""
import datetime
import logging
import math
import threading
import time

import numpy as np
from scipy.signal import firwin, lfilter

from dspfilter import Decimator

log = logging.getLogger("signalspanaren")

# namn → (frekvens Hz, typ, beskrivning)
STATIONER = {
    "DCF77": (77500.0, "dcf", "Tyskland, Mainflingen"),
    "MSF": (60000.0, "msf", "Storbritannien, Anthorn"),
    "WWVB": (60000.0, "wwvb", "USA, Fort Collins"),
    "TDF": (162000.0, "tdf", "Frankrike, Allouis"),
    "JJY40": (40000.0, "jjy", "Japan, Ohtakadoya"),
    "JJY60": (60000.0, "jjy", "Japan, Hagane-yama"),
}


def station_for(f_hz, prefer60="MSF"):
    """Stationen på den inställda frekvensen (±300 Hz). 60 kHz är MSF i Europa, om inget annat valts."""
    for namn, (f, _t, _b) in STATIONER.items():
        if abs(f_hz - f) <= 300:
            if f == 60000.0:
                return prefer60
            return namn
    return None


# ════════════════════════════════════════════════════════════════════
# Tidskoder
# ════════════════════════════════════════════════════════════════════
def _bcd_lsb(b, first, last):
    vals = (1, 2, 4, 8, 10, 20, 40, 80)
    return sum(vals[i] for i, k in enumerate(range(first, last + 1)) if b[k])


def _bcd_msb(b, first, last, skip=()):
    vals = (1, 2, 4, 8, 10, 20, 40, 80, 100, 200)
    v, i = 0, 0
    for k in range(last, first - 1, -1):
        if k in skip:
            continue
        if b[k]:
            v += vals[i]
        i += 1
    return v


def _xor(b, first, last):
    x = 0
    for k in range(first, last + 1):
        x ^= int(b[k])
    return x


def avkoda_dcf(b, namn="DCF77"):
    """DCF77/TDF, bitar 0–58. Koden gäller minuten som börjar vid nästa minutmarkör (CET/CEST)."""
    if b[20] != 1:
        return None, "startbiten (20) saknas"
    if _xor(b, 21, 27) != b[28]:
        return None, "paritetsfel minut"
    if _xor(b, 29, 34) != b[35]:
        return None, "paritetsfel timme"
    if _xor(b, 36, 57) != b[58]:
        return None, "paritetsfel datum"
    if b[17] == b[18]:
        return None, "CET/CEST-bitarna motsäger varandra"
    try:
        lokal = datetime.datetime(2000 + _bcd_lsb(b, 50, 57), _bcd_lsb(b, 45, 49), _bcd_lsb(b, 36, 41),
                                  _bcd_lsb(b, 29, 34), _bcd_lsb(b, 21, 27))
    except ValueError as ex:
        return None, f"ogiltigt datum ({ex})"
    off = 2 if b[17] else 1
    return {"lokal": lokal, "zon": "CEST" if b[17] else "CET", "utc": lokal - datetime.timedelta(hours=off),
            "nasta": True, "sommartid_kommer": bool(b[16]), "skottsekund": bool(b[19])}, ""


def avkoda_msf(a, bb):
    """MSF: A-bitar och B-bitar för sekund 0–59. Koden gäller minuten som börjar vid nästa minutmarkör."""
    if [a[k] for k in range(52, 60)] != [0, 1, 1, 1, 1, 1, 1, 0]:
        return None, "markören 01111110 (52–59A) saknas"
    if _xor(a, 17, 24) == bb[54]:
        return None, "paritetsfel år"
    if _xor(a, 25, 35) == bb[55]:
        return None, "paritetsfel datum"
    if _xor(a, 36, 38) == bb[56]:
        return None, "paritetsfel veckodag"
    if _xor(a, 39, 51) == bb[57]:
        return None, "paritetsfel tid"
    try:
        lokal = datetime.datetime(2000 + _bcd_msb(a, 17, 24), _bcd_msb(a, 25, 29), _bcd_msb(a, 30, 35),
                                  _bcd_msb(a, 39, 44), _bcd_msb(a, 45, 51))
    except ValueError as ex:
        return None, f"ogiltigt datum ({ex})"
    off = 1 if bb[58] else 0
    return {"lokal": lokal, "zon": "BST" if bb[58] else "GMT", "utc": lokal - datetime.timedelta(hours=off),
            "nasta": True, "sommartid_kommer": bool(bb[53]), "skottsekund": False}, ""


def avkoda_wwvb_jjy(b, typ):
    """WWVB (UTC) och JJY (JST): koden gäller den pågående minuten (från markören vid sekund 0)."""
    mark = (0, 9, 19, 29, 39, 49, 59)
    if sum(b[k] != 2 for k in mark) > 1:
        return None, "markörerna saknas"
    noll = (4, 10, 11, 14, 20, 21, 24, 34, 35, 44, 54) if typ == "wwvb" else (4, 10, 11, 14, 20, 21, 24, 34, 35, 55, 56, 57, 58)
    if any(b[k] == 1 for k in noll):
        return None, "fasta nollbitar är ettor"
    bd = [1 if v == 1 else 0 for v in b]
    try:
        minut = _bcd_msb(bd, 1, 8, (4,))
        timme = _bcd_msb(bd, 12, 18, (14,))
        dag = _bcd_msb(bd, 22, 33, (24, 29))
        ar = 2000 + (_bcd_msb(bd, 45, 53, (49,)) if typ == "wwvb" else _bcd_msb(bd, 41, 48))
        if typ == "jjy":                                     # JJY har paritet för timme (36) och minut (37)
            if _xor(bd, 12, 18) != bd[36] or _xor(bd, 1, 8) != bd[37]:
                return None, "paritetsfel"
        lokal = datetime.datetime(ar, 1, 1, timme, minut) + datetime.timedelta(days=dag - 1)
        if not 1 <= dag <= 366 or minut > 59 or timme > 23:
            raise ValueError("utanför intervallet")
    except ValueError as ex:
        return None, f"ogiltig tid ({ex})"
    if typ == "wwvb":
        return {"lokal": lokal, "zon": "UTC", "utc": lokal, "nasta": False,
                "sommartid_kommer": bd[57] != bd[58], "skottsekund": bool(bd[56])}, ""
    return {"lokal": lokal, "zon": "JST", "utc": lokal - datetime.timedelta(hours=9), "nasta": False,
            "sommartid_kommer": False, "skottsekund": bool(bd[53])}, ""


# ════════════════════════════════════════════════════════════════════
# Kodare (för självtest)
# ════════════════════════════════════════════════════════════════════
def _set_lsb(b, first, last, v):
    """BCD med minst signifikanta biten först: enheter i de fyra första bitarna, tiotal i resten."""
    u, t = v % 10, v // 10
    n = last - first + 1
    for i in range(min(4, n)):
        b[first + i] = (u >> i) & 1
    for i in range(n - 4):
        b[first + 4 + i] = (t >> i) & 1


def koda_dcf(t_lokal, cest):
    """Bitar 0–59 för den minut som SÄNDS före t_lokal (koden gäller t_lokal)."""
    b = [0] * 60
    b[17], b[18] = (1, 0) if cest else (0, 1)
    b[20] = 1
    _set_lsb(b, 21, 27, t_lokal.minute)
    b[28] = _xor(b, 21, 27)
    _set_lsb(b, 29, 34, t_lokal.hour)
    b[35] = _xor(b, 29, 34)
    _set_lsb(b, 36, 41, t_lokal.day)
    _set_lsb(b, 42, 44, t_lokal.isoweekday())
    _set_lsb(b, 45, 49, t_lokal.month)
    _set_lsb(b, 50, 57, t_lokal.year % 100)
    b[58] = _xor(b, 36, 57)
    return b


def _set_msb(b, first, last, v, skip=()):
    vals = (1, 2, 4, 8, 10, 20, 40, 80, 100, 200)
    pos = [k for k in range(last, first - 1, -1) if k not in skip]
    rest = v
    for i in range(len(pos) - 1, -1, -1):
        if rest >= vals[i]:
            b[pos[i]] = 1
            rest -= vals[i]
        else:
            b[pos[i]] = 0


def koda_msf(t_lokal, bst):
    a, bb = [0] * 60, [0] * 60
    _set_msb(a, 17, 24, t_lokal.year % 100)
    _set_msb(a, 25, 29, t_lokal.month)
    _set_msb(a, 30, 35, t_lokal.day)
    _set_msb(a, 36, 38, t_lokal.isoweekday() % 7)
    _set_msb(a, 39, 44, t_lokal.hour)
    _set_msb(a, 45, 51, t_lokal.minute)
    a[52:60] = [0, 1, 1, 1, 1, 1, 1, 0]
    bb[54] = 1 - _xor(a, 17, 24)
    bb[55] = 1 - _xor(a, 25, 35)
    bb[56] = 1 - _xor(a, 36, 38)
    bb[57] = 1 - _xor(a, 39, 51)
    bb[58] = 1 if bst else 0
    return a, bb


def koda_wwvb_jjy(t, typ):
    """0/1/2 (2 = markör) för sekund 0–59 i minuten som börjar vid t (UTC för WWVB, JST för JJY)."""
    b = [0] * 60
    for k in (0, 9, 19, 29, 39, 49, 59):
        b[k] = 2
    _set_msb(b, 1, 8, t.minute, (4,))
    _set_msb(b, 12, 18, t.hour, (14,))
    _set_msb(b, 22, 33, t.timetuple().tm_yday, (24, 29))
    if typ == "wwvb":
        _set_msb(b, 45, 53, t.year % 100, (49,))
    else:
        _set_msb(b, 41, 48, t.year % 100)
        b[36] = _xor([1 if v == 1 else 0 for v in b], 12, 18)
        b[37] = _xor([1 if v == 1 else 0 for v in b], 1, 8)
    for k in (0, 9, 19, 29, 39, 49, 59):
        b[k] = 2
    return b


def syntes_minut(typ, t_kod, R=1000, rng=None, snr_db=20.0, f_fel=3.0, fas=0.0):
    """Komplext basband (R sampel/s) för en minut, sekund 0 vid index 0. t_kod = tiden som koden anger."""
    n = 60 * R
    amp = np.ones(n)
    ph = np.zeros(n)
    tt = np.arange(R) / R
    if typ in ("dcf", "tdf"):
        bits = koda_dcf(t_kod, cest=False)
        for s in range(60):
            seg = slice(s * R, (s + 1) * R)
            if typ == "dcf":
                if s != 59:
                    d = 0.2 if bits[s] else 0.1
                    a = np.ones(R); a[tt < d] = 10 ** (-16.5 / 20); amp[seg] = a
            else:
                p = np.zeros(R)
                if s != 59:
                    p += _tdf_puls(tt)
                    if bits[s]:
                        p += _tdf_puls(tt - 0.1)
                ph[seg] = p
    elif typ == "msf":
        a_, b_ = koda_msf(t_kod, bst=False)
        for s in range(60):
            a = np.ones(R)
            if s == 0:
                a[tt < 0.5] = 0.0
            else:
                a[tt < 0.1] = 0.0
                if a_[s]:
                    a[(tt >= 0.1) & (tt < 0.2)] = 0.0
                if b_[s]:
                    a[(tt >= 0.2) & (tt < 0.3)] = 0.0
            amp[s * R:(s + 1) * R] = a
    else:
        b = koda_wwvb_jjy(t_kod, typ)
        for s in range(60):
            d = {0: 0.2, 1: 0.5, 2: 0.8}[b[s]]
            a = np.ones(R)
            low = 10 ** (-17 / 20) if typ == "wwvb" else 10 ** (-10 / 20)
            if typ == "wwvb":
                a[tt < d] = low
            else:
                a[tt >= 1.0 - d] = low                       # JJY: full effekt först i (1−d) s … d = låg tid
            amp[s * R:(s + 1) * R] = a
    rng = rng or np.random.default_rng(1)
    t = np.arange(n) / R
    z = amp * np.exp(1j * (ph + 2 * np.pi * f_fel * t + fas))
    brus = 10 ** (-snr_db / 20) / math.sqrt(2)
    return z + brus * (rng.standard_normal(n) + 1j * rng.standard_normal(n))


def _tdf_puls(t):
    """TDF:s faspuls: +1 rad på 25 ms, −1 rad vid 75 ms, tillbaka till 0 vid 100 ms (triangel)."""
    p = np.zeros_like(t)
    m = (t >= 0) & (t < 0.025); p[m] = t[m] / 0.025
    m = (t >= 0.025) & (t < 0.075); p[m] = 1 - (t[m] - 0.025) / 0.025
    m = (t >= 0.075) & (t < 0.1); p[m] = -1 + (t[m] - 0.075) / 0.025
    return p


# ════════════════════════════════════════════════════════════════════
# Analys av ett buffertfönster
# ════════════════════════════════════════════════════════════════════
def _barvagsfri(z, R):
    """Tar bort bärvågsfelet (skattat ur fasskillnaden) och returnerar (z utan fel, fel Hz)."""
    d = z[1:] * np.conj(z[:-1])
    f = float(np.angle(d.sum())) * R / (2 * np.pi)
    return z * np.exp(-2j * np.pi * f * np.arange(len(z)) / R), f


class Analys:
    """Sekundfas, symboler och minuter ur 1 kHz-basband. Allt index räknas i absoluta sampel
    (n_abs för första samplet i z) så att resultat från olika varv kan jämföras."""

    R = 1000

    def __init__(self, typ):
        self.typ = typ

    def _envelop(self, z):
        """Envelopen i 10 ms-steg efter ett smalt filter (±12 Hz) runt den starkaste bärvågen inom ±60 Hz.
        Pulserna är minst 100 ms, så filtret tar bort störningar några tiotal Hz bort utan att ändra
        pulslängden (linjär fas, kanterna flyttas lika mycket)."""
        R = self.R
        n = min(len(z), 60 * R)
        N = 1 << int(math.ceil(math.log2(n)))
        X = np.fft.fft(z[-n:] * np.hanning(n), N)
        f = np.fft.fftfreq(N, 1 / R)
        inom = np.abs(f) <= 60
        fc = float(f[inom][np.argmax(np.abs(X[inom]))])
        zz = z * np.exp(-2j * np.pi * fc * np.arange(len(z)) / R)
        h = firwin(161, 12.0, fs=R)
        zz = np.convolve(zz, h, mode="same")
        e = np.abs(zz)
        n = len(e) // 10 * 10
        return e[:n].reshape(-1, 10).mean(axis=1)            # 100 Hz

    def _tdf_signal(self, z):
        """Korrelation mellan fasen och TDF-pulsen (1 kHz)."""
        z, _f = _barvagsfri(z, self.R)
        ph = np.unwrap(np.angle(z))
        # bort med långsam drift (bärvågsfel som ändras, fädning): glidande medel över 0,5 s
        k = np.ones(500) / 500
        ph = ph - np.convolve(ph, k, mode="same")
        mall = _tdf_puls(np.arange(100) / self.R)
        mall = mall - mall.mean()
        return np.correlate(ph, mall, mode="full")[len(mall) - 1:]   # c[n] = puls som börjar vid n

    def analysera(self, z, n_abs):
        """Returnerar dict med fas_abs (index för sekundstart, modulo R i 1 kHz-sampel), symboler
        [(start_abs, symbol)], styrka (0–1) och text."""
        R = self.R
        if len(z) < 12 * R:
            return {"fas": None, "symboler": [], "text": "samlar signal …"}
        if self.typ == "tdf":
            c = self._tdf_signal(z)
            S = 1000                                         # sampel per sekund i c
            sig = c
        else:
            sig = self._envelop(z)
            S = 100
        # sekundfas: vik de senaste 40 s
        m = min(len(sig) // S, 40)
        seg = sig[len(sig) - m * S:]
        prof = seg.reshape(m, S).mean(axis=0)
        base = (len(sig) - m * S)
        if self.typ == "tdf":
            k = int(np.argmax(prof))
            kontrast = float(prof[k] / (np.median(np.abs(prof)) + 1e-12))
            ok = kontrast > 4.0
        else:
            hi = np.percentile(seg, 90)
            lo = np.percentile(seg, 5)
            if hi <= 0:
                return {"fas": None, "symboler": [], "text": "ingen bärvåg"}
            p = prof / hi
            w = S // 20                                     # 50 ms
            pre = np.array([p[(k - 3 * w + np.arange(2 * w)) % S].mean() for k in range(S)])
            post = np.array([p[(k + np.arange(w)) % S].mean() for k in range(S)])
            diff = (pre - post) if self.typ != "jjy" else (post - pre)
            k = int(np.argmax(diff))
            kontrast = float(diff[k])
            ok = kontrast > 0.15 and lo < 0.8 * hi
        if not ok:
            return {"fas": None, "symboler": [], "text": "söker sekundpulsen …", "kontrast": kontrast}
        start0 = base + k                                    # sekundstart (index i sig) inom fönstret
        while start0 - S >= 0:
            start0 -= S
        sym = []
        if self.typ == "tdf":
            niva = float(np.percentile(sig[start0::S][:max(1, len(sig) // S)], 50))
            for s0 in range(start0, len(sig) - S + 1, S):
                mark = sig[s0]
                bit = sig[s0 + 100] if s0 + 100 < len(sig) else 0
                if mark < 0.4 * niva:
                    v = "M"                                  # ingen sekundpuls = sekund 59
                else:
                    v = 1 if bit > 0.5 * mark else 0
                sym.append((n_abs + s0, v))
        else:
            hi = np.percentile(seg, 90)
            lo = np.percentile(seg, 5)
            thr = lo + 0.5 * (hi - lo)
            for s0 in range(start0, len(sig) - S + 1, S):
                sek = sig[s0:s0 + S] < thr                    # True = sänkt bärvåg
                sym.append((n_abs + s0 * 10, self._klassa(sek)))
        return {"fas": (n_abs + start0 * (R // S)) % R, "symboler": sym, "kontrast": kontrast,
                "text": "sekundpuls hittad"}

    def _klassa(self, sek):
        """sek: 100 värden (10 ms), True där bärvågen är sänkt. Returnerar symbol."""
        lag = float(sek.mean())
        if self.typ == "dcf":
            d = float(sek[:40].sum()) / 100
            if d < 0.05:
                return "M"
            return 1 if d > 0.15 else 0
        if self.typ == "msf":
            f = lambda a, b: sek[a:b].mean() > 0.5
            if sek[5:45].mean() > 0.8:
                return "M"                                   # 500 ms tyst = sekund 0
            return (int(f(11, 19)), int(f(21, 29)))         # (A, B)
        if self.typ == "wwvb":
            d = lag
        else:                                                # JJY: låg tid i slutet av sekunden
            d = lag
        if d > 0.65:
            return 2
        return 1 if d > 0.35 else 0

    def minuter(self, sym):
        """Hittar hela minuter i symbollistan. Returnerar [(start_abs för sekund 0, data, fel)]."""
        ut = []
        vals = [v for _a, v in sym]
        n = len(vals)
        if self.typ in ("dcf", "tdf"):
            for i, v in enumerate(vals):
                # sekund 59 vid i → minuten börjar vid i − 59 och slutar vid i (koden gäller i + 1)
                if v == "M" and i >= 59:
                    blk = vals[i - 59:i]
                    if "M" in blk:
                        continue
                    bits = [int(x) for x in blk] + [0]
                    data, fel = avkoda_dcf(bits)
                    ut.append((sym[i][0] + self.R if i + 1 >= n else sym[i + 1][0], data, fel, sym[i - 59][0]))
        elif self.typ == "msf":
            for i, v in enumerate(vals):
                if v == "M" and i + 60 <= n and vals[i + 59] != "M":
                    blk = vals[i + 1:i + 60]
                    if "M" in blk:
                        continue
                    a = [0] + [x[0] for x in blk]
                    b = [0] + [x[1] for x in blk]
                    data, fel = avkoda_msf(a, b)
                    nasta = sym[i + 60][0] if i + 60 < n else sym[i][0] + 60 * self.R
                    ut.append((nasta, data, fel, sym[i][0]))
        else:
            for i in range(1, n - 59):
                if vals[i] == 2 and vals[i - 1] == 2:
                    data, fel = avkoda_wwvb_jjy(vals[i:i + 60], self.typ)
                    ut.append((sym[i][0], data, fel, sym[i][0]))
        return ut


# ════════════════════════════════════════════════════════════════════
# Strömmande avkodare
# ════════════════════════════════════════════════════════════════════
class RadioKlocka:
    """Tar emot komplext basband (fs_in, inställd frekvens i mitten) från DSP-tråden och avkodar
    tidssignalen för stationen på den inställda frekvensen. on_message(dict) för varje avkodad minut."""

    BUF_S = 150

    def __init__(self, fs_in, on_message):
        self.fs_in = int(fs_in)
        self.on_message = on_message
        self.enabled = False
        self.prefer60 = "MSF"
        self.D1 = 16
        self.dec1 = Decimator(firwin(16 * 12 + 1, 400.0, fs=self.fs_in), self.D1)    # 48 k → 3 k
        self.h2 = firwin(61, 150.0, fs=self.fs_in / self.D1)                         # 3 k → 1 k
        self.zi2 = np.zeros(len(self.h2) - 1, np.complex128)
        self.fas2 = 0
        self.lock = threading.Lock()
        self.R = 1000
        self.buf = np.zeros(self.BUF_S * self.R, np.complex64)
        self.n_tot = 0
        self.t0 = None
        self.freq = None
        self.station = None
        self.gjorda = {}
        self.status = {"station": None, "text": "av", "senast": None}
        self.running = True
        self.thread = threading.Thread(target=self._run, name="Radioklocka", daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False

    def aktiv_for(self, f_hz):
        return self.enabled and station_for(f_hz, self.prefer60) is not None

    def reset(self):
        with self.lock:
            self.n_tot = 0
            self.t0 = None
            self.zi2[:] = 0
            self.fas2 = 0
            self.gjorda = {}

    def feed(self, y, t_slut, f_hz):
        st = station_for(f_hz, self.prefer60)
        if not self.enabled or st is None:
            return
        if self.freq is None or abs(f_hz - self.freq) > 1.0 or st != self.station:
            self.reset()
            self.freq, self.station = f_hz, st
        if len(y) % self.D1:
            return
        x = self.dec1(np.asarray(y, np.complex64))
        x, self.zi2 = lfilter(self.h2, 1.0, x.astype(np.complex128), zi=self.zi2)
        x = x[self.fas2::3]
        self.fas2 = (self.fas2 - len(y) // self.D1) % 3
        n = len(x)
        with self.lock:
            t_start = t_slut - n / self.R
            if self.t0 is None:
                self.t0 = t_start
            elif abs(t_start - (self.t0 + self.n_tot / self.R)) > 1.0:
                self.n_tot, self.t0 = 0, t_start
                self.gjorda = {}
            L = len(self.buf)
            i = self.n_tot % L
            if i + n <= L:
                self.buf[i:i + n] = x
            else:
                k = L - i
                self.buf[i:] = x[:k]
                self.buf[:n - k] = x[k:]
            self.n_tot += n

    def _run(self):
        while self.running:
            time.sleep(1.0)
            if not self.enabled or self.station is None:
                self.status = {"station": None, "text": "av" if not self.enabled else "ställ in en tidssignal",
                               "senast": self.status.get("senast")}
                continue
            with self.lock:
                n = min(self.n_tot, len(self.buf))
                i0 = self.n_tot - n
                idx = np.arange(i0, self.n_tot) % len(self.buf)
                z = self.buf[idx].astype(np.complex128)
                t0 = self.t0
                station = self.station
            typ = STATIONER[station][1]
            try:
                a = Analys(typ)
                r = a.analysera(z, i0)
                mins = a.minuter(r["symboler"]) if r["fas"] is not None else []
            except Exception:
                log.exception("Radioklockan: analysen misslyckades")
                continue
            text = r["text"]
            if r["fas"] is not None and not mins:
                sek = len(r["symboler"])
                text = f"sekundpuls hittad, väntar på minutmarkören ({sek} s data)"
            for nasta_abs, data, fel, start_abs in mins:
                nyckel = round(start_abs / self.R)
                if nyckel in self.gjorda:
                    continue
                self.gjorda[nyckel] = True
                if data is None:
                    log.info("%s: minut kunde inte avkodas (%s)", station, fel)
                    text = f"senaste minuten: {fel}"
                    continue
                # tidpunkten då koden gäller (sekund 0 i minuten koden anger), enligt datorns klocka
                t_galler = t0 + ((nasta_abs if data["nasta"] else start_abs) / self.R)
                utc = data["utc"].replace(tzinfo=datetime.timezone.utc).timestamp()
                skillnad = t_galler - utc
                self.status["senast"] = (data, skillnad, time.time())
                self.on_message(self._meddelande(station, data, skillnad))
            senast = self.status.get("senast")
            if senast and time.time() - senast[2] < 130:
                d, sk, _t = senast
                text = (f"{d['lokal']:%Y-%m-%d %H:%M} {d['zon']} – datorn {sk:+.1f} s "
                        f"(inkl. fördröjning i mottagaren)")
            self.status = {"station": station, "text": text, "senast": senast}

    def _meddelande(self, station, d, skillnad):
        f, _t, plats = STATIONER[station]
        text = f"{d['lokal']:%Y-%m-%d %H:%M} {d['zon']} (UTC {d['utc']:%H:%M})"
        extra = []
        if d.get("sommartid_kommer"):
            extra.append("byte av sommartid annonseras")
        if d.get("skottsekund"):
            extra.append("skottsekund annonseras")
        if extra:
            text += " – " + ", ".join(extra)
        return {"type": station, "time": time.time(), "freq": f, "level": 0.0, "src": station,
                "name": plats, "kind": "tid", "pos": None, "text": text,
                "details": [("Station", f"{station} ({plats})"), ("Tid", f"{d['lokal']:%Y-%m-%d %H:%M} {d['zon']}"),
                            ("UTC", f"{d['utc']:%Y-%m-%d %H:%M}"),
                            ("Datorns klocka", f"{skillnad:+.2f} s mot stationen (inkl. mottagarens fördröjning)"),
                            ("Annonser", ", ".join(extra) or "inga")]}


def selftest():
    """Syntetiska minuter (med brus och bärvågsfel) för varje stationstyp genom Analys."""
    ok = True
    rng = np.random.default_rng(3)
    fall = (("dcf", datetime.datetime(2026, 11, 21, 14, 24), True),
            ("tdf", datetime.datetime(2026, 11, 21, 14, 24), True),
            ("msf", datetime.datetime(2026, 11, 21, 13, 24), True),
            ("wwvb", datetime.datetime(2026, 11, 21, 13, 23), False),
            ("jjy", datetime.datetime(2026, 11, 21, 22, 23), False))
    for typ, t_kod, nasta in fall:
        R = 1000
        forsk = int(0.37 * R)                                # godtycklig start mitt i en sekund
        mins = [syntes_minut(typ, t_kod + datetime.timedelta(minutes=k), R, rng, snr_db=15.0) for k in (-1, 0, 1)]
        z = np.concatenate(mins)[forsk:125 * R]                # två minuter och några sekunder till
        a = Analys(typ)
        r = a.analysera(z, 0)
        m = [x for x in a.minuter(r["symboler"]) if x[1] is not None]
        bra = any(x[1]["lokal"] == t_kod for x in m)
        ok &= bra
        avk = ", ".join(x[1]["lokal"].strftime("%H:%M") for x in m) or r["text"]
        print(f"  Radioklocka {typ.upper()}: {'OK' if bra else 'FEL'} ({avk})")
    return ok
