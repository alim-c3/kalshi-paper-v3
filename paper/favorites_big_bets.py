"""favorites_big_bets: $1,000 paper account using v3_favorites' exact universe and entry signals,
with confidence-scaled sizing. v3_favorites itself is NOT modified (this subclasses it).

Rules (Logan, Dec 30, 2026, final sizing update):
  - Same signals as v3_favorites: NBA/NCAAB/NFL moneylines, 60-82c maker entry, >= 3 books Power de-vig,
    disagreement <= 6c, net edge >= 0.5c, 2h..12h (NFL 24h) before start, 1 position per game.
  - Sizing by confidence, fractional Kelly clamped to 2%-10% of equity ($20-$100 on $1,000):
        c      = L + maker_fee_per_contract
        f_full = (fair - c) / (1 - c)                      # full Kelly fraction for a binary contract
        q      = q_books * q_agree * q_fav                 # consensus quality, 0.5 .. 1.15
        q_books = 0.85 if books == 3 else 1.00 if books == 4 else 1.05 (books >= 5)
        q_agree = clamp(1 - disagreement / 0.06, 0.60, 1.00)
        q_fav   = 0.90 + 0.20 * clamp((L - 0.60) / 0.22, 0, 1)   # 0.90 at 60c .. 1.10 at >= 82c
        frac    = clamp(0.75 * f_full * q, 0.02, 0.10)
        if drawdown from peak >= 20%: frac = frac / 2
    stake = min(frac * equity, $100 - cost already on this game, 40% * equity - open exposure, cash)
  - Hard $100 cap on total cost across all bets on one game/event.
  - Max open exposure 40%. No daily trade cap.
  - Exits: hold to settlement (no +12c TP, no trailing stop, no 92c cap). Salvage only when the live bid
    is <= 22c (>= 2c), i.e. recovery is unlikely and a bid still exists.
  - CLV logged in the pre-start window (0-20 min before tipoff), same as v3_favorites.
  - Sanity cap: edge > 20c skipped + logged. V5 cross-bot cap: one bet per game across the V5 batch;
    overlaps with computer_one / v3_favorites logged.
"""
from __future__ import annotations

import logging
import math
import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import f, iso, market_url, now_utc, ts  # noqa: E402
from paper.families import game_key  # noqa: E402
from paper.v3_common import maker_limit, queue_ahead_from_orderbook, run_cli, summarize_orderbook  # noqa: E402
from paper.v3_favorites import V3FavoritesDesk  # noqa: E402
from paper import v5_common as v5  # noqa: E402

log = logging.getLogger("paper.favorites_big_bets")

GAME_CAP_DOLLARS = 100.0
MAX_OPEN_FRAC = 0.40


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def confidence_fraction(fair: float, cost_per: float, books: int, disagreement: float, limit_price: float) -> tuple[float, dict]:
    """Fractional-Kelly confidence sizing, clamped to [2%, 10%] of equity. Returns (frac, details)."""
    c = min(max(cost_per, 0.01), 0.99)
    f_full = max(0.0, (fair - c) / (1.0 - c))
    q_books = 0.85 if books <= 3 else (1.00 if books == 4 else 1.05)
    q_agree = _clamp(1.0 - float(disagreement) / 0.06, 0.60, 1.00)
    q_fav = 0.90 + 0.20 * _clamp((limit_price - 0.60) / 0.22, 0.0, 1.0)
    q = q_books * q_agree * q_fav
    raw = 0.75 * f_full * q
    frac = _clamp(raw, 0.02, 0.10)
    return frac, {"kelly_full": round(f_full, 4), "q_books": q_books, "q_agree": round(q_agree, 3),
                  "q_fav": round(q_fav, 3), "kelly_raw_frac": round(raw, 4)}


class FavoritesBigBetsDesk(V3FavoritesDesk):
    name = "favorites_big_bets"
    prefix = "FBB"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self._monitor_blocked = False

    def max_open_exposure_dollars(self) -> float:
        return round(self.equity() * MAX_OPEN_FRAC, 4)

    def stake_dollars(self, fair: float, cost_per: float, books: int, disagreement: float, L: float,
                      group_key: str) -> tuple[float, float, dict]:
        eq = self.equity()
        frac, det = confidence_fraction(fair, cost_per, books, disagreement, L)
        dd = self.drawdown_pct()
        det["drawdown_pct"] = round(dd * 100, 2)
        if dd >= 0.20 - 1e-9:
            frac *= 0.5
            det["dd_halved"] = True
        rem_game = max(0.0, GAME_CAP_DOLLARS - self.group_exposure(group_key))
        rem_open = max(0.0, self.max_open_exposure_dollars() - self.open_exposure())
        rem_cash = max(0.0, f(self.state["cash"]))
        allowed = round(min(round(eq * frac, 4), rem_game, rem_open, rem_cash), 4)
        det.update({"rem_game_cap": round(rem_game, 2), "rem_open": round(rem_open, 2)})
        return allowed, round(frac, 4), det

    # ---- exits: hold winners, salvage only unlikely losers with a live bid ----------
    def manage_exits(self) -> dict:
        out = {"tp_exits": 0, "trail_exits": 0, "salvage_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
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
            p["peak_bid"] = round(max(f(p.get("peak_bid"), bid), bid), 4)
            if 0.02 <= bid <= 0.22 + 1e-9:
                self.sell_position(tk, p, m, bid, "salvage_22c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    # ---- entry scan: identical filters to v3_favorites, confidence sizing ----------
    def scan(self) -> dict:
        c = {"scanned": 0, "in_band": 0, "matched_sb": 0, "placed": 0, "vetoed": 0,
             "sanity_skips": 0, "cross_blocked": 0}
        if self.no_new_trades:
            return c
        if self._monitor_blocked:
            c["monitor_blocked"] = 1
            return c
        lo = float(self.sc.get("min_price", 0.60))
        hi = float(self.sc.get("max_price", 0.82))
        min_edge = float(self.sc.get("min_edge", 0.005))
        min_h = float(self.sc.get("min_hours_to_start", 2.0))
        max_spread = float(self.sc.get("max_spread", 0.05))
        min_oi = float(self.sc.get("min_open_interest", 150.0))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        now = now_utc()

        by_series = self.api.list_series_many(self.series_list, max_workers=4)
        for series, markets in by_series.items():
            max_h = self._max_hours(series)
            for m in markets:
                c["scanned"] += 1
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
                if edge > v5.SANITY_EDGE_CAP:
                    c["sanity_skips"] += 1
                    v5._log_conflict({"type": "sanity_skip", "portfolio": self.name, "ticker": tk, "edge": edge})
                    continue

                books = int(sb_eval.get("book_count", 0))
                disagree = float(sb_eval.get("book_disagreement", 1.0))
                allowed, frac, det = self.stake_dollars(fair, L + fee_per, books, disagree, L, gk)
                n = int(math.floor(allowed / (L + fee_per)))
                if n < 1:
                    continue
                ok, why = v5.try_claim(self.name, gk, tk)
                if not ok:
                    c["cross_blocked"] += 1
                    continue

                ob_resp = {}
                q_ahead = 25.0
                try:
                    ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
                    q_ahead = queue_ahead_from_orderbook(ob_resp, "yes", L)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    book_depth = summarize_orderbook(ob_resp, "yes", L)
                except Exception:  # noqa: BLE001
                    book_depth = None
                oid = f"ORD-{self._next_id()}"
                order = {
                    "order_id": oid, "ticker": tk, "title": m.get("title", ""), "url": market_url(m),
                    "side": "yes", "contracts": n, "limit_price": L,
                    "cost_est": round((L + fee_per) * n, 4), "queue_ahead": q_ahead,
                    "last_volume": f(m.get("volume_fp") or m.get("volume")),
                    "placed_utc": iso(now), "group_key": gk, "tier_pct": frac,
                    "estimate": fair, "entry_edge": edge, "book_count": books,
                    "book_disagreement": disagree, "game_start_utc": sb_eval.get("start_time"),
                    "book_depth": book_depth, "sizing": det,
                }
                self.state["open_orders"][oid] = order
                self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
                c["placed"] += 1
                log.info("[%s] PLACE %s L=%.2f n=%d size=%.1f%% fair=%.3f edge=%+.3f",
                         self.name, tk, L, n, frac * 100, fair, edge)
        return c

    def _active_keys(self) -> set[str]:
        keys = set(self.state.get("traded_games") or [])
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            keys.add(obj.get("group_key") or game_key(obj.get("event_ticker") or obj["ticker"]))
        return keys

    def _cycle_impl(self) -> dict:
        ok, gap = v5.monitor_ok(self.state)
        self._monitor_blocked = (not ok) and not self.no_new_trades
        out = super()._cycle_impl()
        v5.sync_claims(self.name, self._active_keys())
        out["monitor_gap_s"] = gap
        if self._monitor_blocked:
            out["monitor_blocked"] = 1
        out.update(v5.clv_summary(self.root))
        return out


if __name__ == "__main__":
    sys.exit(run_cli(FavoritesBigBetsDesk, default_until=v5.DEFAULT_UNTIL_V5))
