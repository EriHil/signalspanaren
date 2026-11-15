"""Operativ sändarsignatur (RF-/signalsignatur) för Signalspanaren.

MVP: extrahera stabila mätvärden (+ valfri normaliserad spektralform) från
analysresultat, spara namngivna profiler och jämför mot nya signaler.

OBS: Via KiwiSDR/nätverk är detta en OPERATIV signatur (kanal/mottagar-DSP
påverkar), inte ett pålitligt hårdvarufingeravtryck. Robust hårdvaru-
fingerprinting kräver lokalt rått I/Q + kalibrering/validering.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import uuid
from datetime import datetime, timezone

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None


DB_NAME = "sandarsignaturer.json"


def _iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _f(v):
    try:
        if v is None:
            return None
        return float(v)
    except Exception:
        return None


def _i(v):
    try:
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def reliability_for_source(src):
    """Klassificera hur signaturen bör tolkas utifrån källa."""
    try:
        name = (getattr(src, "name", "") or "").lower()
        kind = (getattr(src, "kind", "") or "").lower()
        s = f"{kind} {name} {type(src).__name__}".lower()
    except Exception:
        s = ""
    if "kiwi" in s:
        return "operativ_kiwi", ["kiwi_operativ_signatur"]
    if "rtl" in s or "tcp" in s or "file" in s or "iq" in s:
        # Lokal/direkt källa kan vara bättre, men rå-I/Q-fingerprinting är inte
        # automatiskt bevisat här; markera som operativ/experimentell.
        return "operativ_lokal", ["operativ_signatur"]
    if src is None:
        return "operativ", ["okand_kalla"]
    return "operativ", ["operativ_signatur"]


def source_meta(src):
    meta = {"kind": None, "addr": None, "name": None}
    try:
        meta["kind"] = getattr(src, "kind", None)
        meta["addr"] = getattr(src, "addr", None) or getattr(src, "host", None)
        meta["name"] = getattr(src, "name", None)
    except Exception:
        pass
    rel, warnings = reliability_for_source(src)
    meta["reliability"] = rel
    meta["warnings"] = warnings
    return meta


def _pick_shift(r):
    for k in ("shift", "fi_shift", "tonavstand", "fsk_shift", "shift_hz"):
        v = _f(r.get(k))
        if v is not None and v > 0:
            return v
    # FSK-peakar kan ge uppskattning
    peaks = r.get("fi_peaks")
    if peaks and len(peaks) >= 2:
        try:
            vals = sorted(abs(float(x)) for x in peaks)
            if len(vals) >= 2:
                return float(vals[-1] - vals[0])
        except Exception:
            pass
    return None


def extract_features(r, ctx=None):
    """Extrahera stabila, normaliserbara features från analysresultat-dict."""
    if not isinstance(r, dict):
        return None
    fam = r.get("fam") or (r.get("visad") or {}).get("fam")
    vis = r.get("visad") or {}
    klass = vis.get("text") or vis.get("klass") or r.get("klass")
    if not fam or fam == "BRUS":
        return None
    ctx = ctx or {}
    feat = {
        "fam": fam,
        "klass": klass,
        "baud": _f(r.get("baud")),
        "shift_hz": _pick_shift(r),
        "occ_bw_hz": _f(r.get("occ_bw") or r.get("bw") or r.get("occ")),
        "toner": _i(r.get("toner")),
        "ram_ms": _f(r.get("ram_ms") or r.get("ram")),
        "ljud_mitt_hz": _f(r.get("ljud_mitt")),
        "env_var": _f(r.get("ljudvariation") if r.get("ljudvariation") is not None else r.get("env")),
        "f_mid_hz": _f(r.get("f_mid")),
        "snr_db": _f(r.get("snr")),
    }
    # Ta bort None-tunga fält sparsamt men behåll struktur
    return feat


def make_vector(spec=None, n=96):
    """Normaliserad spektralform-vektor (liten, jämförbar)."""
    if np is None or spec is None:
        return None
    try:
        v = np.asarray(spec, dtype=np.float64)
        if v.ndim != 1 or v.size < 8:
            return None
        # resampla till fast längd
        x_old = np.linspace(0.0, 1.0, v.size)
        x_new = np.linspace(0.0, 1.0, int(n))
        v = np.interp(x_new, x_old, v)
        med = float(np.median(v))
        v = v - med
        p95 = float(np.percentile(v, 95))
        scale = max(p95, float(np.std(v)), 1e-6)
        v = np.clip(v / scale, -3.0, 6.0)
        return [round(float(x), 4) for x in v]
    except Exception:
        return None


def _hink(v, steg):
    """Logaritmisk hink: värden inom ungefär ±steg/2 (andel) hamnar i samma hink."""
    v = _f(v)
    if v is None or v <= 0:
        return None
    return int(round(math.log(v) / math.log(1.0 + steg)))


def stabil_nyckel(features):
    """De mätvärden som beskriver sändningen och står still mellan analysstegen, grovt avrundade.
    SNR, läget i kanalen, ljudmitt (beror på avstämningen), envelopvariation och spektrumform är inte
    med: de ändras från steg till steg och gav ett nytt ID varje gång."""
    f = features or {}
    shift = _f(f.get("shift_hz"))
    return {
        "fam": f.get("fam"),
        "baud": _hink(f.get("baud"), 0.03),
        "shift": None if shift is None else int(round(shift / 25.0)),
        "bw": _hink(f.get("occ_bw_hz"), 0.25),
        "toner": _i(f.get("toner")),
        "ram": _hink(f.get("ram_ms"), 0.03),
    }


def signature_id(features, vector=None):
    """Kort ID för signalens slag. Samma sändning ger samma ID steg efter steg (se stabil_nyckel).
    vector tas emot för bakåtkompatibilitet men ingår inte."""
    try:
        raw = json.dumps(stabil_nyckel(features), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:16]
    except Exception:
        return uuid.uuid4().hex[:16]


class Utjamnare:
    """Stadiga mätvärden för en och samma signal. Ett enskilt analyssteg fladdrar (bandbredden hoppar,
    baud och ramperiod syns bara ibland), så ID och jämförelse räknas på medianen över de senaste stegen.
    Ett värde som redan visats ligger kvar tills medianen flyttat sig tydligt (hysteres) – annars byts
    ID:t varje gång medianen råkar ligga på en hinkgräns. Börja om (nollstall) när analysen byter mål."""

    NYCKLAR = (("baud", 0.03, 0.0), ("shift_hz", 0.0, 25.0), ("occ_bw_hz", 0.25, 0.0), ("ram_ms", 0.03, 0.0),
               ("ljud_mitt_hz", 0.0, 150.0))
    MIN_STEG = 5

    def __init__(self, langd=15):
        self.hist = []
        self.langd = int(langd)
        self.hallna = {}

    def nollstall(self):
        self.hist = []
        self.hallna = {}

    def mata(self, features):
        """Lägg till ett stegs mätvärden. Returnerar utjämnade mätvärden, eller None tills det finns
        MIN_STEG steg."""
        if not features:
            return None
        self.hist.append(features)
        del self.hist[:-self.langd]
        if len(self.hist) < self.MIN_STEG:
            return None
        n = len(self.hist)
        fam = [h.get("fam") for h in self.hist]
        ut = dict(self.hist[-1])
        ut["fam"] = max(set(fam), key=fam.count)
        klass = [h.get("klass") for h in self.hist if h.get("fam") == ut["fam"]]
        ut["klass"] = klass[-1] if klass else ut.get("klass")
        for key, rel, absolut in self.NYCKLAR:
            vals = sorted(v for v in (_f(h.get(key)) for h in self.hist) if v is not None and v > 0)
            med = vals[len(vals) // 2] if len(vals) >= 0.6 * n else None
            gammal = self.hallna.get(key)
            if med is not None and gammal is not None and abs(med - gammal) <= max(absolut, rel * gammal):
                med = gammal                       # inom toleransen: behåll det visade värdet
            elif med is None and gammal is not None and len(vals) >= 0.3 * n:
                med = gammal                       # syns fortfarande ibland: släpp inte värdet än
            self.hallna[key] = med
            ut[key] = med
        toner = [t for t in (_i(h.get("toner")) for h in self.hist) if t]
        ut["toner"] = max(set(toner), key=toner.count) if len(toner) >= 0.6 * n else None
        for key in ("snr_db", "env_var", "f_mid_hz"):
            vals = sorted(v for v in (_f(h.get(key)) for h in self.hist) if v is not None)
            ut[key] = vals[len(vals) // 2] if vals else None
        return ut


def _rel_close(a, b, rel=0.15, abs_tol=0.0):
    if a is None or b is None:
        return None
    try:
        d = abs(float(a) - float(b))
        tol = max(float(abs_tol), rel * max(abs(float(a)), abs(float(b)), 1e-9))
        return max(0.0, 1.0 - d / (tol * 3.0))
    except Exception:
        return None


def score_match(feat, prof_feat):
    """Heuristisk likhet 0..1. Kräver samma modulationsfamilj för stark träff."""
    if not feat or not prof_feat:
        return 0.0, ["saknar_data"]
    reasons = []
    fam_a, fam_b = feat.get("fam"), prof_feat.get("fam")
    fam_s = 1.0 if fam_a and fam_b and fam_a == fam_b else (0.4 if fam_a and fam_b else 0.0)
    if fam_a != fam_b:
        reasons.append("annan_fam")
    parts = []
    weights = []
    for key, rel, atol, w in [
        ("baud", 0.12, 2.0, 2.0),
        ("shift_hz", 0.10, 12.0, 2.0),
        ("occ_bw_hz", 0.20, 40.0, 1.5),
        ("toner", 0.0, 1.0, 1.0),
        ("ram_ms", 0.15, 5.0, 0.8),
        ("ljud_mitt_hz", 0.20, 150.0, 0.5),
    ]:
        s = _rel_close(feat.get(key), prof_feat.get(key), rel=rel, abs_tol=atol)
        if s is not None:
            parts.append(s)
            weights.append(w)
    param_s = (sum(p * w for p, w in zip(parts, weights)) / sum(weights)) if weights else 0.5
    score = 0.45 * fam_s + 0.55 * param_s
    return float(max(0.0, min(1.0, score))), reasons


def vector_score(v1, v2):
    if not v1 or not v2 or np is None or len(v1) != len(v2):
        return None
    try:
        a = np.asarray(v1, dtype=np.float64)
        b = np.asarray(v2, dtype=np.float64)
        na = float(np.linalg.norm(a))
        nb = float(np.linalg.norm(b))
        if na < 1e-9 or nb < 1e-9:
            return None
        cos = float(np.dot(a, b) / (na * nb))
        return max(0.0, min(1.0, (cos + 1.0) / 2.0))
    except Exception:
        return None


class SignaturDB:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, DB_NAME)
        self.data = {"version": 1, "profiles": []}
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("profiles"), list):
                self.data = {"version": d.get("version", 1), "profiles": d["profiles"]}
        except FileNotFoundError:
            pass
        except Exception:
            # Skada i fil: behåll tom DB i minnet, skriv inte över förrän explicit spara
            pass

    def save(self):
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    @property
    def profiles(self):
        return self.data.setdefault("profiles", [])

    def add_profile(self, name, result, ctx=None, spec=None, features=None):
        """features: utjämnade mätvärden (Utjamnare) – annars tas de ur det enskilda analyssteget."""
        ctx = ctx or {}
        features = features or extract_features(result, ctx)
        if not features:
            return None, "Ingen användbar signal att spara (behöver analysresultat, inte brus)."
        vec = make_vector(spec)
        vector = {"type": "op_v1", "norm_psd": vec} if vec else None
        src = ctx.get("source")
        smeta = source_meta(src)
        now = _iso_now()
        prof = {
            "id": uuid.uuid4().hex,
            "name": (name or "").strip() or f"{features.get('fam')} {ctx.get('freq_hz') and round(ctx['freq_hz']) or ''}".strip(),
            "created": now,
            "updated": now,
            "notes": (ctx.get("notes") or "").strip(),
            "source": smeta,
            "context": {
                "freq_hz": _f(ctx.get("freq_hz")),
                "mode": ctx.get("mode"),
                "bw_hz": _f(ctx.get("bw_hz")),
                "snr_db": features.get("snr_db"),
            },
            "features": features,
            "vector": vector,
            "quality": {"snr_db": features.get("snr_db"), "warnings": smeta.get("warnings", [])},
        }
        prof["sig_id"] = signature_id(features, vector)
        self.profiles.append(prof)
        self.save()
        return prof, None

    def delete_profile(self, profile_id):
        n = len(self.profiles)
        self.data["profiles"] = [p for p in self.profiles if p.get("id") != profile_id]
        if len(self.data["profiles"]) != n:
            self.save()
            return True
        return False

    FREKV_TOL_HZ = 300.0       # en sparad sändare känns bara igen på sin frekvens (± detta eller halva bredden)

    def match(self, result, ctx=None, spec=None, top=3, min_score=0.55, features=None):
        """Jämför signalen med de sparade sändarna. En profil räknas bara på sin egen frekvens: utan
        baud/shift (t.ex. SSB-tal) liknar alla sändningar av samma slag varandra, så frekvensen är det som
        skiljer dem åt. Returnerar (sig, träffar); sig["sig_id"] är den igenkända sändarens ID, annars None.
        features: utjämnade mätvärden (Utjamnare) – annars tas de ur det enskilda analyssteget."""
        ctx = ctx or {}
        features = features or extract_features(result, ctx)
        if not features:
            return None, []
        vec = make_vector(spec)
        f_nu = _f(ctx.get("freq_hz"))
        matches = []
        for p in self.profiles:
            pf = p.get("features") or {}
            f_prof = _f((p.get("context") or {}).get("freq_hz"))
            df = None
            if f_nu is not None and f_prof is not None:
                df = f_nu - f_prof
                bredd = max(_f(features.get("occ_bw_hz")) or 0.0, _f(pf.get("occ_bw_hz")) or 0.0)
                if abs(df) > max(self.FREKV_TOL_HZ, 0.5 * bredd):
                    continue
            s, reasons = score_match(features, pf)
            vs = vector_score(vec, (p.get("vector") or {}).get("norm_psd")) if vec else None
            if vs is not None:
                s = 0.7 * s + 0.3 * vs
            if s >= min_score:
                matches.append({
                    "profile_id": p.get("id"),
                    "sig_id": p.get("sig_id"),
                    "name": p.get("name"),
                    "score": round(float(s), 3),
                    "df_hz": None if df is None else round(df, 1),
                    "reasons": reasons,
                    "reliability": (p.get("source") or {}).get("reliability"),
                })
        matches.sort(key=lambda m: m["score"], reverse=True)
        sm = source_meta(ctx.get("source"))
        sig = {
            "sig_v": 2,
            "sig_id": matches[0]["sig_id"] if matches else None,
            "reliability": sm.get("reliability"),
            "warnings": sm.get("warnings"),
            "features": {k: v for k, v in features.items() if v is not None},
        }
        if matches:
            sig["match"] = matches[0]
        return sig, matches[:top]


class Igenkanning:
    """Stadig igenkänning av sparade sändare för signalanalysens panel. ID och namn visas bara när en
    sparad sändare känns igen, och visningen står still: en träff ska ha legat överst IN steg i rad innan
    den visas, och den ligger kvar tills den saknats UT steg i rad. Likheten avrundas till hela 5 %."""
    IN = 3
    UT = 6

    def __init__(self, db):
        self.db = db
        self.utj = Utjamnare()
        self.nollstall()

    def nollstall(self):
        self.utj.nollstall()
        self.stabila = None        # utjämnade mätvärden (används också när en signatur sparas)
        self.visad = None          # träffen som visas just nu
        self._kand, self._kand_n, self._miss = None, 0, 0

    def steg(self, result, ctx=None, spec=None):
        """Ett analyssteg. Returnerar (läge, sig): läge är "mater", "ingen" eller "traff"."""
        ft = extract_features(result, ctx)
        if ft:
            self.stabila = self.utj.mata(ft) or self.stabila
        sig, matches = (None, [])
        if ft and self.stabila:
            sig, matches = self.db.match(None, ctx=ctx, spec=spec, features=self.stabila)
        topp = matches[0] if matches else None
        pid = topp["profile_id"] if topp else None
        if pid != self._kand:
            self._kand, self._kand_n = pid, 0
        if pid:
            self._kand_n += 1
        v = self.visad
        if v is not None and not any(p.get("id") == v["profile_id"] for p in self.db.profiles):
            v = None                                   # profilen har tagits bort
        if v is None:
            if topp and self._kand_n >= self.IN:
                v, self._miss = dict(topp), 0
        else:
            samma = next((m for m in matches if m["profile_id"] == v["profile_id"]), None)
            if samma is not None:
                self._miss = 0
                v["df_hz"] = samma["df_hz"]
                if abs(samma["score"] - v["score"]) >= 0.05:
                    v["score"] = samma["score"]
                if topp["profile_id"] != v["profile_id"] and self._kand_n >= self.UT:
                    v = dict(topp)                     # en annan sparad sändare passar stadigt bättre
            else:
                self._miss += 1
                if topp and self._kand_n >= self.IN:
                    v, self._miss = dict(topp), 0
                elif self._miss >= self.UT:
                    v = None
        if v is not None:
            v["score"] = round(round(v["score"] * 20) / 20, 2)
        self.visad = v
        sm = source_meta((ctx or {}).get("source"))
        ut = {"sig_v": 2, "sig_id": v["sig_id"] if v else None, "reliability": sm.get("reliability"),
              "warnings": sm.get("warnings"),
              "features": {k: x for k, x in (self.stabila or ft or {}).items() if x is not None}}
        if v:
            ut["match"] = v
        if v:
            return "traff", ut
        return ("ingen" if self.stabila else "mater"), ut
