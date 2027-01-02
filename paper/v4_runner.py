"""Stateless combined --once runner for V4 paper portfolios (computer_one, computer_two)."""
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

from paper.v4_common import DEFAULT_UNTIL_V4  # noqa: E402
from paper.v4_computer_one import ComputerOneDesk  # noqa: E402
from paper.v4_computer_two import ComputerTwoDesk  # noqa: E402

log = logging.getLogger("paper.v4_runner")

PORTFOLIOS = [
    ("computer_one", ComputerOneDesk),
    ("computer_two", ComputerTwoDesk),
]


def run_one(name: str, cls, until: datetime) -> dict:
    t0 = time.time()
    try:
        from paper.entry_controls import controlled
        desk = controlled(name, cls)(home_dir=CODE / "live" / name)
        rec = desk.run_cycle(until)
        return {"account": name, "ok": True, "secs": round(time.time() - t0, 2), "rec": rec}
    except Exception as exc:  # noqa: BLE001
        log.exception("[%s] runner error: %s", name, exc)
        return {"account": name, "ok": False, "secs": round(time.time() - t0, 2), "error": str(exc)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", default=True)
    ap.add_argument("--until", default=DEFAULT_UNTIL_V4)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    until = datetime.fromisoformat(args.until)

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=2) as ex:
        futs = [ex.submit(run_one, name, cls, until) for name, cls in PORTFOLIOS]
        results = [f.result() for f in futs]

    summary = {
        "total_secs": round(time.time() - t0, 2),
        "results": [
            {
                "account": r["account"],
                "ok": r["ok"],
                "secs": r["secs"],
                "equity_mtm": r.get("rec", {}).get("equity_mtm"),
                "open_positions": r.get("rec", {}).get("open_positions"),
                "open_orders": r.get("rec", {}).get("open_orders"),
                "scanned": r.get("rec", {}).get("scanned"),
                "placed": r.get("rec", {}).get("placed", 0),
                "vetoed_micro": r.get("rec", {}).get("vetoed_micro", 0),
                "error": r.get("error"),
            }
            for r in results
        ],
    }
    print(json.dumps(summary, indent=2), flush=True)
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
