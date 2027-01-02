"""One-time Jan 2, 2027 paper-account reset and removal.
Only scripts/gha_loop.py executes this against persisted state.
"""
import hashlib
import json
import shutil
from pathlib import Path

from paper.engine import ET, f, iso, now_utc

RESET_ID = "computer_one_reset_jan2_2027"
RESET_ARCHIVE = "reports/computer_one_archive_pre_reset_jan2"
DELETED_ARCHIVE = "reports/deleted_jan2"
DELETED = ("v5_weather_locked", "v5_favorites_hold")
ARCHIVES = (RESET_ARCHIVE, DELETED_ARCHIVE)


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def summary(home):
    st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    trades = read_jsonl(home / "ledger" / "trades.jsonl")
    exits = [t for t in trades if t.get("type") in ("SETTLE", "SELL")]
    positions = []
    for tk, p in st["positions"].items():
        cost = f(p.get("cost"))
        mark = f(p.get("mark_value"), cost) if p.get("mark_value") is not None else cost
        positions.append({
            "trade_id": p.get("trade_id"), "ticker": tk, "title": p.get("title"),
            "side": p.get("side"), "contracts": p.get("contracts"),
            "entry_price": p.get("price"), "cost": cost,
            "closeout_price": p.get("mark_bid"), "closeout_value": mark,
            "closeout_pnl": round(mark - cost, 4), "status": "closed_at_mark_archive_only",
        })
    orders = []
    for oid, o in st["open_orders"].items():
        orders.append({
            "order_id": oid, "ticker": o.get("ticker"), "side": o.get("side"),
            "contracts": o.get("contracts"), "limit_price": o.get("limit_price"),
            "last_bid": o.get("last_bid"), "filled_contracts": 0, "closeout_value": 0.0,
            "status": "canceled_unfilled_archive_only",
        })
    equity = round(f(st["cash"]) + sum(p["closeout_value"] for p in positions), 4)
    return {
        "final_equity": equity, "cash": f(st["cash"]),
        "start_bankroll": f(st.get("start_bankroll"), 1000),
        "started_utc": st.get("started_utc"),
        "realized_pnl": round(sum(f(t.get("pnl")) for t in exits), 4),
        "wins": sum(1 for t in exits if f(t.get("pnl")) > 0),
        "losses": sum(1 for t in exits if f(t.get("pnl")) < 0),
        "closed": len(exits),
        "buy_trades": sum(1 for t in trades if t.get("type") == "BUY"),
        "open_positions": len(positions), "resting_orders": len(orders),
        "position_closeouts": positions, "order_closeouts": orders,
    }


def money(x):
    return ("-$" if x < 0 else "$") + f"{abs(x):,.2f}"


def readme(title, s, when, note):
    et = when.astimezone(ET)
    lines = [
        f"# {title}", "",
        f"Archived {et.strftime('%b %d, %Y %I:%M:%S %p ET')} ({iso(when)}) by the GitHub Actions loop.",
    ]
    lines += [
        "",
        f"- Final equity (mark-to-market): {money(s['final_equity'])}",
        f"- Cash: {money(s['cash'])}",
        f"- Realized P&L: {money(s['realized_pnl'])}",
        f"- W–L: {s['wins']}–{s['losses']} ({s['closed']} closed trades)",
        f"- Filled entries: {s['buy_trades']}",
        f"- Open positions: {s['open_positions']}",
        f"- Resting orders: {s['resting_orders']}",
        "", note, "",
        "## Archive-only paper closeout", "",
        "Open positions below are recorded as closed at their last current mark (bid). "
        "Resting orders were unfilled and had no cash committed; they are recorded as canceled. "
        "These closeout records are not added to, and do not reset with, any active account.", "",
    ]
    if s["position_closeouts"]:
        lines += ["| Trade | Ticker | Side | Qty | Mark | Closeout value | P&L |",
                  "|---|---|---|---:|---:|---:|---:|"]
        for p in s["position_closeouts"]:
            lines.append(f"| {p['trade_id']} | {p['ticker']} | {p['side']} | {p['contracts']} | "
                         f"{p['closeout_price']} | {money(p['closeout_value'])} | {money(p['closeout_pnl'])} |")
    else:
        lines.append("No open positions.")
    lines.append("")
    if s["order_closeouts"]:
        lines += ["| Order | Ticker | Side | Qty | Limit | Last mark | Closeout |",
                  "|---|---|---|---:|---:|---:|---|"]
        for o in s["order_closeouts"]:
            lines.append(f"| {o['order_id']} | {o['ticker']} | {o['side']} | {o['contracts']} | "
                         f"{o['limit_price']} | {o['last_bid']} | Canceled unfilled, $0 committed |")
    else:
        lines.append("No resting orders.")
    return "\n".join(lines) + "\n"


def manifest(base):
    out = {}
    for p in sorted(base.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(base))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def verify_archive(src, dst, parts=None):
    if parts is None:
        want = manifest(src)
    else:
        want = {}
        for part in parts:
            p = src / part
            if p.is_dir():
                want.update({part + "/" + k: v for k, v in manifest(p).items()})
    got = manifest(dst)
    if want != got:
        raise RuntimeError(f"archive verification failed: {dst}")
    return got


def reset_computer_one(root):
    root = Path(root)
    home = root / "live" / "computer_one"
    archive = root / RESET_ARCHIVE
    state_path = home / "state" / "portfolio.json"
    if not state_path.exists():
        raise RuntimeError("cannot reset computer_one: current state is missing")
    st = json.loads(state_path.read_text(encoding="utf-8"))
    if st.get("reset_id") == RESET_ID:
        if not (archive / "README.md").exists():
            raise RuntimeError("computer_one reset archive is missing")
        return False
    if archive.exists():
        raise RuntimeError("refusing to overwrite existing computer_one archive")

    when = now_utc()
    s = summary(home)
    original = home / "paper.yaml"
    config = original.read_bytes()
    archive.mkdir(parents=True)
    dst = archive / "live" / "computer_one"
    shutil.copytree(home, dst, symlinks=True)
    hashes = verify_archive(home, dst)
    write_json(archive / "closeout.json", {"archived_utc": iso(when), **s})
    write_json(archive / "manifest_sha256.json", hashes)
    (archive / "README.md").write_text(readme(
        "Computer One archive before the Jan 2, 2027 reset", s, when,
        "Contents: live/computer_one/ is the complete original state, ledger, journal and proofs, "
        "plus the unchanged paper.yaml. closeout.json records the archive-only closeout."
    ), encoding="utf-8")

    # The original account is now safely archived. Preserve only its locked configuration.
    shutil.rmtree(home)
    home.mkdir(parents=True)
    (home / "paper.yaml").write_bytes(config)
    from paper.entry_controls import CappedComputerOneDesk
    desk = CappedComputerOneDesk(home_dir=home)
    if float(desk.state["start_bankroll"]) != 1000.0:
        raise RuntimeError("unexpected computer_one starting bankroll")
    (desk.dir_ledger / "trades.jsonl").touch()
    (desk.dir_ledger / "orders.jsonl").touch()
    desk._append("equity.jsonl", {"utc": desk.state["started_utc"], "cash": 1000.0,
                                  "open_cost": 0.0, "equity_mtm": 1000.0, "open_positions": 0})
    desk.state["reset_id"] = RESET_ID
    desk.state["reset_utc"] = desk.state["started_utc"]
    desk._save()
    print(f"Computer One archived to {RESET_ARCHIVE}; fresh $1,000 start at {desk.state['started_utc']}", flush=True)
    return True


def delete_portfolios(root):
    root = Path(root)
    archive = root / DELETED_ARCHIVE
    for name in DELETED:
        home = root / "live" / name
        dst = archive / name
        if dst.exists():
            # Only a tracked configuration may reappear; never erase unexpected active data.
            if (home / "state" / "portfolio.json").exists():
                raise RuntimeError(f"{name} reappeared after deletion")
            if home.exists():
                shutil.rmtree(home)
            continue
        if not (home / "state" / "portfolio.json").exists():
            raise RuntimeError(f"cannot archive {name}: current state is missing")
        when = now_utc()
        s = summary(home)
        dst.mkdir(parents=True)
        for part in ("state", "ledger"):
            if (home / part).exists():
                shutil.copytree(home / part, dst / part)
        verify_archive(home, dst, ("state", "ledger"))
        write_json(dst / "closeout.json", {"archived_utc": iso(when), **s})
        (dst / "README.md").write_text(readme(
            f"{name} — deleted Jan 2, 2027", s, when,
            "Removed because this portfolio had fewer than 5 trades. "
            "Minimal archive: state/ and ledger/. Removed entirely from the runner and dashboard."
        ), encoding="utf-8")
        shutil.rmtree(home)
        print(f"{name} archived to {DELETED_ARCHIVE}/{name} and removed", flush=True)

    claims_path = root / "live" / "v5_cross" / "claims.json"
    if claims_path.exists():
        claims = json.loads(claims_path.read_text(encoding="utf-8"))
        removed = {k: v for k, v in claims.items() if v.get("portfolio") in DELETED}
        if removed:
            target = archive / "released_claims.json"
            previous = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
            previous.update(removed)
            write_json(target, previous)
            claims = {k: v for k, v in claims.items() if k not in removed}
            write_json(claims_path, claims)


def apply(root):
    reset_computer_one(root)
    delete_portfolios(root)


if __name__ == "__main__":
    apply(Path.cwd())
