"""Freeze Computer Two and V5 Weather NO only after all paper exposure is closed."""
import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from paper import portfolio_archive

ROOT = Path(__file__).resolve().parent.parent
REL = "reports/archive_jan2"
ACCOUNTS = ("computer_two", "v5_weather_no")
ET = ZoneInfo("America/New_York")


def lines(path):
    path = Path(path)
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []


def dump(path, obj):
    Path(path).write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def hashes(base):
    base = Path(base)
    return {str(p.relative_to(base)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(base.rglob("*")) if p.is_file()}


def verify(home):
    trades = lines(Path(home) / "ledger" / "trades.jsonl")
    for t in trades:
        p = Path(home) / t["snapshot_file"]
        if not p.is_file():
            raise RuntimeError(f"missing proof before archiving: {p}")
        if hashlib.sha256(p.read_bytes()).hexdigest() != t["snapshot_sha256"]:
            raise RuntimeError(f"proof mismatch before archiving: {p}")
    return {"ok": len(trades), "mismatch": 0, "missing": 0}


def money(x):
    return ("-$" if float(x) < 0 else "$") + f"{abs(float(x)):,.2f}"


def signed(x):
    return ("+" if float(x) >= 0 else "") + money(x)


def fmt(s):
    if not s:
        return "none"
    return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(ET).strftime("%b %d, %Y %I:%M %p ET")


def describe(name, home):
    import publish_snapshot_v3 as pub
    home = Path(home)
    st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    old_root = pub.ROOT
    try:
        pub.ROOT = home.parent.parent
        snap = pub.build_bot(name, dict(pub.BOTS)[name])
    finally:
        pub.ROOT = old_root
    trades = lines(home / "ledger" / "trades.jsonl")
    last_trade = max((t["utc"] for t in trades if t.get("utc")), default=None)
    flat = not st["positions"] and not st["open_orders"]
    snap.update(archived=True, status="archived", can_take_new_bets=False,
                entries_paused=True, archive_pending=not flat, last_trade_utc=last_trade)
    row = {
        "status": "final" if flat else "closing_open_positions",
        "equity": snap["equity"], "cash": snap["cash"], "realized_pnl": snap["realized"],
        "wins": snap["wins"], "losses": snap["losses"], "closed_trades": snap["settled"],
        "open_positions": len(st["positions"]), "resting_orders": len(st["open_orders"]),
        "last_trade_utc": last_trade,
        "last_entry_utc": max((t["utc"] for t in trades if t.get("type") == "BUY" and t.get("utc")), default=None),
        "last_cycle_utc": st.get("last_cycle_finished_utc"),
    }
    return row, snap


def write_summary(base, rows, note):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    out = [
        "# Archived Kalshi paper portfolios — January 2, 2027", "", note, "",
        "| Account | Status | Equity | Realized P&L | W–L | Open positions | Resting orders |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for name in ACCOUNTS:
        r = rows[name]
        final = r["status"] == "final"
        status = "Final, frozen" if final else "Current; closing open positions"
        link = f"[{name}]({name}/README.md)" if final else name
        out.append(f"| {link} | {status} | {money(r['equity'])} | {signed(r['realized_pnl'])} | "
                   f"{r['wins']}–{r['losses']} | {r['open_positions']} | {r['resting_orders']} |")
    out += [
        "",
        "Both accounts are hidden from the main dashboard and listed only under Archived.",
        "New entries remain blocked. Existing positions continue to settle or be salvaged",
        "under the accounts' existing exit rules until each account is flat.",
        "The GitHub loop then saves the final archive to the v3-state branch under",
        "reports/archive_jan2/ and stops running that account.", "",
        "## Reopening", "",
        "Once an account is final, fetch v3-state and run the following on an up-to-date main checkout.",
        "The loop restores the final saved account from v3-state and clears its entry pause:", "",
        "    python3 scripts/reopen_portfolio.py <account> --until 2027-01-31T23:59:00-05:00", "",
        "Commit and push the archive and paper/portfolio_archive.json.", "",
    ]
    (base / "README.md").write_text("\n".join(out), encoding="utf-8")
    dump(base / "summary.json", {"accounts": rows})


def finalize(root=ROOT):
    """Write a final archive for each flat Jan 2 archived account."""
    root = Path(root)
    cfg = portfolio_archive.config()
    base = root / REL
    changed = False
    for name in ACCOUNTS:
        if name not in cfg["archived"]:
            continue
        home = root / "live" / name
        dst = base / name
        state = home / "state" / "portfolio.json"
        if not state.exists():
            if not (dst / "snapshot.json").is_file():
                raise RuntimeError(f"{name}: neither current state nor final archive exists")
            continue
        st = json.loads(state.read_text(encoding="utf-8"))
        if st["positions"] or st["open_orders"]:
            continue
        if dst.exists():
            if all(hashes(dst / p) == hashes(home / p) for p in ("state", "ledger", "proof")):
                continue
        verification = verify(home)
        row, snap = describe(name, home)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        row.update(archived_utc=now, verification=verification)
        snap.update(archived_utc=now)
        base.mkdir(parents=True, exist_ok=True)
        tmp = base / f".{name}.pending"
        shutil.rmtree(tmp, ignore_errors=True)
        try:
            tmp.mkdir()
            for part in ("state", "ledger", "proof"):
                if (home / part).exists():
                    shutil.copytree(home / part, tmp / part)
                    if hashes(home / part) != hashes(tmp / part):
                        raise RuntimeError(f"archive verification failed: {name}/{part}")
            if (home / "paper.yaml").exists():
                shutil.copy2(home / "paper.yaml", tmp / "paper.yaml")
            dump(tmp / "journal.json", {
                "account": name, "closed": st.get("closed", []),
                "underdog_journal": st.get("ud_journal", {}),
                "orders": lines(home / "ledger" / "orders.jsonl"),
            })
            dump(tmp / "snapshot.json", snap)
            dump(tmp / "summary.json", row)
            (tmp / "README.md").write_text(
                f"# {name} — archived paper portfolio\n\n"
                f"Final archive written {fmt(now)}. Paper money only.\n"
                "At archive time: **0 open positions, 0 resting orders**.\n\n"
                "| Field | Final value |\n|---|---|\n"
                f"| Final equity | {money(row['equity'])} |\n"
                f"| Realized P&L | {signed(row['realized_pnl'])} |\n"
                f"| W–L | {row['wins']}–{row['losses']} |\n"
                f"| Last trade | {fmt(row['last_trade_utc'])} |\n"
                f"| Last entry | {fmt(row['last_entry_utc'])} |\n\n"
                f"Proof verification before archiving: {verification['ok']} OK, 0 mismatches, 0 missing.\n\n"
                "Saved files: original state/, ledger/, proof/, paper.yaml; journal.json; "
                "snapshot.json; summary.json; SHA256SUMS.\n"
                "See ../README.md for reopening instructions.\n", encoding="utf-8")
            (tmp / "SHA256SUMS").write_text(
                "".join(f"{h}  {p}\n" for p, h in hashes(tmp).items()), encoding="utf-8")
            if dst.exists():
                stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                prev = base / "previous" / f"{name}_{stamp}"
                prev.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dst, prev)
            os.replace(tmp, dst)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        changed = True
        print(f"{name} is flat; final archive saved to {REL}/{name}", flush=True)

    if changed:
        rows = {}
        for name in ACCOUNTS:
            final = base / name / "summary.json"
            home = root / "live" / name
            if final.is_file() and name in cfg["archived"]:
                rows[name] = json.loads(final.read_text(encoding="utf-8"))
            elif (home / "state" / "portfolio.json").is_file():
                rows[name] = describe(name, home)[0]
            elif final.is_file():
                rows[name] = json.loads(final.read_text(encoding="utf-8"))
            else:
                raise RuntimeError(f"cannot summarize {name}")
        write_summary(base, rows, "Updated automatically by the GitHub Actions loop when an account became flat. Paper money only.")
    return changed


def frozen(name, root=ROOT):
    path = Path(root) / REL / name / "snapshot.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
