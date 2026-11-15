"""Pejl (KiwiSDR TDoA) – Fas 1: lokal logg/import/export, ingen nätautomation.

Lagrar TDoA-förberedelser/resultat som JSONL i STATE_DIR. Resultat kan anges
manuellt (handoff-flöde) eller importeras. Nätverksanrop mot Kiwi/TDoA görs
inte i Fas 1.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone


LOG_NAME = "pejl_tdoa.jsonl"
CACHE_NAME = "pejl_mottagare_cache.json"


def _iso_now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _f(v):
    try:
        if v is None or v == "":
            return None
        return float(v)
    except Exception:
        return None


def parse_latlon(text):
    """Parsa 'lat,lon' eller 'lat lon'. Returnerar (lat,lon) eller (None,None)."""
    if not text:
        return None, None
    m = re.findall(r"[-+]?\d+(?:\.\d+)?", str(text))
    if len(m) >= 2:
        try:
            lat, lon = float(m[0]), float(m[1])
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                return lat, lon
        except Exception:
            pass
    return None, None


def osm_uri(lat, lon, label=None):
    return f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=10/{lat:.6f}/{lon:.6f}"


HANDOFF_PLACEHOLDERS = (
    "{freq_hz} {freq_khz} {freq_mhz} {mode} {passband_hz} {label} "
    "{receivers} {receiver_hosts} {receiver_names} {my_pos} {listening_kiwi}"
)


def handoff_summary(entry):
    tgt = entry.get("target") or {}
    src = entry.get("source_context") or {}
    rxs = [r for r in (entry.get("receivers") or []) if r.get("selected", True)]
    pb = tgt.get("passband_hz")
    lines = [
        "Pejl/TDoA handoff (verifiera TDoA-gränssnitt och ToS innan användning)",
        f"Frekvens: {tgt.get('freq_hz')} Hz ({(tgt.get('freq_hz') or 0)/1e6:.6f} MHz)",
        f"Läge: {tgt.get('mode') or ''}" + (f"  Passband: {pb} Hz" if pb is not None else ""),
        f"Etikett: {tgt.get('label') or ''}",
        f"Lyssnar-Kiwi: {src.get('listening_kiwi') or ''}",
        f"Min position: {src.get('my_pos') or ''}",
        f"Mottagare ({len(rxs)}):",
    ]
    for r in rxs:
        flags = [x for x, v in (("GPS", r.get("gps")), ("TDoA", r.get("tdoa"))) if v] or ["kapacitet okänd"]
        pos = f"{r.get('lat')},{r.get('lon')}" if r.get("lat") is not None else "ingen pos"
        lines.append(f"- {r.get('name') or r.get('url') or ''} | {r.get('url') or ''} | {pos} | {','.join(flags)}")
    lines.append("")
    lines.append("Tillgängliga platshållare för egen URL-mall: " + HANDOFF_PLACEHOLDERS)
    lines.append("Ingen URL-mall är förkonfigurerad. Ange bara en mall du har verifierat och får använda.")
    return "\n".join(lines)


def render_handoff_url(template, entry):
    """Rendera en användardefinierad URL-mall. Ingen hårdkodad TDoA-endpoint."""
    import urllib.parse
    tgt = entry.get("target") or {}
    src = entry.get("source_context") or {}
    rxs = [r for r in (entry.get("receivers") or []) if r.get("selected", True)]
    rxs_url = [r for r in rxs if r.get("url")]
    freq = tgt.get("freq_hz") or 0
    pb = tgt.get("passband_hz")
    def q(v):
        return urllib.parse.quote(str(v or ""))
    repl = {
        "{freq_hz}": str(int(freq) if float(freq).is_integer() else freq),
        "{freq_khz}": f"{float(freq) / 1000.0:.3f}".rstrip("0").rstrip("."),
        "{freq_mhz}": f"{float(freq) / 1e6:.6f}".rstrip("0").rstrip("."),
        "{mode}": q(tgt.get("mode") or ""),
        "{passband_hz}": q("" if pb is None else (int(pb) if float(pb).is_integer() else pb)),
        "{label}": q(tgt.get("label") or ""),
        "{my_pos}": q(src.get("my_pos") or ""),
        "{listening_kiwi}": q(src.get("listening_kiwi") or ""),
        "{receivers}": q(",".join((r.get("url") or "").strip() for r in rxs_url)),
        "{receiver_hosts}": q(",".join((urllib.parse.urlparse((r.get("url") or "").strip()).netloc or (r.get("url") or "").strip()) for r in rxs_url)),
        "{receiver_names}": q(",".join((r.get("name") or r.get("id") or "").strip() for r in rxs)),
    }
    url = template or ""
    for k, v in repl.items():
        url = url.replace(k, v)
    return url


def normalize_receiver(r):
    r = dict(r or {})
    lat, lon = _f(r.get("lat")), _f(r.get("lon"))
    if lat is None or lon is None:
        lat2, lon2 = parse_latlon(r.get("pos") or r.get("latlon") or "")
        lat, lon = lat if lat is not None else lat2, lon if lon is not None else lon2
    out = {
        "id": r.get("id") or uuid.uuid4().hex[:12],
        "url": (r.get("url") or "").strip(),
        "name": (r.get("name") or "").strip(),
        "lat": lat,
        "lon": lon,
        "gps": bool(r.get("gps")) if r.get("gps") is not None else None,
        "tdoa": bool(r.get("tdoa")) if r.get("tdoa") is not None else None,
        "enabled": bool(r.get("enabled", True)),
        "selected": bool(r.get("selected", False)),
        "notes": (r.get("notes") or "").strip(),
        "source": (r.get("source") or "manual").strip(),
        "updated": r.get("updated") or _iso_now(),
    }
    return out


def _local_xy(lat, lon, lat0, lon0):
    # enkel equirektangulär approximation (tillräcklig för geometri-varning)
    k = 111320.0
    x = (lon - lon0) * math.cos(math.radians(lat0)) * k
    y = (lat - lat0) * k
    return x, y


def geometry_warnings(receivers, min_receivers=3):
    """Heuristiska varningar för TDoA-mottagarval. Inte en full GDOP-beräkning."""
    rxs = [normalize_receiver(r) for r in (receivers or []) if (r or {}).get("selected", True)]
    rxs = [r for r in rxs if r.get("enabled", True)]
    # GPS/TDoA-kapabilitet
    warns = []
    usable = [r for r in rxs if r.get("lat") is not None and r.get("lon") is not None]
    if len(rxs) < min_receivers:
        warns.append(f"Få mottagare valda ({len(rxs)}). TDoA behöver oftast minst {min_receivers} lämpliga mottagare.")
    unknown_cap = [r for r in rxs if r.get("gps") is not True and r.get("tdoa") is not True]
    if unknown_cap:
        warns.append(f"{len(unknown_cap)} mottagare saknar bekräftad GPS/TDoA-kapabilitet – verifiera innan TDoA.")
    no_pos = [r for r in rxs if r.get("lat") is None or r.get("lon") is None]
    if no_pos:
        warns.append(f"{len(no_pos)} mottagare saknar position; de kan inte användas i geometri­bedömning.")
    if len(usable) >= 3:
        lat0 = sum(r["lat"] for r in usable) / len(usable)
        lon0 = sum(r["lon"] for r in usable) / len(usable)
        pts = [_local_xy(r["lat"], r["lon"], lat0, lon0) for r in usable]
        mx = sum(p[0] for p in pts) / len(pts)
        my = sum(p[1] for p in pts) / len(pts)
        cxx = sum((p[0]-mx)**2 for p in pts) / len(pts)
        cyy = sum((p[1]-my)**2 for p in pts) / len(pts)
        cxy = sum((p[0]-mx)*(p[1]-my) for p in pts) / len(pts)
        tr = cxx + cyy
        det = cxx * cyy - cxy * cxy
        # egenvärden 2x2
        disc = max(tr * tr - 4 * det, 0.0)
        s1 = (tr + math.sqrt(disc)) / 2.0
        s2 = (tr - math.sqrt(disc)) / 2.0
        if s1 > 1e-6:
            ratio = math.sqrt(max(s2, 0.0) / s1)
            if ratio < 0.15:
                warns.append("Dålig geometri: mottagarna ligger nästan på en linje (risk för stor osäkerhet/tvetydighet).")
            elif ratio < 0.30:
                warns.append("Svag geometri: begränsad spridning mellan mottagare.")
        span = max(max(abs(p[0]-mx), abs(p[1]-my)) for p in pts)
        if span < 5000:
            warns.append("Mottagarna ligger mycket nära varandra (<~5 km spridning) – dålig för TDoA.")
    if not warns and len(usable) >= 3:
        warns.append("Geometri ser grundläggande OK ut (heuristik). Verifiera GPS/TDoA-status och faktisk täckning.")
    return warns


class ReceiverCache:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, CACHE_NAME)
        self.data = {"version": 1, "receivers": []}
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("receivers"), list):
                self.data = {"version": d.get("version", 1), "receivers": [normalize_receiver(x) for x in d["receivers"]]}
        except FileNotFoundError:
            pass
        except Exception:
            pass

    def save(self):
        os.makedirs(self.state_dir, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    @property
    def receivers(self):
        return self.data.setdefault("receivers", [])

    def upsert(self, r):
        r = normalize_receiver(r)
        url = (r.get("url") or "").strip().lower().rstrip("/")
        rid = r.get("id")
        for i, ex in enumerate(self.receivers):
            exu = (ex.get("url") or "").strip().lower().rstrip("/")
            if (rid and ex.get("id") == rid) or (url and exu == url):
                ex = dict(ex)
                ex.update({k: v for k, v in r.items() if v is not None and v != "" or k in ("gps","tdoa","enabled","selected","lat","lon")})
                ex["id"] = ex.get("id") or rid
                ex["updated"] = _iso_now()
                self.receivers[i] = normalize_receiver(ex)
                self.save()
                return self.receivers[i]
        self.receivers.append(r)
        self.save()
        return r

    def delete(self, receiver_id=None, url=None):
        n = len(self.receivers)
        urlk = (url or "").strip().lower().rstrip("/")
        self.data["receivers"] = [r for r in self.receivers if not (
            (receiver_id and r.get("id") == receiver_id) or (urlk and (r.get("url") or "").strip().lower().rstrip("/") == urlk))]
        if len(self.data["receivers"]) != n:
            self.save()
            return True
        return False

    def selected(self):
        return [r for r in self.receivers if r.get("selected") and r.get("enabled", True)]


class PejlLog:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, LOG_NAME)

    def load_all(self):
        items = []
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        items.append(json.loads(line))
                    except Exception:
                        pass
        except FileNotFoundError:
            pass
        except Exception:
            pass
        return items

    def append(self, entry):
        os.makedirs(self.state_dir, exist_ok=True)
        entry = dict(entry)
        entry.setdefault("v", 1)
        entry.setdefault("id", uuid.uuid4().hex)
        entry.setdefault("created", _iso_now())
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return entry

    def make_entry(self, *, freq_hz=None, mode=None, passband_hz=None, label=None,
                   listening_kiwi=None, my_pos=None, notes=None, receivers=None,
                   status="prepared", method="kiwi_tdoa_handoff",
                   result_lat=None, result_lon=None, uncertainty_m=None,
                   quality=None, map_url=None, error=""):
        lat = _f(result_lat)
        lon = _f(result_lon)
        if (lat is None or lon is None) and (lat is not None or lon is not None):
            lat = lon = None
        if map_url is None and lat is not None and lon is not None:
            map_url = osm_uri(lat, lon)
        return {
            "v": 1,
            "id": uuid.uuid4().hex,
            "created": _iso_now(),
            "status": status,
            "target": {
                "freq_hz": _f(freq_hz),
                "mode": mode or "",
                "passband_hz": _f(passband_hz),
                "label": label or "",
            },
            "source_context": {
                "listening_kiwi": listening_kiwi or "",
                "my_pos": my_pos or "",
                "notes": notes or "",
            },
            "receivers": receivers or [],
            "request": {"method": method, "params": {}, "external_ref": ""},
            "result": {
                "lat": lat,
                "lon": lon,
                "uncertainty_m": _f(uncertainty_m),
                "quality": quality,
                "map_url": map_url or "",
                "raw": {},
            },
            "error": error or "",
        }


def import_receivers_text(text):
    """Importera mottagare från rader: URL[,namn[,lat,lon[,gps,tdoa]]].
    Returnerar (receivers, report). Striktare validering/rapport, men tolerant för vanliga format."""
    out = []
    report = {"lines": 0, "imported": 0, "skipped": 0, "warnings": []}
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        report["lines"] += 1
        parts = [p.strip() for p in line.split(",")]
        url = parts[0] if parts else ""
        if not (url.startswith("http://") or url.startswith("https://") or ":" in url):
            if len(parts) > 1 and (parts[1].startswith("http://") or parts[1].startswith("https://")):
                parts = [parts[1], parts[0]] + parts[2:]
                url = parts[0]
        url = (url or "").strip()
        name = parts[1].strip() if len(parts) > 1 else ""
        if not url and not name:
            report["skipped"] += 1
            report["warnings"].append(f"Rad {i}: saknar URL/namn, hoppad.")
            continue
        if url and not (url.startswith("http://") or url.startswith("https://")) and "." not in url and ":" not in url and not name:
            report["skipped"] += 1
            report["warnings"].append(f"Rad {i}: ser inte ut som mottagare (URL/namn otydligt), hoppad.")
            continue
        lat = lon = None
        gps = tdoa = None
        nums = []
        rest = parts[2:]
        for x in rest:
            xl = x.lower().strip()
            if xl in ("gps", "true", "ja", "yes") and gps is None:
                gps = True
            elif xl in ("nogps", "no", "false", "nej"):
                gps = False
            elif xl == "tdoa":
                tdoa = True
            elif xl == "notdoa":
                tdoa = False
            elif xl in ("1", "0") and len(nums) == 0 and len(rest) <= 2:
                # tvetydigt; tolka inte som lat/lon ensamt
                if xl == "1" and gps is None:
                    gps = True
            else:
                try:
                    nums.append(float(x))
                except Exception:
                    pass
        if len(nums) >= 2:
            a, b = nums[0], nums[1]
            if -90 <= a <= 90 and -180 <= b <= 180:
                lat, lon = a, b
            elif -90 <= b <= 90 and -180 <= a <= 180:
                lat, lon = b, a
                report["warnings"].append(f"Rad {i}: lat/lon verkade omvända, korrigerade.")
            else:
                report["warnings"].append(f"Rad {i}: ogiltig position ignorerad.")
        if url and not (url.startswith("http://") or url.startswith("https://")):
            if " " not in url and "." in url:
                url = "http://" + url
                report["warnings"].append(f"Rad {i}: lade till http:// för URL.")
            else:
                report["warnings"].append(f"Rad {i}: URL-format oklart, sparas som angiven.")
        out.append(normalize_receiver({"url": url, "name": name, "lat": lat, "lon": lon,
                                       "gps": gps, "tdoa": tdoa, "selected": True, "enabled": True,
                                       "source": "import"}))
        report["imported"] += 1
    return out, report


def export_receivers_csv(receivers):
    lines = ["url,name,lat,lon,gps,tdoa,enabled,selected,notes,source"]
    for r in receivers or []:
        def esc(v):
            s = "" if v is None else str(v)
            if any(c in s for c in ",\"\n"):
                s = '"' + s.replace('"', '""') + '"'
            return s
        lines.append(",".join(esc(r.get(k)) for k in ("url","name","lat","lon","gps","tdoa","enabled","selected","notes","source")))
    return "\n".join(lines) + "\n"


def export_receivers_text(receivers):
    lines = ["# Pejl mottagare: URL,namn,lat,lon,gps,tdoa"]
    for r in receivers or []:
        lat = "" if r.get("lat") is None else r.get("lat")
        lon = "" if r.get("lon") is None else r.get("lon")
        gps = "gps" if r.get("gps") else ("nogps" if r.get("gps") is False else "")
        tdoa = "tdoa" if r.get("tdoa") else ("notdoa" if r.get("tdoa") is False else "")
        parts = [r.get("url") or "", r.get("name") or ""]
        if lat != "" and lon != "": parts += [str(lat), str(lon)]
        flags = [x for x in (gps, tdoa) if x]
        if flags: parts += flags
        lines.append(",".join(str(p) for p in parts))
    return "\n".join(lines) + "\n"


def export_entries_jsonl(entries):
    return "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in (entries or []))


def import_entries_jsonl(text):
    items = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                items.append(obj)
        except Exception:
            pass
    return items
