"""Consensus strategy engine: major sports only, 3+ sportsbook de-vigged consensus,
verified X news check, maker limit-order simulation, and variable conviction sizing (0.5%..3.0% max).

Integrated into PaperDesk when paper.yaml has strategy: consensus.
"""
from __future__ import annotations

import logging
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from kalshi_desk.agents.expect import kalshi_fee
from paper.families import game_key
from paper.sportsbooks import SERIES_MAP, SportsbookConsensus
from paper.x_news import load_x_check

ET = ZoneInfo("America/New_York")
log = logging.getLogger("paper.consensus")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def ts(x: str | None) -> datetime | None:
    return datetime.fromisoformat(x.replace("Z", "+00:00")) if x else None


def f(x, d: float = 0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def market_url(m: dict) -> str:
    series = (m.get("event_ticker") or m["ticker"]).split("-")[0].lower()
    return f"https://kalshi.com/markets/{series}/{(m.get('event_ticker') or '').lower()}"


def compute_conviction_sizing(
    p_fair: float,
    limit_price: float,
    maker_fee_per_c: float,
    book_count: int,
    book_disagreement: float,
    x_status: str,
    cfg: dict,
) -> dict:
    """Variable conviction-based sizing using quarter-Kelly scaled by book agreement & X status.
    Clamped to [min_stake_frac, max_stake_frac] (default 0.5% to 3.0% of equity)."""
    c = limit_price + maker_fee_per_c
    ev = p_fair - c
    if ev <= 0 or c >= 0.99 or c <= 0.01:
        return {"stake_frac": 0.0, "tier": "none", "ev": round(ev, 4), "full_kelly": 0.0}

    full_kelly = ev / (1.0 - c)
    if x_status == "veto":
        return {"stake_frac": 0.0, "tier": "vetoed", "ev": round(ev, 4), "full_kelly": round(full_kelly, 4)}

    sizing_mode = str(cfg.get("sizing_mode", "kelly")).lower()
    if sizing_mode == "flat":
        flat_f = float(cfg.get("flat_stake_frac", 0.02))
        return {
            "stake_frac": round(flat_f, 4),
            "sizing_mode": "flat",
            "raw_frac": round(flat_f, 4),
            "full_kelly": round(full_kelly, 4),
            "x_status": x_status,
            "ev": round(ev, 4),
            "tier": "flat",
        }

    k_frac = float(cfg.get("kelly_fraction", 0.25))

    # Sportsbook agreement multiplier
    if book_count >= 5 and book_disagreement <= 0.02:
        book_mult, book_note = 1.15, f"tight_{book_count}books"
    elif book_count >= 4 and book_disagreement <= 0.03:
        book_mult, book_note = 1.00, f"solid_{book_count}books"
    else:
        book_mult, book_note = 0.70, f"modest_{book_count}books"

    # Verified X news multiplier
    if x_status == "clear":
        x_mult = 1.10
    elif x_status == "caution":
        x_mult = 0.65
    elif x_status == "veto":
        return {"stake_frac": 0.0, "tier": "vetoed", "ev": round(ev, 4), "full_kelly": round(full_kelly, 4)}
    else:
        x_mult = 0.85   # unchecked or expired: slight discount

    min_f = float(cfg.get("min_stake_frac", 0.005))
    max_f = float(cfg.get("max_stake_frac", 0.03))
    raw_f = k_frac * full_kelly * book_mult * x_mult
    clamped = max(min_f, min(max_f, raw_f))

    if clamped >= max_f * 0.85:
        tier = "high"
    elif clamped >= 0.0125:
        tier = "medium"
    else:
        tier = "modest"

    return {
        "stake_frac": round(clamped, 4),
        "raw_frac": round(raw_f, 4),
        "full_kelly": round(full_kelly, 4),
        "kelly_fraction": k_frac,
        "book_mult": book_mult,
        "book_note": book_note,
        "x_mult": x_mult,
        "x_status": x_status,
        "ev": round(ev, 4),
        "tier": tier,
    }


def list_major_sport_markets(desk) -> list[dict]:
    """Query ONLY configured major-sports Kalshi series (zero esports, zero minor tennis)."""
    ccfg = desk.cfg.get("consensus", {})
    allowed_series = ccfg.get("series") or list(SERIES_MAP.keys())
    if "max_hours_to_start" in ccfg:
        # Coarse pre-filter on expected_expiration_time (start_time + ~2.5..5h); exact start_time enforced in consider_consensus.
        min_hrs = float(ccfg.get("min_hours_to_end", 0.5))
        max_hrs = float(ccfg.get("max_hours_to_end", float(ccfg["max_hours_to_start"]) + 6.0))
    else:
        min_hrs = float(ccfg.get("min_hours_to_start", 0.5))
        max_hrs = float(ccfg.get("max_hours_to_end", 36.0))
    min_oi = float(ccfg.get("min_open_interest", 500))
    now = time.time()
    keep = []
    for ser in allowed_series:
        try:
            d = desk.api.get("/markets", {"status": "open", "series_ticker": ser, "limit": 100})[0]
        except Exception as exc:  # noqa: BLE001
            log.warning("series %s fetch failed: %s", ser, exc)
            continue
        series_markets = list(d.get("markets") or [])
        if ccfg.get("paginate_series"):
            # opt-in (blend): spread series list 400-500 open markets, so follow the cursor past the first page
            cur, pages = d.get("cursor"), 1
            while cur and pages < 20:
                try:
                    d = desk.api.get("/markets", {"status": "open", "series_ticker": ser, "limit": 100, "cursor": cur})[0]
                except Exception as exc:  # noqa: BLE001
                    log.warning("series %s page fetch failed: %s", ser, exc)
                    break
                series_markets += d.get("markets") or []
                cur, pages = d.get("cursor"), pages + 1
        for m in series_markets:
            if (m.get("market_type") or "binary") != "binary":
                continue
            if f(m.get("open_interest_fp")) < min_oi:
                continue
            end = ts(m.get("expected_expiration_time")) or ts(m.get("close_time"))
            if not end:
                continue
            hrs = (end.timestamp() - now) / 3600.0
            if not (min_hrs <= hrs <= max_hrs):
                continue
            m["_hours_to_end"] = round(hrs, 2)
            keep.append(m)
    keep.sort(key=lambda m: m["_hours_to_end"])
    return keep


def _queue_ahead_at_limit(levels: list, limit_price: float) -> float:
    """Return total resting bid size at or above limit_price on our side of the book."""
    return round(sum(f(lv[1]) for lv in (levels or []) if f(lv[0]) >= limit_price - 5e-4), 2)


def process_open_orders(desk, sb: SportsbookConsensus, x_cache_path: Path) -> tuple[list[dict], list[dict]]:
    """Check resting simulated maker limit orders for fills or cancellations."""
    st = desk.state
    orders = st.setdefault("open_orders", {})
    if not orders:
        return [], []
    ccfg = desk.cfg.get("consensus", {})
    maker_rate = float(ccfg.get("maker_rate", 0.0175))
    cancel_before_mins = float(ccfg.get("cancel_before_start_minutes", 15))
    max_age_hrs = float(ccfg.get("max_order_age_hours", 6.0))
    min_keep_edge = float(ccfg.get("min_keep_edge", 0.01))
    fills_out, cancels_out = [], []

    for oid, o in list(orders.items()):
        tk = o["ticker"]
        t = now_utc()
        try:
            mk_resp, _, url_m = desk.api.get(f"/markets/{tk}")
            ob_resp, _, url_ob = desk.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
        except Exception as exc:  # noqa: BLE001
            log.warning("order check failed %s: %s", tk, exc)
            continue
        mk = mk_resp["market"]
        ob = ob_resp.get("orderbook_fp", {})
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb = f(yes_lv[-1][0]) if yes_lv else 0.0
        nb = f(no_lv[-1][0]) if no_lv else 0.0
        ya = round(1.0 - nb, 4) if nb > 0 else 1.0
        na = round(1.0 - yb, 4) if yb > 0 else 1.0
        side = o["side"]
        side_lv = yes_lv if side == "yes" else no_lv
        live_ask = ya if side == "yes" else na
        live_last_yes = f(mk.get("last_price_dollars"))
        live_last = live_last_yes if side == "yes" else (round(1.0 - live_last_yes, 4) if live_last_yes > 0 else 1.0)
        live_vol = f(mk.get("volume_fp") or mk.get("volume"))
        limit_px = float(o["limit_price"])

        # Initialize FIFO queue tracking gracefully for any already-open orders
        if "queue_ahead" not in o or o["queue_ahead"] is None:
            o["queue_ahead"] = _queue_ahead_at_limit(side_lv, limit_px)
            o.setdefault("initial_queue_ahead", o["queue_ahead"])
        if "last_volume" not in o or o["last_volume"] is None:
            o["last_volume"] = float(o.get("placed_volume", live_vol))

        series_ticker = tk.split("-")[0]
        series = desk._series(series_ticker)
        fee_mult = f(series.get("fee_multiplier"), 1.0)

        # 1) ALWAYS run cancel checks (including min_keep_edge) BEFORE fill checks
        cancel_reason = None
        cons_now = None
        xchk = load_x_check(x_cache_path, o["game_key"], o.get("an_game_id"))
        gstart = ts(o.get("game_start_utc"))
        if mk.get("status") not in ("active", "open"):
            cancel_reason = f"market_status_{mk.get('status')}"
        elif gstart and (gstart.timestamp() - t.timestamp()) < cancel_before_mins * 60:
            cancel_reason = "approaching_game_start"
        elif (t.timestamp() - ts(o["placed_utc"]).timestamp()) > max_age_hrs * 3600:
            cancel_reason = "order_expired"
        elif xchk.get("status") == "veto":
            cancel_reason = "x_news_veto"
        else:
            cons_now = sb.evaluate_market(mk)
            if cons_now:
                new_p = cons_now["fair_yes"] if side == "yes" else cons_now["fair_no"]
                m_fee = fee1(limit_px, maker_rate, fee_mult)
                if new_p - limit_px - m_fee < min_keep_edge:
                    cancel_reason = "consensus_edge_evaporated"

        if cancel_reason:
            desk._append("orders.jsonl", {"event": "CANCELED", "utc": iso(t), "order_id": oid, "ticker": tk,
                                          "side": side, "limit_price": limit_px, "reason": cancel_reason,
                                          "queue_ahead": o.get("queue_ahead")})
            del orders[oid]
            cancels_out.append({"order_id": oid, "ticker": tk, "reason": cancel_reason})
            continue

        # 2) Queue-aware FIFO maker fill simulation
        vol_delta = max(0.0, live_vol - float(o["last_volume"]))
        o["last_volume"] = live_vol
        touched_ask = live_ask <= limit_px + 1e-9
        queue_cleared = False
        if not touched_ask and vol_delta > 1e-9 and live_last <= limit_px + 1e-9:
            o["queue_ahead"] = round(max(0.0, float(o["queue_ahead"]) - vol_delta), 2)
            if o["queue_ahead"] <= 1e-9:
                queue_cleared = True

        if touched_ask or queue_cleared:
            n = int(o["contracts"])
            fee = round(kalshi_fee(limit_px, n, maker_rate, fee_mult, "centicent"), 4)
            cost = round(n * limit_px + fee, 4)
            if cost <= st["cash"] + 1e-9:
                st["trade_seq"] += 1
                tid = f"P{st['trade_seq']:05d}"
                cons_snap = cons_now or o.get("consensus")
                fill_trigger = "ask_crossed_limit" if touched_ask else "queue_cleared_at_or_below_limit"
                fn, sha = desk._snapshot("snapshots", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tk}.json", {
                    "fetched_utc": iso(t),
                    "execution_style": "simulated_maker_limit_fill",
                    "fill_trigger": fill_trigger,
                    "queue_ahead_initial": o.get("initial_queue_ahead"),
                    "queue_ahead_remaining": o.get("queue_ahead"),
                    "order_placed": o,
                    "market_request": url_m,
                    "market": mk,
                    "orderbook_request": url_ob,
                    "orderbook": ob_resp,
                    "sportsbook_consensus": cons_snap,
                    "x_news_check": xchk,
                    "sizing_rationale": o.get("sizing"),
                })
                st["cash"] = round(st["cash"] - cost, 4)
                st["trades_today"] += 1
                ev_per = round(float(o["fair_prob"]) - limit_px - (fee / n), 4)
                rec = {
                    "type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                    "ticker": tk, "title": o["title"], "url": o["url"], "side": side,
                    "contracts": n, "price": limit_px, "fee": fee, "cost_or_payout": cost, "pnl": None,
                    "estimate": round(float(o["fair_prob"]), 4), "ev_per_contract": ev_per,
                    "order_style": "maker_limit", "sizing": o.get("sizing"),
                    "books_used": o.get("book_count"), "x_status": xchk.get("status"),
                    "snapshot_file": fn, "snapshot_sha256": sha,
                    "rule": (
                        f"consensus maker limit ({o.get('book_count')} books, "
                        f"tier={o.get('sizing', {}).get('tier')}, "
                        f"stake={o.get('sizing', {}).get('stake_frac', 0):.2%}, x={xchk.get('status')})"
                    ),
                }
                desk._append("trades.jsonl", rec)
                desk._csv(rec)
                desk._append("orders.jsonl", {"event": "FILLED", "utc": iso(t), "order_id": oid, "trade_id": tid,
                                              "ticker": tk, "side": side, "limit_price": limit_px, "contracts": n,
                                              "trigger": "ask_crossed" if touched_ask else "queue_cleared",
                                              "queue_ahead_initial": o.get("initial_queue_ahead"), "sha256": sha})
                st["positions"][tk] = {
                    "trade_id": tid, "ticker": tk, "event_ticker": mk["event_ticker"],
                    "an_game_id": o.get("an_game_id"), "game_key": o["game_key"],
                    "title": o["title"], "url": o["url"], "side": side, "contracts": n,
                    "avg_price": limit_px, "fee": fee, "cost": cost, "opened_utc": iso(t),
                    "snapshot_file": fn, "snapshot_sha256": sha, "estimate": round(float(o["fair_prob"]), 4),
                    "sizing": o.get("sizing"), "close_time": mk.get("close_time"),
                    "mark_value": cost, "expected_expiration_time": mk.get("expected_expiration_time"),
                    "game_start_utc": o.get("game_start_utc"),
                }
                del orders[oid]
                fills_out.append(rec)
                continue
            else:
                cancel_reason = "insufficient_cash"
                desk._append("orders.jsonl", {"event": "CANCELED", "utc": iso(t), "order_id": oid, "ticker": tk,
                                              "side": side, "limit_price": limit_px, "reason": cancel_reason})
                del orders[oid]
                cancels_out.append({"order_id": oid, "ticker": tk, "reason": cancel_reason})

    return fills_out, cancels_out


def consider_consensus(desk, m: dict, sb: SportsbookConsensus, x_cache_path: Path) -> dict | None:
    """Evaluate a major-sport Kalshi market against 3+ sportsbooks + X check and place a simulated maker limit order."""
    ccfg = desk.cfg.get("consensus", {})
    tk = m["ticker"]
    t = now_utc()
    cons = sb.evaluate_market(m)
    if cons is None:
        return None

    gkey = game_key(m.get("event_ticker") or "")
    xchk = load_x_check(x_cache_path, gkey, cons.get("an_game_id"))
    sub = m.get("yes_sub_title") or ""
    title = (m.get("title") or "") + (f" ({sub})" if sub and sub.lower() not in (m.get("title") or "").lower() else "")
    base = {
        "utc": iso(t), "ticker": tk, "title": title[:160],
        "books": cons["book_count"], "fair_yes": cons["fair_yes"],
        "book_disagreement": cons["book_disagreement"], "x_status": xchk.get("status"),
    }

    if cons["disagreement_veto"]:
        return {**base, "vetoes": ["sportsbook_disagreement"]}
    if xchk.get("status") == "veto":
        return {**base, "vetoes": ["x_news_veto"], "x_summary": xchk.get("summary")}

    gstart = ts(cons.get("start_time"))
    min_hrs_start = float(ccfg.get("min_hours_to_start", 0.5))
    min_pre_mins = max(float(ccfg.get("min_minutes_before_start", 25)), min_hrs_start * 60.0)
    max_hrs_start = ccfg.get("max_hours_to_start")
    if ccfg.get("nfl_max_hours_to_start") is not None and (tk.startswith("KXNFL") or str(cons.get("league", "")).lower() == "nfl"):
        max_hrs_start = ccfg.get("nfl_max_hours_to_start")
    if gstart:
        secs_to_start = gstart.timestamp() - t.timestamp()
        if secs_to_start < min_pre_mins * 60.0:
            return {**base, "vetoes": ["too_close_to_start"]}
        if max_hrs_start is not None and secs_to_start > float(max_hrs_start) * 3600.0:
            return None
    elif max_hrs_start is not None:
        return None

    try:
        mk_resp, _, url_m = desk.api.get(f"/markets/{tk}")
        ob_resp, _, url_ob = desk.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
    except Exception as exc:  # noqa: BLE001
        log.warning("book failed %s: %s", tk, exc)
        return None

    mk = mk_resp["market"]
    ob = ob_resp.get("orderbook_fp", {})
    yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
    yb, ybs = (f(yes_lv[-1][0]), f(yes_lv[-1][1])) if yes_lv else (0.0, 0.0)
    nb, nbs = (f(no_lv[-1][0]), f(no_lv[-1][1])) if no_lv else (0.0, 0.0)
    ya = round(1.0 - nb, 4) if nb > 0 else 1.0
    na = round(1.0 - yb, 4) if yb > 0 else 1.0

    min_edge = float(ccfg.get("min_edge", 0.02))
    max_spread = float(ccfg.get("max_spread", 0.06))
    min_px = float(ccfg.get("min_price", 0.15))
    max_px = float(ccfg.get("max_price", 0.85))
    maker_rate = float(ccfg.get("maker_rate", 0.0175))
    queue_jump = bool(ccfg.get("queue_jump", True))
    series = desk._series(tk.split("-")[0])
    fee_mult = f(series.get("fee_multiplier"), 1.0)

    best = None
    for side, p_fair, bid, ask in (("yes", cons["fair_yes"], yb, ya), ("no", cons["fair_no"], nb, na)):
        if bid <= 0 or ask >= 1.0:
            continue
        sp = round(ask - bid, 4)
        if sp > max_spread + 1e-9:
            continue
        # +1c queue-jump maker improvement when spread >= 2c (strictly below ask); if the improved price
        # breaks the price band or min net edge, fall back to joining best_bid (queue_ahead = top bid size).
        join_px = round(bid, 2)
        raw_maker_px = round(bid + 0.01, 2) if (queue_jump and sp >= 0.02 - 1e-9) else join_px
        maker_px = min(raw_maker_px, round(ask - 0.01, 2))
        chosen = None
        for cand_px in ([maker_px, join_px] if maker_px > join_px + 1e-9 else [maker_px]):
            if not (min_px <= cand_px <= max_px) or cand_px >= ask - 1e-9:
                continue
            fee_per = kalshi_fee(cand_px, 10, maker_rate, fee_mult, "centicent") / 10.0
            ev = p_fair - cand_px - fee_per
            if ev >= min_edge:
                chosen = (cand_px, fee_per, ev)
                break
        if chosen is not None:
            maker_px, fee_per, ev = chosen
            if best is None or ev > best["ev"]:
                best = {"side": side, "p_fair": p_fair, "bid": bid, "ask": ask,
                        "limit_price": maker_px, "fee_per": fee_per, "ev": ev,
                        "queue_jump": maker_px > join_px + 1e-9}

    if best is None:
        return None

    sizing = compute_conviction_sizing(
        p_fair=best["p_fair"],
        limit_price=best["limit_price"],
        maker_fee_per_c=best["fee_per"],
        book_count=cons["book_count"],
        book_disagreement=cons["book_disagreement"],
        x_status=xchk.get("status", "unchecked"),
        cfg=ccfg,
    )
    if sizing["stake_frac"] <= 0:
        return {**base, "vetoes": ["sizing_zero"]}

    eq = desk.equity()
    pending_cost = sum(float(o["est_cost"]) for o in desk.state.get("open_orders", {}).values())
    room = desk.risk["max_open_exposure"] - desk.open_exposure() - pending_cost
    avail_cash = desk.state["cash"] - pending_cost
    stake = min(eq * sizing["stake_frac"], desk.risk["max_dollars_per_trade"], room, avail_cash)
    unit_cost = best["limit_price"] + best["fee_per"]
    n = int(math.floor(stake / unit_cost + 1e-9))
    if n <= 0:
        return {**base, "vetoes": ["stake_below_one_contract"]}

    est_cost = round(n * unit_cost, 4)
    desk.state["order_seq"] = desk.state.get("order_seq", 0) + 1
    oid = f"O{desk.state['order_seq']:05d}"
    (desk.dir_proof / "orders").mkdir(parents=True, exist_ok=True)
    fn, sha = desk._snapshot("orders", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{oid}_{tk}.json", {
        "fetched_utc": iso(t),
        "order_id": oid,
        "execution_style": "simulated_maker_limit_order",
        "side": best["side"],
        "limit_price": best["limit_price"],
        "contracts": n,
        "est_cost": est_cost,
        "sizing_rationale": sizing,
        "sportsbook_consensus": cons,
        "x_news_check": xchk,
        "market_request": url_m,
        "market": mk,
        "orderbook_request": url_ob,
        "orderbook": ob_resp,
    })

    order_rec = {
        "order_id": oid, "placed_utc": iso(t), "eastern": iso(t.astimezone(ET)),
        "ticker": tk, "event_ticker": mk["event_ticker"], "game_key": gkey,
        "an_game_id": cons.get("an_game_id"), "game_start_utc": cons.get("start_time"),
        "title": title[:160], "url": market_url(mk),
        "side": best["side"], "limit_price": best["limit_price"], "contracts": n,
        "est_cost": est_cost, "fair_prob": best["p_fair"], "ev_per_contract": round(best["ev"], 4),
        "book_count": cons["book_count"], "book_disagreement": cons["book_disagreement"],
        "placed_bid": best["bid"], "placed_ask": best["ask"],
        "placed_volume": f(mk.get("volume_fp") or mk.get("volume")),
        "last_volume": f(mk.get("volume_fp") or mk.get("volume")),
        "queue_ahead": _queue_ahead_at_limit(yes_lv if best["side"] == "yes" else no_lv, best["limit_price"]),
        "initial_queue_ahead": _queue_ahead_at_limit(yes_lv if best["side"] == "yes" else no_lv, best["limit_price"]),
        "queue_jump": bool(best.get("queue_jump")),
        "sizing": sizing, "x_status": xchk.get("status"),
        "snapshot_file": fn, "snapshot_sha256": sha, "consensus": cons,
    }
    desk.state.setdefault("open_orders", {})[oid] = order_rec
    desk._append("orders.jsonl", {"event": "PLACED", **{k: v for k, v in order_rec.items() if k != "consensus"}})
    return order_rec


# ---------------------------------------------------------------------------------------------
# Pre-game passive maker TAKE-PROFIT limit sells (added Dec 17, 2026, approved by Logan).
# After a consensus entry fills, rest a simulated maker SELL for that position at
#   max(smallest tick whose net proceeds cover entry + both maker fees + min_profit, live fair + 2c),
# never at/below the current best bid (strictly passive). Reprice every cycle from the latest 6-book
# consensus. Simulated fill only if the live best bid for our side >= sell limit, or market volume
# rose since the sell was (re)priced and the last trade printed at/above the sell limit on our side.
# Cancel 15 min before game start. Early-exit games are closed for good (backtest: moving on beat
# re-entering the same game), unless take_profit.allow_reentry_same_game is true.
# ---------------------------------------------------------------------------------------------

def _tp_cfg(desk) -> dict:
    return (desk.cfg.get("consensus", {}) or {}).get("take_profit", {}) or {}


def _game_starts_from_ledger(desk) -> dict:
    """trade_id -> game_start_utc, for positions opened before game_start_utc was stored on positions."""
    placed, filled = {}, {}
    p = desk.dir_ledger / "orders.jsonl"
    if not p.exists():
        return {}
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("event") == "PLACED":
            placed[r.get("order_id")] = r.get("game_start_utc")
        elif r.get("event") == "FILLED":
            filled[r.get("trade_id")] = placed.get(r.get("order_id"))
    return filled


def tp_limit_price(entry: float, fee_in_per: float, fair: float | None, bid: float, min_profit: float,
                   fair_buffer: float, maker_rate: float, fee_mult: float) -> float | None:
    """Smallest whole-cent sell price that nets >= min_profit per contract after both maker fees,
    at least fair + fair_buffer, and strictly above the current best bid (passive maker ask)."""
    L = round(math.floor(entry * 100 + 1e-9) / 100 + 0.01, 2)
    while L <= 0.99 + 1e-9:
        if L - fee1(L, maker_rate, fee_mult) - entry - fee_in_per >= min_profit - 1e-12 and \
                (fair is None or L >= fair + fair_buffer - 1e-12):
            break
        L = round(L + 0.01, 2)
    if L <= bid + 1e-9:
        L = round(math.floor(bid * 100 + 1e-9) / 100 + 0.01, 2)
    if fair is not None and L < fair + fair_buffer - 1e-12:
        L = round(math.ceil((fair + fair_buffer) * 100 - 1e-9) / 100, 2)
        if L <= bid + 1e-9:
            L = round(math.floor(bid * 100 + 1e-9) / 100 + 0.01, 2)
    return L if L <= 0.99 + 1e-9 else None


def fee1(p: float, maker_rate: float, fee_mult: float) -> float:
    return kalshi_fee(p, 100, maker_rate, fee_mult, "centicent") / 100.0


def manage_take_profits(desk, sb: SportsbookConsensus) -> dict:
    """Manage active maker take-profit sells (with 50% partial TP on <45c tickets + price improvement)
    and low-recovery salvage-before-$0 stops for consensus & blend. Returns counts."""
    st = desk.state
    ccfg = desk.cfg.get("consensus", {})
    tp = _tp_cfg(desk)
    out = {"tp_posted": 0, "tp_repriced": 0, "tp_filled": 0, "tp_canceled": 0, "salvage_stops": 0}
    sells = st.setdefault("tp_orders", {})
    tp_enabled = bool(tp.get("enabled", False))
    salvage_enabled = bool(tp.get("salvage_enabled", False))
    if not tp_enabled and not salvage_enabled:
        return out
    maker_rate = float(ccfg.get("maker_rate", 0.0175))
    taker_rate = float((desk.cfg.get("expect") or {}).get("taker_rate", 0.07))
    min_profit = float(tp.get("min_profit", 0.03))
    fair_buffer = float(tp.get("fair_buffer", 0.02))
    allow_in_game = bool(tp.get("allow_in_game_tp", False))
    tp_delta = tp.get("tp_delta")
    tp_cap = float(tp.get("tp_cap", 0.90))
    partial_max_entry = float(tp.get("partial_tp_max_entry", 0.45))
    salvage_bid = float(tp.get("salvage_bid", 0.18))
    min_salvage_bid = float(tp.get("min_salvage_bid", 0.02))
    cancel_before = float(ccfg.get("cancel_before_start_minutes", 15))
    starts = None

    for tk, p in list(st["positions"].items()):
        t = now_utc()
        if not p.get("game_start_utc"):
            if starts is None:
                starts = _game_starts_from_ledger(desk)
            p["game_start_utc"] = starts.get(p.get("trade_id"))
        gstart = ts(p.get("game_start_utc"))
        s = sells.get(tk)

        if not allow_in_game:
            if gstart is None:
                continue
            pregame_ok = (gstart.timestamp() - t.timestamp()) >= cancel_before * 60
            if not pregame_ok:
                if s:
                    desk._append("orders.jsonl", {"event": "TP_CANCELED", "utc": iso(t), "tp_id": s["tp_id"], "ticker": tk,
                                                  "side": p["side"], "limit_price": s["limit_price"],
                                                  "reason": "15_min_before_game_start"})
                    del sells[tk]
                    out["tp_canceled"] += 1
                if not salvage_enabled:
                    continue

        try:
            mk_resp, _, url_m = desk.api.get(f"/markets/{tk}")
            ob_resp, _, url_ob = desk.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
        except Exception as exc:  # noqa: BLE001
            log.warning("take-profit check failed %s: %s", tk, exc)
            continue
        mk = mk_resp["market"]
        if mk.get("status") not in ("active", "open"):
            if s:
                desk._append("orders.jsonl", {"event": "TP_CANCELED", "utc": iso(t), "tp_id": s["tp_id"], "ticker": tk,
                                              "side": p["side"], "limit_price": s["limit_price"],
                                              "reason": f"market_status_{mk.get('status')}"})
                del sells[tk]
                out["tp_canceled"] += 1
            continue

        ob = ob_resp.get("orderbook_fp", {})
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb = f(yes_lv[-1][0]) if yes_lv else f(mk.get("yes_bid_dollars"))
        nb = f(no_lv[-1][0]) if no_lv else f(mk.get("no_bid_dollars"))
        ya = round(1.0 - nb, 4) if nb > 0 else f(mk.get("yes_ask_dollars"), 1.0)
        na = round(1.0 - yb, 4) if yb > 0 else 1.0
        side = p["side"]
        bid = yb if side == "yes" else nb
        ask = ya if side == "yes" else na
        last_yes = f(mk.get("last_price_dollars"))
        last = last_yes if side == "yes" else (round(1.0 - last_yes, 4) if last_yes > 0 else 0.0)
        vol = f(mk.get("volume_fp") or mk.get("volume"))
        total_n = int(p["contracts"])
        entry = float(p.get("avg_price") or p.get("price") or (float(p["cost"]) / max(1, total_n)))
        series = desk._series(tk.split("-")[0])
        fee_mult = f(series.get("fee_multiplier"), 1.0)

        # 0) Dead contract cleanup: cancel stale TP orders when bid=0 and ask<=3c
        if bid < min_salvage_bid and ask <= 0.03:
            if s:
                desk._append("orders.jsonl", {"event": "TP_CANCELED", "utc": iso(t), "tp_id": s["tp_id"], "ticker": tk,
                                              "side": side, "limit_price": s["limit_price"], "reason": "dead_contract_no_bid"})
                del sells[tk]
                out["tp_canceled"] += 1
            continue

        # 1) Salvage stop-loss (never ride a losing position to $0.00 while a live bid exists!)
        if salvage_enabled and min_salvage_bid <= bid <= salvage_bid + 1e-9 and bid < entry - 1e-9:
            fx = round(kalshi_fee(bid, total_n, taker_rate, fee_mult, "centicent"), 4)
            proceeds = round(max(0.0, total_n * bid - fx), 4)
            pnl = round(proceeds - float(p["cost"]), 4)
            fn, sha = desk._snapshot("snapshots", f"{t.strftime('%Y%m%dT%H%M%SZ')}_SALVAGE_{tk}.json", {
                "fetched_utc": iso(t), "execution_style": "simulated_taker_salvage_stop",
                "position": p, "sell_price": bid, "contracts": total_n, "taker_fee": fx,
                "proceeds": proceeds, "pnl": pnl, "best_bid_our_side": bid, "best_ask_our_side": ask,
                "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
            })
            st["cash"] = round(st["cash"] + proceeds, 4)
            rec = {"type": "SELL", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                   "ticker": tk, "title": p["title"], "url": p["url"], "side": side, "contracts": total_n,
                   "price": bid, "fee": fx, "cost_or_payout": proceeds, "pnl": pnl, "entry_cost": p["cost"],
                   "entry_price": entry, "exit_reason": "salvage_stop",
                   "snapshot_file": fn, "snapshot_sha256": sha,
                   "rule": f"taker salvage stop @ {bid:.2f} (entry {entry:.2f})"}
            desk._append("trades.jsonl", rec)
            desk._csv(rec)
            desk._append("orders.jsonl", {"event": "SALVAGE_EXIT", "utc": iso(t), "trade_id": p["trade_id"],
                                          "ticker": tk, "side": side, "sell_price": bid, "contracts": total_n,
                                          "proceeds": proceeds, "pnl": pnl, "sha256": sha})
            st["closed"].append({**p, "payout": proceeds, "pnl": pnl, "result": "early_exit_salvage_stop",
                                 "early_exit": True, "exit_reason": "salvage_stop", "exit_price": bid,
                                 "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha})
            del st["positions"][tk]
            sells.pop(tk, None)
            out["salvage_stops"] += 1
            log.info("salvage stop %s %s @ %.2f pnl %+.4f", tk, side, bid, pnl)
            continue

        if not tp_enabled:
            continue

        # 2) Compute active TP limit price
        cons_now = sb.evaluate_market(mk)
        fair = None
        if cons_now:
            fair = cons_now["fair_yes"] if side == "yes" else cons_now["fair_no"]
        elif s and s.get("fair") is not None:
            fair = s["fair"]
        elif p.get("estimate") is not None:
            fair = float(p["estimate"])

        if tp_delta is not None:
            eff_delta = (2.0 * float(tp_delta)) if p.get("partial_tp_done") else float(tp_delta)
            L_new = min(round(entry + eff_delta, 2), tp_cap)
            if L_new <= entry or L_new > 0.98:
                L_new = None
        else:
            fee_in_per = float(p.get("fee", 0.0)) / max(1, total_n)
            L_new = tp_limit_price(entry, fee_in_per, fair, bid, min_profit, fair_buffer, maker_rate, fee_mult)

        # 3) Check fill against resting TP sell (or immediate fill if live bid already >= target L_new!)
        if s is None and L_new is not None and bid >= L_new - 1e-9:
            # Post & immediately execute at price-improved live bid!
            s = {"tp_id": f"T{st.get('tp_seq', 0) + 1:05d}", "ticker": tk, "side": side, "contracts": total_n,
                 "limit_price": L_new, "posted_utc": iso(t), "priced_utc": iso(t), "ref_volume": vol, "fair": fair,
                 "entry_price": entry, "game_start_utc": p.get("game_start_utc")}
            st["tp_seq"] = st.get("tp_seq", 0) + 1
            sells[tk] = s

        if s:
            L = float(s["limit_price"])
            bid_hit = bid >= L - 1e-9
            traded_hit = vol > float(s.get("ref_volume", 0)) + 1e-9 and last >= L - 1e-9
            if bid_hit or traded_hit:
                fill_px = max(L, bid) if bid_hit else L
                do_partial = (entry < partial_max_entry and total_n >= 2 and not p.get("partial_tp_done"))
                n = max(1, total_n // 2) if do_partial else total_n
                is_partial = n < total_n
                alloc_cost = round(float(p["cost"]) * (n / total_n), 4) if is_partial else float(p["cost"])
                fx = round(kalshi_fee(fill_px, n, maker_rate, fee_mult, "centicent"), 4)
                proceeds = round(n * fill_px - fx, 4)
                pnl = round(proceeds - alloc_cost, 4)
                exit_reason = "take_profit_partial" if is_partial else "take_profit"
                fn, sha = desk._snapshot("snapshots", f"{t.strftime('%Y%m%dT%H%M%SZ')}_TP_{tk}.json", {
                    "fetched_utc": iso(t),
                    "execution_style": "simulated_maker_take_profit_sell_fill",
                    "fill_trigger": "best_bid_reached_limit" if bid_hit else "trade_printed_at_or_above_limit",
                    "tp_order": s, "position": p, "sell_price": fill_px, "contracts": n,
                    "partial_exit": is_partial, "maker_fee": fx, "proceeds": proceeds, "pnl": pnl,
                    "best_bid_our_side": bid, "last_price_our_side": last, "volume": vol,
                    "market_request": url_m, "market": mk,
                    "orderbook_request": url_ob, "orderbook": ob_resp,
                    "sportsbook_consensus": cons_now,
                })
                st["cash"] = round(st["cash"] + proceeds, 4)
                rec = {"type": "SELL", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                       "ticker": tk, "title": p["title"], "url": p["url"], "side": side, "contracts": n,
                       "price": fill_px, "fee": fx, "cost_or_payout": proceeds, "pnl": pnl, "entry_cost": alloc_cost,
                       "entry_price": entry, "exit_reason": exit_reason,
                       "snapshot_file": fn, "snapshot_sha256": sha,
                       "rule": f"maker take-profit sell @ {fill_px:.2f} (entry {entry:.2f}, {'50% partial' if is_partial else 'full'})"}
                desk._append("trades.jsonl", rec)
                desk._csv(rec)
                desk._append("orders.jsonl", {"event": "TP_FILLED", "utc": iso(t), "tp_id": s["tp_id"], "trade_id": p["trade_id"],
                                              "ticker": tk, "side": side, "limit_price": L, "fill_price": fill_px,
                                              "contracts": n, "partial": is_partial, "proceeds": proceeds, "pnl": pnl,
                                              "trigger": "bid" if bid_hit else "last_trade", "sha256": sha})
                st["closed"].append({**p, "contracts": n, "cost": alloc_cost, "payout": proceeds, "pnl": pnl,
                                     "result": f"early_exit_{exit_reason}", "early_exit": True, "partial_exit": is_partial,
                                     "exit_reason": exit_reason, "exit_price": fill_px, "settled_utc": iso(t),
                                     "settle_snapshot": fn, "settle_sha256": sha})
                if is_partial:
                    rem_n = total_n - n
                    p["contracts"] = rem_n
                    p["cost"] = round(float(p["cost"]) - alloc_cost, 4)
                    p["fee"] = round(f(p.get("fee")) * (rem_n / total_n), 4)
                    p["partial_tp_done"] = True
                else:
                    del st["positions"][tk]
                del sells[tk]
                out["tp_filled"] += 1
                log.info("take-profit filled %s %s %d/%d @ %.2f pnl %+.4f", tk, side, n, total_n, fill_px, pnl)
                continue

        # 4) Post or reprice passive resting maker take-profit sell
        if L_new is None:
            continue
        if s is None:
            st["tp_seq"] = st.get("tp_seq", 0) + 1
            tpid = f"T{st['tp_seq']:05d}"
            fn, sha = desk._snapshot("orders", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tpid}_{tk}.json", {
                "fetched_utc": iso(t), "tp_id": tpid, "execution_style": "simulated_maker_take_profit_sell",
                "side": side, "limit_price": L_new, "contracts": total_n, "entry_price": entry,
                "fair_our_side": fair, "best_bid_our_side": bid, "min_profit": min_profit, "fair_buffer": fair_buffer,
                "position": p, "sportsbook_consensus": cons_now,
                "market_request": url_m, "market": mk, "orderbook_request": url_ob, "orderbook": ob_resp,
            })
            sells[tk] = {"tp_id": tpid, "ticker": tk, "side": side, "contracts": total_n, "limit_price": L_new,
                         "posted_utc": iso(t), "priced_utc": iso(t), "ref_volume": vol, "fair": fair,
                         "entry_price": entry, "game_start_utc": p.get("game_start_utc"),
                         "snapshot_file": fn, "snapshot_sha256": sha}
            desk._append("orders.jsonl", {"event": "TP_POSTED", "utc": iso(t), **{k: v for k, v in sells[tk].items()}})
            out["tp_posted"] += 1
            log.info("take-profit posted %s %s sell @ %.2f (entry %.2f, fair %s, bid %.2f)", tk, side, L_new, entry, fair, bid)
        else:
            if abs(L_new - float(s["limit_price"])) > 1e-9:
                desk._append("orders.jsonl", {"event": "TP_REPRICED", "utc": iso(t), "tp_id": s["tp_id"], "ticker": tk,
                                              "side": side, "old_limit": s["limit_price"], "limit_price": L_new,
                                              "fair": fair, "best_bid_our_side": bid})
                s["limit_price"] = L_new
                out["tp_repriced"] += 1
            s.update({"priced_utc": iso(t), "ref_volume": vol, "fair": fair})

    # drop sells whose position no longer exists (e.g. settled)
    for tk in [k for k in sells if k not in st["positions"]]:
        desk._append("orders.jsonl", {"event": "TP_CANCELED", "utc": iso(now_utc()), "tp_id": sells[tk]["tp_id"],
                                      "ticker": tk, "reason": "position_closed"})
        del sells[tk]
    return out


def log_closing_line_values(desk, sb: SportsbookConsensus) -> int:
    """For each open position with 0 < minutes_to_start <= 20 (not yet logged), snapshot live
    Kalshi mid and live 6-book Power consensus fair, compute CLV, and append to state/clv_log.jsonl."""
    positions = desk.state.get("positions") or {}
    if not positions:
        return 0
    t = now_utc()
    logged = 0
    fallback_starts: dict | None = None
    clv_path = desk.dir_state / "clv_log.jsonl"

    for tk, pos in positions.items():
        if pos.get("clv_logged"):
            continue
        gstart_s = pos.get("game_start_utc")
        if not gstart_s:
            if fallback_starts is None:
                fallback_starts = _game_starts_from_ledger(desk)
            gstart_s = fallback_starts.get(pos.get("trade_id"))
            if gstart_s:
                pos["game_start_utc"] = gstart_s
        gstart = ts(gstart_s)
        if not gstart:
            continue
        mins_to_start = (gstart.timestamp() - t.timestamp()) / 60.0
        if not (0.0 < mins_to_start <= 20.0):
            continue

        try:
            mk_resp, _, _ = desk.api.get(f"/markets/{tk}")
            ob_resp, _, _ = desk.api.get(f"/markets/{tk}/orderbook", {"depth": 10})
        except Exception as exc:  # noqa: BLE001
            log.warning("clv snapshot failed %s: %s", tk, exc)
            continue

        mk = mk_resp["market"]
        ob = ob_resp.get("orderbook_fp", {})
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb = f(yes_lv[-1][0]) if yes_lv else 0.0
        nb = f(no_lv[-1][0]) if no_lv else 0.0
        ya = round(1.0 - nb, 4) if nb > 0 else 1.0
        na = round(1.0 - yb, 4) if yb > 0 else 1.0
        side = pos["side"]
        bid, ask = (yb, ya) if side == "yes" else (nb, na)
        kalshi_mid = round(0.5 * (bid + ask), 4) if (bid > 0 and ask < 1.0) else None

        cons_now = sb.evaluate_market(mk)
        book_fair = (cons_now["fair_yes"] if side == "yes" else cons_now["fair_no"]) if cons_now else None
        entry_price = float(pos["avg_price"])
        clv_kalshi = round(kalshi_mid - entry_price, 4) if kalshi_mid is not None else None
        clv_books = round(book_fair - entry_price, 4) if book_fair is not None else None

        rec = {
            "utc": iso(t),
            "eastern": iso(t.astimezone(ET)),
            "trade_id": pos.get("trade_id"),
            "ticker": tk,
            "title": pos.get("title"),
            "side": side,
            "entry_price": entry_price,
            "entry_fair": pos.get("estimate"),
            "game_start_utc": gstart_s,
            "minutes_to_start": round(mins_to_start, 2),
            "kalshi_bid": bid,
            "kalshi_ask": ask,
            "kalshi_mid": kalshi_mid,
            "book_fair": book_fair,
            "book_count": cons_now.get("book_count") if cons_now else None,
            "book_disagreement": cons_now.get("book_disagreement") if cons_now else None,
            "devig_method": cons_now.get("devig_method") if cons_now else getattr(sb, "devig_method", "multiplicative"),
            "clv_kalshi": clv_kalshi,
            "clv_books": clv_books,
        }
        with open(clv_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")
        pos["clv_logged"] = True
        pos["clv_kalshi"] = clv_kalshi
        pos["clv_books"] = clv_books
        logged += 1

    return logged
