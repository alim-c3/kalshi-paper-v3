"""Realistic maker fills (trade_through_v1), approved by Logan on Jan 2, 2027."""
import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paper import entry_controls as ec  # noqa: E402
from paper import realistic_fills as rf  # noqa: E402
from paper.computer_three import ComputerThreeDesk  # noqa: E402
from paper.favorites_big_bets import FavoritesBigBetsDesk  # noqa: E402
from paper.v4_computer_one import ComputerOneDesk  # noqa: E402
from paper.v4_computer_two import ComputerTwoDesk  # noqa: E402
from paper.v5_spreads_hold import V5SpreadsHoldDesk  # noqa: E402
from paper.v5_weather import V5WeatherNoDesk  # noqa: E402

NOW = datetime.now(timezone.utc)
PLACED = NOW - timedelta(minutes=20)


class Api:
    def __init__(self, market, trades=None, fail=False):
        self.market = market
        self.trades = trades or []
        self.fail = fail

    def get_markets_many(self, tickers):
        return {t: {"market": self.market, "url": ""} for t in tickers}

    def get(self, path, params=None):
        if path == "/markets/trades":
            if self.fail:
                raise RuntimeError("trades down")
            return {"trades": list(self.trades), "cursor": ""}, b"", ""
        raise AssertionError(path)


def mk(ticker, yb, ya, status="active"):
    return {"ticker": ticker, "event_ticker": "-".join(ticker.split("-")[:2]), "title": ticker, "status": status,
            "yes_bid_dollars": str(yb), "yes_ask_dollars": str(ya),
            "no_bid_dollars": str(round(1 - ya, 4)), "no_ask_dollars": str(round(1 - yb, 4)),
            "volume_fp": "1000", "close_time": (NOW + timedelta(hours=3)).isoformat()}


def tr(ticker, yes, qty, taker="no", minutes_after=5, tid=None):
    return {"trade_id": tid or f"{ticker}-{yes}-{qty}-{minutes_after}-{taker}", "ticker": ticker,
            "created_time": (PLACED + timedelta(minutes=minutes_after)).isoformat(),
            "yes_price_dollars": str(yes), "no_price_dollars": str(round(1 - yes, 4)),
            "count_fp": str(qty), "taker_side": taker}


class RealisticFillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rf_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def desk(self, name, cls):
        dst = self.tmp / name
        dst.mkdir(parents=True, exist_ok=True)
        src = ROOT / "live" / name / "paper.yaml"
        if not src.exists():
            src = Path("/workspace/wq50/cfg") / f"{name}.yaml"
        shutil.copy(src, dst / "paper.yaml")
        d = ec.controlled(name, cls)(home_dir=dst)
        d.state["open_orders"] = {}
        d.state["positions"] = {}
        d.state["cash"] = 1000.0
        return d

    def order(self, d, ticker, side="yes", limit=0.50, n=10, queue=0.0, oid="O1"):
        o = {"order_id": oid, "ticker": ticker, "side": side, "contracts": n, "limit_price": limit,
             "cost_est": limit * n, "queue_ahead": queue, "queue_init": queue, "initial_queue_ahead": queue,
             "book_depth": {"limit_queue_qty": queue}, "last_volume": 1000.0,
             "placed_utc": PLACED.isoformat(), "game_start_utc": (NOW + timedelta(hours=3)).isoformat(),
             "tipoff_utc": (NOW + timedelta(hours=3)).isoformat(),
             "group_key": "g", "tier_pct": 0.01, "estimate": 0.60, "entry_edge": 0.05,
             "edge_source": "exact", "bucket": "spread"}
        d.state["open_orders"][oid] = o
        return o

    def poll(self, name, d):
        if name in ("computer_two", "v5_weather_no"):
            # Entries paused: record_buy raises by design. Check the shared poll on the unpaused class
            # path by allowing the fill to be recorded.
            d.record_buy = next(c for c in type(d).__mro__ if c.__name__ in ("V4Desk", "V3Desk") and "record_buy" in c.__dict__).record_buy.__get__(d)
        if hasattr(d, "poll_maker_orders_v4") and name in ("computer_one", "computer_two", "v5_weather_no"):
            return d.poll_maker_orders_v4(fair_fn=lambda m, s, o: 0.60, cancel_check_fn=lambda o, m, fv: None,
                                          max_order_age_hours=24.0)["fills"]
        return d.process_orders()[0]

    def accounts(self):
        return [("computer_one", ComputerOneDesk, "KXNBAGAME-27JAN02BOSNYK-BOS"),
                ("favorites_big_bets", FavoritesBigBetsDesk, "KXNBAGAME-27JAN02BOSNYK-BOS"),
                ("v5_spreads_hold", V5SpreadsHoldDesk, "KXNBASPREAD-27JAN02BOSNYK-BOS3"),
                ("computer_three", ComputerThreeDesk, "KXNBAGAME-27JAN02BOSNYK-BOS"),
                ("computer_two", ComputerTwoDesk, "KXHIGHNY-27JAN02-B40.5"),
                ("v5_weather_no", V5WeatherNoDesk, "KXHIGHNY-27JAN02-B40.5")]

    def prep(self, name, cls, ticker, trades=None, fail=False, yb=0.49, ya=0.53, queue=0.0):
        d = self.desk(name, cls)
        if hasattr(d, "sb"):
            d.sb.evaluate_market = lambda m: None
        if hasattr(d, "_fair_for"):
            d._fair_for = lambda m, s: (None, None)
        if hasattr(d, "_books_for"):
            d._books_for = lambda m: {"kind": "moneyline", "book_fair_yes": 0.60, "disagreement_veto": False,
                                      "edge_source": "exact"}
        d.api = Api(mk(ticker, yb, ya), trades, fail)
        self.order(d, ticker, queue=queue)
        return d

    def test_no_fill_empty_queue_no_trades(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                d = self.prep(name, cls, tk, trades=[], queue=0.0)
                self.assertEqual(self.poll(name, d), 0)
                self.assertIn("O1", d.state["open_orders"])

    def test_no_fill_when_ask_equals_limit(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                d = self.prep(name, cls, tk, trades=[], queue=0.0, yb=0.49, ya=0.50)
                self.assertEqual(self.poll(name, d), 0)
                self.assertIn("O1", d.state["open_orders"])

    def test_fill_after_enough_trade_through_volume(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                # queue 20 + size 10 = 30 needed
                d = self.prep(name, cls, tk, trades=[tr(tk, 0.50, 25)], queue=20.0)
                self.assertEqual(self.poll(name, d), 0)
                d.api.trades.append(tr(tk, 0.49, 5, minutes_after=8))
                self.assertEqual(self.poll(name, d), 1)
                self.assertNotIn("O1", d.state["open_orders"])
                self.assertIn(tk, d.state["positions"])

    def test_trades_before_placement_above_limit_or_same_side_do_not_count(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                d = self.prep(name, cls, tk, queue=0.0, trades=[
                    tr(tk, 0.50, 50, minutes_after=-1), tr(tk, 0.51, 50), tr(tk, 0.50, 50, taker="yes")])
                self.assertEqual(self.poll(name, d), 0)

    def test_strictly_crossing_ask_fills(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                d = self.prep(name, cls, tk, trades=[], queue=500.0, yb=0.48, ya=0.49)
                self.assertEqual(self.poll(name, d), 1)

    def test_trade_data_failure_means_no_fill_even_if_crossed(self):
        for name, cls, tk in self.accounts():
            with self.subTest(name):
                d = self.prep(name, cls, tk, fail=True, queue=0.0, yb=0.48, ya=0.49)
                self.assertEqual(self.poll(name, d), 0)
                self.assertIn("O1", d.state["open_orders"])

    def test_marker_written_once(self):
        d = self.desk("computer_one", ComputerOneDesk)
        self.assertTrue(rf.stamp_state(d.state))
        first = d.state["fill_model_switched_utc"]
        self.assertEqual(d.state["fill_model"], "trade_through_v1")
        self.assertFalse(rf.stamp_state(d.state))
        self.assertEqual(d.state["fill_model_switched_utc"], first)

    def test_placement_queue_prefers_initial_over_decayed(self):
        self.assertEqual(rf.queue_at_placement({"queue_ahead": 1, "book_depth": {"limit_queue_qty": 40}}), 40)
        self.assertEqual(rf.queue_at_placement({"queue_ahead": 1, "queue_init": 7}), 7)
        self.assertEqual(rf.queue_at_placement({"queue_ahead": 1, "initial_queue_ahead": 9}), 9)

    def test_computer_one_strategy_unchanged(self):
        lock = json.loads((ROOT / "locks" / "computer_one.lock.json").read_text())
        self.assertTrue(lock["locked"])
        for rel, want in lock["sha256"].items():
            self.assertEqual(hashlib.sha256((ROOT / rel).read_bytes()).hexdigest(), want, rel)
        k = ec.controlled("computer_one", ComputerOneDesk)
        self.assertTrue(issubclass(k, ec.CappedComputerOneDesk))
        # Strategy methods are inherited unchanged from the locked class.
        for meth in ("manage_exits", "_cycle_impl", "allowed_dollars_v4", "place_maker_order_v4"):
            owner = next(c for c in k.__mro__ if meth in c.__dict__)
            self.assertIn(owner.__name__, ("ComputerOneDesk", "CappedComputerOneDesk", "V4Desk", "V3Desk"), meth)
        self.assertIs(next(c for c in k.__mro__ if "poll_maker_orders_v4" in c.__dict__), ec.RealisticV4Mixin)


if __name__ == "__main__":
    unittest.main()
