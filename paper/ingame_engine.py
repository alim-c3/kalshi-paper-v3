"""In-Game Sports Moves paper account (live/ingame, launched Dec 18, 2026).

Empirically calibrated from 67 finalized NHL/NBA/NFL 1-minute Kalshi candlestick games:
  - Universe: KXNHLGAME, KXNBAGAME, KXNFLGAME (high-liquidity game-winner moneylines)
  - Starter Leg (Leg 1): 1% ($10) passive maker on 54c-72c pre-game favorites with +EV
    6-book Power de-vig sportsbook consensus edge (>= +1.5c net of maker fee).
  - Early Lock-In Take-Profit: Resting passive maker sell at min(entry + 12c, 82c)
    immediately on fill (backtest C4: 73.1% win rate, halved max DD, +1.86% ROI vs hold).
  - Gated In-Game Dip-Buy Add (Leg 2): 1% ($10) taker add ONLY if favorite drops >= 15c
    into 34c-48c during the first 55% of the game AND live sportsbook consensus confirms
    Kalshi overreacted (>= +3.0c net live edge). Avoids the blind falling-knife leak.
    Posts an independent +12c resting maker take-profit sell on the add leg.
  - Low-Recovery Salvage Stop: Immediate taker exit at live bid (>= 2c) when live_bid <= 18c
    (backtest: cut 100% $0 expirations from 41.8% down to 1.5%).
  - Fast 45s polling loop, full CLV + peak-move + exit-reason logging, SHA-256 proof snapshots.

Reuses PaperDesk from paper.engine without modifying any existing bot. Paper only: public data, no keys.
"""
from __future__ import annotations

import json
import logging
import math
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, ROOT, PaperDesk, f, iso, market_url, now_utc, ts  # noqa: E402
from paper.sportsbooks import (  # noqa: E402
    BOOK_IDS_PARAM,
    MAJOR_BOOKS,
    SERIES_MAP,
    SportsbookConsensus,
    american_to_prob,
    devig_power,
)

log = logging.getLogger("paper.ingame")

TYPICAL_GAME_MINUTES = {
    "KXNHLGAME": 170.0,
    "KXNBAGAME": 155.0,
    "KXNFLGAME": 205.0,
}


def queue_ahead_at_limit(levels: list, limit_price: float) -> float:
    return round(sum(f(lv[1]) for lv in (levels or []) if f(lv[0]) >= limit_price - 5e-4), 2)


class InGameDesk(PaperDesk):
    def __init__(self):
        super().__init__()
        self.ig = self.cfg.get("ingame", {}) or {}
        self.series_list = list(self.ig.get("series", ["KXNHLGAME", "KXNBAGAME", "KXNFLGAME"]))
        self.sb = SportsbookConsensus(
            min_books=int(self.ig.get("min_books", 3)),
            max_disagreement=float(self.ig.get("max_book_disagreement", 0.06)),
            cache_ttl_s=int(self.ig.get("sportsbook_cache_ttl_s", 120)),
            devig_method=str(self.ig.get("devig_method", "power")),
        )
        self._live_sb_cache: dict[str, tuple[float, dict[int, dict]]] = {}
        self._live_session = requests.Session()
        self._live_session.headers.update({"User-Agent": "kalshi-paper-ingame/1.0"})
        for _sub in ("trades", "settlements", "orders", "exits", "snapshots"):
            (self.dir_proof / _sub).mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ live sportsbook odds (for gated dip-buy)
    def fetch_live_game_fair(self, league: str, an_game_id: int | None, yes_team_abbr: str | None) -> dict | None:
        """Query Action Network public scoreboard for an in-progress game and return Power de-vig live fair YES."""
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
                    log.debug("live sb fetch %s %s failed: %s", league, dt_s, exc)
            self._live_sb_cache[league] = (now_t, games_by_id)

        g = games_by_id.get(an_game_id)
        if not g:
            return None
        teams = g.get("teams") or []
        yes_team = next((t for t in teams if (t.get("abbr") or "").upper() == yes_team_abbr.upper()), None)
        if not yes_team:
            return None

        per_book: dict[str, float] = {}
        for bid_s, mkt in (g.get("markets") or {}).items():
            bid = int(bid_s)
            if bid not in MAJOR_BOOKS:
                continue
            ev = mkt.get("event") or {}
            mls = ev.get("moneyline") or []
            if len(mls) != 2:
                continue
            odds_vals = [x.get("odds") for x in mls]
            if any(o is None for o in odds_vals):
                continue
            dv = devig_power([american_to_prob(o) for o in odds_vals])
            if not dv:
                continue
            for x, p in zip(mls, dv):
                if x.get("team_id") == yes_team["id"]:
                    per_book[MAJOR_BOOKS[bid]] = round(p, 4)
                    break

        if len(per_book) < int(self.ig.get("dip_min_live_books", 2)):
            return None
        vals = list(per_book.values())
        return {
            "status": g.get("status"),
            "fair_yes": round(statistics.median(vals), 4),
            "book_count": len(per_book),
            "book_disagreement": round(max(vals) - min(vals), 4),
            "books": per_book,
        }

    # ------------------------------------------------------------ exposure & counters
    def open_exposure(self) -> float:
        pos_cost = sum(f(p.get("cost")) for p in self.state["positions"].values())
        ord_cost = sum(f(o.get("cost_est")) for o in (self.state.get("open_orders") or {}).values())
        return round(pos_cost + ord_cost, 4)

    def _game_has_starter(self, event_ticker: str) -> bool:
        for p in self.state["positions"].values():
            if p.get("event_ticker") == event_ticker:
                return True
        for o in (self.state.get("open_orders") or {}).values():
            if o.get("event_ticker") == event_ticker:
                return True
        # Also avoid re-entering a game we already exited today
        today_s = now_utc().astimezone(ET).date().isoformat()
        for c in self.state.get("closed", []):
            if c.get("event_ticker") == event_ticker and str(c.get("utc", ""))[:10] >= today_s:
                return True
        return False

    # ------------------------------------------------------------ settlement + live MTM/CLV/peak tracking
    def _save_proof(self, folder: str, name: str, payload: dict) -> tuple[str, str]:
        fname = name if name.endswith(".json") else f"{name}.json"
        return self._snapshot(folder, fname, payload)

    def settle_and_mark(self) -> list[dict]:
        out = []
        for pos_key, p in list(self.state["positions"].items()):
            tk = p["ticker"]
            try:
                m_resp, _, url_m = self.api.get(f"/markets/{tk}")
                m = m_resp["market"]
            except Exception as exc:  # noqa: BLE001
                log.warning("market lookup failed %s: %s", tk, exc)
                continue
            status = m.get("status")
            if status in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                sv = f(m["settlement_value_dollars"])
                side = p["side"]
                payout_per = sv if side == "yes" else round(1.0 - sv, 4)
                payout = round(p["contracts"] * payout_per, 4)
                pnl = round(payout - p["cost"], 4)
                t = now_utc()
                fn, sha = self._save_proof("settlements", f"{pos_key.replace('#', '_')}_{int(t.timestamp())}", {
                    "utc": iso(t), "request": url_m, "market": m, "position": p,
                })
                self.state["cash"] = round(self.state["cash"] + payout, 4)
                rec = {
                    "type": "SETTLE", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                    "ticker": tk, "title": p["title"], "url": p["url"], "side": side,
                    "contracts": p["contracts"], "price": payout_per, "fee": 0.0,
                    "cost_or_payout": payout, "pnl": pnl, "result": m.get("result"),
                    "leg": p.get("leg", "starter"),
                    "exit_reason": "settle_win" if payout > 0 else "settle_zero",
                    "peak_bid": p.get("peak_bid"), "min_bid": p.get("min_bid"),
                    "peak_unrealized_move": p.get("peak_unrealized_move"),
                    "clv_vs_entry_price": p.get("clv_vs_entry_price"),
                    "clv_vs_entry_mid": p.get("clv_vs_entry_mid"),
                    "snapshot_file": fn, "snapshot_sha256": sha,
                }
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self.state["closed"].append({
                    **p, "payout": payout, "pnl": pnl, "result": m.get("result"),
                    "exit_reason": rec["exit_reason"],
                    "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha,
                })
                del self.state["positions"][pos_key]
                (self.state.get("tp_orders") or {}).pop(pos_key, None)
                out.append(rec)
                log.info("settled %s (%s) result=%s pnl=%+.4f", pos_key, p.get("leg"), m.get("result"), pnl)
            else:
                yb = f(m.get("yes_bid_dollars"))
                ya = f(m.get("yes_ask_dollars"))
                nb = f(m.get("no_bid_dollars"))
                bid = yb if p["side"] == "yes" else nb
                p["mtm_bid"] = bid
                p["mtm_value"] = round(p["contracts"] * bid, 4)
                p["peak_bid"] = round(max(f(p.get("peak_bid"), bid), bid), 4)
                p["min_bid"] = round(min(f(p.get("min_bid"), bid if bid > 0 else 1.0), bid), 4) if bid > 0 else p.get("min_bid")
                p["peak_unrealized_move"] = round(p["peak_bid"] - f(p.get("price")), 4)
                if yb > 0 and ya > 0:
                    ymid = round(0.5 * (yb + ya), 4)
                    smid = ymid if p["side"] == "yes" else round(1.0 - ymid, 4)
                    p["latest_yes_mid"] = ymid
                    p["latest_side_mid"] = smid
                    p["clv_vs_entry_price"] = round(smid - f(p.get("price")), 4)
                    if p.get("entry_side_mid") is not None:
                        p["clv_vs_entry_mid"] = round(smid - f(p["entry_side_mid"]), 4)
        return out

    # ------------------------------------------------------------ execute SELL (early lock-in / dip_add_tp / salvage_stop)
    def _execute_sell(
        self, pos_key: str, p: dict, sell_price: float, is_taker: bool, exit_reason: str,
        mk: dict, ob_resp: dict, url_m: str, url_ob: str,
        live_bid: float, live_ask: float, fill_trigger: str,
        sell_contracts: int | None = None,
    ) -> dict:
        st = self.state
        t = now_utc()
        tk = p["ticker"]
        side = p["side"]
        total_n = int(p["contracts"])
        n = int(sell_contracts) if (sell_contracts is not None and 0 < int(sell_contracts) < total_n) else total_n
        is_partial = n < total_n
        alloc_cost = round(f(p["cost"]) * (n / total_n), 4) if is_partial else f(p["cost"])
        fee_mult = f(mk.get("fee_multiplier"), 1.0)
        rate = float((self.cfg.get("expect") or {}).get("taker_rate", 0.07)) if is_taker else float(self.ig.get("maker_rate", 0.0175))
        fee = kalshi_fee(sell_price, n, rate, fee_mult, "centicent")
        proceeds = round(max(0.0, n * sell_price - fee), 4)
        pnl = round(proceeds - alloc_cost, 4)

        fn, sha = self._save_proof("exits", f"{pos_key.replace('#', '_')}_{exit_reason}_{int(t.timestamp())}", {
            "utc": iso(t), "exit_reason": exit_reason, "fill_trigger": fill_trigger,
            "is_taker": is_taker, "sell_price": sell_price, "fee": fee, "proceeds": proceeds, "pnl": pnl,
            "live_bid": live_bid, "live_ask": live_ask, "position": p,
            "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
        })
        st["cash"] = round(st["cash"] + proceeds, 4)
        rec = {
            "type": "SELL", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
            "ticker": tk, "title": p["title"], "url": p["url"], "side": side, "contracts": n,
            "price": sell_price, "fee": fee, "cost_or_payout": proceeds, "pnl": pnl,
            "leg": p.get("leg", "starter"),
            "entry_cost": alloc_cost, "entry_price": p.get("price"), "exit_reason": exit_reason,
            "peak_bid": p.get("peak_bid"), "min_bid": p.get("min_bid"),
            "peak_unrealized_move": p.get("peak_unrealized_move"),
            "clv_vs_entry_price": p.get("clv_vs_entry_price"), "clv_vs_entry_mid": p.get("clv_vs_entry_mid"),
            "snapshot_file": fn, "snapshot_sha256": sha,
        }
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self._append("orders.jsonl", {
            "event": "INGAME_EXIT_SELL", "utc": iso(t), "trade_id": p["trade_id"], "pos_key": pos_key,
            "ticker": tk, "leg": p.get("leg", "starter"), "exit_reason": exit_reason,
            "sell_price": sell_price, "contracts": n, "fee": fee, "proceeds": proceeds,
            "pnl": pnl, "fill_trigger": fill_trigger, "sha256": sha,
        })
        st["closed"].append({
            **p, "contracts": n, "cost": alloc_cost, "payout": proceeds, "pnl": pnl,
            "result": f"early_exit_{exit_reason}", "early_exit": True, "partial_exit": is_partial,
            "exit_reason": exit_reason, "exit_price": sell_price,
            "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha,
        })
        if is_partial:
            rem_n = total_n - n
            p["contracts"] = rem_n
            p["cost"] = round(f(p["cost"]) - alloc_cost, 4)
            p["fee"] = round(f(p.get("fee")) * (rem_n / total_n), 4)
            p["partial_tp_done"] = True
        else:
            del st["positions"][pos_key]
        (st.get("tp_orders") or {}).pop(pos_key, None)
        log.info("exit %s (%s/%s%s) %d/%d @ %.2f pnl=%+.4f", pos_key, p.get("leg"), exit_reason, " PARTIAL" if is_partial else "", n, total_n, sell_price, pnl)
        return rec

    # ------------------------------------------------------------ manage open positions (TP + Dip-Buy Add + Salvage Stop)
    def manage_live_positions(self) -> dict:
        st = self.state
        tp_orders = st.setdefault("tp_orders", {})
        counts = {"tp_posted": 0, "tp_filled": 0, "salvage_stops": 0, "dip_adds": 0, "dip_vetoes": 0}

        tp_delta = float(self.ig.get("tp_delta", 0.12))
        tp_cap = float(self.ig.get("tp_cap", 0.82))
        salvage_bid = float(self.ig.get("salvage_bid", 0.18))
        min_salvage_bid = float(self.ig.get("min_salvage_bid", 0.02))
        dip_enable = bool(self.ig.get("dip_buy_enabled", True))
        dip_delta = float(self.ig.get("dip_delta", 0.15))
        dip_min_px = float(self.ig.get("dip_min_price", 0.34))
        dip_max_px = float(self.ig.get("dip_max_price", 0.48))
        dip_max_prog = float(self.ig.get("dip_max_game_progress", 0.55))
        dip_min_live_edge = float(self.ig.get("dip_min_live_edge", 0.03))
        dip_tp_delta = float(self.ig.get("dip_tp_delta", 0.12))
        dip_frac = float(self.ig.get("dip_stake_frac", 0.01))
        taker_rate = float((self.cfg.get("expect") or {}).get("taker_rate", 0.07))

        for pos_key, p in list(st["positions"].items()):
            tk = p["ticker"]
            try:
                mk_resp, _, url_m = self.api.get(f"/markets/{tk}")
                ob_resp, _, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
            except Exception as exc:  # noqa: BLE001
                log.warning("live pos check failed %s: %s", pos_key, exc)
                continue
            mk = mk_resp["market"]
            if mk.get("status") not in ("active", "open"):
                tp_orders.pop(pos_key, None)
                continue

            ob = ob_resp.get("orderbook_fp", {})
            yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
            yb = f(yes_lv[-1][0]) if yes_lv else f(mk.get("yes_bid_dollars"))
            nb = f(no_lv[-1][0]) if no_lv else f(mk.get("no_bid_dollars"))
            ya = round(1.0 - nb, 4) if nb > 0 else f(mk.get("yes_ask_dollars"), 1.0)
            na = round(1.0 - yb, 4) if yb > 0 else 1.0
            side = p["side"]
            live_bid = yb if side == "yes" else nb
            live_ask = ya if side == "yes" else na
            last_yes = f(mk.get("last_price_dollars"))
            live_last = last_yes if side == "yes" else (round(1.0 - last_yes, 4) if last_yes > 0 else 0.0)
            live_vol = f(mk.get("volume_fp") or mk.get("volume"))

            entry_px = f(p["price"])
            leg = p.get("leg", "starter")
            exit_tag = "early_lockin" if leg == "starter" else "dip_add_tp"

            # Update peak/min tracking
            if live_bid > 0:
                p["peak_bid"] = round(max(f(p.get("peak_bid"), live_bid), live_bid), 4)
                p["min_bid"] = round(min(f(p.get("min_bid"), live_bid), live_bid), 4)
                p["peak_unrealized_move"] = round(p["peak_bid"] - entry_px, 4)

            if live_bid < min_salvage_bid and live_ask <= 0.03:
                tp_orders.pop(pos_key, None)
                continue
            partial_max_entry = float(self.ig.get("partial_tp_max_entry", 0.45))

            # 1) Ensure resting maker take-profit sell order is posted
            base_delta = tp_delta if leg == "starter" else dip_tp_delta
            eff_delta = (2.0 * base_delta) if p.get("partial_tp_done") else base_delta
            target_L = min(round(entry_px + eff_delta, 2), tp_cap)
            s = tp_orders.get(pos_key)
            if not s and target_L <= 0.98 and target_L > entry_px:
                tp_orders[pos_key] = {
                    "tp_id": f"TP-{p['trade_id']}", "pos_key": pos_key, "ticker": tk, "side": side,
                    "leg": leg, "limit_price": target_L, "ref_volume": live_vol, "posted_utc": iso(now_utc()),
                }
                self._append("orders.jsonl", {"event": "TP_POSTED", **tp_orders[pos_key]})
                counts["tp_posted"] += 1
                s = tp_orders[pos_key]

            # 2) Check take-profit fill (with price improvement & 50% partial TP on <45c tickets)
            if s:
                L = float(s["limit_price"])
                bid_hit = live_bid >= L - 1e-9
                traded_hit = live_vol > float(s.get("ref_volume", 0)) + 1e-9 and live_last >= L - 1e-9
                if bid_hit or traded_hit:
                    fill_px = max(L, live_bid) if bid_hit else L
                    n_pos = int(p["contracts"])
                    do_partial = (entry_px < partial_max_entry and n_pos >= 2 and not p.get("partial_tp_done"))
                    sell_n = max(1, n_pos // 2) if do_partial else None
                    self._execute_sell(
                        pos_key, p, fill_px, False, f"{exit_tag}_partial" if do_partial else exit_tag,
                        mk, ob_resp, url_m, url_ob, live_bid, live_ask,
                        "best_bid_reached_limit" if bid_hit else "trade_printed_at_limit",
                        sell_contracts=sell_n,
                    )
                    counts["tp_filled"] += 1
                    continue
                s["ref_volume"] = live_vol

            # 3) Low-recovery salvage stop (NEVER let dead tickets expire at $0.00!)
            if min_salvage_bid <= live_bid <= salvage_bid + 1e-9 and live_bid < entry_px:
                self._execute_sell(
                    pos_key, p, live_bid, True, "salvage_stop", mk, ob_resp, url_m, url_ob,
                    live_bid, live_ask, "taker_salvage_stop",
                )
                counts["salvage_stops"] += 1
                continue

            # 4) Gated In-Game Dip-Buy Add (Leg 2) — only on starter leg, once per game, early-to-mid game,
            #    AND only when live sportsbook consensus confirms Kalshi overreacted!
            add_key = f"{tk}#ADD"
            if (
                dip_enable
                and leg == "starter"
                and not p.get("dip_added")
                and add_key not in st["positions"]
                and not self.no_new_trades
                and dip_min_px <= live_ask <= dip_max_px
                and (entry_px - live_ask) >= dip_delta - 1e-9
            ):
                start_dt = ts(p.get("game_start_utc"))
                dur_min = TYPICAL_GAME_MINUTES.get(tk.split("-")[0], 170.0)
                if start_dt:
                    elapsed_min = (now_utc() - start_dt).total_seconds() / 60.0
                else:
                    elapsed_min = -1.0
                if 5.0 <= elapsed_min <= dur_min * dip_max_prog:
                    league = p.get("league")
                    live_sb = self.fetch_live_game_fair(league, p.get("an_game_id"), p.get("yes_team_abbr")) if league else None
                    if not live_sb:
                        counts["dip_vetoes"] += 1
                        continue
                    live_fair = float(live_sb["fair_yes"])
                    fee_mult = f(mk.get("fee_multiplier"), 1.0)
                    fee_per = kalshi_fee(live_ask, 10, taker_rate, fee_mult, "centicent") / 10.0
                    live_edge = live_fair - (live_ask + fee_per)
                    if live_edge < dip_min_live_edge:
                        counts["dip_vetoes"] += 1
                        self._append("decisions.jsonl", {
                            "utc": iso(now_utc()), "ticker": tk, "action": "VETO_DIP_ADD",
                            "reason": "insufficient_live_sb_edge", "live_ask": live_ask,
                            "live_fair": live_fair, "live_edge": round(live_edge, 4),
                            "live_books": live_sb["book_count"],
                        })
                        continue

                    eq = st["cash"] + sum(f(x.get("mtm_value", x.get("cost"))) for x in st["positions"].values())
                    max_exp = float((self.cfg.get("risk") or {}).get("max_open_exposure", 300.0))
                    stake = min(round(eq * dip_frac, 2), max(0.0, max_exp - self.open_exposure()), st["cash"])
                    n2 = int(stake / (live_ask + fee_per))
                    if n2 >= 1:
                        fee2 = kalshi_fee(live_ask, n2, taker_rate, fee_mult, "centicent")
                        cost2 = round(n2 * live_ask + fee2, 4)
                        if cost2 <= st["cash"]:
                            t = now_utc()
                            tid = f"IG{len(st['closed']) + len(st['positions']) + 1:05d}"
                            fn, sha = self._save_proof("trades", f"{tid}_{tk}_ADD_{int(t.timestamp())}", {
                                "utc": iso(t), "trade_id": tid, "leg": "dip_add", "ticker": tk,
                                "price": live_ask, "contracts": n2, "fee": fee2, "cost": cost2,
                                "live_sb": live_sb, "live_edge": round(live_edge, 4),
                                "elapsed_min": round(elapsed_min, 1),
                                "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
                            })
                            st["cash"] = round(st["cash"] - cost2, 4)
                            ymid = round(0.5 * (yb + ya), 4) if yb > 0 and ya > 0 else live_ask
                            pos2 = {
                                "trade_id": tid, "utc": iso(t), "ticker": tk, "event_ticker": p["event_ticker"],
                                "title": p["title"], "url": p["url"], "side": side, "leg": "dip_add",
                                "contracts": n2, "price": live_ask, "fee": fee2, "cost": cost2,
                                "estimate": live_fair, "entry_edge": round(live_edge, 4),
                                "entry_side_mid": ymid, "latest_yes_mid": ymid, "latest_side_mid": ymid,
                                "peak_bid": live_bid, "min_bid": live_bid, "peak_unrealized_move": 0.0,
                                "clv_vs_entry_price": round(ymid - live_ask, 4), "clv_vs_entry_mid": 0.0,
                                "game_start_utc": p.get("game_start_utc"), "league": league,
                                "an_game_id": p.get("an_game_id"), "yes_team_abbr": p.get("yes_team_abbr"),
                                "mtm_bid": live_bid, "mtm_value": round(n2 * live_bid, 4),
                                "snapshot_file": fn, "snapshot_sha256": sha,
                            }
                            st["positions"][add_key] = pos2
                            p["dip_added"] = True
                            rec = {
                                "type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                                "ticker": tk, "title": p["title"], "url": p["url"], "side": side,
                                "leg": "dip_add", "contracts": n2, "price": live_ask, "fee": fee2,
                                "cost_or_payout": cost2, "estimate": live_fair,
                                "snapshot_file": fn, "snapshot_sha256": sha,
                            }
                            self._append("trades.jsonl", rec)
                            self._csv(rec)
                            counts["dip_adds"] += 1
                            log.info("dip_add %s n=%d @ %.2f live_fair=%.3f edge=%+.3f", tk, n2, live_ask, live_fair, live_edge)
        return counts

    # ------------------------------------------------------------ resting maker BUY orders (pre-game starter)
    def process_orders(self) -> tuple[int, int]:
        st = self.state
        orders = st.setdefault("open_orders", {})
        fills = cancels = 0
        max_age_h = float(self.ig.get("max_order_age_hours", 4.0))
        cancel_before_start_min = float(self.ig.get("cancel_before_start_minutes", 5.0))
        maker_rate = float(self.ig.get("maker_rate", 0.0175))

        for oid, o in list(orders.items()):
            tk = o["ticker"]
            t = now_utc()
            try:
                mk_resp, _, url_m = self.api.get(f"/markets/{tk}")
                ob_resp, _, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
            except Exception as exc:  # noqa: BLE001
                log.warning("order check failed %s: %s", oid, exc)
                continue
            mk = mk_resp["market"]
            if mk.get("status") not in ("active", "open"):
                del orders[oid]
                cancels += 1
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid, "ticker": tk, "reason": "market_not_open"})
                continue

            # Cancel before game starts or if too old
            start_dt = ts(o.get("game_start_utc"))
            age_h = (t - ts(o["placed_utc"])).total_seconds() / 3600.0 if ts(o.get("placed_utc")) else 0.0
            if age_h > max_age_h or (start_dt and (start_dt - t).total_seconds() / 60.0 < cancel_before_start_min):
                del orders[oid]
                cancels += 1
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid, "ticker": tk, "reason": "pre_start_or_age"})
                continue

            # Re-check sportsbook consensus (cancel-before-fill protection!)
            sb_eval = self.sb.evaluate_market(mk)
            if sb_eval and float(sb_eval["fair_yes"]) < float(o["estimate"]) - 0.025:
                del orders[oid]
                cancels += 1
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid, "ticker": tk, "reason": "consensus_dropped"})
                continue

            ob = ob_resp.get("orderbook_fp", {})
            yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
            yb = f(yes_lv[-1][0]) if yes_lv else f(mk.get("yes_bid_dollars"))
            nb = f(no_lv[-1][0]) if no_lv else f(mk.get("no_bid_dollars"))
            ya = round(1.0 - nb, 4) if nb > 0 else f(mk.get("yes_ask_dollars"), 1.0)
            live_vol = f(mk.get("volume_fp") or mk.get("volume"))
            last_yes = f(mk.get("last_price_dollars"))
            L = float(o["limit_price"])

            ask_crossed = ya <= L + 1e-9
            vol_delta = max(0.0, live_vol - f(o.get("last_volume"), live_vol))
            o["last_volume"] = live_vol
            if last_yes > 0 and last_yes <= L + 1e-9 and vol_delta > 0:
                o["queue_ahead"] = max(0.0, round(f(o.get("queue_ahead")) - vol_delta, 2))
            queue_cleared = last_yes > 0 and last_yes <= L + 1e-9 and f(o.get("queue_ahead")) <= 0.01

            if ask_crossed or queue_cleared:
                n = int(o["contracts"])
                fee_mult = f(mk.get("fee_multiplier"), 1.0)
                fee = kalshi_fee(L, n, maker_rate, fee_mult, "centicent")
                cost = round(n * L + fee, 4)
                if cost > st["cash"]:
                    del orders[oid]
                    cancels += 1
                    continue
                tid = f"IG{len(st['closed']) + len(st['positions']) + 1:05d}"
                fn, sha = self._save_proof("trades", f"{tid}_{tk}_{int(t.timestamp())}", {
                    "utc": iso(t), "trade_id": tid, "leg": "starter", "order": o,
                    "fill_trigger": "ask_crossed" if ask_crossed else "queue_cleared",
                    "price": L, "contracts": n, "fee": fee, "cost": cost,
                    "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
                })
                st["cash"] = round(st["cash"] - cost, 4)
                ymid = round(0.5 * (yb + ya), 4) if yb > 0 and ya > 0 else L
                st["positions"][tk] = {
                    "trade_id": tid, "utc": iso(t), "ticker": tk, "event_ticker": o["event_ticker"],
                    "title": o["title"], "url": o["url"], "side": "yes", "leg": "starter",
                    "contracts": n, "price": L, "fee": fee, "cost": cost,
                    "estimate": o["estimate"], "entry_edge": o["entry_edge"],
                    "entry_side_mid": ymid, "latest_yes_mid": ymid, "latest_side_mid": ymid,
                    "peak_bid": yb, "min_bid": yb, "peak_unrealized_move": 0.0,
                    "clv_vs_entry_price": round(ymid - L, 4), "clv_vs_entry_mid": 0.0,
                    "game_start_utc": o.get("game_start_utc"), "league": o.get("league"),
                    "an_game_id": o.get("an_game_id"), "yes_team_abbr": o.get("yes_team_abbr"),
                    "mtm_bid": yb, "mtm_value": round(n * yb, 4),
                    "snapshot_file": fn, "snapshot_sha256": sha,
                }
                rec = {
                    "type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                    "ticker": tk, "title": o["title"], "url": o["url"], "side": "yes",
                    "leg": "starter", "contracts": n, "price": L, "fee": fee,
                    "cost_or_payout": cost, "estimate": o["estimate"],
                    "snapshot_file": fn, "snapshot_sha256": sha,
                }
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self._append("orders.jsonl", {"event": "FILL", "utc": iso(t), "order_id": oid, "trade_id": tid, "ticker": tk, "price": L, "contracts": n, "sha256": sha})
                del orders[oid]
                fills += 1
                log.info("filled starter %s n=%d @ %.2f est=%.3f", tk, n, L, o["estimate"])
        return fills, cancels

    # ------------------------------------------------------------ scan for pre-game starter candidates
    def scan_and_place_starters(self) -> dict:
        st = self.state
        orders = st.setdefault("open_orders", {})
        counts = {"scanned": 0, "matched_sb": 0, "placed": 0, "vetoed": 0}
        if self.no_new_trades:
            return counts

        min_px = float(self.ig.get("min_price", 0.54))
        max_px = float(self.ig.get("max_price", 0.72))
        min_edge = float(self.ig.get("min_edge", 0.015))
        max_spread = float(self.ig.get("max_spread", 0.05))
        min_oi = float(self.ig.get("min_open_interest", 200))
        min_h = float(self.ig.get("min_hours_to_start", 0.15))
        max_h_default = float(self.ig.get("max_hours_to_start", 4.5))
        max_h_nfl = float(self.ig.get("nfl_max_hours_to_start", 8.0))
        starter_frac = float(self.ig.get("starter_stake_frac", 0.01))
        maker_rate = float(self.ig.get("maker_rate", 0.0175))
        queue_jump = bool(self.ig.get("queue_jump", True))
        max_exp = float((self.cfg.get("risk") or {}).get("max_open_exposure", 300.0))
        max_daily = int((self.cfg.get("risk") or {}).get("max_trades_per_day", 15))

        today_s = now_utc().astimezone(ET).date().isoformat()
        trades_today = sum(
            1 for x in list(st["positions"].values()) + list(st.get("closed", []))
            if x.get("leg", "starter") == "starter" and str(x.get("utc", ""))[:10] == today_s
        ) + len(orders)

        for series in self.series_list:
            try:
                resp = self.api.get("/markets", {"series_ticker": series, "status": "open", "limit": 100})[0]
            except Exception as exc:  # noqa: BLE001
                log.warning("scan %s failed: %s", series, exc)
                continue
            max_h = max_h_nfl if series == "KXNFLGAME" else max_h_default
            for m in resp.get("markets", []):
                counts["scanned"] += 1
                tk = m["ticker"]
                ev = m.get("event_ticker", "")
                if self._game_has_starter(ev):
                    continue
                ya = f(m.get("yes_ask_dollars"))
                yb = f(m.get("yes_bid_dollars"))
                if not (min_px <= ya <= max_px):
                    continue
                if yb <= 0 or (ya - yb) > max_spread + 1e-9:
                    continue
                oi = f(m.get("open_interest_fp") or m.get("open_interest") or m.get("volume_fp"))
                if oi < min_oi:
                    continue

                sb_eval = self.sb.evaluate_market(m)
                if not sb_eval:
                    continue
                counts["matched_sb"] += 1
                if sb_eval.get("disagreement_veto"):
                    counts["vetoed"] += 1
                    continue

                start_dt = ts(sb_eval.get("start_time"))
                if not start_dt:
                    continue
                hrs_to_start = (start_dt - now_utc()).total_seconds() / 3600.0
                if not (min_h <= hrs_to_start <= max_h):
                    continue

                # Passive maker limit price (never cross ask): +1c queue jump when spread >= 2c.
                # If the improved price fails min net edge, fall back to joining best_bid.
                fee_mult = f(m.get("fee_multiplier"), 1.0)
                p_fair = float(sb_eval["fair_yes"])
                L = round(min(ya - 0.01, yb + 0.01), 2) if (queue_jump and (ya - yb) >= 0.02 - 1e-9) else round(yb, 2)
                if L < min_px - 0.02 or L >= ya:
                    L = round(yb, 2)
                fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                edge = p_fair - (L + fee_per)
                if edge < min_edge and L > round(yb, 2) + 1e-9:
                    L = round(yb, 2)
                    fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                    edge = p_fair - (L + fee_per)
                if edge < min_edge:
                    counts["vetoed"] += 1
                    self._append("decisions.jsonl", {
                        "utc": iso(now_utc()), "ticker": tk, "action": "SKIP",
                        "reason": "edge_below_min", "limit": L, "fair": p_fair, "edge": round(edge, 4),
                        "hrs_to_start": round(hrs_to_start, 2), "books": sb_eval["book_count"],
                    })
                    continue

                if trades_today >= max_daily or self.open_exposure() >= max_exp:
                    continue

                # Fetch order book for realistic queue depth
                try:
                    ob_resp, _, _ = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
                except Exception:  # noqa: BLE001
                    continue
                ob = ob_resp.get("orderbook_fp", {})
                q_ahead = queue_ahead_at_limit(ob.get("yes_dollars") or [], L)

                eq = st["cash"] + sum(f(x.get("mtm_value", x.get("cost"))) for x in st["positions"].values())
                stake = min(round(eq * starter_frac, 2), max(0.0, max_exp - self.open_exposure()), st["cash"])
                n = int(stake / (L + fee_per))
                if n < 1:
                    continue
                cost_est = round(n * (L + fee_per), 4)

                # Identify yes_team_abbr for live dip-buy lookups
                yes_abbr = tk.split("-")[-1].upper()
                for tm in sb_eval.get("teams") or []:
                    if tm.get("full_name") == sb_eval.get("yes_team") and tm.get("abbr"):
                        yes_abbr = tm["abbr"].upper()
                        break

                oid = f"IGO-{int(time.time())}-{tk}"
                orders[oid] = {
                    "order_id": oid, "placed_utc": iso(now_utc()), "ticker": tk, "event_ticker": ev,
                    "title": m.get("title", tk), "url": market_url(m), "side": "yes",
                    "limit_price": L, "contracts": n, "cost_est": cost_est,
                    "estimate": p_fair, "entry_edge": round(edge, 4),
                    "queue_ahead": q_ahead, "last_volume": f(m.get("volume_fp") or m.get("volume")),
                    "game_start_utc": sb_eval.get("start_time"), "league": sb_eval.get("league"),
                    "an_game_id": sb_eval.get("an_game_id"), "yes_team_abbr": yes_abbr,
                    "book_count": sb_eval["book_count"], "book_disagreement": sb_eval["book_disagreement"],
                }
                self._append("orders.jsonl", {"event": "PLACE_STARTER", **orders[oid]})
                counts["placed"] += 1
                trades_today += 1
                log.info("placed starter %s L=%.2f n=%d fair=%.3f edge=%+.3f hrs=%.1f", tk, L, n, p_fair, edge, hrs_to_start)
        return counts

    # ------------------------------------------------------------ main cycle
    def cycle(self) -> dict:
        t0 = time.time()
        self.api.calls = 0
        settled = self.settle_and_mark()
        live_counts = self.manage_live_positions()
        fills, cancels = self.process_orders()
        scan_counts = self.scan_and_place_starters()
        self._save()

        st = self.state
        eq = st["cash"] + sum(f(p.get("mtm_value", p.get("cost"))) for p in st["positions"].values())
        rec = {
            "utc": iso(now_utc()), "eastern": iso(now_utc().astimezone(ET)), "status": "ok",
            "strategy": "ingame",
            "cash": round(st["cash"], 4), "open_cost": round(self.open_exposure(), 4),
            "equity_mtm": round(eq, 4),
            "open_positions": len(st["positions"]), "open_orders": len(st.get("open_orders") or {}),
            "settled": len(settled), "fills": fills, "cancels": cancels,
            **live_counts, **scan_counts,
            "api_calls": self.api.calls, "secs": round(time.time() - t0, 1),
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
    desk = InGameDesk()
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
