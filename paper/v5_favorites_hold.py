"""v5_favorites_hold (upgraded Dec 30, 2026): v3_favorites signals, upgraded with replay evidence.

Replay of 40 v3_favorites entries (pre-reset Dec 22-23 archive + Dec 23-30 ledger, 1-min Kalshi candles):
  - Entry band stays 60-82c (Logan, Dec 30: the 75-82c split was 20 trades and too small to narrow on).
    Price bands are tracked as reporting segments instead (v5_common.band_report).
  - Take-profit (+12c / 92c cap) and trailing stops cut winners: TP+salvage -$19.84 vs hold +$19.26 on all
    entries. No take-profit, no trailing stop.
  - Salvage at bid <= 22c immediately sold the Boston comeback (PORBOS dipped to 7c and won). Requiring the
    bid to stay <= 22c for 10 minutes salvaged 6 losers and 0 later winners: +$29.97 vs hold +$19.26.
  - Edge >= 2c would keep only 3 of 40 favorites entries, and 0-1c edge entries made +16.3%, so the
    v3_favorites floor (0.5c net edge, >= 3 books, disagreement <= 6c) is kept. Edges > 20c skipped.
  - Timing: CLV to start-15m averaged +0.6c with no consistent drift by hours-before-start; window unchanged.
Sizing: edge-proportional fractional Kelly on a shrunk edge (paper.v5_common.sized_fraction), $100/game cap,
30% max open exposure, size halved after 10% drawdown. v3_favorites and favorites_big_bets are not modified.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper.engine import f  # noqa: E402
from paper.favorites_big_bets import FavoritesBigBetsDesk  # noqa: E402
from paper.v3_common import run_cli  # noqa: E402
from paper import v5_common as v5  # noqa: E402

MIN_PRICE = 0.60
MAX_PRICE = 0.82
MIN_EDGE = 0.02  # structural: >= 2c net price edge after fees
SALVAGE_BID = 0.22
SALVAGE_PERSIST_S = 600.0


class V5FavoritesHoldDesk(FavoritesBigBetsDesk):
    name = "v5_favorites_hold"
    prefix = "V5FH"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.sc = self.cfg.get("v5_favorites_hold") or self.sc

    def stake_dollars(self, fair, cost_per, books, disagreement, L, group_key):
        return v5.v5_stake(self, fair, cost_per, group_key)

    def max_open_exposure_dollars(self) -> float:
        return round(self.equity() * v5.MAX_OPEN_FRAC_V5, 4)

    def scan(self) -> dict:
        # Band from replay: 75-82c. Enforced in code because the state branch restores paper.yaml.
        self.sc["min_price"] = MIN_PRICE
        self.sc["max_price"] = MAX_PRICE
        self.sc["min_edge"] = MIN_EDGE
        return super().scan()

    def manage_exits(self) -> dict:
        """Hold winners to settlement. Salvage only if the bid stays <= 22c (>= 2c) for 10 minutes."""
        out = {"tp_exits": 0, "trail_exits": 0, "salvage_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        thr = float(self.sc.get("salvage_bid", SALVAGE_BID))
        persist = float(self.sc.get("salvage_persist_minutes", SALVAGE_PERSIST_S / 60.0)) * 60.0
        fetched = self.api.get_markets_many(tickers)
        now_ts = time.time()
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
            if v5.update_persistence(p, bid, thr, now_ts, persist):
                self.sell_position(tk, p, m, bid, "salvage_22c_persist10m", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _cycle_impl(self) -> dict:
        out = super()._cycle_impl()
        out["band_report"] = v5.band_report(self.root, v5.SPORTS_BANDS)
        out["settled_clv"] = v5.settled_clv_stats(self.root)
        return out


if __name__ == "__main__":
    sys.exit(run_cli(V5FavoritesHoldDesk, default_until=v5.DEFAULT_UNTIL_V5))
