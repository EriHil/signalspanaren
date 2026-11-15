# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 erihil
"""
Frekvenskalibrering mot DAB-sändare.

DAB-sändarna är låsta till GPS (de sänder i enfrekvensnät och måste ligga exakt rätt), så en
DAB-signals mittfrekvens är en mycket bra frekvensreferens för en RTL-SDR på VHF. Här mäts var
signalen faktiskt hamnar i mottagaren:

  • DAB (läge I) är OFDM med 1536 bärvågor på 1 kHz avstånd; mittbärvågen sänds inte. Varje symbol
    är 1 ms lång och föregås av ett skyddsintervall (0,246 ms) som är en kopia av symbolens slut.
    Ramen är 96 ms: en tyst nollsymbol och 76 symboler.
  • Finfelet (inom ±500 Hz) fås ur fasvridningen mellan skyddsintervallet och symbolens slut.
  • Grovfelet (hela kHz) fås ur var bärvågorna ligger: symbolerna FFT:as (1 kHz per bin), och den
    tomma mittbärvågen och bandkanten letas upp.

Mottagaren ställs med DAB-blockets mitt MITT_OFFSET Hz under sin egen mitt, så att mittbärvågen
inte hamnar på dongelns likströmsspik och blockets övre kant syns i fönstret.

Programmets samplingstakt (1,536 MS/s) ger exakt 1536 sampel per symbol – ingen omsampling behövs.
"""
import numpy as np
import scipy.fft as sfft
from scipy.signal import resample_poly

FS = 1_536_000            # programmets samplingstakt
TU = 1536                 # symbolens nyttodel (1 ms)
TG = 378                  # skyddsintervall (504/2048 ms)
TS = TU + TG              # 1914
TNULL = 1992              # nollsymbol (2656/2048 ms)
RAM = TNULL + 76 * TS     # 147456 sampel = 96 ms
K = 768                   # bärvågor på var sida om mitten
MITT_OFFSET = 300e3       # DAB-blockets mitt ligger så här långt under mottagarens mitt vid mätning

# Band III (MHz)
KANALER = [
    ("5A", 174.928), ("5B", 176.640), ("5C", 178.352), ("5D", 180.064),
    ("6A", 181.936), ("6B", 183.648), ("6C", 185.360), ("6D", 187.072),
    ("7A", 188.928), ("7B", 190.640), ("7C", 192.352), ("7D", 194.064),
    ("8A", 195.936), ("8B", 197.648), ("8C", 199.360), ("8D", 201.072),
    ("9A", 202.928), ("9B", 204.640), ("9C", 206.352), ("9D", 208.064),
    ("10A", 209.936), ("10B", 211.648), ("10C", 213.360), ("10D", 215.072),
    ("11A", 216.928), ("11B", 218.640), ("11C", 220.352), ("11D", 222.064),
    ("12A", 223.936), ("12B", 225.648), ("12C", 227.360), ("12D", 229.072),
    ("13A", 230.784), ("13B", 232.496), ("13C", 234.208), ("13D", 235.776),
    ("13E", 237.488), ("13F", 239.200),
]
BEHOV = 2 * RAM + TS      # sampel som mätningen behöver (minst en hel ram var den än börjar)


def mottagarmitt(f_dab):
    """Mittfrekvens att ställa mottagaren på för att mäta blocket f_dab (Hz)."""
    return f_dab + MITT_OFFSET


def _skyddskorrelation(x):
    """γ[n] = Σ x[n+k]·conj(x[n+k+TU]) över skyddsintervallet (k = 0…TG−1), och effekten i samma fönster."""
    c = x[:-TU] * np.conj(x[TU:])
    cs = np.concatenate(([0], np.cumsum(c)))
    g = cs[TG:] - cs[:-TG]
    p = np.abs(x) ** 2
    ps = np.concatenate(([0.0], np.cumsum(p)))
    e = 0.5 * ((ps[TG:len(g) + TG] - ps[:len(g)]) + (ps[TU + TG:len(g) + TU + TG] - ps[TU:len(g) + TU]))
    return g, e


def finns_dab(x):
    """Snabb kontroll (för sökning över kanalerna): hur stor del av effekten som upprepar sig med 1 ms
    fördröjning i skyddsintervallets takt. Brus ≈ 0, DAB ≈ 0,3–1. Returnerar (mått, effekt)."""
    x = np.asarray(x, np.complex64)
    if len(x) < 8 * TS:
        return 0.0, 0.0
    g, e = _skyddskorrelation(x)
    n = (len(g) // TS) * TS
    if n < 4 * TS:
        return 0.0, float(np.mean(np.abs(x) ** 2))
    # vik ihop med symbolperioden: topparna hamnar på samma plats (nollsymbolen förskjuter bara lite)
    gm = np.abs(g[:n]).reshape(-1, TS).mean(axis=0)
    em = e[:n].reshape(-1, TS).mean(axis=0) + 1e-20
    return float(gm.max() / em[int(gm.argmax())]), float(np.mean(np.abs(x) ** 2))


def mat(x, offset=-MITT_OFFSET, sok_khz=60):
    """Mäter DAB-blockets mittfrekvens i basbandet.

    x: komplexa sampel vid FS, minst BEHOV långa. offset: var blockets mitt väntas ligga (Hz relativt
    mottagarens mitt). sok_khz: hur långt från det väntade läget grovfelet söks (±kHz).
    Returnerar None om ingen DAB-signal hittas, annars dict:
      fel_hz   uppmätt läge minus väntat (positivt = signalen ligger högre än den ska)
      fin_hz, grov_khz   delarna (fin inom ±500 Hz)
      kvalitet  0–1 (skyddsintervallets korrelation)
      kontrast_db  bärvågor mot tomma bins (mittbärvåg + utanför kanten)
      snr_db    grovt mått på signal över brus i de tomma binsen"""
    x = np.asarray(x, np.complex64)
    if len(x) < BEHOV:
        return None
    # 1. ramstart: nollsymbolen = lägst effekt över TNULL sampel
    p = np.abs(x) ** 2
    ps = np.concatenate(([0.0], np.cumsum(p)))
    sok = min(len(x) - RAM - TS, RAM + TS)
    if sok <= 0:
        return None
    w = ps[TNULL:TNULL + sok] - ps[:sok]
    n0 = int(np.argmin(w))
    medel = float(ps[-1] / len(x))
    if w[n0] / TNULL > 0.5 * medel:
        return None                           # ingen tydlig nollsymbol: inte DAB (eller för svag)
    # 2. symbolernas lägen: finjustera ramstarten så att skyddsintervallens korrelation blir störst
    g, e = _skyddskorrelation(x)
    bas = n0 + TNULL + np.arange(76) * TS
    bast, bn = -1.0, n0
    for d in range(-TG, TG + 1, 6):
        idx = bas + d
        if idx[0] < 0 or idx[-1] >= len(g):
            continue
        v = float(np.abs(g[idx].sum()))
        if v > bast:
            bast, bn = v, d
    for d in range(bn - 6, bn + 7):
        idx = bas + d
        if idx[0] < 0 or idx[-1] >= len(g):
            continue
        v = float(np.abs(g[idx].sum()))
        if v >= bast:
            bast, bn = v, d
    idx = bas + bn
    gs = g[idx].sum()
    kvalitet = float(np.abs(gs) / (e[idx].sum() + 1e-20))
    if kvalitet < 0.15:
        return None
    # 3. finfel: x[n]·conj(x[n+TU]) har fasen −2π·Δf·1 ms
    fin = float(-np.angle(gs) / (2 * np.pi) * FS / TU)
    # 4. grovfel: rätta finfelet, FFT:a symbolerna (1 kHz per bin) och leta upp mittbärvågen och kanten
    P = np.zeros(TU)
    start = idx + TG // 2                     # mitt i skyddsintervallet: tål tidsfel åt båda håll
    n = np.arange(TU)
    for s in start[1:]:                       # hoppa över fasreferenssymbolen närmast nollsymbolen
        seg = x[s:s + TU] * np.exp(-2j * np.pi * fin * (s + n) / FS).astype(np.complex64)
        P += np.abs(sfft.fft(seg)) ** 2
    P = np.fft.fftshift(P) / (len(start) - 1)             # bin i ↔ (i − 768) kHz från mottagarens mitt
    db = 10 * np.log10(P + 1e-20)
    db[TU // 2 - 1:TU // 2 + 2] = np.nan      # dongelns likströmsspik
    m0 = int(round((offset - fin) / 1000.0))  # väntat läge för mittbärvågen (kHz, utan grovfel)
    bast_k, bast_v = None, -1e9
    for dk in range(-sok_khz, sok_khz + 1):
        m = m0 + dk + TU // 2                 # mittbärvågens bin
        kant = m + K                          # sista bärvågen
        pa = np.r_[m - 200:m - 1, m + 2:min(kant, TU - 1) - 1]          # bärvågor nära mitten och upp mot kanten
        av = np.r_[m:m + 1, kant + 3:kant + 60]                         # mittbärvågen och tomt ovanför kanten
        pa, av = pa[(pa >= 0) & (pa < TU)], av[(av >= 0) & (av < TU)]
        if len(pa) < 100 or len(av) < 10 or not (0 <= m < TU):
            continue
        v = float(np.nanmean(db[pa]) - np.nanmean(db[av])) + 0.5 * float(np.nanmean(db[pa]) - db[m])
        if v > bast_v:
            bast_v, bast_k = v, dk
    if bast_k is None:
        return None
    m = m0 + bast_k + TU // 2
    kant = m + K
    pa = np.r_[m - 200:m - 1, m + 2:min(kant, TU - 1) - 1]
    av = np.r_[kant + 3:kant + 60]
    pa, av = pa[(pa >= 0) & (pa < TU)], av[(av >= 0) & (av < TU)]
    kontrast = float(np.nanmean(db[pa]) - np.nanmean(db[av]))
    null_djup = float(np.nanmean(db[pa]) - db[m])
    if kontrast < 4.0 or null_djup < 3.0:
        return None                           # varken kant eller mittbärvåg syns tydligt
    fel = (m - TU // 2) * 1000.0 + fin - offset
    return {"fel_hz": float(fel), "fin_hz": fin, "grov_khz": int(round((fel - fin) / 1000.0)),
            "kvalitet": kvalitet, "kontrast_db": kontrast, "null_db": null_djup, "snr_db": kontrast}


# ════════════════════════════════════════════════════════════════════
# Syntetisk DAB-signal (simulator och självtest)
# ════════════════════════════════════════════════════════════════════
def make_ram(seed=7, takt=2):
    """En DAB-ram (96 ms) i basbandet vid takt × FS (takt = 2 → 3,072 MS/s, så att den kan flyttas i
    frekvens utan att vikas). Slumpade QPSK-symboler på alla 1536 bärvågor, mittbärvågen tom,
    skyddsintervall och nollsymbol som i läge I. Effekt ≈ 1 under symbolerna."""
    rng = np.random.default_rng(seed)
    N, G, NULL = 2048, 504, 2656              # DAB:s egna tal vid 2,048 MS/s
    delar = [np.zeros(NULL, np.complex64)]
    k = np.r_[1:K + 1, N - K:N]               # +1…+768 och −768…−1
    for _ in range(76):
        X = np.zeros(N, np.complex64)
        X[k] = (rng.choice([-1, 1], len(k)) + 1j * rng.choice([-1, 1], len(k))) / np.sqrt(2)
        s = sfft.ifft(X) * (N / np.sqrt(len(k)))
        delar.append(np.concatenate((s[-G:], s)).astype(np.complex64))
    ram = np.concatenate(delar)               # 196608 sampel vid 2,048 MS/s
    ut = resample_poly(ram, 3 * takt, 4)      # → takt × 1,536 MS/s
    return ut.astype(np.complex64)


def provsignal(fel_hz=0.0, snr_db=20.0, n=BEHOV + 3000, start=12345, seed=7, granne=False):
    """Det mottagaren ser när den står på mottagarmitt(f_dab) och signalen ligger fel_hz fel."""
    ram2 = make_ram(seed)
    L = len(ram2)
    i = (start * 2 + np.arange(2 * n)) % L
    t = np.arange(2 * n) / (2 * FS)
    y = ram2[i] * np.exp(2j * np.pi * (-MITT_OFFSET + fel_hz) * t)
    if granne:                                # grannblocket 1,712 MHz högre upp
        y = y + np.roll(ram2, 50000)[i] * np.exp(2j * np.pi * (-MITT_OFFSET + 1.712e6 + fel_hz) * t)
    x = resample_poly(y, 1, 2).astype(np.complex64)
    rng = np.random.default_rng(seed + 1)
    sd = np.sqrt(10 ** (-snr_db / 10) / 2)
    x = x + ((rng.standard_normal(len(x)) + 1j * rng.standard_normal(len(x))) * sd).astype(np.complex64)
    return x[:n]


def selftest(verbose=True):
    ok = True
    for fel, snr in ((0.0, 20.0), (-7340.0, 15.0), (12480.5, 8.0)):
        r = mat(provsignal(fel, snr))
        bra = r is not None and abs(r["fel_hz"] - fel) < 3.0
        ok &= bra
        if verbose and not bra:
            print(f"    DAB: väntat {fel:+.1f} Hz, fick {r['fel_hz'] if r else None}")
    rng = np.random.default_rng(3)
    brus = ((rng.standard_normal(BEHOV) + 1j * rng.standard_normal(BEHOV)) * 0.1).astype(np.complex64)
    ok &= mat(brus) is None
    if verbose:
        print(f"  DAB-kalibrering (finfel, grovfel, brus ger ingen träff): {'OK' if ok else 'FEL'}")
    return ok
