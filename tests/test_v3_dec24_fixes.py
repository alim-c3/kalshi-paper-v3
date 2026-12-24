"""Dec 24 fixes: v3_weather >= 25c entry floor, and underdog hold-to-settlement journal."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper import weather_model as wm
from paper.v3_underdog_weather import V3UnderdogWeatherDesk
from paper.v3_weather import V3_WEATHER_MIN_ENTRY_PRICE, V3WeatherDesk
from paper.v4_computer_two import ComputerTwoDesk

DAY = date(2026, 12, 24)
SERIES = "KXHIGHTSEA"


def _market(bid: float, ask: float, ticker: str = "KXHIGHTSEA-26DEC24-B46.5") -> dict:
    return {
        "ticker": ticker,
        "event_ticker": "KXHIGHTSEA-26DEC24",
        "title": "Seattle high 46-47",
        "status": "active",
        "strike_type": "between",
        "floor_strike": 46,
        "cap_strike": 47,
        "yes_bid_dollars": f"{bid:.4f}",
        "yes_ask_dollars": f"{ask:.4f}",
        "no_bid_dollars": f"{1 - ask:.4f}",
        "no_ask_dollars": f"{1 - bid:.4f}",
        "open_interest_fp": "800",
        "volume_fp": "800",
        "close_time": (datetime.now(timezone.utc) + timedelta(hours=6)).isoformat(),
    }


def _signal() -> dict:
    return {
        "lead_days": 0,
        "local_hour": 11.0,
        "unit": "F",
        "obs": {},
        "dist": {"ok": True, "n_sources": 3, "prob_between": lambda lo, hi: 0.40},
    }


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v3_dec24_"))
        for name in ("v3_weather", "v3_underdog_weather", "computer_two"):
            dst = self.tmp / name
            dst.mkdir(parents=True)
            shutil.copy(CODE / "live" / name / "paper.yaml", dst / "paper.yaml")
        # Simulate the v3-state restore, which puts back the old 0.08 floor.
        y = self.tmp / "v3_weather" / "paper.yaml"
        y.write_text(y.read_text().replace("min_price: 0.25", "min_price: 0.08"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prep(self, desk):
        desk.signals = {(SERIES, DAY): _signal()}
        desk.api = type("Api", (), {"get": staticmethod(lambda *a, **k: ({}, ""))})()
        return desk


class TestV3WeatherFloor(_Base):
    def _scan(self, desk, bid, ask):
        with patch.object(wm, "bucket_prob", return_value=0.40), \
             patch("paper.v3_weather.upper_tail_peak_guard", return_value=(False, "")):
            return desk.scan({SERIES: [_market(bid, ask)]})

    def test_constant(self):
        self.assertEqual(V3_WEATHER_MIN_ENTRY_PRICE, 0.25)

    def test_rejects_below_25c_even_with_stale_yaml(self):
        desk = self._prep(V3WeatherDesk(home_dir=self.tmp / "v3_weather"))
        self.assertEqual(float(desk.w.get("min_price")), 0.08)
        # maker limit = bid + 1c = 0.18
        out = self._scan(desk, 0.17, 0.20)
        self.assertEqual(out["placed"], 0)
        self.assertEqual(desk.state["open_orders"], {})

    def test_allows_25c_and_above(self):
        desk = self._prep(V3WeatherDesk(home_dir=self.tmp / "v3_weather"))
        out = self._scan(desk, 0.24, 0.27)  # limit 0.25
        self.assertEqual(out["placed"], 1)
        order = next(iter(desk.state["open_orders"].values()))
        self.assertAlmostEqual(float(order["limit_price"]), 0.25)

        desk2_dir = self.tmp / "v3_weather"
        desk2 = self._prep(V3WeatherDesk(home_dir=desk2_dir))
        out2 = self._scan(desk2, 0.29, 0.32)  # limit 0.30
        self.assertGreaterEqual(out2["placed"], 1)

    def test_resting_cheap_order_cancelled_not_filled_positions_untouched(self):
        desk = self._prep(V3WeatherDesk(home_dir=self.tmp / "v3_weather"))
        desk.state["open_orders"]["ORD-1"] = {
            "order_id": "ORD-1", "ticker": "KXHIGHTSEA-26DEC24-B46.5", "side": "yes",
            "contracts": 10, "limit_price": 0.12, "queue_ahead": 0.0,
            "placed_utc": datetime.now(timezone.utc).isoformat(), "group_key": "KXHIGHTSEA|2026-12-24",
            "tier_pct": 0.01, "estimate": 0.4, "entry_edge": 0.1, "last_volume": 800,
        }
        desk.state["positions"]["KXHIGHDEN-26DEC24-B46.5"] = {
            "ticker": "KXHIGHDEN-26DEC24-B46.5", "side": "yes", "price": 0.08, "contracts": 125, "cost": 10.0,
        }
        m = _market(0.11, 0.12)
        desk.api = type("Api", (), {"get_markets_many": staticmethod(lambda tks: {m["ticker"]: {"market": m, "url": ""}})})()
        fills, cancels = desk.process_orders()
        self.assertEqual(fills, 0)
        self.assertEqual(cancels, 1)
        self.assertEqual(desk.state["open_orders"], {})
        self.assertIn("KXHIGHDEN-26DEC24-B46.5", desk.state["positions"])

    def test_underdog_weather_still_allows_cheap_yes(self):
        desk = self._prep(V3UnderdogWeatherDesk(home_dir=self.tmp / "v3_underdog_weather"))
        desk._dead_tail_watch = lambda by_series: 0
        with patch.object(wm, "bucket_prob", return_value=0.18), \
             patch("paper.v3_underdog_weather.upper_tail_peak_guard", return_value=(False, "")), \
             patch("paper.v3_weather.upper_tail_peak_guard", return_value=(False, "")):
            out = desk.scan({SERIES: [_market(0.11, 0.13)]})  # limit 0.12
        placed = [o for o in desk.state["open_orders"].values()]
        self.assertTrue(placed, out)
        self.assertLess(float(placed[0]["limit_price"]), 0.25)

    def test_computer_two_config_unchanged(self):
        desk = ComputerTwoDesk(home_dir=self.tmp / "computer_two")
        self.assertNotEqual(desk.name, "v3_weather")
        self.assertLess(float(desk.w.get("main_min_price", 0.15)), 0.25)
        self.assertLess(float((desk.cfg.get("underdog") or {}).get("min_entry_price", 0.02)), 0.25)


class TestUnderdogHoldSettlement(_Base):
    def _desk_with_seattle(self, result: str, payout: float):
        desk = V3UnderdogWeatherDesk(home_dir=self.tmp / "v3_underdog_weather")
        desk.state["ud_journal"]["UW3-0003"] = {
            "trade_id": "UW3-0003", "ticker": "KXHIGHTSEA-26DEC23-B46.5", "side": "yes",
            "entry_price": 0.12, "orig_contracts": 82, "orig_cost": 9.9916,
            "peak_bid": 0.99, "partial_exit_price": 0.9, "partial_exit_contracts": 41,
            "hold_to_settlement_pnl": None, "hold_settle_per_contract": None, "done": False,
        }
        desk.state["closed"].append({
            "trade_id": "UW3-0003", "ticker": "KXHIGHTSEA-26DEC23-B46.5", "side": "yes",
            "price": 0.12, "contracts": 41, "payout": payout, "result": result,
            "early_exit": False, "exit_reason": "settlement",
        })
        desk.settle_and_mark()
        return desk.state["ud_journal"]["UW3-0003"]

    def test_yes_win_uses_one_dollar(self):
        e = self._desk_with_seattle("yes", 41.0)
        self.assertEqual(e["hold_settle_per_contract"], 1.0)
        self.assertAlmostEqual(e["hold_to_settlement_pnl"], 72.0084, places=4)
        self.assertTrue(e["done"])

    def test_yes_loss_uses_zero(self):
        e = self._desk_with_seattle("no", 0.0)
        self.assertEqual(e["hold_settle_per_contract"], 0.0)
        self.assertAlmostEqual(e["hold_to_settlement_pnl"], -9.9916, places=4)

    def test_fallback_payout_when_result_missing(self):
        e = self._desk_with_seattle("", 41.0)
        self.assertEqual(e["hold_settle_per_contract"], 1.0)
        self.assertAlmostEqual(e["hold_to_settlement_pnl"], 72.0084, places=4)


if __name__ == "__main__":
    unittest.main()
