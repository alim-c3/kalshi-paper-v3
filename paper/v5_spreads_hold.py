"""v5_spreads_hold (EXP-13 + learnings): sports point spreads 55-80c, sharp-book consensus,
flat 2%, hold to settlement, salvage <= 18c while a bid exists. v3_revised is not modified."""
from __future__ import annotations

import sys
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper.engine import f  # noqa: E402
from paper.families import game_key  # noqa: E402
from paper.v3_common import run_cli  # noqa: E402
from paper.v3_revised import V3RevisedDesk  # noqa: E402
from paper import v5_common as v5  # noqa: E402


class V5SpreadsHoldDesk(V3RevisedDesk):
    name = "v5_spreads_hold"
    prefix = "V5SH"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.sc = self.cfg.get("v5_spreads_hold") or self.sc
        self._monitor_blocked = False

    def allowed_dollars_for_trade(self, tier_frac: float, group_key: str) -> tuple[float, float]:
        eq = self.equity()
        frac = 0.02
        if self.drawdown_pct() >= 0.10 - 1e-9:
            frac = 0.01
        rem_game = max(0.0, round(eq * 0.03, 4) - self.group_exposure(group_key))
        rem_open = max(0.0, round(eq * 0.30, 4) - self.open_exposure())
        rem_cash = max(0.0, f(self.state["cash"]))
        return round(min(round(eq * frac, 4), rem_game, rem_open, rem_cash), 4), frac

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
            if 0.02 <= bid <= 0.18 + 1e-9:
                self.sell_position(tk, p, m, bid, "salvage_18c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def scan(self) -> dict:
        if self._monitor_blocked:
            return {"scanned": 0, "placed": 0, "monitor_blocked": 1}
        before = set(self.state["open_orders"].keys())
        c = super().scan()
        for oid in list(self.state["open_orders"].keys()):
            if oid in before:
                continue
            o = self.state["open_orders"][oid]
            gk = o.get("group_key") or game_key(o["ticker"])
            edge = float(o.get("entry_edge") or 0.0)
            if edge > v5.SANITY_EDGE_CAP:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "order_id": oid, "ticker": o["ticker"],
                                              "reason": "sanity_edge_gt_20c", "entry_edge": edge})
                v5._log_conflict({"type": "sanity_skip", "portfolio": self.name, "ticker": o["ticker"], "edge": edge})
                c["placed"] = max(0, c.get("placed", 0) - 1)
                continue
            ok, why = v5.try_claim(self.name, gk, o["ticker"])
            if not ok:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "order_id": oid, "ticker": o["ticker"],
                                              "reason": f"v5_cross_cap_{why}"})
                c["placed"] = max(0, c.get("placed", 0) - 1)
                c["cross_blocked"] = c.get("cross_blocked", 0) + 1
        return c

    def _cycle_impl(self) -> dict:
        ok, gap = v5.monitor_ok(self.state)
        self._monitor_blocked = (not ok) and not self.no_new_trades
        out = super()._cycle_impl()
        keys = set(self.state.get("traded_games") or [])
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            keys.add(obj.get("group_key") or game_key(obj["ticker"]))
        v5.sync_claims(self.name, keys)
        out["monitor_gap_s"] = gap
        out.update(v5.clv_summary(self.root))
        return out


if __name__ == "__main__":
    sys.exit(run_cli(V5SpreadsHoldDesk, default_until=v5.DEFAULT_UNTIL_V5))
