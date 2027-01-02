import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paper import computer_three as c3
from paper import computer_three_reset as reset
from paper.jan2_migration import manifest

T0 = datetime(2027, 1, 2, 15, 0, tzinfo=timezone.utc)


class Api:
    def __init__(self):
        self.market = {}
        self.trades = []
        self.fail_trades = False
        self.fail_book = False
        self.markets = {}

    def get_markets_many(self, tickers):
        return {t: {"market": self.markets[t], "url": "test"} for t in tickers if t in self.markets}

    def get(self, path, params=None):
        if path == "/markets/trades":
            if self.fail_trades:
                raise RuntimeError("trade api down")
            return {"trades": [t for t in self.trades if t["ticker"] == params["ticker"]], "cursor": ""}, b"", ""
        if path.endswith("/orderbook"):
            if self.fail_book:
                raise RuntimeError("book down")
            return {"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}, b"", ""
        raise AssertionError(path)


def market(i, yb=.49, ya=.53):
    ev = f"KXNBAGAME-27JAN02G{i:03d}"
    return {"ticker": ev + "-AAA", "event_ticker": ev, "title": f"Game {i}", "status": "active",
            "yes_bid_dollars": str(yb), "yes_ask_dollars": str(ya),
            "no_bid_dollars": str(1 - ya), "no_ask_dollars": str(1 - yb), "volume_fp": "100"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = {"now": T0}
    monkeypatch.setattr(c3, "now_utc", lambda: clock["now"])
    d = c3.ComputerThreeDesk(home_dir=tmp_path / "live" / "computer_three")
    api = Api()
    d.api = api
    fair = {}

    def books(m):
        fair_yes = fair.get(m["ticker"], .60)
        return {"kind": "moneyline", "league": "nba", "book_fair_yes": fair_yes, "book_count": 3,
                "book_disagreement": .01, "disagreement_veto": False, "yes_team": "AAA",
                "start_time": (T0 + timedelta(hours=5)).isoformat(), "edge_source": "exact",
                "sharp_books_present": []}

    d._books_for = books
    ms = []
    d._discover = lambda: ms
    return d, api, clock, ms, fair


def add_order(d, api, queue=0.0, side="yes", n=10):
    m = market(1)
    api.markets[m["ticker"]] = m
    o = {"order_id": "O1", "ticker": m["ticker"], "side": side, "contracts": n, "limit_price": .50,
         "cost_est": 5.1, "queue_ahead": queue, "last_volume": 100.0,
         "placed_utc": T0.isoformat(), "game_start_utc": (T0 + timedelta(hours=5)).isoformat(),
         "group_key": "g", "tier_pct": .01, "estimate": .57, "entry_edge": .06, "edge_source": "exact"}
    if side == "no":
        d._books_for = lambda mm: {"kind": "moneyline", "book_fair_yes": .40, "disagreement_veto": False,
                                   "edge_source": "exact"}
        m.update(yes_bid_dollars=".49", yes_ask_dollars=".53")
    d.state["open_orders"]["O1"] = o
    return o, m


def trade(o, clock, qty, yes=.50, taker="no", tid=None, at=None):
    return {"trade_id": tid or f"t{len(str(qty))}-{qty}-{yes}-{taker}", "ticker": o["ticker"],
            "created_time": (at or (clock["now"] - timedelta(seconds=10))).isoformat(),
            "yes_price_dollars": str(yes), "no_price_dollars": str(round(1 - yes, 4)),
            "count_fp": str(qty), "taker_side": taker}


def test_zero_queue_and_unrelated_volume_do_not_fill(env):
    d, api, clock, _, _ = env
    o, m = add_order(d, api, queue=0)
    clock["now"] = T0 + timedelta(minutes=5)
    assert d.process_orders() == (0, 0)
    m["volume_fp"] = "500"
    api.trades = [
        trade(o, clock, 100, yes=.51, tid="above"),
        trade(o, clock, 100, yes=.50, tid="before", at=T0 - timedelta(seconds=1)),
        trade(o, clock, 100, yes=.50, taker="yes", tid="same-side"),
    ]
    assert d.process_orders() == (0, 0)
    assert not d.state["positions"]


def test_print_must_consume_queue_then_order(env):
    d, api, clock, _, _ = env
    o, m = add_order(d, api, queue=20, n=10)
    clock["now"] += timedelta(minutes=5)
    api.trades = [trade(o, clock, 15, yes=.50, tid="a")]
    assert d.process_orders() == (0, 0)
    assert o["fill_check"]["trade_through_volume"] == 15  # queue at placement 20 + size 10 = 30 needed
    clock["now"] += timedelta(minutes=5)
    api.trades.append(trade(o, clock, 8, yes=.49, tid="b"))
    assert d.process_orders() == (0, 0)  # first trade is not counted twice
    assert o["fill_check"]["trade_through_volume"] == 23  # first trade is not counted twice
    clock["now"] += timedelta(minutes=5)
    api.trades.append(trade(o, clock, 7, yes=.50, tid="c"))
    assert d.process_orders() == (1, 0)
    assert d.state["positions"][m["ticker"]]["fill_trigger"] == "trade_through_queue"


def test_crossed_ask_fills_only_after_queue(env):
    d, api, clock, _, _ = env
    o, m = add_order(d, api, queue=5)
    clock["now"] += timedelta(minutes=5)
    m["yes_ask_dollars"] = ".50"
    assert d.process_orders() == (0, 0)
    m["yes_ask_dollars"] = ".53"
    api.trades = [trade(o, clock, 5, yes=.50, tid="clear")]
    clock["now"] += timedelta(minutes=5)
    assert d.process_orders() == (0, 0)
    # Jan 2 realistic fills: ask == limit is not a cross.
    m["yes_ask_dollars"] = ".50"
    clock["now"] += timedelta(minutes=5)
    assert d.process_orders() == (0, 0)
    # A strict cross (ask < limit) fills.
    m["yes_ask_dollars"] = ".49"
    clock["now"] += timedelta(minutes=5)
    assert d.process_orders() == (1, 0)
    assert d.state["positions"][m["ticker"]]["fill_trigger"] == "ask_strictly_crossed"


def test_no_side_print_and_trade_api_failure(env):
    d, api, clock, _, _ = env
    o, m = add_order(d, api, queue=0, side="no", n=4)
    m.update(yes_bid_dollars=".47", yes_ask_dollars=".52", no_bid_dollars=".48", no_ask_dollars=".53")
    clock["now"] += timedelta(minutes=5)
    api.trades = [trade(o, clock, 4, yes=.51, taker="yes", tid="no1")]  # NO at .49
    api.fail_trades = True
    assert d.process_orders() == (0, 0)
    api.fail_trades = False
    assert d.process_orders() == (1, 0)


def test_exact_sportsbook_lines_only(tmp_path):
    d = c3.ComputerThreeDesk(home_dir=tmp_path)
    d.sb.evaluate_market = lambda m: None
    calls = []
    d.sb.evaluate_spread_alt = lambda m: calls.append(m) or {"books": {}}
    assert d._books_for({"ticker": "KXNBASPREAD-27JAN02BOSPOR-BOS3"}) is None
    assert calls == []

    side = lambda total: {"total": [
        {"side": "over", "value": total, "odds": -110},
        {"side": "under", "value": total, "odds": -110}]}
    g = {"start_time": (T0 + timedelta(hours=2)).isoformat(),
         "markets": {str(b): {"event": side(220.5)} for b in (79, 68, 69)}}
    d._match_total_game = lambda league, m: g
    assert d._books_for({"ticker": "KXNBATOTAL-27JAN02BOSPOR-225", "floor_strike": 224.5}) is None
    exact = d._books_for({"ticker": "KXNBATOTAL-27JAN02BOSPOR-221", "floor_strike": 220.5})
    assert exact and exact["edge_source"] == "exact" and exact["book_count"] == 3


def fill_markets(ms, fair, n=20):
    for i in range(n):
        m = market(i)
        ms.append(m)
        fair[m["ticker"]] = .57 + i * .002


def test_cycle_order_limit_and_best_edges_first(env, monkeypatch):
    d, api, clock, ms, fair = env
    fill_markets(ms, fair)
    monkeypatch.setattr(c3, "stake_fraction", lambda *a: (.01, {}))
    res = d.scan()
    orders = list(d.state["open_orders"].values())
    assert res["placed"] == 5 and len(orders) == 5
    assert [o["ticker"] for o in orders] == [m["ticker"] for m in reversed(ms[-5:])]


def test_cycle_cost_limit_includes_takers(env, monkeypatch):
    d, api, clock, ms, fair = env
    fill_markets(ms, fair, 8)
    monkeypatch.setattr(c3, "stake_fraction", lambda *a: (.04, {}))
    res = d.scan()
    cost = sum(o["cost_est"] for o in d.state["open_orders"].values())
    assert 0 < cost <= 100.0 + 1e-6
    assert abs(res["new_order_cost"] - cost) < 1e-4

    d.state["open_orders"].clear()
    # A lag signal with a passive maker outside the price band uses taker; still count it.
    m = market(99, yb=.19, ya=.21)
    ms[:] = [m]
    fair[m["ticker"]] = .30
    d.state["c3_history"][m["ticker"]] = []
    monkeypatch.setattr(c3, "lag_signal", lambda *a: (True, .03, 0.0))
    # Use a direct taker by making the maker price ineligible.
    real = c3.price_ok
    monkeypatch.setattr(c3, "price_ok", lambda p: abs(p - .21) < 1e-9 and real(p))
    ms.append(market(98))
    monkeypatch.setattr(c3, "stake_fraction", lambda *a: (.05, {}))
    res = d.scan()
    assert res["taker_fills"] >= 1
    total = sum(p["cost"] for p in d.state["positions"].values()) + sum(
        o["cost_est"] for o in d.state["open_orders"].values())
    assert total <= 100.0 + 1e-6
    assert abs(res["new_order_cost"] - total) < 1e-3


def test_daily_limit_and_et_rollover(env, monkeypatch):
    d, api, clock, ms, fair = env
    fill_markets(ms, fair, 25)
    monkeypatch.setattr(c3, "stake_fraction", lambda *a: (.01, {}))
    placed = []
    for _ in range(4):
        res = d.scan()
        placed.append(res["placed"] + res["taker_fills"])
        d.cancel_all_orders("test_cancel")
    assert placed == [5, 5, 5, 0]
    assert d._entries_today() == 15
    # 23:59 UTC is still the same ET day; 05:00 UTC next day is midnight ET.
    clock["now"] = datetime(2027, 1, 3, 4, 59, tzinfo=timezone.utc)
    assert d._entries_today() == 15
    clock["now"] = datetime(2027, 1, 3, 5, 0, tzinfo=timezone.utc)
    assert d._entries_today() == 0


def test_open_exposure_cap_and_unknown_queue(env, monkeypatch):
    d, api, clock, ms, fair = env
    fill_markets(ms, fair, 3)
    monkeypatch.setattr(c3, "stake_fraction", lambda *a: (.05, {}))
    d.state["positions"]["OLD"] = {"ticker": "OLD", "group_key": "old", "cost": 298.0,
                                   "mark_value": 0.0, "side": "yes"}
    res = d.scan()
    assert res["placed"] == 0
    d.state["positions"].clear()
    api.fail_book = True
    res = d.scan()
    assert res["placed"] == 0 and res["skips"]["orderbook_unavailable"] == 3
    assert d._entries_today() == 0


def test_reset_archives_and_is_idempotent(env, tmp_path, monkeypatch):
    d, api, clock, ms, fair = env
    fill_markets(ms, fair, 1)
    m = ms[0]
    d.record_buy(m, "yes", .5, 10, 0, meta={"group_key": "g"})
    d.state["open_orders"]["O2"] = {"ticker": "X", "side": "no"}
    d.state["c3_history"] = {"X": [{"ts": 1, "book": .5, "mid": .5}]}
    d.state["closed"] = [{"trade_id": "old"}]
    d._append("cycles.jsonl", {"utc": T0.isoformat(), "equity_mtm": 995})
    d._save()
    home = d.root
    before = manifest(home)
    other = tmp_path / "live" / "computer_one"
    other.mkdir(parents=True)
    (other / "keep.txt").write_text("unchanged")

    monkeypatch.setattr(reset, "now_utc", lambda: T0)
    assert reset.reset_computer_three(tmp_path) is True
    arc = tmp_path / reset.RESET_ARCHIVE
    assert manifest(arc / "live" / "computer_three") == before
    st = json.loads((home / "state" / "portfolio.json").read_text())
    assert st["cash"] == 1000 and st["start_bankroll"] == 1000 and st["peak_equity"] == 1000
    assert st["positions"] == {} and st["open_orders"] == {} and st["closed"] == []
    assert st["c3_history"] == {} and st["trade_seq"] == 0 and st["cycles"] == 0
    assert st["reset_id"] == reset.RESET_ID and st["reset_utc"]
    assert (home / "ledger" / "trades.jsonl").read_text() == ""
    assert not (home / "ledger" / "cycles.jsonl").exists()
    assert (home / "paper.yaml").read_bytes() == (arc / "live" / "computer_three" / "paper.yaml").read_bytes()
    sc = c3.scorecard(home)
    assert sc["settled_trades"] == 0 and sc["live_gate"] is False
    assert (other / "keep.txt").read_text() == "unchanged"
    after = manifest(home)
    assert reset.reset_computer_three(tmp_path) is False
    assert manifest(home) == after
