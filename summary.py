"""Print one JSON summary of the backtest and the live paper run, for refreshing the results Page.
Usage: /workspace/kalshi-desk/.venv/bin/python summary.py > state/page_data.json"""
import json, os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
ROOT = os.path.dirname(os.path.abspath(__file__)); os.chdir(ROOT)
ET = ZoneInfo("America/New_York")
def et(s):
    return datetime.fromisoformat(s).astimezone(ET).strftime("%b %d %I:%M %p ET") if s else ""
def etts(t): return datetime.fromtimestamp(t, ET).strftime("%b %d %I:%M %p ET")
def url(tk, ev):
    return f"https://kalshi.com/markets/{tk.split('-')[0].lower()}/{ev.lower()}"
out = {"generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
       "generated_et": datetime.now(ET).strftime("%b %d, %Y %I:%M %p ET")}
bt = json.load(open("backtest/results/summary.json"))
def trade_row(t):
    return {"time": etts(t["t"]), "ticker": t["ticker"], "title": t["title"][:90], "url": url(t["ticker"], t["event_ticker"]),
            "side": t["side"], "contracts": t["n"], "price": t["price"], "fee": t["fee"], "cost": t["cost"],
            "estimate": t["est"], "result": t.get("result"), "pnl": t.get("pnl"), "raw": t["raw_candles"], "sha256": t["raw_candles_sha256"]}
B = {"split": bt["split_utc"], "rules": bt["rules"], "favourite_rule": bt.get("favourite_rule"), "universe": bt["universe"],
     "calibration_train": bt["calibration_train"], "calibration_test_observed": bt["calibration_test_observed"]}
for key in [k for k in bt if k.endswith("_close") or k.endswith("_worst")]:
    st = dict(bt[key]); st.pop("best", None); st.pop("worst", None)
    B[key] = st
def curve_pts(key):
    d = json.load(open(f"backtest/results/{key}_detail.json"))
    curve = d["curve"]; step = max(1, len(curve) // 120)
    pts = curve[::step] + ([curve[-1]] if curve and curve[-1] not in curve[::step] else [])
    return d, [{"label": datetime.fromtimestamp(t, ET).strftime("%b %d"), "value": round(e, 2)} for t, e in pts]
d, B["oos_curve"] = curve_pts("out_of_sample_close")
_, B["is_curve"] = curve_pts("in_sample_close")
B["oos_trades"] = [trade_row(t) for t in d["trades"]]
done = [t for t in d["trades"] if "pnl" in t]
B["oos_best"] = [trade_row(t) for t in sorted(done, key=lambda t: -t["pnl"])[:5]]
B["oos_worst"] = [trade_row(t) for t in sorted(done, key=lambda t: t["pnl"])[:5]]
out["backtest"] = B
def live(acct):
    H = f"live/{acct}"
    if not os.path.exists(f"{H}/state/portfolio.json"):
        return {}
    st = json.load(open(f"{H}/state/portfolio.json"))
    cyc = [json.loads(l) for l in open(f"{H}/ledger/cycles.jsonl")] if os.path.exists(f"{H}/ledger/cycles.jsonl") else []
    okc = [c for c in cyc if "equity_mtm" in c]
    last = okc[-1] if okc else {}
    trades = [json.loads(l) for l in open(f"{H}/ledger/trades.jsonl")] if os.path.exists(f"{H}/ledger/trades.jsonl") else []
    buys = [t for t in trades if t["type"] == "BUY"]; sets = {t["trade_id"]: t for t in trades if t["type"] in ("SETTLE", "SELL")}   # SELL = pre-game take-profit exit (consensus, Dec 17)
    return {"account": acct, "started": et(st["started_utc"]), "cycles": st["cycles"], "last_cycle": et(st.get("last_cycle_utc")),
            "start_bankroll": st["start_bankroll"], "cash": round(st["cash"], 2), "open_cost": round(last.get("open_cost", 0), 2),
            "equity_mtm": round(last.get("equity_mtm", st["cash"]), 2),
            "realized_pnl": round(sum(t["pnl"] for t in sets.values()), 2),
            "open_positions": len(st["positions"]), "open_orders": len(st.get("open_orders") or {}), "settled_trades": len(sets),
            "wins": sum(1 for t in sets.values() if t["pnl"] > 0),
            "errors": sum(1 for c in cyc if c.get("status") == "error"),
            "last_cycle_counts": {k: last.get(k) for k in ("listed", "books", "vetoed", "trades", "settled", "status")},
            "equity_curve": [{"label": et(c["utc"]), "value": c["equity_mtm"]} for c in okc[:: max(1, len(okc) // 100)]],
            "trades": [{"id": b["trade_id"], "time": et(b["utc"]), "ticker": b["ticker"], "title": b["title"][:90], "url": b["url"],
                        "side": b["side"], "contracts": b["contracts"], "price": b["price"], "fee": b["fee"], "cost": b["cost_or_payout"],
                        "estimate": b["estimate"], "ev": b["ev_per_contract"], "snapshot": f"{H}/{b['snapshot_file']}", "sha256": b["snapshot_sha256"],
                        "mark_bid": st["positions"].get(b["ticker"], {}).get("mark_bid"),
                        "status": "open" if b["ticker"] in st["positions"] else (("sold early (take-profit)" if sets.get(b["trade_id"], {}).get("type") == "SELL" else "settled " + str(sets.get(b["trade_id"], {}).get("result", "")))),
                        "payout": sets.get(b["trade_id"], {}).get("cost_or_payout"), "pnl": sets.get(b["trade_id"], {}).get("pnl"),
                        "settle_sha256": sets.get(b["trade_id"], {}).get("snapshot_sha256")} for b in buys]}
ACTIVE = ("consensus", "refined", "blend", "weather")   # weather added Dec 18, 2026   # calibrated + favourite archived Dec 17, 2026
out["live"] = {a: live(a) for a in ACTIVE}
print(json.dumps(out, indent=1))
