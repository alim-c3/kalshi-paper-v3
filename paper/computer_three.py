"""Computer Three (Jan 2, 2027): independent $1,000 PAPER portfolio.

Bets NBA / NCAAB / NFL / NHL moneylines, spreads and totals when Kalshi lags the
de-vigged sportsbook consensus. Fully independent: may bet the same games as other
accounts; it never claims or blocks V5 cross-bot keys.

Paper only: public Kalshi + public Action Network data, no keys, no real orders.
Reuses consensus V2 building blocks: six-book Power de-vig (paper.sportsbooks),
passive maker limit, queue-aware FIFO fills, cancel-before-fill / cancel-before-start,
T-15m CLV logging; and V5 helpers (shrunk-edge quarter Kelly, salvage persistence).
"""
from __future__ import annotations

import logging
import math
import sys
import time
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, f, iso, market_url, now_utc, ts  # noqa: E402
from paper.families import game_key  # noqa: E402
from paper.sportsbooks import (  # noqa: E402
    MAJOR_BOOKS, SportsbookConsensus, american_to_prob, devig_probs,
)
from paper.v3_common import V3Desk, maker_limit, queue_ahead_from_orderbook, run_cli  # noqa: E402
from paper.realistic_fills import realistic_fill  # noqa: E402
from paper import v5_common as v5  # noqa: E402

log = logging.getLogger("paper.computer_three")

UNTIL_C3 = "2027-01-31T23:59:00-05:00"

SERIES = {
    "KXNBAGAME": ("nba", "moneyline"), "KXNBASPREAD": ("nba", "spread"), "KXNBATOTAL": ("nba", "total"),
    "KXNCAAMBGAME": ("ncaab", "moneyline"), "KXNCAAMBSPREAD": ("ncaab", "spread"), "KXNCAAMBTOTAL": ("ncaab", "total"),
    "KXNFLGAME": ("nfl", "moneyline"), "KXNFLSPREAD": ("nfl", "spread"), "KXNFLTOTAL": ("nfl", "total"),
    "KXNHLGAME": ("nhl", "moneyline"), "KXNHLSPREAD": ("nhl", "spread"), "KXNHLTOTAL": ("nhl", "total"),
}
# Sharpness weights. Pinnacle (3) / Circa (78) are requested from Action Network and weighted
# highest if they ever appear; as of Jan 2, 2027 the free feed does not return them.
SHARP_BOOKS = {3: "Pinnacle", 78: "Circa"}
BOOK_WEIGHTS = {"Pinnacle": 3.0, "Circa": 2.5, "bet365": 1.5, "DraftKings": 1.25,
                "FanDuel": 1.0, "BetMGM": 1.0, "Caesars": 1.0, "BetRivers": 0.75}
TOTAL_SIGMA = {"nba": 18.0, "ncaab": 16.0, "nfl": 13.5, "nhl": 2.2}

PRICE_LO = 0.20
PRICE_HI = 0.90
MIN_EDGE = 0.02
SANITY_EDGE = 0.20
MIN_BOOKS = 3
MAX_BOOK_DISAGREEMENT = 0.06
BOOK_W = 0.70
KALSHI_W = 0.30
LAG_MOVE = 0.02
LAG_WINDOW_S = 30 * 60
LAG_FOLLOW_FRAC = 0.5
MAKER_RATE = 0.0175
TAKER_RATE = 0.07
GAME_CAP = 100.0
MAX_BETS_PER_GAME = 3
MAX_OPEN_FRAC = 0.30
DAILY_STOP_FRAC = 0.05
SALVAGE_FAIR = 0.12
SALVAGE_MIN_BID = 0.02
SALVAGE_PERSIST_S = 600.0
CANCEL_BEFORE_START_MIN = 10.0
MAX_ORDER_AGE_H = 6.0
MIN_MINUTES_TO_START = 10.0
MAX_HOURS_TO_START = 48.0
DAMP_START = 0.05
DAMP_FULL = 0.20
MIN_FRAC = 0.005
LIVE_GATE_CLV_C = 1.0
LIVE_GATE_N = 50
MAX_NEW_ORDERS_PER_CYCLE = 5
MAX_NEW_COST_FRAC_PER_CYCLE = 0.10
MAX_NEW_ENTRIES_PER_DAY = 15
BANDS = [(0.20, 0.30), (0.30, 0.40), (0.40, 0.50), (0.50, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90), (0.90, 0.91)]

DEFAULT_YAML = """base_url: https://api.elections.kalshi.com/trade-api/v2
start_bankroll: 1000
interval_seconds: 300
strategy: computer_three
expect:
  order_style: maker
  fee_rounding: centicent
  taker_rate: 0.07
risk:
  max_open_exposure: 100000
  max_open_exposure_frac: 0.30
  drawdown_throttle_pct: 0.10
  max_trades_per_day: 100000
paths:
  kill_switch: STOP
computer_three: {}
"""


def weighted_fair(per_book):
    if not per_book:
        return None
    wsum = sum(BOOK_WEIGHTS.get(b, 1.0) for b in per_book)
    return sum(BOOK_WEIGHTS.get(b, 1.0) * p for b, p in per_book.items()) / wsum


def blend(book_fair, kalshi_mid):
    return BOOK_W * float(book_fair) + KALSHI_W * float(kalshi_mid)


def fee_per_contract(price, taker):
    return kalshi_fee(price, 10, TAKER_RATE if taker else MAKER_RATE, 1.0, "centicent") / 10.0


def edge_gate(fair, price, taker=False):
    edge = float(fair) - (float(price) + fee_per_contract(price, taker))
    if edge > SANITY_EDGE + 1e-12:
        return False, "sanity_edge_gt_20c", round(edge, 4)
    if edge < MIN_EDGE - 1e-12:
        return False, "edge_below_2c", round(edge, 4)
    return True, "ok", round(edge, 4)


def price_ok(price):
    return PRICE_LO - 1e-9 <= float(price) <= PRICE_HI + 1e-9


def dampen(frac, disagreement):
    d = abs(float(disagreement))
    if d <= DAMP_START + 1e-12 or frac <= MIN_FRAC:
        return frac, 1.0
    if d >= DAMP_FULL - 1e-12:
        new = MIN_FRAC
    else:
        t = (d - DAMP_START) / (DAMP_FULL - DAMP_START)
        new = frac + (MIN_FRAC - frac) * t
    new = min(frac, new)
    return new, (new / frac if frac > 0 else 1.0)


def stake_fraction(fair, cost_per, disagreement, drawdown):
    frac, det = v5.sized_fraction(fair, cost_per, 0, None, 0.0)
    base = frac
    frac, scale = dampen(frac, disagreement)
    dd_halved = drawdown >= v5.DD_HALVE - 1e-9
    if dd_halved:
        frac *= 0.5
    det.update({"frac_before_dampener": round(base, 5), "disagreement_c": round(abs(disagreement) * 100, 2),
                "dampener_scale": round(scale, 4), "dd_halved": dd_halved, "frac": round(frac, 5)})
    return frac, det


def lag_signal(history, now_ts, side, book_now, mid_now):
    pts = [h for h in history if now_ts - LAG_WINDOW_S - 1e-6 <= float(h["ts"]) < now_ts - 1e-6]
    if not pts:
        return False, 0.0, 0.0
    best = None
    fallback = None
    for h in pts:
        bm = float(book_now) - float(h["book"])
        km = float(mid_now) - float(h["mid"])
        if side == "no":
            bm, km = -bm, -km
        if fallback is None:
            fallback = (bm, km)
        if bm >= LAG_MOVE - 1e-9 and km < LAG_FOLLOW_FRAC * bm - 1e-9:
            if best is None or bm > best[0]:
                best = (bm, km)
    if best is not None:
        return True, round(best[0], 4), round(best[1], 4)
    return False, round(fallback[0], 4), round(fallback[1], 4)


def legs_oppose(a, b):
    ka, kb = a.get("kind"), b.get("kind")
    if ka == "total" or kb == "total":
        if ka == "total" and kb == "total":
            return (a["side"] == "yes") != (b["side"] == "yes")
        return False
    ta, tb = a.get("yes_team"), b.get("yes_team")
    if not ta or not tb:
        return False
    if a["side"] == "yes" and b["side"] == "yes":
        return ta != tb
    if a["side"] == "no" and b["side"] == "no":
        return ta != tb  # NO on A backs B and NO on B backs A -> opposing
    yes_leg, no_leg = (a, b) if a["side"] == "yes" else (b, a)
    return yes_leg["yes_team"] == no_leg["yes_team"]


def daily_stop_hit(day_start_equity, equity):
    if not day_start_equity or day_start_equity <= 0:
        return False
    return (day_start_equity - equity) >= DAILY_STOP_FRAC * day_start_equity - 1e-9


def salvage_ready(p, fair_side, bid, now_ts):
    cond = fair_side is not None and fair_side < SALVAGE_FAIR - 1e-12 and bid >= SALVAGE_MIN_BID - 1e-9
    if cond:
        since = p.get("c3_salvage_since_ts")
        if since is None:
            p["c3_salvage_since_ts"] = now_ts
            return False
        return (now_ts - float(since)) >= SALVAGE_PERSIST_S - 1e-9
    p.pop("c3_salvage_since_ts", None)
    return False


def _read_jsonl(path):
    import json
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except Exception:  # noqa: BLE001
            pass
    return out


def scorecard(home):
    import json
    home = Path(home)
    trades = _read_jsonl(home / "ledger" / "trades.jsonl")
    buys = {t.get("trade_id"): t for t in trades if t.get("type") == "BUY"}
    closes = {}
    for t in trades:
        if t.get("type") == "BUY":
            continue
        c = closes.setdefault(t.get("trade_id"), {"pnl": 0.0, "clv": None, "books": None})
        c["pnl"] += float(t.get("pnl") or 0.0)
        if t.get("clv_kalshi_c") is not None:
            c["clv"] = float(t["clv_kalshi_c"])
        if t.get("clv_books_c") is not None:
            c["books"] = float(t["clv_books_c"])
    try:
        st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        st = {}
    closed_meta = {c.get("trade_id"): c for c in st.get("closed") or []}
    clv = [c["clv"] for c in closes.values() if c["clv"] is not None]
    bclv = [c["books"] for c in closes.values() if c["books"] is not None]
    lag = {"lag": {"n": 0, "wins": 0, "pnl": 0.0, "clv": []},
           "non_lag": {"n": 0, "wins": 0, "pnl": 0.0, "clv": []}}
    for tid, c in closes.items():
        meta = closed_meta.get(tid) or buys.get(tid) or {}
        k = "lag" if meta.get("lag_signal") else "non_lag"
        lag[k]["n"] += 1
        lag[k]["wins"] += 1 if c["pnl"] > 0 else 0
        lag[k]["pnl"] += c["pnl"]
        if c["clv"] is not None:
            lag[k]["clv"].append(c["clv"])
    lag_out = {k: {"n": v["n"], "wins": v["wins"], "pnl": round(v["pnl"], 2),
                   "avg_clv_c": round(sum(v["clv"]) / len(v["clv"]), 2) if v["clv"] else None}
               for k, v in lag.items()}
    avg = round(sum(clv) / len(clv), 3) if clv else None
    return {
        "settled_trades": len(closes),
        "settled_clv_n": len(clv),
        "avg_clv_kalshi_c_settled": avg,
        "avg_clv_books_c_settled": round(sum(bclv) / len(bclv), 3) if bclv else None,
        "book_clv_n": len(bclv),
        "lag_vs_non_lag": lag_out,
        "band_report": v5.band_report(home, BANDS),
        "live_gate": bool(avg is not None and len(clv) >= LIVE_GATE_N and avg >= LIVE_GATE_CLV_C - 1e-9),
        "live_gate_rule": "avg Kalshi CLV >= +1c over >= 50 settled trades",
    }


def apply_trade_prints(o, trades, now):
    """Consume the FIFO queue only with new public trades printed after placement at or through our limit.
    Returns True when those prints consumed the queue plus our full order size."""
    placed = ts(o.get("placed_utc"))
    if not placed:
        return False
    side = o["side"]
    limit = float(o["limit_price"])
    seen = o.setdefault("seen_trade_ids", [])
    seen_set = set(seen)
    queue = max(0.0, f(o.get("queue_ahead")))
    filled = max(0.0, f(o.get("maker_filled_qty")))
    last = None
    for t in sorted(trades, key=lambda x: str(x.get("created_time") or "")):
        tid = t.get("trade_id")
        created = ts(t.get("created_time"))
        if not tid or tid in seen_set or not created:
            continue
        if created <= placed or created > now:
            continue
        if t.get("ticker") and t.get("ticker") != o["ticker"]:
            continue
        seen.append(tid)
        seen_set.add(tid)
        raw = t.get(side + "_price_dollars")
        if raw is None and t.get("yes_price_dollars") is not None:
            y = float(t["yes_price_dollars"])
            raw = y if side == "yes" else 1.0 - y
        if raw is None:
            continue
        px = float(raw)
        qty = f(t.get("count_fp") if t.get("count_fp") is not None else t.get("count"))
        if qty <= 0 or px > limit + 1e-9:
            continue
        # A resting buy is filled by a taker on the opposite side.
        taker_side = t.get("taker_side")
        if taker_side and taker_side == side:
            continue
        used = min(queue, qty)
        queue -= used
        filled += qty - used
        last = t
    o["seen_trade_ids"] = seen
    o["queue_ahead"] = round(max(0.0, queue), 6)
    o["maker_filled_qty"] = round(filled, 6)
    if last:
        o["last_fill_trade"] = {k: last.get(k) for k in
                                ("trade_id", "created_time", "yes_price_dollars", "no_price_dollars",
                                 "count_fp", "taker_side")}
    return o["queue_ahead"] <= 1e-9 and filled >= int(o["contracts"]) - 1e-9


class ComputerThreeDesk(V3Desk):
    name = "computer_three"
    prefix = "C3"

    def __init__(self, home_dir=None):
        import os
        root = Path(home_dir or os.environ.get("PAPER_HOME", str(CODE / "live" / "computer_three"))).resolve()
        root.mkdir(parents=True, exist_ok=True)
        if not (root / "paper.yaml").exists():
            (root / "paper.yaml").write_text(DEFAULT_YAML, encoding="utf-8")
        super().__init__(home_dir=root)
        self.sb = SportsbookConsensus(min_books=MIN_BOOKS, max_disagreement=MAX_BOOK_DISAGREEMENT,
                                      cache_ttl_s=120, spread_fix=True, devig_method="power")
        from paper.sportsbooks import BOOK_IDS_PARAM
        want = ",".join(str(i) for i in list(MAJOR_BOOKS) + list(SHARP_BOOKS))
        orig = self.sb.session.get

        def _get(url, **kw):
            kw.setdefault("timeout", (5, 8))
            return orig(url.replace("bookIds=" + BOOK_IDS_PARAM, "bookIds=" + want), **kw)
        self.sb.session.get = _get
        self.sb.fetch_league = lambda league, days_ahead=3: SportsbookConsensus.fetch_league(self.sb, league, days_ahead=3)
        self.state.setdefault("c3_history", {})
        self.state.setdefault("c3_daily_stop", {})

    def _fetch_league(self, league, days_ahead=3):
        return SportsbookConsensus.fetch_league(self.sb, league, days_ahead=3)

    def _books_for(self, m):
        series = (m.get("ticker") or "").split("-")[0].upper()
        if series not in SERIES:
            return None
        league, kind = SERIES[series]
        if kind in ("moneyline", "spread"):
            try:
                ev = self.sb.evaluate_market(m)
            except Exception:  # noqa: BLE001
                ev = None
            src = "exact"  # Exact sportsbook lines only; no alternate-line interpolation.
            if not ev:
                return None
            per = {b: float(v["fair_yes"]) for b, v in (ev.get("books") or {}).items()}
            yes_team = ev.get("yes_team")
            start = ev.get("start_time")
            disagree = float(ev.get("book_disagreement") or 0.0)
        else:
            res = self._totals(m, league)
            if not res:
                return None
            per, yes_team, start, disagree, src = res
        if len(per) < MIN_BOOKS:
            return None
        fair = weighted_fair(per)
        return {"kind": kind, "league": league, "per_book": per, "book_fair_yes": round(fair, 4),
                "book_count": len(per), "book_disagreement": round(disagree, 4),
                "disagreement_veto": disagree > MAX_BOOK_DISAGREEMENT + 1e-12,
                "yes_team": yes_team, "start_time": start, "edge_source": src,
                "sharp_books_present": sorted(b for b in per if b in SHARP_BOOKS.values())}

    def _totals(self, m, league):
        from paper.sportsbooks import _norm_cdf, _norm_ppf
        target = m.get("floor_strike")
        if target is None:
            return None
        target = float(target)
        g = self._match_total_game(league, m)
        if g is None:
            return None
        books = dict(MAJOR_BOOKS)
        books.update(SHARP_BOOKS)
        exact = {}
        alt = {}
        sigma = TOTAL_SIGMA.get(league, 16.0)
        for bid_s, mk in (g.get("markets") or {}).items():
            bid = int(bid_s)
            if bid not in books:
                continue
            tot = (mk.get("event") or {}).get("total") or []
            over = next((x for x in tot if x.get("side") == "over" and x.get("odds") is not None), None)
            under = next((x for x in tot if x.get("side") == "under" and x.get("odds") is not None), None)
            if not over or not under or over.get("value") is None:
                continue
            dv = devig_probs([american_to_prob(over["odds"]), american_to_prob(under["odds"])], method="power")
            if not dv:
                continue
            line = float(over["value"])
            if abs(line - target) <= 0.01:
                exact[books[bid]] = dv[0]
            else:
                alt[books[bid]] = (line, dv[0])
        # Exact book-line matches only (no Normal interpolation of alternate totals).
        if len(exact) < MIN_BOOKS:
            return None
        vals = list(exact.values())
        return exact, "OVER", g.get("start_time"), max(vals) - min(vals), "exact"

    def _match_total_game(self, league, m):
        """Totals titles carry no team names, and the shared matcher drops a game when no YES team
        is identified, so match on the event ticker's team abbreviations + start-time proximity."""
        from paper.sportsbooks import ABBR_ALIASES
        ev = (m.get("event_ticker") or m.get("ticker") or "").upper()
        tail = ev.split("-", 1)[1] if "-" in ev else ev
        exp = ts(m.get("expected_expiration_time") or m.get("close_time"))
        if not exp:
            return None
        hits = []
        for g in self.sb.fetch_league(league):
            st = ts(g.get("start_time"))
            teams = g.get("teams") or []
            if not st or len(teams) != 2:
                continue
            if not (-2 * 3600 <= (exp - st).total_seconds() <= 9 * 3600):
                continue
            ok = True
            for t in teams:
                abbr = (t.get("abbr") or "").upper()
                al = ABBR_ALIASES.get(abbr, {abbr} if abbr else set())
                if not any(a and len(a) >= 2 and a in tail for a in al):
                    ok = False
            if ok:
                hits.append(g)
        return hits[0] if len(hits) == 1 else None

    def max_open_exposure_dollars(self):
        return round(self.equity() * MAX_OPEN_FRAC, 4)

    def _game_legs(self, gk):
        out = []
        for obj in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            if (obj.get("group_key") or game_key(obj.get("event_ticker") or obj["ticker"])) == gk:
                out.append(obj)
        return out

    def _game_cost(self, gk):
        tot = 0.0
        for o in self._game_legs(gk):
            tot += f(o.get("cost")) if "cost" in o else f(o.get("cost_est"))
        return round(tot, 4)

    def _entries_today(self, now=None):
        """Every new maker order and taker entry submitted this ET day, including later canceled orders."""
        day = (now or now_utc()).astimezone(ET).date()
        count = 0
        for e in _read_jsonl(self.dir_ledger / "orders.jsonl"):
            if e.get("event") in ("PLACE", "TAKER_FILL"):
                t = ts(e.get("utc") or e.get("placed_utc"))
                if t and t.astimezone(ET).date() == day:
                    count += 1
        return count

    def _daily_stop(self):
        day = now_utc().astimezone(ET).date().isoformat()
        ds = self.state.setdefault("c3_daily_stop", {})
        if ds.get("day") != day:
            ds.clear()
            ds.update({"day": day, "start_equity": self.state.get("day_start_equity") or self.equity(),
                       "stopped": False})
        if not ds.get("stopped") and daily_stop_hit(float(ds["start_equity"]), self.equity()):
            ds["stopped"] = True
            ds["stopped_utc"] = iso(now_utc())
            ds["equity_at_stop"] = self.equity()
            log.warning("[computer_three] daily stop hit")
        return bool(ds.get("stopped"))

    def _record_history(self, tk, book_yes, mid_yes, now_ts):
        hist = self.state.setdefault("c3_history", {}).setdefault(tk, [])
        prior = list(hist)
        if not hist or now_ts - float(hist[-1]["ts"]) >= 60:
            hist.append({"ts": round(now_ts, 1), "book": round(book_yes, 4), "mid": round(mid_yes, 4)})
        cutoff = now_ts - 3 * 3600
        self.state["c3_history"][tk] = [h for h in hist if float(h["ts"]) >= cutoff][-60:]
        return prior

    META_KEYS = (
        "group_key", "tier_pct", "estimate", "entry_edge", "edge_source", "book_count",
        "book_disagreement", "game_start_utc", "lag_signal", "lag_book_move_c", "lag_kalshi_move_c",
        "book_fair_side", "kalshi_mid_side", "kind", "yes_team", "sizing", "sharp_books_present")

    def _fetch_trades(self, o, now):
        placed = ts(o.get("placed_utc"))
        if not placed:
            raise RuntimeError("order has no placement time")
        out, cursor = [], None
        for _ in range(20):
            params = {"ticker": o["ticker"], "limit": 1000,
                      "min_ts": int(math.floor(placed.timestamp()))}
            if cursor:
                params["cursor"] = cursor
            d = self.api.get("/markets/trades", params)[0]
            if not isinstance(d, dict) or "trades" not in d:
                raise RuntimeError("unexpected trades response")
            out.extend(d.get("trades") or [])
            cursor = d.get("cursor")
            if not cursor:
                return out
        raise RuntimeError("too many trade pages")

    def process_orders(self):
        fills = cancels = 0
        now = now_utc()
        if not self.state["open_orders"]:
            return 0, 0
        stop = self._daily_stop()

        def _cancel(oid, o, reason):
            nonlocal cancels
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid,
                                          "ticker": o["ticker"], "reason": reason})
            cancels += 1

        fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
        for oid, o in list(self.state["open_orders"].items()):
            tk = o["ticker"]
            item = fetched.get(tk)
            if not item:
                continue
            mk = item["market"]
            if mk.get("status") not in ("active", "open"):
                _cancel(oid, o, "market_not_open")
                continue
            if stop or self.no_new_trades:
                _cancel(oid, o, "daily_stop" if stop else "deadline_reached")
                continue
            start = ts(o.get("game_start_utc"))
            if start and (start - now).total_seconds() / 60.0 < CANCEL_BEFORE_START_MIN:
                _cancel(oid, o, "cancel_before_start")
                continue
            placed = ts(o.get("placed_utc"))
            if placed and (now - placed).total_seconds() > MAX_ORDER_AGE_H * 3600:
                _cancel(oid, o, "order_age")
                continue
            side = o["side"]
            L = float(o["limit_price"])
            info = self._books_for(mk)
            bid, ask = self.side_bid_ask(mk, side)
            if info is None and o.get("edge_source") == "alt_normal":
                _cancel(oid, o, "alt_line_no_longer_priced")
                continue
            if info:
                mid = self.side_mid(mk, side)
                if mid is not None:
                    bf = info["book_fair_yes"] if side == "yes" else 1.0 - info["book_fair_yes"]
                    fair = blend(bf, mid)
                    ok, why, cur = edge_gate(fair, L, taker=False)
                    o["current_edge"] = cur
                    if info["disagreement_veto"]:
                        _cancel(oid, o, "book_disagreement")
                        continue
                    if not ok and why != "sanity_edge_gt_20c":
                        _cancel(oid, o, "edge_gone_" + why)
                        continue
            # Require current, exact sportsbook pricing before any fill.
            if info is None:
                continue
            if info.get("edge_source") != "exact":
                _cancel(oid, o, "alt_line_no_longer_priced")
                continue
            vol_now = f(mk.get("volume_fp") or mk.get("volume"))
            # Realistic fills (trade_through_v1, shared): trade prints after placement at/through our
            # limit must total >= queue ahead at placement + size, or the side ask is strictly below
            # our limit. ask == limit is not a cross. Trade-data failure means no fill.
            o["last_volume"] = vol_now
            observed_later = placed is not None and now > placed
            filled_now, why, ev = realistic_fill(self, o, ask, now)
            o["fill_check"] = ev
            if observed_later and filled_now:
                n = int(o["contracts"])
                fee = round(kalshi_fee(L, n, MAKER_RATE, f(mk.get("fee_multiplier"), 1.0), "centicent"), 4)
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "FILL", "utc": iso(now), "order_id": oid, "ticker": tk,
                                              "side": side, "limit_price": L, "contracts": n,
                                              "fill_trigger": why, **ev})
                meta = {k: o.get(k) for k in self.META_KEYS}
                meta.update({"maker": True, "fill_trigger": why, **ev})
                self.record_buy(m=mk, side=side, price=L, contracts=n, fee=fee, meta=meta, extra_proof={"order": o})
                fills += 1
        return fills, cancels

    def manage_exits(self):
        """Hold winners to settlement (no take-profit). Salvage only when model fair < 12% and bid >= 2c for 10 min."""
        out = {"salvage_exits": 0, "tp_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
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
            self._maybe_log_clv(tk, p, m)
            bid, _ = self.side_bid_ask(m, p["side"])
            info = self._books_for(m)
            fair_side = None
            mid = self.side_mid(m, p["side"])
            if info and mid is not None:
                bf = info["book_fair_yes"] if p["side"] == "yes" else 1.0 - info["book_fair_yes"]
                fair_side = blend(bf, mid)
            elif mid is not None:
                fair_side = mid
            p["model_fair_side"] = round(fair_side, 4) if fair_side is not None else None
            if salvage_ready(p, fair_side, bid, now_ts):
                self.sell_position(tk, p, m, bid, "salvage_fair_lt_12pct_10m", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _maybe_log_clv(self, tk, p, m):
        if p.get("clv_locked"):
            return
        start = ts(p.get("game_start_utc"))
        if not start:
            return
        now = now_utc()
        mins = (start - now).total_seconds() / 60.0
        if not (0.0 <= mins <= 20.0):
            return
        mid = self.side_mid(m, p["side"])
        entry = f(p.get("price"))
        if mid is not None and entry > 0:
            p["clv_kalshi_c"] = round((mid - entry) * 100.0, 2)
            p["clv_kalshi_mid"] = mid
        info = self._books_for(m)
        if info and entry > 0:
            bf = info["book_fair_yes"] if p["side"] == "yes" else 1.0 - info["book_fair_yes"]
            p["clv_books_c"] = round((bf - entry) * 100.0, 2)
            p["clv_books_fair"] = round(bf, 4)
        p["clv_ts_utc"] = iso(now)
        p["clv_mins_to_start"] = round(mins, 1)
        if mins <= 16.0:
            p["clv_locked"] = True

    def _discover(self):
        by = self.api.list_series_many(list(SERIES), max_workers=4)
        out = []
        for mkts in by.values():
            out.extend(mkts)
        return out

    def scan(self):
        c = {"scanned": 0, "in_universe": 0, "matched_books": 0, "candidates": 0, "placed": 0, "taker_fills": 0,
             "lag_candidates": 0, "skips": {}}

        def skip(reason):
            c["skips"][reason] = c["skips"].get(reason, 0) + 1

        markets = self._discover()
        c["scanned"] = len(markets)
        if self.no_new_trades:
            c["entries_blocked"] = "deadline"
            return c
        if self._daily_stop():
            c["entries_blocked"] = "daily_stop"
            return c
        now = now_utc()
        now_ts = time.time()
        held = set(self.state["positions"]) | {o["ticker"] for o in self.state["open_orders"].values()}
        cands = []
        for m in markets:
            tk = m.get("ticker", "")
            series = tk.split("-")[0].upper()
            if series not in SERIES or (m.get("market_type") or "binary") != "binary":
                continue
            if m.get("status") not in ("active", "open", None):
                continue
            yb, ya = self.side_bid_ask(m, "yes")
            if yb <= 0 or ya <= 0 or ya >= 1:
                continue
            sides = []
            for side in ("yes", "no"):
                bid, ask = self.side_bid_ask(m, side)
                L = maker_limit(bid, ask)
                if price_ok(L) or price_ok(ask):
                    sides.append(side)
            if not sides:
                skip("outside_20_90c")
                continue
            c["in_universe"] += 1
            info = self._books_for(m)
            mid_yes = self.side_mid(m, "yes")
            if not info or mid_yes is None:
                skip("no_book_consensus")
                continue
            start = ts(info.get("start_time"))
            if not start:
                skip("no_start_time")
                continue
            mins_to_start = (start - now).total_seconds() / 60.0
            prior = self._record_history(tk, info["book_fair_yes"], mid_yes, now_ts)
            if mins_to_start < MIN_MINUTES_TO_START or mins_to_start > MAX_HOURS_TO_START * 60:
                skip("outside_pregame_window")
                continue
            c["matched_books"] += 1
            if info["disagreement_veto"]:
                skip("book_disagreement")
                continue
            if tk in held:
                skip("already_held_or_resting")
                continue
            gk = game_key(m.get("event_ticker") or tk)
            for side in sides:
                bid, ask = self.side_bid_ask(m, side)
                mid = self.side_mid(m, side)
                bf = info["book_fair_yes"] if side == "yes" else 1.0 - info["book_fair_yes"]
                fair = blend(bf, mid)
                lag, bm, km = lag_signal(prior, now_ts, side, info["book_fair_yes"], mid_yes)
                L = maker_limit(bid, ask)
                choice = None
                maker_why = "no_side"
                if price_ok(L):
                    ok, why, edge = edge_gate(fair, L, taker=False)
                    if ok:
                        choice = ("maker", L, edge)
                    else:
                        maker_why = why
                else:
                    maker_why = "maker_price_outside_20_90c"
                if choice is None and lag and price_ok(ask):
                    ok_t, why_t, edge_t = edge_gate(fair, ask, taker=True)
                    if ok_t:
                        choice = ("taker", ask, edge_t)
                    else:
                        maker_why = "taker_" + why_t
                if choice is None:
                    skip(maker_why)
                    continue
                if lag:
                    c["lag_candidates"] += 1
                cands.append({"lag": lag, "edge": choice[2], "m": m, "tk": tk, "gk": gk, "side": side,
                              "mode": choice[0], "price": choice[1], "fair": fair, "bf": bf, "mid": mid,
                              "info": info, "bm": bm, "km": km, "start": start, "bid": bid, "ask": ask})
        c["candidates"] = len(cands)
        # Best net edges go first; a lag signal only breaks ties.
        cands.sort(key=lambda x: (-x["edge"], 0 if x["lag"] else 1))

        cycle_budget = round(max(0.0, self.equity()) * MAX_NEW_COST_FRAC_PER_CYCLE, 4)
        cycle_cost = 0.0
        daily_entries = self._entries_today(now)

        for x in cands:
            if x["info"].get("edge_source") != "exact":
                skip("non_exact_line")
                continue
            if self._daily_stop():
                c["entries_blocked"] = "daily_stop"
                break
            if daily_entries >= MAX_NEW_ENTRIES_PER_DAY:
                c["entries_blocked"] = "daily_entry_cap_15"
                break
            if c["placed"] + c["taker_fills"] >= MAX_NEW_ORDERS_PER_CYCLE:
                c["entries_blocked"] = "cycle_order_cap_5"
                break
            rem_cycle = max(0.0, round(cycle_budget - cycle_cost, 4))
            if rem_cycle <= 0:
                c["entries_blocked"] = "cycle_cost_cap_10pct"
                break
            gk = x["gk"]
            legs = self._game_legs(gk)
            if any(l.get("ticker") == x["tk"] for l in legs):
                skip("ticker_already_used")
                continue
            if len(legs) >= MAX_BETS_PER_GAME:
                skip("game_bet_cap_3")
                continue
            me = {"kind": x["info"]["kind"], "yes_team": x["info"]["yes_team"], "side": x["side"]}
            if any(legs_oppose(me, {"kind": l.get("kind"), "yes_team": l.get("yes_team"), "side": l.get("side")})
                   for l in legs):
                skip("opposing_leg_same_game")
                continue
            eq = self.equity()
            price = x["price"]
            taker = x["mode"] == "taker"
            fee_per = fee_per_contract(price, taker)
            frac, det = stake_fraction(x["fair"], price + fee_per, abs(x["bf"] - x["mid"]), self.drawdown_pct())
            rem_game = max(0.0, GAME_CAP - self._game_cost(gk))
            rem_open = max(0.0, self.max_open_exposure_dollars() - self.open_exposure())
            rem_cash = max(0.0, float(self.state["cash"]))
            dollars = round(min(eq * frac, rem_game, rem_open, rem_cash, rem_cycle), 4)
            det.update({"stake": dollars, "rem_cycle": round(rem_cycle, 2), "rem_game_cap": round(rem_game, 2), "rem_open": round(rem_open, 2)})
            n = int(dollars // (price + fee_per))
            rate = TAKER_RATE if taker else MAKER_RATE
            while n > 0 and price * n + kalshi_fee(price, n, rate, 1.0, "centicent") > dollars + 1e-6:
                n -= 1
            if n < 1:
                skip("size_below_one_contract_or_caps")
                continue
            # Do not use one of the limited entries for a tiny remainder left by a cap.
            if n * price + (0.0) < eq * MIN_FRAC - price and dollars + 1e-6 < eq * frac:
                skip("remaining_cap_below_minimum_stake")
                continue
            fee = round(kalshi_fee(price, n, rate, 1.0, "centicent"), 4)
            info = x["info"]
            common = {
                "group_key": gk, "tier_pct": round(frac, 5), "estimate": round(x["fair"], 4),
                "entry_edge": x["edge"], "edge_source": info["edge_source"], "book_count": info["book_count"],
                "book_disagreement": info["book_disagreement"], "game_start_utc": iso(x["start"]),
                "lag_signal": bool(x["lag"]), "lag_book_move_c": round(x["bm"] * 100, 2),
                "lag_kalshi_move_c": round(x["km"] * 100, 2), "book_fair_side": round(x["bf"], 4),
                "kalshi_mid_side": round(x["mid"], 4), "kind": info["kind"], "yes_team": info["yes_team"],
                "sizing": det, "sharp_books_present": info["sharp_books_present"],
            }
            order_cost = round(price * n + fee, 4)
            cycle_cost += order_cost
            daily_entries += 1
            if taker:
                self.record_buy(m=x["m"], side=x["side"], price=price, contracts=n, fee=fee,
                                meta={**common, "maker": False, "fill_trigger": "taker_lag_signal"})
                self._append("orders.jsonl", {"event": "TAKER_FILL", "utc": iso(now), "ticker": x["tk"],
                                              "side": x["side"], "price": price, "contracts": n, **common})
                c["taker_fills"] += 1
                continue
            try:
                ob = self.api.get("/markets/" + x["tk"] + "/orderbook", {"depth": 100})[0]
                if not isinstance(ob, dict) or not isinstance(ob.get("orderbook_fp", ob.get("orderbook")), dict):
                    raise RuntimeError("unexpected orderbook response")
                q_ahead = queue_ahead_from_orderbook(ob, x["side"], price)
            except Exception:  # noqa: BLE001
                cycle_cost -= order_cost
                daily_entries -= 1
                skip("orderbook_unavailable")
                continue
            oid = "ORD-" + self._next_id()
            order = {"order_id": oid, "ticker": x["tk"], "event_ticker": x["m"].get("event_ticker"),
                     "title": x["m"].get("title", ""), "url": market_url(x["m"]), "side": x["side"],
                     "contracts": n, "limit_price": price, "cost_est": round(price * n + fee, 4),
                     "queue_ahead": q_ahead, "last_volume": f(x["m"].get("volume_fp") or x["m"].get("volume")),
                     "placed_utc": now_utc().isoformat(), "initial_queue_ahead": q_ahead,
                     "seen_trade_ids": [], "maker_filled_qty": 0.0, "placed_bid": x["bid"], "placed_ask": x["ask"], **common}
            self.state["open_orders"][oid] = order
            self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
            c["placed"] += 1
            log.info("[computer_three] PLACE %s %s L=%.2f n=%d fair=%.3f edge=%+.3f lag=%s",
                     x["tk"], x["side"].upper(), price, n, x["fair"], x["edge"], x["lag"])
        c["new_order_cost"] = round(cycle_cost, 4)
        c["cycle_cost_budget"] = cycle_budget
        c["entries_today"] = daily_entries
        return c

    def _cycle_impl(self):
        settled = self.settle_and_mark()
        exits = self.manage_exits()
        fills, cancels = self.process_orders()
        scan = self.scan()
        sc = scorecard(self.root)
        return {"settled": len(settled), "fills": fills, "cancels": cancels, **exits, **scan,
                "daily_stop": self.state.get("c3_daily_stop"), "scorecard": sc, "live_gate": sc["live_gate"]}


if __name__ == "__main__":
    sys.exit(run_cli(ComputerThreeDesk, default_until=UNTIL_C3))
