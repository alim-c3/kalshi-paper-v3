import json, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from paper import v5_common as v5  # noqa: E402


class SizingTests(unittest.TestCase):
    def test_fixed_quarter_kelly_and_edge_proportional(self):
        small, d1 = v5.sized_fraction(0.765, 0.755, 0, None, 0.0)
        big, d2 = v5.sized_fraction(0.80, 0.75, 0, None, 0.0)
        self.assertEqual(d1["ramp_stage"], "fixed_quarter_kelly")
        self.assertAlmostEqual(d1["fair_shrunk"], 0.760)
        self.assertAlmostEqual(small, 0.25 * (0.5 * 0.010) / (1.0 - 0.755))
        self.assertAlmostEqual(big, 0.025)
        self.assertLess(small, big)
        self.assertLessEqual(big, 0.05)

    def test_clv_does_not_change_sizing(self):
        expected = 0.25 * (0.5 * 0.04) / (1.0 - 0.76)
        with tempfile.TemporaryDirectory() as d:
            desk = CapTests.Desk(d)
            led = Path(d) / "ledger"
            led.mkdir()
            for n, clv in ((0, None), (5, 1.0), (10, 1.5), (12, -0.5), (12, 0.0),
                           (20, 1.5), (25, -1.0), (25, None)):
                with self.subTest(n=n, clv=clv):
                    frac, det = v5.sized_fraction(0.80, 0.76, n, clv, 0.0)
                    self.assertEqual(det["kelly_mult"], 0.25)
                    self.assertEqual(det["ramp_stage"], "fixed_quarter_kelly")
                    self.assertAlmostEqual(frac, expected)
                    self.assertEqual(det["clv_n_settled"], n)
                    self.assertEqual(det["avg_clv_c"], clv)
                    dd, dd_det = v5.sized_fraction(0.80, 0.76, n, clv, 0.10)
                    self.assertAlmostEqual(dd, expected / 2)
                    self.assertTrue(dd_det["dd_halved"])
                    rows = [{"type": "SETTLE", "trade_id": str(i), "clv_kalshi_c": clv} for i in range(n)]
                    (led / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
                    stake, _, sd = v5.v5_stake(desk, 0.80, 0.76, "G")
                    self.assertAlmostEqual(stake, round(1000 * expected, 4))
                    self.assertEqual(sd["clv_n_settled"], n if clv is not None else 0)
                    self.assertEqual(sd["avg_clv_c"], clv if n else None)

    def test_minimum_fraction(self):
        frac, _ = v5.sized_fraction(0.501, 0.500, 0, None, 0.0)
        self.assertAlmostEqual(frac, 0.005)

    def test_clamp_and_drawdown(self):
        hi, _ = v5.sized_fraction(0.99, 0.80, 25, 3.0, 0.0)
        self.assertAlmostEqual(hi, 0.05)
        a, _ = v5.sized_fraction(0.80, 0.76, 0, None, 0.0)
        b, d = v5.sized_fraction(0.80, 0.76, 0, None, 0.10)
        self.assertTrue(d["dd_halved"])
        self.assertAlmostEqual(b, a / 2)

    def test_no_edge_no_stake(self):
        f, _ = v5.sized_fraction(0.70, 0.75, 0, None, 0.0)
        self.assertEqual(f, 0.0)

    def test_settled_clv_stats(self):
        with tempfile.TemporaryDirectory() as d:
            led = Path(d) / "ledger"
            led.mkdir()
            rows = [{"type": "BUY", "trade_id": "A", "clv_kalshi_c": 9},
                    {"type": "SETTLE", "trade_id": "A", "clv_kalshi_c": 2.0},
                    {"type": "SELL", "trade_id": "B", "clv_kalshi_c": -1.0},
                    {"type": "SETTLE", "trade_id": "C"}]
            (led / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            st = v5.settled_clv_stats(Path(d))
            self.assertEqual(st["n"], 2)
            self.assertAlmostEqual(st["avg_clv_c"], 0.5)


class CapTests(unittest.TestCase):
    class Desk:
        def __init__(self, root):
            self.root = root
            self.state = {"cash": 1000.0}
            self._group = 0.0
            self._open = 0.0
        def equity(self):
            return 1000.0
        def drawdown_pct(self):
            return 0.0
        def group_exposure(self, k):
            return self._group
        def open_exposure(self):
            return self._open

    def test_hundred_dollar_game_cap(self):
        with tempfile.TemporaryDirectory() as d:
            desk = self.Desk(d)
            desk._group = 80.0
            stake, frac, det = v5.v5_stake(desk, 0.99, 0.80, "G")
            self.assertLessEqual(stake, 20.0 + 1e-9)
            desk._group = 100.0
            stake, _, _ = v5.v5_stake(desk, 0.99, 0.80, "G")
            self.assertEqual(stake, 0.0)

    def test_open_exposure_cap_30pct(self):
        with tempfile.TemporaryDirectory() as d:
            desk = self.Desk(d)
            desk._open = 290.0
            stake, _, _ = v5.v5_stake(desk, 0.99, 0.80, "G")
            self.assertLessEqual(stake, 10.0 + 1e-9)

    def test_cross_v5_one_per_game(self):
        old = (v5.CROSS_DIR, v5.CLAIMS, v5.LOCK, v5.CONFLICT_LOG)
        with tempfile.TemporaryDirectory() as d:
            v5.CROSS_DIR = Path(d)
            v5.CLAIMS = Path(d) / "claims.json"
            v5.LOCK = Path(d) / "claims.lock"
            v5.CONFLICT_LOG = Path(d) / "conflicts.jsonl"
            try:
                ok1, _ = v5.try_claim("v5_favorites_hold", "26DEC30BOSDEN", "T1")
                ok2, why = v5.try_claim("v5_spreads_hold", "26DEC30BOSDEN", "T2")
                ok3, _ = v5.try_claim("v5_favorites_hold", "26DEC30BOSDEN", "T3")
            finally:
                v5.CROSS_DIR, v5.CLAIMS, v5.LOCK, v5.CONFLICT_LOG = old
        self.assertTrue(ok1)
        self.assertFalse(ok2)
        self.assertIn("v5_favorites_hold", why)
        self.assertTrue(ok3)


class RuleTests(unittest.TestCase):
    def test_edge_gate_and_20c_cap(self):
        self.assertEqual(v5.SANITY_EDGE_CAP, 0.20)
        from paper.v5_spreads_hold import MIN_EDGE, LO, HI
        self.assertEqual(MIN_EDGE, 0.02)
        self.assertEqual((LO, HI), (0.55, 0.80))
        from paper.v5_weather import load_whitelist
        wl = load_whitelist()
        self.assertEqual(wl["no_sleeve"]["min_edge"], 0.02)
        self.assertEqual(wl["no_sleeve"]["max_model_pyes"], 0.20)
        self.assertEqual(wl["no_sleeve"]["yes_mid_bands"], [[0.10, 0.60]])

    def test_favorites_band(self):
        from paper.v5_favorites_hold import MIN_PRICE, MAX_PRICE
        self.assertEqual((MIN_PRICE, MAX_PRICE), (0.60, 0.82))

    def test_no_take_profit_on_winners(self):
        import inspect
        from paper.v5_favorites_hold import V5FavoritesHoldDesk
        from paper.v5_spreads_hold import V5SpreadsHoldDesk
        for cls in (V5FavoritesHoldDesk, V5SpreadsHoldDesk):
            src = inspect.getsource(cls.manage_exits)
            self.assertNotIn("tp_target", src)
            self.assertNotIn("tp_cap", src)
            self.assertNotIn("trailing_stop", src)
        self.assertNotIn("tp_delta", (ROOT / "live/v5_spreads_hold/paper.yaml").read_text())

    def test_salvage_persistence(self):
        p = {}
        self.assertFalse(v5.update_persistence(p, 0.20, 0.22, 1000.0))
        self.assertFalse(v5.update_persistence(p, 0.20, 0.22, 1000.0 + 300))
        self.assertTrue(v5.update_persistence(p, 0.18, 0.22, 1000.0 + 600))
        # recovery resets the timer
        self.assertFalse(v5.update_persistence(p, 0.40, 0.22, 1000.0 + 700))
        self.assertNotIn("salvage_below_since_ts", p)
        self.assertFalse(v5.update_persistence(p, 0.01, 0.22, 2000.0))  # no live bid

    def test_no_flat_sizing_in_v5(self):
        for fn in ("paper/v5_weather.py", "paper/v5_spreads_hold.py", "paper/v5_favorites_hold.py"):
            src = (ROOT / fn).read_text()
            self.assertNotIn("_flat_dollars", src)
            self.assertNotIn("frac = 0.02", src)


if __name__ == "__main__":
    unittest.main()


class CorrectionTests(unittest.TestCase):
    def test_favorites_edge_floor_2c(self):
        from paper.v5_favorites_hold import MIN_EDGE
        self.assertEqual(MIN_EDGE, 0.02)

    def test_locked_wide_range(self):
        from paper.v5_weather import load_whitelist
        l = load_whitelist()["locked_sleeve"]
        self.assertEqual((l["min_side_price"], l["max_side_price"]), (0.70, 0.97))

    def test_band_report_is_reporting_only(self):
        with tempfile.TemporaryDirectory() as d:
            led = Path(d) / "ledger"
            led.mkdir()
            rows = [{"type": "BUY", "trade_id": "A", "price": 0.62, "cost_or_payout": 10.0},
                    {"type": "SETTLE", "trade_id": "A", "pnl": 5.0, "clv_kalshi_c": 1.0},
                    {"type": "BUY", "trade_id": "B", "price": 0.77, "cost_or_payout": 10.0},
                    {"type": "SETTLE", "trade_id": "B", "pnl": -10.0, "clv_kalshi_c": -2.0}]
            (led / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            rep = v5.band_report(Path(d), v5.SPORTS_BANDS)
            self.assertEqual(rep["60-65c"]["n"], 1)
            self.assertEqual(rep["75-80c"]["pnl"], -10.0)
