"""Proof check: recompute the SHA-256 of every raw Kalshi file the ledgers point to and compare.
Usage: python verify.py [account ...]   (prints a count of OK / MISMATCH / MISSING)
With account names (e.g. consensus refined blend) only those live accounts' trade snapshots are checked and the backtest files are skipped;
with no names every live account plus the backtest files are checked (original behaviour)."""
import csv, glob, gzip, hashlib, json, os, sys
ROOT = os.path.dirname(os.path.abspath(__file__)); os.chdir(ROOT)
ok = bad = missing = 0
def check(path, want, gz=False):
    global ok, bad, missing
    if not os.path.exists(path): missing += 1; print("MISSING", path); return
    data = gzip.open(path).read() if gz else open(path, "rb").read()
    if hashlib.sha256(data).hexdigest() == want: ok += 1
    else: bad += 1; print("MISMATCH", path)
ACCTS = sys.argv[1:]
for led in ([f"live/{a}/ledger/trades.jsonl" for a in ACCTS if os.path.exists(f"live/{a}/ledger/trades.jsonl")] if ACCTS else glob.glob("live/*/ledger/trades.jsonl")):
    home = os.path.dirname(os.path.dirname(led))
    for l in open(led):
        r = json.loads(l); check(os.path.join(home, r["snapshot_file"]), r["snapshot_sha256"])
seen = set()
for f in ([] if ACCTS else glob.glob("backtest/results/out_of_sample_close_trades.csv") + glob.glob("backtest/results/in_sample_close_trades.csv")):
    for r in csv.DictReader(open(f)):
        k = (r["raw_candles"], r["raw_candles_sha256"])
        if k not in seen: seen.add(k); check("backtest/" + r["raw_candles"], r["raw_candles_sha256"], gz=True)
print(json.dumps({"ok": ok, "mismatch": bad, "missing": missing}))
