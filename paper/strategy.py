"""Calibration strategy: favourite-longshot bias, measured instead of assumed.

Idea (documented in prediction-market research, e.g. Burgi, Deng & Whelan 2025 on Kalshi): cheap
contracts tend to win less often than their price implies and expensive ones slightly more often.
Instead of assuming the size of that bias, we MEASURE it on settled Kalshi markets from a training
window: for each price bucket, how often a contract bought at the ask actually paid out.

estimate(side_ask) = side_ask + shrunk_edge(bucket)
    raw_edge    = win_rate(bucket) - mean_ask(bucket)            (training data only)
    shrunk_edge = raw_edge * n / (n + SHRINK_K)                 (small buckets pulled to zero)

A trade needs estimate - ask - taker_fee >= min_edge (the desk's expect + doubt agents do this math).
Price buckets are fixed in advance, not tuned. The same rule runs in the backtest and the live paper run.
"""
from __future__ import annotations

import json
from bisect import bisect_right
from pathlib import Path

BUCKET_EDGES = [0.05, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95]
SHRINK_K = 200.0
WINDOW_MAX_HOURS = 48.0      # only markets whose scheduled end is 2-48 hours away
WINDOW_MIN_HOURS = 2.0
MIN_OPEN_INTEREST = 1000.0   # contracts open at decision time (known in real time, no look-ahead)


def bucket_of(price: float):
    if price < BUCKET_EDGES[0] or price >= BUCKET_EDGES[-1]:
        return None
    i = bisect_right(BUCKET_EDGES, price) - 1
    return f"{BUCKET_EDGES[i]:.2f}-{BUCKET_EDGES[i + 1]:.2f}"


def fit(observations) -> dict:
    """observations: iterable of (ask_paid, won: bool). Returns the calibration table."""
    agg: dict = {}
    for ask, won in observations:
        b = bucket_of(ask)
        if b is None:
            continue
        a = agg.setdefault(b, {"n": 0, "wins": 0, "sum_ask": 0.0})
        a["n"] += 1
        a["wins"] += 1 if won else 0
        a["sum_ask"] += ask
    table = {}
    for b, a in sorted(agg.items()):
        wr = a["wins"] / a["n"]
        ma = a["sum_ask"] / a["n"]
        raw = wr - ma
        table[b] = {"n": a["n"], "wins": a["wins"], "win_rate": round(wr, 5), "mean_ask": round(ma, 5),
                    "raw_edge": round(raw, 5), "shrunk_edge": round(raw * a["n"] / (a["n"] + SHRINK_K), 5)}
    return table


class Calibration:
    def __init__(self, table: dict, meta: dict | None = None):
        self.table = table
        self.meta = meta or {}

    @classmethod
    def load(cls, path: str | Path) -> "Calibration":
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(d["table"], d.get("meta"))

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps({"meta": self.meta, "table": self.table}, indent=2), encoding="utf-8")

    def estimate(self, ask: float):
        """Probability that a contract bought at this ask pays out, or None outside the buckets."""
        b = bucket_of(ask)
        if b is None or b not in self.table:
            return None, b
        return min(0.999, max(0.001, ask + self.table[b]["shrunk_edge"])), b
