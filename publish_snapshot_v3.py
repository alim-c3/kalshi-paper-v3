#!/usr/bin/env python3
"""Read-only live snapshot publisher for Logan's V3 Kalshi paper portfolios.

Reads ONLY live/v3_{revised,weather,favorites}/state/portfolio.json, ledger/cycles.jsonl,
and ledger/trades.jsonl. Writes /workspace/kalshi-paper/live_snapshot_v3.json atomically.
Supports pushing to the public GitHub Gist via GIST_TOKEN env var (GitHub Actions) or gh CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "live_snapshot_v3.json"
ET = ZoneInfo("America/New_York")
DEFAULT_GIST_ID = "ff3e5f7bcbb392cc39b25a2c74dac305"
RUN_UNTIL = "Dec 29, 2026 at 9:00 AM ET"
BOTS = [
    ("v3_revised", "Revised V3 (Spreads 55-64c · 1-3%)"),
    ("v3_favorites", "Favorites V3 (NBA/NCAAB/NFL 60-82c · 1-3%)"),
    ("v3_underdog_weather", "Underdog Weather (brackets <=15c, <=20c if disagreement >=8c · 0.5-1%)"),
    ("computer_one", "Computer One — NBA Player Props"),
    ("computer_two", "Computer Two — Weather Physics + Microstructure"),
    ("favorites_big_bets", "Favorites Big Bets — same signals as Favorites · confidence Kelly 2–10% · $100/game · 40% open"),
    ("v5_weather_no", "V5 Weather NO — NO on model <10% brackets priced ≥25% YES · evening next-day"),
    ("v5_spreads_hold", "V5 Spreads Hold — spreads 55–80c · flat 2% · hold to settlement"),
    ("computer_three", "Computer Three — sportsbook-lag: NBA/NCAAB/NFL/NHL ML, spreads, totals 20–90c · 70/30 book/Kalshi blend · edge ≥2c net"),
]
ARCHIVED: set = set(json.loads((ROOT / "paper" / "portfolio_archive.json").read_text())["archived"])
# v3_weather removed entirely from snapshot Dec 30 (archive: reports/v3_weather_archive_dec30)
from paper import portfolio_archive  # noqa: E402
EXIT_TYPES = {"SETTLE", "SELL"}


def r2(x):
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        return None


def parse_ts(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def et_short(s):
    d = parse_ts(s)
    return d.astimezone(ET).strftime("%b %d %I:%M %p ET").replace(" 0", " ") if d else ""


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return rows


def bot_running(home: Path) -> str:
    pidf = home / "state" / "supervisor.pid"
    if (home / "STOP").exists():
        return "stopped"
    try:
        pid = int(pidf.read_text().strip())
        os.kill(pid, 0)
        return "running"
    except Exception:
        # In stateless GitHub Actions cron mode, consider healthy if last cycle < 15m ago
        pf = home / "state" / "portfolio.json"
        if pf.exists():
            st = json.loads(pf.read_text(encoding="utf-8"))
            last = parse_ts(st.get("last_cycle_finished_utc"))
            if last and (datetime.now(timezone.utc) - last).total_seconds() < 900:
                return "cron_active"
        return "stopped"


def _clv_fields(home: Path, key: str) -> dict:
    if not (key.startswith("v5_") or key == "favorites_big_bets"):
        return {}
    try:
        from paper.v5_common import clv_summary
        return clv_summary(home)
    except Exception:
        return {}


def _c3_fields(home: Path, key: str) -> dict:
    if key != "computer_three":
        return {}
    try:
        from paper.computer_three import scorecard
        sc = scorecard(home)
        st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
        reset = {}
        if st.get("reset_id"):
            reset = {"reset_id": st["reset_id"], "reset_utc": st["reset_utc"],
                     "reset_et": et_short(st["reset_utc"])}
        return {**reset, "scorecard": sc, "live_gate": sc["live_gate"], "run_until": "2027-01-31T23:59:00-05:00",
                "clv_n": sc["settled_clv_n"], "avg_clv_kalshi_c": sc["avg_clv_kalshi_c_settled"]}
    except Exception as exc:  # noqa: BLE001
        return {"live_gate": False, "scorecard_error": str(exc)[:200]}


def build_bot(key: str, name: str) -> dict:
    home = ROOT / "live" / key
    st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    cycles = read_jsonl(home / "ledger" / "cycles.jsonl")
    okc = [c for c in cycles if "equity_mtm" in c]
    last = okc[-1] if okc else {}
    trades = read_jsonl(home / "ledger" / "trades.jsonl")
    entry_by_id = {t.get("trade_id"): t for t in trades if t.get("type") == "BUY" and t.get("trade_id")}
    journal = st.get("ud_journal") or {}
    exits = []
    for t in trades:
        if t.get("type") in EXIT_TYPES:
            row = dict(t)
            buy = entry_by_id.get(t.get("trade_id"))
            if buy:
                row["entry_utc"] = buy.get("utc")
                row["entry_eastern"] = buy.get("eastern")
                row["entry_et"] = et_short(buy.get("utc") or buy.get("eastern"))
            je = journal.get(t.get("trade_id"))
            if je:
                row["entry_price"] = je.get("entry_price", row.get("entry_price"))
                row["peak_bid"] = je.get("peak_bid", row.get("peak_bid"))
                row["partial_exit_price"] = je.get("partial_exit_price")
                row["partial_exit_contracts"] = je.get("partial_exit_contracts")
                row["hold_to_settlement_pnl"] = je.get("hold_to_settlement_pnl")
                row["hold_settle_per_contract"] = je.get("hold_settle_per_contract")
                row["orig_contracts"] = je.get("orig_contracts")
            exits.append(row)

    pos_rows = []
    pos_cost = 0.0
    mark_sum = 0.0
    for tk, p in (st.get("positions") or {}).items():
        cost = float(p.get("cost") or 0.0)
        mv = float(p.get("mark_value") if p.get("mark_value") is not None else cost)
        pos_cost += cost
        mark_sum += mv
        pos_rows.append({
            "trade_id": p.get("trade_id"), "ticker": tk, "title": p.get("title"),
            "url": p.get("url"), "side": (p.get("side") or "").upper(),
            "contracts": p.get("contracts"), "entry_price": p.get("price"),
            "tier_pct": p.get("tier_pct"), "cost": r2(cost), "mark_bid": p.get("mark_bid"),
            "peak_bid": p.get("peak_bid"), "mark_value": r2(mv),
            "unrealized": r2(mv - cost), "clv_kalshi_c": p.get("clv_kalshi_c"),
            "entry_price_logged": p.get("entry_price", p.get("price")),
            "partial_exit_price": p.get("partial_exit_price"),
            "partial_exit_contracts": p.get("partial_exit_contracts"),
            "hold_to_settlement_pnl": p.get("hold_to_settlement_pnl"),
            "orig_contracts": p.get("orig_contracts"),
            "clv_books_c": p.get("clv_books_c"), "opened_et": et_short(p.get("opened_utc")),
        })

    resting = []
    ord_cost = 0.0
    for oid, o in (st.get("open_orders") or {}).items():
        ce = float(o.get("cost_est") or 0.0)
        ord_cost += ce
        resting.append({
            "kind": "entry", "order_id": oid, "ticker": o.get("ticker"),
            "title": o.get("title"), "url": o.get("url"),
            "side": (o.get("side") or "").upper(), "contracts": o.get("contracts"),
            "limit_price": o.get("limit_price"), "tier_pct": o.get("tier_pct"),
            "cost_est": r2(ce), "queue_ahead": o.get("queue_ahead"),
            "placed_et": et_short(o.get("placed_utc")),
        })

    realized = sum(float(t.get("pnl") or 0.0) for t in exits)
    wins = sum(1 for t in exits if float(t.get("pnl") or 0.0) > 0)
    losses = sum(1 for t in exits if float(t.get("pnl") or 0.0) < 0)
    cash = float(st.get("cash") or 0.0)
    equity = cash + mark_sum
    start = float(st.get("start_bankroll") or 1000.0)
    step = max(1, len(okc) // 80)
    curve = okc[::step]
    if okc and curve[-1] is not okc[-1]:
        curve.append(okc[-1])

    return {
        "key": key, "name": name, "status": ("archived" if key in ARCHIVED else bot_running(home)),
        "start_bankroll": start, "equity": r2(equity), "mtm_pnl": r2(equity - start),
        "mtm_roi_pct": r2((equity - start) / start * 100.0) if start else None,
        "peak_equity": r2(st.get("peak_equity")), "drawdown_pct": last.get("drawdown_pct", 0.0),
        "cash": r2(cash), "open_cost": r2(pos_cost + ord_cost),
        "positions_cost": r2(pos_cost), "positions_mark_value": r2(mark_sum),
        "realized": r2(realized), "wins": wins, "losses": losses,
        "win_rate_pct": r2(wins / (wins + losses) * 100.0) if (wins + losses) else None,
        "settled": len(exits), "open_count": len(pos_rows), "resting_count": len(resting),
        "last_cycle_et": st.get("last_cycle_finished_et") or et_short(st.get("last_cycle_utc")),
        "cycle_duration_s": st.get("cycle_duration_s"), "run_gap_s": st.get("run_gap_s"),
        "last_cycle_status": last.get("status"), "started_et": et_short(st.get("started_utc")),
        "open_positions": pos_rows, "resting_orders": resting, "pending_orders": resting,
        "recent_settled": list(reversed(exits)),
        "underdog_journal": [
            {k: e.get(k) for k in ("trade_id", "ticker", "side", "entry_price", "peak_bid",
                                   "partial_exit_price", "partial_exit_contracts", "orig_contracts",
                                   "orig_cost", "hold_to_settlement_pnl", "hold_settle_per_contract",
                                   "model_disagreement_c", "opened_utc", "done")}
            for e in journal.values()
        ] if journal else [],
        "equity_curve": [{"t": et_short(c.get("utc")), "v": r2(c["equity_mtm"])} for c in curve],
        **_clv_fields(home, key),
        **_c3_fields(home, key),
        "openCost": r2(pos_cost + ord_cost), "openCount": len(pos_rows),
        "pendingCount": len(resting), "lastCycle": st.get("last_cycle_finished_et"),
    }


def build_snapshot() -> dict:
    now = datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    accounts, errors = [], []
    for key, name in BOTS:
        try:
            from paper import archive_jan2
            if key in ARCHIVED and key in archive_jan2.ACCOUNTS:
                if portfolio_archive.has_exposure(key):
                    # Hidden immediately; the runner still settles and salvages existing positions.
                    item = build_bot(key, name)
                    trades = read_jsonl(ROOT / "live" / key / "ledger" / "trades.jsonl")
                    item.update(archived=True, status="archived", can_take_new_bets=False,
                                entries_paused=True, archive_pending=True,
                                last_trade_utc=max((t["utc"] for t in trades if t.get("utc")), default=None))
                else:
                    item = archive_jan2.frozen(key, ROOT)
                    if item is None:
                        item = build_bot(key, name)
                    item.update(archived=True, status="archived", can_take_new_bets=False,
                                entries_paused=True, archive_pending=False)
                accounts.append(item)
                continue
            if key in ARCHIVED and portfolio_archive.is_archived(key):
                frozen = json.loads((ROOT / "archives_static" / "dec30_accounts.json").read_text(encoding="utf-8"))
                item = next(a for a in frozen if a["key"] == key)
                item.update(archived=True, status="archived", can_take_new_bets=False)
                accounts.append(item)
            else:
                item = build_bot(key, name)
                item["archived"] = False
                from paper.entry_controls import PAUSED_LABEL, CAP_LABEL, entry_counts
                if key in portfolio_archive.config().get("entries_paused", []):
                    item.update(entries_paused=True, can_take_new_bets=False, entry_control_label=PAUSED_LABEL)
                elif key == "computer_one":
                    home = ROOT / "live" / key
                    st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
                    item["entry_control_label"] = CAP_LABEL
                    item["entry_limits"] = entry_counts(home, st)
                    if st.get("reset_id"):
                        item.update(reset_id=st["reset_id"], reset_utc=st["reset_utc"],
                                    reset_et=et_short(st["reset_utc"]))
                reopened = portfolio_archive.config().get("reopened", {}).get(key)
                if reopened:
                    item["run_until"] = reopened["until"]
                accounts.append(item)
        except Exception as e:
            errors.append(f"{key}: {type(e).__name__}: {e}")
            accounts.append({"key": key, "name": name, "status": "read_error", "error": str(e)})
    good = [a for a in accounts if a.get("status") != "read_error" and not a.get("archived")]
    start = sum(a["start_bankroll"] for a in good)
    equity = sum(a["equity"] for a in good)
    wins = sum(a["wins"] for a in good)
    losses = sum(a["losses"] for a in good)
    totals = {
        "starting_capital": r2(start), "equity": r2(equity), "mtm_pnl": r2(equity - start),
        "mtm_roi_pct": r2((equity - start) / start * 100.0) if start else None,
        "cash": r2(sum(a["cash"] for a in good)), "open_cost": r2(sum(a["open_cost"] for a in good)),
        "realized": r2(sum(a["realized"] for a in good)),
        "open_count": sum(a["open_count"] for a in good),
        "resting_count": sum(a["resting_count"] for a in good),
        "settled": sum(a["settled"] for a in good), "wins": wins, "losses": losses,
        "win_rate_pct": r2(wins / (wins + losses) * 100.0) if (wins + losses) else None,
        "bots_running": sum(1 for a in good if a["status"] in ("running", "cron_active")),
        "bots_total": sum(1 for a in accounts if not a.get("archived")),
    }
    totals.update({
        "startingCapital": totals["starting_capital"], "mtmPnl": totals["mtm_pnl"],
        "mtmRoiPct": totals["mtm_roi_pct"], "openCost": totals["open_cost"],
        "openCount": totals["open_count"], "pendingCount": totals["resting_count"],
    })
    snap = {
        "schema": "kalshi-paper-live-snapshot/2",
        "version": "v3",
        "updated_at_et": now_et.strftime("%b %d, %Y %I:%M:%S %p ET").replace(" 0", " "),
        "updated_at_iso": now_et.isoformat(timespec="seconds"),
        "updated_at_utc": now.isoformat(timespec="seconds"),
        "updatedAt": now_et.isoformat(timespec="seconds"),
        "updatedAtLabel": now_et.strftime("%b %d, %Y %I:%M %p ET").replace(" 0", " "),
        "runUntil": RUN_UNTIL,
        "paper_only": True,
        "totals": totals,
        "accounts": accounts,
    }
    if errors:
        snap["errors"] = errors
    return snap


def push_gist(gist_id: str, content: str) -> tuple[bool, str]:
    token = os.environ.get("GIST_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        try:
            r = requests.patch(
                f"https://api.github.com/gists/{gist_id}",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                json={"files": {"live_snapshot.json": {"content": content}}},
                timeout=(5, 15),
            )
            if r.status_code < 300:
                return True, f"PATCH HTTP {r.status_code}"
            return False, f"PATCH HTTP {r.status_code}: {r.text[:200]}"
        except Exception as exc:
            return False, f"requests error: {exc}"
    try:
        p = subprocess.run(
            ["gh", "api", "-X", "PATCH", f"/gists/{gist_id}", "--input", "-"],
            input=json.dumps({"files": {"live_snapshot.json": {"content": content}}}),
            capture_output=True, text=True, timeout=30,
        )
        if p.returncode == 0:
            return True, "patched via gh api"
        return False, (p.stderr or p.stdout).strip()[:200]
    except Exception as exc:
        return False, str(exc)


def sync_once(gist_id: str | None = None) -> bool:
    snap = build_snapshot()
    content = json.dumps(snap, indent=2, ensure_ascii=False)
    tmp = OUT.with_name(f"{OUT.name}.tmp.{os.getpid()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, OUT)
    t = snap["totals"]
    print(f"[v3-snap] eq=${t['equity']} ({t['mtm_pnl']:+.2f}) open={t['open_count']} ord={t['resting_count']} settled={t['settled']}", flush=True)
    if gist_id:
        ok, msg = push_gist(gist_id, content)
        print(f"[v3-snap] gist {gist_id}: {'OK' if ok else 'FAILED'} ({msg})", flush=True)
        return ok
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--gist-id", default=None)
    args = ap.parse_args()
    return 0 if sync_once(args.gist_id) else 1


if __name__ == "__main__":
    sys.exit(main())
