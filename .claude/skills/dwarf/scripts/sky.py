"""Target lookup and visibility, with no third-party astronomy packages.

Names resolve from the bundled Messier table (messier.json, J2000 from CDS
Sesame), then a local cache, then CDS Sesame online (SIMBAD/NED/VizieR).
Positions are J2000, which is what the DWARF GOTO takes (Astro Dwarf sends
J2000 too). Alt/az ignore precession and refraction: good to about half a
degree, plenty for "is it up, and when is it highest".
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent

SOLAR = {"mercury": 1, "venus": 2, "mars": 3, "jupiter": 4, "saturn": 5,
         "uranus": 6, "neptune": 7, "moon": 8, "sun": 9}


def _messier() -> dict:
    try:
        return json.loads((HERE / "messier.json").read_text())["objects"]
    except (OSError, ValueError, KeyError):
        return {}


def normalize(name: str) -> str:
    text = re.sub(r"\s+", " ", name.strip())
    m = re.match(r"^(m|messier)\s*(\d{1,3})$", text, re.I)
    if m:
        return f"M{int(m.group(2))}"
    m = re.match(r"^(ngc|ic)\s*(\d+)$", text, re.I)
    if m:
        return f"{m.group(1).upper()} {int(m.group(2))}"
    return text


def resolve(name: str, cache_file: Path | None = None) -> dict:
    """Return {name, ra_hours, dec_deg, source, ...} or raise LookupError."""
    key = normalize(name)
    if key.lower() in SOLAR:
        return {"name": key.capitalize(), "solar_index": SOLAR[key.lower()], "source": "solar system"}
    messier = _messier()
    if key in messier:
        o = messier[key]
        return {"name": key + (f" ({o['name']})" if o.get("name") else ""), "ra_hours": o["ra_deg"] / 15,
                "dec_deg": o["dec_deg"], "source": "bundled Messier table"}
    for mid, o in messier.items():
        if o.get("name") and o["name"].lower() == key.lower():
            return {"name": f"{mid} ({o['name']})", "ra_hours": o["ra_deg"] / 15,
                    "dec_deg": o["dec_deg"], "source": "bundled Messier table"}
    cache = {}
    if cache_file and cache_file.exists():
        try:
            cache = json.loads(cache_file.read_text())
        except ValueError:
            cache = {}
    if key.lower() in cache:
        return {**cache[key.lower()], "source": "local cache (from Sesame)"}
    hit = sesame(key)
    if not hit:
        raise LookupError(f"Could not resolve {name!r} (offline Messier table and CDS Sesame)")
    if cache_file:
        cache[key.lower()] = hit
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(cache, indent=1))
    return {**hit, "source": "CDS Sesame"}


def sesame(name: str) -> dict | None:
    from urllib.parse import quote
    url = f"https://cds.unistra.fr/cgi-bin/nph-sesame/-oI/SNV?{quote(name)}"
    try:
        out = subprocess.run(["curl", "-sL", "-m", "20", url], capture_output=True, text=True,
                             timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"^%J\s+([\d.]+)\s+([+-][\d.]+)", out, re.M)
    if not m:
        return None
    ident = re.search(r"^%I\.0\s+(.+)$", out, re.M)
    main = re.sub(r"\s+", " ", ident.group(1)).strip() if ident else name
    return {"name": main if main.lower() == name.lower() else f"{name} ({main})",
            "ra_hours": float(m.group(1)) / 15, "dec_deg": float(m.group(2))}


# ---------------------------------------------------------------- coordinates

def parse_ra(text: str) -> float:
    """Hours from '5.588', '5:35:17', '5h35m17s' or '83.82d' (degrees)."""
    t = text.strip().lower()
    if t.endswith("d"):
        return float(t[:-1]) / 15
    parts = [p for p in re.split(r"[:hms\s]+", t) if p]
    if len(parts) == 1:
        return float(parts[0])
    h, m, s = (float(x) for x in (parts + ["0", "0"])[:3])
    return h + m / 60 + s / 3600


def parse_dec(text: str) -> float:
    t = text.strip().lower().replace("°", ":").replace("'", ":").replace('"', "")
    sign = -1 if t.startswith("-") else 1
    parts = [p for p in re.split(r"[:dms\s+-]+", t) if p]
    if len(parts) == 1:
        return float(text)
    d, m, s = (float(x) for x in (parts + ["0", "0"])[:3])
    return sign * (abs(d) + m / 60 + s / 3600)


def _jd(when: datetime) -> float:
    return when.timestamp() / 86400.0 + 2440587.5


def lst_deg(when: datetime, lon: float) -> float:
    d = _jd(when) - 2451545.0
    gmst = 280.46061837 + 360.98564736629 * d
    return (gmst + lon) % 360


def alt_az(ra_hours: float, dec_deg: float, lat: float, lon: float, when: datetime) -> tuple[float, float]:
    ha = math.radians((lst_deg(when, lon) - ra_hours * 15) % 360)
    dec, la = math.radians(dec_deg), math.radians(lat)
    alt = math.asin(math.sin(dec) * math.sin(la) + math.cos(dec) * math.cos(la) * math.cos(ha))
    az = math.atan2(-math.sin(ha) * math.cos(dec),
                    math.sin(dec) * math.cos(la) - math.cos(dec) * math.sin(la) * math.cos(ha))
    return math.degrees(alt), math.degrees(az) % 360


def sun_radec(when: datetime) -> tuple[float, float]:
    """Low-precision Sun position (about 0.01 deg)."""
    n = _jd(when) - 2451545.0
    L = math.radians((280.460 + 0.9856474 * n) % 360)
    g = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = L + math.radians(1.915) * math.sin(g) + math.radians(0.020) * math.sin(2 * g)
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    return (math.degrees(ra) % 360) / 15, math.degrees(dec)


def compass(az: float) -> str:
    return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((az + 22.5) // 45) % 8]


def visibility(ra_hours: float, dec_deg: float, lat: float, lon: float, tz: str = "UTC",
               hours: int = 14) -> dict:
    """Altitude now, sky darkness, and the best dark-sky hour in the next `hours`."""
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz)
    except Exception:
        zone = timezone.utc
    now = datetime.now(timezone.utc)
    alt, az = alt_az(ra_hours, dec_deg, lat, lon, now)
    s_alt, _ = alt_az(*sun_radec(now), lat, lon, now)
    best = None
    dark_hours = []
    for i in range(0, hours * 4 + 1):
        t = now + timedelta(minutes=15 * i)
        sa, _ = alt_az(*sun_radec(t), lat, lon, t)
        if sa > -12:            # brighter than nautical twilight: skip
            continue
        a, z = alt_az(ra_hours, dec_deg, lat, lon, t)
        dark_hours.append(t)
        if best is None or a > best[1]:
            best = (t, a, z)
    out = {
        "alt_deg": round(alt, 1), "az_deg": round(az, 1), "direction": compass(az),
        "above_horizon": alt > 0, "sun_alt_deg": round(s_alt, 1),
        "sky": "night" if s_alt < -18 else "twilight" if s_alt < -6 else "dusk/dawn" if s_alt < 0 else "day",
        "max_alt_deg": round(90 - abs(lat - dec_deg), 1),
    }
    if best:
        out["best_dark_time"] = best[0].astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")
        out["best_dark_alt_deg"] = round(best[1], 1)
        out["best_dark_direction"] = compass(best[2])
    if dark_hours:
        out["dark_from"] = dark_hours[0].astimezone(zone).strftime("%H:%M")
    return out
