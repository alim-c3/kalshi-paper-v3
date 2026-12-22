"""Weather V2 paper account (live/weather, upgraded Dec 18, 2026).

Kalshi daily HIGH temperature markets across 24 US (°F, NWS CLI) and 4 EU (°C, Weather Company) series.
V2 upgrades over V1:
  - Fixed METAR 400-obs truncation (5-station parallel batches) + monotonic daily obs_max persisted on disk
  - High-res US models (NOAA HRRR 3km, NBM, ECMWF, ICON, NWS) + EU models (ICON-D2 2.2km, ECMWF, ICON, GFS)
    fetched in parallel batches with TTL caching -> cycles run in ~15-25s instead of 6-48 minutes
  - Data-driven model weights + shrunk per-station CLI warm-bias calibration (35-day IEM CLI backtest)
  - Disabled unvalidated upwind neighbor temp shift (static elevation/microclimate bias)
  - Non-pathological lower-bound conditioning when obs_max approaches or exceeds forecast mean
  - Skeptical V2 guards:
      * Max-edge sanity cap (default 18c: treat >18c claimed edge as model misspecification)
      * Same-day local entry window (default 10:00-15:30 local, no blind 4 AM pre-dawn bids)
      * Intraday adverse-momentum guard (veto if side mid dropped >=6c in last 30 min)
      * Stale resting order protection (45m max age, cancel on >=3c adverse bid drift or fair drop)
      * Quarter-Kelly sizing capped at 2% ($20) per trade
  - Full Closing Line Value (CLV) tracking on every open & settled position

Reuses PaperDesk from paper.engine without modifying it. Paper only: public data, no keys, no real orders.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

sys.path.insert(0, "/workspace/kalshi-desk")
from kalshi_desk.agents.expect import kalshi_fee, fee_rate  # noqa: E402
from paper.engine import ET, ROOT, PaperDesk, f, iso, market_url, now_utc, ts  # noqa: E402
from paper import weather_model as wm  # noqa: E402

log = logging.getLogger("paper.weather")
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def event_date(event_ticker: str) -> date | None:
    try:
        d = event_ticker.split("-")[1]
        return date(2000 + int(d[:2]), MONTHS[d[2:5]], int(d[5:7]))
    except Exception:  # noqa: BLE001
        return None


def queue_ahead_at_limit(levels: list, limit_price: float) -> float:
    return round(sum(f(lv[1]) for lv in (levels or []) if f(lv[0]) >= limit_price - 5e-4), 2)


class WeatherDesk(PaperDesk):
    def __init__(self):
        super().__init__()
        self.w = self.cfg.get("weather", {}) or {}
        self.signals: dict = {}
        self.series_list = [s for s in self.w.get("series", list(wm.CITIES)) if s in wm.CITIES]
        self.obs_max_path = ROOT / "state" / "obs_max_history.json"
        self.obs_max_history: dict = self._load_obs_max()
        for _sub in ("trades", "settlements", "orders", "exits", "snapshots"):
            (self.dir_proof / _sub).mkdir(parents=True, exist_ok=True)

    def _load_obs_max(self) -> dict:
        if self.obs_max_path.exists():
            try:
                return json.loads(self.obs_max_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                return {}
        return {}

    def _save_obs_max(self) -> None:
        # Prune entries older than 7 days
        cutoff = (now_utc().date() - timedelta(days=2)).isoformat()
        cleaned = {k: v for k, v in self.obs_max_history.items() if k.split("|")[-1] >= cutoff}
        self.obs_max_history = cleaned
        tmp = self.obs_max_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cleaned, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.obs_max_path)

    # ------------------------------------------------------------ CLV & mid-price history
    def _record_mid(self, ticker: str, yes_mid: float) -> None:
        hist = self.state.setdefault("mid_history", {})
        arr = hist.setdefault(ticker, [])
        now_ts = time.time()
        arr.append([round(now_ts, 1), round(yes_mid, 4)])
        # keep last 45 minutes (max 30 points)
        cutoff = now_ts - 45 * 60
        hist[ticker] = [pt for pt in arr if pt[0] >= cutoff][-30:]

    def _adverse_momentum(self, ticker: str, side: str, current_yes_mid: float) -> tuple[bool, float]:
        """Returns (is_adverse, delta_side_mid) over the lookback window (default 30 min)."""
        lookback_min = float(self.w.get("momentum_lookback_minutes", 30))
        veto_delta = float(self.w.get("momentum_veto_delta", 0.06))
        arr = (self.state.get("mid_history") or {}).get(ticker) or []
        if not arr:
            return False, 0.0
        cutoff = time.time() - lookback_min * 60
        recent = [pt[1] for pt in arr if pt[0] >= cutoff]
        if not recent:
            return False, 0.0
        # Compare current side mid against the highest side mid in the lookback window
        cur_side = current_yes_mid if side == "yes" else (1.0 - current_yes_mid)
        peak_side = max((m if side == "yes" else (1.0 - m)) for m in recent)
        drop = peak_side - cur_side
        return drop >= veto_delta - 1e-9, round(-drop, 4)

    # ------------------------------------------------------------ settlement + live CLV tracking
    def settle_and_mark(self) -> list[dict]:
        """Override PaperDesk.settle_and_mark to also update live CLV on open positions and preserve closing CLV on settlement."""
        out = []
        for tk, p in list(self.state["positions"].items()):
            try:
                m_resp, _, url_m = self.api.get(f"/markets/{tk}")
                m = m_resp["market"]
            except Exception as exc:  # noqa: BLE001
                log.warning("market lookup failed %s: %s", tk, exc)
                continue
            status = m.get("status")
            if status in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                yes_val = f(m["settlement_value_dollars"])
                per = yes_val if p["side"] == "yes" else 1.0 - yes_val
                payout = round(per * p["contracts"], 4)
                pnl = round(payout - p["cost"], 4)
                t = now_utc()
                fn, sha = self._snapshot("settlements", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tk}.json",
                                         {"fetched_utc": iso(t), "request": url_m, "market": m})
                self.state["cash"] = round(self.state["cash"] + payout, 4)
                rec = {
                    "type": "SETTLE", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                    "ticker": tk, "title": p["title"], "url": p["url"], "side": p["side"],
                    "contracts": p["contracts"], "price": per, "fee": 0.0, "cost_or_payout": payout, "pnl": pnl,
                    "result": m.get("result"), "settlement_value_dollars": m.get("settlement_value_dollars"),
                    "settlement_ts": m.get("settlement_ts"), "snapshot_file": fn, "snapshot_sha256": sha,
                    "entry_cost": p["cost"],
                    "entry_price": p.get("price"),
                    "entry_side_mid": p.get("entry_side_mid"),
                    "closing_yes_mid": p.get("latest_yes_mid"),
                    "closing_side_mid": p.get("latest_side_mid"),
                    "clv_vs_entry_price": p.get("clv_vs_entry_price"),
                    "clv_vs_entry_mid": p.get("clv_vs_entry_mid"),
                }
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self.state["closed"].append({
                    **p, "payout": payout, "pnl": pnl, "result": m.get("result"),
                    "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha,
                    "closing_yes_mid": p.get("latest_yes_mid"), "closing_side_mid": p.get("latest_side_mid"),
                })
                del self.state["positions"][tk]
                out.append(rec)
                continue

            # Mark-to-market & live CLV tracking on open positions
            try:
                ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 1})[0].get("orderbook_fp", {})
                yes_lv = ob.get("yes_dollars") or []
                no_lv = ob.get("no_dollars") or []
                yb = f(yes_lv[-1][0]) if yes_lv else 0.0
                nb = f(no_lv[-1][0]) if no_lv else 0.0
                ya = round(1.0 - nb, 4) if nb > 0 else 1.0
                bid = yb if p["side"] == "yes" else nb
                p["mark_bid"] = bid
                p["mark_value"] = round(bid * p["contracts"], 4)
                p["unrealized_pnl"] = round(p["mark_value"] - p["cost"], 4)
                # Update live CLV while market has a real two-sided quote
                if yb > 0 and ya < 1.0 and status == "active":
                    yes_mid = round(0.5 * (yb + ya), 4)
                    side_mid = yes_mid if p["side"] == "yes" else round(1.0 - yes_mid, 4)
                    p["latest_yes_bid"] = yb
                    p["latest_yes_ask"] = ya
                    p["latest_yes_mid"] = yes_mid
                    p["latest_side_mid"] = side_mid
                    p["clv_vs_entry_price"] = round(side_mid - f(p.get("price")), 4)
                    if p.get("entry_side_mid") is not None:
                        p["clv_vs_entry_mid"] = round(side_mid - f(p["entry_side_mid"]), 4)
                    p["clv_updated_utc"] = iso(now_utc())
                    self._record_mid(tk, yes_mid)
            except Exception as exc:  # noqa: BLE001
                log.warning("mark/CLV failed %s: %s", tk, exc)
        return out

    # ------------------------------------------------------------ model
    def build_signals(self, targets: set) -> dict:
        """targets: set of (series, date). Returns {(series, iso_date): signal dict}."""
        cfg = self.w
        active_series = sorted({s for (s, _) in targets if s in wm.CITIES})
        if not active_series:
            return {}

        # 1. Small-batch parallel METAR fetch (5 stations per request -> never hits 400-obs cap!)
        stations = [wm.CITIES[s]["station"] for s in active_series]
        try:
            metars = wm.fetch_metars(stations, hours=30, batch_size=5)
            metar_err = None
        except Exception as exc:  # noqa: BLE001
            metars, metar_err = {}, str(exc)
            log.warning("METAR fetch failed: %s", exc)

        # 2. Batched & cached deterministic (HRRR/NBM/ICON-D2/ECMWF/ICON) + ensemble + NWS
        det_ttl = float(cfg.get("forecast_cache_seconds", 900))
        ens_ttl = float(cfg.get("ensemble_cache_seconds", 1200))
        nws_ttl = float(cfg.get("nws_cache_seconds", 1800))
        try:
            det_map = wm.fetch_deterministic_batch(active_series, ttl_s=det_ttl)
        except Exception as exc:  # noqa: BLE001
            det_map = {}
            log.warning("Deterministic batch fetch failed: %s", exc)
        try:
            ens_map = wm.fetch_ensemble_batch(active_series, ttl_s=ens_ttl)
        except Exception as exc:  # noqa: BLE001
            ens_map = {}
            log.warning("Ensemble batch fetch failed: %s", exc)
        try:
            nws_map = wm.fetch_nws_batch(active_series, ttl_s=nws_ttl)
        except Exception as exc:  # noqa: BLE001
            nws_map = {}
            log.warning("NWS batch fetch failed: %s", exc)

        out = {}
        bias_overrides = cfg.get("station_bias_overrides") or {}
        apply_bias = bool(cfg.get("apply_station_bias", True))

        for s in active_series:
            days = sorted({d for (ss, d) in targets if ss == s})
            city = wm.CITIES[s]
            unit = city["unit"]
            z = ZoneInfo(city["tz"])
            local_now = now_utc().astimezone(z)
            local_hr = local_now.hour + local_now.minute / 60.0

            det_raw = det_map.get(s) or {}
            ens_raw = ens_map.get(s) or {}
            nws_raw = nws_map.get(s) or {}
            st_metars = metars.get(city["station"], [])

            bias_corr = 0.0
            if apply_bias:
                bias_corr = float(bias_overrides.get(s, wm.STATION_BIAS.get(s, 0.0)))

            for d in days:
                lead = (d - local_now.date()).days
                det_hi = wm.det_model_highs(det_raw, d, unit=unit)
                mem_hi = wm.ensemble_member_highs(ens_raw, d)
                nws_hi = wm.nws_high(nws_raw, city["tz"], d) if unit == "F" else None

                # Monotonic daily observed max (same-day only)
                obs_key = f"{city['station']}|{d.isoformat()}"
                prev_max = self.obs_max_history.get(obs_key) if lead == 0 else None
                obs = (
                    wm.observed_max(st_metars, city["tz"], d, unit=unit, prev_max=prev_max)
                    if lead == 0 else {"obs_max": None, "source": None, "n_obs": 0, "unit": unit}
                )
                if lead == 0 and obs["obs_max"] is not None:
                    if prev_max is None or obs["obs_max"] > float(prev_max):
                        self.obs_max_history[obs_key] = obs["obs_max"]

                margin = float(cfg.get("obs_rounding_margin_f", 0.5)) if unit == "F" else float(cfg.get("obs_rounding_margin_c", 0.2))
                lb = (obs["obs_max"] - margin) if obs["obs_max"] is not None else None

                if unit == "F":
                    sfloor = float(cfg.get("sigma_floor_same_day_f", 1.6)) if lead <= 0 else float(cfg.get("sigma_floor_next_day_f", 2.6))
                else:
                    sfloor = float(cfg.get("sigma_floor_same_day_c", 0.9)) if lead <= 0 else float(cfg.get("sigma_floor_next_day_c", 1.45))

                dist = wm.build_distribution(
                    det_highs=det_hi,
                    member_highs=mem_hi,
                    nws_hi=nws_hi,
                    unit=unit,
                    lead_days=lead,
                    bias_corr=bias_corr,
                    sigma_floor=sfloor,
                    lower_bound=lb,
                    local_hour=local_hr if lead == 0 else None,
                )
                n_src = dist.get("n_sources", 0) if dist.get("ok") else 0
                usable = bool(dist.get("ok")) and n_src >= int(cfg.get("min_forecast_sources", 2))
                out[(s, d.isoformat())] = {
                    "series": s, "city": city["city"], "station": city["station"], "cli": city["cli"],
                    "unit": unit, "target_date": d.isoformat(), "lead_days": lead,
                    "local_now": local_now.isoformat(timespec="minutes"),
                    "local_hour": round(local_hr, 2),
                    "usable": usable,
                    "metar_error": metar_err,
                    "obs_today": obs,
                    "upwind_enabled": False,
                    "distribution": {k: v for k, v in dist.items() if k != "prob_between"},
                    "_dist": dist,
                }

        self._save_obs_max()
        # Write clean audit snapshot of current signals
        (ROOT / "state" / "weather_signals.json").write_text(json.dumps({
            "utc": iso(now_utc()),
            "eastern": iso(now_utc().astimezone(ET)),
            "model_version": "V2",
            "signals": {f"{s}|{d}": {k: v for k, v in v.items() if k != "_dist"} for (s, d), v in out.items()},
        }, indent=2, sort_keys=True), encoding="utf-8")
        return out

    # ------------------------------------------------------------ market scan
    def scan_weather_markets(self) -> list[dict]:
        max_lead = int(self.w.get("max_lead_days", 0))
        out = []
        for s in self.series_list:
            unit = wm.CITIES[s]["unit"]
            try:
                resp = self.api.get("/markets", {"series_ticker": s, "status": "open", "limit": 200})[0]
            except Exception as exc:  # noqa: BLE001
                log.warning("scan %s failed: %s", s, exc)
                continue
            z = ZoneInfo(wm.CITIES[s]["tz"])
            today = now_utc().astimezone(z).date()
            for m in resp.get("markets", []):
                ed = event_date(m.get("event_ticker", ""))
                if ed is None:
                    continue
                lead = (ed - today).days
                if lead < 0 or lead > max_lead:
                    continue
                if wm.bucket_bounds(m, unit=unit) == "unknown":
                    continue
                m["_event_date"] = ed
                m["_series"] = s
                m["_unit"] = unit
                out.append(m)
        return out

    def maker_fee_rate(self, series_ticker: str) -> float:
        series = self._series(series_ticker)
        cfg_rate = self.w.get("maker_rate")
        if cfg_rate is not None:
            return float(cfg_rate)
        return fee_rate(series.get("fee_type") or "quadratic", is_taker=False, taker_rate=0.07)

    # ------------------------------------------------------------ order management (cancel-before-fill, FIFO queue)
    def process_orders(self, sigs: dict) -> tuple[list, list]:
        st = self.state
        orders = st.setdefault("open_orders", {})
        fills, cancels = [], []
        max_age_h = float(self.w.get("max_order_age_hours", 0.75))
        keep_edge = float(self.w.get("min_keep_edge", 0.02))
        max_edge = float(self.w.get("max_edge", 0.18))
        max_bid_drift = float(self.w.get("cancel_adverse_bid_drift", 0.03))
        max_fair_drop = float(self.w.get("cancel_fair_prob_drop", 0.03))
        cancel_before_close_min = float(self.w.get("cancel_before_close_minutes", 30))

        for oid, o in list(orders.items()):
            tk = o["ticker"]
            t = now_utc()
            try:
                mk_resp, _, url_m = self.api.get(f"/markets/{tk}")
                ob_resp, _, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
            except Exception as exc:  # noqa: BLE001
                log.warning("order check failed %s: %s", tk, exc)
                continue
            mk = mk_resp["market"]
            ob = ob_resp.get("orderbook_fp", {})
            yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
            yb = f(yes_lv[-1][0]) if yes_lv else 0.0
            nb = f(no_lv[-1][0]) if no_lv else 0.0
            ya = round(1.0 - nb, 4) if nb > 0 else 1.0
            na = round(1.0 - yb, 4) if yb > 0 else 1.0
            if yb > 0 and ya < 1.0:
                self._record_mid(tk, 0.5 * (yb + ya))

            side = o["side"]
            side_lv = yes_lv if side == "yes" else no_lv
            live_bid = yb if side == "yes" else nb
            live_ask = ya if side == "yes" else na
            last_yes = f(mk.get("last_price_dollars"))
            live_last = last_yes if side == "yes" else (round(1.0 - last_yes, 4) if last_yes > 0 else 1.0)
            live_vol = f(mk.get("volume_fp") or mk.get("volume"))
            limit_px = float(o["limit_price"])
            series_tk = tk.split("-")[0]
            unit = wm.CITIES.get(series_tk, {}).get("unit", "F")
            mrate = self.maker_fee_rate(series_tk)
            fee_mult = f(mk.get("fee_multiplier"), 1.0)

            # 1) cancel-before-fill checks (stale order + adverse drift + sanity cap)
            close_dt = ts(mk.get("close_time"))
            age_h = (t - ts(o["placed_utc"])).total_seconds() / 3600.0
            sig = sigs.get((series_tk, o["target_date"]))
            p_now = None
            reason = None
            if mk.get("status") != "active":
                reason = f"market_status_{mk.get('status')}"
            elif close_dt and (close_dt - t).total_seconds() < cancel_before_close_min * 60:
                reason = "close_approaching"
            elif age_h > max_age_h:
                reason = "order_expired"
            elif o.get("placed_side_bid") is not None and live_bid > 0 and (float(o["placed_side_bid"]) - live_bid) >= max_bid_drift - 1e-9:
                reason = "adverse_bid_drift"
            elif not sig or not sig.get("usable"):
                reason = "signal_unavailable"
            else:
                py = wm.bucket_prob(sig["_dist"], mk, unit=unit)
                if py is None:
                    reason = "model_unavailable"
                else:
                    p_now = py if side == "yes" else 1.0 - py
                    ev_now = p_now - limit_px - kalshi_fee(limit_px, 10, mrate, fee_mult, "centicent") / 10.0
                    if (float(o["fair_prob"]) - p_now) >= max_fair_drop - 1e-9:
                        reason = "fair_prob_dropped"
                    elif ev_now < keep_edge:
                        reason = "weather_edge_evaporated"
                    elif ev_now > max_edge:
                        reason = "edge_exceeded_sanity_cap"

            if reason:
                self._append("orders.jsonl", {
                    "event": "CANCELED", "utc": iso(t), "order_id": oid, "ticker": tk, "side": side,
                    "limit_price": limit_px, "reason": reason, "queue_ahead": o.get("queue_ahead"),
                    "fair_prob_now": round(p_now, 4) if p_now is not None else None,
                    "live_bid": live_bid, "live_ask": live_ask,
                })
                del orders[oid]
                cancels.append({"order_id": oid, "ticker": tk, "reason": reason})
                continue

            # 2) queue-aware FIFO maker fill simulation
            vol_delta = max(0.0, live_vol - float(o["last_volume"]))
            o["last_volume"] = live_vol
            touched_ask = live_ask <= limit_px + 1e-9
            queue_cleared = False
            if not touched_ask and vol_delta > 1e-9 and live_last <= limit_px + 1e-9:
                o["queue_ahead"] = round(max(0.0, float(o["queue_ahead"]) - vol_delta), 2)
                if o["queue_ahead"] <= 1e-9:
                    queue_cleared = True
            if not (touched_ask or queue_cleared):
                continue

            n = int(o["contracts"])
            fee = round(kalshi_fee(limit_px, n, mrate, fee_mult, "centicent"), 4)
            cost = round(n * limit_px + fee, 4)
            if cost > st["cash"] + 1e-9:
                self._append("orders.jsonl", {
                    "event": "CANCELED", "utc": iso(t), "order_id": oid, "ticker": tk, "side": side,
                    "limit_price": limit_px, "reason": "insufficient_cash",
                })
                del orders[oid]
                cancels.append({"order_id": oid, "ticker": tk, "reason": "insufficient_cash"})
                continue

            # Execute paper fill + record CLV baselines
            st["trade_seq"] += 1
            tid = f"P{st['trade_seq']:05d}"
            ev = round(p_now - limit_px - fee / n, 4)
            yes_mid = round(0.5 * (yb + ya), 4) if (yb > 0 and ya < 1.0) else None
            side_mid = (yes_mid if side == "yes" else round(1.0 - yes_mid, 4)) if yes_mid is not None else None
            clv_price = round(side_mid - limit_px, 4) if side_mid is not None else None

            sig_clean = {k: v for k, v in sig.items() if k != "_dist"}
            fn, sha = self._snapshot("trades", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tid}_{tk}.json", {
                "fetched_utc": iso(t), "trade_id": tid, "order_id": oid, "execution_style": "simulated_maker_fill_v2",
                "fill_trigger": "ask_crossed_limit" if touched_ask else "queue_cleared",
                "side": side, "limit_price": limit_px, "contracts": n, "fee": fee, "cost": cost,
                "maker_fee_rate": mrate, "fair_prob": round(p_now, 4), "ev_per_contract": ev,
                "entry_yes_bid": yb, "entry_yes_ask": ya, "entry_yes_mid": yes_mid, "entry_side_mid": side_mid,
                "weather_signal": sig_clean,
                "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
            })
            st["cash"] = round(st["cash"] - cost, 4)
            st["trades_today"] += 1
            st["positions"][tk] = {
                "trade_id": tid, "order_id": oid, "ticker": tk, "event_ticker": mk["event_ticker"],
                "city_day": o["city_day"], "city": o["city"], "target_date": o["target_date"],
                "title": o["title"], "url": o["url"], "side": side, "contracts": n, "price": limit_px,
                "fee": fee, "cost": cost, "opened_utc": iso(t), "eastern": iso(t.astimezone(ET)),
                "estimate": round(p_now, 4), "ev_per_contract": ev,
                "entry_yes_bid": yb, "entry_yes_ask": ya, "entry_yes_mid": yes_mid, "entry_side_mid": side_mid,
                "latest_yes_mid": yes_mid, "latest_side_mid": side_mid,
                "clv_vs_entry_price": clv_price, "clv_vs_entry_mid": 0.0 if side_mid is not None else None,
                "mark_bid": live_bid, "mark_value": round(live_bid * n, 4),
                "unrealized_pnl": round(live_bid * n - cost, 4),
                "snapshot_file": fn, "snapshot_sha256": sha,
            }
            rec = {
                "type": "OPEN", "trade_id": tid, "order_id": oid, "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                "ticker": tk, "title": o["title"], "url": o["url"], "side": side, "contracts": n, "price": limit_px,
                "fee": fee, "cost_or_payout": cost, "pnl": None, "estimate": round(p_now, 4),
                "ev_per_contract": ev, "entry_yes_mid": yes_mid, "entry_side_mid": side_mid,
                "fill_trigger": "ask_crossed_limit" if touched_ask else "queue_cleared",
                "snapshot_file": fn, "snapshot_sha256": sha,
            }
            self._append("trades.jsonl", rec)
            self._csv(rec)
            self._append("orders.jsonl", {
                "event": "FILLED", "utc": iso(t), "order_id": oid, "trade_id": tid, "ticker": tk, "side": side,
                "limit_price": limit_px, "contracts": n, "fee": fee, "cost": cost,
                "fill_trigger": rec["fill_trigger"], "entry_side_mid": side_mid,
            })
            del orders[oid]
            fills.append(rec)
        return fills, cancels


    # ------------------------------------------------------------ intraday exits (take-profit, thesis-flip, salvage stop)
    def _execute_sell(self, tk: str, p: dict, sell_price: float, is_taker: bool, exit_reason: str,
                      mk: dict, ob_resp: dict, url_m: str, url_ob: str, sig: dict | None,
                      p_now: float | None, live_bid: float, live_ask: float, fill_trigger: str,
                      sell_contracts: int | None = None) -> dict:
        st = self.state
        t = now_utc()
        total_n = int(p["contracts"])
        n = int(sell_contracts) if (sell_contracts is not None and 0 < int(sell_contracts) < total_n) else total_n
        is_partial = n < total_n
        alloc_cost = round(float(p["cost"]) * (n / total_n), 4) if is_partial else float(p["cost"])
        side = p["side"]
        series_tk = tk.split("-")[0]
        series = self._series(series_tk)
        fee_mult = f(mk.get("fee_multiplier") or series.get("fee_multiplier"), 1.0)
        rate = (
            float((self.cfg.get("expect") or {}).get("taker_rate", 0.07))
            if is_taker else self.maker_fee_rate(series_tk)
        )
        fee = round(kalshi_fee(sell_price, n, rate, fee_mult, "centicent"), 4)
        proceeds = round(n * sell_price - fee, 4)
        pnl = round(proceeds - alloc_cost, 4)
        (self.dir_proof / "exits").mkdir(parents=True, exist_ok=True)
        sig_clean = {k: v for k, v in sig.items() if k != "_dist"} if sig else None
        fn, sha = self._snapshot("exits", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{exit_reason}_{tk}.json", {
            "fetched_utc": iso(t), "trade_id": p["trade_id"], "exit_reason": exit_reason,
            "execution_style": "simulated_taker_exit_v2" if is_taker else "simulated_maker_tp_sell_v2",
            "fill_trigger": fill_trigger, "side": side, "sell_price": sell_price, "contracts": n,
            "fee_rate": rate, "fee": fee, "proceeds": proceeds, "pnl": pnl,
            "entry_price": p.get("price"), "entry_cost": p["cost"],
            "fair_prob_at_exit": round(p_now, 4) if p_now is not None else None,
            "live_bid": live_bid, "live_ask": live_ask,
            "weather_signal": sig_clean, "position": p,
            "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
        })
        st["cash"] = round(st["cash"] + proceeds, 4)
        rec = {
            "type": "SELL", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
            "ticker": tk, "title": p["title"], "url": p["url"], "side": side, "contracts": n,
            "price": sell_price, "fee": fee, "cost_or_payout": proceeds, "pnl": pnl,
            "entry_cost": alloc_cost, "entry_price": p.get("price"), "exit_reason": exit_reason,
            "fair_prob_at_exit": round(p_now, 4) if p_now is not None else None,
            "entry_side_mid": p.get("entry_side_mid"),
            "closing_yes_mid": p.get("latest_yes_mid"), "closing_side_mid": p.get("latest_side_mid"),
            "clv_vs_entry_price": p.get("clv_vs_entry_price"), "clv_vs_entry_mid": p.get("clv_vs_entry_mid"),
            "snapshot_file": fn, "snapshot_sha256": sha,
        }
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self._append("orders.jsonl", {
            "event": "EARLY_EXIT_SELL", "utc": iso(t), "trade_id": p["trade_id"], "ticker": tk,
            "side": side, "exit_reason": exit_reason, "sell_price": sell_price, "contracts": n,
            "fee": fee, "proceeds": proceeds, "pnl": pnl, "fill_trigger": fill_trigger, "sha256": sha,
        })
        st["closed"].append({
            **p, "contracts": n, "cost": alloc_cost, "payout": proceeds, "pnl": pnl,
            "result": f"early_exit_{exit_reason}", "early_exit": True, "partial_exit": is_partial,
            "exit_reason": exit_reason, "exit_price": sell_price,
            "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha,
            "closing_yes_mid": p.get("latest_yes_mid"), "closing_side_mid": p.get("latest_side_mid"),
        })
        if is_partial:
            rem_n = total_n - n
            p["contracts"] = rem_n
            p["cost"] = round(float(p["cost"]) - alloc_cost, 4)
            p["fee"] = round(f(p.get("fee")) * (rem_n / total_n), 4)
            p["partial_tp_done"] = True
        else:
            del st["positions"][tk]
        st.get("tp_orders", {}).pop(tk, None)
        log.info("early exit %s (%s%s) %s %d/%d @ %.2f pnl=%+.4f", tk, exit_reason, " PARTIAL" if is_partial else "", side, n, total_n, sell_price, pnl)
        return rec

    def manage_exits(self, sigs: dict) -> dict:
        """Intraday early-exit engine:
        1) Maker take-profit sells (capture the move when market reprices to fair value)
        2) Thesis-invalidation exit (market overpaying vs updated fair value)
        3) Low-recovery salvage stop-loss & late-day cut (never ride dead buckets to $0.00)."""
        ecfg = self.w.get("exits") or {}
        counts = {"tp_posted": 0, "tp_repriced": 0, "tp_filled": 0, "tp_canceled": 0, "early_exits": 0, "salvage_stops": 0}
        if not ecfg.get("enabled", True):
            return counts
        st = self.state
        tp_orders = st.setdefault("tp_orders", {})
        taker_rate = float((self.cfg.get("expect") or {}).get("taker_rate", 0.07))
        tp_min_profit = float(ecfg.get("tp_min_profit", 0.05))
        tp_fair_buffer = float(ecfg.get("tp_fair_buffer", 0.015))
        thesis_flip_buf = float(ecfg.get("thesis_flip_buffer", 0.02))
        min_salvage_bid = float(ecfg.get("min_salvage_bid", 0.02))
        salvage_max_fair = float(ecfg.get("salvage_max_fair", 0.12))
        salvage_min_entry = float(ecfg.get("salvage_min_entry_price", 0.20))
        salvage_fair_ratio = float(ecfg.get("salvage_fair_drop_ratio", 0.50))
        salvage_px_ratio = float(ecfg.get("salvage_price_ratio", 0.55))
        late_hr = float(ecfg.get("late_day_cut_hour_local", 15.5))
        late_max_fair = float(ecfg.get("late_day_max_fair", 0.20))
        partial_max_entry = float(ecfg.get("partial_tp_max_entry", 0.45))
        partial_frac = float(ecfg.get("partial_tp_fraction", 0.50))
        runner_tp_min_profit = float(ecfg.get("runner_tp_min_profit", 0.25))
        runner_tp_cap = float(ecfg.get("runner_tp_cap", 0.92))

        # Clean up any orphan tp_orders for positions no longer open
        for tk in list(tp_orders):
            if tk not in st["positions"]:
                del tp_orders[tk]

        for tk, p in list(st["positions"].items()):
            t = now_utc()
            try:
                mk_resp, _, url_m = self.api.get(f"/markets/{tk}")
                ob_resp, _, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
            except Exception as exc:  # noqa: BLE001
                log.warning("exit check failed %s: %s", tk, exc)
                continue
            mk = mk_resp["market"]
            if mk.get("status") not in ("active", "open"):
                if tk in tp_orders:
                    del tp_orders[tk]
                    counts["tp_canceled"] += 1
                continue

            ob = ob_resp.get("orderbook_fp", {})
            yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
            yb = f(yes_lv[-1][0]) if yes_lv else 0.0
            nb = f(no_lv[-1][0]) if no_lv else 0.0
            ya = round(1.0 - nb, 4) if nb > 0 else 1.0
            na = round(1.0 - yb, 4) if yb > 0 else 1.0
            side = p["side"]
            live_bid = yb if side == "yes" else nb
            live_ask = ya if side == "yes" else na
            last_yes = f(mk.get("last_price_dollars"))
            live_last = last_yes if side == "yes" else (round(1.0 - last_yes, 4) if last_yes > 0 else 0.0)
            live_vol = f(mk.get("volume_fp") or mk.get("volume"))

            series_tk = tk.split("-")[0]
            unit = wm.CITIES.get(series_tk, {}).get("unit", "F")
            sig = sigs.get((series_tk, p.get("target_date")))
            p_now = None
            if sig and sig.get("usable"):
                py = wm.bucket_prob(sig["_dist"], mk, unit=unit)
                if py is not None:
                    p_now = py if side == "yes" else 1.0 - py

            entry_px = f(p.get("price"))
            entry_fair = f(p.get("estimate"), entry_px)
            fee_mult = f(mk.get("fee_multiplier"), 1.0)
            n = int(p["contracts"])

            # 0) Cancel stale TP orders on dead 0c contracts (no live bid & near-0 ask/fair)
            s = tp_orders.get(tk)
            if live_bid < min_salvage_bid and (live_ask <= 0.03 or (p_now is not None and p_now <= 0.03)):
                if s:
                    self._append("orders.jsonl", {"event": "TP_CANCELED", "utc": iso(t), "tp_id": s.get("tp_id"),
                                                  "ticker": tk, "side": side, "limit_price": s.get("limit_price"),
                                                  "reason": "dead_contract_no_bid"})
                    del tp_orders[tk]
                    counts["tp_canceled"] += 1
                continue

            # 1) Check if existing resting maker take-profit sell filled (with realistic price improvement)
            if s:
                L = float(s["limit_price"])
                bid_hit = live_bid >= L - 1e-9
                traded_hit = live_vol > float(s.get("ref_volume", 0)) + 1e-9 and live_last >= L - 1e-9
                if bid_hit or traded_hit:
                    fill_px = max(L, live_bid) if bid_hit else L
                    do_partial = (entry_px < partial_max_entry and n >= 2 and not p.get("partial_tp_done"))
                    sell_n = max(1, int(round(n * partial_frac))) if do_partial else None
                    self._execute_sell(
                        tk, p, fill_px, False, "take_profit_partial" if do_partial else "take_profit_fair",
                        mk, ob_resp, url_m, url_ob, sig, p_now, live_bid, live_ask,
                        "best_bid_reached_limit" if bid_hit else "trade_printed_at_limit",
                        sell_contracts=sell_n,
                    )
                    counts["tp_filled"] += 1
                    counts["early_exits"] += 1
                    continue

            # 2) Immediate taker exits (only if there is a real live bid >= min_salvage_bid)
            if live_bid >= min_salvage_bid and p_now is not None:
                taker_fee_per = kalshi_fee(live_bid, n, taker_rate, fee_mult, "centicent") / max(1, n)
                net_bid = live_bid - taker_fee_per
                underwater = live_bid < entry_px - 1e-9
                local_hr = float(sig.get("local_hour", 12.0)) if sig else 12.0
                lead_days = int(sig.get("lead_days", 0)) if sig else 0

                # 2a) Salvage stop-loss (never ride a dead bucket to $0.00!)
                killed_by_obs = p_now <= 0.03
                low_recovery = (entry_px >= salvage_min_entry and p_now <= salvage_max_fair)
                severe_deterioration = (p_now <= salvage_fair_ratio * entry_fair and live_bid <= salvage_px_ratio * entry_px)
                if underwater and (killed_by_obs or low_recovery or severe_deterioration):
                    self._execute_sell(
                        tk, p, live_bid, True, "salvage_stop", mk, ob_resp, url_m, url_ob, sig, p_now,
                        live_bid, live_ask, "taker_salvage_bid",
                    )
                    counts["early_exits"] += 1
                    counts["salvage_stops"] += 1
                    continue

                # 2b) Late-day cut (after 3:30 PM local, underwater with low recovery prob)
                if underwater and lead_days == 0 and local_hr >= late_hr and p_now < late_max_fair:
                    self._execute_sell(
                        tk, p, live_bid, True, "late_day_cut", mk, ob_resp, url_m, url_ob, sig, p_now,
                        live_bid, live_ask, "taker_late_day_bid",
                    )
                    counts["early_exits"] += 1
                    counts["salvage_stops"] += 1
                    continue

                # 2c) Thesis-flip exit (market bid is now overpaying above our updated fair value)
                if live_bid >= p_now + thesis_flip_buf and net_bid >= p_now + 0.01:
                    self._execute_sell(
                        tk, p, live_bid, True, "thesis_flip", mk, ob_resp, url_m, url_ob, sig, p_now,
                        live_bid, live_ask, "taker_thesis_flip_bid",
                    )
                    counts["early_exits"] += 1
                    continue

                # 2d) Instant take-profit if bid jumped cleanly past our fair-value profit target
                eff_min_prof = runner_tp_min_profit if p.get("partial_tp_done") else tp_min_profit
                if net_bid >= entry_px + eff_min_prof and live_bid >= p_now - tp_fair_buffer:
                    do_partial = (entry_px < partial_max_entry and n >= 2 and not p.get("partial_tp_done"))
                    sell_n = max(1, int(round(n * partial_frac))) if do_partial else None
                    self._execute_sell(
                        tk, p, live_bid, True, "take_profit_partial" if do_partial else "take_profit_fair",
                        mk, ob_resp, url_m, url_ob, sig, p_now, live_bid, live_ask, "taker_instant_take_profit",
                        sell_contracts=sell_n,
                    )
                    counts["early_exits"] += 1
                    counts["tp_filled"] += 1
                    continue

            # 3) Post or reprice passive resting maker take-profit sell order
            if p_now is not None:
                if p.get("partial_tp_done"):
                    target_L = round(min(max(p_now - tp_fair_buffer, entry_px + runner_tp_min_profit), runner_tp_cap), 2)
                else:
                    target_L = round(max(p_now - tp_fair_buffer, entry_px + tp_min_profit), 2)
                if live_bid > 0:
                    target_L = max(target_L, round(live_bid + 0.01, 2))
                if target_L <= 0.98 and target_L >= entry_px + tp_min_profit - 1e-9:
                    if not s:
                        tp_orders[tk] = {
                            "tp_id": f"TP-{p['trade_id']}", "ticker": tk, "side": side,
                            "limit_price": target_L, "ref_volume": live_vol,
                            "fair_prob": round(p_now, 4), "posted_utc": iso(t),
                        }
                        self._append("orders.jsonl", {"event": "TP_POSTED", **tp_orders[tk]})
                        counts["tp_posted"] += 1
                    elif abs(float(s["limit_price"]) - target_L) >= 0.01 - 1e-9:
                        s["limit_price"] = target_L
                        s["ref_volume"] = live_vol
                        s["fair_prob"] = round(p_now, 4)
                        s["repriced_utc"] = iso(t)
                        self._append("orders.jsonl", {"event": "TP_REPRICED", **s})
                        counts["tp_repriced"] += 1
                    else:
                        s["ref_volume"] = live_vol
        return counts

    # ------------------------------------------------------------ evaluate one market
    def _city_day_count(self, city_day: str) -> int:
        n = sum(1 for p in self.state["positions"].values() if p.get("city_day") == city_day or p.get("event_ticker") == city_day)
        n += sum(1 for o in self.state.get("open_orders", {}).values() if o.get("city_day") == city_day or o.get("event_ticker") == city_day)
        return n

    def evaluate_market(self, m: dict, sig: dict) -> dict:
        cfg = self.w
        tk = m["ticker"]
        series_tk = m["_series"]
        unit = m["_unit"]
        t = now_utc()
        title = (m.get("title") or "") + (" — " + m["yes_sub_title"] if m.get("yes_sub_title") else "")
        base = {"utc": iso(t), "ticker": tk, "series": series_tk, "city": sig["city"], "target_date": sig["target_date"],
                "title": title[:140], "action": "veto", "vetoes": []}

        # Cheap pre-checks before hitting orderbook API
        if tk in self.state["positions"] or any(o["ticker"] == tk for o in self.state.get("open_orders", {}).values()):
            return {**base, "vetoes": ["already_open_or_ordered"]}
        if self._city_day_count(m["event_ticker"]) >= int(cfg.get("max_positions_per_city_day", 2)):
            return {**base, "vetoes": ["max_positions_per_city_day"]}

        # Same-day local entry time window guard (no blind 4 AM bids!)
        if sig.get("lead_days", 0) == 0:
            hr = float(sig.get("local_hour", 12.0))
            win_start = float(cfg.get("entry_start_hour_local", 10.0))
            win_end = float(cfg.get("entry_end_hour_local", 15.5))
            if hr < win_start or hr > win_end:
                return {**base, "local_hour": hr, "vetoes": ["outside_local_entry_window"]}

        close_dt = ts(m.get("close_time"))
        min_mins = float(cfg.get("min_minutes_to_close", 60))
        if close_dt and (close_dt - t).total_seconds() < min_mins * 60:
            return {**base, "vetoes": ["too_close_to_expiry"]}

        oi = f(m.get("open_interest_fp") or m.get("open_interest"))
        if oi < float(cfg.get("min_open_interest", 100)):
            return {**base, "oi": oi, "vetoes": ["low_open_interest"]}

        if not sig.get("usable"):
            return {**base, "vetoes": ["signal_not_usable"]}

        py = wm.bucket_prob(sig["_dist"], m, unit=unit)
        if py is None:
            return {**base, "vetoes": ["bucket_unparseable"]}

        # Fetch live orderbook & market
        try:
            mk_resp, _, url_m = self.api.get(f"/markets/{tk}")
            ob_resp, _, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
        except Exception as exc:  # noqa: BLE001
            return {**base, "vetoes": [f"api_error:{str(exc)[:60]}"]}

        mk = mk_resp["market"]
        ob = ob_resp.get("orderbook_fp", {})
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb = f(yes_lv[-1][0]) if yes_lv else 0.0
        nb = f(no_lv[-1][0]) if no_lv else 0.0
        ya = round(1.0 - nb, 4) if nb > 0 else 1.0
        na = round(1.0 - yb, 4) if yb > 0 else 1.0
        spread = round(ya - yb, 4) if (yb > 0 and ya < 1.0) else 1.0
        yes_mid = round(0.5 * (yb + ya), 4) if (yb > 0 and ya < 1.0) else None
        if yes_mid is not None:
            self._record_mid(tk, yes_mid)

        base.update({"py": round(py, 4), "yb": yb, "ya": ya, "spread": spread, "yes_mid": yes_mid})

        max_spread = float(cfg.get("max_spread", 0.10))
        if yb <= 0 or nb <= 0 or spread > max_spread + 1e-9:
            return {**base, "vetoes": ["wide_or_empty_spread"]}

        min_px = float(cfg.get("min_price", 0.05))
        max_px = float(cfg.get("max_price", 0.92))
        min_edge = float(cfg.get("min_edge", 0.04))
        max_edge = float(cfg.get("max_edge", 0.18))
        mrate = self.maker_fee_rate(series_tk)
        queue_jump = bool(cfg.get("queue_jump", True))
        fee_mult = f(mk.get("fee_multiplier"), 1.0)

        # Evaluate both YES and NO passive maker limit prices (improve best bid by 1c when spread >= 2c, never cross ask)
        cands = []
        veto_notes = []
        for side, p_fair, bid, ask, lv in (("yes", py, yb, ya, yes_lv), ("no", 1.0 - py, nb, na, no_lv)):
            join_px = round(bid, 2)
            limit_px = round(bid + 0.01, 2) if (queue_jump and (ask - bid) >= 0.02 - 1e-9) else join_px
            if limit_px >= ask - 1e-9:
                limit_px = join_px
            # +1c queue jump, but if the improved price breaks the price band or min net edge,
            # fall back to joining best_bid (queue_ahead = top bid size).
            tries = [limit_px, join_px] if limit_px > join_px + 1e-9 else [limit_px]
            picked = None
            for cand_px in tries:
                if cand_px < min_px or cand_px > max_px or cand_px >= ask - 1e-9:
                    continue
                c_fee = kalshi_fee(cand_px, 10, mrate, fee_mult, "centicent") / 10.0
                c_ev = p_fair - cand_px - c_fee
                if c_ev >= min_edge:
                    picked = (cand_px, c_fee, c_ev)
                    break
            if picked is None:
                continue
            limit_px, fee_per, ev = picked
            if ev > max_edge:
                veto_notes.append(f"edge_too_extreme_sanity_cap({side}:ev={ev:.3f}>{max_edge:.2f})")
                continue
            # Check adverse price momentum
            if yes_mid is not None:
                is_adv, mom_d = self._adverse_momentum(tk, side, yes_mid)
                if is_adv:
                    veto_notes.append(f"adverse_price_momentum({side}:delta={mom_d:+.3f})")
                    continue
            cands.append({
                "side": side, "p_fair": p_fair, "bid": bid, "ask": ask,
                "limit_price": limit_px, "fee_per": fee_per, "ev": ev, "lv": lv,
            })

        if not cands:
            return {**base, "vetoes": veto_notes if veto_notes else ["no_edge_after_fees"]}

        best = max(cands, key=lambda c: c["ev"])

        # Quarter-Kelly sizing capped at stake_frac (2%) and max_dollars_per_trade ($20)
        eq_base = max(self.equity(), float(self.cfg["start_bankroll"]) * 0.5)
        stake_frac = float(cfg.get("stake_frac", 0.02))
        kelly_frac = float((self.cfg.get("reserve") or {}).get("kelly_fraction", 0.25))
        unit_cost = best["limit_price"] + best["fee_per"]
        kelly_raw = max(0.0, (best["p_fair"] - unit_cost) / max(1e-6, 1.0 - unit_cost))
        kelly_stake = eq_base * kelly_frac * kelly_raw
        pending = sum(float(o["est_cost"]) for o in self.state.get("open_orders", {}).values())
        room = self.risk["max_open_exposure"] - self.open_exposure() - pending
        avail = self.state["cash"] - pending
        stake = min(kelly_stake, eq_base * stake_frac, float(self.risk.get("max_dollars_per_trade", 20)), room, avail)

        n = int(math.floor(stake / unit_cost + 1e-9))
        min_order_dollars = float(cfg.get("min_order_dollars", 5.0))
        if n <= 0 or n * unit_cost < min_order_dollars:
            return {**base, "vetoes": ["exposure_or_kelly_dust_limit"], "best_ev": round(best["ev"], 4)}

        est_cost = round(n * unit_cost, 4)
        self.state["order_seq"] = self.state.get("order_seq", 0) + 1
        oid = f"O{self.state['order_seq']:05d}"
        (self.dir_proof / "orders").mkdir(parents=True, exist_ok=True)
        sig_clean = {k: v for k, v in sig.items() if k != "_dist"}
        fn, sha = self._snapshot("orders", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{oid}_{tk}.json", {
            "fetched_utc": iso(t), "order_id": oid, "execution_style": "simulated_maker_limit_order_v2",
            "side": best["side"], "limit_price": best["limit_price"], "contracts": n, "est_cost": est_cost,
            "fair_prob": round(best["p_fair"], 4), "ev_per_contract": round(best["ev"], 4),
            "maker_fee_rate": mrate, "yes_mid": yes_mid, "weather_signal": sig_clean,
            "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
        })
        q_ahead = queue_ahead_at_limit(best["lv"], best["limit_price"])
        rec = {
            "order_id": oid, "placed_utc": iso(t), "eastern": iso(t.astimezone(ET)), "ticker": tk,
            "event_ticker": mk["event_ticker"], "city_day": mk["event_ticker"], "city": sig["city"],
            "target_date": sig["target_date"], "title": title[:160], "url": market_url(mk),
            "side": best["side"], "limit_price": best["limit_price"], "placed_side_bid": best["bid"],
            "contracts": n, "est_cost": est_cost, "fair_prob": round(best["p_fair"], 4),
            "ev_per_contract": round(best["ev"], 4), "queue_ahead": q_ahead,
            "last_volume": f(mk.get("volume_fp") or mk.get("volume")),
            "snapshot_file": fn, "snapshot_sha256": sha,
        }
        self.state.setdefault("open_orders", {})[oid] = rec
        self._append("orders.jsonl", {"event": "PLACED", **rec})
        return {**base, "action": "order_placed", "order_id": oid, "side": best["side"],
                "limit_price": best["limit_price"], "contracts": n, "ev": round(best["ev"], 4)}

    # ------------------------------------------------------------ cycle
    def cycle(self) -> dict:
        t0 = time.time()
        st = self.state
        st["cycles"] = st.get("cycles", 0) + 1
        today = now_utc().astimezone(ET).strftime("%Y-%m-%d")
        if st.get("day") != today:
            st["day"] = today
            st["day_start_equity"] = round(self.equity(), 4)
            st["trades_today"] = 0

        settled = self.settle_and_mark()
        eq = self.equity()
        day_pnl = eq - float(st.get("day_start_equity") or eq)

        halted = None
        if day_pnl <= -float(self.risk["daily_loss_stop"]):
            halted = "daily_loss_stop"
        elif st["trades_today"] >= int(self.risk["max_trades_per_day"]):
            halted = "max_trades_per_day"
        elif getattr(self, "no_new_trades", False):
            halted = "window_ended"

        listed = self.scan_weather_markets()
        targets = {(m["_series"], m["_event_date"]) for m in listed}
        # Include dates for open positions so manage_exits always has fresh signals
        for p in (st.get("positions") or {}).values():
            try:
                targets.add((p["ticker"].split("-")[0], date.fromisoformat(p["target_date"])))
            except Exception:  # noqa: BLE001
                pass
        # Also include dates for open orders so we can always evaluate cancel conditions
        for o in (st.get("open_orders") or {}).values():
            try:
                targets.add((o["ticker"].split("-")[0], date.fromisoformat(o["target_date"])))
            except Exception:  # noqa: BLE001
                pass

        sigs = self.build_signals(targets)
        self.signals = sigs
        fills, cancels = self.process_orders(sigs)
        exit_counts = self.manage_exits(sigs)

        counts = {
            "settled": len(settled), "listed": len(listed), "signals_usable": sum(1 for s in sigs.values() if s.get("usable")),
            "orders_canceled": len(cancels), "trades": len(fills), "orders_placed": 0,
            "tp_orders": len(st.get("tp_orders") or {}), **exit_counts,
            "vetoed": 0, "veto_extreme_edge": 0, "veto_time_window": 0, "veto_momentum": 0,
        }

        if not halted:
            for m in listed:
                sig = sigs.get((m["_series"], m["_event_date"].isoformat()))
                if not sig:
                    continue
                ev_res = self.evaluate_market(m, sig)
                self._append("decisions.jsonl", ev_res)
                if ev_res["action"] == "order_placed":
                    counts["orders_placed"] += 1
                else:
                    counts["vetoed"] += 1
                    vs = " ".join(ev_res.get("vetoes") or [])
                    if "edge_too_extreme" in vs:
                        counts["veto_extreme_edge"] += 1
                    if "outside_local_entry_window" in vs:
                        counts["veto_time_window"] += 1
                    if "adverse_price_momentum" in vs:
                        counts["veto_momentum"] += 1

        eq = self.equity()
        self._save()
        rec = {
            "utc": iso(now_utc()), "eastern": iso(now_utc().astimezone(ET)), "status": halted or "ok",
            "model_version": "V2",
            "cash": round(st["cash"], 4), "open_cost": round(self.open_exposure(), 4), "equity_mtm": round(eq, 4),
            "open_positions": len(st["positions"]), "open_orders": len(st.get("open_orders") or {}),
            "api_calls": self.api.calls, "secs": round(time.time() - t0, 1), **counts,
        }
        self._append("cycles.jsonl", rec)
        self._append("equity.jsonl", {k: rec[k] for k in ("utc", "cash", "open_cost", "equity_mtm", "open_positions")})
        log.info("cycle %s", rec)
        return rec


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until", default="2026-12-22T09:00:00-05:00")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    desk = WeatherDesk()
    until = datetime.fromisoformat(args.until)
    while True:
        if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
            log.info("STOP kill switch detected; exiting cleanly.")
            return 0
        desk.no_new_trades = now_utc() >= until
        try:
            desk.cycle()
        except Exception as exc:  # noqa: BLE001
            log.exception("cycle failed: %s", exc)
            desk._append("cycles.jsonl", {"utc": iso(now_utc()), "status": "error", "detail": str(exc)[:500]})
        if args.once:
            return 0
        if desk.no_new_trades and not desk.state["positions"] and not desk.state.get("open_orders"):
            (ROOT / "state" / "FINISHED").write_text(iso(now_utc()))
            return 0
        for _ in range(int(desk.cfg["interval_seconds"])):
            if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
                break
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
