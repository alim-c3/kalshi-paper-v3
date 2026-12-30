"""v5_spreads_hold (upgraded Dec 30, 2026): sports point spreads from v3_revised's sharp-book consensus,
upgraded with replay evidence. v3_revised is not modified.

Replay of 20 v3_revised entries (pre-reset archive + Dec 23-30 ledger, 1-min Kalshi candles):
  - Band stays 55-80c (Logan, Dec 30: the 55-59c split was 8 trades and too small to narrow on).
  - Take-profit / 92c cap / trailing stops: simulated on 1-min paths they lost vs holding
    (cap+trail+salvage -$25.79, TP+12c -$17.99, vs hold +$5.45). Removed (no tp_delta).
  - Salvage at bid <= 18c immediately sold spread winners that dipped (Arizona 31c bid, won): -$48.56.
    Bid <= 18c persisting 10 minutes, only >= 60 min after start: +$16.21 vs hold +$5.45, 6 salvages,
    none later won.
  - Edge floor 2c net after fees (structural; the 3c split was too small a sample).
  - Timing: entries < 1h before start went 2-3 (-45.7%); 1-2h before start 6-2 (+35.2%). The scan window is
    hours to expected END, so no clean mapping; window unchanged (2-6h before expected end).
Sizing: edge-proportional fractional Kelly on a shrunk edge, $100/game cap, 30% max open exposure,
size halved after 10% drawdown. The parent sizes orders itself, so newly placed orders are resized here
before they can fill (they rest as maker orders).
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import f  # noqa: E402
from paper.families import game_key  # noqa: E402
from paper.v3_common import run_cli  # noqa: E402
from paper.v3_revised import V3RevisedDesk  # noqa: E402
from paper import v5_common as v5  # noqa: E402

LO = 0.55
HI = 0.80
MIN_EDGE = 0.02
SALVAGE_BID = 0.18
SALVAGE_PERSIST_S = 600.0
SALVAGE_MIN_AFTER_START_MIN = 60.0


class V5SpreadsHoldDesk(V3RevisedDesk):
    name = "v5_spreads_hold"
    prefix = "V5SH"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.sc = self.cfg.get("v5_spreads_hold") or self.sc
        # Replay-chosen band and edge floor, enforced in code because the state branch restores paper.yaml.
        self.sc["lo"] = LO
        self.sc["hi"] = HI
        self.sc["min_edge"] = MIN_EDGE
        self._monitor_blocked = False

    def max_open_exposure_dollars(self) -> float:
        return round(self.equity() * v5.MAX_OPEN_FRAC_V5, 4)

    def _required_edge(self, bucket: str, edge_source: str | None) -> float:
        req = float(self.sc.get("min_edge", MIN_EDGE))
        if edge_source == "sportsbook_alt":
            req += float(self.sc.get("alt_line_edge_buffer", 0.005))
        return req

    def manage_exits(self) -> dict:
        """Hold winners to settlement. Salvage when bid <= 18c (>= 2c) for 10 min and >= 60 min after start."""
        from paper.engine import ts, now_utc
        out = {"tp_exits": 0, "trail_exits": 0, "salvage_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        thr = float(self.sc.get("salvage_bid", SALVAGE_BID))
        persist = float(self.sc.get("salvage_persist_minutes", SALVAGE_PERSIST_S / 60.0)) * 60.0
        after = float(self.sc.get("salvage_min_after_start_minutes", SALVAGE_MIN_AFTER_START_MIN))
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
            ready = v5.update_persistence(p, bid, thr, now_ts, persist)
            if not ready:
                continue
            start = ts(p.get("game_start_utc"))
            if start and (now_utc() - start).total_seconds() / 60.0 < after:
                continue
            self.sell_position(tk, p, m, bid, "salvage_18c_persist10m", is_taker=True)
            out["salvage_exits"] += 1
        return out

    def _resize_new_orders(self, before: set[str], c: dict) -> None:
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        for oid in list(self.state["open_orders"].keys()):
            if oid in before:
                continue
            o = self.state["open_orders"][oid]
            L = float(o["limit_price"])
            fee_per = kalshi_fee(L, 10, maker_rate, 1.0, "centicent") / 10.0
            fair = float(o.get("estimate") or 0.0)
            gk = o.get("group_key") or game_key(o["ticker"])
            # exposure excluding this order itself
            saved = o.get("cost_est")
            o["cost_est"] = 0.0
            dollars, frac, det = v5.v5_stake(self, fair, L + fee_per, gk)
            o["cost_est"] = saved
            n = int(dollars // (L + fee_per))
            while n > 0 and L * n + kalshi_fee(L, n, maker_rate, 1.0, "centicent") > dollars + 1e-6:
                n -= 1
            if n < 1:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "order_id": oid, "ticker": o["ticker"],
                                              "reason": "v5_size_below_one_contract", "sizing": det})
                c["placed"] = max(0, c.get("placed", 0) - 1)
                continue
            fee = round(kalshi_fee(L, n, maker_rate, 1.0, "centicent"), 4)
            o["contracts"] = n
            o["cost_est"] = round(L * n + fee, 4)
            o["tier_pct"] = frac
            o["sizing"] = det
            self._append("orders.jsonl", {"event": "RESIZE_V5", "order_id": oid, "ticker": o["ticker"],
                                          "contracts": n, "cost_est": o["cost_est"], "tier_pct": frac, "sizing": det})

    def scan(self) -> dict:
        if self._monitor_blocked:
            return {"scanned": 0, "placed": 0, "monitor_blocked": 1}
        before = set(self.state["open_orders"].keys())
        c = super().scan()
        self._resize_new_orders(before, c)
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
        out["settled_clv"] = v5.settled_clv_stats(self.root)
        out["band_report"] = v5.band_report(self.root, v5.SPORTS_BANDS)
        return out


if __name__ == "__main__":
    sys.exit(run_cli(V5SpreadsHoldDesk, default_until=v5.DEFAULT_UNTIL_V5))
