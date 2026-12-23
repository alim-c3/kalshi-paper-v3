"""Shared V4 paper-trading primitives for Computer One & Computer Two.

Additive-only module built on top of V3Desk:
- Active microstructure veto on real Kalshi `orderbook_fp` depth (imbalance + thin depth)
- Fractional Kelly sizer with uncertainty/sigma scaling and clamps
- Shared risk caps: 3% per-group cap, optional sleeve cap (e.g. 15% underdog),
  30% max open exposure, 10% drawdown throttle to 1%
- No artificial max_trades_per_day
- Passive maker preference with real orderbook_fp FIFO queue simulation
- Default hold-to-settlement (no fixed +Xc take-profit)

Paper only: reads public data, never places real orders, no keys or money.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime
from pathlib import Path
from typing import Callable

from kalshi_desk.agents.expect import kalshi_fee
from paper.engine import f, iso, market_url, now_utc, ts
from paper.v3_common import (
    V3Desk,
    maker_limit,
    queue_ahead_from_orderbook,
    summarize_orderbook,
)

log = logging.getLogger("paper.v4")

DEFAULT_UNTIL_V4 = "2026-12-31T23:59:00-05:00"


def evaluate_microstructure(
    ob: dict | None,
    side: str,
    limit_price: float,
    order_qty: int,
    *,
    min_imbalance: float = -0.35,
    min_within2c_contracts: float = 25.0,
    within2c_order_mult: float = 2.0,
) -> tuple[bool, str, dict]:
    """Active microstructure filter using real Kalshi `orderbook_fp` depth.

    Vetoes entry if:
    1. Orderbook is empty / unseen.
    2. Top-3 imbalance on our side < min_imbalance (default -0.35).
    3. Resting size within 2c on our side < max(min_within2c_contracts, within2c_order_mult * order_qty).
       When our order is passive on `side`, thin same-side resting depth means poor support/exit
       liquidity and high adverse-selection risk.

    Returns (allowed, reason, book_depth_dict).
    """
    bd = summarize_orderbook(ob or {}, side, limit_price)
    if not bd.get("book_seen"):
        return False, "micro_no_book", bd

    imb = bd.get("imbalance_top3")
    if imb is not None and float(imb) < float(min_imbalance) - 1e-9:
        return (
            False,
            f"micro_imbalance({imb:.3f}<{min_imbalance:.2f})",
            bd,
        )

    req_depth = max(float(min_within2c_contracts), float(within2c_order_mult) * max(1, int(order_qty)))
    side_2c = float(bd.get("side_within2c_qty") or 0.0)
    if side_2c < req_depth - 1e-9:
        return (
            False,
            f"micro_thin_depth(side_2c={side_2c:.1f}<req={req_depth:.1f})",
            bd,
        )

    return True, "ok", bd


def fractional_kelly_frac(
    fair_q: float,
    limit_p: float,
    *,
    kelly_mult: float = 0.35,
    min_frac: float = 0.005,
    max_frac: float = 0.025,
    maker_rate: float = 0.0175,
    fee_mult: float = 1.0,
    sigma_penalty: float = 1.0,
) -> tuple[float, float, float]:
    """Compute fractional Kelly equity fraction for a binary Kalshi contract.

    Args:
        fair_q: Model probability of our chosen side winning in (0, 1).
        limit_p: Passive maker limit price on our chosen side in (0.01, 0.99).
        kelly_mult: Fraction of full Kelly (e.g. 0.25-0.50).
        min_frac / max_frac: Clamps on equity fraction when positive EV.
        maker_rate / fee_mult: Kalshi maker fee parameters.
        sigma_penalty: Optional uncertainty multiplier in (0, 1] (e.g. weather sigma scaling).

    Returns:
        (clamped_frac, full_kelly_f, net_edge_per_contract)
    """
    p = float(limit_p)
    q = float(fair_q)
    if p <= 0.0 or p >= 0.995 or q <= 0.0 or q >= 1.0:
        return 0.0, 0.0, 0.0
    fee_1 = kalshi_fee(p, 1, maker_rate, fee_mult, "centicent")
    p_eff = p + fee_1
    net_edge = q - p_eff
    if net_edge <= 0.0 or p_eff >= 0.999:
        return 0.0, 0.0, round(net_edge, 6)
    f_star = net_edge / (1.0 - p_eff)
    f_scaled = f_star * float(kelly_mult) * max(0.1, min(1.0, float(sigma_penalty)))
    clamped = max(float(min_frac), min(float(max_frac), f_scaled))
    return round(clamped, 6), round(f_star, 6), round(net_edge, 6)


class V4Desk(V3Desk):
    """Base V4 desk with fractional Kelly sizing, sleeve caps, active microstructure veto,
    FIFO maker order management, and no max_trades_per_day."""

    name = "v4_base"
    prefix = "V4"

    def sleeve_exposure(self, sleeve: str) -> float:
        tot = 0.0
        for p in self.state["positions"].values():
            if p.get("sleeve") == sleeve:
                tot += f(p.get("cost"))
        for o in self.state["open_orders"].values():
            if o.get("sleeve") == sleeve:
                tot += f(o.get("cost_est"))
        return round(tot, 4)

    def allowed_dollars_v4(
        self,
        kelly_frac: float,
        group_key: str,
        *,
        min_frac: float = 0.005,
        max_frac: float = 0.025,
        sleeve: str | None = None,
        sleeve_max_frac: float | None = None,
    ) -> tuple[float, float]:
        """Apply fractional Kelly clamp, 10% DD throttle (to 1%), 3% per-group cap,
        optional sleeve cap (e.g. 15% underdog), 30% open exposure cap, and cash."""
        eq = self.equity()
        eff_frac = min(float(max_frac), max(float(min_frac), float(kelly_frac)))
        if self.is_dd_throttled():
            eff_frac = min(eff_frac, 0.01)

        group_cap = round(eq * float(self.risk.get("max_group_frac", 0.03)), 4)
        rem_group = max(0.0, group_cap - self.group_exposure(group_key))
        rem_open = max(0.0, self.max_open_exposure_dollars() - self.open_exposure())
        rem_cash = max(0.0, f(self.state["cash"]))

        caps = [round(eq * eff_frac, 4), rem_group, rem_open, rem_cash]
        if sleeve and sleeve_max_frac is not None:
            sleeve_cap = round(eq * float(sleeve_max_frac), 4)
            rem_sleeve = max(0.0, sleeve_cap - self.sleeve_exposure(sleeve))
            caps.append(rem_sleeve)

        allowed = round(min(caps), 4)
        return allowed, round(eff_frac, 6)

    def compute_contracts(self, dollars: float, limit_price: float, maker_rate: float = 0.0175, fee_mult: float = 1.0) -> tuple[int, float]:
        """Largest integer contract count whose (price * n + maker_fee) <= dollars."""
        if dollars <= 0 or limit_price <= 0:
            return 0, 0.0
        n = int(dollars // limit_price)
        while n > 0:
            fee = round(kalshi_fee(limit_price, n, maker_rate, fee_mult, "centicent"), 4)
            if limit_price * n + fee <= dollars + 1e-6:
                return n, fee
            n -= 1
        return 0, 0.0

    def place_maker_order_v4(
        self,
        m: dict,
        side: str,
        limit_price: float,
        contracts: int,
        fee_est: float,
        ob: dict,
        book_depth: dict,
        meta: dict,
    ) -> dict:
        """Record a resting passive maker order with real orderbook_fp FIFO queue_ahead."""
        t = now_utc()
        tk = m["ticker"]
        oid = f"{self.prefix}O-{int(t.timestamp() * 1000)}-{tk[-10:]}"
        qa = queue_ahead_from_orderbook(ob, side, limit_price)
        vol = f(m.get("volume_fp"), f(m.get("volume"), 0.0))
        cost_est = round(limit_price * contracts + fee_est, 4)
        order = {
            "order_id": oid,
            "ticker": tk,
            "event_ticker": m.get("event_ticker"),
            "title": m.get("title", ""),
            "url": market_url(m),
            "side": side,
            "limit_price": round(limit_price, 4),
            "contracts": int(contracts),
            "fee_est": round(fee_est, 4),
            "cost_est": cost_est,
            "placed_utc": iso(t),
            "queue_ahead": qa,
            "queue_init": qa,
            "last_volume": vol,
            "last_bid": round(self.side_bid_ask(m, side)[0], 4),
            "book_depth": book_depth,
            **meta,
        }
        self.state["open_orders"][oid] = order
        self._append("orders.jsonl", {"event": "PLACE", "utc": iso(t), **order})
        log.info(
            "[%s] PLACE %s %s n=%d @ %.2f q_ahead=%.1f edge=%+.3f kelly=%.2f%% sleeve=%s",
            self.name, tk, side.upper(), contracts, limit_price, qa,
            float(meta.get("entry_edge") or 0), float(meta.get("tier_pct") or 0) * 100,
            meta.get("sleeve", "main"),
        )
        return order

    def poll_maker_orders_v4(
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

            # FIFO queue progression
            vol = f(m.get("volume_fp"), f(m.get("volume"), 0.0))
            dvol = max(0.0, vol - f(o.get("last_volume"), vol))
            o["last_volume"] = vol
            o["last_bid"] = round(bid, 4)

            filled = False
            fill_reason = ""
            if ask > 0 and ask <= lim + 1e-9:
                filled = True
                fill_reason = "ask_crossed_limit"
            else:
                # Trade-through FIFO: volume traded while market is near our limit reduces queue_ahead
                if dvol > 0 and (bid <= lim + 0.01 + 1e-9):
                    o["queue_ahead"] = round(max(0.0, f(o.get("queue_ahead")) - dvol), 2)
                if f(o.get("queue_ahead")) <= 0.0 and dvol >= int(o["contracts"]):
                    filled = True
                    fill_reason = "fifo_queue_cleared"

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
                                          "fill_reason": fill_reason, "book_depth": o.get("book_depth")})
            out["fills"] += 1

        return out
