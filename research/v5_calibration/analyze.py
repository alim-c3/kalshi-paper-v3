"""Calibration backtest: settled Kalshi daily-high brackets vs Open-Meteo historical forecasts.
Decision snapshot: last hourly candle ending at or before 11:00 local on the event day (same-day morning).
Model: weighted mean of available model daily-max forecasts + V3 station bias; Normal sigma = floor(2.2F / 1.2C).
Strategies scored per contract after taker fee 0.07*P*(1-P):
  NO_SLEEVE : buy NO when model P(YES) <= 0.10 and YES mid >= 0.25 (NO ask = 1 - YES bid), one per city-day = highest edge.
  YES_BRACKET: buy YES on 'between' brackets with YES ask in [0.25, 0.45] when model edge >= 5c (v3_weather style).
"""
import json, math, sys, datetime as dt
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, "/workspace/kalshi-paper")
from paper.v3_weather import V3_CITIES, V3_BIAS, event_date
from paper import weather_model as wm

D = Path(__file__).parent / "data"
FC = json.loads((D / "forecasts.json").read_text())
US_W = {"gfs_hrrr": 0.38, "icon_seamless": 0.18, "ecmwf_ifs025": 0.18, "ncep_nbm_conus": 0.16, "gfs_seamless": 0.10}
EU_W = {"icon_d2": 0.40, "ecmwf_ifs025": 0.30, "icon_seamless": 0.20, "gfs_seamless": 0.10}

def fee(p):
    return math.ceil(0.07 * p * (1 - p) * 100) / 100.0

def px(c, side, field):
    v = (c.get(side) or {}).get(field)
    if v is None:
        v = (c.get(side) or {}).get(field.replace("_dollars", ""))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

def snapshot(candles, target_ts):
    best = None
    for c in candles:
        t = c.get("end_period_ts")
        if t is None or t > target_ts:
            continue
        if best is None or t > best.get("end_period_ts"):
            best = c
    return best

def model_mu(series, day):
    meta = V3_CITIES[series]
    daily = (FC.get(series) or {}).get("daily") or {}
    times = daily.get("time") or []
    if day not in times:
        return None, 0
    i = times.index(day)
    W = US_W if meta["unit"] == "F" else EU_W
    num = den = 0.0
    n = 0
    for k, w in W.items():
        vals = daily.get(f"temperature_2m_max_{k}")
        if vals and vals[i] is not None:
            num += w * float(vals[i]); den += w; n += 1
    if n < 2:
        return None, n
    return num / den + float(V3_BIAS.get(series, 0.0)), n

def p_yes(mu, sigma, m, unit):
    dist = {"ok": True, "prob_between": None}
    b = wm.bucket_bounds(m, unit=unit)
    if b == "unknown":
        return None
    lo, hi = b
    cdf = lambda x: 0.5 * (1 + math.erf((x - mu) / (sigma * math.sqrt(2))))
    a = cdf(hi) if hi is not None else 1.0
    c = cdf(lo) if lo is not None else 0.0
    return max(0.0, min(1.0, a - c))

def band(x, edges):
    for lo, hi in edges:
        if lo - 1e-9 <= x < hi - 1e-9 or (hi >= 1 and x <= hi):
            return f"{int(lo*100)}-{int(hi*100)}c"
    return None

def main():
    no_trades = []
    yes_trades = []
    mae = defaultdict(list)
    for fp in sorted(D.glob("KXHIGH*.json")):
        series = fp.stem
        meta = V3_CITIES.get(series)
        if not meta:
            continue
        unit = meta["unit"]
        sigma = 2.2 if unit == "F" else 1.2
        rows = json.loads(fp.read_text())
        by_event = defaultdict(list)
        for r in rows:
            by_event[r["m"]["event_ticker"]].append(r)
        for ev, rs in by_event.items():
            day = event_date(ev)
            mu, n = model_mu(series, day.isoformat())
            if mu is None:
                continue
            tz = ZoneInfo(meta["tz"])
            target = int(dt.datetime(day.year, day.month, day.day, 11, 0, tzinfo=tz).timestamp())
            cands = []
            for r in rs:
                m = r["m"]
                if m.get("result") not in ("yes", "no"):
                    continue
                c = snapshot(r["candles"], target)
                if not c:
                    continue
                yb = px(c, "yes_bid", "close_dollars")
                ya = px(c, "yes_ask", "close_dollars")
                if yb is None or ya is None or yb <= 0 or ya <= 0 or ya >= 1 or ya < yb:
                    continue
                mid = 0.5 * (yb + ya)
                p = p_yes(mu, sigma, m, unit)
                if p is None:
                    continue
                # NO sleeve
                if p <= 0.10 and mid >= 0.25:
                    no_ask = round(1.0 - yb, 4)
                    if 0.02 < no_ask < 0.98:
                        edge = (1 - p) - no_ask - fee(no_ask)
                        win = m["result"] == "no"
                        pnl = (1.0 if win else 0.0) - no_ask - fee(no_ask)
                        cands.append({"series": series, "event": ev, "ticker": m["ticker"], "p_yes": round(p, 4), "yes_mid": round(mid, 4),
                                      "no_price": no_ask, "edge": round(edge, 4), "win": win, "pnl": round(pnl, 4)})
                # YES bracket style (v3_weather): between brackets, ask 25-45c, model edge >= 5c
                if m.get("strike_type") == "between" and 0.25 <= ya <= 0.45 and (p - ya - fee(ya)) >= 0.05:
                    win = m["result"] == "yes"
                    yes_trades.append({"series": series, "event": ev, "ticker": m["ticker"], "price": ya, "p_yes": round(p, 4),
                                       "win": win, "pnl": round((1.0 if win else 0.0) - ya - fee(ya), 4)})
            if cands:
                cands = [c for c in cands if c["edge"] <= 0.20]  # sanity cap
                if cands:
                    no_trades.append(max(cands, key=lambda c: c["edge"]))
    def summ(ts):
        n = len(ts)
        if not n:
            return {"n": 0}
        pnl = sum(t["pnl"] for t in ts)
        cost = sum(t.get("no_price", t.get("price")) for t in ts)
        return {"n": n, "wins": sum(t["win"] for t in ts), "pnl_per_contract": round(pnl, 3),
                "roi_pct": round(100 * pnl / cost, 2) if cost else None}
    out = {"no_sleeve_all": summ(no_trades), "yes_bracket_25_45_all": summ(yes_trades)}
    by_city = defaultdict(list)
    for t in no_trades:
        by_city[t["series"]].append(t)
    out["no_by_city"] = {k: summ(v) for k, v in sorted(by_city.items())}
    bands = [(0.25, 0.40), (0.40, 0.60), (0.60, 0.80), (0.80, 1.00)]
    by_band = defaultdict(list)
    for t in no_trades:
        by_band[band(t["yes_mid"], bands)].append(t)
    out["no_by_yes_mid_band"] = {k: summ(v) for k, v in sorted(by_band.items(), key=lambda kv: str(kv[0]))}
    by_noband = defaultdict(list)
    for t in no_trades:
        by_noband[band(t["no_price"], [(0.0, 0.40), (0.40, 0.60), (0.60, 0.75), (0.75, 1.0)])].append(t)
    out["no_by_no_price_band"] = {k: summ(v) for k, v in sorted(by_noband.items(), key=lambda kv: str(kv[0]))}
    ycity = defaultdict(list)
    for t in yes_trades:
        ycity[t["series"]].append(t)
    out["yes_by_city"] = {k: summ(v) for k, v in sorted(ycity.items())}
    days = sorted({t["event"].split("-")[1] for t in no_trades})
    out["no_event_days"] = [days[0], days[-1]] if days else []
    (Path(__file__).parent / "results.json").write_text(json.dumps(out, indent=2))
    (Path(__file__).parent / "no_trades.json").write_text(json.dumps(no_trades, indent=1))
    print(json.dumps(out, indent=1))

if __name__ == "__main__":
    main()
