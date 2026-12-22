"""Shared helpers for the Wave 1 paper bots (fade, fav65), added Dec 18, 2026.

Additive only: imports PaperDesk from paper.engine and never modifies existing bots.
Paper only: public Kalshi + Action Network data, no keys, no real orders.
"""
from __future__ import annotations

import json
import logging
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, ROOT, PaperDesk, f, iso, market_url, now_utc, ts  # noqa: E402
from paper.sportsbooks import (  # noqa: E402
    BOOK_IDS_PARAM, MAJOR_BOOKS, SERIES_MAP, SportsbookConsensus, american_to_prob, devig_power,
)

log = logging.getLogger("paper.wave1")

TYPICAL_GAME_MINUTES = {"KXNHLGAME": 170.0, "KXNBAGAME": 155.0, "KXNFLGAME": 205.0, "KXNCAAMBGAME": 145.0, "KXNCAAFGAME": 215.0}


def queue_ahead_at_limit(levels: list, limit_price: float) -> float:
    return round(sum(f(lv[1]) for lv in (levels or []) if f(lv[0]) >= limit_price - 5e-4), 2)


def maker_limit(yb: float, ya: float) -> float:
    """Passive maker limit: bid+1c when spread >= 2c, else bid; never crosses the ask."""
    L = round(yb + 0.01, 2) if (ya - yb) >= 0.02 - 1e-9 else round(yb, 2)
    if L >= ya:
        L = round(yb, 2)
    return L


class Wave1Desk(PaperDesk):
    name = "wave1"
    prefix = "W1"

    def __init__(self):
        super().__init__()
        self.sc = self.cfg.get(self.name, {}) or {}
        self.series_list = list(self.sc.get("series", ["KXNBAGAME", "KXNHLGAME", "KXNFLGAME"]))
        self.sb = SportsbookConsensus(
            min_books=int(self.sc.get("min_books", 3)),
            max_disagreement=float(self.sc.get("max_book_disagreement", 0.06)),
            cache_ttl_s=int(self.sc.get("sportsbook_cache_ttl_s", 120)),
            devig_method=str(self.sc.get("devig_method", "power")),
        )
        self._live_sb_cache: dict = {}
        self._live_session = requests.Session()
        self._live_session.headers.update({"User-Agent": f"kalshi-paper-{self.name}/1.0"})
        self._start_cache: dict = {}
        for _sub in ("trades", "settlements", "orders", "exits", "snapshots"):
            (self.dir_proof / _sub).mkdir(parents=True, exist_ok=True)
        self.state.setdefault("open_orders", {})
        self.state.setdefault("tp_orders", {})
        self.no_new_trades = False

    # ------------------------------------------------------------ data helpers
    def _proof(self, folder, name, payload):
        return self._snapshot(folder, f"{name}.json", payload)

    def list_series(self, series: str) -> list[dict]:
        out, cursor = [], None
        for _ in range(5):
            params = {"series_ticker": series, "status": "open", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            resp = self.api.get("/markets", params)[0]
            out.extend(resp.get("markets", []))
            cursor = resp.get("cursor")
            if not cursor:
                break
        return out

    def game_start(self, m: dict, sb_eval: dict | None):
        """Start time: sportsbook start if matched, else cached, else occurrence_datetime - 3h (Kalshi game
        markets set occurrence_datetime = start + 3h)."""
        tk = m["ticker"]
        if sb_eval and sb_eval.get("start_time"):
            self._start_cache[tk] = sb_eval["start_time"]
            return ts(sb_eval["start_time"])
        if tk in self._start_cache:
            return ts(self._start_cache[tk])
        occ = ts(m.get("occurrence_datetime"))
        return occ - timedelta(hours=3) if occ else None

    def fetch_live_game_fair(self, league, an_game_id, yes_team_abbr):
        if not an_game_id or not yes_team_abbr:
            return None
        now_t = time.time()
        cached = self._live_sb_cache.get(league)
        if cached and (now_t - cached[0]) < 40:
            games_by_id = cached[1]
        else:
            games_by_id = {}
            base_dt = datetime.now(ET)
            for d_off in (-1, 0):
                dt_s = (base_dt + timedelta(days=d_off)).strftime("%Y%m%d")
                url = f"https://api.actionnetwork.com/web/v2/scoreboard/{league}?bookIds={BOOK_IDS_PARAM}&date={dt_s}"
                try:
                    r = self._live_session.get(url, timeout=15)
                    if r.status_code == 200:
                        for g in r.json().get("games") or []:
                            games_by_id[g["id"]] = g
                except Exception as exc:  # noqa: BLE001
                    log.debug("live sb fetch failed %s", exc)
            self._live_sb_cache[league] = (now_t, games_by_id)
        g = games_by_id.get(an_game_id)
        if not g:
            return None
        yes_team = next((t for t in (g.get("teams") or []) if (t.get("abbr") or "").upper() == yes_team_abbr.upper()), None)
        if not yes_team:
            return None
        per_book = {}
        for bid_s, mkt in (g.get("markets") or {}).items():
            if int(bid_s) not in MAJOR_BOOKS:
                continue
            mls = (mkt.get("event") or {}).get("moneyline") or []
            if len(mls) != 2 or any(x.get("odds") is None for x in mls):
                continue
            dv = devig_power([american_to_prob(x["odds"]) for x in mls])
            if not dv:
                continue
            for x, p in zip(mls, dv):
                if x.get("team_id") == yes_team["id"]:
                    per_book[MAJOR_BOOKS[int(bid_s)]] = round(p, 4)
                    break
        if not per_book:
            return None
        return {"status": g.get("status"), "fair_yes": round(statistics.median(per_book.values()), 4),
                "book_count": len(per_book), "books": per_book}

    def open_exposure(self) -> float:
        pos_cost = sum(f(p.get("cost")) for p in self.state["positions"].values())
        ord_cost = sum(f(o.get("cost_est")) for o in (self.state.get("open_orders") or {}).values())
        return round(pos_cost + ord_cost, 4)

    def game_used(self, event_ticker: str) -> bool:
        if any(p.get("event_ticker") == event_ticker for p in self.state["positions"].values()):
            return True
        if any(o.get("event_ticker") == event_ticker for o in (self.state.get("open_orders") or {}).values()):
            return True
        return any(c.get("event_ticker") == event_ticker for c in self.state.get("closed", []))

    def equity(self) -> float:
        return self.state["cash"] + sum(f(x.get("mtm_value", x.get("cost"))) for x in self.state["positions"].values())

    def stake_contracts(self, px_with_fee: float) -> int:
        max_exp = float((self.cfg.get("risk") or {}).get("max_open_exposure", 300.0))
        frac = float(self.sc.get("stake_frac", 0.02))
        stake = min(round(self.equity() * frac, 2), float((self.cfg.get("risk") or {}).get("max_dollars_per_trade", 20.0)),
                    max(0.0, max_exp - self.open_exposure()), self.state["cash"])
        return int(stake / px_with_fee) if px_with_fee > 0 else 0

    # ------------------------------------------------------------ settlement + MTM
    def settle_and_mark(self) -> list[dict]:
        out = []
        for pos_key, p in list(self.state["positions"].items()):
            tk = p["ticker"]
            try:
                m = self.api.get(f"/markets/{tk}")[0]["market"]
                url_m = market_url(m)
            except Exception as exc:  # noqa: BLE001
                log.warning("market lookup failed %s: %s", tk, exc)
                continue
            if m.get("status") in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                sv = f(m["settlement_value_dollars"])
                payout_per = sv if p["side"] == "yes" else round(1.0 - sv, 4)
                payout = round(p["contracts"] * payout_per, 4)
                pnl = round(payout - p["cost"], 4)
                t = now_utc()
                fn, sha = self._proof("settlements", f"{pos_key.replace('#', '_')}_{int(t.timestamp())}",
                                      {"utc": iso(t), "market": m, "position": p})
                self.state["cash"] = round(self.state["cash"] + payout, 4)
                rec = {"type": "SETTLE", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                       "ticker": tk, "title": p["title"], "url": p["url"], "side": p["side"],
                       "contracts": p["contracts"], "price": payout_per, "fee": 0.0, "cost_or_payout": payout,
                       "pnl": pnl, "result": m.get("result"), "leg": p.get("leg", self.name),
                       "exit_reason": "settle_win" if payout > 0 else "settle_zero",
                       "peak_bid": p.get("peak_bid"), "min_bid": p.get("min_bid"),
                       "snapshot_file": fn, "snapshot_sha256": sha}
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self.state["closed"].append({**p, "payout": payout, "pnl": pnl, "result": m.get("result"),
                                             "exit_reason": rec["exit_reason"], "settled_utc": iso(t)})
                del self.state["positions"][pos_key]
                self.state["tp_orders"].pop(pos_key, None)
                out.append(rec)
                log.info("settled %s result=%s pnl=%+.4f", pos_key, m.get("result"), pnl)
            else:
                yb, ya = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
                bid = yb if p["side"] == "yes" else f(m.get("no_bid_dollars"))
                p["mtm_bid"] = bid
                p["mtm_value"] = round(p["contracts"] * bid, 4)
                if bid > 0:
                    p["peak_bid"] = round(max(f(p.get("peak_bid"), bid), bid), 4)
                    p["min_bid"] = round(min(f(p.get("min_bid"), bid), bid), 4)
                if yb > 0 and ya > 0:
                    ymid = round(0.5 * (yb + ya), 4)
                    smid = ymid if p["side"] == "yes" else round(1.0 - ymid, 4)
                    p["clv_vs_entry_price"] = round(smid - f(p.get("price")), 4)
        return out

    def _execute_sell(self, pos_key, p, sell_price, is_taker, exit_reason, mk, ob_resp, live_bid, live_ask, fill_trigger,
                      sell_contracts: int | None = None):
        st = self.state
        t = now_utc()
        total_n = int(p["contracts"])
        n = int(sell_contracts) if (sell_contracts is not None and 0 < int(sell_contracts) < total_n) else total_n
        is_partial = n < total_n
        alloc_cost = round(f(p["cost"]) * (n / total_n), 4) if is_partial else f(p["cost"])
        fee_mult = f(mk.get("fee_multiplier"), 1.0)
        rate = float((self.cfg.get("expect") or {}).get("taker_rate", 0.07)) if is_taker else float(self.sc.get("maker_rate", 0.0175))
        fee = kalshi_fee(sell_price, n, rate, fee_mult, "centicent")
        proceeds = round(max(0.0, n * sell_price - fee), 4)
        pnl = round(proceeds - alloc_cost, 4)
        fn, sha = self._proof("exits", f"{pos_key.replace('#', '_')}_{exit_reason}_{int(t.timestamp())}", {
            "utc": iso(t), "exit_reason": exit_reason, "fill_trigger": fill_trigger, "is_taker": is_taker,
            "sell_price": sell_price, "contracts": n, "fee": fee, "proceeds": proceeds, "pnl": pnl,
            "live_bid": live_bid, "live_ask": live_ask, "position": p, "market": mk, "orderbook": ob_resp})
        st["cash"] = round(st["cash"] + proceeds, 4)
        rec = {"type": "SELL", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
               "ticker": p["ticker"], "title": p["title"], "url": p["url"], "side": p["side"], "contracts": n,
               "price": sell_price, "fee": fee, "cost_or_payout": proceeds, "pnl": pnl, "leg": p.get("leg", self.name),
               "entry_cost": alloc_cost, "entry_price": p.get("price"), "exit_reason": exit_reason, "peak_bid": p.get("peak_bid"),
               "min_bid": p.get("min_bid"), "snapshot_file": fn, "snapshot_sha256": sha}
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self._append("orders.jsonl", {"event": "EXIT_SELL", "utc": iso(t), "pos_key": pos_key, "exit_reason": exit_reason,
                                      "sell_price": sell_price, "contracts": n, "pnl": pnl, "sha256": sha})
        st["closed"].append({**p, "contracts": n, "cost": alloc_cost, "payout": proceeds, "pnl": pnl,
                             "result": f"early_exit_{exit_reason}", "early_exit": True, "partial_exit": is_partial,
                             "exit_reason": exit_reason, "exit_price": sell_price, "settled_utc": iso(t)})
        if is_partial:
            rem_n = total_n - n
            p["contracts"] = rem_n
            p["cost"] = round(f(p["cost"]) - alloc_cost, 4)
            p["fee"] = round(f(p.get("fee")) * (rem_n / total_n), 4)
            p["partial_tp_done"] = True
        else:
            del st["positions"][pos_key]
        st["tp_orders"].pop(pos_key, None)
        log.info("exit %s %s%s %d/%d @ %.2f pnl=%+.4f", pos_key, exit_reason, " PARTIAL" if is_partial else "", n, total_n, sell_price, pnl)
        return rec

    def book_quotes(self, mk, ob_resp):
        ob = ob_resp.get("orderbook_fp", {})
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb = f(yes_lv[-1][0]) if yes_lv else f(mk.get("yes_bid_dollars"))
        nb = f(no_lv[-1][0]) if no_lv else f(mk.get("no_bid_dollars"))
        ya = round(1.0 - nb, 4) if nb > 0 else f(mk.get("yes_ask_dollars"), 1.0)
        return ob, yb, nb, ya

    # ------------------------------------------------------------ manage positions: optional TP + salvage stop
    def manage_live_positions(self) -> dict:
        st = self.state
        tp_orders = st["tp_orders"]
        counts = {"tp_posted": 0, "tp_filled": 0, "salvage_stops": 0}
        use_tp = bool(self.sc.get("take_profit_enabled", False))
        tp_delta = float(self.sc.get("tp_delta", 0.15))
        tp_cap = float(self.sc.get("tp_cap", 0.92))
        salv = float(self.sc.get("salvage_bid", 0.18))
        min_salv = float(self.sc.get("min_salvage_bid", 0.02))
        for pos_key, p in list(st["positions"].items()):
            tk = p["ticker"]
            try:
                mk_resp, _, _ = self.api.get(f"/markets/{tk}")
                ob_resp, _, _ = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
            except Exception as exc:  # noqa: BLE001
                log.warning("live pos check failed %s: %s", pos_key, exc)
                continue
            mk = mk_resp["market"]
            if mk.get("status") not in ("active", "open"):
                tp_orders.pop(pos_key, None)
                continue
            _, yb, nb, ya = self.book_quotes(mk, ob_resp)
            live_bid = yb if p["side"] == "yes" else nb
            live_ask = ya
            live_vol = f(mk.get("volume_fp") or mk.get("volume"))
            last_yes = f(mk.get("last_price_dollars"))
            entry_px = f(p["price"])
            if live_bid > 0:
                p["peak_bid"] = round(max(f(p.get("peak_bid"), live_bid), live_bid), 4)
                p["min_bid"] = round(min(f(p.get("min_bid"), live_bid), live_bid), 4)
                p["peak_unrealized_move"] = round(p["peak_bid"] - entry_px, 4)
                # audit-only: would a +15c / 85c-cap take-profit have fired? (does not trade)
                if p["peak_bid"] >= min(round(entry_px + 0.15, 2), 0.85) - 1e-9:
                    p["audit_tp15_would_fill"] = True
            if live_bid < min_salv and live_ask <= 0.03:
                tp_orders.pop(pos_key, None)
                continue
            partial_max_entry = float(self.sc.get("partial_tp_max_entry", 0.45))
            if use_tp:
                eff_delta = (2.0 * tp_delta) if p.get("partial_tp_done") else tp_delta
                target_L = min(round(entry_px + eff_delta, 2), tp_cap)
                s = tp_orders.get(pos_key)
                if not s and entry_px < target_L <= 0.98:
                    tp_orders[pos_key] = {"tp_id": f"TP-{p['trade_id']}", "pos_key": pos_key, "ticker": tk,
                                          "limit_price": target_L, "ref_volume": live_vol, "posted_utc": iso(now_utc())}
                    self._append("orders.jsonl", {"event": "TP_POSTED", **tp_orders[pos_key]})
                    counts["tp_posted"] += 1
                    s = tp_orders[pos_key]
                if s:
                    L = float(s["limit_price"])
                    bid_hit = live_bid >= L - 1e-9
                    traded_hit = live_vol > f(s.get("ref_volume")) + 1e-9 and last_yes >= L - 1e-9
                    if bid_hit or traded_hit:
                        fill_px = max(L, live_bid) if bid_hit else L
                        n_pos = int(p["contracts"])
                        do_partial = (entry_px < partial_max_entry and n_pos >= 2 and not p.get("partial_tp_done"))
                        sell_n = max(1, n_pos // 2) if do_partial else None
                        self._execute_sell(pos_key, p, fill_px, False, "take_profit_partial" if do_partial else "take_profit",
                                           mk, ob_resp, live_bid, live_ask,
                                           "best_bid_reached_limit" if bid_hit else "trade_printed_at_limit",
                                           sell_contracts=sell_n)
                        counts["tp_filled"] += 1
                        continue
                    s["ref_volume"] = live_vol
            if min_salv <= live_bid <= salv + 1e-9 and live_bid < entry_px:
                self._execute_sell(pos_key, p, live_bid, True, "salvage_stop", mk, ob_resp, live_bid, live_ask,
                                   "taker_salvage_stop")
                counts["salvage_stops"] += 1
        return counts

    # ------------------------------------------------------------ resting maker BUY orders (fill simulation)
    def try_fill_order(self, oid, o, mk, ob_resp) -> bool:
        st = self.state
        ob, yb, nb, ya = self.book_quotes(mk, ob_resp)
        live_vol = f(mk.get("volume_fp") or mk.get("volume"))
        last_yes = f(mk.get("last_price_dollars"))
        L = float(o["limit_price"])
        ask_crossed = ya <= L + 1e-9
        vol_delta = max(0.0, live_vol - f(o.get("last_volume"), live_vol))
        o["last_volume"] = live_vol
        if last_yes > 0 and last_yes <= L + 1e-9 and vol_delta > 0:
            o["queue_ahead"] = max(0.0, round(f(o.get("queue_ahead")) - vol_delta, 2))
        queue_cleared = last_yes > 0 and last_yes <= L + 1e-9 and f(o.get("queue_ahead")) <= 0.01
        if not (ask_crossed or queue_cleared):
            return False
        n = int(o["contracts"])
        fee = kalshi_fee(L, n, float(self.sc.get("maker_rate", 0.0175)), f(mk.get("fee_multiplier"), 1.0), "centicent")
        cost = round(n * L + fee, 4)
        if cost > st["cash"]:
            return False
        t = now_utc()
        tid = f"{self.prefix}{len(st['closed']) + len(st['positions']) + 1:05d}"
        fn, sha = self._proof("trades", f"{tid}_{o['ticker']}_{int(t.timestamp())}", {
            "utc": iso(t), "trade_id": tid, "order": o, "fill_trigger": "ask_crossed" if ask_crossed else "queue_cleared",
            "price": L, "contracts": n, "fee": fee, "cost": cost, "market": mk, "orderbook": ob_resp})
        st["cash"] = round(st["cash"] - cost, 4)
        ymid = round(0.5 * (yb + ya), 4) if yb > 0 and ya > 0 else L
        st["positions"][o["ticker"]] = {
            "trade_id": tid, "utc": iso(t), "ticker": o["ticker"], "event_ticker": o["event_ticker"],
            "title": o["title"], "url": o["url"], "side": "yes", "leg": self.name,
            "contracts": n, "price": L, "fee": fee, "cost": cost, "estimate": o.get("estimate"),
            "entry_edge": o.get("entry_edge"), "anchor_mid": o.get("anchor_mid"),
            "entry_side_mid": ymid, "peak_bid": yb, "min_bid": yb, "peak_unrealized_move": 0.0,
            "game_start_utc": o.get("game_start_utc"), "league": o.get("league"),
            "an_game_id": o.get("an_game_id"), "yes_team_abbr": o.get("yes_team_abbr"),
            "mtm_bid": yb, "mtm_value": round(n * yb, 4), "snapshot_file": fn, "snapshot_sha256": sha}
        rec = {"type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)), "ticker": o["ticker"],
               "title": o["title"], "url": o["url"], "side": "yes", "leg": self.name, "contracts": n, "price": L,
               "fee": fee, "cost_or_payout": cost, "estimate": o.get("estimate"),
               "snapshot_file": fn, "snapshot_sha256": sha}
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self._append("orders.jsonl", {"event": "FILL", "utc": iso(t), "order_id": oid, "trade_id": tid,
                                      "ticker": o["ticker"], "price": L, "contracts": n, "sha256": sha})
        log.info("filled %s %s n=%d @ %.2f", self.name, o["ticker"], n, L)
        return True

    def cancel(self, oid, o, reason):
        self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now_utc()), "order_id": oid,
                                      "ticker": o["ticker"], "reason": reason})
        del self.state["open_orders"][oid]

    def place_order(self, m, L, n, fee_per, extra: dict) -> str:
        tk = m["ticker"]
        try:
            ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0].get("orderbook_fp", {})
        except Exception:  # noqa: BLE001
            ob = {}
        oid = f"{self.prefix}O-{int(time.time())}-{tk}"
        self.state["open_orders"][oid] = {
            "order_id": oid, "placed_utc": iso(now_utc()), "ticker": tk, "event_ticker": m.get("event_ticker", ""),
            "title": m.get("title", tk), "url": market_url(m), "side": "yes", "limit_price": L, "contracts": n,
            "cost_est": round(n * (L + fee_per), 4), "queue_ahead": queue_ahead_at_limit(ob.get("yes_dollars") or [], L),
            "last_volume": f(m.get("volume_fp") or m.get("volume")), **extra}
        self._append("orders.jsonl", {"event": "PLACE", **self.state["open_orders"][oid]})
        return oid

    def liquid(self, m) -> tuple[bool, float, float]:
        yb, ya = f(m.get("yes_bid_dollars")), f(m.get("yes_ask_dollars"))
        oi = f(m.get("open_interest_fp") or m.get("open_interest") or m.get("volume_fp"))
        ok = yb > 0 and ya > 0 and (ya - yb) <= float(self.sc.get("max_spread", 0.05)) + 1e-9 \
            and oi >= float(self.sc.get("min_open_interest", 200))
        return ok, yb, ya

    def max_hours(self, series):
        return float(self.sc.get("nfl_max_hours_to_start", 8.0)) if series == "KXNFLGAME" \
            else float(self.sc.get("max_hours_to_start", 4.5))
