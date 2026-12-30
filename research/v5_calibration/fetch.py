"""Fetch settled Kalshi daily-high markets (Oct 1 - Dec 29, 2026), hourly candles (batch endpoint), and Open-Meteo historical forecasts."""
import json, sys, time, datetime as dt
from pathlib import Path
import requests
sys.path.insert(0, "/workspace/kalshi-paper")
from paper.v3_weather import V3_CITIES, event_date

B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = Path(__file__).parent / "data"
OUT.mkdir(exist_ok=True)
START = dt.date(2026, 10, 1)
END = dt.date(2026, 12, 29)

def get(url, params=None, tries=5):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, timeout=30)
            if r.status_code == 429:
                time.sleep(2.0 * (i + 1)); continue
            if r.status_code == 404:
                return {}
            r.raise_for_status()
            return r.json()
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(1.0 * (i + 1))
    return {}

def markets_for(series):
    out = {}
    for path, extra in (("/markets", {"status": "settled"}), ("/historical/markets", {})):
        cur = None
        for _ in range(30):
            p = {"series_ticker": series, "limit": 1000, **extra}
            if cur:
                p["cursor"] = cur
            d = get(B + path, p)
            stop = False
            for m in d.get("markets", []):
                day = event_date(m.get("event_ticker") or m["ticker"])
                if day and START <= day <= END:
                    out[m["ticker"]] = m
                elif day and day < START:
                    stop = True
            cur = d.get("cursor")
            if not cur or stop:
                break
    return list(out.values())

KEEP = ("end_period_ts", "yes_bid", "yes_ask", "price", "volume_fp", "volume")

def batch_candles(markets):
    res = {}
    by_event = {}
    for m in markets:
        by_event.setdefault(m["event_ticker"], []).append(m)
    for ev, ms in by_event.items():
        close = dt.datetime.fromisoformat(ms[0]["close_time"].replace("Z", "+00:00"))
        s = int((close - dt.timedelta(hours=40)).timestamp()); e = int(close.timestamp()) + 3600
        tks = [m["ticker"] for m in ms]
        for i in range(0, len(tks), 10):
            chunk = tks[i:i + 10]
            d = get(B + "/markets/candlesticks", {"market_tickers": ",".join(chunk), "start_ts": s, "end_ts": e, "period_interval": 60})
            for mk in d.get("markets", []) or []:
                res[mk.get("market_ticker") or mk.get("ticker")] = [{k: c.get(k) for k in KEEP} for c in mk.get("candlesticks", [])]
            time.sleep(0.05)
    return res

def do_series(series):
    fp = OUT / f"{series}.json"
    if fp.exists():
        return series, "cached"
    ms = markets_for(series)
    cs = batch_candles(ms)
    rows = [{"m": {k: m.get(k) for k in ("ticker", "event_ticker", "strike_type", "floor_strike", "cap_strike", "result", "close_time", "open_time", "volume_fp", "expiration_value")},
             "candles": cs.get(m["ticker"], [])} for m in ms]
    fp.write_text(json.dumps(rows))
    return series, (len(rows), sum(1 for r in rows if r["candles"]))

def forecasts():
    fp = OUT / "forecasts.json"
    if fp.exists():
        return
    res = {}
    for s, meta in V3_CITIES.items():
        unit = meta["unit"]
        models = "gfs_hrrr,ncep_nbm_conus,ecmwf_ifs025,icon_seamless,gfs_seamless" if unit == "F" else "icon_d2,icon_seamless,ecmwf_ifs025,gfs_seamless"
        p = {"latitude": meta["lat"], "longitude": meta["lon"], "start_date": START.isoformat(), "end_date": END.isoformat(),
             "daily": "temperature_2m_max", "timezone": meta["tz"], "models": models,
             "temperature_unit": "fahrenheit" if unit == "F" else "celsius"}
        res[s] = get("https://historical-forecast-api.open-meteo.com/v1/forecast", p)
    fp.write_text(json.dumps(res))

if __name__ == "__main__":
    forecasts()
    print("forecasts done", flush=True)
    for s in V3_CITIES:
        t = time.time()
        try:
            print(*do_series(s), round(time.time() - t, 1), flush=True)
        except Exception as exc:
            print(s, "ERR", exc, flush=True)
