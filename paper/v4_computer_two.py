"""Computer Two (V4): Weather Physics + Microstructure Paper Portfolio.

Combines Main Weather + Underdog Weather sleeves inside one $1,000 portfolio with
coordinated exposure and city-day caps:
- Physics stack: Open-Meteo ensemble (GFS/ECMWF/ICON + HRRR/NBM) + NWS + METAR high-so-far
  floor + per-station warm-bias calibration + t_peak_local upper-tail guard +
  Kalshi implied-temp reachability cap (1.5F / 0.85C) + 12c disagreement cap (mid & limit).
- Active microstructure veto on real orderbook_fp: skip if top-3 imbalance < -0.35
  or resting size within 2c < max(25, 2.0 * order_qty).
- Fractional Kelly sizing scaled by edge and forecast sigma:
    * Main sleeve: 0.5%-2.5% equity (kelly_mult=0.35 * sigma_penalty)
    * Underdog sleeve: 0.5%-1.5% equity (kelly_mult=0.25 * sigma_penalty),
      with 15% max total underdog exposure cap.
    * Shared 3% per city-day group cap, 30% max open exposure, 10% DD throttle to 1%.
- Exits: hold to settlement by default. Exit early ONLY if physically locked loser
  (METAR-dead) or model fair <= 1c (0.01) with a live bid >= 2c to salvage.
  NO mechanical take-profit and NO early half-sale on non-locked outcomes.
- NO max_trades_per_day.
- Passive maker preference, real orderbook_fp FIFO queue simulation, 14:00 local CLV logging,
  atomic state + SHA-256 proofs. Paper only.
"""
from __future__ import annotations

import logging
import sys
from datetime import date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper import weather_model as wm  # noqa: E402
from paper.engine import f, iso, now_utc, ts  # noqa: E402
from paper.v3_common import atomic_write_text, maker_limit, run_cli  # noqa: E402
from paper.v3_weather import (  # noqa: E402
    V3_BIAS,
    V3_CITIES,
    _round_settle,
    bracket_floor_needed,
    bracket_top_value,
    deg_margin,
    event_date,
    is_outcome_locked_in,
    kalshi_implied_temp,
    upper_tail_peak_guard,
)
from paper.v4_common import (  # noqa: E402
    DEFAULT_UNTIL_V4,
    V4Desk,
    evaluate_microstructure,
    fractional_kelly_frac,
)

log = logging.getLogger("paper.v4_computer_two")


def is_position_metar_dead(pos: dict, m: dict, sig: dict | None) -> tuple[bool, str]:
    """True when the held side is physically impossible to win given same-day METAR high-so-far."""
    if not sig or sig.get("lead_days") != 0:
        return False, ""
    obs_max = (sig.get("obs") or {}).get("obs_max")
    if obs_max is None:
        return False, ""
    unit = sig.get("unit", "F")
    r_obs = _round_settle(obs_max, unit)
    one = deg_margin(unit, 1.0)
    st = m.get("strike_type")
    side = pos.get("side")
    top = bracket_top_value(m, unit)
    floor = bracket_floor_needed(m, unit)

    # Held YES on between/less, but observed max already exceeded bracket top by >= 1 deg
    if side == "yes" and st in ("between", "less") and top is not None:
        if r_obs >= top + one - 1e-9:
            return True, f"yes_metar_passed_top(obs={r_obs},top={top})"
    # Held NO on greater, but observed max already cleared floor by >= 1 deg (YES is locked)
    if side == "no" and st == "greater" and floor is not None:
        if r_obs >= floor + one - 1e-9:
            return True, f"no_metar_cleared_greater(obs={r_obs},floor={floor})"
    return False, ""


def sigma_kelly_penalty(dist: dict, unit: str) -> float:
    """Scale Kelly fraction down smoothly as forecast uncertainty (sigma) rises."""
    sigma = float(dist.get("sigma") or (2.0 if unit == "F" else 1.1))
    ref = 2.0 if unit == "F" else 1.1
    if sigma <= 0:
        return 0.5
    return round(max(0.50, min(1.0, ref / sigma)), 4)


class ComputerTwoDesk(V4Desk):
    name = "computer_two"
    prefix = "C2"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.w = self.cfg.get("weather") or self.sc
        self.uw = self.cfg.get("underdog") or {}
        self.series_list = [s for s in self.w.get("series", list(V3_CITIES)) if s in V3_CITIES]
        self.obs_max_path = self.dir_state / "obs_max_history.json"
        self.obs_max_history: dict = self._load_obs_max()
        self.signals: dict[tuple[str, date], dict] = {}
        wm.CITIES.setdefault("KXHIGHCEGLL", V3_CITIES["KXHIGHCEGLL"])
        wm.STATION_BIAS.setdefault("KXHIGHCEGLL", 0.0)

    def _load_obs_max(self) -> dict:
        if self.obs_max_path.exists():
            try:
                import json
                return json.loads(self.obs_max_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _save_obs_max(self) -> None:
        import json
        cutoff = (now_utc().date() - timedelta(days=2)).isoformat()
        cleaned = {k: v for k, v in self.obs_max_history.items() if k.split("|")[-1] >= cutoff}
        self.obs_max_history = cleaned
        atomic_write_text(self.obs_max_path, json.dumps(cleaned, indent=2, sort_keys=True))

    def _refresh_signals(self, targets: set[tuple[str, date]]) -> None:
        """Fetch batched Open-Meteo deterministic + ensemble + NWS + METAR for active city-days."""
        if not targets:
            return
        series_needed = sorted({s for s, _ in targets if s in V3_CITIES})
        det_ttl = float(self.w.get("forecast_cache_seconds", 900))
        ens_ttl = float(self.w.get("ensemble_cache_seconds", 1200))
        nws_ttl = float(self.w.get("nws_cache_seconds", 1800))

        det_data: dict = {}
        ens_data: dict = {}
        nws_data: dict = {}
        metar_data: dict = {}

        try:
            det_data = wm.fetch_deterministic_batch(series_needed, ttl_s=det_ttl)
        except Exception as exc:
            log.warning("det batch fetch failed: %s", exc)
        try:
            ens_data = wm.fetch_ensemble_batch(series_needed, ttl_s=ens_ttl)
        except Exception as exc:
            log.warning("ens batch fetch failed: %s", exc)
        try:
            nws_data = wm.fetch_nws_batch(series_needed, ttl_s=nws_ttl)
        except Exception as exc:
            log.warning("NWS batch fetch failed: %s", exc)

        stations = [V3_CITIES[s]["station"] for s in series_needed]
        try:
            metar_data = wm.fetch_metars(stations, hours=30, batch_size=5)
        except Exception as exc:
            log.warning("METAR fetch failed: %s", exc)

        now = now_utc()
        for s, day in targets:
            meta = V3_CITIES[s]
            unit = meta["unit"]
            tz = meta["tz"]
            z = ZoneInfo(tz)
            loc_now = now.astimezone(z)
            lead_days = (day - loc_now.date()).days
            loc_hr = loc_now.hour + loc_now.minute / 60.0 if lead_days == 0 else None

            det_hi = wm.det_model_highs(det_data.get(s), day, unit)
            mem_hi = wm.ensemble_member_highs(ens_data.get(s), day)
            nws_hi = wm.nws_high(nws_data.get(s), tz, day) if unit == "F" else None

            obs_key = f"{s}|{day.isoformat()}"
            prev_max = self.obs_max_history.get(obs_key)
            obs = wm.observed_max(metar_data.get(meta["station"]), tz, day, unit=unit, prev_max=prev_max)
            if obs.get("obs_max") is not None:
                self.obs_max_history[obs_key] = obs["obs_max"]

            margin = float(self.w.get("obs_rounding_margin_f", 0.5) if unit == "F" else self.w.get("obs_rounding_margin_c", 0.2))
            lower_bound = (obs["obs_max"] - margin) if (lead_days <= 0 and obs.get("obs_max") is not None) else None
            sigma_floor = float(
                (self.w.get("sigma_floor_same_day_f", 1.6) if lead_days <= 0 else self.w.get("sigma_floor_next_day_f", 2.6))
                if unit == "F" else
                (self.w.get("sigma_floor_same_day_c", 0.9) if lead_days <= 0 else self.w.get("sigma_floor_next_day_c", 1.45))
            )
            bias = V3_BIAS.get(s, 0.0) if self.w.get("apply_station_bias", True) else 0.0
            dist = wm.build_distribution(
                det_highs=det_hi,
                member_highs=mem_hi,
                nws_hi=nws_hi,
                unit=unit,
                lead_days=lead_days,
                bias_corr=bias,
                sigma_floor=sigma_floor,
                lower_bound=lower_bound,
                local_hour=loc_hr,
            )
            try:
                peak = wm.forecast_peak_hour(det_data.get(s), ens_data.get(s), day)
            except Exception as exc:
                log.warning("peak-hour calc failed for %s: %s", s, exc)
                peak = {"t_peak_local": 14.0, "t_peak_source": "fallback_14", "n_families": 0}
            try:
                cur = wm.latest_temp(metar_data.get(meta["station"]), tz, day, unit=unit)
            except Exception:
                cur = {"current_temp": None, "current_temp_local": None}
            self.signals[(s, day)] = {
                "dist": dist, "obs": obs, "unit": unit, "tz": tz,
                "local_hour": loc_hr, "lead_days": lead_days,
                "t_peak_local": peak.get("t_peak_local", 14.0),
                "t_peak_source": peak.get("t_peak_source"),
                "current_temp": cur.get("current_temp"),
            }
        self._save_obs_max()

    def _model_fair_side(self, m: dict, side: str) -> tuple[float | None, dict | None]:
        series = (m.get("ticker") or "").split("-")[0].upper()
        day = event_date(m.get("event_ticker") or m.get("ticker") or "")
        if not day or (series, day) not in self.signals:
            return None, None
        sig = self.signals[(series, day)]
        p_yes = wm.bucket_prob(sig["dist"], m, unit=sig["unit"])
        if p_yes is None:
            return None, sig
        return (round(p_yes, 4) if side == "yes" else round(1.0 - p_yes, 4)), sig

    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        if p.get("clv_locked") or p.get("clv_kalshi_c") is not None:
            return
        series = tk.split("-")[0].upper()
        meta = V3_CITIES.get(series)
        if not meta:
            return
        day = event_date(p.get("event_ticker") or tk)
        if not day:
            return
        z = ZoneInfo(meta["tz"])
        now = now_utc()
        loc_now = now.astimezone(z)
        loc_hr = loc_now.hour + loc_now.minute / 60.0
        opened = ts(p.get("opened_utc"))
        late_entry = False
        if opened:
            lo = opened.astimezone(z)
            late_entry = lo.date() > day or (lo.date() == day and (lo.hour + lo.minute / 60.0) >= 14.0)
        if late_entry:
            due = (now - opened).total_seconds() >= 30 * 60.0
            ref = "post_entry_30m"
        else:
            due = (loc_now.date() == day and loc_hr >= 14.0) or loc_now.date() > day
            ref = "local_1400"
        if due:
            mid = self.side_mid(m, p["side"])
            entry = f(p.get("price"))
            if mid is not None and entry > 0:
                p["clv_kalshi_c"] = round((mid - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = mid
                p["clv_ts_utc"] = iso(now)
                p["clv_ref"] = ref
                p["clv_locked"] = True

    def sell_position(self, tk, p, m, sell_price, exit_reason, is_taker=True, contracts_to_sell=None):
        if p.get("clv_kalshi_c") is None:
            entry = f(p.get("price"))
            ref_px = self.side_mid(m, p["side"]) or sell_price
            if entry > 0 and ref_px is not None:
                p["clv_kalshi_c"] = round((ref_px - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = ref_px
                p["clv_ts_utc"] = iso(now_utc())
                p["clv_ref"] = "early_exit_mid"
        return super().sell_position(tk, p, m, sell_price, exit_reason, is_taker=is_taker,
                                     contracts_to_sell=contracts_to_sell)

    def manage_exits(self) -> dict:
        """Default hold to settlement.

        Exit early ONLY if:
        1. Physically locked loser (METAR-dead) AND live bid >= 0.02 -> salvage.
        2. Model fair <= 0.01 (1c) AND live bid >= 0.02 -> salvage.
        NO mechanical take-profit. NO early half-sale on non-locked outcomes.
        Locked winners ALWAYS hold to $1.00.
        """
        out = {"salvage_exits": 0, "metar_dead_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
        fair_floor = float(self.w.get("exit_fair_floor", 0.01))
        min_salvage_bid = float(self.w.get("min_salvage_bid", 0.02))

        for tk in tickers:
            p = self.state["positions"].get(tk)
            if not p:
                continue
            item = fetched.get(tk)
            if not item:
                continue
            m = item["market"]
            if m.get("status") not in ("active", "open"):
                continue
            side = p["side"]
            bid, _ = self.side_bid_ask(m, side)
            if bid < min_salvage_bid - 1e-9:
                continue

            cur_fair, sig = self._model_fair_side(m, side)
            # Never sell a locked winner
            locked_win, _ = is_outcome_locked_in(p, m, sig, bid)
            if locked_win:
                continue

            dead, why = is_position_metar_dead(p, m, sig)
            if dead:
                self.sell_position(tk, p, m, bid, "metar_dead_salvage", is_taker=True)
                out["salvage_exits"] += 1
                out["metar_dead_exits"] += 1
                log.info("[%s] METAR_DEAD_SALVAGE %s %s bid=%.2f (%s)", self.name, tk, side, bid, why)
                continue

            if cur_fair is not None and cur_fair <= fair_floor + 1e-9:
                self.sell_position(tk, p, m, bid, "fair_collapse_1c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _cycle_impl(self) -> dict:
        # 1. Settle & mark existing positions
        settled = self.settle_and_mark()

        # 2. Fetch open weather markets across all 29 cities
        by_series = self.api.list_series_many(self.series_list, max_workers=6)

        # Collect active city-days (markets + open positions + open orders)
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

        # 3. Poll resting maker orders (FIFO orderbook_fp + cancel-before-fill)
        maker_rate = float(self.w.get("maker_rate", 0.0175))
        cancel_mins = float(self.w.get("cancel_before_close_minutes", 30.0))

        def _fair_cb(m: dict, side: str, o: dict) -> float | None:
            fv, _ = self._model_fair_side(m, side)
            return fv

        def _cancel_cb(o: dict, m: dict, cur_fair: float | None) -> str | None:
            close_dt = ts(m.get("close_time") or m.get("expected_expiration_time"))
            if close_dt and (close_dt - now_utc()).total_seconds() <= cancel_mins * 60.0:
                return "pre_close_cutoff"
            _, sig = self._model_fair_side(m, o["side"])
            dead, _ = is_position_metar_dead(o, m, sig)
            if dead:
                return "metar_dead"
            if o["side"] == "yes":
                blocked, _ = upper_tail_peak_guard(m, o['side'], sig)
                if blocked:
                    return "peak_guard_upper_tail"
            return None

        poll_res = self.poll_maker_orders_v4(
            fair_fn=_fair_cb,
            cancel_check_fn=_cancel_cb,
            maker_rate=maker_rate,
            max_order_age_hours=float(self.w.get("max_order_age_hours", 0.75)),
            cancel_adverse_bid_drift=float(self.w.get("cancel_adverse_bid_drift", 0.03)),
            cancel_fair_prob_drop=float(self.w.get("cancel_fair_prob_drop", 0.03)),
        )

        # 4. Manage exits (hold to settlement unless METAR-dead or fair <= 1c)
        exit_res = self.manage_exits()

        # 5. Scan BOTH Main + Underdog sleeves (coordinated city-day & exposure caps, NO max_trades_per_day)
        scanned = 0
        in_window = 0
        placed_main = 0
        placed_underdog = 0
        vetoed_micro = 0
        vetoed_physics = 0
        candidates: list[dict] = []

        if not self.no_new_trades:
            max_disagree = float(self.w.get("max_disagreement", 0.12))
            max_spread = float(self.w.get("max_spread", 0.10))
            min_oi = float(self.w.get("min_open_interest", 50.0))
            min_sources = int(self.w.get("min_forecast_sources", 2))
            min_mins_close = float(self.w.get("min_minutes_to_close", 60.0))
            start_hr = float(self.w.get("entry_start_hour_local", 8.0))
            end_hr = float(self.w.get("entry_end_hour_local", 17.5))
            min_dollars = float(self.w.get("min_order_dollars", 4.0))

            # Main sleeve params
            main_min_p = float(self.w.get("main_min_price", 0.15))
            main_max_p = float(self.w.get("main_max_price", 0.85))
            main_min_edge = float(self.w.get("main_min_edge", 0.05))
            main_kelly_m = float(self.w.get("main_kelly_mult", 0.35))
            main_min_frac = float(self.w.get("main_min_size_frac", 0.005))
            main_max_frac = float(self.w.get("main_max_size_frac", 0.025))

            # Underdog sleeve params
            uw_min_p = float(self.uw.get("min_entry_price", 0.02))
            uw_max_p = float(self.uw.get("max_entry_price", 0.15))
            uw_ext_max_p = float(self.uw.get("extended_max_entry_price", 0.20))
            uw_ext_min_dis = float(self.uw.get("extended_min_disagreement", 0.08))
            uw_min_edge = float(self.uw.get("min_edge", 0.04))
            uw_kelly_m = float(self.uw.get("kelly_mult", 0.25))
            uw_min_frac = float(self.uw.get("min_size_frac", 0.005))
            uw_max_frac = float(self.uw.get("max_size_frac", 0.015))
            uw_cap_frac = float(self.uw.get("max_total_exposure_frac", 0.15))
            uw_max_brackets_cd = int(self.uw.get("max_brackets_per_city_day", 2))
            implied_cap_f = float(self.uw.get("implied_temp_cap_f", 1.5))

            existing_tks = set(self.state["positions"].keys()) | {
                o["ticker"] for o in self.state["open_orders"].values()
            }

            # Group markets by (series, day) so we can compute Kalshi implied temp per city-day
            by_cd: dict[tuple[str, date], list[dict]] = {}
            for series, mkts in by_series.items():
                for m in mkts:
                    scanned += 1
                    day = event_date(m.get("event_ticker") or m.get("ticker") or "")
                    if day and (series, day) in self.signals:
                        by_cd.setdefault((series, day), []).append(m)

            for (series, day), mkts in by_cd.items():
                sig = self.signals[(series, day)]
                if sig["lead_days"] != 0 or sig["local_hour"] is None:
                    continue
                if not (start_hr <= sig["local_hour"] <= end_hr):
                    continue
                dist = sig["dist"]
                if not dist.get("ok") or int(dist.get("n_sources", 0)) < min_sources:
                    continue

                unit = sig["unit"]
                sig_pen = sigma_kelly_penalty(dist, unit)
                implied_t = kalshi_implied_temp(mkts, unit)
                implied_cap = deg_margin(unit, implied_cap_f)
                group_key = f"{series}|{day.isoformat()}"

                for m in mkts:
                    tk = m["ticker"]
                    if tk in existing_tks:
                        continue
                    if m.get("status") not in ("active", "open"):
                        continue
                    close_dt = ts(m.get("close_time") or m.get("expected_expiration_time"))
                    if close_dt and (close_dt - now).total_seconds() / 60.0 < min_mins_close:
                        continue
                    oi = f(m.get("open_interest_fp") or m.get("open_interest"))
                    vol = f(m.get("volume_fp") or m.get("volume"))
                    if max(oi, vol) < min_oi:
                        continue
                    in_window += 1

                    p_yes = wm.bucket_prob(dist, m, unit=unit)
                    if p_yes is None:
                        continue
                    fee_mult = f(m.get("fee_multiplier"), 1.0)

                    # Evaluate candidate on YES and NO
                    best_c = None
                    for side in ("yes", "no"):
                        bid, ask = self.side_bid_ask(m, side)
                        if bid <= 0 or ask <= 0 or ask >= 1.0 or (ask - bid) > max_spread + 1e-9:
                            continue
                        lim = maker_limit(bid, ask)
                        mid = 0.5 * (bid + ask)
                        fair = p_yes if side == "yes" else (1.0 - p_yes)

                        # 12c disagreement cap (both vs mid and vs limit)
                        if abs(fair - mid) > max_disagree + 1e-9 or abs(fair - lim) > max_disagree + 1e-9:
                            vetoed_physics += 1
                            continue

                        # Physics guards for YES (METAR-not-passed, t_peak_local upper-tail guard, Kalshi implied-temp reachability)
                        if side == "yes":
                            dead, _ = is_position_metar_dead({"side": "yes"}, m, sig)
                            if dead:
                                vetoed_physics += 1
                                continue
                            pk_blk, _ = upper_tail_peak_guard(m, side, sig)
                            if pk_blk:
                                vetoed_physics += 1
                                continue
                            floor_need = bracket_floor_needed(m, unit)
                            obs_max = (sig.get("obs") or {}).get("obs_max")
                            already_hit = obs_max is not None and floor_need is not None and _round_settle(obs_max, unit) >= floor_need - 1e-9
                            if not already_hit and floor_need is not None and implied_t is not None:
                                if floor_need - implied_t > implied_cap + 1e-9:
                                    vetoed_physics += 1
                                    continue

                        # Determine sleeve: Underdog (cheap YES) vs Main (mid-priced YES/NO)
                        sleeve = None
                        if side == "yes" and (uw_min_p - 1e-9 <= lim <= uw_max_p + 1e-9 or (uw_max_p < lim <= uw_ext_max_p + 1e-9 and (fair - mid) >= uw_ext_min_dis - 1e-9)):
                            sleeve = "underdog"
                            k_frac, f_star, net_edge = fractional_kelly_frac(
                                fair, lim,
                                kelly_mult=uw_kelly_m, min_frac=uw_min_frac, max_frac=uw_max_frac,
                                maker_rate=maker_rate, fee_mult=fee_mult, sigma_penalty=sig_pen,
                            )
                            req_edge = uw_min_edge
                            s_min, s_max = uw_min_frac, uw_max_frac
                        elif main_min_p - 1e-9 <= lim <= main_max_p + 1e-9:
                            sleeve = "main"
                            k_frac, f_star, net_edge = fractional_kelly_frac(
                                fair, lim,
                                kelly_mult=main_kelly_m, min_frac=main_min_frac, max_frac=main_max_frac,
                                maker_rate=maker_rate, fee_mult=fee_mult, sigma_penalty=sig_pen,
                            )
                            req_edge = main_min_edge
                            s_min, s_max = main_min_frac, main_max_frac
                        else:
                            continue

                        if net_edge < req_edge - 1e-9 or k_frac <= 0:
                            continue

                        cand = {
                            "m": m, "side": side, "sleeve": sleeve, "group_key": group_key,
                            "lim": lim, "mid": mid, "fair": round(fair, 4),
                            "net_edge": round(net_edge, 4), "k_frac": k_frac, "f_star": f_star,
                            "s_min": s_min, "s_max": s_max, "fee_mult": fee_mult,
                            "unit": unit, "sigma": dist.get("sigma"), "sigma_penalty": sig_pen,
                            "t_peak_local": sig.get("t_peak_local"), "implied_temp": implied_t,
                        }
                        if best_c is None or cand["net_edge"] > best_c["net_edge"]:
                            best_c = cand
                    if best_c:
                        candidates.append(best_c)

            candidates.sort(key=lambda c: -c["net_edge"])
            uw_cd_counts: dict[str, int] = {}
            for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
                if obj.get("sleeve") == "underdog" and obj.get("group_key"):
                    uw_cd_counts[obj["group_key"]] = uw_cd_counts.get(obj["group_key"], 0) + 1

            for c in candidates:
                if self.open_exposure() >= self.max_open_exposure_dollars() - min_dollars:
                    break
                gk = c["group_key"]
                is_uw = c["sleeve"] == "underdog"
                if is_uw and uw_cd_counts.get(gk, 0) >= uw_max_brackets_cd:
                    continue

                dollars, eff_frac = self.allowed_dollars_v4(
                    c["k_frac"], gk,
                    min_frac=c["s_min"], max_frac=c["s_max"],
                    sleeve="underdog" if is_uw else None,
                    sleeve_max_frac=uw_cap_frac if is_uw else None,
                )
                if dollars < min_dollars:
                    continue
                n_ct, fee_est = self.compute_contracts(dollars, c["lim"], maker_rate, c["fee_mult"])
                if n_ct <= 0:
                    continue

                # Fetch real orderbook_fp and run ACTIVE microstructure veto
                try:
                    ob, _, _ = self.api.get(f"/markets/{c['m']['ticker']}/orderbook")
                except Exception as exc:
                    log.warning("[%s] orderbook %s failed: %s", self.name, c["m"]["ticker"], exc)
                    continue

                ok_micro, micro_reason, bd = evaluate_microstructure(
                    ob, c["side"], c["lim"], n_ct,
                    min_imbalance=float(self.w.get("micro_min_imbalance", -0.35)),
                    min_within2c_contracts=float(self.w.get("micro_min_within2c", 25.0)),
                    within2c_order_mult=float(self.w.get("micro_depth_order_mult", 2.0)),
                )
                if not ok_micro:
                    vetoed_micro += 1
                    self._append("orders.jsonl", {
                        "event": "MICRO_VETO", "utc": iso(now_utc()),
                        "ticker": c["m"]["ticker"], "side": c["side"], "sleeve": c["sleeve"],
                        "limit": c["lim"], "order_qty": n_ct, "net_edge": c["net_edge"],
                        "fair": c["fair"], "reason": micro_reason, "book_depth": bd,
                    })
                    continue

                meta = {
                    "estimate": c["fair"],
                    "entry_edge": c["net_edge"],
                    "tier_pct": eff_frac,
                    "full_kelly": c["f_star"],
                    "sigma": c["sigma"],
                    "sigma_penalty": c["sigma_penalty"],
                    "group_key": gk,
                    "sleeve": c["sleeve"],
                    "unit": c["unit"],
                    "t_peak_local": c["t_peak_local"],
                    "implied_temp": c["implied_temp"],
                }
                self.place_maker_order_v4(c["m"], c["side"], c["lim"], n_ct, fee_est, ob, bd, meta)
                if is_uw:
                    placed_underdog += 1
                    uw_cd_counts[gk] = uw_cd_counts.get(gk, 0) + 1
                else:
                    placed_main += 1

        return {
            "scanned": scanned,
            "in_window": in_window,
            "active_city_days": len(targets),
            "candidates": len(candidates),
            "placed": placed_main + placed_underdog,
            "placed_main": placed_main,
            "placed_underdog": placed_underdog,
            "underdog_exposure": self.sleeve_exposure("underdog"),
            "fills": poll_res["fills"],
            "cancels": poll_res["cancels"],
            "settled": len(settled),
            "salvage_exits": exit_res["salvage_exits"],
            "metar_dead_exits": exit_res["metar_dead_exits"],
            "vetoed_micro": vetoed_micro,
            "vetoed_physics": vetoed_physics,
        }


if __name__ == "__main__":
    sys.exit(run_cli(ComputerTwoDesk, default_until=DEFAULT_UNTIL_V4))
