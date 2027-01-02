"""Stateless combined --once runner for the V3 + V4 paper portfolios (GitHub Actions + local).

Runs favorites_big_bets and the V5 batch. V3/V4 accounts run only if not archived in paper/portfolio_archive.json.
v3_weather was KILLED and ARCHIVED on Dec 30, 2026 (reports/v3_weather_archive_dec30) and is no longer run.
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
from paper.v3_underdog_weather import V3UnderdogWeatherDesk  # noqa: E402
from paper.v4_computer_one import ComputerOneDesk  # noqa: E402
from paper.v4_computer_two import ComputerTwoDesk  # noqa: E402
from paper.favorites_big_bets import FavoritesBigBetsDesk  # noqa: E402
from paper.v5_spreads_hold import V5SpreadsHoldDesk  # noqa: E402
from paper.v5_weather import V5WeatherNoDesk  # noqa: E402
from paper.v5_common import DEFAULT_UNTIL_V5  # noqa: E402
from paper.computer_three import ComputerThreeDesk, UNTIL_C3  # noqa: E402
import publish_snapshot_v3  # noqa: E402
from paper import portfolio_archive  # noqa: E402

log = logging.getLogger("paper.v3_runner")

ALL_PORTFOLIOS = [
    ("v3_revised", V3RevisedDesk),
    ("v3_favorites", V3FavoritesDesk),
    ("v3_underdog_weather", V3UnderdogWeatherDesk),
    ("computer_one", ComputerOneDesk),
    ("computer_two", ComputerTwoDesk),
]

ARCHIVED_PORTFOLIOS = [(n, c) for n, c in ALL_PORTFOLIOS if n in portfolio_archive.config()["archived"]]
PORTFOLIOS = [(n, c) for n, c in ALL_PORTFOLIOS if n not in portfolio_archive.config()["archived"]]

# New Dec 30 batch: own deadline (DEFAULT_UNTIL_V5), independent of the --until passed for V3/V4.
V5_PORTFOLIOS = [
    ("favorites_big_bets", FavoritesBigBetsDesk),
    ("v5_weather_no", V5WeatherNoDesk),
    ("v5_spreads_hold", V5SpreadsHoldDesk),
]

# Computer Three (Jan 2, 2027): independent $1,000 paper account, own deadline.
C3_PORTFOLIOS = [
    ("computer_three", ComputerThreeDesk),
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
    import fcntl
    _lk = open('/tmp/kalshi_v3_runner.lock', 'w')
    try:
        fcntl.flock(_lk.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print('another runner holds the lock; exiting', flush=True)
        return 0
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", default=True)
    ap.add_argument("--until", default=DEFAULT_UNTIL_V3)
    ap.add_argument("--gist-id", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    until = datetime.fromisoformat(args.until)

    t0 = time.time()
    # Existing V3/V4 accounts first (same 6-wide concurrency as before), then the V5 batch,
    # so the new accounts never add Kalshi rate-limit pressure to computer_one's scan.
    cfg = portfolio_archive.config()
    # Safety fallback: if an archived account unexpectedly still holds exposure,
    # keep settling it without placing new bets.
    retained = [(n, c) for n, c in ARCHIVED_PORTFOLIOS if portfolio_archive.has_exposure(n)]
    selected = [(n, c, datetime.fromisoformat(cfg["reopened"][n]["until"])
                 if n in cfg.get("reopened", {}) else until) for n, c in PORTFOLIOS]
    selected += [(n, c, datetime.fromisoformat("2027-01-31T23:59:00-05:00")
                  if n == "computer_two" else until) for n, c in retained]
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = [f.result() for f in [ex.submit(run_one, name, cls, deadline) for name, cls, deadline in selected]]
    v5_until = datetime.fromisoformat(DEFAULT_UNTIL_V5)
    v5_selected = [(n, c) for n, c in V5_PORTFOLIOS
                   if n not in cfg["archived"] or portfolio_archive.has_exposure(n)]
    with ThreadPoolExecutor(max_workers=3) as ex:
        results += [f.result() for f in [ex.submit(run_one, name, cls, v5_until) for name, cls in v5_selected]]
    c3_until = datetime.fromisoformat(UNTIL_C3)
    for name, cls in C3_PORTFOLIOS:
        results.append(run_one(name, cls, c3_until))

    from paper import archive_jan2
    archive_jan2.finalize(CODE)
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
