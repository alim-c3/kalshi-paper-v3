"""V3 Portfolio 3: v3_favorites (upgraded fav65) — High-Probability Sports Moneylines.

Rules (Dec 22-29, 2026):
  - Universe: NBA, NCAAB, NFL moneylines (KXNBAGAME, KXNCAAMBGAME, KXNFLGAME).
  - Entry: 60-82c passive maker limit, >= 3 sportsbooks (Power de-vig, disagreement <= 6c),
    net edge >= 0.5c, >= 2h to tip-off (up to 12h NBA/NCAAB, 24h NFL), 1 position per game.
  - Variable sizing (1-3% of equity, hard 3% per game cap, 30% open exposure, 10% DD throttle -> 1%):
      * 3%: edge >= 3c, >= 4 books, disagreement <= 3c, OI >= 1000, spread <= 3c
      * 2%: base tier (edge >= 1.5c, >= 3 books, OI >= 400, spread <= 3c)
      * 1%: edge 0.5-1.5c, thin book, or DD >= 10%
  - Exits:
      * +12c take-profit (capped at 92c)
      * Trailing stop: -15c from peak_bid once peak_bid >= entry + 8c
      * Salvage stop: live_bid <= 22c (widened slightly from 18c for 5-min check spacing)
  - True CLV: logged in pre-start window (0-20 min before tipoff): clv_kalshi_c + clv_books_c.
"""
from __future__ import annotations

import logging
import math
import sys
from datetime import timedelta
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import f, iso, market_url, now_utc, ts  # noqa: E402
from paper.families import game_key  # noqa: E402
from paper.sportsbooks import SportsbookConsensus  # noqa: E402
from paper.v3_common import V3Desk, maker_limit, queue_ahead_at_limit, run_cli, summarize_orderbook  # noqa: E402

log = logging.getLogger("paper.v3_favorites")


class V3FavoritesDesk(V3Desk):
    name = "v3_favorites"
    prefix = "FV3"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.series_list = list(self.sc.get("series", ["KXNBAGAME", "KXNCAAMBGAME", "KXNFLGAME"]))
        self.sb = SportsbookConsensus(
            min_books=int(self.sc.get("min_books", 3)),
            max_disagreement=float(self.sc.get("max_book_disagreement", 0.06)),
            cache_ttl_s=int(self.sc.get("sportsbook_cache_ttl_s", 180)),
            spread_fix=False,
            devig_method="power",
        )
        self._orig_sb_get = self.sb.session.get
        self.sb.session.get = lambda url, **kw: self._orig_sb_get(url, **{**kw, "timeout": (5, 8)})
        self.state.setdefault("traded_games", [])

    def _game_used(self, gk: str) -> bool:
        if any(p.get("group_key") == gk for p in self.state["positions"].values()):
            return True
        if any(o.get("group_key") == gk for o in self.state["open_orders"].values()):
            return True
        return gk in (self.state.get("traded_games") or [])

    def _max_hours(self, series: str) -> float:
        if "NFL" in series.upper():
            return float(self.sc.get("nfl_max_hours_to_start", 24.0))
        return float(self.sc.get("max_hours_to_start", 12.0))

    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        if p.get("clv_locked"):
            return
        start = ts(p.get("game_start_utc"))
        if not start:
            return
        now = now_utc()
        mins_to_start = (start - now).total_seconds() / 60.0
        if 0.0 <= mins_to_start <= 20.0:
            mid = self.side_mid(m, p["side"])
            entry = f(p.get("price"))
            if mid is not None and entry > 0:
                p["clv_kalshi_c"] = round((mid - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = mid
            try:
                sb_eval = self.sb.evaluate_market(m)
            except Exception:  # noqa: BLE001
                sb_eval = None
            if sb_eval and entry > 0:
                fair_yes = float(sb_eval["fair_yes"])
                fair_side = fair_yes if p["side"] == "yes" else (1.0 - fair_yes)
                p["clv_books_c"] = round((fair_side - entry) * 100.0, 2)
                p["clv_books_fair"] = round(fair_side, 4)
            p["clv_ts_utc"] = iso(now)
            p["clv_mins_to_start"] = round(mins_to_start, 1)
            if mins_to_start <= 16.0:
                p["clv_locked"] = True

    def manage_exits(self) -> dict:
        out = {"tp_exits": 0, "trail_exits": 0, "salvage_exits": 0}
        tp_delta = float(self.sc.get("tp_delta", 0.12))
        tp_cap = float(self.sc.get("tp_cap", 0.92))
        trail_arm = float(self.sc.get("trail_arm_delta", 0.08))
        trail_drop = float(self.sc.get("trail_drop", 0.15))
        salvage_bid = float(self.sc.get("salvage_bid", 0.22))
        min_salvage_bid = float(self.sc.get("min_salvage_bid", 0.02))

        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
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
            bid, _ = self.side_bid_ask(m, p["side"])
            if bid <= 0:
                continue
            entry = f(p.get("price"))
            peak = max(f(p.get("peak_bid"), bid), bid)
            p["peak_bid"] = round(peak, 4)
            tp_target = min(round(entry + tp_delta, 2), tp_cap)

            if bid >= tp_target - 1e-9:
                self.sell_position(tk, p, m, bid, "tp_12c", is_taker=True)
                out["tp_exits"] += 1
            elif peak >= entry + trail_arm - 1e-9 and bid <= peak - trail_drop + 1e-9 and bid >= min_salvage_bid:
                self.sell_position(tk, p, m, bid, "trailing_stop_15c", is_taker=True)
                out["trail_exits"] += 1
            elif min_salvage_bid <= bid <= salvage_bid + 1e-9:
                self.sell_position(tk, p, m, bid, "salvage_22c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def process_orders(self) -> tuple[int, int]:
        fills = cancels = 0
        cancel_before = float(self.sc.get("cancel_before_start_minutes", 5.0))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        now = now_utc()
        if not self.state["open_orders"]:
            return 0, 0
        fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
        for oid, o in list(self.state["open_orders"].items()):
            tk = o["ticker"]
            item = fetched.get(tk)
            if not item:
                continue
            mk = item["market"]
            if mk.get("status") not in ("active", "open"):
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "market_not_open"})
                cancels += 1
                continue
            start = ts(o.get("game_start_utc"))
            if start and (start - now).total_seconds() / 60.0 < cancel_before:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "cancel_before_start"})
                cancels += 1
                continue
            try:
                sb_eval = self.sb.evaluate_market(mk)
            except Exception:  # noqa: BLE001
                sb_eval = None
            if sb_eval and float(sb_eval["fair_yes"]) < float(o["estimate"]) - 0.025:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "consensus_dropped"})
                cancels += 1
                continue

            # FIFO queue-aware maker fill check
            yb, ya = self.side_bid_ask(mk, "yes")
            L = float(o["limit_price"])
            vol_now = f(mk.get("volume_fp") or mk.get("volume"))
            vol_delta = max(0.0, vol_now - f(o.get("last_volume"), vol_now))
            o["last_volume"] = vol_now
            crossed = (ya > 0 and ya <= L + 1e-9)
            if not crossed and vol_delta > 0 and yb <= L + 1e-9:
                o["queue_ahead"] = round(max(0.0, f(o.get("queue_ahead")) - vol_delta * 0.5), 2)
            if crossed or f(o.get("queue_ahead")) <= 0.0:
                n = int(o["contracts"])
                fee_mult = f(mk.get("fee_multiplier"), 1.0)
                fee = round(kalshi_fee(L, n, maker_rate, fee_mult, "centicent"), 4)
                del self.state["open_orders"][oid]
                self.record_buy(
                    m=mk,
                    side="yes",
                    price=L,
                    contracts=n,
                    fee=fee,
                    meta={
                        "group_key": o["group_key"],
                        "tier_pct": o["tier_pct"],
                        "estimate": o["estimate"],
                        "entry_edge": o["entry_edge"],
                        "book_count": o.get("book_count"),
                        "book_disagreement": o.get("book_disagreement"),
                        "game_start_utc": o.get("game_start_utc"),
                        "fill_trigger": "ask_crossed" if crossed else "queue_cleared",
                        "book_depth": o.get("book_depth"),
                    },
                    extra_proof={"order": o},
                )
                self.state.setdefault("traded_games", []).append(o["group_key"])
                self.state["traded_games"] = self.state["traded_games"][-200:]
                fills += 1
        return fills, cancels

    def scan(self) -> dict:
        c = {"scanned": 0, "in_band": 0, "matched_sb": 0, "placed": 0, "vetoed": 0}
        if self.no_new_trades:
            return c
        lo = float(self.sc.get("min_price", 0.60))
        hi = float(self.sc.get("max_price", 0.82))
        min_edge = float(self.sc.get("min_edge", 0.005))
        min_h = float(self.sc.get("min_hours_to_start", 2.0))
        max_spread = float(self.sc.get("max_spread", 0.05))
        min_oi = float(self.sc.get("min_open_interest", 150.0))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        max_daily = int(self.risk.get("max_trades_per_day", 20))
        now = now_utc()

        by_series = self.api.list_series_many(self.series_list, max_workers=4)
        for series, markets in by_series.items():
            max_h = self._max_hours(series)
            for m in markets:
                c["scanned"] += 1
                if int(self.state.get("trades_today", 0)) + len(self.state["open_orders"]) >= max_daily:
                    return c
                tk = m["ticker"]
                gk = game_key(m.get("event_ticker") or tk)
                if self._game_used(gk):
                    continue
                yb, ya = self.side_bid_ask(m, "yes")
                oi = f(m.get("open_interest_fp") or m.get("open_interest"))
                if yb <= 0 or ya <= 0 or (ya - yb) > max_spread + 1e-9 or oi < min_oi:
                    continue
                mid = round(0.5 * (yb + ya), 4)
                if not (lo <= mid <= hi):
                    continue
                c["in_band"] += 1
                try:
                    sb_eval = self.sb.evaluate_market(m)
                except Exception:  # noqa: BLE001
                    sb_eval = None
                if not sb_eval:
                    continue
                c["matched_sb"] += 1
                if sb_eval.get("disagreement_veto"):
                    c["vetoed"] += 1
                    continue
                start = ts(sb_eval.get("start_time"))
                if not start:
                    continue
                hrs = (start - now).total_seconds() / 3600.0
                if not (min_h <= hrs <= max_h):
                    continue

                L = maker_limit(yb, ya)
                fee_mult = f(m.get("fee_multiplier"), 1.0)
                fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                fair = float(sb_eval["fair_yes"])
                edge = round(fair - (L + fee_per), 4)
                if L > round(yb, 2) + 1e-9 and (edge < min_edge or L > hi + 1e-9):
                    L = round(yb, 2)
                    fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                    edge = round(fair - (L + fee_per), 4)
                if not (lo <= L <= hi) or edge < min_edge:
                    c["vetoed"] += 1
                    continue

                # Variable 1-3% sizing
                books = int(sb_eval.get("book_count", 0))
                disagree = float(sb_eval.get("book_disagreement", 1.0))
                spread = round(ya - yb, 4)
                if edge >= 0.03 and books >= 4 and disagree <= 0.03 and oi >= 1000.0 and spread <= 0.03 + 1e-9:
                    tier = 0.03
                elif edge >= 0.015 and books >= 3 and oi >= 400.0 and spread <= 0.03 + 1e-9:
                    tier = 0.02
                else:
                    tier = 0.01

                allowed, eff_tier = self.allowed_dollars_for_trade(tier, gk)
                n = int(math.floor(allowed / (L + fee_per)))
                if n < 1:
                    continue

                # Pull orderbook for realistic FIFO queue ahead
                ob_resp = {}  # log-only book capture
                q_ahead = 25.0
                try:
                    ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
                    ob = ob_resp.get("orderbook") or {}  # unchanged queue extraction
                    q_ahead = queue_ahead_at_limit(ob.get("yes_dollars") or ob.get("yes") or [], L)
                except Exception:  # noqa: BLE001
                    pass

                try:  # log-only: top-3 book depth / imbalance from the same orderbook response
                    book_depth = summarize_orderbook(ob_resp, "yes", L)
                except Exception:  # noqa: BLE001
                    book_depth = None
                oid = f"ORD-{self._next_id()}"
                order = {
                    "order_id": oid, "ticker": tk, "title": m.get("title", ""), "url": market_url(m),
                    "side": "yes", "contracts": n, "limit_price": L,
                    "cost_est": round((L + fee_per) * n, 4), "queue_ahead": q_ahead,
                    "last_volume": f(m.get("volume_fp") or m.get("volume")),
                    "placed_utc": iso(now), "group_key": gk, "tier_pct": eff_tier,
                    "estimate": fair, "entry_edge": edge, "book_count": books,
                    "book_disagreement": disagree, "game_start_utc": sb_eval.get("start_time"),
                    "book_depth": book_depth,
                }
                self.state["open_orders"][oid] = order
                self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
                c["placed"] += 1
                log.info("[v3_favorites] PLACE %s L=%.2f n=%d tier=%.0f%% fair=%.3f edge=%+.3f hrs=%.2f",
                         tk, L, n, eff_tier * 100, fair, edge, hrs)
        return c

    def _cycle_impl(self) -> dict:
        settled = self.settle_and_mark()
        exits = self.manage_exits()
        fills, cancels = self.process_orders()
        scan = self.scan()
        return {"settled": len(settled), "fills": fills, "cancels": cancels, **exits, **scan}


if __name__ == "__main__":
    sys.exit(run_cli(V3FavoritesDesk))
