"""Agent 4, doubt: the skeptic. Returns veto reasons; an empty list means "go".

Rules: minimum edge (dollars and percent), minimum liquidity, maximum spread, too close to
expiry, price out of range, stale data, conflicting signals (estimators disagree, or both
sides look profitable, which usually means bad data), and unknown fee model.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Optional

from ..models import Candidate, Estimate, MarketSnapshot


class DoubtAgent:
    def __init__(self, cfg: dict):
        d = cfg.get("doubt", {})
        self.min_edge = float(d.get("min_edge", 0.03))
        self.min_edge_pct = float(d.get("min_edge_pct", 0.05))
        self.min_top_size = float(d.get("min_top_size", 10))
        self.max_spread = float(d.get("max_spread", 0.10))
        self.min_minutes = float(d.get("min_minutes_to_close", 120))
        self.max_age = float(d.get("max_data_age_seconds", 60))
        self.min_price = float(d.get("min_price", 0.05))
        self.max_price = float(d.get("max_price", 0.95))
        self.max_disagree = float(d.get("max_estimator_disagreement", 0.15))
        self.veto_flat_fees = bool(d.get("veto_unknown_fee_model", True))

    def review(self, c: Candidate, s: MarketSnapshot, est: Estimate,
               other: Optional[Candidate] = None, now: Optional[float] = None,
               now_dt: Optional[datetime] = None) -> list[str]:
        now = time.time() if now is None else now
        now_dt = now_dt or datetime.now(timezone.utc)
        v: list[str] = []
        if now - s.fetched_at > self.max_age:
            v.append("stale_data")
        if (s.close_time - now_dt).total_seconds() / 60.0 < self.min_minutes:
            v.append("too_close_to_expiry")
        if c.ev_per_contract < self.min_edge:
            v.append("edge_below_min")
        if c.edge_pct < self.min_edge_pct:
            v.append("edge_pct_below_min")
        if c.is_taker and c.available_size < self.min_top_size:
            v.append("thin_liquidity")
        if s.spread is None or s.spread > self.max_spread:
            v.append("wide_spread")
        if not (self.min_price <= c.price <= self.max_price):
            v.append("price_out_of_range")
        probs = [p for k, p in est.components.items() if k != "market_mid" and p is not None]
        if len(probs) >= 2 and max(probs) - min(probs) > self.max_disagree:
            v.append("conflicting_signals")
        if other is not None and other.ev_per_contract >= self.min_edge and c.ev_per_contract >= self.min_edge:
            v.append("conflicting_signals_both_sides")
        if self.veto_flat_fees and s.fee_type not in (
                "quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees"):
            v.append("unknown_fee_model")
        return v
