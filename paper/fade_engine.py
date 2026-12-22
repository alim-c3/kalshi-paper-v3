"""fade paper account (live/fade): Wave 1 H3 in-game favorite overreaction fade.

- Pre-game: track 55-75c favorites (mid) within 4.5h of start (8h NFL); persist anchors. NO pre-game bets.
- In-game (first 55% of game): if tracked favorite's ask <= anchor - 15c and ask >= 25c, post passive maker bid.
- Cancel resting bid if stale > 15 min or game > 60% elapsed.
- Exits: 18c salvage stop (taker, bid >= 2c); otherwise hold to settlement. Peak bid logged for TP audit.
- Flat 2%, 30% max open exposure, 1 entry per game. 45s loop. SHA-256 proof snapshots.
"""
from __future__ import annotations

import json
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
from paper.wave1_common import TYPICAL_GAME_MINUTES, Wave1Desk, maker_limit  # noqa: E402

log = logging.getLogger("paper.fade")


class FadeDesk(Wave1Desk):
    name = "fade"
    prefix = "FD"

    def __init__(self):
        super().__init__()
        self.anchors = self.state.setdefault("anchors", {})

    def save_anchors(self):
        (self.dir_state / "anchors.json").write_text(json.dumps(self.anchors, indent=2, sort_keys=True))

    def scan(self) -> dict:
        c = {"scanned": 0, "liquid": 0, "anchors_tracked": 0, "in_game_checked": 0, "fade_triggers": 0,
             "placed": 0, "dead_game_vetoes": 0, "matched_sb": 0}
        lo, hi = float(self.sc.get("anchor_min", 0.55)), float(self.sc.get("anchor_max", 0.75))
        drop = float(self.sc.get("drop_delta", 0.15))
        floor = float(self.sc.get("entry_floor", 0.25))
        prog_max = float(self.sc.get("entry_max_game_progress", 0.55))
        dead_fair = float(self.sc.get("dead_game_live_fair", 0.20))
        maker_rate = float(self.sc.get("maker_rate", 0.0175))
        max_exp = float((self.cfg.get("risk") or {}).get("max_open_exposure", 300.0))
        now = now_utc()
        for series in self.series_list:
            try:
                markets = self.list_series(series)
            except Exception as exc:  # noqa: BLE001
                log.warning("scan %s failed: %s", series, exc)
                continue
            dur = TYPICAL_GAME_MINUTES.get(series, 170.0)
            for m in markets:
                c["scanned"] += 1
                tk = m["ticker"]
                ok, yb, ya = self.liquid(m)
                sb_eval = None
                try:
                    sb_eval = self.sb.evaluate_market(m)
                except Exception:  # noqa: BLE001
                    sb_eval = None
                if sb_eval:
                    c["matched_sb"] += 1
                start = self.game_start(m, sb_eval)
                if not start:
                    continue
                hrs = (start - now).total_seconds() / 3600.0
                mid = round(0.5 * (yb + ya), 4)
                if hrs > 0:
                    if ok and hrs <= self.max_hours(series) and lo <= mid <= hi:
                        a = self.anchors.get(tk, {})
                        self.anchors[tk] = {
                            "ticker": tk, "event_ticker": m.get("event_ticker"), "title": m.get("title"),
                            "series": series, "anchor_mid": mid, "anchor_bid": yb, "anchor_ask": ya,
                            "first_seen_utc": a.get("first_seen_utc", iso(now)), "last_pregame_utc": iso(now),
                            "game_start_utc": iso(start), "start_source": "sportsbook" if (sb_eval or tk in self._start_cache) else "occurrence_minus_3h",
                            "league": (sb_eval or {}).get("league") or a.get("league"),
                            "an_game_id": (sb_eval or {}).get("an_game_id") or a.get("an_game_id"),
                            "yes_team_abbr": tk.split("-")[-1].upper(),
                        }
                    continue
                # ---- in-game ----
                a = self.anchors.get(tk)
                if not a or not ok:
                    continue
                c["in_game_checked"] += 1
                elapsed = (now - start).total_seconds() / 60.0
                if elapsed > dur * prog_max or self.no_new_trades:
                    continue
                if not (ya <= a["anchor_mid"] - drop + 1e-9 and ya >= floor - 1e-9):
                    continue
                c["fade_triggers"] += 1
                if self.game_used(m.get("event_ticker", "")):
                    continue
                live_sb = None
                try:
                    live_sb = self.fetch_live_game_fair(a.get("league"), a.get("an_game_id"), a.get("yes_team_abbr"))
                except Exception:  # noqa: BLE001
                    live_sb = None
                live_edge = round(live_sb["fair_yes"] - ya, 4) if live_sb else None
                if live_sb and live_sb["fair_yes"] < dead_fair:
                    c["dead_game_vetoes"] += 1
                    self._append("decisions.jsonl", {"utc": iso(now), "ticker": tk, "action": "VETO_FADE",
                                                     "reason": "live_books_game_dead", "live_fair": live_sb["fair_yes"]})
                    continue
                if self.open_exposure() >= max_exp:
                    continue
                L = maker_limit(yb, ya)
                fee_per = kalshi_fee(L, 10, maker_rate, f(m.get("fee_multiplier"), 1.0), "centicent") / 10.0
                n = self.stake_contracts(L + fee_per)
                if n < 1 or L <= 0.01:
                    continue
                self.place_order(m, L, n, fee_per, {
                    "kind": "fade_entry", "anchor_mid": a["anchor_mid"], "trigger_ask": ya, "trigger_bid": yb,
                    "drop": round(a["anchor_mid"] - ya, 4), "game_start_utc": a["game_start_utc"],
                    "elapsed_min": round(elapsed, 1), "league": a.get("league"), "an_game_id": a.get("an_game_id"),
                    "yes_team_abbr": a.get("yes_team_abbr"), "live_sb": live_sb, "live_edge": live_edge,
                    "estimate": live_sb["fair_yes"] if live_sb else None})
                c["placed"] += 1
                log.info("fade order %s L=%.2f n=%d anchor=%.3f ask=%.3f live_edge=%s", tk, L, n, a["anchor_mid"], ya, live_edge)
        c["anchors_tracked"] = len(self.anchors)
        self.save_anchors()
        return c

    def process_orders(self) -> tuple[int, int]:
        fills = cancels = 0
        stale_min = float(self.sc.get("order_stale_minutes", 15))
        cancel_prog = float(self.sc.get("cancel_game_progress", 0.60))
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
            dur = TYPICAL_GAME_MINUTES.get(tk.split("-")[0], 170.0)
            age_min = (now - ts(o["placed_utc"])).total_seconds() / 60.0
            if age_min > stale_min:
                self.cancel(oid, o, "stale_15m"); cancels += 1; continue
            if start and (now - start).total_seconds() / 60.0 > dur * cancel_prog:
                self.cancel(oid, o, "game_past_60pct"); cancels += 1; continue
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
        rec = {"utc": iso(now_utc()), "eastern": iso(now_utc().astimezone(ET)), "status": "ok", "strategy": "fade",
               "cash": round(st["cash"], 4), "open_cost": self.open_exposure(), "equity_mtm": round(self.equity(), 4),
               "open_positions": len(st["positions"]), "open_orders": len(st["open_orders"]),
               "settled": len(settled), "fills": fills, "cancels": cancels, **live, **scan,
               "api_calls": self.api.calls, "secs": round(time.time() - t0, 1)}
        self._append("cycles.jsonl", rec)
        self._append("equity.jsonl", {k: rec[k] for k in ("utc", "cash", "open_cost", "equity_mtm", "open_positions")})
        log.info("cycle %s", rec)
        return rec


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until", default="2026-12-22T09:00:00-05:00")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    desk = FadeDesk()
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
