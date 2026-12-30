#!/usr/bin/env python3
"""Fail if Computer One's strategy code or params changed since the Dec 30, 2026 lock."""
import hashlib, json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parent.parent
lock = json.loads((ROOT / "locks" / "computer_one.lock.json").read_text())
bad = []
for rel, want in lock["sha256"].items():
    p = ROOT / rel
    got = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "MISSING"
    if got != want:
        bad.append((rel, want, got))
if not lock.get("locked"):
    bad.append(("locked flag", True, lock.get("locked")))
if bad:
    for b in bad:
        print("COMPUTER_ONE_LOCK_VIOLATION", *b)
    sys.exit(1)
print("computer_one lock OK", json.dumps(lock["sha256"]))
