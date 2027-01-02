import importlib
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paper import entry_controls as ec
from paper import jan2_migration as mig
from paper.v4_computer_one import ComputerOneDesk
from paper.v4_computer_two import ComputerTwoDesk
from paper.v5_weather import V5WeatherNoDesk

G1 = "27JAN02SASWAS"
UNTIL = datetime(2027, 1, 31, tzinfo=timezone.utc)


def market(tk, **kw):
    m = {"ticker": tk, "event_ticker": "-".join(tk.split("-")[:2]), "title": tk,
         "status": "active", "yes_bid_dollars": "0.40", "yes_ask_dollars": "0.42"}
    m.update(kw)
    return m


def nba(i, game=G1, series=None):
    series = series or ["KXNBAPTS", "KXNBAAST", "KXNBAREB"][i % 3]
    return market(f"{series}-{game}-P{i}-10")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="entry_controls_"))
        self.stack = ExitStack()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.addCleanup(self.stack.close)
        self.now = datetime(2027, 1, 2, 18, 0, tzinfo=timezone.utc)
        for mod in ("paper.engine", "paper.v3_common", "paper.v4_common", "paper.v4_computer_one",
                    "paper.v4_computer_two", "paper.v5_weather", "paper.entry_controls", "paper.jan2_migration"):
            m = importlib.import_module(mod)
            if hasattr(m, "now_utc"):
                self.stack.enter_context(patch.object(m, "now_utc", side_effect=lambda: self.now))
        for name in ("computer_one", "computer_two", "v5_weather_no", "v5_weather_locked", "v5_favorites_hold"):
            d = self.tmp / "live" / name
            d.mkdir(parents=True)
            source = {"v5_weather_locked": "v5_weather_no", "v5_favorites_hold": "v5_weather_no"}.get(name, name)
            shutil.copy(ROOT / "live" / source / "paper.yaml", d / "paper.yaml")

    def home(self, name):
        return self.tmp / "live" / name

    def place(self, desk, m):
        g = m["ticker"].split("-")[1]
        return desk.place_maker_order_v4(m, "yes", 0.40, 10, 0.0, {}, {}, {"group_key": g + "|" + m["ticker"]})

    def fill(self, desk, order):
        o = desk.state["open_orders"].pop(order["order_id"])
        desk.record_buy(market(o["ticker"]), "yes", 0.40, 10, 0.0, meta={"group_key": o["group_key"]})
        desk._append("orders.jsonl", {"event": "FILL", "utc": self.now.isoformat(), "order_id": o["order_id"],
                                      "ticker": o["ticker"]})


class CapTests(Base):
    def setUp(self):
        super().setUp()
        self.d = ec.CappedComputerOneDesk(self.home("computer_one"))

    def test_per_game_across_prop_series(self):
        orders = [self.place(self.d, nba(i)) for i in range(3)]
        self.assertTrue(all(orders))
        self.fill(self.d, orders[0])
        self.assertIsNone(self.place(self.d, nba(3)))
        other = nba(4, "27JAN02BOSMIA")
        self.assertIsNotNone(self.place(self.d, other))
        c = self.d._counts()
        self.assertEqual(c["games"][G1], 3)
        self.assertEqual(c["total"], 4)

    def test_daily_cap_counts_fills_and_resting_and_persists(self):
        for i in range(10):
            o = self.place(self.d, nba(i, f"27JAN02G{i:02d}ABC"))
            self.assertIsNotNone(o)
            if i < 5:
                self.fill(self.d, o)
        self.assertIsNone(self.place(self.d, nba(20)))
        self.d._save()
        reloaded = ec.CappedComputerOneDesk(self.home("computer_one"))
        self.assertIsNone(self.place(reloaded, nba(21)))
        self.assertEqual(reloaded._counts()["total"], 10)

    def test_canceled_unfilled_order_releases_slot(self):
        for i in range(3):
            self.place(self.d, nba(i))
        self.assertIsNone(self.place(self.d, nba(3)))
        self.d.cancel_all_orders("max_age")
        self.assertEqual(self.d._counts()["total"], 0)
        self.assertIsNotNone(self.place(self.d, nba(4)))

    def test_eastern_midnight_resets_daily_but_not_game(self):
        # 04:59 UTC Jan 3 is 23:59 ET Jan 2.
        self.now = datetime(2027, 1, 3, 4, 59, tzinfo=timezone.utc)
        for i in range(10):
            game = G1 if i < 3 else f"27JAN02G{i:02d}ABC"
            o = self.place(self.d, nba(i, game))
            self.fill(self.d, o)
        self.assertEqual(self.d._counts()["day_et"], "2027-01-02")
        self.assertIsNone(self.place(self.d, nba(30, "27JAN03LALBOS")))
        self.now = datetime(2027, 1, 3, 5, 0, tzinfo=timezone.utc)
        self.assertEqual(self.d._counts()["total"], 0)
        self.assertIsNone(self.place(self.d, nba(31)))
        self.assertIsNotNone(self.place(self.d, nba(32, "27JAN03LALBOS")))

    def test_existing_over_cap_orders_are_preserved(self):
        from paper.v4_common import V4Desk
        for i in range(12):
            V4Desk.place_maker_order_v4(self.d, nba(i, G1 if i < 5 else f"27JAN02G{i:02d}ABC"),
                                       "yes", .4, 10, 0, {}, {}, {})
        before = json.loads(json.dumps(self.d.state["open_orders"]))
        self.assertIsNone(self.place(self.d, nba(40, "27JAN03LALBOS")))
        self.assertEqual(self.d.state["open_orders"], before)

    def test_closed_entries_still_count_and_sizing_unchanged(self):
        o = self.place(self.d, nba(0))
        self.fill(self.d, o)
        tk = o["ticker"]
        m = market(tk)
        self.d.sell_position(tk, self.d.state["positions"][tk], m, .1, "test")
        self.assertEqual(self.d._counts()["total"], 1)
        self.assertEqual(self.d._counts()["games"][G1], 1)
        kwargs = dict(min_frac=.005, max_frac=.025)
        self.assertEqual(self.d.allowed_dollars_v4(.02, G1 + "|X", **kwargs),
                         ComputerOneDesk.allowed_dollars_v4(self.d, .02, G1 + "|X", **kwargs))

    def test_unknown_game_is_blocked(self):
        self.assertIsNone(self.place(self.d, market("UNKNOWN-BAD")))


class PauseTests(Base):
    def run_paused(self, name):
        bases = {"computer_two": ComputerTwoDesk, "v5_weather_no": V5WeatherNoDesk}
        original = bases[name](self.home(name))
        tks = ["KXHIGHNY-27JAN02-B40", "KXHIGHCHI-27JAN02-B40", "KXHIGHMIA-27JAN02-B40"]
        for tk in tks:
            original.record_buy(market(tk), "yes", .40, 10, 0, meta={"group_key": tk})
        pending = self.place(original, market("KXHIGHNY-27JAN02-B50"))
        original._save()
        desk = ec.controlled(name, bases[name])(self.home(name))
        self.assertIsInstance(desk, ec.PausedEntriesMixin)

        markets = {
            tks[0]: market(tks[0], status="settled", settlement_value_dollars="1"),
            tks[1]: market(tks[1], yes_bid_dollars="0.10", yes_ask_dollars="0.12"),
            tks[2]: market(tks[2], yes_bid_dollars="0.90", yes_ask_dollars="0.92"),
        }
        # The pending order would fill immediately if the pause did not cancel it first.
        markets[pending["ticker"]] = market(pending["ticker"], yes_bid_dollars="0.30", yes_ask_dollars="0.35")
        desk.api = MagicMock()
        desk.api.calls = 0
        desk.api.get_markets_many.side_effect = lambda tickers: {
            tk: {"market": markets[tk], "url": "https://kalshi.com"} for tk in tickers if tk in markets}
        desk.api.list_series_many.return_value = {}
        desk._refresh_signals = MagicMock()
        desk._model_fair_side = lambda m, side: ((.01 if m["ticker"] == tks[1] else .9), {})

        with patch("paper.v4_computer_two.is_position_metar_dead", return_value=(False, "")),              patch("paper.v4_computer_two.is_outcome_locked_in", return_value=(False, "")),              patch("paper.v5_weather.v5.sync_claims"),              patch.object(V5WeatherNoDesk, "_scan_no", side_effect=AssertionError("paused scan")):
            rec = desk.run_cycle(UNTIL)

        self.assertEqual(desk.state["open_orders"], {})
        self.assertEqual(rec["pause_cancels"], 1)
        self.assertTrue(rec["entries_paused"])
        self.assertEqual(rec["fills"], 0)
        self.assertEqual(rec["placed"], 0)
        self.assertEqual(set(desk.state["positions"]), {tks[2]})
        trades = ec.read_jsonl(desk.dir_ledger / "trades.jsonl")
        self.assertEqual([t["type"] for t in trades], ["BUY", "BUY", "BUY", "SETTLE", "SELL"])
        orders = ec.read_jsonl(desk.dir_ledger / "orders.jsonl")
        self.assertEqual(orders[-1]["event"], "CANCEL")
        self.assertEqual(orders[-1]["reason"], "entries_paused")
        self.assertIsNone(self.place(desk, market("KXHIGHNY-27JAN02-B60")))
        saved = json.loads(desk.state_path.read_text())
        self.assertEqual(saved["open_orders"], {})

        with patch("paper.v5_weather.v5.sync_claims"):
            second = desk.run_cycle(UNTIL)
        self.assertEqual(second["pause_cancels"], 0)
        self.assertEqual(set(desk.state["positions"]), {tks[2]})

    def test_computer_two_pause_exits_and_settlement(self):
        self.run_paused("computer_two")

    def test_v5_weather_no_pause_exits_and_settlement(self):
        self.run_paused("v5_weather_no")

    def test_runner_applies_controls_and_removes_deleted_accounts(self):
        from paper import v3_runner, v5_common
        import publish_snapshot_v3
        import subprocess
        import types
        result = subprocess.run(
            [sys.executable, "-c", "import runpy,json; print(json.dumps(runpy.run_path('scripts/gha_loop.py')['ACCOUNTS']))"],
            cwd=ROOT, capture_output=True, text=True, check=True)
        gha_loop = types.SimpleNamespace(ACCOUNTS=json.loads(result.stdout.strip().splitlines()[-1]))
        accounts = ["computer_one", "favorites_big_bets", "v5_spreads_hold",
                    "computer_three"]  # Computer Three added Jan 2, 2027
        self.assertEqual(gha_loop.ACCOUNTS, accounts)
        deleted = set(mig.DELETED)
        self.assertFalse(deleted & {n for n, _ in v3_runner.PORTFOLIOS + v3_runner.V5_PORTFOLIOS})
        self.assertFalse(deleted & {n for n, _ in publish_snapshot_v3.BOTS})
        self.assertFalse(deleted & set(v5_common.V5_BATCH))
        with patch.object(v3_runner, "CODE", self.tmp),              patch.object(ec.CappedComputerOneDesk, "run_cycle", return_value={}) as c1,              patch.object(ec.PausedComputerTwoDesk, "run_cycle", return_value={}) as c2:
            self.assertTrue(v3_runner.run_one("computer_one", ComputerOneDesk, UNTIL)["ok"])
            self.assertTrue(v3_runner.run_one("computer_two", ComputerTwoDesk, UNTIL)["ok"])
            c1.assert_called_once()
            c2.assert_called_once()
        sentinel = object
        self.assertTrue(issubclass(ec.controlled("favorites_big_bets", sentinel), sentinel))  # realistic-fill wrapper, Jan 2


class MigrationTests(Base):
    def prepare(self):
        from paper.v5_weather import V5WeatherLockedDesk
        from paper.v5_favorites_hold import V5FavoritesHoldDesk
        c1 = ComputerOneDesk(self.home("computer_one"))
        tk = nba(0)["ticker"]
        c1.record_buy(market(tk), "yes", .4, 10, .1, meta={})
        self.place(c1, nba(1))
        c1._save()
        V5WeatherLockedDesk(self.home("v5_weather_locked"))
        fav = V5FavoritesHoldDesk(self.home("v5_favorites_hold"))
        fav.record_buy(market("KXNBAGAME-27JAN01SASWAS-SAS"), "yes", .4, 10, 0, meta={})
        fav._save()
        other = ComputerTwoDesk(self.home("computer_two"))
        other._save()
        cross = self.tmp / "live" / "v5_cross"
        cross.mkdir()
        (cross / "claims.json").write_text(json.dumps({
            "a": {"portfolio": "v5_favorites_hold"}, "b": {"portfolio": "v5_spreads_hold"}}))
        return c1

    def test_archive_reset_delete_and_idempotency(self):
        c1 = self.prepare()
        home = self.home("computer_one")
        before = mig.manifest(home)
        other_before = mig.manifest(self.home("computer_two"))
        mig.apply(self.tmp)
        archive = self.tmp / mig.RESET_ARCHIVE
        self.assertEqual(mig.manifest(archive / "live" / "computer_one"), before)
        readme = (archive / "README.md").read_text()
        self.assertIn("Final equity", readme)
        close = json.loads((archive / "closeout.json").read_text())
        self.assertEqual(close["open_positions"], 1)
        self.assertEqual(close["resting_orders"], 1)
        self.assertEqual(close["position_closeouts"][0]["closeout_value"], 4.0)
        st = json.loads((home / "state" / "portfolio.json").read_text())
        self.assertEqual((st["cash"], st["start_bankroll"], st["trade_seq"]), (1000, 1000, 0))
        self.assertEqual(st["positions"], {})
        self.assertEqual(st["open_orders"], {})
        self.assertEqual(ec.read_jsonl(home / "ledger" / "trades.jsonl"), [])
        self.assertFalse(any(p.is_file() for p in (home / "proof").rglob("*")))
        self.assertEqual((home / "paper.yaml").read_bytes(), (archive / "live/computer_one/paper.yaml").read_bytes())
        for name in mig.DELETED:
            self.assertFalse(self.home(name).exists())
            self.assertTrue((self.tmp / mig.DELETED_ARCHIVE / name / "state/portfolio.json").exists())
            self.assertTrue((self.tmp / mig.DELETED_ARCHIVE / name / "ledger").is_dir())
        claims = json.loads((self.tmp / "live/v5_cross/claims.json").read_text())
        self.assertEqual(set(claims), {"b"})
        self.assertEqual(mig.manifest(self.home("computer_two")), other_before)

        fresh = ec.CappedComputerOneDesk(home)
        self.assertEqual(fresh._counts()["total"], 0)
        self.place(fresh, nba(2))
        fresh._save()
        after = mig.manifest(home)
        mig.apply(self.tmp)
        self.assertEqual(mig.manifest(home), after)

    def test_failed_archive_does_not_erase_account(self):
        self.prepare()
        before = mig.manifest(self.home("computer_one"))
        with patch.object(mig, "verify_archive", side_effect=RuntimeError("bad archive")):
            with self.assertRaises(RuntimeError):
                mig.reset_computer_one(self.tmp)
        self.assertEqual(mig.manifest(self.home("computer_one")), before)


if __name__ == "__main__":
    unittest.main()
