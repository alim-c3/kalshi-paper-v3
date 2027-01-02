"""Realistic maker-fill simulation (trade_through_v1), approved by Logan on Jan 2, 2027.

One shared rule for every live paper account:
- A resting maker buy fills only when public Kalshi trade prints AFTER placement, at or through
  our limit on our side (and with the taker on the opposite side), total at least the queue ahead
  at placement plus our full order size.
- OR the opposite best price strictly crosses our limit (side ask < our limit). ask == limit is
  NOT a cross.
- If the trade prints cannot be fetched, the order does not fill.
- All-or-nothing (the existing desks record whole orders only).
Taker fills (a strategy deliberately crossing) are untouched and stay at the ask with the taker fee.

Computer One's locked files (paper/v4_computer_one.py, paper/v4_common.py, paper/nba_model.py,
live/computer_one/paper.yaml) are not modified: its poll is replaced only through the runner-level
wrapper in paper/entry_controls.py.
"""
from __future__ import annotations

import logging
import math
from typing import Callable

from kalshi_desk.agents.expect import kalshi_fee
from paper.engine import f, iso, now_utc, ts

log = logging.getLogger("paper.realistic_fills")

FILL_MODEL = "trade_through_v1"
ACCOUNTS = ("computer_one", "favorites_big_bets", "v5_spreads_hold", "computer_three",
            "computer_two", "v5_weather_no")


def stamp_state(state: dict) -> bool:
    """Add the dated fill-model marker once. Returns True if it was added."""
    if state.get("fill_model") == FILL_MODEL:
        return False
    state["fill_model"] = FILL_MODEL
    state["fill_model_switched_utc"] = iso(now_utc())
    state["fill_model_note"] = ("Realistic maker fills from this time: fill only on trade prints after "
                                "placement at/through our limit exceeding queue ahead at placement + size, "
                                "or side ask strictly below our limit. Approved by Logan Jan 2, 2027.")
    return True


def queue_at_placement(o: dict) -> float:
    """Queue ahead when the order was placed (never the decayed running queue_ahead)."""
    for k in ("queue_init", "initial_queue_ahead"):
        if o.get(k) is not None:
            return max(0.0, f(o.get(k)))
    bd = o.get("book_depth")
    if isinstance(bd, dict) and bd.get("limit_queue_qty") is not None:
        return max(0.0, f(bd.get("limit_queue_qty")))
    return max(0.0, f(o.get("queue_ahead")))


def fetch_trades(api, o: dict) -> list[dict]:
    """Public GET /markets/trades for this ticker since placement. Raises on any failure."""
    placed = ts(o.get("placed_utc"))
    if not placed:
        raise RuntimeError("order has no placement time")
    out, cursor = [], None
    for _ in range(20):
        params = {"ticker": o["ticker"], "limit": 1000, "min_ts": int(math.floor(placed.timestamp()))}
        if cursor:
            params["cursor"] = cursor
        d = api.get("/markets/trades", params)[0]
        if not isinstance(d, dict) or "trades" not in d:
            raise RuntimeError("unexpected trades response")
        out.extend(d.get("trades") or [])
        cursor = d.get("cursor")
        if not cursor:
            return out
    raise RuntimeError("too many trade pages")


def trade_through_volume(o: dict, trades: list[dict], now) -> float:
    placed = ts(o.get("placed_utc"))
    side = o.get("side") or "yes"
    limit = float(o["limit_price"])
    seen: set = set()
    total = 0.0
    for t in trades:
        tid = t.get("trade_id")
        if tid:
            if tid in seen:
                continue
            seen.add(tid)
        created = ts(t.get("created_time"))
        if not created or not placed or created <= placed or created > now:
            continue
        if t.get("ticker") and t.get("ticker") != o["ticker"]:
            continue
        raw = t.get(side + "_price_dollars")
        if raw is None and t.get("yes_price_dollars") is not None:
            y = float(t["yes_price_dollars"])
            raw = y if side == "yes" else 1.0 - y
        if raw is None:
            continue
        qty = f(t.get("count_fp") if t.get("count_fp") is not None else t.get("count"))
        if qty <= 0 or float(raw) > limit + 1e-9:
            continue
        taker = t.get("taker_side")
        if taker and taker == side:
            continue  # a resting buy on this side is filled by a taker selling this side
        total += qty
    return total


def realistic_fill(desk, o: dict, ask: float, now) -> tuple[bool, str, dict]:
    """Shared fill decision. Returns (filled, reason, evidence)."""
    limit = float(o["limit_price"])
    q0 = queue_at_placement(o)
    need = q0 + int(o["contracts"])
    ev = {"fill_model": FILL_MODEL, "queue_at_placement": round(q0, 4), "needed_volume": round(need, 4)}
    try:
        trades = fetch_trades(desk.api, o)
    except Exception as exc:  # noqa: BLE001
        log.warning("[%s] trade prints unavailable for %s; no fill: %s", getattr(desk, "name", "?"),
                    o.get("ticker"), exc)
        ev["trade_data"] = "unavailable"
        return False, "trade_data_unavailable", ev
    vol = trade_through_volume(o, trades, now)
    ev["trade_through_volume"] = round(vol, 4)
    if vol + 1e-9 >= need:
        return True, "trade_through_queue", ev
    if ask > 0 and ask < limit - 1e-9:
        return True, "ask_strictly_crossed", ev
    return False, "", ev


# ---------------------------------------------------------------- V4 poll
def poll_maker_orders_v4_realistic(
    self,
    *,
    fair_fn: Callable[[dict, str, dict], float | None],
    cancel_check_fn: Callable[[dict, dict, float | None], str | None],
    maker_rate: float = 0.0175,
    max_order_age_hours: float = 0.75,
    cancel_adverse_bid_drift: float = 0.03,
    cancel_fair_prob_drop: float = 0.03,
) -> dict:
    """Poll resting maker orders with real orderbook_fp FIFO fill simulation and cancel-before-fill."""
    out = {"fills": 0, "cancels": 0}
    oids = list(self.state["open_orders"].keys())
    if not oids:
        return out
    tickers = [self.state["open_orders"][oid]["ticker"] for oid in oids]
    fetched = self.api.get_markets_many(tickers)
    t = now_utc()

    for oid in oids:
        o = self.state["open_orders"].get(oid)
        if not o:
            continue
        tk = o["ticker"]
        item = fetched.get(tk)
        if not item:
            continue
        m = item["market"]
        status = m.get("status")
        if status not in ("active", "open"):
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": f"status_{status}"})
            out["cancels"] += 1
            continue

        placed = ts(o.get("placed_utc"))
        age_h = (t - placed).total_seconds() / 3600.0 if placed else 0.0
        if age_h >= max_order_age_hours:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": "max_age"})
            out["cancels"] += 1
            continue

        side = o["side"]
        lim = f(o["limit_price"])
        bid, ask = self.side_bid_ask(m, side)
        cur_fair = fair_fn(m, side, o)

        # Strategy-specific cancel check (e.g. pre-tipoff cutoff, METAR passed, peak guard)
        custom_cancel = cancel_check_fn(o, m, cur_fair)
        if custom_cancel:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": custom_cancel})
            out["cancels"] += 1
            continue

        # Cancel-before-fill on adverse fair drop or adverse bid collapse
        orig_fair = o.get("estimate")
        if cur_fair is not None and orig_fair is not None and (float(orig_fair) - float(cur_fair)) >= cancel_fair_prob_drop - 1e-9:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": "fair_prob_drop",
                                          "orig_fair": orig_fair, "cur_fair": cur_fair})
            out["cancels"] += 1
            continue

        if bid > 0 and (lim - bid) >= cancel_adverse_bid_drift - 1e-9:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": "adverse_bid_drift",
                                          "limit": lim, "bid": bid})
            out["cancels"] += 1
            continue

        # Realistic fills (trade_through_v1): only the fill decision differs from the locked original.
        vol = f(m.get("volume_fp"), f(m.get("volume"), 0.0))
        o["last_volume"] = vol
        o["last_bid"] = round(bid, 4)

        filled, fill_reason, ev = realistic_fill(self, o, ask, t)
        o["fill_check"] = ev

        if not filled:
            continue

        # Final cash / exposure guard before recording fill
        n = int(o["contracts"])
        fee_mult = f(m.get("fee_multiplier"), 1.0)
        fee = round(kalshi_fee(lim, n, maker_rate, fee_mult, "centicent"), 4)
        cost = round(lim * n + fee, 4)
        if cost > f(self.state["cash"]) + 1e-6 or tk in self.state["positions"]:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": tk, "reason": "cash_or_dup_at_fill"})
            out["cancels"] += 1
            continue

        del self.state["open_orders"][oid]
        meta = {
            k: v for k, v in o.items()
            if k not in ("order_id", "ticker", "event_ticker", "title", "url", "side",
                         "limit_price", "contracts", "fee_est", "cost_est", "placed_utc",
                         "queue_ahead", "queue_init", "last_volume", "last_bid")
        }
        meta["fill_reason"] = fill_reason
        meta["queue_init"] = o.get("queue_init")
        self.record_buy(
            m=m,
            side=side,
            price=lim,
            contracts=n,
            fee=fee,
            meta=meta,
            extra_proof={"order_id": oid, "fill_reason": fill_reason, "queue_init": o.get("queue_init")},
        )
        self._append("orders.jsonl", {"event": "FILL", "utc": iso(t), "order_id": oid,
                                      "ticker": tk, "side": side, "price": lim, "contracts": n,
                                      "fill_reason": fill_reason, "book_depth": o.get("book_depth"),
                                  **ev})
        out["fills"] += 1

    return out

# ---------------------------------------------------------------- favorites
def process_orders_favorites_realistic(self) -> tuple[int, int]:
    fills = cancels = 0
    cancel_before = float(self.sc.get("cancel_before_start_minutes", 5.0))
    maker_rate = float(self.sc.get("maker_rate", 0.0175))
    now = now_utc()
    if not self.state["open_orders"]:
        return 0, 0
    fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
    for oid, o in list(self.state["open_orders"].items()):
        tk = o["ticker"]
        item = fetched.get(tk)
        if not item:
            continue
        mk = item["market"]
        if mk.get("status") not in ("active", "open"):
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "market_not_open"})
            cancels += 1
            continue
        start = ts(o.get("game_start_utc"))
        if start and (start - now).total_seconds() / 60.0 < cancel_before:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "cancel_before_start"})
            cancels += 1
            continue
        try:
            sb_eval = self.sb.evaluate_market(mk)
        except Exception:  # noqa: BLE001
            sb_eval = None
        if sb_eval and float(sb_eval["fair_yes"]) < float(o["estimate"]) - 0.025:
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "consensus_dropped"})
            cancels += 1
            continue

        # Realistic fills (trade_through_v1): only the fill decision differs.
        yb, ya = self.side_bid_ask(mk, "yes")
        L = float(o["limit_price"])
        vol_now = f(mk.get("volume_fp") or mk.get("volume"))
        o["last_volume"] = vol_now
        filled, why, ev = realistic_fill(self, o, ya, now)
        o["fill_check"] = ev
        if filled:
            n = int(o["contracts"])
            fee_mult = f(mk.get("fee_multiplier"), 1.0)
            fee = round(kalshi_fee(L, n, maker_rate, fee_mult, "centicent"), 4)
            del self.state["open_orders"][oid]
            self.record_buy(
                m=mk,
                side="yes",
                price=L,
                contracts=n,
                fee=fee,
                meta={
                    "group_key": o["group_key"],
                    "tier_pct": o["tier_pct"],
                    "estimate": o["estimate"],
                    "entry_edge": o["entry_edge"],
                    "book_count": o.get("book_count"),
                    "book_disagreement": o.get("book_disagreement"),
                    "game_start_utc": o.get("game_start_utc"),
                    "fill_trigger": why,
                **ev,
                    "book_depth": o.get("book_depth"),
                },
                extra_proof={"order": o},
            )
            self._append("orders.jsonl", {"event": "FILL", "utc": iso(now), "order_id": oid, "ticker": tk,
                                      "side": "yes", "limit_price": L, "contracts": n,
                                      "fill_trigger": why, **ev})
            self.state.setdefault("traded_games", []).append(o["group_key"])
            self.state["traded_games"] = self.state["traded_games"][-200:]
            fills += 1
    return fills, cancels


# ---------------------------------------------------------------- revised
def process_orders_revised_realistic(self) -> tuple[int, int]:
    """Queue-aware FIFO maker fills; cancel before tipoff or if maker edge turns negative."""
    fills = cancels = 0
    cancel_before = float(self.sc.get("cancel_before_start_minutes", 5.0))
    maker_rate = float(self.sc.get("maker_rate", 0.0175))
    now = now_utc()
    if not self.state["open_orders"]:
        return 0, 0

    def _cancel(oid: str, o: dict, reason: str) -> None:
        del self.state["open_orders"][oid]
        self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid,
                                     "ticker": o["ticker"], "reason": reason})

    fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
    for oid, o in list(self.state["open_orders"].items()):
        tk = o["ticker"]
        item = fetched.get(tk)
        if not item:
            continue
        mk = item["market"]
        if mk.get("status") not in ("active", "open"):
            _cancel(oid, o, "market_not_open")
            cancels += 1
            continue
        start = ts(o.get("game_start_utc"))
        if start and (start - now).total_seconds() / 60.0 < cancel_before:
            _cancel(oid, o, "cancel_before_start")
            cancels += 1
            continue
        side = o["side"]
        L = float(o["limit_price"])
        fee_mult = f(mk.get("fee_multiplier"), 1.0)
        sb_eval, src = self._fair_for(mk, tk.split("-")[0].upper())
        if sb_eval:
            fair_yes = float(sb_eval["fair_yes"])
            fair_side = fair_yes if side == "yes" else (1.0 - fair_yes)
            fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
            cur_edge = round(fair_side - (L + fee_per), 4)
            o["current_edge"] = cur_edge
            if cur_edge < 0.0 or sb_eval.get("disagreement_veto"):
                _cancel(oid, o, "edge_negative" if cur_edge < 0.0 else "book_disagreement")
                cancels += 1
                continue

        bid, ask = self.side_bid_ask(mk, side)
        vol_now = f(mk.get("volume_fp") or mk.get("volume"))
        o["last_volume"] = vol_now
        filled, why, ev = realistic_fill(self, o, ask, now)
        o["fill_check"] = ev
        if filled:
            n = int(o["contracts"])
            fee = round(kalshi_fee(L, n, maker_rate, fee_mult, "centicent"), 4)
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "FILL", "utc": iso(now), "order_id": oid, "ticker": tk,
                                         "side": side, "limit_price": L, "contracts": n,
                                     "fill_trigger": why, **ev})
            self.record_buy(
                m=mk,
                side=side,
                price=L,
                contracts=n,
                fee=fee,
                meta={
                    "group_key": o["group_key"],
                    "bucket": o.get("bucket"),
                    "tier_pct": o["tier_pct"],
                    "estimate": o["estimate"],
                    "entry_edge": o["entry_edge"],
                    "edge_source": o.get("edge_source"),
                    "book_count": o.get("book_count"),
                    "book_disagreement": o.get("book_disagreement"),
                    "hrs_to_end": o.get("hrs_to_end"),
                    "game_start_utc": o.get("game_start_utc"),
                    "maker": True,
                    "fill_trigger": why,
                **ev,
                    "book_depth": o.get("book_depth"),
                },
                extra_proof={"order": o},
            )
            self.state.setdefault("traded_games", []).append(o["group_key"])
            self.state["traded_games"] = self.state["traded_games"][-200:]
            fills += 1
    return fills, cancels

