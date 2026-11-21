"""Synkron AM (SAM) och EMNR-brusreducering (NR2), porterade från WDSP.

Källa: WDSP av Warren Pratt, NR0V, i den version som följer med SDRangel
(https://github.com/f4exb/sdrangel, wdsp/amd.cpp och wdsp/emnr.cpp, commit b1013484).
Licens: GNU GPL version 2 eller senare. Copyright (C) 2013–2017 Warren Pratt, NR0V;
(C) 2024 Edouard Griffiths, F4EXB. Porterat till Python/numpy för Signalspanaren (GPL-3).

Avvikelser från originalet (för att det ska gå fort nog i Python):

SamDemod
  * PLL-slingan körs på en lågpassad och decimerad kopia av signalen (48 kHz / 8 = 6 kHz) i stället
    för på varje sampel. Slingans bandbredd (omegaN 250 rad/s ≈ 40 Hz) är långt under 3 kHz, så
    det ändrar inte låsningen. Fasen interpoleras sedan linjärt upp till 48 kHz, och signalen
    fördröjs lika mycket som lågpassfiltret (48 sampel = 1 ms), så att fasen hamnar rätt i tiden.
  * Sidbandsseparationen (två allpasskedjor med 7 steg) räknas med sosfilt i stället för sampel för
    sampel. Det ger exakt samma filter.
  * Fade-utjämnaren (levelfade) är inte med; SDRangel har den avslagen som standard.

Emnr
  * Ramar och fönster som i WDSP (FFT 4096, 75 % överlapp, √Hamming), men förstärkningen är satt så
    att överlapp-addition ger exakt 1 (WDSP:s egen gav ungefär −1,7 dB).
  * Brusskattningarna startar från första ramens effekt i stället för det fasta värdet 0,5, eftersom
    nivån i Signalspanaren beror på källan. Annars kunde MMSE-skattningen fastna.
  * Alla beräkningar per frekvens görs vektoriserat i numpy.
"""
import math

import numpy as np
from scipy.signal import firwin, lfilter, sosfilt
from scipy.special import exp1, i0e, i1e

from dspfilter import Decimator

# ════════════════════════════════════════════════════════════════════
# Synkron AM (amd.cpp, mode 1)
# ════════════════════════════════════════════════════════════════════
SAM_SIDBAND = ("BADA", "LSB", "USB")          # WDSP sbmode 0, 1, 2

_C0 = (-0.328201924180698, -0.744171491539427, -0.923022915444215, -0.978490468768238,
       -0.994128272402075, -0.998458978159551, -0.999790306259206)
_C1 = (-0.0991227952747244, -0.565619728761389, -0.857467122550052, -0.959123933111275,
       -0.988739372718090, -0.996959189310611, -0.999282492800792)


def _allpass_sos(coef):
    """Sju allpassteg y[n] = c·(x[n] − y[n−2]) + x[n−2], dvs H(z) = (c + z⁻²) / (1 + c·z⁻²)."""
    return np.array([[c, 0.0, 1.0, 1.0, 0.0, c] for c in coef])


class SamDemod:
    """Synkron AM-demodulator med PLL och valfri sidbandsseparation (WDSP AMD, mode 1).

    process(y) tar komplex basbandssignal (bärvågen nära 0 Hz) och returnerar ljud (float64)."""

    DEC = 8

    def __init__(self, fs, fmin=-2000.0, fmax=2000.0, zeta=1.0, omega_n=250.0):
        self.fs = float(fs)
        self.fmin, self.fmax, self.zeta, self.omega_n = fmin, fmax, zeta, omega_n
        self.sidband = "BADA"
        fd = self.fs / self.DEC
        self.h = firwin(97, 3000.0, fs=self.fs)            # pass till ≈2,2 kHz, spärr från ≈3,8 kHz
        self.delay = (len(self.h) - 1) // 2                  # 48 sampel
        self.omega_min = 2 * math.pi * fmin / fd
        self.omega_max = 2 * math.pi * fmax / fd
        self.g1 = 1.0 - math.exp(-2.0 * omega_n * zeta / fd)
        self.g2 = -self.g1 + 2.0 * (1 - math.exp(-omega_n * zeta / fd)
                                    * math.cos(omega_n / fd * math.sqrt(max(0.0, 1.0 - zeta * zeta))))
        self.sos0 = _allpass_sos(_C0)
        self.sos1 = _allpass_sos(_C1)
        self.reset()

    def reset(self):
        self.dec = Decimator(self.h, self.DEC)
        self.tail = np.zeros(self.delay, np.complex128)      # fördröjning lika med lågpassets
        self.phs = 0.0
        self.omega = 0.0
        self.fil_out = 0.0
        self.zi = [np.zeros((7, 2)) for _ in range(4)]       # a, b, c, d-kedjorna
        self.ds = (0.0, 0.0)                                 # dsI, dsQ (ett sampels fördröjning)

    @property
    def offset_hz(self):
        """Uppmätt bärvågsfel (Hz) som PLL:en följer."""
        return self.omega * self.fs / self.DEC / (2 * math.pi)

    def process(self, y):
        n = len(y)
        if n == 0:
            return np.zeros(0)
        if n % self.DEC:
            raise ValueError("blocklängden måste vara en multipel av 8")
        d = self.dec(np.asarray(y, np.complex64))
        # ── PLL på 6 kHz ──
        K = len(d)
        phs_k = np.empty(K)
        inc_k = np.empty(K)
        phs, omega, fil_out = self.phs, self.omega, self.fil_out
        g1, g2, wmin, wmax = self.g1, self.g2, self.omega_min, self.omega_max
        cos, sin, atan2 = math.cos, math.sin, math.atan2
        dr = d.real.tolist()
        di = d.imag.tolist()
        for k in range(K):
            c, s = cos(phs), sin(phs)
            xr, xi = dr[k], di[k]
            c0 = xr * c + xi * s
            c1 = xi * c - xr * s
            if c0 == 0.0 and c1 == 0.0:
                c0 = 1.0
            det = atan2(c1, c0)
            del_out = fil_out
            omega += g2 * det
            if omega < wmin:
                omega = wmin
            elif omega > wmax:
                omega = wmax
            fil_out = g1 * det + omega
            phs_k[k] = phs
            inc_k[k] = del_out
            phs += del_out
        self.phs = math.fmod(phs, 2 * math.pi)
        self.omega, self.fil_out = omega, fil_out
        # ── fasen upp till 48 kHz (linjärt inom varje 6 kHz-steg) ──
        frac = np.arange(self.DEC) / self.DEC
        phase = (phs_k[:, None] + inc_k[:, None] * frac[None, :]).ravel()
        # ── signalen fördröjd lika mycket som lågpasset, så att fasen gäller samma tidpunkt ──
        x = np.concatenate((self.tail, np.asarray(y, np.complex128)))
        self.tail = x[n:]
        x = x[:n]
        vco = np.exp(-1j * phase)
        z = x * vco                                          # z.real = ai + bq, z.imag = aq − bi
        if self.sidband == "BADA":
            return z.real
        cph, sph = vco.real, -vco.imag                       # cos φ, sin φ
        ai, bi = x.real * cph, x.real * sph
        aq, bq = x.imag * cph, x.imag * sph
        dsI, dsQ = self.ds
        ai_d = np.concatenate(([dsI], ai[:-1]))
        bq_d = np.concatenate(([dsQ], bq[:-1]))
        self.ds = (ai[-1], bq[-1])
        ai_ps, self.zi[0] = sosfilt(self.sos0, ai_d, zi=self.zi[0])
        bi_ps, self.zi[1] = sosfilt(self.sos1, bi, zi=self.zi[1])
        bq_ps, self.zi[2] = sosfilt(self.sos0, bq_d, zi=self.zi[2])
        aq_ps, self.zi[3] = sosfilt(self.sos1, aq, zi=self.zi[3])
        # WDSP får I och Q omkastade av SDRangel (wdsprxsink.cpp: inbuff[2i] = imag, [2i+1] = real), så
        # dess spektrum är spegelvänt mot vårt. WDSP:s USB-formel ger därför vårt LSB och tvärtom.
        if self.sidband == "USB":
            return (ai_ps - bi_ps) + (aq_ps + bq_ps)         # WDSP sbmode 1
        return (ai_ps + bi_ps) - (aq_ps - bq_ps)             # LSB, WDSP sbmode 2


# ════════════════════════════════════════════════════════════════════
# EMNR (emnr.cpp) – "NR2"
# ════════════════════════════════════════════════════════════════════
EMNR_GAIN = ("LINJAR", "LOG", "GAMMA")       # WDSP gain_method 0, 1, 2 (SDRangel: Linear, Log, Gamma)
EMNR_NPE = ("OSMS", "MMSE")                  # WDSP npe_method 0, 1

_DVALS = np.array([1.0, 2.0, 5.0, 8.0, 10.0, 15.0, 20.0, 30.0, 40.0,
                   60.0, 80.0, 120.0, 140.0, 160.0, 180.0, 220.0, 260.0, 300.0])
_MVALS = np.array([0.000, 0.260, 0.480, 0.580, 0.610, 0.668, 0.705, 0.762, 0.800,
                   0.841, 0.865, 0.890, 0.900, 0.910, 0.920, 0.930, 0.935, 0.940])
_BIG = np.finfo(np.float64).max
_EPS_FLOOR = np.finfo(np.float64).tiny

_TABELLER = None


def _tabeller():
    global _TABELLER
    if _TABELLER is None:
        import wdsp_tabeller
        _TABELLER = wdsp_tabeller.ladda()
    return _TABELLER


def _interp_m(x):
    """NP::interpM – logaritmisk interpolation i DVals/MVals."""
    if x <= _DVALS[0]:
        return float(_MVALS[0])
    if x >= _DVALS[-1]:
        return float(_MVALS[-1])
    idx = 1
    while idx < len(_DVALS) - 1 and x >= _DVALS[idx]:
        idx += 1
    lo, hi = math.log10(_DVALS[idx - 1]), math.log10(_DVALS[idx])
    frac = (math.log10(x) - lo) / (hi - lo)
    return float(_MVALS[idx - 1] + frac * (_MVALS[idx] - _MVALS[idx - 1]))


def _get_key(tab, gamma, xi):
    """G::getKey – bilinjär interpolation i en 241 × 241-tabell (0,25 dB-steg, 0,001…1000)."""
    dmin, dmax = 0.001, 1000.0

    def axel(v):
        t = 10.0 * np.log10(np.clip(v, dmin, dmax) / dmin)
        n1 = (4.0 * t).astype(np.int64)
        n2 = n1 + 1
        lo, hi = v <= dmin, v >= dmax
        t = np.where(lo, 0.0, np.where(hi, 60.0, t))
        n1 = np.where(lo, 0, np.where(hi, 240, n1))
        n2 = np.where(lo, 0, np.where(hi, 240, n2))
        return t, n1, n2

    tg, ng1, ng2 = axel(gamma)
    tx, nx1, nx2 = axel(xi)
    dg = (tg - 0.25 * ng1) / 0.25
    dx = (tx - 0.25 * nx1) / 0.25
    top = 241 * 241 - 1
    i0 = np.clip(241 * nx1 + ng1, 0, top)
    i1 = np.clip(241 * nx2 + ng1, 0, top)
    i2 = np.clip(241 * nx1 + ng2, 0, top)
    i3 = np.clip(241 * nx2 + ng2, 0, top)
    return ((1.0 - dg) * (1.0 - dx) * tab[i0] + (1.0 - dg) * dx * tab[i1]
            + dg * (1.0 - dx) * tab[i2] + dg * dx * tab[i3])


class Emnr:
    """WDSP EMNR: STFT-brusreducering med brusskattning (OSMS = minimistatistik enligt Martin, eller
    MMSE enligt Gerkmann–Hendriks), förstärkning (Linjär/Log/Gamma) och artefaktfilter (AE).

    Förval som i SDRangel: Gamma, OSMS, artefaktfilter på. process(a) ger lika många sampel ut som in
    med fast fördröjning (fsize = 4096 sampel ≈ 85 ms vid 48 kHz)."""

    def __init__(self, fs, fsize=4096, ovrlp=4):
        self.fs = float(fs)
        self.fsize = int(fsize)
        self.ovrlp = int(ovrlp)
        self.incr = self.fsize // self.ovrlp
        self.msize = self.fsize // 2 + 1
        self.gain_method = "GAMMA"
        self.npe_method = "OSMS"
        self.ae_run = True
        i = np.arange(self.fsize)
        w = np.sqrt(0.54 - 0.46 * np.cos(2 * np.pi * i / self.fsize))
        w *= self.fsize / w.sum()                            # WDSP: koherent förstärkning 1
        self.win = w
        ola = np.zeros(self.incr)
        for k in range(self.ovrlp):
            ola += (w * w)[k * self.incr:(k + 1) * self.incr]
        self.norm = 1.0 / float(ola.mean())                  # överlapp-addition = 1
        self._konstanter()
        self.reset()

    def _konstanter(self):
        incr, rate = self.incr, self.fs
        t = lambda base: -128.0 / 8000.0 / math.log(base)
        a = lambda base: math.exp(-incr / rate / t(base))
        # G
        self.alpha = a(0.98)
        self.gamma_max, self.q, self.gmax = 1000.0, 0.2, 10000.0
        self.gf1p5 = math.sqrt(math.pi) / 2.0
        # NP (OSMS)
        self.alphaCsmooth = a(0.7)
        self.alphaMax = a(0.96)
        self.alphaCmin = a(0.7)
        self.alphaMin_max_value = a(0.3)
        self.snrq = -incr / (0.064 * rate)
        self.betamax = a(0.8)
        self.invQeqMax, self.av = 0.5, 2.12
        Dtime = 8.0 * 12.0 * 128.0 / 8000.0
        U = 8
        V = int(0.5 + Dtime * rate / (U * incr))
        V = max(V, 4)
        U = int(0.5 + Dtime * rate / (V * incr))
        U = max(U, 1)
        self.U, self.V, self.D = U, V, U * V
        self.MofD = _interp_m(self.D)
        self.MofV = _interp_m(V)
        self.invQbar_points = (0.03, 0.05, 0.06)
        span = 12.0 * 128 / 8000
        self.nsmax = [10.0 ** (10.0 * math.log10(r) / span / 10.0 * V * incr / rate) for r in (8.0, 4.0, 2.0, 1.2)]
        # NPS (MMSE)
        self.alpha_pow = a(0.8)
        self.alpha_Pbar = a(0.9)
        self.epsH1 = 10.0 ** 1.5
        self.epsH1r = self.epsH1 / (1.0 + self.epsH1)
        # AE
        self.zetaThresh, self.psi = 0.75, 10.0

    def reset(self):
        m = self.msize
        self.inbuf = np.zeros(self.fsize)
        self.outbuf = np.zeros(self.fsize)
        self.pending = np.zeros(0)
        self.out_q = np.zeros(0)
        self.started = False
        self.prev_mask = np.ones(m)
        self.prev_gamma = np.ones(m)
        # NP
        self.p = np.zeros(m)
        self.sigma2N = np.zeros(m)
        self.pbar = np.zeros(m)
        self.p2bar = np.zeros(m)
        self.actmin = np.full(m, _BIG)
        self.actmin_sub = np.full(m, _BIG)
        self.lmin_flag = np.zeros(m, bool)
        self.pmin_u = np.zeros(m)
        self.actminbuff = np.full((self.U, m), _BIG)
        self.alphaC = 1.0
        self.subwc = self.V
        self.amb_idx = 0
        # NPS
        self.nps_sigma2N = np.zeros(m)
        self.nps_Pbar = np.full(m, 0.5)

    def _starta(self, ly):
        """Brusskattningarna börjar från första ramens effekt (se modulens docstring)."""
        ly = np.maximum(ly, 1e-30)
        self.p[:] = ly
        self.sigma2N[:] = ly
        self.pbar[:] = ly
        self.p2bar[:] = ly * ly
        self.pmin_u[:] = ly
        self.nps_sigma2N[:] = ly
        self.started = True

    # ── NP::LambdaD (OSMS) ──
    def _lambda_d_osms(self, ly):
        p, s2 = self.p, self.sigma2N
        sum_prev_p = p.sum()
        sum_ly = ly.sum()
        sum_prev_s2 = s2.sum()
        f0 = p / s2 - 1.0
        alphaOptHat = 1.0 / (1.0 + f0 * f0)
        SNR = sum_prev_p / sum_prev_s2
        alphaMin = min(self.alphaMin_max_value, SNR ** self.snrq)
        alphaOptHat = np.maximum(alphaOptHat, alphaMin)
        f1 = sum_prev_p / sum_ly - 1.0
        alphaCtilda = 1.0 / (1.0 + f1 * f1)
        self.alphaC = self.alphaCsmooth * self.alphaC + (1.0 - self.alphaCsmooth) * max(alphaCtilda, self.alphaCmin)
        alphaHat = self.alphaMax * self.alphaC * alphaOptHat
        p = alphaHat * p + (1.0 - alphaHat) * ly
        self.p = p
        beta = np.minimum(self.betamax, alphaHat * alphaHat)
        self.pbar = beta * self.pbar + (1.0 - beta) * p
        self.p2bar = beta * self.p2bar + (1.0 - beta) * p * p
        varHat = self.p2bar - self.pbar * self.pbar
        invQeq = np.minimum(varHat / (2.0 * s2 * s2), self.invQeqMax)
        with np.errstate(divide="ignore"):
            Qeq = 1.0 / invQeq
        invQbar = float(invQeq.mean())
        bc = 1.0 + self.av * math.sqrt(max(invQbar, 0.0))
        with np.errstate(divide="ignore", invalid="ignore"):
            bmin = 1.0 + 2.0 * (self.D - 1.0) / ((Qeq - 2.0 * self.MofD) / (1.0 - self.MofD))
            bmin_sub = 1.0 + 2.0 * (self.V - 1.0) / ((Qeq - 2.0 * self.MofV) / (1.0 - self.MofV))
        f3 = p * bmin * bc
        k_mod = f3 < self.actmin
        self.actmin = np.where(k_mod, f3, self.actmin)
        self.actmin_sub = np.where(k_mod, p * bmin_sub * bc, self.actmin_sub)

        if self.subwc == self.V:
            if invQbar < self.invQbar_points[0]:
                nsm = self.nsmax[0]
            elif invQbar < self.invQbar_points[1]:
                nsm = self.nsmax[1]
            elif invQbar < self.invQbar_points[2]:
                nsm = self.nsmax[2]
            else:
                nsm = self.nsmax[3]
            self.lmin_flag &= ~k_mod
            self.actminbuff[self.amb_idx] = self.actmin
            self.pmin_u = self.actminbuff.min(axis=0)
            byt = self.lmin_flag & (self.actmin_sub < nsm * self.pmin_u) & (self.actmin_sub > self.pmin_u)
            self.pmin_u = np.where(byt, self.actmin_sub, self.pmin_u)
            self.actminbuff[:, byt] = self.actmin_sub[byt]
            self.lmin_flag[:] = False
            self.actmin[:] = _BIG
            self.actmin_sub[:] = _BIG
            self.amb_idx = (self.amb_idx + 1) % self.U
            self.subwc = 1
        else:
            if self.subwc > 1:
                self.lmin_flag |= k_mod
                ny = np.minimum(self.actmin_sub, self.pmin_u)
                self.sigma2N = np.where(k_mod, ny, self.sigma2N)
                self.pmin_u = np.where(k_mod, self.sigma2N, self.pmin_u)
            self.subwc += 1
        return np.maximum(self.sigma2N, 1e-30)

    # ── NPS::LambdaDs (MMSE) ──
    def _lambda_d_mmse(self, ly):
        s2 = self.nps_sigma2N
        with np.errstate(over="ignore"):
            PH1y = 1.0 / (1.0 + (1.0 + self.epsH1) * np.exp(-self.epsH1r * ly / s2))
        self.nps_Pbar = self.alpha_Pbar * self.nps_Pbar + (1.0 - self.alpha_Pbar) * PH1y
        PH1y = np.where(self.nps_Pbar > 0.99, np.minimum(PH1y, 0.99), PH1y)
        EN2y = (1.0 - PH1y) * ly + PH1y * s2
        self.nps_sigma2N = self.alpha_pow * s2 + (1.0 - self.alpha_pow) * EN2y
        return np.maximum(self.nps_sigma2N, 1e-30)

    # ── G::calc_gamma0/1/2 ──
    def _mask(self, ly, ld):
        gamma = np.minimum(ly / ld, self.gamma_max)
        eps_hat = (self.alpha * self.prev_mask * self.prev_mask * self.prev_gamma
                   + (1.0 - self.alpha) * np.maximum(gamma - 1.0, _EPS_FLOOR))
        if self.gain_method == "LINJAR":
            v = (eps_hat / (1.0 + eps_hat)) * gamma
            # exp(−v/2)·I0(v/2) = i0e(v/2), exp(−v/2)·I1(v/2) = i1e(v/2)
            mask = self.gf1p5 * np.sqrt(v) / gamma * ((1.0 + v) * i0e(0.5 * v) + v * i1e(0.5 * v))
            v2 = np.minimum(v, 700.0)
            eta = mask * mask * ly / ld
            eps = eta / (1.0 - self.q)
            witch = (1.0 - self.q) / self.q * np.exp(v2) / (1.0 + eps)
            mask = mask * (witch / (1.0 + witch))
            mask = np.minimum(mask, self.gmax)
        elif self.gain_method == "LOG":
            ehr = eps_hat / (1.0 + eps_hat)
            v = ehr * gamma
            with np.errstate(over="ignore"):
                mask = ehr * np.exp(np.minimum(700.0, 0.5 * exp1(v)))
            mask = np.minimum(mask, self.gmax)
        else:                                                # GAMMA (tränade tabeller)
            GG, GGS = _tabeller()
            eps_p = eps_hat / (1.0 - self.q)
            mask = _get_key(GG, gamma, eps_hat) * _get_key(GGS, gamma, eps_p)
        self.prev_gamma = gamma
        self.prev_mask = mask
        return mask

    # ── EMNR::aepf ──
    def _aepf(self, mask, ly):
        zeta = float((mask * mask * ly).sum() / max(ly.sum(), 1e-300))
        if zeta >= self.zetaThresh:
            return mask
        N = 1 + 2 * int(0.5 + self.psi * (1.0 - zeta / self.zetaThresh))
        n = N // 2
        if n == 0:
            return mask
        out = mask.copy()
        out[n:len(mask) - n] = np.convolve(mask, np.ones(N) / N, mode="valid")
        return out

    def _frame(self, X):
        ly = X.real ** 2 + X.imag ** 2
        if not self.started:
            self._starta(ly)
        ld = self._lambda_d_mmse(ly) if self.npe_method == "MMSE" else self._lambda_d_osms(ly)
        mask = self._mask(ly, ld)
        if self.ae_run:
            mask = self._aepf(mask, ly)
        return X * mask

    def process(self, a):
        x = np.concatenate((self.pending, np.asarray(a, np.float64)))
        out = []
        pos = 0
        while pos + self.incr <= len(x):
            self.inbuf = np.concatenate((self.inbuf[self.incr:], x[pos:pos + self.incr]))
            pos += self.incr
            Y = self._frame(np.fft.rfft(self.inbuf * self.win))
            y = np.fft.irfft(Y, self.fsize) * self.win * self.norm
            self.outbuf += y
            out.append(self.outbuf[:self.incr].copy())
            self.outbuf = np.concatenate((self.outbuf[self.incr:], np.zeros(self.incr)))
        self.pending = x[pos:]
        q = np.concatenate([self.out_q] + out) if out else self.out_q
        if len(q) < len(a):
            q = np.concatenate((np.zeros(len(a) - len(q)), q))
        self.out_q = q[len(a):]
        return q[:len(a)]
