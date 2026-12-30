import hashlib, json, subprocess, sys, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

class LockTests(unittest.TestCase):
    def test_computer_one_lock(self):
        r = subprocess.run([sys.executable, str(ROOT / "scripts/check_computer_one_lock.py")], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_favorites_unchanged(self):
        h = hashlib.sha256((ROOT / "paper/v3_favorites.py").read_bytes()).hexdigest()
        self.assertEqual(h, "b87d9738f7eb0f017963e1c431d391c01e97de82d52c59d17bea0a3f00a4e647")

    def test_v3_weather_archived_out_of_runner(self):
        from paper import v3_runner
        names = [n for n, _ in v3_runner.PORTFOLIOS]
        self.assertNotIn("v3_weather", names)
        self.assertIn("favorites_big_bets", [n for n, _ in v3_runner.V5_PORTFOLIOS])

class SizingTests(unittest.TestCase):
    def test_confidence_bounds(self):
        from paper.favorites_big_bets import confidence_fraction, GAME_CAP_DOLLARS, MAX_OPEN_FRAC
        self.assertEqual(GAME_CAP_DOLLARS, 100.0)
        self.assertEqual(MAX_OPEN_FRAC, 0.40)
        weak, _ = confidence_fraction(0.705, 0.704, 3, 0.05, 0.70)
        strong, _ = confidence_fraction(0.86, 0.804, 6, 0.005, 0.80)
        self.assertAlmostEqual(weak, 0.02)
        self.assertLessEqual(strong, 0.10)
        self.assertGreaterEqual(strong, 0.08)
        mid, _ = confidence_fraction(0.78, 0.754, 4, 0.03, 0.75)
        self.assertTrue(0.02 <= mid <= 0.10)

if __name__ == "__main__":
    unittest.main()
