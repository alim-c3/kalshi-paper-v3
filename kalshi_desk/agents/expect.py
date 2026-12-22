"""Self-contained Kalshi fee helpers (vendored for standalone GitHub Actions runs)."""
from __future__ import annotations

import math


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
        return taker_rate * 0.25
    if fee_type == "quadratic_with_combo_maker_fees":
        return taker_rate * 0.5
    return 0.0


def ev_per_contract(prob_win: float, price: float, fee_per_contract: float) -> float:
    return prob_win - price - fee_per_contract
