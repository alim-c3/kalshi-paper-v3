"""Agent 3, expect: expected value after Kalshi fees and the spread.

Fee formula (Kalshi fee schedule, https://kalshi.com/docs/kalshi-fee-schedule.pdf):
    taker fee = round_up(M x 0.07   x C x P x (1 - P))
    maker fee = round_up(M x 0.0175 x C x P x (1 - P))   (only on series whose fee_type has maker fees)
P = price in dollars, C = contracts, M = the series fee_multiplier. "round up" goes to the next
centicent ($0.0001) for direct members (https://docs.kalshi.com/getting_started/fee_rounding).
Series fee_type values: quadratic, quadratic_with_maker_fees, quadratic_with_combo_maker_fees
(maker multiplier 0.5 instead of 0.25), flat (product-specific table; treated as unknown here).
"""
from __future__ import annotations

import math
from typing import Optional

from ..models import Candidate, Estimate, MarketSnapshot


def round_fee(x: float, rounding: str = "centicent") -> float:
    unit = 0.0001 if rounding == "centicent" else 0.01
    return round(math.ceil(x / unit - 1e-9) * unit, 6)


def kalshi_fee(price: float, count: float, rate: float, multiplier: float = 1.0,
               rounding: str = "centicent") -> float:
    if count <= 0 or rate <= 0:
        return 0.0
    return round_fee(multiplier * rate * count * price * (1 - price), rounding)


def fee_rate(fee_type: str, is_taker: bool, taker_rate: float = 0.07) -> float:
    if is_taker:
        return taker_rate
    if fee_type == "quadratic_with_maker_fees":
        return taker_rate * 0.25          # = 0.0175
    if fee_type == "quadratic_with_combo_maker_fees":
        return taker_rate * 0.5           # = 0.035
    return 0.0                            # resting orders on plain quadratic series pay no fee


def ev_per_contract(prob_win: float, price: float, fee_per_contract: float) -> float:
    """A contract pays $1 if our outcome happens. EV = p_win * 1 - price - fee."""
    return prob_win - price - fee_per_contract


class ExpectAgent:
    def __init__(self, cfg: dict):
        e = cfg.get("expect", {})
        self.style = e.get("order_style", "taker")
        self.rounding = e.get("fee_rounding", "centicent")
        self.taker_rate = float(e.get("taker_rate", 0.07))
        self.ref_contracts = float(e.get("reference_contracts", 10))

    def _candidate(self, s: MarketSnapshot, outcome: str, prob_win: float) -> Optional[Candidate]:
        taker = self.style == "taker"
        if outcome == "yes":
            ask, ask_size, bid = s.yes_ask, s.yes_ask_size, s.yes_bid
        else:
            ask, ask_size, bid = s.no_ask, s.no_ask_size, s.no_bid
        if taker:
            if ask is None or ask_size <= 0:
                return None
            price, avail = ask, ask_size
        else:
            if bid is None:
                return None
            price = round(bid + s.tick, 4)
            if ask is not None and price >= ask:
                price = round(ask - s.tick, 4)
            if price <= bid:
                return None
            avail = float("inf")
        if not 0 < price < 1:
            return None
        rate = fee_rate(s.fee_type, taker, self.taker_rate)
        fee_pc = kalshi_fee(price, self.ref_contracts, rate, s.fee_multiplier, self.rounding) / self.ref_contracts
        ev = ev_per_contract(prob_win, price, fee_pc)
        return Candidate(
            ticker=s.ticker, outcome=outcome, book_side="bid" if outcome == "yes" else "ask",
            price=price, order_price_yes=round(price if outcome == "yes" else 1 - price, 4),
            is_taker=taker, prob_win=prob_win, fee_per_contract=fee_pc, ev_per_contract=ev,
            edge_pct=ev / (price + fee_pc), available_size=avail)

    def evaluate(self, s: MarketSnapshot, est: Estimate) -> list[Candidate]:
        cands = [self._candidate(s, "yes", est.prob_yes), self._candidate(s, "no", 1 - est.prob_yes)]
        return sorted([c for c in cands if c], key=lambda c: c.ev_per_contract, reverse=True)

    def total_fee(self, s: MarketSnapshot, c: Candidate, contracts: int) -> float:
        return kalshi_fee(c.price, contracts, fee_rate(s.fee_type, c.is_taker, self.taker_rate),
                          s.fee_multiplier, self.rounding)
