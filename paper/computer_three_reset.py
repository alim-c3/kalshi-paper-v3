"""One-time Computer Three reset approved by Logan on Jan 2, 2027.
Executed only by scripts/gha_loop.py, the single writer of v3-state.
"""
import json
import shutil
from pathlib import Path

from paper.engine import ET, f, iso, now_utc
from paper.jan2_migration import money, read_jsonl, verify_archive, write_json

RESET_ID = "computer_three_reset_jan2_2027"
RESET_ARCHIVE = "reports/computer_three_archive_pre_reset_jan2"


def dropped_summary(home):
    st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    trades = read_jsonl(home / "ledger" / "trades.jsonl")
    exits = [t for t in trades if t.get("type") in ("SETTLE", "SELL")]
    positions = []
    for tk, p in st["positions"].items():
        cost = f(p.get("cost"))
        mark = f(p["mark_value"]) if p.get("mark_value") is not None else cost
        positions.append({
            "trade_id": p.get("trade_id"), "ticker": tk, "title": p.get("title"),
            "side": p.get("side"), "contracts": p.get("contracts"),
            "entry_price": p.get("price"), "cost": cost,
            "edge_source": p.get("edge_source"),
            "last_mark_bid": p.get("mark_bid"), "last_mark_value": mark,
            "last_unrealized_pnl": round(mark - cost, 4),
            "status": "dropped_archive_only",
        })
    orders = [{
        "order_id": oid, "ticker": o.get("ticker"), "side": o.get("side"),
        "contracts": o.get("contracts"), "limit_price": o.get("limit_price"),
        "cost_est": o.get("cost_est"), "status": "dropped_unfilled_archive_only",
    } for oid, o in st["open_orders"].items()]
    return {
        "final_equity": round(f(st["cash"]) + sum(p["last_mark_value"] for p in positions), 4),
        "cash": f(st["cash"]),
        "start_bankroll": f(st.get("start_bankroll"), 1000),
        "started_utc": st.get("started_utc"),
        "cycles": st.get("cycles"),
        "realized_pnl": round(sum(f(t.get("pnl")) for t in exits), 4),
        "buy_trades": sum(1 for t in trades if t.get("type") == "BUY"),
        "closed_trades": len(exits),
        "open_positions": len(positions),
        "resting_orders": len(orders),
        "dropped_positions": positions,
        "dropped_orders": orders,
    }


def reset_computer_three(root):
    root = Path(root)
    home = root / "live" / "computer_three"
    archive = root / RESET_ARCHIVE
    state_path = home / "state" / "portfolio.json"
    if not state_path.exists():
        raise RuntimeError("cannot reset computer_three: current state is missing")
    st = json.loads(state_path.read_text(encoding="utf-8"))
    if st.get("reset_id") == RESET_ID:
        if not (archive / "README.md").exists():
            raise RuntimeError("computer_three reset archive is missing")
        return False
    if archive.exists():
        raise RuntimeError("refusing to overwrite existing computer_three archive")

    when = now_utc()
    s = dropped_summary(home)
    config = (home / "paper.yaml").read_bytes()
    archive.mkdir(parents=True)
    dst = archive / "live" / "computer_three"
    shutil.copytree(home, dst, symlinks=True)
    hashes = verify_archive(home, dst)
    write_json(archive / "dropped.json", {"archived_utc": iso(when), **s})
    write_json(archive / "manifest_sha256.json", hashes)
    et = when.astimezone(ET)
    lines = [
        "# Computer Three archive before the Jan 2, 2027 reset", "",
        f"Archived {et.strftime('%b %d, %Y %I:%M:%S %p ET')} ({iso(when)}) by the GitHub Actions loop.", "",
        f"- Final equity (mark-to-market): {money(s['final_equity'])}",
        f"- Cash: {money(s['cash'])}",
        f"- Realized P&L: {money(s['realized_pnl'])}",
        f"- Filled entries: {s['buy_trades']}",
        f"- Open positions dropped: {s['open_positions']}",
        f"- Resting orders dropped: {s['resting_orders']}", "",
        "Contents: live/computer_three/ is the complete original state, lag history, ledger and proofs, "
        "plus the unchanged paper.yaml.", "",
        "Logan approved resetting Computer Three after its first cycles bought alternate-line contracts. "
        "Open paper positions and resting orders were dropped. They were not sold and none of their P&L "
        "is carried into the new account. Last marks are recorded for reference only.", "",
        "| Trade | Ticker | Side | Qty | Cost | Source | Last mark |",
        "|---|---|---|---:|---:|---|---:|",
    ]
    for p in s["dropped_positions"]:
        lines.append(f"| {p['trade_id']} | {p['ticker']} | {p['side']} | {p['contracts']} | "
                     f"{money(p['cost'])} | {p['edge_source']} | {money(p['last_mark_value'])} |")
    (archive / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    shutil.rmtree(home)
    home.mkdir(parents=True)
    (home / "paper.yaml").write_bytes(config)
    from paper.computer_three import ComputerThreeDesk
    desk = ComputerThreeDesk(home_dir=home)
    if float(desk.state["start_bankroll"]) != 1000.0:
        raise RuntimeError("unexpected computer_three starting bankroll")
    (desk.dir_ledger / "trades.jsonl").touch()
    (desk.dir_ledger / "orders.jsonl").touch()
    desk._append("equity.jsonl", {"utc": desk.state["started_utc"], "cash": 1000.0,
                                  "open_cost": 0.0, "equity_mtm": 1000.0, "open_positions": 0})
    desk.state["reset_id"] = RESET_ID
    desk.state["reset_utc"] = desk.state["started_utc"]
    desk._save()
    print(f"Computer Three archived to {RESET_ARCHIVE}; fresh $1,000 start at {desk.state['started_utc']}", flush=True)
    return True


if __name__ == "__main__":
    reset_computer_three(Path.cwd())
