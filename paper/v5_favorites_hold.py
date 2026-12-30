"""v5_favorites_hold: v3_favorites signals at flat 2%, but winners held to settlement.

Tests learning #7 (selling favorites at 93-99c gave up the last cents) against v3_favorites.
"""
from __future__ import annotations

import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper.engine import f  # noqa: E402
from paper.favorites_big_bets import FavoritesBigBetsDesk  # noqa: E402
from paper.v3_common import run_cli  # noqa: E402
from paper import v5_common as v5  # noqa: E402


class V5FavoritesHoldDesk(FavoritesBigBetsDesk):
    name = "v5_favorites_hold"
    prefix = "V5FH"

    def stake_dollars(self, fair, cost_per, books, disagreement, L, group_key):
        eq = self.equity()
        frac = 0.01 if self.drawdown_pct() >= 0.10 - 1e-9 else 0.02
        rem_game = max(0.0, round(eq * 0.03, 4) - self.group_exposure(group_key))
        rem_open = max(0.0, round(eq * 0.30, 4) - self.open_exposure())
        rem_cash = max(0.0, f(self.state["cash"]))
        return round(min(round(eq * frac, 4), rem_game, rem_open, rem_cash), 4), frac, {"flat": True}

    def max_open_exposure_dollars(self) -> float:
        return round(self.equity() * 0.30, 4)


if __name__ == "__main__":
    sys.exit(run_cli(V5FavoritesHoldDesk, default_until=v5.DEFAULT_UNTIL_V5))
