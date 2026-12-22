#!/usr/bin/env python3
"""Read-only live snapshot publisher for Logan's 7 Kalshi paper bots.

Reads only  live/<bot>/state/portfolio.json, live/<bot>/ledger/cycles.jsonl and
live/<bot>/ledger/trades.jsonl  (never writes to any bot directory, never signals
or restarts any bot). Writes /workspace/kalshi-paper/live_snapshot.json atomically
and optionally pushes it to a GitHub Gist with the gh CLI.

Usage:
  publish_snapshot.py --once [--gist-id ID]
  publish_snapshot.py --loop --interval 300 --gist-id ID
"""
import argparse, json, os, subprocess, sys, time, traceback
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ROOT = "/workspace/kalshi-paper"
OUT = os.path.join(ROOT, "live_snapshot.json")
ET = ZoneInfo("America/New_York")
BOTS = [
    ("consensus", "Consensus (6-book + X)"),
    ("refined", "Refined (Control · Spreads 55-80c)"),
    ("blend", "The Blend (Spreads + 6-book)"),
    ("weather", "Weather V2"),
    ("ingame", "In-Game (TP + 18c Salvage)"),
    ("fade", "Fade (H3 In-Game Dip)"),
    ("fav65", "65-80c Favorites (H6)"),
]
RUN_UNTIL = "Dec 22, 2026 at 9:00 AM ET"
EXIT_TYPES = {"SETTLE", "SELL", "EXIT", "SALVAGE", "TP_FILL", "CLOSE"}
RECENT_N = None  # cap removed Dec 21 2026: export all settled trades
CURVE_N = 80


def log(msg):
    print("[%s] %s" % (datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z"), msg), flush=True)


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
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


def et_short(s):
    d = parse_ts(s)
    return d.astimezone(ET).strftime("%b %d %I:%M %p ET").replace(" 0", " ") if d else ""


def read_json(path, tries=3):
    last = None
    for i in range(tries):
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:  # bot may be mid-write
            last = e
            time.sleep(0.5)
    raise last


def read_jsonl(path):
    rows = []
    if not os.path.exists(path):
        return rows
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass  # partially written trailing line
    except OSError:
        pass
    return rows


def as_items(v):
    if isinstance(v, dict):
        return [(k, x) for k, x in v.items() if isinstance(x, dict)]
    if isinstance(v, list):
        return [(x.get("ticker"), x) for x in v if isinstance(x, dict)]
    return []


def bot_running(home):
    pidf = os.path.join(home, "state", "supervisor.pid")
    try:
        pid = int(open(pidf).read().strip())
        os.kill(pid, 0)
        if os.path.exists(os.path.join(home, "STOP")):
            return "stopped"
        return "running"
    except Exception:
        return "stopped"


def pos_row(key, p):
    entry = p.get("avg_price", p.get("price"))
    mark_bid = p.get("mark_bid", p.get("mtm_bid"))
    mark_val = p.get("mark_value", p.get("mtm_value"))
    cost = p.get("cost")
    unreal = None
    if mark_val is not None and cost is not None:
        unreal = r2(float(mark_val) - float(cost))
    row = {
        "trade_id": p.get("trade_id"), "ticker": p.get("ticker") or key, "title": p.get("title"),
        "url": p.get("url"), "side": (p.get("side") or "").upper(), "contracts": p.get("contracts"),
        "entry_price": entry, "cost": r2(cost), "fee": r2(p.get("fee")),
        "mark_bid": mark_bid, "mark_value": r2(mark_val), "unrealized": unreal,
        "opened_et": et_short(p.get("opened_utc") or p.get("utc")),
        "game_start_et": et_short(p.get("game_start_utc")),
    }
    if unreal is None and p.get("unrealized_pnl") is not None:
        unreal = r2(p.get("unrealized_pnl"))
        row["unrealized"] = unreal
    # requested aliases
    row.update({"qty": row["contracts"], "entry": entry, "mark": mark_bid, "bid": mark_bid,
                "unrealized_pnl": unreal})
    return row


def order_row(key, o, kind):
    cost = o.get("cost_est")
    if cost is None and o.get("limit_price") is not None and o.get("contracts") is not None:
        cost = float(o["limit_price"]) * float(o["contracts"])
    row = {
        "kind": kind, "order_id": o.get("order_id") or o.get("tp_id") or key,
        "ticker": o.get("ticker") or key, "title": o.get("title"), "url": o.get("url"),
        "side": (o.get("side") or "").upper(), "contracts": o.get("contracts"),
        "limit_price": o.get("limit_price"), "cost_est": r2(cost),
        "queue_ahead": o.get("queue_ahead"),
        "placed_et": et_short(o.get("placed_utc") or o.get("posted_utc")),
    }
    row.update({"qty": row["contracts"], "limit": row["limit_price"], "cost": row["cost_est"],
                "time": row["placed_et"]})
    return row


def closed_row(c, ledger_exit=None):
    le = ledger_exit or {}
    entry = c.get("avg_price", c.get("price", le.get("entry_price")))
    exit_price = c.get("exit_price", le.get("price"))
    result = c.get("result", le.get("result"))
    reason = c.get("exit_reason")
    if reason:
        status = "exit: " + str(reason).replace("_", " ")
    elif le.get("type") == "SELL":
        status = "sold early"
    else:
        status = ("settled %s" % result) if result else "closed"
    pnl = c.get("pnl", le.get("pnl"))
    row = {
        "trade_id": c.get("trade_id"), "ticker": c.get("ticker"), "title": c.get("title"), "url": c.get("url"),
        "side": (c.get("side") or "").upper(), "contracts": c.get("contracts"),
        "entry_price": entry, "exit_price": exit_price, "cost": r2(c.get("cost", le.get("entry_cost"))),
        "fee": r2(c.get("fee")), "payout": r2(c.get("payout", le.get("cost_or_payout"))), "pnl": r2(pnl),
        "result": result, "status": status,
        "settled_utc": c.get("settled_utc") or le.get("utc"),
        "settled_et": et_short(c.get("settled_utc") or le.get("utc")),
        "opened_et": et_short(c.get("opened_utc")),
    }
    d = parse_ts(row["settled_utc"])
    # requested aliases
    row.update({"time": d.astimezone(ET).isoformat(timespec="seconds") if d else None,
                "qty": row["contracts"], "entry": entry, "exit": exit_price})
    return row


def build_bot(key, name):
    home = os.path.join(ROOT, "live", key)
    st = read_json(os.path.join(home, "state", "portfolio.json"))
    cycles = read_jsonl(os.path.join(home, "ledger", "cycles.jsonl"))
    trades = read_jsonl(os.path.join(home, "ledger", "trades.jsonl"))
    okc = [c for c in cycles if "equity_mtm" in c]
    last = okc[-1] if okc else {}

    cash = float(st.get("cash", 0.0))
    positions = as_items(st.get("positions"))
    pos_rows = [pos_row(k, p) for k, p in positions]
    pos_cost = sum(float(p.get("cost") or 0) for _, p in positions)
    mark_sum = sum(float(p.get("mark_value", p.get("mtm_value")) or 0) for _, p in positions)
    equity = last.get("equity_mtm")
    if equity is None:
        equity = cash + mark_sum
    open_cost = last.get("open_cost")
    if open_cost is None:
        open_cost = pos_cost

    exits = {t.get("trade_id"): t for t in trades if t.get("type") in EXIT_TYPES}
    closed = [c for c in (st.get("closed") or []) if isinstance(c, dict)]
    closed_ids = {c.get("trade_id") for c in closed}
    rows = [closed_row(c, exits.get(c.get("trade_id"))) for c in closed]
    for tid, t in exits.items():
        if tid not in closed_ids:
            rows.append(closed_row({"trade_id": tid, "ticker": t.get("ticker"), "title": t.get("title"),
                                    "url": t.get("url"), "side": t.get("side"), "contracts": t.get("contracts"),
                                    "cost": t.get("entry_cost"), "pnl": t.get("pnl"), "result": t.get("result"),
                                    "settled_utc": t.get("utc")}, t))
    rows.sort(key=lambda r: parse_ts(r["settled_utc"]) or datetime.min.replace(tzinfo=timezone.utc))
    realized = sum(float(r["pnl"] or 0) for r in rows)
    wins = sum(1 for r in rows if (r["pnl"] or 0) > 0)
    losses = sum(1 for r in rows if (r["pnl"] or 0) < 0)
    flat = len(rows) - wins - losses

    resting = [order_row(k, o, "entry") for k, o in as_items(st.get("open_orders"))]
    pos_by_ticker = {(p.get("ticker") or k): p for k, p in positions}
    for k, o in as_items(st.get("tp_orders")):
        row = order_row(k, o, "take_profit")
        p = pos_by_ticker.get(o.get("pos_key") or o.get("ticker") or k)
        if p:
            if row["contracts"] is None:
                row["contracts"] = p.get("contracts")
            row["title"] = row["title"] or p.get("title")
            row["url"] = row["url"] or p.get("url")
            row["side"] = row["side"] or (p.get("side") or "").upper()
            if row["cost_est"] is None and row["limit_price"] is not None and row["contracts"] is not None:
                row["cost_est"] = r2(float(row["limit_price"]) * float(row["contracts"]))
        row["cost"] = row["cost_est"]
        resting.append(row)

    step = max(1, len(okc) // CURVE_N)
    curve = okc[::step]
    if okc and curve[-1] is not okc[-1]:
        curve = curve + [okc[-1]]
    start = float(st.get("start_bankroll", 1000.0))
    equity = float(equity)
    lc = et_short(last.get("utc") or st.get("last_cycle_utc"))
    return {
        "key": key, "name": name, "status": bot_running(home),
        "start_bankroll": start,
        "equity": r2(equity), "mtm_pnl": r2(equity - start),
        "mtm_roi_pct": r2((equity - start) / start * 100) if start else None,
        "cash": r2(cash), "open_cost": r2(open_cost), "positions_cost": r2(pos_cost),
        "positions_mark_value": r2(mark_sum),
        "realized": r2(realized), "wins": wins, "losses": losses, "flat": flat,
        "win_rate_pct": r2(wins / (wins + losses) * 100) if (wins + losses) else None,
        "settled": len(rows), "open_count": len(pos_rows), "resting_count": len(resting),
        "resting_entries": sum(1 for r in resting if r["kind"] == "entry"),
        "resting_take_profits": sum(1 for r in resting if r["kind"] == "take_profit"),
        "last_cycle_et": lc, "last_cycle_status": last.get("status"),
        "started_et": et_short(st.get("started_utc")),
        "open_positions": pos_rows, "resting_orders": resting, "pending_orders": resting,
        # ALL settled/closed trades, newest first (no cap; field name kept for compatibility)
        "recent_settled": list(reversed(rows)),
        "all_settled_count": len(rows),
        "equity_curve": [{"t": et_short(c.get("utc")), "v": r2(c["equity_mtm"])} for c in curve],
        # camelCase aliases kept for compatibility with the earlier snapshot format
        "openCost": r2(open_cost), "openCount": len(pos_rows), "pendingCount": len(resting),
        "lastCycle": lc,
    }


def build_snapshot():
    now = datetime.now(timezone.utc)
    now_et = now.astimezone(ET)
    accounts, errors = [], []
    for key, name in BOTS:
        try:
            accounts.append(build_bot(key, name))
        except Exception as e:
            errors.append("%s: %s: %s" % (key, type(e).__name__, e))
            accounts.append({"key": key, "name": name, "status": "read_error", "error": str(e)})
    good = [a for a in accounts if a.get("status") != "read_error"]
    start = sum(a["start_bankroll"] for a in good)
    equity = sum(a["equity"] for a in good)
    wins = sum(a["wins"] for a in good)
    losses = sum(a["losses"] for a in good)
    totals = {
        "starting_capital": r2(start), "equity": r2(equity), "mtm_pnl": r2(equity - start),
        "mtm_roi_pct": r2((equity - start) / start * 100) if start else None,
        "cash": r2(sum(a["cash"] for a in good)), "open_cost": r2(sum(a["open_cost"] for a in good)),
        "realized": r2(sum(a["realized"] for a in good)),
        "open_count": sum(a["open_count"] for a in good), "resting_count": sum(a["resting_count"] for a in good),
        "settled": sum(a["settled"] for a in good), "wins": wins, "losses": losses,
        "win_rate_pct": r2(wins / (wins + losses) * 100) if (wins + losses) else None,
        "bots_running": sum(1 for a in good if a["status"] == "running"), "bots_total": len(BOTS),
    }
    totals.update({"startingCapital": totals["starting_capital"], "mtmPnl": totals["mtm_pnl"],
                   "mtmRoiPct": totals["mtm_roi_pct"], "openCost": totals["open_cost"],
                   "openCount": totals["open_count"], "pendingCount": totals["resting_count"]})
    snap = {
        "schema": "kalshi-paper-live-snapshot/2",
        "updated_at_et": now_et.strftime("%b %d, %Y %I:%M:%S %p ET").replace(" 0", " "),
        "updated_at_iso": now_et.isoformat(timespec="seconds"),
        "updated_at_utc": now.isoformat(timespec="seconds"),
        "updatedAt": now_et.isoformat(timespec="seconds"),  # ISO-8601 ET, e.g. 2026-12-19T05:35:00-05:00
        "updatedAtLabel": now_et.strftime("%b %d, %Y %I:%M %p ET").replace(" 0", " "),
        "runUntil": RUN_UNTIL,
        "paper_only": True,
        "totals": totals,
        "accounts": accounts,
    }
    if errors:
        snap["errors"] = errors
    # advertise the on-demand live endpoint (cloudflared quick-tunnel URL; may change on reboot)
    try:
        with open(os.path.join(ROOT, "logs", "live_endpoint_url.txt")) as f:
            ep = f.read().strip()
        if ep:
            snap["liveEndpoint"] = ep.rstrip("/") + "/snapshot"
    except OSError:
        pass
    return snap


def write_atomic(snap, path=OUT):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w") as f:
        json.dump(snap, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def push_gist(gist_id):
    err = ""
    try:
        p = subprocess.run(["gh", "gist", "edit", gist_id, OUT], capture_output=True, text=True, timeout=90)
        if p.returncode == 0:
            return True, (p.stdout or "").strip()
        err = (p.stderr or p.stdout or "").strip()
    except Exception as e:
        err = "%s: %s" % (type(e).__name__, e)
    try:
        content = open(OUT).read()
        body = json.dumps({"files": {"live_snapshot.json": {"content": content}}})
        p = subprocess.run(["gh", "api", "-X", "PATCH", "/gists/" + gist_id, "--input", "-"],
                           input=body, capture_output=True, text=True, timeout=90)
        if p.returncode == 0:
            return True, "patched via gh api"
        return False, "%s | api fallback: %s" % (err, (p.stderr or p.stdout).strip())
    except Exception as e:
        return False, "%s | api fallback: %s: %s" % (err, type(e).__name__, e)


def sync_once(gist_id=None):
    snap = build_snapshot()
    write_atomic(snap)
    t = snap["totals"]
    summary = ("snapshot built: equity $%s (%+.2f), cash $%s, open %s, resting %s, settled %s "
               "(%sW/%sL), bots %s" % (t["equity"], t["mtm_pnl"], t["cash"], t["open_count"],
                                        t["resting_count"], t["settled"], t["wins"], t["losses"], len(snap["accounts"])))
    if snap.get("errors"):
        summary += " ERRORS %s" % snap["errors"]
    if gist_id:
        ok, msg = push_gist(gist_id)
        log(("SYNC OK " if ok else "SYNC FAILED ") + "gist %s | %s" % (gist_id, summary) + ("" if ok else " | " + msg))
        return ok
    log(summary)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=int, default=300)
    ap.add_argument("--gist-id", default=None)
    a = ap.parse_args()
    if not a.loop:
        ok = sync_once(a.gist_id)
        sys.exit(0 if ok else 1)
    log("uploader loop started pid %d interval %ds gist %s" % (os.getpid(), a.interval, a.gist_id))
    while True:
        started = time.time()
        try:
            sync_once(a.gist_id)
        except Exception as e:
            log("SYNC ERROR (continuing): %s: %s" % (type(e).__name__, e))
            traceback.print_exc()
        time.sleep(max(5, a.interval - (time.time() - started)))


if __name__ == "__main__":
    main()
