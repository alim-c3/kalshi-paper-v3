"""Stateless combined --once runner for the V3 + V4 paper portfolios (GitHub Actions + local).

Runs v3_revised, v3_weather, v3_favorites, v3_underdog_weather, computer_one, and computer_two concurrently with hard timeouts,
writes atomic state + SHA-256 proofs, and builds live_snapshot_v3.json.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from paper.v3_common import DEFAULT_UNTIL_V3  # noqa: E402
from paper.v3_favorites import V3FavoritesDesk  # noqa: E402
from paper.v3_revised import V3RevisedDesk  # noqa: E402
from paper.v3_weather import V3WeatherDesk  # noqa: E402
from paper.v3_underdog_weather import V3UnderdogWeatherDesk  # noqa: E402
from paper.v4_computer_one import ComputerOneDesk  # noqa: E402
from paper.v4_computer_two import ComputerTwoDesk  # noqa: E402
import publish_snapshot_v3  # noqa: E402

log = logging.getLogger("paper.v3_runner")

PORTFOLIOS = [
    ("v3_revised", V3RevisedDesk),
    ("v3_weather", V3WeatherDesk),
    ("v3_favorites", V3FavoritesDesk),
    ("v3_underdog_weather", V3UnderdogWeatherDesk),
    ("computer_one", ComputerOneDesk),
    ("computer_two", ComputerTwoDesk),
]


def run_one(name: str, cls, until: datetime) -> dict:
    t0 = time.time()
    try:
        desk = cls(home_dir=CODE / "live" / name)
        rec = desk.run_cycle(until)
        return {"account": name, "ok": True, "secs": round(time.time() - t0, 2), "rec": rec}
    except Exception as exc:  # noqa: BLE001
        log.exception("[%s] runner error: %s", name, exc)
        return {"account": name, "ok": False, "secs": round(time.time() - t0, 2), "error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", default=True)
    ap.add_argument("--until", default=DEFAULT_UNTIL_V3)
    ap.add_argument("--gist-id", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    until = datetime.fromisoformat(args.until)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(run_one, name, cls, until) for name, cls in PORTFOLIOS]
        results = [f.result() for f in futs]

    total_s = round(time.time() - t0, 2)
    publish_snapshot_v3.sync_once(args.gist_id)
    summary = {
        "total_secs": total_s,
        "results": [
            {
                "account": r["account"],
                "ok": r["ok"],
                "secs": r["secs"],
                "equity_mtm": r.get("rec", {}).get("equity_mtm"),
                "open_positions": r.get("rec", {}).get("open_positions"),
                "open_orders": r.get("rec", {}).get("open_orders"),
                "scanned": r.get("rec", {}).get("scanned"),
                "placed_or_trades": r.get("rec", {}).get("placed", r.get("rec", {}).get("trades", 0)),
                "error": r.get("error"),
            }
            for r in results
        ],
    }
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
