"""Focused unit tests for V4 Computer One & Computer Two."""
from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper import nba_model as nm
from paper.v4_common import evaluate_microstructure, fractional_kelly_frac
from paper.v4_computer_one import ComputerOneDesk
from paper.v4_computer_two import ComputerTwoDesk, is_position_metar_dead, sigma_kelly_penalty


class TestNbaMultiFactor(unittest.TestCase):
    def test_parse_kalshi_markets(self):
        m = {
            "ticker": "KXNBAPTS-26DEC23DETATL-DETPREED7-20",
            "event_ticker": "KXNBAPTS-26DEC23DETATL",
            "title": "Paul Reed: 20+ points",
            "floor_strike": 19.5,
            "strike_type": "greater",
        }
        p = nm.parse_kalshi_nba_market(m)
        self.assertIsNotNone(p)
        self.assertEqual(p["stat"], "pts")
        self.assertEqual(p["player_team"], "DET")
        self.assertEqual(p["opp_team"], "ATL")
        self.assertEqual(p["player_name"], "Paul Reed")
        self.assertEqual(p["threshold"], 20)
        self.assertEqual(p["group_key"], "26DEC23DETATL|DETPREED7")

    def test_projection_factors_and_monotonic_ladder(self):
        gamelog = [
            {"min": 32, "fga": 15, "fta": 5, "tov": 2, "pts": 22, "ast": 6, "reb": 7},
            {"min": 30, "fga": 14, "fta": 4, "tov": 2, "pts": 19, "ast": 5, "reb": 6},
            {"min": 34, "fga": 16, "fta": 6, "tov": 3, "pts": 25, "ast": 7, "reb": 8},
            {"min": 29, "fga": 13, "fta": 3, "tov": 1, "pts": 17, "ast": 4, "reb": 5},
            {"min": 31, "fga": 14, "fta": 5, "tov": 2, "pts": 21, "ast": 6, "reb": 6},
            {"min": 33, "fga": 15, "fta": 4, "tov": 2, "pts": 20, "ast": 5, "reb": 7},
        ]
        proj_base = nm.project_player_stat(
            gamelog, "pts", position="G",
            team_pace=100.0, opp_pace=102.0, league_pace=98.0,
            opp_pts_against=118.0, league_pts_against=113.0,
            rest_days=1,
        )
        proj_b2b = nm.project_player_stat(
            gamelog, "pts", position="G",
            team_pace=100.0, opp_pace=102.0, league_pace=98.0,
            opp_pts_against=118.0, league_pts_against=113.0,
            rest_days=0,
        )
        proj_out = nm.project_player_stat(gamelog, "pts", injury_status="Out")
        self.assertTrue(proj_base["playable"])
        self.assertFalse(proj_out["playable"])
        self.assertGreater(proj_base["pace_factor"], 1.0)
        self.assertGreater(proj_base["matchup_factor"], 1.0)
        self.assertLess(proj_b2b["mu"], proj_base["mu"])

        # Ladder monotonicity across strikes 10+, 15+, 20+, 25+, 30+
        probs = [nm.neg_binom_ge(k, proj_base["mu"], proj_base["var"]) for k in (10, 15, 20, 25, 30)]
        for a, b in zip(probs, probs[1:]):
            self.assertGreater(a, b)
        self.assertGreater(probs[0], 0.80)
        self.assertLess(probs[-1], 0.40)


class TestMicrostructureAndKelly(unittest.TestCase):
    def test_microstructure_imbalance_veto(self):
        # Heavy opposing side -> imbalance < -0.35
        ob = {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "30.00"], ["0.3900", "20.00"]],
                "no_dollars": [["0.5900", "200.00"], ["0.5800", "150.00"]],
            }
        }
        ok, reason, _ = evaluate_microstructure(ob, "yes", 0.40, 10)
        self.assertFalse(ok)
        self.assertIn("micro_imbalance", reason)

    def test_microstructure_thin_depth_veto(self):
        # Balanced imbalance, but side_within2c = 15 < max(25, 2*10)
        ob = {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "10.00"], ["0.3900", "5.00"]],
                "no_dollars": [["0.5900", "12.00"]],
            }
        }
        ok, reason, _ = evaluate_microstructure(ob, "yes", 0.40, 10)
        self.assertFalse(ok)
        self.assertIn("micro_thin_depth", reason)

    def test_microstructure_pass(self):
        ob = {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "60.00"], ["0.3900", "40.00"]],
                "no_dollars": [["0.5900", "50.00"], ["0.5800", "40.00"]],
            }
        }
        ok, reason, bd = evaluate_microstructure(ob, "yes", 0.40, 20)
        self.assertTrue(ok, reason)
        self.assertGreaterEqual(bd["side_within2c_qty"], 40.0)

    def test_fractional_kelly_and_sigma_penalty(self):
        f_main, f_star, edge = fractional_kelly_frac(0.60, 0.50, kelly_mult=0.35, min_frac=0.005, max_frac=0.025)
        self.assertGreater(edge, 0.09)
        self.assertGreater(f_star, 0.15)
        self.assertEqual(f_main, 0.025)  # clamped to max 2.5%

        f_small, _, _ = fractional_kelly_frac(0.55, 0.50, kelly_mult=0.25, min_frac=0.005, max_frac=0.025)
        self.assertGreaterEqual(f_small, 0.005)
        self.assertLessEqual(f_small, 0.025)

        self.assertEqual(sigma_kelly_penalty({"sigma": 2.0}, "F"), 1.0)
        self.assertEqual(sigma_kelly_penalty({"sigma": 4.0}, "F"), 0.5)


class TestV4CapsAndExits(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="v4_test_"))
        for name in ("computer_one", "computer_two"):
            dst = self.tmp / name
            dst.mkdir(parents=True, exist_ok=True)
            shutil.copy(CODE / "live" / name / "paper.yaml", dst / "paper.yaml")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_caps_group_underdog_open_and_dd_throttle(self):
        desk = ComputerTwoDesk(home_dir=self.tmp / "computer_two")
        # 3% group cap ($30 on $1,000)
        desk.state["cash"] = 978.0
        desk.state["positions"]["T1"] = {"cost": 22.0, "mark_value": 22.0, "group_key": "KXHIGHNY|2026-12-23", "sleeve": "main"}
        dollars, _ = desk.allowed_dollars_v4(0.025, "KXHIGHNY|2026-12-23", min_frac=0.005, max_frac=0.025)
        self.assertAlmostEqual(dollars, 8.0, places=2)

        # 15% underdog sleeve cap ($150 on $1,000)
        desk.state["cash"] = 833.0
        desk.state["positions"]["U1"] = {"cost": 145.0, "mark_value": 145.0, "group_key": "KXHIGHCHI|2026-12-23", "sleeve": "underdog"}
        dollars_u, _ = desk.allowed_dollars_v4(0.015, "KXHIGHMIA|2026-12-23", min_frac=0.005, max_frac=0.015, sleeve="underdog", sleeve_max_frac=0.15)
        self.assertAlmostEqual(dollars_u, 5.0, places=2)

        # 30% total open exposure cap ($300 on $1,000)
        desk.state["cash"] = 708.0
        desk.state["positions"]["M2"] = {"cost": 125.0, "mark_value": 125.0, "group_key": "KXHIGHLAX|2026-12-23", "sleeve": "main"}
        # total open = 22 + 145 + 125 = 292 -> rem_open = 8
        dollars_open, _ = desk.allowed_dollars_v4(0.025, "KXHIGHPHX|2026-12-23", min_frac=0.005, max_frac=0.025)
        self.assertAlmostEqual(dollars_open, 8.0, places=2)

        # 10% drawdown throttle -> caps per-bet at 1%
        desk.state["peak_equity"] = 1000.0
        desk.state["cash"] = 700.0
        desk.state["positions"] = {"P1": {"cost": 150.0, "mark_value": 150.0, "group_key": "G1", "sleeve": "main"}}
        # equity = 850 -> DD = 15% >= 10%
        self.assertTrue(desk.is_dd_throttled())
        dollars_dd, eff_dd = desk.allowed_dollars_v4(0.025, "G2", min_frac=0.005, max_frac=0.025)
        self.assertEqual(eff_dd, 0.01)
        self.assertAlmostEqual(dollars_dd, 8.5, places=2)

    def test_c1_hold_to_settlement_and_fair_collapse(self):
        desk = ComputerOneDesk(home_dir=self.tmp / "computer_one")
        tk_win = "KXNBAPTS-26DEC23DETATL-DETPREED7-10"
        tk_lose = "KXNBAPTS-26DEC23DETATL-DETPREED7-20"
        desk.state["positions"][tk_win] = {
            "trade_id": "C1-0001", "ticker": tk_win, "title": "Paul Reed: 10+ points",
            "url": "https://kalshi.com", "side": "yes", "contracts": 20, "price": 0.45,
            "cost": 9.10, "mark_value": 18.40, "group_key": "G1",
        }
        desk.state["positions"][tk_lose] = {
            "trade_id": "C1-0002", "ticker": tk_lose, "title": "Paul Reed: 20+ points",
            "url": "https://kalshi.com", "side": "yes", "contracts": 20, "price": 0.25,
            "cost": 5.05, "mark_value": 2.00, "group_key": "G1",
        }
        desk.api.get_markets_many = MagicMock(return_value={
            tk_win: {"market": {"ticker": tk_win, "status": "open", "yes_bid_dollars": "0.92", "yes_ask_dollars": "0.94"}},
            tk_lose: {"market": {"ticker": tk_lose, "status": "open", "yes_bid_dollars": "0.10", "yes_ask_dollars": "0.14"}},
        })
        # Winner has high fair (0.90) -> must NOT take profit; loser collapsed to 0.02 -> salvage
        desk._fair_for_market = MagicMock(side_effect=[
            (0.02, {}, {"playable": False}),  # for tk_lose or tk_win depending on order
        ])
        def _fake_fair(m, side):
            if m["ticker"] == tk_win:
                return 0.90, {}, {"playable": True}
            return 0.02, {}, {"playable": False}
        desk._fair_for_market = _fake_fair
        res = desk.manage_exits()
        self.assertEqual(res["salvage_exits"], 1)
        self.assertIn(tk_win, desk.state["positions"])      # winner HELD to settlement!
        self.assertNotIn(tk_lose, desk.state["positions"])  # fair < 0.05 salvaged!

    def test_c2_metar_dead_and_no_mechanical_tp(self):
        desk = ComputerTwoDesk(home_dir=self.tmp / "computer_two")
        tk_win = "KXHIGHNY-26DEC23-B45.5"
        tk_dead = "KXHIGHNY-26DEC23-B41.5"
        desk.state["positions"][tk_win] = {
            "trade_id": "C2-0001", "ticker": tk_win, "title": "NYC 45-46",
            "url": "https://kalshi.com", "side": "yes", "contracts": 20, "price": 0.12,
            "cost": 2.45, "mark_value": 10.00, "group_key": "KXHIGHNY|2026-12-23", "sleeve": "underdog",
        }
        desk.state["positions"][tk_dead] = {
            "trade_id": "C2-0002", "ticker": tk_dead, "title": "NYC 41-42",
            "url": "https://kalshi.com", "side": "yes", "contracts": 20, "price": 0.12,
            "cost": 2.45, "mark_value": 1.00, "group_key": "KXHIGHNY|2026-12-23", "sleeve": "underdog",
        }
        sig = {"lead_days": 0, "unit": "F", "obs": {"obs_max": 45.2}, "local_hour": 13.0, "t_peak_local": 14.0, "current_temp": 45.0}
        m_win = {"ticker": tk_win, "status": "open", "strike_type": "between", "floor_strike": 44.5, "cap_strike": 46.5, "yes_bid_dollars": "0.50", "yes_ask_dollars": "0.55"}
        m_dead = {"ticker": tk_dead, "status": "open", "strike_type": "between", "floor_strike": 40.5, "cap_strike": 42.5, "yes_bid_dollars": "0.05", "yes_ask_dollars": "0.08"}
        self.assertTrue(is_position_metar_dead(desk.state["positions"][tk_dead], m_dead, sig)[0])
        self.assertFalse(is_position_metar_dead(desk.state["positions"][tk_win], m_win, sig)[0])

        desk.api.get_markets_many = MagicMock(return_value={
            tk_win: {"market": m_win},
            tk_dead: {"market": m_dead},
        })
        desk._model_fair_side = lambda m, side: (0.48 if m["ticker"] == tk_win else 0.0, sig)
        res = desk.manage_exits()
        self.assertEqual(res["metar_dead_exits"], 1)
        self.assertIn(tk_win, desk.state["positions"])      # 4.2x winner HELD (no 2.5x half-sale, no TP)!
        self.assertNotIn(tk_dead, desk.state["positions"])  # METAR-dead salvaged!


if __name__ == "__main__":
    unittest.main()
