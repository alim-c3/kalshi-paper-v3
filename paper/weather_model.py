"""Weather V2 model for the Kalshi 'weather' paper account (upgraded Dec 18, 2026).

Free, no-key public data only:
  - Open-Meteo Forecast API (batched):
      US (°F): NOAA HRRR 3km (gfs_hrrr), NBM (ncep_nbm_conus), ECMWF IFS 0.25, ICON Seamless
      EU (°C): ICON-D2 2.2km (icon_d2), ICON Seamless, ECMWF IFS 0.25, GFS Seamless
  - Open-Meteo Ensemble API (batched): GFS GEFS, ECMWF IFS 0.25 EPS, ICON EPS -> member spread
  - NWS api.weather.gov hourly forecast (US cities, parallel + cached)
  - aviationweather.gov METAR/ASOS (small batches of 5 stations to prevent 400-obs truncation)
      + monotonic daily observed max persisted on disk

Empirical calibration (35-day IEM NWS CLI backtest across 24 US stations, n=840):
  - All NWP models carry a cold bias relative to NWS CLI instantaneous airport highs.
  - Data-driven weights (heavier HRRR/ICON/ECMWF/NBM on same-day) + shrunk per-station CLI bias
    reduced out-of-sample MAE from 1.05F -> 0.82F and RMSE from 1.33F -> 1.07F.
  - Unvalidated upwind neighbor temp deltas are disabled by default (caused static elevation/microclimate bias).

Nothing here places orders.
"""
from __future__ import annotations

import logging
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("paper.weather.model")
UA = "kalshi-paper-weather-v2/2.0 (paper research; contact: none)"

# series -> settlement station + coordinates + unit ("F" for US CLI, "C" for EU Weather Company)
CITIES = {
    # 24 US Fahrenheit series (NWS CLI integer °F settlement)
    "KXHIGHNY":    {"city": "New York City", "cli": "CLINYC", "station": "KNYC", "lat": 40.7790, "lon": -73.9692, "tz": "America/New_York",    "unit": "F", "neighbors": ["KEWR", "KLGA", "KTEB", "KJFK"]},
    "KXHIGHCHI":   {"city": "Chicago",       "cli": "CLIMDW", "station": "KMDW", "lat": 41.7841, "lon": -87.7552, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KORD", "KPWK", "KDPA", "KLOT"]},
    "KXHIGHMIA":   {"city": "Miami",         "cli": "CLIMIA", "station": "KMIA", "lat": 25.7881, "lon": -80.3169, "tz": "America/New_York",    "unit": "F", "neighbors": ["KOPF", "KFLL", "KTMB"]},
    "KXHIGHAUS":   {"city": "Austin",        "cli": "CLIAUS", "station": "KAUS", "lat": 30.1831, "lon": -97.6806, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KEDC", "KGTU", "KHYI"]},
    "KXHIGHDEN":   {"city": "Denver",        "cli": "CLIDEN", "station": "KDEN", "lat": 39.8466, "lon": -104.6562, "tz": "America/Denver",     "unit": "F", "neighbors": ["KAPA", "KBJC", "KBKF"]},
    "KXHIGHLAX":   {"city": "Los Angeles",   "cli": "CLILAX", "station": "KLAX", "lat": 33.9382, "lon": -118.3866, "tz": "America/Los_Angeles", "unit": "F", "neighbors": ["KSMO", "KHHR", "KBUR", "KLGB"]},
    "KXHIGHPHIL":  {"city": "Philadelphia",  "cli": "CLIPHL", "station": "KPHL", "lat": 39.8733, "lon": -75.2268, "tz": "America/New_York",    "unit": "F", "neighbors": ["KPNE", "KLOM", "KILG", "KTTN"]},
    "KXHIGHTATL":  {"city": "Atlanta",       "cli": "CLIATL", "station": "KATL", "lat": 33.6297, "lon": -84.4422, "tz": "America/New_York",    "unit": "F", "neighbors": ["KPDK", "KFTY", "KMGE", "KRYY"]},
    "KXHIGHTBOS":  {"city": "Boston",        "cli": "CLIBOS", "station": "KBOS", "lat": 42.3606, "lon": -71.0097, "tz": "America/New_York",    "unit": "F", "neighbors": ["KOWD", "KBED", "KLWM"]},
    "KXHIGHTDAL":  {"city": "Dallas",        "cli": "CLIDFW", "station": "KDFW", "lat": 32.8974, "lon": -97.0220, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KDAL", "KADS", "KGPM", "KRBD"]},
    "KXHIGHTDC":   {"city": "Washington DC", "cli": "CLIDCA", "station": "KDCA", "lat": 38.8472, "lon": -77.0345, "tz": "America/New_York",    "unit": "F", "neighbors": ["KIAD", "KCGS", "KDAA"]},
    "KXHIGHTEWR":  {"city": "Newark",        "cli": "CLIEWR", "station": "KEWR", "lat": 40.6828, "lon": -74.1692, "tz": "America/New_York",    "unit": "F", "neighbors": ["KNYC", "KTEB", "KLGA", "KJFK"]},
    "KXHIGHTHOU":  {"city": "Houston",       "cli": "CLIHOU", "station": "KHOU", "lat": 29.6458, "lon": -95.2821, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KEFD", "KSGR", "KDWH", "KCXO"]},
    "KXHIGHTLV":   {"city": "Las Vegas",     "cli": "CLILAS", "station": "KLAS", "lat": 36.0719, "lon": -115.1634, "tz": "America/Los_Angeles", "unit": "F", "neighbors": ["KVGT", "KHND", "KBVU"]},
    "KXHIGHTMIN":  {"city": "Minneapolis",   "cli": "CLIMSP", "station": "KMSP", "lat": 44.8852, "lon": -93.2313, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KSTP", "KFCM", "KMIC", "KANE"]},
    "KXHIGHTNOLA": {"city": "New Orleans",   "cli": "CLIMSY", "station": "KMSY", "lat": 29.9974, "lon": -90.2777, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KNEW", "KNBG", "KHDC"]},
    "KXHIGHTOKC":  {"city": "Oklahoma City", "cli": "CLIOKC", "station": "KOKC", "lat": 35.3843, "lon": -97.6003, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KPWA", "KOUN", "KTIK"]},
    "KXHIGHTPHX":  {"city": "Phoenix",       "cli": "CLIPHX", "station": "KPHX", "lat": 33.4278, "lon": -112.0037, "tz": "America/Phoenix",    "unit": "F", "neighbors": ["KDVT", "KSDL", "KCHD"]},
    "KXHIGHTSAN":  {"city": "San Diego",     "cli": "CLISAN", "station": "KSAN", "lat": 32.7364, "lon": -117.1973, "tz": "America/Los_Angeles", "unit": "F", "neighbors": ["KMYF", "KSEE"]},
    "KXHIGHTSATX": {"city": "San Antonio",   "cli": "CLISAT", "station": "KSAT", "lat": 29.5443, "lon": -98.4839, "tz": "America/Chicago",     "unit": "F", "neighbors": ["KSSF", "KRND", "KBAZ"]},
    "KXHIGHTSDF":  {"city": "Louisville",    "cli": "CLISDF", "station": "KSDF", "lat": 38.1774, "lon": -85.7308, "tz": "America/New_York",    "unit": "F", "neighbors": ["KLOU", "KJVY"]},
    "KXHIGHTSEA":  {"city": "Seattle",       "cli": "CLISEA", "station": "KSEA", "lat": 47.4447, "lon": -122.3144, "tz": "America/Los_Angeles", "unit": "F", "neighbors": ["KBFI", "KRNT", "KPAE"]},
    "KXHIGHTSFO":  {"city": "San Francisco", "cli": "CLISFO", "station": "KSFO", "lat": 37.6196, "lon": -122.3656, "tz": "America/Los_Angeles", "unit": "F", "neighbors": ["KOAK", "KSQL"]},
    "KXHIGHTTTN":  {"city": "Trenton",       "cli": "CLITTN", "station": "KTTN", "lat": 40.2768, "lon": -74.8159, "tz": "America/New_York",    "unit": "F", "neighbors": ["KPNE", "KILG", "KPHL"]},
    # 4 European Celsius series (The Weather Company 0.1°C settlement)
    "KXHIGHCEBBR": {"city": "Brussels",      "cli": "EBBR",   "station": "EBBR", "lat": 50.9014, "lon": 4.4844,   "tz": "Europe/Brussels",     "unit": "C", "neighbors": []},
    "KXHIGHCLSGG": {"city": "Geneva",        "cli": "LSGG",   "station": "LSGG", "lat": 46.2381, "lon": 6.1090,   "tz": "Europe/Zurich",       "unit": "C", "neighbors": []},
    "KXHIGHCEDDB": {"city": "Berlin",        "cli": "EDDB",   "station": "EDDB", "lat": 52.3667, "lon": 13.5033,  "tz": "Europe/Berlin",       "unit": "C", "neighbors": []},
    "KXHIGHCEHAM": {"city": "Amsterdam",     "cli": "EHAM",   "station": "EHAM", "lat": 52.3086, "lon": 4.7639,   "tz": "Europe/Amsterdam",    "unit": "C", "neighbors": []},
}
for _c in CITIES.values():
    _c["neighbors"] = sorted(set(_c["neighbors"]) - {_c["station"]})

# Empirical shrunk per-station warm bias (CLI actual - V2 weighted blend) from 35-day IEM CLI backtest (Nov 13 - Dec 17, 2026)
# Shrinkage: n / (n + 10) * mean_error, capped at +/- 2.5F. EU stations default to 0.0C until EU history is collected.
STATION_BIAS = {
    "KXHIGHAUS": 0.71, "KXHIGHCHI": 0.40, "KXHIGHDEN": 0.97, "KXHIGHLAX": 0.21,
    "KXHIGHMIA": 0.79, "KXHIGHNY": 0.30,  "KXHIGHPHIL": 0.47, "KXHIGHTATL": 0.56,
    "KXHIGHTBOS": 0.82, "KXHIGHTDAL": 1.21, "KXHIGHTDC": 0.51, "KXHIGHTEWR": 0.65,
    "KXHIGHTHOU": 0.92, "KXHIGHTLV": 0.30, "KXHIGHTMIN": 0.40, "KXHIGHTNOLA": 0.92,
    "KXHIGHTOKC": 0.41, "KXHIGHTPHX": 1.31, "KXHIGHTSAN": -0.12, "KXHIGHTSATX": 0.54,
    "KXHIGHTSDF": 0.63, "KXHIGHTSEA": 1.40, "KXHIGHTSFO": 0.80, "KXHIGHTTTN": 0.49,
    "KXHIGHCEBBR": 0.0, "KXHIGHCLSGG": 0.0, "KXHIGHCEDDB": 0.0, "KXHIGHCEHAM": 0.0,
}

US_DET_MODELS = "gfs_hrrr,ncep_nbm_conus,ecmwf_ifs025,icon_seamless"
EU_DET_MODELS = "icon_d2,icon_seamless,ecmwf_ifs025,gfs_seamless"
ENSEMBLE_MODELS = "gfs_seamless,ecmwf_ifs025,icon_seamless"
ENS_MODEL_KEYS = {"ncep_gefs_seamless": "gfs", "ecmwf_ifs025_ensemble": "ecmwf", "icon_seamless_eps": "icon"}

# Data-driven weights per source
US_WEIGHTS_SAME_DAY = {"hrrr": 0.38, "icon": 0.18, "ecmwf": 0.18, "nbm": 0.16, "nws": 0.10}
US_WEIGHTS_NEXT_DAY = {"nbm": 0.25, "ecmwf": 0.25, "icon": 0.20, "hrrr": 0.20, "nws": 0.10}
EU_WEIGHTS = {"icon_d2": 0.40, "ecmwf": 0.30, "icon": 0.20, "gfs": 0.10}


def c2f(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


def _get(url, params=None, headers=None, tries=3, timeout=20):
    last = None
    for a in range(tries):
        try:
            r = requests.get(url, params=params, headers=headers or {"User-Agent": UA}, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                last = f"HTTP {r.status_code}"
                time.sleep(1.5 * (a + 1))
                continue
            r.raise_for_status()
            return r.json()
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(1.0 * (a + 1))
    raise RuntimeError(f"GET {url} failed: {last}")


# ---------------------------------------------------------------- TTL Cache
_cache: dict[str, tuple[float, object]] = {}


def _cache_get(key: str, ttl_s: float):
    hit = _cache.get(key)
    if hit and (time.time() - hit[0]) < ttl_s:
        return hit[1]
    return None


def _cache_set(key: str, val: object) -> object:
    _cache[key] = (time.time(), val)
    return val


# ---------------------------------------------------------------- METAR (small batches -> never hits 400-obs cap!)
_T_RE = re.compile(r"\bT([01])(\d{3})([01])(\d{3})\b")
_6_RE = re.compile(r"\b1([01])(\d{3})\b")


def precise_temp_c(ob: dict):
    """Tenths-precision temperature from the METAR T-group when present, else the whole-degree temp field."""
    raw = ob.get("rawOb") or ""
    body = raw.split(" RMK ")[1] if " RMK " in raw else ""
    m = _T_RE.search(body)
    if m:
        v = int(m.group(2)) / 10.0
        return -v if m.group(1) == "1" else v
    t = ob.get("temp")
    return float(t) if t is not None else None


def six_hour_max_c(ob: dict):
    raw = ob.get("rawOb") or ""
    if " RMK " not in raw:
        return None
    m = _6_RE.search(raw.split(" RMK ")[1])
    if not m:
        return None
    v = int(m.group(2)) / 10.0
    return -v if m.group(1) == "1" else v


def fetch_metars(stations: list[str], hours: int = 30, batch_size: int = 5) -> dict:
    """Fetch METARs in small batches (5 stations * ~30-60 obs <= 300 < 400 cap) in parallel."""
    ids = sorted(set(stations))
    out: dict = {s: [] for s in ids}
    chunks = [ids[i:i + batch_size] for i in range(0, len(ids), batch_size)]

    def _fetch_chunk(chunk):
        try:
            return _get("https://aviationweather.gov/api/data/metar",
                        {"ids": ",".join(chunk), "format": "json", "hours": hours}, tries=3, timeout=18) or []
        except Exception as exc:  # noqa: BLE001
            log.warning("METAR chunk %s failed: %s", chunk, exc)
            return []

    with ThreadPoolExecutor(max_workers=6) as ex:
        for data in ex.map(_fetch_chunk, chunks):
            for ob in data:
                sid = ob.get("icaoId")
                if sid:
                    out.setdefault(sid, []).append(ob)
    for s in out:
        # deduplicate by obsTime
        seen = {}
        for o in out[s]:
            ot = o.get("obsTime")
            if ot:
                seen[ot] = o
        out[s] = [seen[k] for k in sorted(seen)]
    return out


def observed_max(obs: list[dict], tz: str, day: date, unit: str = "F", prev_max: float | None = None) -> dict:
    """Monotonic highest temperature observed so far on the station's local calendar day.
    Uses prev_max (persisted on disk) so observed daily high can NEVER drop intraday."""
    z = ZoneInfo(tz)
    best, best_src, n = None, None, 0
    for ob in obs or []:
        t = ob.get("obsTime")
        if not t:
            continue
        lt = datetime.fromtimestamp(t, z)
        if lt.date() != day:
            continue
        c = precise_temp_c(ob)
        if c is not None:
            n += 1
            val = c2f(c) if unit == "F" else c
            if best is None or val > best:
                best, best_src = val, f"temp@{lt.strftime('%H:%M')}"
        m6 = six_hour_max_c(ob)
        if m6 is not None and (lt - timedelta(hours=6)).date() == day:
            val = c2f(m6) if unit == "F" else m6
            if best is None or val > best:
                best, best_src = val, f"6h_max@{lt.strftime('%H:%M')}"
    if prev_max is not None and (best is None or prev_max > best):
        best = float(prev_max)
        best_src = f"persisted_max({best_src or 'prior'})"
    return {"obs_max": round(best, 2) if best is not None else None, "source": best_src, "n_obs": n, "unit": unit}


def latest_ob(obs: list[dict], max_age_min: float = 120) -> dict | None:
    now = time.time()
    for ob in reversed(obs or []):
        if ob.get("obsTime") and now - ob["obsTime"] <= max_age_min * 60 and precise_temp_c(ob) is not None:
            return ob
    return None


# ---------------------------------------------------------------- Batched & Cached Forecasts
def fetch_deterministic_batch(series_list: list[str], ttl_s: float = 900.0) -> dict:
    """Batch-fetch Open-Meteo deterministic high-res models (HRRR, NBM, ICON-D2, ECMWF, ICON) per unit group."""
    out: dict = {}
    for unit, models in (("F", US_DET_MODELS), ("C", EU_DET_MODELS)):
        group = [s for s in series_list if CITIES[s]["unit"] == unit]
        if not group:
            continue
        temp_unit = "fahrenheit" if unit == "F" else "celsius"
        chunks = [group[i:i + 8] for i in range(0, len(group), 8)]

        def _fetch(chunk):
            ck = f"det|{unit}|{','.join(chunk)}"
            cached = _cache_get(ck, ttl_s)
            if cached is not None:
                return cached
            data = _get("https://api.open-meteo.com/v1/forecast", {
                "latitude": ",".join(str(CITIES[s]["lat"]) for s in chunk),
                "longitude": ",".join(str(CITIES[s]["lon"]) for s in chunk),
                "timezone": ",".join(CITIES[s]["tz"] for s in chunk),
                "hourly": "temperature_2m",
                "models": models,
                "temperature_unit": temp_unit,
                "forecast_days": 3,
                "past_days": 1,
            }, tries=3, timeout=25)
            if isinstance(data, dict):
                data = [data]
            res = dict(zip(chunk, data))
            return _cache_set(ck, res)

        with ThreadPoolExecutor(max_workers=4) as ex:
            for res in ex.map(_fetch, chunks):
                out.update(res)
    return out


def fetch_ensemble_batch(series_list: list[str], ttl_s: float = 1200.0) -> dict:
    """Batch-fetch Open-Meteo ensemble members (GEFS, ECMWF-EPS, ICON-EPS) for uncertainty spread."""
    out: dict = {}
    for unit in ("F", "C"):
        group = [s for s in series_list if CITIES[s]["unit"] == unit]
        if not group:
            continue
        temp_unit = "fahrenheit" if unit == "F" else "celsius"
        chunks = [group[i:i + 8] for i in range(0, len(group), 8)]

        def _fetch(chunk):
            ck = f"ens|{unit}|{','.join(chunk)}"
            cached = _cache_get(ck, ttl_s)
            if cached is not None:
                return cached
            data = _get("https://ensemble-api.open-meteo.com/v1/ensemble", {
                "latitude": ",".join(str(CITIES[s]["lat"]) for s in chunk),
                "longitude": ",".join(str(CITIES[s]["lon"]) for s in chunk),
                "timezone": ",".join(CITIES[s]["tz"] for s in chunk),
                "hourly": "temperature_2m",
                "models": ENSEMBLE_MODELS,
                "temperature_unit": temp_unit,
                "forecast_days": 3,
                "past_days": 1,
            }, tries=3, timeout=25)
            if isinstance(data, dict):
                data = [data]
            res = dict(zip(chunk, data))
            return _cache_set(ck, res)

        with ThreadPoolExecutor(max_workers=4) as ex:
            for res in ex.map(_fetch, chunks):
                out.update(res)
    return out


_nws_hourly_url: dict = {}


def fetch_nws_batch(series_list: list[str], ttl_s: float = 1800.0) -> dict:
    """Parallel + cached NWS hourly forecast fetch for US stations."""
    us_series = [s for s in series_list if CITIES[s]["unit"] == "F"]

    def _one(s):
        city = CITIES[s]
        ck = f"nws|{city['station']}"
        cached = _cache_get(ck, ttl_s)
        if cached is not None:
            return s, cached
        try:
            key = city["station"]
            if key not in _nws_hourly_url:
                p = _get(f"https://api.weather.gov/points/{city['lat']},{city['lon']}",
                         headers={"User-Agent": UA, "Accept": "application/geo+json"}, tries=2, timeout=12)
                _nws_hourly_url[key] = p["properties"]["forecastHourly"]
            data = _get(_nws_hourly_url[key], headers={"User-Agent": UA, "Accept": "application/geo+json"}, tries=2, timeout=12)
            return s, _cache_set(ck, data)
        except Exception as exc:  # noqa: BLE001
            log.warning("NWS fetch failed for %s: %s", s, exc)
            return s, {}

    out = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for s, data in ex.map(_one, us_series):
            out[s] = data
    return out


def det_model_highs(det: dict, day: date, unit: str) -> dict:
    """Extract deterministic daily highs per model from Open-Meteo /v1/forecast response."""
    h = (det or {}).get("hourly") or {}
    times = h.get("time") or []
    idx = [i for i, t in enumerate(times) if t[:10] == day.isoformat()]
    if len(idx) < 18:
        return {}
    key_map = (
        {"gfs_hrrr": "hrrr", "ncep_nbm_conus": "nbm", "ecmwf_ifs025": "ecmwf", "icon_seamless": "icon"}
        if unit == "F" else
        {"icon_d2": "icon_d2", "icon_seamless": "icon", "ecmwf_ifs025": "ecmwf", "gfs_seamless": "gfs"}
    )
    out = {}
    for suffix, short in key_map.items():
        vals = h.get(f"temperature_2m_{suffix}")
        if not vals:
            continue
        vs = [float(vals[i]) for i in idx if i < len(vals) and vals[i] is not None]
        if len(vs) >= 18:
            out[short] = round(max(vs), 2)
    return out


def ensemble_member_highs(ens: dict, day: date) -> dict:
    h = (ens or {}).get("hourly") or {}
    times = h.get("time") or []
    idx = [i for i, t in enumerate(times) if t[:10] == day.isoformat()]
    out: dict = {}
    if len(idx) < 18:
        return out
    for k, vals in h.items():
        if k == "time" or not k.startswith("temperature_2m"):
            continue
        model = None
        for mk, short in ENS_MODEL_KEYS.items():
            if k.endswith(mk):
                model = short
        if model is None:
            continue
        vs = [float(vals[i]) for i in idx if i < len(vals) and vals[i] is not None]
        if len(vs) >= 18:
            out.setdefault(model, []).append(max(vs))
    return out


def nws_high(nws: dict, tz: str, day: date):
    z = ZoneInfo(tz)
    vs = []
    for p in ((nws or {}).get("properties") or {}).get("periods") or []:
        st = datetime.fromisoformat(p["startTime"]).astimezone(z)
        if st.date() != day:
            continue
        t = p.get("temperature")
        if t is None:
            continue
        vs.append(c2f(t) if p.get("temperatureUnit") == "C" else float(t))
    return round(max(vs), 2) if len(vs) >= 10 else (round(max(vs), 2) if vs and day == datetime.now(z).date() else None)


# ---------------------------------------------------------------- V2 Calibrated Distribution
def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def build_distribution(
    det_highs: dict,
    member_highs: dict,
    nws_hi: float | None,
    unit: str,
    lead_days: int,
    bias_corr: float,
    sigma_floor: float,
    lower_bound: float | None,
    local_hour: float | None = None,
) -> dict:
    """Calibrated distribution combining high-res deterministic models (HRRR/NBM/ICON-D2/ECMWF/ICON/NWS)
    with ensemble member dispersion, per-station CLI bias correction, and non-pathological lower-bound conditioning."""
    base_weights = (
        (US_WEIGHTS_SAME_DAY if lead_days <= 0 else US_WEIGHTS_NEXT_DAY)
        if unit == "F" else EU_WEIGHTS
    )

    sources = dict(det_highs)
    if unit == "F" and nws_hi is not None:
        sources["nws"] = float(nws_hi)
    # Fallback to ensemble model means if a deterministic model was missing
    for m, vs in (member_highs or {}).items():
        if vs and m not in sources and m in base_weights:
            sources[m] = sum(vs) / len(vs)

    active = [(m, sources[m], base_weights.get(m, 0.15)) for m in sources if m in base_weights]
    if not active:
        return {"ok": False}

    w_sum = sum(w for _, _, w in active)
    mu_raw = sum(v * w for _, v, w in active) / w_sum
    mu_cal = mu_raw + float(bias_corr)

    # Disagreement across active deterministic models
    det_var = sum((w / w_sum) * (v - mu_raw) ** 2 for _, v, w in active)
    det_spread = math.sqrt(det_var)

    # Ensemble internal spread (mean within-model std across GEFS/ECMWF-EPS/ICON-EPS)
    ens_stds = []
    n_members = 0
    for vs in (member_highs or {}).values():
        if len(vs) >= 5:
            n_members += len(vs)
            m_avg = sum(vs) / len(vs)
            ens_stds.append(math.sqrt(sum((x - m_avg) ** 2 for x in vs) / len(vs)))
    ens_spread = (sum(ens_stds) / len(ens_stds)) if ens_stds else 0.0

    # Combine deterministic disagreement, ensemble spread, and empirical residual floor in quadrature
    combined_spread = math.sqrt(det_spread ** 2 + (0.65 * ens_spread) ** 2)
    sigma = max(sigma_floor, math.sqrt(combined_spread ** 2 + (sigma_floor * 0.80) ** 2))

    # Non-pathological lower-bound conditioning for same-day observed highs:
    # When obs_max approaches or exceeds mu_cal, naive Gaussian truncation piles ~99% into a single cold bucket.
    # Instead, smoothly floor the conditional mean above lower_bound using a time-of-day remaining heating buffer.
    eff_mu = mu_cal
    if lower_bound is not None:
        # Remaining heating potential fades from midday (10-14h) toward late afternoon (17h+)
        hr = 12.0 if local_hour is None else float(local_hour)
        scale = 1.0 if unit == "F" else (1.0 / 1.8)
        rem_buf = (0.75 if hr <= 13.5 else (0.15 if hr >= 17.0 else 0.75 - 0.60 * (hr - 13.5) / 3.5)) * scale
        if eff_mu < lower_bound + rem_buf:
            eff_mu = lower_bound + rem_buf

    def cdf(x: float) -> float:
        return _phi((x - eff_mu) / sigma)

    norm = 1.0
    if lower_bound is not None:
        norm = max(1e-9, 1.0 - cdf(lower_bound))

    def prob_between(lo: float | None, hi: float | None) -> float:
        L = lower_bound
        if L is not None and hi is not None and hi <= L:
            return 0.0
        a = cdf(hi) if hi is not None else 1.0
        lo_eff = lo if L is None else (L if lo is None else max(lo, L))
        b = cdf(lo_eff) if lo_eff is not None else 0.0
        if L is not None:
            b = max(b, cdf(L))
        return max(0.0, min(1.0, (a - b) / norm))

    return {
        "ok": True,
        "unit": unit,
        "mean_raw": round(mu_raw, 2),
        "bias_corr": round(float(bias_corr), 2),
        "mean": round(mu_cal, 2),
        "eff_mean": round(eff_mu, 2),
        "det_spread": round(det_spread, 2),
        "ens_spread": round(ens_spread, 2),
        "sigma": round(sigma, 2),
        "n_sources": len(active),
        "n_members": n_members,
        "source_highs": {m: round(v, 2) for m, v, _ in active},
        "source_weights": {m: round(w / w_sum, 3) for m, _, w in active},
        "lower_bound": round(lower_bound, 2) if lower_bound is not None else None,
        "prob_between": prob_between,
    }


def bucket_bounds(m: dict, unit: str = "F"):
    """Continuous bounds (lo, hi) for YES on a Kalshi daily-high market.
    - US Fahrenheit ('F'): integer CLI settlement -> 0.5F continuity correction.
    - EU Celsius ('C'): tenth-degree settlement (e.g. '7° to 8.9°', '< 7°', '>= 15°') -> 0.05C continuity correction."""
    st = m.get("strike_type")
    fl, cp = m.get("floor_strike"), m.get("cap_strike")
    eps = 0.5 if unit == "F" else 0.05
    if st == "between" and fl is not None and cp is not None:
        return float(fl) - eps, float(cp) + eps
    if st == "less" and cp is not None:
        return None, float(cp) - eps
    if st == "greater" and fl is not None:
        return float(fl) + eps, None
    return "unknown"


def bucket_prob(dist: dict, m: dict, unit: str = "F"):
    b = bucket_bounds(m, unit=unit)
    if b == "unknown" or not dist.get("ok"):
        return None
    lo, hi = b
    return dist["prob_between"](lo, hi)


# ---------------------------------------------------------------- Peak-temperature timing (WQ-30)
def _series_peak_hour(times: list, vals: list, day: date) -> float | None:
    """Local hour (float) of the FIRST hourly value attaining the day's maximum for one series."""
    pts = []
    for i, t in enumerate(times or []):
        if not isinstance(t, str) or t[:10] != day.isoformat() or i >= len(vals) or vals[i] is None:
            continue
        try:
            hr = int(t[11:13]) + int(t[14:16]) / 60.0
            pts.append((hr, float(vals[i])))
        except (TypeError, ValueError):
            continue
    if len(pts) < 18:
        return None
    mx = max(v for _, v in pts)
    return min(hr for hr, v in pts if v >= mx - 1e-9)


def forecast_peak_hour(det: dict | None, ens: dict | None, day: date) -> dict:
    """Predicted daily max-temp hour (t_peak_local) from the hourly temperature_2m series that are
    ALREADY downloaded by fetch_deterministic_batch / fetch_ensemble_batch (zero extra API calls).

    Per model family (each deterministic model; each ensemble system aggregated by the median of its
    members) take the hour of the day's maximum, then take the median across families so no single
    ensemble system dominates by member count. Falls back to 14.0 local when no hourly data exists.
    """
    import statistics
    fam: dict[str, list[float]] = {}
    h = (det or {}).get("hourly") or {}
    times = h.get("time") or []
    for k, vals in h.items():
        if k == "time" or not k.startswith("temperature_2m") or not isinstance(vals, list):
            continue
        pk = _series_peak_hour(times, vals, day)
        if pk is not None:
            fam.setdefault("det:" + k, []).append(pk)
    h = (ens or {}).get("hourly") or {}
    times = h.get("time") or []
    for k, vals in h.items():
        if k == "time" or not k.startswith("temperature_2m") or not isinstance(vals, list):
            continue
        pk = _series_peak_hour(times, vals, day)
        if pk is None:
            continue
        model = None
        for mk, short in ENS_MODEL_KEYS.items():
            if k.endswith(mk):
                model = short
        fam.setdefault("ens:" + (model or k), []).append(pk)
    fam_peaks = {k: statistics.median(v) for k, v in fam.items()}
    if not fam_peaks:
        return {"t_peak_local": 14.0, "t_peak_source": "fallback_14", "n_families": 0, "family_peaks": {}}
    return {
        "t_peak_local": round(float(statistics.median(fam_peaks.values())), 2),
        "t_peak_source": "open_meteo_hourly_family_median",
        "n_families": len(fam_peaks),
        "family_peaks": {k: round(float(v), 2) for k, v in sorted(fam_peaks.items())},
    }


def latest_temp(obs: list[dict], tz: str, day: date, unit: str = "F") -> dict:
    """Latest METAR/SPECI temperature on the station's local calendar day (distinct from obs_max)."""
    z = ZoneInfo(tz)
    best = None
    for ob in obs or []:
        t = ob.get("obsTime")
        if not t:
            continue
        lt = datetime.fromtimestamp(t, z)
        if lt.date() != day:
            continue
        c = precise_temp_c(ob)
        if c is None:
            continue
        if best is None or t > best[0]:
            best = (t, c2f(c) if unit == "F" else c, lt)
    if best is None:
        return {"current_temp": None, "current_temp_local": None}
    return {"current_temp": round(best[1], 2), "current_temp_local": best[2].strftime("%H:%M")}
