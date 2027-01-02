#!/usr/bin/env python3
"""Prepare one archived paper account for reopening. Commit and push to main afterwards."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = ("v3_revised", "v3_favorites", "v3_underdog_weather", "computer_one", "computer_two", "v5_weather_no")

ap = argparse.ArgumentParser()
ap.add_argument("account", choices=NAMES)
ap.add_argument("--until", required=True, help="New deadline, e.g. 2027-01-31T23:59:00-05:00")
args = ap.parse_args()
until = datetime.fromisoformat(args.until)
if until.tzinfo is None or until <= datetime.now(timezone.utc):
    ap.error("--until must be a future datetime with a timezone offset")
cfg_path = ROOT / "paper" / "portfolio_archive.json"
cfg = json.loads(cfg_path.read_text())
if args.account not in cfg["archived"]:
    ap.error(args.account + " is not archived")
if args.account in ("computer_two", "v5_weather_no"):
    import subprocess
    rel = f"reports/archive_jan2/{args.account}/state/portfolio.json"
    saved = (ROOT / rel).exists()
    refs = ["refs/remotes/origin/v3-state", "refs/heads/v3-state"]
    if not saved:
        for ref in refs:
            r = subprocess.run(["git", "cat-file", "-e", f"{ref}:{rel}"], cwd=ROOT,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode == 0:
                saved = True
                break
    if not saved:
        ap.error("final archived state is missing; fetch v3-state and retry (the account may still be closing positions)")
elif not (ROOT / "reports" / "archive_dec30" / args.account / "state" / "portfolio.json").exists():
    ap.error("archived state is missing")
cfg["archived"].remove(args.account)
if args.account in cfg.get("entries_paused", []):
    cfg["entries_paused"].remove(args.account)
cfg.setdefault("reopened", {})[args.account] = {"until": until.isoformat()}
cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
print("Prepared", args.account, "through", until.isoformat())
print("Commit paper/portfolio_archive.json and push to main. The next loop restores its saved state automatically.")
