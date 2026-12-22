from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional


@dataclass
class MarketSnapshot:
    ticker: str
    event_ticker: str
    series_ticker: str
    title: str
    category: str
    close_time: datetime
    yes_bid: Optional[float]      # best bid for YES (dollars)
    yes_bid_size: float
    no_bid: Optional[float]       # best bid for NO, in NO-price dollars
    no_bid_size: float
    volume_24h: float
    last_price: Optional[float]
    tick: float = 0.01
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    fetched_at: float = 0.0       # unix seconds when the book was pulled
    rules: str = ""

    # In a binary book a NO bid at x is a YES offer at 1-x (docs: orderbook_responses).
    @property
    def yes_ask(self) -> Optional[float]:
        return None if self.no_bid is None else round(1.0 - self.no_bid, 4)

    @property
    def yes_ask_size(self) -> float:
        return self.no_bid_size

    @property
    def no_ask(self) -> Optional[float]:
        return None if self.yes_bid is None else round(1.0 - self.yes_bid, 4)

    @property
    def no_ask_size(self) -> float:
        return self.yes_bid_size

    @property
    def spread(self) -> Optional[float]:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return round(self.yes_ask - self.yes_bid, 4)

    @property
    def mid(self) -> Optional[float]:
        if self.yes_bid is None or self.yes_ask is None:
            return None
        return (self.yes_bid + self.yes_ask) / 2.0


@dataclass
class Estimate:
    prob_yes: float
    source: str
    components: dict = field(default_factory=dict)   # name -> probability
    notes: str = ""


@dataclass
class Candidate:
    ticker: str
    outcome: str            # "yes" or "no": what we end up long
    book_side: str          # API side: "bid" (= yes) or "ask" (= no)
    price: float            # what we pay per contract for our outcome
    order_price_yes: float  # the API price field is always the YES price
    is_taker: bool
    prob_win: float
    fee_per_contract: float
    ev_per_contract: float
    edge_pct: float
    available_size: float

    @property
    def cost_per_contract(self) -> float:
        return self.price + self.fee_per_contract

    def to_dict(self) -> dict:
        return asdict(self)
