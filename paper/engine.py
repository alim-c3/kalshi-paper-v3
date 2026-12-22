"""Live paper-trading engine. Reads only public Kalshi data, places no orders.

Each cycle:
  1. settle: any open position whose market is settled/finalized pays out from the market's official
     settlement_value_dollars (GET /markets/{ticker}); the raw JSON is saved and hashed.
  2. mark-to-market: open positions are valued at the current best bid for our side.
  3. scan: open markets whose scheduled end is 2-48h away with open interest >= 1000 (GET /markets).
  4. for markets where a side's listed ask falls in a calibrated bucket: pull the order book,
     run the desk agents (infer = calibration estimate, expect = EV after fees, doubt = vetoes,
     reserve = quarter Kelly capped at 5%), apply hard risk limits, and simulate a taker fill by
     walking the real book. Every fill saves the raw market + order book JSON with its SHA-256.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

CODE = Path(__file__).resolve().parent.parent
ROOT = Path(os.environ.get("PAPER_HOME", str(CODE))).resolve()   # one folder per paper account
sys.path.insert(0, "/workspace/kalshi-desk")
sys.path.insert(0, str(CODE))
from kalshi_desk.agents.doubt import DoubtAgent          # noqa: E402
from kalshi_desk.agents.expect import ExpectAgent, kalshi_fee  # noqa: E402
from kalshi_desk.agents.reserve import ReserveAgent      # noqa: E402
from kalshi_desk.models import Estimate, MarketSnapshot  # noqa: E402
from paper.strategy import (Calibration, MIN_OPEN_INTEREST, WINDOW_MAX_HOURS,  # noqa: E402
                            WINDOW_MIN_HOURS, bucket_of)
from paper.families import family, game_key               # noqa: E402

ET = ZoneInfo("America/New_York")
log = logging.getLogger("paper")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def ts(x):
    return datetime.fromisoformat(x.replace("Z", "+00:00")) if x else None


def f(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def market_url(m: dict) -> str:
    series = (m.get("event_ticker") or m["ticker"]).split("-")[0].lower()
    return f"https://kalshi.com/markets/{series}/{(m.get('event_ticker') or '').lower()}"


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.s = requests.Session()
        self.calls = 0

    def get(self, path: str, params=None) -> tuple[dict, bytes, str]:
        for a in range(6):
            try:
                r = self.s.get(self.base + path, params=params, timeout=30)
            except requests.RequestException as exc:
                log.warning("GET %s failed: %s", path, exc)
                time.sleep(2 * (a + 1))
                continue
            self.calls += 1
            time.sleep(0.12)                     # stay well under public rate limits
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 * (a + 1))
                continue
            r.raise_for_status()
            return r.json(), r.content, r.url
        raise RuntimeError(f"GET {path} kept failing")


class PaperDesk:
    def __init__(self, cfg_path: Path = ROOT / "paper.yaml"):
        self.cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        self.api = Api(self.cfg["base_url"])
        self.dir_state = ROOT / "state"
        self.dir_ledger = ROOT / "ledger"
        self.dir_proof = ROOT / "proof"
        for d in (self.dir_state, self.dir_ledger, self.dir_proof / "snapshots", self.dir_proof / "settlements"):
            d.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir_state / "portfolio.json"
        self.cal = Calibration.load(CODE / self.cfg["calibration"])
        self.strategy = self.cfg.get("strategy", "calibrated")
        # 'blend' ("The Blend", added Dec 17, 2026): Refined's sports point-spread filter (spread series only,
        # 55-80c band, 2-6 h to scheduled end, one position per game; all set in live/blend/paper.yaml) on top of
        # the consensus execution layer (6-book agreement, verified X check, passive maker limits, quarter-Kelly
        # <= 3%, hold to settlement). Runs the consensus code path; the only extra is fixed point-spread matching.
        self.blend = self.strategy == "blend"
        if self.blend:
            self.strategy = "consensus"
        self.fav = self.cfg.get("favourite", {"lo": 0.80, "hi": 0.95, "stake_frac": 0.02})
        # 'refined' (added Dec 16 after the loss review): fixed-stake like 'favourite', but only allowed market
        # families, its own price band and hours-to-end window, and one position per game across all series.
        self.ref = self.cfg.get("refined", {})
        if self.strategy == "refined":
            self.fav = {"lo": self.ref["lo"], "hi": self.ref["hi"], "stake_frac": self.ref["stake_frac"]}
        self.fixed = self.strategy in ("favourite", "refined")   # fixed stake, no measured edge required
        if self.strategy == "refined":
            self.win_lo, self.win_hi = float(self.ref["min_hours"]), float(self.ref["max_hours"])
        else:
            self.win_lo, self.win_hi = WINDOW_MIN_HOURS, WINDOW_MAX_HOURS
        self.expect = ExpectAgent(self.cfg)
        self.doubt = DoubtAgent(self.cfg)
        self.reserve = ReserveAgent({"reserve": self.cfg["reserve"], "risk": self.cfg["risk"]})
        self.risk = self.cfg["risk"]
        self.series_cache: dict = {}
        self.sb = None
        if self.strategy == "consensus":
            from paper.sportsbooks import SportsbookConsensus
            ccfg = self.cfg.get("consensus", {})
            self.sb = SportsbookConsensus(
                min_books=int(ccfg.get("min_books", 3)),
                max_disagreement=float(ccfg.get("max_book_disagreement", 0.06)),
                spread_fix=bool(ccfg.get("spread_fix", self.blend)),
                devig_method=str(ccfg.get("devig_method", "multiplicative")),
            )
        self.state = self._load()

    # ---------- state and ledger ----------
    def _load(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        st = {"started_utc": iso(now_utc()), "start_bankroll": float(self.cfg["start_bankroll"]),
              "cash": float(self.cfg["start_bankroll"]), "positions": {}, "closed": [], "trade_seq": 0,
              "day": None, "day_start_equity": None, "trades_today": 0, "cycles": 0}
        self._save(st)
        return st

    def _save(self, st=None) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st or self.state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def _append(self, name: str, rec: dict) -> None:
        with open(self.dir_ledger / name, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    def _csv(self, rec: dict) -> None:
        cols = ["trade_id", "type", "utc", "eastern", "ticker", "title", "url", "side", "contracts", "price",
                "fee", "cost_or_payout", "pnl", "estimate", "ev_per_contract", "snapshot_file", "snapshot_sha256"]
        p = self.dir_ledger / "trades.csv"
        new = not p.exists()
        with open(p, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerow(rec)

    def _snapshot(self, folder: str, name: str, payload: dict) -> tuple[str, str]:
        data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        p = self.dir_proof / folder / name
        p.write_bytes(data)
        return str(p.relative_to(ROOT)), hashlib.sha256(data).hexdigest()

    # ---------- helpers ----------
    def _series(self, series_ticker: str) -> dict:
        if series_ticker not in self.series_cache:
            try:
                self.series_cache[series_ticker] = self.api.get(f"/series/{series_ticker}")[0].get("series", {})
            except Exception:  # noqa: BLE001
                self.series_cache[series_ticker] = {}
        return self.series_cache[series_ticker]

    def open_exposure(self) -> float:
        return sum(p["cost"] for p in self.state["positions"].values())

    def equity(self) -> float:
        return self.state["cash"] + sum(p.get("mark_value", p["cost"]) for p in self.state["positions"].values())

    # ---------- 1. settlement ----------
    def settle_and_mark(self) -> list[dict]:
        out = []
        for tk, p in list(self.state["positions"].items()):
            try:
                m, raw_m, url_m = self.api.get(f"/markets/{tk}")
                m = m["market"]
            except Exception as exc:  # noqa: BLE001
                log.warning("market lookup failed %s: %s", tk, exc)
                continue
            status = m.get("status")
            if status in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                yes_val = f(m["settlement_value_dollars"])
                per = yes_val if p["side"] == "yes" else 1.0 - yes_val
                payout = round(per * p["contracts"], 4)
                pnl = round(payout - p["cost"], 4)
                t = now_utc()
                fn, sha = self._snapshot("settlements", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tk}.json",
                                         {"fetched_utc": iso(t), "request": url_m, "market": m})
                self.state["cash"] = round(self.state["cash"] + payout, 4)
                rec = {"type": "SETTLE", "trade_id": p["trade_id"], "utc": iso(t), "eastern": iso(t.astimezone(ET)),
                       "ticker": tk, "title": p["title"], "url": p["url"], "side": p["side"],
                       "contracts": p["contracts"], "price": per, "fee": 0.0, "cost_or_payout": payout, "pnl": pnl,
                       "result": m.get("result"), "settlement_value_dollars": m.get("settlement_value_dollars"),
                       "settlement_ts": m.get("settlement_ts"), "snapshot_file": fn, "snapshot_sha256": sha,
                       "entry_cost": p["cost"]}
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self.state["closed"].append({**p, "payout": payout, "pnl": pnl, "result": m.get("result"),
                                             "settled_utc": iso(t), "settle_snapshot": fn, "settle_sha256": sha})
                del self.state["positions"][tk]
                out.append(rec)
                continue
            # mark to market on the current best bid for our side
            try:
                ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 1})[0].get("orderbook_fp", {})
                lv = ob.get("yes_dollars" if p["side"] == "yes" else "no_dollars") or []
                bid = f(lv[-1][0]) if lv else 0.0
            except Exception:  # noqa: BLE001
                bid = p.get("mark_bid", 0.0)
            p["mark_bid"] = bid
            p["mark_value"] = round(bid * p["contracts"], 4)
            p["market_status"] = status
        return out

    # ---------- 3. scan ----------
    def list_markets(self) -> list[dict]:
        now = time.time()
        ms, cur, pages = [], None, 0
        while pages < 80:
            params = {"status": "open", "limit": 1000, "mve_filter": "exclude",
                      "min_close_ts": int(now + 60), "max_close_ts": int(now + 16 * 86400)}
            if cur:
                params["cursor"] = cur
            d = self.api.get("/markets", params)[0]
            ms += d.get("markets") or []
            pages += 1
            cur = d.get("cursor")
            if not cur:
                break
        keep = []
        for m in ms:
            if (m.get("market_type") or "binary") != "binary" or f(m.get("open_interest_fp")) < MIN_OPEN_INTEREST:
                continue
            end = ts(m.get("expected_expiration_time")) or ts(m.get("close_time"))
            hrs = (end.timestamp() - now) / 3600
            if not (self.win_lo <= hrs <= self.win_hi):
                continue
            if self.strategy == "refined" and family(m["ticker"].split("-")[0]) not in self.ref["families"]:
                continue   # cheap pre-filter on the series name; consider() re-checks with the series category
            ya, na = f(m.get("yes_ask_dollars"), 1.0), f(m.get("no_ask_dollars"), 1.0)
            if not any(self._listing_ok(a) for a in (ya, na)):   # cheap pre-filter on the listed ask
                continue
            m["_hours_to_end"] = round(hrs, 2)
            keep.append(m)
        keep.sort(key=lambda m: m["_hours_to_end"])
        return keep

    def _listing_ok(self, ask: float) -> bool:
        if bucket_of(ask) is None:
            return False
        if self.fixed:
            return self.fav["lo"] - 0.02 <= ask <= self.fav["hi"] + 0.02
        p, _ = self.cal.estimate(ask)
        return p is not None and p - ask - 0.07 * ask * (1 - ask) >= self.cfg["doubt"]["min_edge"] - 0.01

    def walk_book(self, levels, limit_price: float, max_contracts: int):
        """levels: opposite-side bids, ascending. Buying our side at 1 - their bid."""
        filled, cost, fills = 0, 0.0, []
        for price_s, size_s in reversed(levels or []):
            px = round(1.0 - f(price_s), 4)
            if px > limit_price + 1e-9 or filled >= max_contracts:
                break
            take = int(min(max_contracts - filled, math.floor(f(size_s))))
            if take <= 0:
                continue
            filled += take
            cost += take * px
            fills.append([px, take])
        return filled, round(cost, 4), fills

    def cycle(self) -> dict:
        t0 = time.time()
        st = self.state
        if (ROOT / self.cfg["paths"]["kill_switch"]).exists():
            self._append("cycles.jsonl", {"utc": iso(now_utc()), "status": "halted_kill_switch"})
            return {"status": "halted_kill_switch"}
        settled = self.settle_and_mark()
        order_fills, order_cancels = [], []
        tp_counts = {}
        if self.strategy == "consensus":
            from paper.consensus_engine import log_closing_line_values, manage_take_profits, process_open_orders
            order_fills, order_cancels = process_open_orders(self, self.sb, self.dir_state / "x_news_cache.json")
            tp_counts = manage_take_profits(self, self.sb)
            log_closing_line_values(self, self.sb)
        today = now_utc().astimezone(ET).date().isoformat()
        if st["day"] != today:
            st.update({"day": today, "day_start_equity": self.equity(), "trades_today": 0})
        counts = {"listed": 0, "books": 0, "vetoed": 0, "trades": len(order_fills), "orders_placed": 0, "orders_canceled": len(order_cancels), "settled": len(settled)}
        new_trades, notes = [], []
        try:
            exch = self.api.get("/exchange/status")[0]
        except Exception:  # noqa: BLE001
            exch = {}
        halted = None
        if getattr(self, "no_new_trades", False):
            halted = "run_ended_settling_only"
        elif not exch.get("trading_active", False):
            halted = "exchange_not_trading"
        elif st["day_start_equity"] - self.equity() >= self.risk["daily_loss_stop"]:
            halted = "daily_loss_stop"
        elif st["trades_today"] >= self.risk["max_trades_per_day"] + int(self.risk.get("nfl_extra_trades_per_day", 0)):
            halted = "max_trades_per_day"
        held_events = {p["event_ticker"] for p in st["positions"].values()}
        open_orders = st.get("open_orders") or {}
        held_events |= {o["event_ticker"] for o in open_orders.values()}
        closed_for_games = st["closed"]
        if self.strategy == "consensus" and ((self.cfg.get("consensus", {}) or {}).get("take_profit", {}) or {}).get("allow_reentry_same_game", False):
            # re-entry allowed: games closed early by a take-profit sell may be re-entered pre-game if the entry rule qualifies again
            closed_for_games = [c for c in st["closed"] if not c.get("early_exit")]
        held_games = ({game_key(p.get("event_ticker") or "") for p in list(st["positions"].values()) + closed_for_games + list(open_orders.values())}
                      if self.strategy in ("refined", "consensus") else set())
        held_an_games = ({o.get("an_game_id") for o in list(st["positions"].values()) + closed_for_games + list(open_orders.values()) if o.get("an_game_id")}
                         if self.strategy == "consensus" else set())
        traded = {c["ticker"] for c in st["closed"]} | set(st["positions"]) | {o["ticker"] for o in open_orders.values()}
        if not halted:
            if self.strategy == "consensus":
                from paper.consensus_engine import consider_consensus, list_major_sport_markets
                markets = list_major_sport_markets(self)
            else:
                markets = self.list_markets()
            counts["listed"] = len(markets)
            nfl_extra = int(self.risk.get("nfl_extra_trades_per_day", 0))
            for m in markets:
                used_today = st["trades_today"] + len(st.get("open_orders") or {})
                if used_today >= self.risk["max_trades_per_day"] + nfl_extra:
                    break
                tk = m["ticker"]
                if used_today >= self.risk["max_trades_per_day"] and not tk.startswith("KXNFL"):
                    continue
                if tk in traded or m["event_ticker"] in held_events:
                    continue
                if self.strategy in ("refined", "consensus") and game_key(m["event_ticker"]) in held_games:
                    continue   # one position/order per game across all series
                if self.strategy == "consensus":
                    res = consider_consensus(self, m, self.sb, self.dir_state / "x_news_cache.json")
                else:
                    res = self.consider(m)
                counts["books"] += 1
                if res is None:
                    continue
                if res.get("vetoes"):
                    counts["vetoed"] += 1
                    self._append("decisions.jsonl", res)
                    continue
                if self.strategy == "consensus":
                    if res.get("an_game_id") in held_an_games:
                        # remove duplicate if same game matched under different event_ticker
                        st.get("open_orders", {}).pop(res["order_id"], None)
                        continue
                    held_an_games.add(res.get("an_game_id"))
                    counts["orders_placed"] += 1
                else:
                    counts["trades"] += 1
                new_trades.append(res)
                held_events.add(m["event_ticker"])
                if self.strategy in ("refined", "consensus"):
                    held_games.add(game_key(m["event_ticker"]))
        eq = self.equity()
        st["cycles"] += 1
        st["last_cycle_utc"] = iso(now_utc())
        self._save()
        rec = {"utc": iso(now_utc()), "eastern": iso(now_utc().astimezone(ET)), "status": halted or "ok",
               "cash": round(st["cash"], 4), "open_cost": round(self.open_exposure(), 4), "equity_mtm": round(eq, 4),
               "open_positions": len(st["positions"]), "open_orders": len(st.get("open_orders") or {}),
               **({"tp_orders": len(st.get("tp_orders") or {}), **tp_counts} if self.strategy == "consensus" else {}),
               "api_calls": self.api.calls, "secs": round(time.time() - t0, 1),
               **counts}
        self._append("cycles.jsonl", rec)
        self._append("equity.jsonl", {k: rec[k] for k in ("utc", "cash", "open_cost", "equity_mtm", "open_positions")})
        log.info("cycle %s", rec)
        return rec

    def consider(self, m: dict):
        tk = m["ticker"]
        t = now_utc()
        try:
            mk, raw_m, url_m = self.api.get(f"/markets/{tk}")
            ob_resp, raw_ob, url_ob = self.api.get(f"/markets/{tk}/orderbook", {"depth": 20})
        except Exception as exc:  # noqa: BLE001
            log.warning("book failed %s: %s", tk, exc)
            return None
        mk = mk["market"]
        ob = ob_resp.get("orderbook_fp", {})
        series_ticker = tk.split("-")[0]
        series = self._series(series_ticker)
        if self.strategy == "refined" and family(series_ticker, series.get("category")) not in self.ref["families"]:
            return None
        yes_lv, no_lv = ob.get("yes_dollars") or [], ob.get("no_dollars") or []
        yb, ybs = (f(yes_lv[-1][0]), f(yes_lv[-1][1])) if yes_lv else (None, 0.0)
        nb, nbs = (f(no_lv[-1][0]), f(no_lv[-1][1])) if no_lv else (None, 0.0)
        snap = MarketSnapshot(ticker=tk, event_ticker=mk["event_ticker"], series_ticker=series_ticker,
                              title=mk.get("title") or tk, category=series.get("category", ""),
                              close_time=ts(mk["close_time"]), yes_bid=yb, yes_bid_size=ybs, no_bid=nb, no_bid_size=nbs,
                              volume_24h=f(mk.get("volume_24h_fp")), last_price=f(mk.get("last_price_dollars")) or None,
                              fee_type=series.get("fee_type") or "quadratic",
                              fee_multiplier=f(series.get("fee_multiplier"), 1.0), fetched_at=time.time())
        # infer: calibration estimate for each side at its own ask
        best = None
        for side, ask in (("yes", snap.yes_ask), ("no", snap.no_ask)):
            if ask is None:
                continue
            p_win, bucket = self.cal.estimate(ask)
            if p_win is None:
                continue
            prob_yes = p_win if side == "yes" else 1 - p_win
            est = Estimate(prob_yes=prob_yes, source="calibration", components={"calibration": prob_yes},
                           notes=f"bucket {bucket}")
            cands = [c for c in self.expect.evaluate(snap, est) if c.outcome == side]
            if not cands:
                continue
            if self.fixed:
                if self.fav["lo"] <= ask <= self.fav["hi"]:
                    best = (cands[0], est, bucket)
            elif best is None or cands[0].ev_per_contract > best[0].ev_per_contract:
                best = (cands[0], est, bucket)
        sub = mk.get("yes_sub_title") or ""
        title = (mk.get("title") or "") + (f" ({sub})" if sub and sub.lower() not in (mk.get("title") or "").lower() else "")
        base = {"utc": iso(t), "ticker": tk, "title": title[:160]}
        if best is None:
            return None
        cand, est, bucket = best
        vetoes = self.doubt.review(cand, snap, est)
        if self.fixed:   # this rule buys favourites without requiring a measured edge
            vetoes = [v for v in vetoes if v not in ("edge_below_min", "edge_pct_below_min")]
        if vetoes:
            return {**base, "vetoes": vetoes, "side": cand.outcome, "ask": cand.price,
                    "estimate": round(cand.prob_win, 4), "ev": round(cand.ev_per_contract, 4)}
        eq = self.equity()
        room = self.risk["max_open_exposure"] - self.open_exposure()
        sizing = self.reserve.size(cand, eq, min(room, self.state["cash"]))
        if self.fixed:
            stake = min(eq * self.fav["stake_frac"], self.risk["max_dollars_per_trade"], room, self.state["cash"])
            n = int(math.floor(stake / cand.cost_per_contract + 1e-9))
            n = min(n, int(cand.available_size))
            sizing.contracts, sizing.used_fraction, sizing.reason = n, self.fav["stake_frac"], ("" if n > 0 else "stake_below_one_contract")
        if sizing.contracts <= 0:
            return {**base, "vetoes": [sizing.reason or "size_zero"]}
        limit = round(cand.price + self.risk.get("max_book_walk_ticks", 1) * 0.01, 4)
        opp = no_lv if cand.outcome == "yes" else yes_lv
        filled, notional, fills = self.walk_book(opp, limit, sizing.contracts)
        if filled <= 0:
            return {**base, "vetoes": ["no_fill"]}
        rate = 0.07
        fee = round(sum(kalshi_fee(px, n, rate, snap.fee_multiplier, "centicent") for px, n in fills), 4)
        avg = round(notional / filled, 4)
        cost = round(notional + fee, 4)
        if not self.fixed and filled * cand.prob_win - cost <= 0:
            return {**base, "vetoes": ["ev_negative_after_fill"]}
        if cost > self.risk["max_dollars_per_trade"] + 1e-9 or cost > self.state["cash"]:
            return {**base, "vetoes": ["risk_limit"]}
        self.state["trade_seq"] += 1
        tid = f"P{self.state['trade_seq']:05d}"
        fn, sha = self._snapshot("snapshots", f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tk}.json", {
            "fetched_utc": iso(t), "market_request": url_m, "market": mk,
            "orderbook_request": url_ob, "orderbook": ob_resp, "series_fee": {k: series.get(k) for k in ("fee_type", "fee_multiplier")}})
        rule = (f"favourite buyer: ask {self.fav['lo']:.2f}-{self.fav['hi']:.2f}, fixed {self.fav['stake_frac']:.0%} of equity"
                if self.strategy == "favourite" else
                (f"refined: {'/'.join(self.ref.get('families', []))} only, ask {self.fav['lo']:.2f}-{self.fav['hi']:.2f}, "
                 f"{self.win_lo:g}-{self.win_hi:g} h to scheduled end, one position per game, fixed {self.fav['stake_frac']:.0%} of equity")
                if self.strategy == "refined" else "calibrated edge: estimate - ask - fee >= $0.01, quarter Kelly")
        reasoning = {"strategy": rule, "bucket": bucket,
                     "bucket_stats": self.cal.table.get(bucket), "estimate_win_prob": round(cand.prob_win, 4),
                     "ask": cand.price, "fee_per_contract_est": round(cand.fee_per_contract, 4),
                     "ev_per_contract": round(cand.ev_per_contract, 4), "edge_pct": round(cand.edge_pct, 4),
                     "doubt_checks": ("passed: fresh data, >=2h to close, spread <= $0.05, top size >= 10, price 0.05-0.95, "
                                     "known fee model" + ("" if self.fixed else ", edge >= $0.01 after fee")),
                     "kelly_full": round(sizing.full_kelly, 4), "kelly_used": round(sizing.used_fraction, 4),
                     "equity_at_decision": round(eq, 2), "hours_to_end": m.get("_hours_to_end"), "book_fills": fills}
        url = market_url(mk)
        rec = {"type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)), "ticker": tk,
               "event_ticker": mk["event_ticker"], "title": title[:160], "url": url, "side": cand.outcome,
               "contracts": filled, "price": avg, "fee": fee, "cost_or_payout": cost, "pnl": None,
               "estimate": round(cand.prob_win, 4), "ev_per_contract": round(cand.ev_per_contract, 4),
               "snapshot_file": fn, "snapshot_sha256": sha, "reasoning": reasoning,
               "close_time": mk.get("close_time"), "expected_expiration_time": mk.get("expected_expiration_time")}
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self.state["cash"] = round(self.state["cash"] - cost, 4)
        self.state["trades_today"] += 1
        self.state["positions"][tk] = {"trade_id": tid, "ticker": tk, "event_ticker": mk["event_ticker"],
                                       "title": title[:160], "url": url, "side": cand.outcome, "contracts": filled,
                                       "avg_price": avg, "fee": fee, "cost": cost, "opened_utc": iso(t),
                                       "snapshot_file": fn, "snapshot_sha256": sha, "estimate": round(cand.prob_win, 4),
                                       "close_time": mk.get("close_time"), "mark_value": cost,
                                       "expected_expiration_time": mk.get("expected_expiration_time")}
        self._save()
        return rec


def main() -> int:
    import argparse
    from datetime import timedelta
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until", default="2026-12-22T09:00:00-05:00",
                    help="no new trades after this time; open positions keep settling for up to 7 more days")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    desk = PaperDesk()
    until = datetime.fromisoformat(args.until)
    while True:
        if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
            log.info("STOP kill switch detected; exiting cleanly.")
            return 0
        desk.no_new_trades = now_utc() >= until
        try:
            desk.cycle()
        except Exception as exc:  # noqa: BLE001
            log.exception("cycle failed: %s", exc)
            desk._append("cycles.jsonl", {"utc": iso(now_utc()), "status": "error", "detail": str(exc)[:500]})
        if args.once:
            return 0
        if desk.no_new_trades and (not desk.state["positions"] or now_utc() >= until + timedelta(days=7)):
            (ROOT / "state" / "FINISHED").write_text(iso(now_utc()))
            return 0
        for _ in range(int(desk.cfg["interval_seconds"])):
            if (ROOT / desk.cfg["paths"]["kill_switch"]).exists():
                break
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
