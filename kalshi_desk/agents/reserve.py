"""Agent 5, reserve: bankroll and position sizing with capped fractional Kelly.

For a contract that costs c (price + fee) and pays $1 with probability q,
full Kelly is f* = (q - c) / (1 - c). We bet kelly_fraction * f*, capped by
max_kelly_bankroll_fraction, max_dollars_per_trade, remaining exposure room and the
size actually available at our price.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from ..models import Candidate


def kelly_fraction(q: float, cost: float) -> float:
    if cost <= 0 or cost >= 1 or q <= cost:
        return 0.0
    return (q - cost) / (1 - cost)


@dataclass
class Sizing:
    contracts: int
    dollars: float
    full_kelly: float
    used_fraction: float
    reason: str = ""


class ReserveAgent:
    def __init__(self, cfg: dict):
        r = cfg.get("reserve", {})
        self.frac = float(r.get("kelly_fraction", 0.25))
        self.max_bankroll_frac = float(r.get("max_kelly_bankroll_fraction", 0.05))
        self.max_per_trade = float(cfg.get("risk", {}).get("max_dollars_per_trade", 5))

    def size(self, c: Candidate, bankroll: float, exposure_room: float) -> Sizing:
        cost = c.cost_per_contract
        fk = kelly_fraction(c.prob_win, cost)
        used = min(self.frac * fk, self.max_bankroll_frac)
        stake = min(max(bankroll, 0) * used, self.max_per_trade, max(exposure_room, 0))
        if fk <= 0:
            return Sizing(0, 0.0, fk, used, "no_kelly_edge")
        contracts = int(math.floor(stake / cost + 1e-9)) if cost > 0 else 0
        if c.is_taker and c.available_size != float("inf"):
            contracts = min(contracts, int(c.available_size))
        if contracts <= 0:
            return Sizing(0, 0.0, fk, used, "stake_below_one_contract")
        return Sizing(contracts, round(contracts * cost, 4), fk, used)
