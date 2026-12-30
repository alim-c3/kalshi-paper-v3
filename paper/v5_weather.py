"""V5 weather paper portfolios (Dec 30, 2026). Reuses Computer Two's physics signal stack by subclassing;
computer_two itself is not modified.

v5_weather_no      NO on brackets the model puts under ~10% while the Kalshi YES mid is >= 25%.
                   Never buys YES on exact brackets at 25-45c, never buys 5-13c longshots.
                   Same-day 8:00 local until t_peak_local, plus next-day evening entries 18:00-22:00 local (EXP-10).
v5_weather_locked  After t_peak_local, METAR high-so-far decides brackets the market still prices with lag:
                   - bracket topped (obs > cap): buy NO if NO <= 95c
                   - 'greater' threshold cleared: buy YES if YES >= 50c
                   - 'less' bracket still alive and temp falling >= 1.5F (0.8C) below the high, >= 1h after peak: buy YES >= 50c
                   - between-bracket containing the high, same falling condition, only if obs is >= 1F inside both edges: buy YES >= 50c

Common: flat 2% (1% after 10% drawdown), 30% max open exposure, 3% per city-day, one bracket per city-day,
sanity cap skip+log if edge > 20c, hold to settlement, salvage METAR-dead or fair <= 1c while bid >= 2c,
CLV vs Kalshi mid (14:00 local or 30 min after late entry), cross-bot one-bet-per-city-day across the V5 batch,
EXP-16 no-monitor-no-entry if previous cycle > 20 min ago, calibration whitelist from research/v5_calibration.
"""
from __future__ import annotations

import json
import logging
import sys
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper import weather_model as wm  # noqa: E402
from paper.engine import f, iso, now_utc, ts  # noqa: E402
from paper.v3_common import maker_limit, run_cli, summarize_orderbook  # noqa: E402
from paper.v3_weather import V3_CITIES, _round_settle, bracket_top_value, deg_margin, event_date  # noqa: E402
from paper.v4_computer_two import ComputerTwoDesk  # noqa: E402
from paper import v5_common as v5  # noqa: E402

log = logging.getLogger("paper.v5_weather")
WHITELIST = CODE / "research" / "v5_calibration" / "whitelist.json"

# Final calibration (Dec 30, 2026). Enforced in code because the v3-state branch restores whitelist.json.
CALIBRATED = {
    "no_sleeve": {"cities": "ALL", "yes_mid_bands": [[0.10, 0.60]], "min_yes_mid": 0.10,
                  "max_model_pyes": 0.20, "min_edge": 0.02},
    "locked_sleeve": {"cities": "ALL", "allowed_reasons": ["topped_by_obs", "greater_cleared_by_obs"],
                      "min_side_price": 0.70, "max_side_price": 0.97},
}
DEFAULT_WHITELIST = {"source": "calibrated_code_default", **CALIBRATED}


def load_whitelist() -> dict:
    try:
        wl = json.loads(WHITELIST.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        wl = {}
    wl = dict(wl)
    for sleeve, vals in CALIBRATED.items():
        wl[sleeve] = {**(wl.get(sleeve) or {}), **vals}
    return wl


def _city_ok(wl_cities, series: str) -> bool:
    return wl_cities == "ALL" or series in (wl_cities or [])


class V5WeatherDesk(ComputerTwoDesk):
    name = "v5_weather_base"
    prefix = "V5W"
    mode = "no"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.wl = load_whitelist()
        self._monitor_blocked = False

    # ---------------------------------------------------------------- helpers
    def _city_day_busy(self, key: str) -> bool:
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            if obj.get("group_key") == key:
                return True
        return key in (self.state.get("traded_city_days") or [])

    def _sized_dollars(self, key: str, fair_side: float, cost_per: float) -> tuple[float, float, dict]:
        return v5.v5_stake(self, fair_side, cost_per, key)

    def _place(self, m: dict, side: str, key: str, edge: float, fair_side: float, sleeve: str, extra: dict) -> bool:
        bid, ask = self.side_bid_ask(m, side)
        if bid <= 0 or ask <= 0 or ask >= 1.0:
            return False
        L = maker_limit(bid, ask)
        fee_mult = f(m.get("fee_multiplier"), 1.0)
        fee_per = kalshi_fee(L, 10, 0.0175, fee_mult, "centicent") / 10.0
        edge_at_limit = round(fair_side - (L + fee_per), 4)
        if edge_at_limit > v5.SANITY_EDGE_CAP:
            v5._log_conflict({"type": "sanity_skip", "portfolio": self.name, "ticker": m["ticker"], "side": side,
                              "edge": edge_at_limit, "limit": L})
            return False
        if edge_at_limit < float(extra.get("min_edge", 0.04)) - 1e-9:
            return False
        dollars, frac, det = self._sized_dollars(key, fair_side, L + fee_per)
        n, fee = self.compute_contracts(dollars, L, 0.0175, fee_mult)
        if n < 1:
            return False
        ok, why = v5.try_claim(self.name, key, m["ticker"])
        if not ok:
            return False
        ob = {}
        try:
            ob = self.api.get(f"/markets/{m['ticker']}/orderbook", {"depth": 10})[0]
        except Exception:  # noqa: BLE001
            pass
        try:
            depth = summarize_orderbook(ob, side, L)
        except Exception:  # noqa: BLE001
            depth = None
        self.place_maker_order_v4(
            m=m, side=side, limit_price=L, contracts=n, fee_est=fee, ob=ob, book_depth=depth,
            meta={"group_key": key, "sleeve": sleeve, "estimate": round(fair_side, 4),
                  "entry_edge": edge_at_limit, "tier_pct": frac, "sizing": det, **extra},
        )
        return True

    # ---------------------------------------------------------------- NO sleeve
    def _scan_no(self, by_series: dict) -> dict:
        c = {"scanned": 0, "candidates": 0, "placed": 0, "sanity_skips": 0, "whitelist_skips": 0}
        wl = (self.wl.get("no_sleeve") or {})
        max_pyes = float(wl.get("max_model_pyes", 0.20))
        min_edge = float(wl.get("min_edge", 0.02))
        bands = wl.get("yes_mid_bands") or [[0.15, 0.40]]
        min_yes_mid = float(wl.get("min_yes_mid", 0.15))
        cities = wl.get("cities", "ALL")
        evening = self.wl.get("evening_sleeve") or {}
        for series, mkts in by_series.items():
            meta = V3_CITIES.get(series)
            if not meta:
                continue
            for m in mkts:
                c["scanned"] += 1
                if m.get("status") not in ("active", "open"):
                    continue
                day = event_date(m.get("event_ticker") or m["ticker"])
                sig = self.signals.get((series, day)) if day else None
                if not sig or not sig["dist"].get("ok") or int(sig["dist"].get("n_sources", 0)) < 2:
                    continue
                lead = sig["lead_days"]
                if lead == 0:
                    hr = sig.get("local_hour")
                    if hr is None or hr < 8.0 or hr >= float(sig.get("t_peak_local") or 14.0):
                        continue
                    sleeve = "no_same_day"
                elif lead == 1:
                    loc = now_utc().astimezone(ZoneInfo(meta["tz"]))
                    hr = loc.hour + loc.minute / 60.0
                    if not (18.0 <= hr < 22.0):
                        continue
                    if not _city_ok(evening.get("cities", "ALL"), series):
                        pass  # log-only, never blocks
                    sleeve = "no_evening_next_day"
                else:
                    continue
                if not _city_ok(cities, series):
                    c["whitelist_flags"] = c.get("whitelist_flags", 0) + 1  # log-only, never blocks
                yb, ya = self.side_bid_ask(m, "yes")
                if yb <= 0 or ya <= 0 or (ya - yb) > 0.10 + 1e-9:
                    continue
                yes_mid = 0.5 * (yb + ya)
                if yes_mid < min_yes_mid - 1e-9:
                    continue
                if not any(lo - 1e-9 <= yes_mid <= hi + 1e-9 for lo, hi in bands):
                    c["whitelist_skips"] += 1
                    continue
                p_yes = wm.bucket_prob(sig["dist"], m, unit=sig["unit"])
                if p_yes is None or p_yes > max_pyes + 1e-9:
                    continue
                nb, na = self.side_bid_ask(m, "no")
                if nb < 0.40 or na > 0.90:  # NO cheaper than 40c = market YES > 60c: model disagreement too extreme
                    continue
                c["candidates"] += 1
                key = f"{series}|{day.isoformat()}"
                if self._city_day_busy(key):
                    continue
                fair_no = 1.0 - p_yes
                L = maker_limit(nb, na)
                edge = fair_no - L
                if edge > v5.SANITY_EDGE_CAP:
                    c["sanity_skips"] += 1
                if self._place(m, "no", key, edge, fair_no, sleeve,
                               {"min_edge": min_edge, "model_p_yes": round(p_yes, 4), "yes_mid": round(yes_mid, 4),
                                "t_peak_local": sig.get("t_peak_local")}):
                    c["placed"] += 1
        return c

    # ---------------------------------------------------------------- locked sleeve
    def _scan_locked(self, by_series: dict) -> dict:
        c = {"scanned": 0, "candidates": 0, "placed": 0, "sanity_skips": 0, "whitelist_skips": 0}
        lwl = self.wl.get("locked_sleeve") or {}
        cities = lwl.get("cities", "ALL")
        min_side_price = float(lwl.get("min_side_price", 0.80))
        max_side_price = float(lwl.get("max_side_price", 0.95))
        allowed_reasons = set(lwl.get("allowed_reasons") or ["topped_by_obs", "greater_cleared_by_obs"])
        for series, mkts in by_series.items():
            meta = V3_CITIES.get(series)
            if not meta:
                continue
            unit = meta["unit"]
            for m in mkts:
                c["scanned"] += 1
                if m.get("status") not in ("active", "open"):
                    continue
                day = event_date(m.get("event_ticker") or m["ticker"])
                sig = self.signals.get((series, day)) if day else None
                if not sig or sig["lead_days"] != 0 or sig.get("local_hour") is None:
                    continue
                hr = float(sig["local_hour"])
                peak = float(sig.get("t_peak_local") or 14.0)
                if hr < peak:
                    continue
                obs_max = (sig.get("obs") or {}).get("obs_max")
                if obs_max is None:
                    continue
                if not _city_ok(cities, series):
                    c["whitelist_flags"] = c.get("whitelist_flags", 0) + 1  # log-only, never blocks
                r_obs = _round_settle(obs_max, unit)
                st = m.get("strike_type")
                top = bracket_top_value(m, unit)
                one = deg_margin(unit, 1.0)
                cur = sig.get("current_temp")
                falling = cur is not None and (obs_max - float(cur)) >= deg_margin(unit, 1.5) and hr >= peak + 1.0
                side = None
                why = ""
                if st in ("between", "less") and top is not None and r_obs >= top + one - 1e-9:
                    side, why, fair = "no", "topped_by_obs", 0.99
                elif st == "greater" and m.get("floor_strike") is not None and r_obs >= float(m["floor_strike"]) + one - 1e-9:
                    side, why, fair = "yes", "greater_cleared_by_obs", 0.99
                elif st == "less" and top is not None and falling and r_obs <= top - one + 1e-9:
                    side, why, fair = "yes", "less_alive_falling", 0.97
                elif st == "between" and falling and top is not None and m.get("floor_strike") is not None:
                    fl = float(m["floor_strike"])
                    if fl + one - 1e-9 <= r_obs <= top - one + 1e-9:
                        side, why, fair = "yes", "between_inside_falling", 0.95
                if not side:
                    continue
                bid, ask = self.side_bid_ask(m, side)
                if bid <= 0 or ask <= 0 or (ask - bid) > 0.10 + 1e-9:
                    continue
                if why not in allowed_reasons:
                    c["locked_reason_skips"] = c.get("locked_reason_skips", 0) + 1
                    continue
                if ask < min_side_price - 1e-9:
                    # Backtest: every 'locked' signal priced < 50c lost (obs disagreed with settlement).
                    c["locked_price_skips"] = c.get("locked_price_skips", 0) + 1
                    continue
                if ask > max_side_price + 1e-9:
                    continue  # nothing left to earn
                c["candidates"] += 1
                key = f"{series}|{day.isoformat()}"
                if self._city_day_busy(key):
                    continue
                if fair - maker_limit(bid, ask) > v5.SANITY_EDGE_CAP:
                    c["sanity_skips"] += 1
                if self._place(m, side, key, fair - ask, fair, "locked",
                               {"min_edge": 0.03, "lock_reason": why, "obs_max": obs_max, "current_temp": cur,
                                "t_peak_local": peak, "local_hour": round(hr, 2)}):
                    c["placed"] += 1
        return c

    # ---------------------------------------------------------------- cycle
    def _cycle_impl(self) -> dict:
        settled = self.settle_and_mark()
        by_series = self.api.list_series_many(self.series_list, max_workers=6)
        targets: set[tuple[str, date]] = set()
        now = now_utc()
        for series, mkts in by_series.items():
            meta = V3_CITIES.get(series)
            if not meta:
                continue
            loc_today = now.astimezone(ZoneInfo(meta["tz"])).date()
            for m in mkts:
                day = event_date(m.get("event_ticker") or m.get("ticker") or "")
                if day and 0 <= (day - loc_today).days <= 1:
                    targets.add((series, day))
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            tk = obj.get("ticker", "")
            s = tk.split("-")[0].upper()
            d = event_date(obj.get("event_ticker") or tk)
            if s in V3_CITIES and d:
                targets.add((s, d))
        self._refresh_signals(targets)

        def _fair_cb(m, side, o):
            fv, _ = self._model_fair_side(m, side)
            return fv

        def _cancel_cb(o, m, cur_fair):
            close_dt = ts(m.get("close_time") or m.get("expected_expiration_time"))
            if close_dt and (close_dt - now_utc()).total_seconds() <= 20 * 60:
                return "pre_close_cutoff"
            return None

        poll = self.poll_maker_orders_v4(fair_fn=_fair_cb, cancel_check_fn=_cancel_cb, maker_rate=0.0175,
                                         max_order_age_hours=0.75, cancel_adverse_bid_drift=0.04,
                                         cancel_fair_prob_drop=0.05)
        exits = self.manage_exits()
        ok, gap = v5.monitor_ok(self.state)
        scan = {"scanned": 0, "placed": 0}
        if not self.no_new_trades:
            if not ok:
                scan["monitor_blocked"] = 1
            elif self.mode == "locked":
                scan = self._scan_locked(by_series)
            else:
                scan = self._scan_no(by_series)
        traded = set(self.state.get("traded_city_days") or [])
        for obj in list(self.state["positions"].values()):
            if obj.get("group_key"):
                traded.add(obj["group_key"])
        self.state["traded_city_days"] = sorted(traded)[-500:]
        active = set(traded)
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            if obj.get("group_key"):
                active.add(obj["group_key"])
        v5.sync_claims(self.name, active)
        return {"settled": len(settled), "fills": poll.get("fills", 0), "cancels": poll.get("cancels", 0),
                "active_city_days": len(targets), "monitor_gap_s": gap, **exits, **scan,
                **v5.clv_summary(self.root),
                "band_report": v5.band_report(self.root, v5.WEATHER_LOCKED_BANDS if self.mode == "locked" else v5.WEATHER_NO_BANDS)}


class V5WeatherNoDesk(V5WeatherDesk):
    name = "v5_weather_no"
    prefix = "V5WN"
    mode = "no"


class V5WeatherLockedDesk(V5WeatherDesk):
    name = "v5_weather_locked"
    prefix = "V5WL"
    mode = "locked"


if __name__ == "__main__":
    cls = V5WeatherLockedDesk if "locked" in str(__import__("os").environ.get("PAPER_HOME", "")) else V5WeatherNoDesk
    sys.exit(run_cli(cls, default_until=v5.DEFAULT_UNTIL_V5))
