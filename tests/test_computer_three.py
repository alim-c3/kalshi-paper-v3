"""Computer Three rule tests (Jan 2, 2027)."""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paper import computer_three as c3  # noqa: E402


def test_blend_70_30():
    assert abs(c3.blend(0.60, 0.50) - 0.57) < 1e-9
    assert abs(c3.blend(0.30, 0.50) - 0.36) < 1e-9


def test_sharp_weighting_prefers_sharp_books():
    eq = c3.weighted_fair({"DraftKings": 0.50, "FanDuel": 0.50, "BetRivers": 0.50})
    assert abs(eq - 0.50) < 1e-9
    w = c3.weighted_fair({"Pinnacle": 0.60, "FanDuel": 0.50, "BetMGM": 0.50})
    plain = (0.60 + 0.50 + 0.50) / 3
    assert w > plain  # Pinnacle pulls the consensus toward itself
    assert c3.BOOK_WEIGHTS["Pinnacle"] > c3.BOOK_WEIGHTS["bet365"] > c3.BOOK_WEIGHTS["FanDuel"]


def test_edge_gate():
    ok, why, edge = c3.edge_gate(0.55, 0.50)
    assert ok and why == "ok" and edge >= 0.02
    ok, why, _ = c3.edge_gate(0.515, 0.50)
    assert not ok and why == "edge_below_2c"
    ok, why, edge = c3.edge_gate(0.75, 0.50)
    assert not ok and why == "sanity_edge_gt_20c" and edge > 0.20
    # taker fee is higher, so the same prices can fail the taker gate
    fair = 0.50 + c3.fee_per_contract(0.50, False) + 0.021
    assert c3.edge_gate(fair, 0.50, taker=False)[0]
    assert not c3.edge_gate(fair, 0.50, taker=True)[0]
    assert c3.fee_per_contract(0.5, True) > c3.fee_per_contract(0.5, False)


def test_price_universe_skips_longshots():
    assert not c3.price_ok(0.19)
    assert c3.price_ok(0.20) and c3.price_ok(0.90)
    assert not c3.price_ok(0.91)


def test_dampener():
    frac = 0.04
    assert c3.dampen(frac, 0.03)[0] == frac
    assert c3.dampen(frac, 0.05)[0] == frac
    mid = c3.dampen(frac, 0.125)[0]
    assert abs(mid - (frac + (0.005 - frac) * 0.5)) < 1e-9
    assert abs(c3.dampen(frac, 0.20)[0] - 0.005) < 1e-9
    assert abs(c3.dampen(frac, 0.35)[0] - 0.005) < 1e-9
    assert c3.dampen(frac, 0.08)[0] > c3.dampen(frac, 0.15)[0]


def test_sizing_quarter_kelly_clamped_and_drawdown_halved():
    frac, det = c3.stake_fraction(0.60, 0.52, 0.01, 0.0)
    assert 0.005 <= frac <= 0.05
    big, _ = c3.stake_fraction(0.80, 0.40, 0.0, 0.0)
    assert big <= 0.05 + 1e-12
    halved, det2 = c3.stake_fraction(0.60, 0.52, 0.01, 0.10)
    assert det2["dd_halved"] and abs(halved - frac / 2) < 1e-9
    damped, _ = c3.stake_fraction(0.60, 0.52, 0.20, 0.0)
    assert damped <= frac


def test_lag_signal():
    now = 10_000.0
    hist = [{"ts": now - 1200, "book": 0.50, "mid": 0.50}]
    lag, bm, km = c3.lag_signal(hist, now, "yes", 0.53, 0.505)
    assert lag and abs(bm - 0.03) < 1e-9
    lag, _, _ = c3.lag_signal(hist, now, "yes", 0.53, 0.525)  # Kalshi followed
    assert not lag
    lag, _, _ = c3.lag_signal(hist, now, "no", 0.47, 0.495)  # books moved toward NO, Kalshi didn't
    assert lag
    old = [{"ts": now - 3600, "book": 0.50, "mid": 0.50}]
    assert not c3.lag_signal(old, now, "yes", 0.55, 0.50)[0]  # outside 30 min
    assert not c3.lag_signal([], now, "yes", 0.55, 0.50)[0]


def test_no_opposing_legs():
    A, B = "Team A", "Team B"
    ml_yes_a = {"kind": "moneyline", "yes_team": A, "side": "yes"}
    ml_yes_b = {"kind": "moneyline", "yes_team": B, "side": "yes"}
    ml_no_a = {"kind": "moneyline", "yes_team": A, "side": "no"}
    sp_yes_a = {"kind": "spread", "yes_team": A, "side": "yes"}
    sp_no_b = {"kind": "spread", "yes_team": B, "side": "no"}
    sp_no_a = {"kind": "spread", "yes_team": A, "side": "no"}
    assert c3.legs_oppose(ml_yes_a, ml_yes_b)
    assert c3.legs_oppose(ml_yes_a, ml_no_a)
    assert c3.legs_oppose(sp_no_a, sp_no_b)
    assert not c3.legs_oppose(ml_yes_a, sp_yes_a)
    assert not c3.legs_oppose(ml_no_a, ml_yes_b)  # NO A == backing B
    assert not c3.legs_oppose(sp_yes_a, sp_no_b)  # NO B backs A
    over = {"kind": "total", "yes_team": "OVER", "side": "yes"}
    under = {"kind": "total", "yes_team": "OVER", "side": "no"}
    assert c3.legs_oppose(over, under)
    assert not c3.legs_oppose(over, dict(over))
    assert not c3.legs_oppose(over, ml_yes_a)


def test_daily_stop():
    assert not c3.daily_stop_hit(1000, 951)
    assert c3.daily_stop_hit(1000, 950)
    assert c3.daily_stop_hit(1000, 900)


def test_salvage_requires_low_fair_live_bid_and_10_minutes():
    p = {}
    assert not c3.salvage_ready(p, 0.10, 0.05, 0.0)
    assert not c3.salvage_ready(p, 0.10, 0.05, 599.0)
    assert c3.salvage_ready(p, 0.10, 0.05, 600.0)
    p = {}
    assert not c3.salvage_ready(p, 0.10, 0.01, 0.0)  # bid below 2c
    assert "c3_salvage_since_ts" not in p
    p = {}
    assert not c3.salvage_ready(p, 0.10, 0.05, 0.0)
    assert not c3.salvage_ready(p, 0.30, 0.05, 700.0)  # fair recovered resets timer
    assert "c3_salvage_since_ts" not in p
    p = {}
    assert not c3.salvage_ready(p, 0.12, 0.05, 0.0)  # fair must be below 12%


def _desk(tmp_path):
    d = c3.ComputerThreeDesk(home_dir=tmp_path)
    return d


def test_caps_and_no_take_profit_paths(tmp_path):
    d = _desk(tmp_path)
    gk = "27JAN02BOSPOR"
    d.state["positions"]["KXNBASPREAD-27JAN02BOSPOR-BOS2"] = {
        "ticker": "KXNBASPREAD-27JAN02BOSPOR-BOS2", "group_key": gk, "cost": 60.0, "side": "yes",
        "kind": "spread", "yes_team": "Boston Celtics", "contracts": 100, "price": 0.6}
    d.state["open_orders"]["o1"] = {
        "ticker": "KXNBATOTAL-27JAN02BOSPOR-220", "group_key": gk, "cost_est": 40.0, "side": "yes",
        "kind": "total", "yes_team": "OVER"}
    assert len(d._game_legs(gk)) == 2
    assert abs(d._game_cost(gk) - 100.0) < 1e-9  # $100 per game reached
    assert abs(d.max_open_exposure_dollars() - 0.30 * d.equity()) < 0.01
    src = (ROOT / "paper" / "computer_three.py").read_text()
    assert "try_claim" not in src  # independent of other accounts
    assert "tp_cap" not in src and "take_profit" not in src


def test_daily_stop_blocks_entries_for_rest_of_day(tmp_path):
    d = _desk(tmp_path)
    d.reset_day_if_needed()
    assert not d._daily_stop()
    d.state["cash"] = 940.0
    assert d._daily_stop()
    d.state["cash"] = 1000.0  # recovery does not lift the stop the same ET day
    assert d._daily_stop()


def test_scorecard_live_gate(tmp_path):
    led = tmp_path / "ledger"
    led.mkdir(parents=True)
    (tmp_path / "state").mkdir()
    (tmp_path / "state" / "portfolio.json").write_text(json.dumps({"closed": []}))
    rows = []
    for i in range(50):
        rows.append({"type": "BUY", "trade_id": f"T{i}", "price": 0.5, "cost_or_payout": 10})
        rows.append({"type": "SETTLE", "trade_id": f"T{i}", "pnl": 1.0, "clv_kalshi_c": 1.5, "clv_books_c": 1.0})
    (led / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    sc = c3.scorecard(tmp_path)
    assert sc["settled_clv_n"] == 50 and sc["live_gate"] is True
    rows_small = rows[: 2 * 49]
    (led / "trades.jsonl").write_text("\n".join(json.dumps(r) for r in rows_small) + "\n")
    assert c3.scorecard(tmp_path)["live_gate"] is False
