"""fav65 paper account (live/fav65): Wave 1 H6 65-80c pre-game maker favorites + TP + salvage.

- Pre-game passive maker on 65-80c favorites (skips 50-65c), 0.15-4.5h before start (8h NFL).
- Gate: 6-book Power de-vig consensus edge >= +0.5c net of maker fee, >= 3 books, disagreement <= 6c.
- FIFO queue sim; cancel 5 min before start, or if consensus fair drops > 2.5c.
- On fill: resting maker TP sell at min(entry + 15c, 92c); 18c salvage stop (taker, bid >= 2c).
- Flat 2%, 30% max open exposure, 1 entry per game. 45s loop. SHA-256 proof snapshots.
"""
from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

sys.path.insert(0, "/workspace/kalshi-desk")
from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, ROOT, f, iso, now_utc, ts  # noqa: E402
from paper.wave1_common import Wave1Desk, maker_limit  # noqa: E402

log = logging.getLogger("paper.fav65")


class Fav65Desk(Wave1Desk):
    name = "fav65"
    prefix = "FV"

    def scan(self) -> dict:
        c = {"scanned": 0, "in_band": 0, "matched_sb": 0, "placed": 0, "vetoed": 0, "candidates": []}
        lo, hi = float(self.sc.get("min_price", 0.65)), float(self.sc.get("max_price", 0.80))
        min_edge = float(self.sc.get("min_edge", 0.005))
        min_h = float(self.sc.get("min_hours_to_start", 0.15))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        queue_jump = bool(self.sc.get("queue_jump", True))
        max_exp = float((self.cfg.get("risk") or {}).get("max_open_exposure", 300.0))
        now = now_utc()
        for series in self.series_list:
            try:
                markets = self.list_series(series)
            except Exception as exc:  # noqa: BLE001
                log.warning("scan %s failed: %s", series, exc)
                continue
            for m in markets:
                c["scanned"] += 1
                tk = m["ticker"]
                ok, yb, ya = self.liquid(m)
                if not ok or self.game_used(m.get("event_ticker", "")):
                    continue
                mid = round(0.5 * (yb + ya), 4)
                if not (lo <= mid <= hi):
                    continue
                c["in_band"] += 1
                try:
                    sb_eval = self.sb.evaluate_market(m)
                except Exception:  # noqa: BLE001
                    sb_eval = None
                start = self.game_start(m, sb_eval)
                hrs = (start - now).total_seconds() / 3600.0 if start else None
                # maker_limit: +1c queue jump when spread >= 2c (never crosses ask)
                L = maker_limit(yb, ya) if queue_jump else round(yb, 2)
                fee_mult = f(m.get("fee_multiplier"), 1.0)
                fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                fair = float(sb_eval["fair_yes"]) if sb_eval else None
                edge = round(fair - (L + fee_per), 4) if fair is not None else None
                # Fallback: if the +1c improvement kills the edge (or exceeds max price), join best_bid instead.
                if L > round(yb, 2) + 1e-9 and ((edge is not None and edge < min_edge) or L > hi + 1e-9):
                    L = round(yb, 2)
                    fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                    edge = round(fair - (L + fee_per), 4) if fair is not None else None
                in_window = hrs is not None and min_h <= hrs <= self.max_hours(series)
                c["candidates"].append({"ticker": tk, "mid": mid, "bid": yb, "ask": ya, "limit": L,
                                        "hrs_to_start": round(hrs, 2) if hrs is not None else None,
                                        "in_window": in_window, "fair": fair, "edge": edge,
                                        "books": (sb_eval or {}).get("book_count"),
                                        "disagree": (sb_eval or {}).get("book_disagreement")})
                if not sb_eval:
                    continue
                c["matched_sb"] += 1
                if sb_eval.get("disagreement_veto") or not in_window or self.no_new_trades:
                    continue
                if edge < min_edge:
                    c["vetoed"] += 1
                    self._append("decisions.jsonl", {"utc": iso(now), "ticker": tk, "action": "SKIP",
                                                     "reason": "edge_below_min", "limit": L, "fair": fair, "edge": edge})
                    continue
                if self.open_exposure() >= max_exp:
                    continue
                n = self.stake_contracts(L + fee_per)
                if n < 1:
                    continue
                yes_abbr = tk.split("-")[-1].upper()
                for tm in sb_eval.get("teams") or []:
                    if tm.get("full_name") == sb_eval.get("yes_team") and tm.get("abbr"):
                        yes_abbr = tm["abbr"].upper()
                self.place_order(m, L, n, fee_per, {
                    "kind": "fav65_entry", "estimate": fair, "entry_edge": edge, "game_start_utc": sb_eval.get("start_time"),
                    "league": sb_eval.get("league"), "an_game_id": sb_eval.get("an_game_id"), "yes_team_abbr": yes_abbr,
                    "book_count": sb_eval["book_count"], "book_disagreement": sb_eval["book_disagreement"]})
                c["placed"] += 1
                log.info("fav65 order %s L=%.2f n=%d fair=%.3f edge=%+.3f hrs=%.2f", tk, L, n, fair, edge, hrs)
        return c

    def process_orders(self) -> tuple[int, int]:
        fills = cancels = 0
        cancel_before = float(self.sc.get("cancel_before_start_minutes", 5))
        now = now_utc()
        for oid, o in list(self.state["open_orders"].items()):
            tk = o["ticker"]
            try:
                mk = self.api.get(f"/markets/{tk}")[0]["market"]
                ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
            except Exception as exc:  # noqa: BLE001
                log.warning("order check failed %s: %s", oid, exc)
                continue
            if mk.get("status") not in ("active", "open"):
                self.cancel(oid, o, "market_not_open"); cancels += 1; continue
            start = ts(o.get("game_start_utc"))
            if start and (start - now).total_seconds() / 60.0 < cancel_before:
                self.cancel(oid, o, "cancel_5m_before_start"); cancels += 1; continue
            try:
                sb_eval = self.sb.evaluate_market(mk)
            except Exception:  # noqa: BLE001
                sb_eval = None
            if sb_eval and float(sb_eval["fair_yes"]) < float(o["estimate"]) - 0.025:
                self.cancel(oid, o, "consensus_dropped"); cancels += 1; continue
            if self.try_fill_order(oid, o, mk, ob_resp):
                del self.state["open_orders"][oid]
                fills += 1
        return fills, cancels

    def cycle(self) -> dict:
        t0 = time.time()
        self.api.calls = 0
        settled = self.settle_and_mark()
        live = self.manage_live_positions()
        fills, cancels = self.process_orders()
        scan = self.scan()
        self._save()
        st = self.state
        rec = {"utc": iso(now_utc()), "eastern": iso(now_utc().astimezone(ET)), "status": "ok", "strategy": "fav65",
               "cash": round(st["cash"], 4), "open_cost": self.open_exposure(), "equity_mtm": round(self.equity(), 4),
               "open_positions": len(st["positions"]), "open_orders": len(st["open_orders"]),
               "settled": len(settled), "fills": fills, "cancels": cancels, **live, **scan,
               "api_calls": self.api.calls, "secs": round(time.time() - t0, 1)}
        self._append("cycles.jsonl", rec)
        self._append("equity.jsonl", {k: rec[k] for k in ("utc", "cash", "open_cost", "equity_mtm", "open_positions")})
        log.info("cycle %s", {k: v for k, v in rec.items() if k != "candidates"})
        return rec


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until", default="2026-12-22T09:00:00-05:00")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    desk = Fav65Desk()
    until = datetime.fromisoformat(args.until)
    while True:
        if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
            return 0
        desk.no_new_trades = now_utc() >= until
        try:
            desk.cycle()
        except Exception as exc:  # noqa: BLE001
            log.exception("cycle failed: %s", exc)
            desk._append("cycles.jsonl", {"utc": iso(now_utc()), "status": "error", "detail": str(exc)[:500]})
        if args.once:
            return 0
        if desk.no_new_trades and not desk.state["positions"] and not desk.state["open_orders"]:
            (ROOT / "state" / "FINISHED").write_text(iso(now_utc()))
            return 0
        for _ in range(int(desk.cfg["interval_seconds"])):
            if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
                break
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
