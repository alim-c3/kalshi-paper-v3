import json
import runpy
import shutil
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from paper import archive_jan2 as arc
from paper import entry_controls as ec
from paper import portfolio_archive as pa
from paper import v3_runner
from paper.v4_computer_two import ComputerTwoDesk
from paper.v5_weather import V5WeatherNoDesk
import publish_snapshot_v3 as pub


class ArchiveJan2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="archive_jan2_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.cfg = pa.config()
        cfg_path = self.tmp / "config.json"
        cfg_path.write_text(json.dumps(self.cfg))
        self.cfg_path = cfg_path
        for obj, attr, value in [
            (pa, "ROOT", self.tmp), (pa, "CONFIG", cfg_path),
            (pub, "ROOT", self.tmp), (v3_runner, "CODE", self.tmp),
        ]:
            self.stack.enter_context(patch.object(obj, attr, value))
        shutil.copytree(ROOT / "archives_static", self.tmp / "archives_static")
        for name, cls in [("computer_two", ComputerTwoDesk), ("v5_weather_no", V5WeatherNoDesk)]:
            home = self.tmp / "live" / name
            home.mkdir(parents=True)
            shutil.copy(ROOT / "live" / name / "paper.yaml", home / "paper.yaml")
            d = cls(home_dir=home)
            d.record_buy({"ticker": "KXHIGHNY-27JAN02-B40", "event_ticker": "KXHIGHNY-27JAN02",
                          "title": "test", "status": "active"},
                         "yes", .40, 10, 0, meta={"group_key": "test"})
            d._save()
        self.finalize = arc.finalize
        self.stack.enter_context(patch.object(arc, "finalize", side_effect=lambda root=None: self.finalize(self.tmp)))

    def flatten(self, name):
        p = self.tmp / "live" / name / "state" / "portfolio.json"
        st = json.loads(p.read_text())
        st["positions"] = {}
        st["open_orders"] = {}
        p.write_text(json.dumps(st))

    def run_main(self, on_run=None):
        seen = {}
        def fake(name, cls, until):
            seen[name] = (ec.controlled(name, cls), until.isoformat())
            if on_run:
                on_run(name)
            return {"account": name, "ok": True, "secs": 0}
        with patch.object(v3_runner, "run_one", side_effect=fake), \
             patch.object(pub, "sync_once", return_value=True), \
             patch.object(sys, "argv", ["v3_runner", "--once"]), \
             patch("fcntl.flock"), patch("builtins.print"):
            self.assertEqual(v3_runner.main(), 0)
        return seen

    def accounts(self):
        return {a["key"]: a for a in pub.build_snapshot()["accounts"]}

    def loop(self):
        g = runpy.run_path(str(ROOT / "scripts" / "gha_loop.py"))
        g["persist"].__globals__["ROOT"] = self.tmp
        return g

    def test_open_accounts_hidden_and_managed_without_entries(self):
        seen = self.run_main()
        self.assertEqual(set(seen), {"computer_one", "computer_two", "favorites_big_bets",
                                     "v5_weather_no", "v5_spreads_hold", "computer_three"})
        self.assertTrue(issubclass(seen["computer_two"][0], ec.PausedComputerTwoDesk))  # realistic-fill wrapper, Jan 2
        self.assertTrue(issubclass(seen["v5_weather_no"][0], ec.PausedV5WeatherNoDesk))  # realistic-fill wrapper, Jan 2
        self.assertEqual(seen["computer_two"][1], "2027-01-31T23:59:00-05:00")
        self.assertTrue(issubclass(seen["computer_one"][0], ec.CappedComputerOneDesk))  # realistic-fill wrapper, Jan 2
        snap = pub.build_snapshot()
        ac = {a["key"]: a for a in snap["accounts"]}
        for n in arc.ACCOUNTS:
            self.assertTrue(ac[n]["archived"])
            self.assertTrue(ac[n]["archive_pending"])
            self.assertFalse(ac[n]["can_take_new_bets"])
            self.assertEqual(len(ac[n]["open_positions"]), 1)
            self.assertFalse((self.tmp / arc.REL / n).exists())
        self.assertIn("computer_two", self.loop()["active_accounts"]())
        self.assertIn("v5_weather_no", self.loop()["active_accounts"]())

    def staged(self):
        """Run persist up to the point where it creates the remote state worktree."""
        g = self.loop()
        gl = g["persist"].__globals__
        stage = self.tmp / "stage"
        shutil.rmtree(stage, ignore_errors=True)
        for rel in __import__("paper.jan2_migration", fromlist=["ARCHIVES"]).ARCHIVES:
            (self.tmp / rel).mkdir(parents=True, exist_ok=True)
        class Done(Exception):
            pass
        def stop(*args, **kwargs):
            raise Done()
        with patch.dict(gl, {"STAGE": stage, "WT": self.tmp / "wt", "git": stop}):
            with self.assertRaises(Done):
                g["persist"](1, "start", [], {}, "OK")
        return stage

    def test_freeze_each_account_when_flat_and_restore_latest(self):
        stage = self.staged()
        for n in arc.ACCOUNTS:
            self.assertTrue((stage / "live" / n / "state" / "portfolio.json").exists())

        self.run_main(on_run=lambda n: self.flatten(n) if n == "computer_two" else None)
        final = self.tmp / arc.REL / "computer_two"
        self.assertTrue((final / "snapshot.json").exists())
        self.assertFalse((self.tmp / arc.REL / "v5_weather_no").exists())
        summary = json.loads((self.tmp / arc.REL / "summary.json").read_text())["accounts"]
        self.assertEqual(summary["computer_two"]["status"], "final")
        self.assertEqual(summary["v5_weather_no"]["status"], "closing_open_positions")
        saved = (final / "state" / "portfolio.json").read_bytes()

        stage = self.staged()
        self.assertFalse((stage / "live" / "computer_two").exists())
        self.assertTrue((stage / "live" / "v5_weather_no" / "state" / "portfolio.json").exists())
        self.assertEqual((stage / arc.REL / "computer_two" / "state" / "portfolio.json").read_bytes(), saved)

        shutil.rmtree(self.tmp / "live" / "computer_two")
        self.flatten("v5_weather_no")
        seen = self.run_main()
        self.assertEqual(set(seen), {"computer_one", "favorites_big_bets", "v5_spreads_hold", "computer_three"})
        self.assertTrue((self.tmp / arc.REL / "v5_weather_no" / "snapshot.json").exists())
        pa.restore_reopened()
        self.assertFalse((self.tmp / "live" / "computer_two").exists())
        ac = self.accounts()
        for n in arc.ACCOUNTS:
            self.assertTrue(ac[n]["archived"])
            self.assertFalse(ac[n]["archive_pending"])
            self.assertEqual(ac[n]["open_positions"], [])
        self.assertEqual((final / "state" / "portfolio.json").read_bytes(), saved)
        self.assertFalse(self.finalize(self.tmp))

        cfg = json.loads(self.cfg_path.read_text())
        cfg["archived"].remove("computer_two")
        cfg["reopened"]["computer_two"] = {"until": "2027-01-31T23:59:00-05:00"}
        self.cfg_path.write_text(json.dumps(cfg))
        with patch("builtins.print"):
            pa.restore_reopened()
        self.assertEqual((self.tmp / "live" / "computer_two" / "state" / "portfolio.json").read_bytes(), saved)

    def test_missing_state_and_bad_proof_fail_closed(self):
        self.flatten("computer_two")
        home = self.tmp / "live" / "computer_two"
        proof = next(p for p in (home / "proof").rglob("*") if p.is_file())
        proof.write_bytes(b"corrupt")
        with self.assertRaises(RuntimeError):
            self.finalize(self.tmp)
        self.assertFalse((self.tmp / arc.REL / "computer_two").exists())
        shutil.rmtree(home)
        with self.assertRaises(RuntimeError):
            self.finalize(self.tmp)


if __name__ == "__main__":
    unittest.main()
