"""V3 Portfolio 4: v3_underdog_weather ("Underdog Weather") - cheap weather-bracket longshots.

Fresh $1,000 paper portfolio (started Dec 23, 2026), independent ledger, no carry-over.
Paper only: public Kalshi market data + free Open-Meteo / NWS / METAR feeds (same universe and
model as v3_weather: 24 US degF + 5 EU degC daily-high series).

Rules
  Entry : maker limit L (= bid+1c if spread>=2c else bid, never crossing the ask).
          5c <= L <= 15c; 15c < L <= 20c only if disagreement (model fair - market ask) >= 8c.
          (1-4c lottery entries skipped.) Net model edge (fair - L - maker fee) must be >= 0.
          |model fair - side mid| and |model fair - L| must be <= 12c (WQ-30; was 20c vs ask).
          Upper-tail YES (bracket floor above obs_max) blocked within 1h of / after predicted peak hour
          t_peak_local, or within 2h if current temp already >= 1 degF below obs_max; and blocked if the
          bracket floor is > 1.5 degF (0.85 degC) above Kalshi's market-implied high.
          2.5x half-sale skipped (hold to settlement) when is_outcome_locked_in is True.
          YES on a `between`/`less` bracket is blocked once the station's same-day METAR
          high-so-far (rounded to nearest integer) is above the bracket top.
          Same-day markets, local 9:00 AM - 4:30 PM, >= 60 min to close, OI/vol >= 100,
          spread <= 10c, >= 2 forecast sources, v3_weather adverse-momentum veto (bid-side
          price fell >= 6c from its 30-min peak).
  Size  : 0.5% of equity baseline; 1.0% when net model edge (fair - L - maker fee) >= 6c.
  Caps  : max 2 brackets per city-day (open + resting + already closed brackets, distinct tickers);
          total exposure (positions at cost + resting orders) <= 15% of equity;
          overall open exposure <= 30% of equity. One position per ticker.
  Exits (taker, at the live bid, taker fee 0.07*P*(1-P)):
    peak_bid = highest live side bid observed since the fill (first observation = bid at fill).
    rolled_over = bid <= peak_bid - 2c.   (a 1c one-tick wiggle does not count)
    1. Partial: bid >= 2.5 x entry and not yet done -> sell floor(n/2) contracts
       (n = 1: nothing sold, position flagged partial_armed and treated as the remainder).
    2. Remainder: held to settlement (early salvage cut and remainder trail/rollover cut removed
       Dec 23 reset; they bled winners).
  Log-only: dead_tail_watch.jsonl in the state dir records brackets METAR-dead by >= 2 deg with a
    live NO ask <= 98c. Never places orders.
  Logs per position: entry price, peak bid, partial-exit price, hold-to-settlement P&L
    (counterfactual: all original contracts held to settlement, net of entry fee), CLV as v3_weather.
"""
from __future__ import annotations

import json
import logging
import math
import sys
from datetime import date
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper import weather_model as wm  # noqa: E402
from paper.engine import f, iso, market_url, now_utc, ts  # noqa: E402
from paper.v3_common import maker_limit, queue_ahead_from_orderbook, run_cli, summarize_orderbook  # noqa: E402
from paper.v3_weather import (  # noqa: E402
    V3_CITIES, V3WeatherDesk, bracket_floor_needed, deg_margin, event_date, is_outcome_locked_in,
    kalshi_implied_temp, upper_tail_peak_guard,
)

log = logging.getLogger("paper.v3_underdog_weather")

DEFAULT_SERIES = [
    "KXHIGHNY", "KXHIGHCHI", "KXHIGHMIA", "KXHIGHAUS", "KXHIGHDEN", "KXHIGHLAX", "KXHIGHPHIL",
    "KXHIGHTATL", "KXHIGHTBOS", "KXHIGHTDAL", "KXHIGHTDC", "KXHIGHTEWR", "KXHIGHTHOU", "KXHIGHTLV",
    "KXHIGHTMIN", "KXHIGHTNOLA", "KXHIGHTOKC", "KXHIGHTPHX", "KXHIGHTSAN", "KXHIGHTSATX",
    "KXHIGHTSDF", "KXHIGHTSEA", "KXHIGHTSFO", "KXHIGHTTTN",
    "KXHIGHCEBBR", "KXHIGHCLSGG", "KXHIGHCEDDB", "KXHIGHCEHAM", "KXHIGHCEGLL",
]

LOG_FIELDS = (
    "entry_price", "peak_bid", "partial_exit_price", "partial_exit_contracts", "hold_to_settlement_pnl",
    "hold_settle_per_contract", "orig_contracts", "orig_cost", "model_disagreement_c",
)


class V3UnderdogWeatherDesk(V3WeatherDesk):
    name = "v3_underdog_weather"
    prefix = "UW3"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.u = self.cfg.get("underdog") or {}
        # v3_weather reads its execution params from self.w; reuse them but take the series list
        # from this portfolio's own config (fallback: the same 29-series universe).
        self.series_list = [s for s in (self.u.get("series") or self.w.get("series") or DEFAULT_SERIES) if s in V3_CITIES]
        self.state.setdefault("ud_journal", {})

    # ------------------------------------------------------------ helpers

    @staticmethod
    def _round_half_up(x: float) -> int:
        return int(math.floor(float(x) + 0.5))

    @staticmethod
    def _bracket_top(m: dict, unit: str):
        """Highest settled value (integer degF for US; 0.1 degC for EU) at which YES on a
        `between`/`less` bracket can still win. None for `greater` or unknown brackets."""
        st = m.get("strike_type")
        try:
            if st == "between" and m.get("cap_strike") is not None:
                return float(m["cap_strike"])
            if st == "less" and m.get("cap_strike") is not None:
                return float(m["cap_strike"]) - (1.0 if unit == "F" else 0.1)
        except (TypeError, ValueError):
            return None
        return None

    def _dead_tail_watch(self, by_series: dict) -> int:
        """LOG-ONLY: record brackets that are METAR-dead by >= 2 deg while a live NO ask <= 98c exists."""
        n_logged = 0
        try:
            path = self.dir_state / "dead_tail_watch.jsonl"
            now = now_utc()
            lines = []
            for series, markets in by_series.items():
                meta = V3_CITIES.get(series)
                if not meta:
                    continue
                for m in markets:
                    tk = m["ticker"]
                    day = event_date(m.get("event_ticker") or tk)
                    sig = self.signals.get((series, day)) if day else None
                    if not sig or sig.get("lead_days") != 0:
                        continue
                    hsf = (sig.get("obs") or {}).get("obs_max")
                    top = self._bracket_top(m, sig["unit"])
                    if hsf is None or top is None:
                        continue
                    r_hsf = self._round_half_up(hsf) if sig["unit"] == "F" else round(float(hsf), 1)
                    margin = round(r_hsf - top, 2)
                    if margin < 2.0 - 1e-9:
                        continue
                    no_bid, no_ask = self.side_bid_ask(m, "no")
                    if no_ask <= 0 or no_ask > 0.98 + 1e-9:
                        continue
                    lines.append(json.dumps({
                        "utc": iso(now), "et": now.astimezone(ZoneInfo("America/New_York")).strftime("%b %d %I:%M:%S %p ET"),
                        "ticker": tk, "strike_type": m.get("strike_type"), "no_ask": no_ask, "no_bid": no_bid,
                        "hsf": hsf, "rounded_hsf": r_hsf, "bracket_top": top, "margin": margin,
                        "unit": sig["unit"], "status": m.get("status"), "log_only": True,
                    }, sort_keys=True))
            if lines:
                with path.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                n_logged = len(lines)
        except Exception as exc:  # noqa: BLE001
            log.warning("[v3_underdog_weather] dead-tail watch failed: %s", exc)
        return n_logged
    def _journal(self) -> dict:
        return self.state.setdefault("ud_journal", {})

    def _city_day_brackets(self, city_day: str) -> int:
        tks = set()
        for tk, p in self.state["positions"].items():
            if p.get("group_key") == city_day:
                tks.add(tk)
        for o in self.state["open_orders"].values():
            if o.get("group_key") == city_day:
                tks.add(o["ticker"])
        for c in self.state.get("closed") or []:
            if c.get("group_key") == city_day:
                tks.add(c.get("ticker"))
        return len(tks)

    def _sync_journal_from_positions(self) -> None:
        j = self._journal()
        for tk, p in self.state["positions"].items():
            e = j.get(p.get("trade_id"))
            if e is not None and p.get("peak_bid") is not None:
                e["peak_bid"] = round(max(f(e.get("peak_bid")), f(p.get("peak_bid"))), 4)

    def record_buy(self, m, side, price, contracts, fee, meta, extra_proof=None):
        rec = super().record_buy(m, side, price, contracts, fee, meta, extra_proof)
        p = self.state["positions"].get(m["ticker"])
        if p is not None:
            bid, _ = self.side_bid_ask(m, side)
            p["peak_bid"] = round(bid if bid > 0 else price, 4)
            p["entry_price"] = price
            p["orig_contracts"] = int(contracts)
            p["orig_cost"] = p["cost"]
            p["partial_done"] = False
            p["partial_armed"] = False
            p["partial_exit_price"] = None
            p["partial_exit_contracts"] = 0
            p["hold_to_settlement_pnl"] = None
            self._journal()[p["trade_id"]] = {
                "trade_id": p["trade_id"], "ticker": m["ticker"], "side": side,
                "entry_price": price, "orig_contracts": int(contracts), "orig_cost": p["cost"],
                "peak_bid": p["peak_bid"], "partial_exit_price": None, "partial_exit_contracts": 0,
                "hold_to_settlement_pnl": None, "hold_settle_per_contract": None,
                "opened_utc": p["opened_utc"], "model_disagreement_c": meta.get("model_disagreement_c"),
                "done": False,
            }
        return rec

    def sell_position(self, tk, p, m, sell_price, exit_reason, is_taker=True, contracts_to_sell=None):
        tid = p.get("trade_id")
        peak = p.get("peak_bid")
        rec = super().sell_position(tk, p, m, sell_price, exit_reason, is_taker=is_taker,
                                    contracts_to_sell=contracts_to_sell)
        e = self._journal().get(tid)
        is_partial = bool(rec.get("partial_exit"))
        if is_partial:
            rem = self.state["positions"].get(tk)
            if rem is not None:
                rem["partial_done"] = True
                rem["partial_exit_price"] = sell_price
                rem["partial_exit_contracts"] = int(rec.get("contracts") or 0)
        if e is not None:
            if peak is not None:
                e["peak_bid"] = round(max(f(e.get("peak_bid")), f(peak)), 4)
            if is_partial or exit_reason.startswith("partial_exit"):
                e["partial_exit_price"] = sell_price
                e["partial_exit_contracts"] = int(e.get("partial_exit_contracts") or 0) + int(rec.get("contracts") or 0)
        # stamp the closed row(s) for this trade id with the measurement fields
        for c in self.state.get("closed") or []:
            if c.get("trade_id") == tid and e is not None:
                c["entry_price"] = e["entry_price"]
                c["peak_bid"] = e["peak_bid"]
                c["partial_exit_price"] = e.get("partial_exit_price")
                c["partial_exit_contracts"] = e.get("partial_exit_contracts")
                c["orig_contracts"] = e["orig_contracts"]
                c["orig_cost"] = e["orig_cost"]
                c["hold_to_settlement_pnl"] = e.get("hold_to_settlement_pnl")
        return rec

    # ------------------------------------------------------------ settlement counterfactual
    def _apply_resolution(self, tid: str, per: float) -> None:
        e = self._journal().get(tid)
        if e is None or e.get("done"):
            return
        pnl = round(per * int(e["orig_contracts"]) - f(e["orig_cost"]), 4)
        e["hold_settle_per_contract"] = per
        e["hold_to_settlement_pnl"] = pnl
        e["resolved_utc"] = iso(now_utc())
        e["done"] = True
        for c in self.state.get("closed") or []:
            if c.get("trade_id") == tid:
                c["hold_to_settlement_pnl"] = pnl
                c["hold_settle_per_contract"] = per
                c["peak_bid"] = e.get("peak_bid")
                c["partial_exit_price"] = e.get("partial_exit_price")
        for p in self.state["positions"].values():
            if p.get("trade_id") == tid:
                p["hold_to_settlement_pnl"] = pnl

    @staticmethod
    def _hold_settle_per_contract(c: dict) -> float | None:
        """Settlement value per contract of the held side for a settled closed row.

        The closed row keeps the ENTRY price in "price" (it is a copy of the position), so it must
        not be used here (UW3-0003 Seattle logged 0.12 instead of 1.00). Prefer the market result;
        fall back to payout / contracts, which is the settlement value per contract.
        """
        side = str(c.get("side") or "").lower()
        result = str(c.get("result") or "").lower()
        if result in ("yes", "no") and side in ("yes", "no"):
            return 1.0 if result == side else 0.0
        n = int(c.get("contracts") or 0)
        if n > 0 and c.get("payout") is not None:
            return round(min(1.0, max(0.0, f(c.get("payout")) / n)), 4)
        return None

    def settle_and_mark(self):
        out = super().settle_and_mark()
        # positions whose remainder settled: the base recorded result; fill the counterfactual
        for c in self.state.get("closed") or []:
            if c.get("early_exit") is False and c.get("trade_id") in self._journal():
                e = self._journal()[c["trade_id"]]
                if not e.get("done"):
                    per = self._hold_settle_per_contract(c)
                    if per is None:
                        continue
                    self._apply_resolution(c["trade_id"], per)
        self._resolve_exited_early()
        self._sync_journal_from_positions()
        return out

    def _resolve_exited_early(self) -> None:
        """Fully exited positions vanish before settlement; poll their markets until settled."""
        j = self._journal()
        open_tids = {p.get("trade_id") for p in self.state["positions"].values()}
        pend = {tid: e for tid, e in j.items() if not e.get("done") and tid not in open_tids}
        if not pend:
            return
        fetched = self.api.get_markets_many(sorted({e["ticker"] for e in pend.values()}))
        for tid, e in pend.items():
            item = fetched.get(e["ticker"])
            if not item:
                continue
            m = item["market"]
            if m.get("status") in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                yes_val = f(m["settlement_value_dollars"])
                per = yes_val if e["side"] == "yes" else 1.0 - yes_val
                self._apply_resolution(tid, per)

    # ------------------------------------------------------------ exits
    def manage_exits(self) -> dict:
        out = {"partial_exits": 0, "trail_exits": 0, "rollover_cuts": 0, "salvage_exits": 0,
               "tp_skipped_locked_in": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
        now = now_utc()
        mult = float(self.u.get("partial_multiple", 2.5))
        for tk in tickers:
            p = self.state["positions"].get(tk)
            item = fetched.get(tk)
            if not p or not item:
                continue
            m = item["market"]
            if m.get("status") not in ("active", "open"):
                continue
            bid, _ = self.side_bid_ask(m, p["side"])
            if bid <= 0:
                continue
            entry = f(p.get("price"))
            peak = max(f(p.get("peak_bid"), bid), bid)
            p["peak_bid"] = round(peak, 4)
            n = int(p["contracts"])

            # 1. partial at 2.5x entry
            if not p.get("partial_done") and not p.get("partial_armed") and bid >= mult * entry - 1e-9:
                if self._tp_locked_skip(tk, p, m, bid, "partial_exit_2_5x"):
                    # outcome physically locked in: hold everything to $1.00 settlement
                    out["tp_skipped_locked_in"] += 1
                    continue
                half = n // 2
                if half >= 1:
                    self.sell_position(tk, p, m, bid, "partial_exit_2_5x", is_taker=True, contracts_to_sell=half)
                    out["partial_exits"] += 1
                    p = self.state["positions"].get(tk)
                    if not p:
                        continue
                    n = int(p["contracts"])
                else:
                    p["partial_armed"] = True
                    p["partial_skip_reason"] = "single_contract_floor_half_zero"
                    self._append("orders.jsonl", {"event": "PARTIAL_SKIPPED", "utc": iso(now), "ticker": tk,
                                                  "trade_id": p.get("trade_id"), "contracts": n,
                                                  "reason": "single_contract_floor_half_zero", "bid": bid})

            # 2. remainder is held to settlement (salvage / trail / rollover cut removed)
        self._sync_journal_from_positions()
        return out

    # ------------------------------------------------------------ entries
    def scan(self, by_series: dict[str, list[dict]]) -> dict:
        c = {"scanned": 0, "in_window": 0, "price_eligible": 0, "placed": 0, "vetoed": 0, "cap_blocked": 0,
             "skip_metar_passed": 0, "skip_disagreement": 0, "skip_neg_edge": 0, "dead_tail_logged": 0,
             "skip_peak_upper_tail": 0, "skip_kalshi_unreachable": 0}
        c["dead_tail_logged"] = self._dead_tail_watch(by_series)  # log-only, never trades
        if self.no_new_trades:
            return c
        u = self.u
        base_max = float(u.get("max_entry_price", 0.15))
        ext_max = float(u.get("extended_max_entry_price", 0.20))
        ext_dis = float(u.get("extended_min_disagreement", 0.08))
        min_p = max(0.05, float(u.get("min_entry_price", 0.05)))  # skip 1-4c lottery noise
        # WQ-30: tightened 20c -> 12c, measured against side mid and maker limit (not the wide ask)
        max_dis_abs = float(u.get("max_abs_disagreement_mid", 0.12))
        min_net_edge = float(u.get("min_net_edge", 0.0))
        base_tier = float(u.get("base_tier", 0.005))
        strong_tier = float(u.get("strong_tier", 0.010))
        strong_edge = float(u.get("strong_edge", 0.06))
        max_brackets = int(u.get("max_brackets_per_city_day", 2))
        total_cap_frac = float(u.get("max_total_exposure_frac", 0.15))
        start_hr = float(self.w.get("entry_start_hour_local", 9.0))
        end_hr = float(self.w.get("entry_end_hour_local", 16.5))
        max_spread = float(self.w.get("max_spread", 0.10))
        min_oi = float(self.w.get("min_open_interest", 100.0))
        min_sources = int(self.w.get("min_forecast_sources", 2))
        maker_rate = float(self.w.get("maker_rate", 0.0175))
        min_mins_close = float(self.w.get("min_minutes_to_close", 60.0))
        now = now_utc()

        held = set(self.state["positions"].keys())
        held |= {o["ticker"] for o in self.state["open_orders"].values()}
        held |= {x.get("ticker") for x in (self.state.get("closed") or [])}

        # Kalshi live market-implied expected high per event (all open brackets of that city-day)
        implied_by_event: dict[str, float | None] = {}
        for series, markets in by_series.items():
            if series not in V3_CITIES:
                continue
            ev_groups: dict[str, list[dict]] = {}
            for mm in markets:
                ev_groups.setdefault(mm.get("event_ticker") or "", []).append(mm)
            for ev, grp in ev_groups.items():
                implied_by_event[ev] = kalshi_implied_temp(grp, V3_CITIES[series]["unit"])
        max_reach_f = float(u.get("max_above_kalshi_implied_f", 1.5))

        candidates = []
        for series, markets in by_series.items():
            if series not in V3_CITIES:
                continue
            for m in markets:
                c["scanned"] += 1
                tk = m["ticker"]
                if tk in held:
                    continue
                day = event_date(m.get("event_ticker") or tk)
                if not day or (series, day) not in self.signals:
                    continue
                sig = self.signals[(series, day)]
                if sig["lead_days"] != 0 or sig["local_hour"] is None:
                    continue
                if not (start_hr <= sig["local_hour"] <= end_hr):
                    continue
                c["in_window"] += 1
                dist = sig["dist"]
                if not dist.get("ok") or int(dist.get("n_sources", 0)) < min_sources:
                    continue
                close_dt = ts(m.get("close_time") or m.get("expected_expiration_time"))
                if close_dt and (close_dt - now).total_seconds() / 60.0 < min_mins_close:
                    continue
                oi = f(m.get("open_interest_fp") or m.get("open_interest"))
                vol = f(m.get("volume_fp") or m.get("volume"))
                if max(oi, vol) < min_oi:
                    continue
                ym = self.side_mid(m, "yes")
                if ym is not None:
                    self._record_mid(tk, ym)
                p_yes = wm.bucket_prob(dist, m, unit=sig["unit"])
                if p_yes is None:
                    continue
                for side in ("yes", "no"):
                    bid, ask = self.side_bid_ask(m, side)
                    if bid <= 0 or ask <= 0 or (ask - bid) > max_spread + 1e-9:
                        continue
                    L = maker_limit(bid, ask)
                    if L < min_p - 1e-9 or L > ext_max + 1e-9:
                        continue
                    fair = p_yes if side == "yes" else (1.0 - p_yes)
                    mid = round(0.5 * (bid + ask), 4) if bid > 0 else ask
                    disagreement = round(fair - mid, 4)  # measured vs side mid (WQ-30)
                    if L > base_max + 1e-9 and round(fair - ask, 4) < ext_dis - 1e-9:
                        continue
                    c["price_eligible"] += 1
                    fee_mult = f(m.get("fee_multiplier"), 1.0)
                    fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                    edge = round(fair - (L + fee_per), 4)
                    if side == "yes":
                        hsf = (sig.get("obs") or {}).get("obs_max")
                        top = self._bracket_top(m, sig["unit"])
                        if hsf is not None and top is not None:
                            r_hsf = self._round_half_up(hsf) if sig["unit"] == "F" else round(float(hsf), 1)
                            if r_hsf > top + 1e-9:
                                c["skip_metar_passed"] += 1
                                continue
                    # WQ-30: 12c disagreement cap vs side mid AND vs our maker limit (closes the wide-ask loophole)
                    if abs(fair - mid) > max_dis_abs + 1e-9 or abs(fair - L) > max_dis_abs + 1e-9:
                        c["skip_disagreement"] += 1
                        continue
                    if side == "yes":
                        blocked, why = upper_tail_peak_guard(m, side, sig)
                        if blocked:
                            c["skip_peak_upper_tail"] += 1
                            log.info("[v3_underdog_weather] SKIP peak upper-tail YES %s L=%.2f %s", tk, L, why)
                            continue
                        floor = bracket_floor_needed(m, sig["unit"])
                        obs_max = (sig.get("obs") or {}).get("obs_max")
                        kit = implied_by_event.get(m.get("event_ticker") or "")
                        if floor is not None and kit is not None and (obs_max is None or obs_max < floor - 1e-9):
                            if floor - float(kit) > deg_margin(sig["unit"], max_reach_f) + 1e-9:
                                c["skip_kalshi_unreachable"] += 1
                                log.info("[v3_underdog_weather] SKIP unreachable upper-tail YES %s floor=%s kalshi_implied=%s", tk, floor, kit)
                                continue
                    if edge < min_net_edge - 1e-9:
                        c["skip_neg_edge"] += 1
                        continue
                    if ym is not None:
                        adv, _ = self._adverse_momentum(tk, side, ym)
                        if adv:
                            c["vetoed"] += 1
                            continue
                    city_day = f"{series}|{day.isoformat()}"
                    candidates.append((-edge, tk, m, city_day, side, L, bid, ask, fee_per, fair, edge,
                                       disagreement, sig))

        candidates.sort(key=lambda x: (x[0], x[1]))
        for _, tk, m, city_day, side, L, bid, ask, fee_per, fair, edge, disagreement, sig in candidates:
            if tk in self.state["positions"] or any(o["ticker"] == tk for o in self.state["open_orders"].values()):
                continue
            if self._city_day_brackets(city_day) >= max_brackets:
                c["cap_blocked"] += 1
                continue
            eq = self.equity()
            tier = strong_tier if edge >= strong_edge - 1e-9 else base_tier
            rem_total = max(0.0, eq * total_cap_frac - self.open_exposure())
            rem_open = max(0.0, self.max_open_exposure_dollars() - self.open_exposure())
            rem_cash = max(0.0, f(self.state["cash"]))
            allowed = round(min(eq * tier, rem_total, rem_open, rem_cash), 4)
            n = int(math.floor(allowed / (L + fee_per)))
            if n < 1:
                c["cap_blocked"] += 1
                continue

            ob_resp = {}  # log-only book capture
            q_ahead = 20.0
            try:
                ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
                q_ahead = queue_ahead_from_orderbook(ob_resp, side, L)  # orderbook_fp-aware FIFO queue
            except Exception:  # noqa: BLE001
                pass

            try:  # log-only: top-3 book depth / imbalance from the same orderbook response
                book_depth = summarize_orderbook(ob_resp, side, L)
            except Exception:  # noqa: BLE001
                book_depth = None
            oid = f"ORD-{self._next_id()}"
            order = {
                "order_id": oid, "ticker": tk, "title": m.get("title", ""), "url": market_url(m),
                "side": side, "contracts": n, "limit_price": L,
                "cost_est": round((L + fee_per) * n, 4), "queue_ahead": q_ahead,
                "last_volume": f(m.get("volume_fp") or m.get("volume")),
                "placed_utc": iso(now), "group_key": city_day, "tier_pct": tier,
                "estimate": round(fair, 4), "entry_edge": edge, "unit": sig["unit"],
                "model_disagreement_c": round(disagreement * 100.0, 2), "ask_at_place": ask,
                "book_depth": book_depth,
            }
            self.state["open_orders"][oid] = order
            self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
            c["placed"] += 1
            log.info("[v3_underdog_weather] PLACE %s %s L=%.2f n=%d tier=%.1f%% fair=%.3f edge=%+.3f dis=%+.3f (%s)",
                     tk, side.upper(), L, n, tier * 100, fair, edge, disagreement, city_day)
        return c


if __name__ == "__main__":
    sys.exit(run_cli(V3UnderdogWeatherDesk))
