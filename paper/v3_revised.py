"""V3 Portfolio 1: v3_revised (upgraded refined) — Sports Point Spreads.

Rules (Dec 22-29, 2026):
  - Universe: Sports point spreads on Kalshi. Prefer US college (ncaamb/ncaawb/ncaaf);
    keep global soccer spreads clearing the band; throttle US pro (nba/nfl/nhl -> stricter edge & 1% cap).
  - Entry: Ask 55-64c ONLY (drop 65-80c), 2-6h before scheduled end, 1 position per game,
    PASSIVE MAKER limit (bid+1c if spread>=2c else bid, capped at 64c), maker fee 0.0175.
    Fee-adjusted net edge at the limit >= 1c (college/soccer), >= 2c + >= 4 books (throttled US pro);
    interpolated alternate lines need +0.5c extra. Daily limit 15 new positions.
  - Variable sizing (1-3% of equity, hard 3% per game cap, 30% open exposure, 10% DD throttle -> 1%):
      * 3%: highest-conviction liquid 55-59c YES US college spread with >=3 books & >=3c net edge
      * 2%: base tier (college or liquid global soccer clearing 55-64c & >=2c net edge)
      * 1%: thin books, low-edge (2-3c), unmatched calibration-only spread, or throttled US pro
  - Fair value: sharp-book consensus only (exact main-line match, else Normal-margin alternate-line
    interpolation within +/-5.5 pts of the consensus main spread). No calibration fallback.
  - Exits: hard cap 92c; trailing stop armed once peak_bid >= entry + 12c, exit if bid <= peak - 8c;
    salvage <= 18c.
  - True CLV: logged in pre-start window (0-20 min before tip/kickoff): clv_kalshi_c + clv_books_c.
"""
from __future__ import annotations

import logging
import math
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, f, iso, market_url, now_utc, ts  # noqa: E402
from paper.families import family, game_key  # noqa: E402
from paper.sportsbooks import SERIES_MAP, SportsbookConsensus  # noqa: E402
from paper.strategy import Calibration  # noqa: E402
from paper.v3_common import V3Desk, maker_limit, queue_ahead_at_limit, run_cli, summarize_orderbook  # noqa: E402

log = logging.getLogger("paper.v3_revised")

COLLEGE_SPREAD_SERIES = {"KXNCAAMBSPREAD", "KXNCAAWBSPREAD", "KXNCAAFSPREAD"}
US_PRO_SPREAD_SERIES = {"KXNBASPREAD", "KXNFLSPREAD", "KXNHLSPREAD", "KXMLBSPREAD"}
KEY_SPREAD_SERIES = [
    "KXNCAAMBSPREAD", "KXNCAAWBSPREAD", "KXNCAAFSPREAD",
    "KXNBASPREAD", "KXNFLSPREAD", "KXNHLSPREAD",
    "KXEPLSPREAD", "KXUCLSPREAD", "KXLALIGASPREAD", "KXSERIEASPREAD",
    "KXBUNDESLIGASPREAD", "KXLIGUE1SPREAD", "KXMLSSPREAD",
]


def classify_spread_bucket(series: str) -> str:
    s = series.upper()
    if s in COLLEGE_SPREAD_SERIES or "NCAA" in s:
        return "college"
    if s in US_PRO_SPREAD_SERIES:
        return "us_pro"
    return "soccer_or_global"


class V3RevisedDesk(V3Desk):
    name = "v3_revised"
    prefix = "RV3"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.cal = Calibration.load(CODE / self.cfg.get("calibration", "state/calibration_live.json"))
        self.sb = SportsbookConsensus(
            min_books=int(self.sc.get("min_books", 3)),
            max_disagreement=float(self.sc.get("max_book_disagreement", 0.06)),
            cache_ttl_s=int(self.sc.get("sportsbook_cache_ttl_s", 180)),
            spread_fix=True,
            devig_method="power",
        )
        # Hard timeout on sportsbook HTTP session
        self._orig_sb_get = self.sb.session.get
        self.sb.session.get = lambda url, **kw: self._orig_sb_get(url, **{**kw, "timeout": (5, 8)})
        self.state.setdefault("traded_games", [])

    def _game_used(self, gk: str) -> bool:
        if any(p.get("group_key") == gk for p in self.state["positions"].values()):
            return True
        if any(o.get("group_key") == gk for o in self.state["open_orders"].values()):
            return True
        return gk in (self.state.get("traded_games") or [])

    def _estimate_game_start(self, m: dict, sb_eval: dict | None) -> datetime | None:
        if sb_eval and sb_eval.get("start_time"):
            return ts(sb_eval["start_time"])
        exp = ts(m.get("expected_expiration_time") or m.get("close_time"))
        if exp:
            return exp - timedelta(hours=2.75)
        return None

    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        """Log true pre-start CLV (0-20 min before tipoff/kickoff), never mid-game."""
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
            sb_eval = None
            try:
                sb_eval = self.sb.evaluate_market(m)
            except Exception:  # noqa: BLE001
                sb_eval = None
            if not sb_eval:
                try:
                    sb_eval = self.sb.evaluate_spread_alt(m)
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
        """Hard cap 92c; trailing stop armed at entry+12c, exit on 8c pullback from peak; salvage <= 18c.
        No flat +12c take-profit, so winning spreads can run toward $1.00."""
        out = {"tp_exits": 0, "trail_exits": 0, "salvage_exits": 0}
        tp_cap = float(self.sc.get("tp_cap", 0.92))
        trail_arm = float(self.sc.get("trail_arm_delta_v2", 0.12))  # new key: old yaml trail_arm_delta=0.08 is superseded
        trail_drop = float(self.sc.get("trail_drop_v2", 0.08))  # new key: old yaml trail_drop=0.10 is superseded
        salvage_bid = float(self.sc.get("salvage_bid", 0.18))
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

            if bid >= tp_cap - 1e-9:
                self.sell_position(tk, p, m, bid, "tp_cap_92c", is_taker=True)
                out["tp_exits"] += 1
            elif peak >= entry + trail_arm - 1e-9 and bid <= peak - trail_drop + 1e-9 and bid >= min_salvage_bid:
                self.sell_position(tk, p, m, bid, "trailing_stop", is_taker=True)
                out["trail_exits"] += 1
            elif min_salvage_bid <= bid <= salvage_bid + 1e-9:
                self.sell_position(tk, p, m, bid, "salvage_18c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _fair_for(self, m: dict, series: str) -> tuple[dict | None, str | None]:
        """Sharp-book fair value: exact main-line consensus, else alternate-line interpolation."""
        if series not in SERIES_MAP:
            return None, None
        try:
            sb = self.sb.evaluate_market(m)
        except Exception:  # noqa: BLE001
            sb = None
        if sb:
            return sb, "sportsbook"
        try:
            sb = self.sb.evaluate_spread_alt(m)
        except Exception:  # noqa: BLE001
            sb = None
        if sb:
            return sb, "sportsbook_alt"
        return None, None

    def _required_edge(self, bucket: str, edge_source: str | None) -> float:
        if bucket == "us_pro":
            req = float(self.sc.get("us_pro_min_edge", 0.02))
        else:
            req = float(self.sc.get("min_edge_maker", 0.01))
        if edge_source == "sportsbook_alt":
            req += float(self.sc.get("alt_line_edge_buffer", 0.005))
        return req

    def process_orders(self) -> tuple[int, int]:
        """Queue-aware FIFO maker fills; cancel before tipoff or if maker edge turns negative."""
        fills = cancels = 0
        cancel_before = float(self.sc.get("cancel_before_start_minutes", 5.0))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        now = now_utc()
        if not self.state["open_orders"]:
            return 0, 0

        def _cancel(oid: str, o: dict, reason: str) -> None:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid,
                                         "ticker": o["ticker"], "reason": reason})

        fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
        for oid, o in list(self.state["open_orders"].items()):
            tk = o["ticker"]
            item = fetched.get(tk)
            if not item:
                continue
            mk = item["market"]
            if mk.get("status") not in ("active", "open"):
                _cancel(oid, o, "market_not_open")
                cancels += 1
                continue
            start = ts(o.get("game_start_utc"))
            if start and (start - now).total_seconds() / 60.0 < cancel_before:
                _cancel(oid, o, "cancel_before_start")
                cancels += 1
                continue
            side = o["side"]
            L = float(o["limit_price"])
            fee_mult = f(mk.get("fee_multiplier"), 1.0)
            sb_eval, src = self._fair_for(mk, tk.split("-")[0].upper())
            if sb_eval:
                fair_yes = float(sb_eval["fair_yes"])
                fair_side = fair_yes if side == "yes" else (1.0 - fair_yes)
                fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                cur_edge = round(fair_side - (L + fee_per), 4)
                o["current_edge"] = cur_edge
                if cur_edge < 0.0 or sb_eval.get("disagreement_veto"):
                    _cancel(oid, o, "edge_negative" if cur_edge < 0.0 else "book_disagreement")
                    cancels += 1
                    continue

            bid, ask = self.side_bid_ask(mk, side)
            vol_now = f(mk.get("volume_fp") or mk.get("volume"))
            vol_delta = max(0.0, vol_now - f(o.get("last_volume"), vol_now))
            o["last_volume"] = vol_now
            crossed = (ask > 0 and ask <= L + 1e-9)
            if not crossed and vol_delta > 0 and bid <= L + 1e-9:
                o["queue_ahead"] = round(max(0.0, f(o.get("queue_ahead")) - vol_delta * 0.5), 2)
            if crossed or f(o.get("queue_ahead")) <= 0.0:
                n = int(o["contracts"])
                fee = round(kalshi_fee(L, n, maker_rate, fee_mult, "centicent"), 4)
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "FILL", "utc": iso(now), "order_id": oid, "ticker": tk,
                                             "side": side, "limit_price": L, "contracts": n})
                self.record_buy(
                    m=mk,
                    side=side,
                    price=L,
                    contracts=n,
                    fee=fee,
                    meta={
                        "group_key": o["group_key"],
                        "bucket": o.get("bucket"),
                        "tier_pct": o["tier_pct"],
                        "estimate": o["estimate"],
                        "entry_edge": o["entry_edge"],
                        "edge_source": o.get("edge_source"),
                        "book_count": o.get("book_count"),
                        "book_disagreement": o.get("book_disagreement"),
                        "hrs_to_end": o.get("hrs_to_end"),
                        "game_start_utc": o.get("game_start_utc"),
                        "maker": True,
                        "fill_trigger": "ask_crossed" if crossed else "queue_cleared",
                        "book_depth": o.get("book_depth"),
                    },
                    extra_proof={"order": o},
                )
                self.state.setdefault("traded_games", []).append(o["group_key"])
                self.state["traded_games"] = self.state["traded_games"][-200:]
                fills += 1
        return fills, cancels

    def _discover_spread_markets(self) -> list[dict]:
        """Fast discovery of open sports spread markets in the 2-6h window."""
        now = now_utc()
        win_lo = float(self.sc.get("min_hours", 2.0))
        win_hi = float(self.sc.get("max_hours", 6.0))
        seen: dict[str, dict] = {}

        # 1) Query key college, US pro, and top soccer spread series concurrently
        by_series = self.api.list_series_many(KEY_SPREAD_SERIES, max_workers=4)
        for mkts in by_series.values():
            for m in mkts:
                seen[m["ticker"]] = m

        # 2) Also scan general open markets closing within 1.5-6.5h to catch global soccer / other college spreads
        min_ts = int((now + timedelta(hours=max(1.0, win_lo - 0.5))).timestamp())
        max_ts = int((now + timedelta(hours=win_hi + 0.5)).timestamp())
        cursor = None
        for _ in range(4):
            params = {"status": "open", "limit": 200, "min_close_ts": min_ts, "max_close_ts": max_ts}
            if cursor:
                params["cursor"] = cursor
            try:
                resp = self.api.get("/markets", params)[0]
            except Exception as exc:  # noqa: BLE001
                log.warning("general spread scan failed: %s", exc)
                break
            for m in resp.get("markets") or []:
                tk = m.get("ticker", "")
                series = tk.split("-")[0].upper()
                if family(series, "Sports") == "sports_spread":
                    seen[tk] = m
            cursor = resp.get("cursor")
            if not cursor:
                break
        return list(seen.values())

    def scan(self) -> dict:
        c = {"scanned": 0, "in_band": 0, "matched_sb": 0, "matched_exact": 0, "matched_alt": 0,
             "placed": 0, "vetoed": 0}
        if self.no_new_trades:
            return c

        lo = float(self.sc.get("lo", 0.55))
        hi = float(self.sc.get("hi", 0.64))
        win_lo = float(self.sc.get("min_hours", 2.0))
        win_hi = float(self.sc.get("max_hours", 6.0))
        max_spread = float(self.sc.get("max_spread", 0.05))
        min_oi = float(self.sc.get("min_open_interest", 100.0))
        max_daily = int(self.risk.get("max_trades_per_day", 15))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))

        now = now_utc()
        markets = self._discover_spread_markets()
        c["scanned"] = len(markets)

        candidates = []
        for m in markets:
            tk = m.get("ticker", "")
            series = tk.split("-")[0].upper()
            if family(series, "Sports") != "sports_spread":
                continue
            exp = ts(m.get("expected_expiration_time") or m.get("close_time"))
            if not exp:
                continue
            hrs = (exp - now).total_seconds() / 3600.0
            if not (win_lo <= hrs <= win_hi):
                continue
            gk = game_key(m.get("event_ticker") or tk)
            if self._game_used(gk):
                continue
            oi = f(m.get("open_interest_fp") or m.get("open_interest"))
            vol = f(m.get("volume_fp") or m.get("volume"))
            if max(oi, vol) < min_oi:
                continue

            for side in ("yes", "no"):
                bid, ask = self.side_bid_ask(m, side)
                if not (lo <= ask <= hi):
                    continue
                if bid <= 0 or (ask - bid) > max_spread + 1e-9:
                    continue
                bucket = classify_spread_bucket(series)
                prio = 0 if bucket == "college" else (1 if bucket == "soccer_or_global" else 2)
                candidates.append((prio, -oi, m, series, gk, side, bid, ask, hrs, oi, bucket))

        candidates.sort(key=lambda x: (x[0], x[1]))
        c["in_band"] = len(candidates)

        for prio, _, m, series, gk, side, bid, ask, hrs, oi, bucket in candidates:
            if int(self.state.get("trades_today", 0)) + len(self.state["open_orders"]) >= max_daily:
                break
            if self._game_used(gk):
                continue
            if self.open_exposure() >= self.max_open_exposure_dollars() - 5.0:
                break
            tk = m["ticker"]

            sb_eval, edge_source = self._fair_for(m, series)
            if not sb_eval:
                # No sharp-book fair value (unmatched game / line too far from main / soccer): skip.
                c["vetoed"] += 1
                continue
            c["matched_sb"] += 1
            c["matched_exact" if edge_source == "sportsbook" else "matched_alt"] += 1
            if sb_eval.get("disagreement_veto"):
                c["vetoed"] += 1
                continue
            fair_yes = float(sb_eval["fair_yes"])
            fair_side = fair_yes if side == "yes" else (1.0 - fair_yes)
            books = int(sb_eval.get("book_count", 0))
            disagree = float(sb_eval.get("book_disagreement", 1.0))

            # Passive maker limit: bid+1c when spread >= 2c else bid; never above 64c or the ask.
            L = min(maker_limit(bid, ask), hi)
            if L >= ask - 1e-9:
                L = round(bid, 2)
            fee_mult = f(m.get("fee_multiplier"), 1.0)
            fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
            edge = round(fair_side - (L + fee_per), 4)

            req_edge = self._required_edge(bucket, edge_source)
            if bucket == "us_pro" and (books < 4 or disagree > 0.04):
                c["vetoed"] += 1
                continue
            if edge < req_edge - 1e-9:
                c["vetoed"] += 1
                continue

            # Variable 1-3% sizing tier
            spread = round(ask - bid, 4)
            if (
                bucket == "college"
                and side == "yes"
                and 0.55 <= L <= 0.59 + 1e-9
                and edge_source == "sportsbook"
                and books >= 3
                and disagree <= 0.05
                and edge >= 0.03
                and oi >= 500.0
                and spread <= 0.03 + 1e-9
            ):
                tier = 0.03
            elif bucket == "us_pro" or edge_source != "sportsbook" or edge < 0.03 or oi < 250.0 or spread > 0.03 + 1e-9:
                if bucket in ("college", "soccer_or_global") and edge >= 0.025 and oi >= 500.0 and spread <= 0.02 + 1e-9:
                    tier = 0.02
                else:
                    tier = 0.01
            else:
                tier = 0.02

            allowed, eff_tier = self.allowed_dollars_for_trade(tier, gk)
            n = int(math.floor(allowed / (L + fee_per)))
            if n < 1:
                continue

            ob_resp = {}  # log-only book capture
            q_ahead = 25.0
            try:
                ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
                ob = ob_resp.get("orderbook") or {}  # unchanged queue extraction
                lvl_key = "yes_dollars" if side == "yes" else "no_dollars"
                q_ahead = queue_ahead_at_limit(ob.get(lvl_key) or ob.get(side) or [], L)
            except Exception:  # noqa: BLE001
                pass

            start_dt = self._estimate_game_start(m, sb_eval)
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
                "placed_utc": iso(now), "group_key": gk, "bucket": bucket, "tier_pct": eff_tier,
                "estimate": round(fair_side, 4), "entry_edge": edge, "edge_source": edge_source,
                "book_count": books, "book_disagreement": disagree, "hrs_to_end": round(hrs, 2),
                "game_start_utc": iso(start_dt) if start_dt else None,
                "book_depth": book_depth,
            }
            self.state["open_orders"][oid] = order
            self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
            c["placed"] += 1
            log.info("[v3_revised] PLACE %s %s L=%.2f n=%d tier=%.0f%% fair=%.3f edge=%+.3f (%s, books=%d)",
                     tk, side.upper(), L, n, eff_tier * 100, fair_side, edge, edge_source, books)

        return c

    def _cycle_impl(self) -> dict:
        settled = self.settle_and_mark()
        exits = self.manage_exits()
        fills, cancels = self.process_orders()
        scan = self.scan()
        return {"settled": len(settled), "fills": fills, "cancels": cancels, **exits, **scan}


if __name__ == "__main__":
    sys.exit(run_cli(V3RevisedDesk))
