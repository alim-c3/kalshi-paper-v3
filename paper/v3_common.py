"""Shared V3 paper-trading infrastructure (Dec 22-29, 2026).

Additive-only module: never modifies V1/V2 engines or Dec 16-22 ledgers.
Paper only: reads public Kalshi / Action Network / Open-Meteo / NWS / METAR data.
No real money, no API keys, no real orders.
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
import yaml

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper.engine import ET, f, iso, market_url, now_utc, ts  # noqa: E402

log = logging.getLogger("paper.v3")

DEFAULT_UNTIL_V3 = "2026-12-29T09:00:00-05:00"
STATE_VERSION = 3


def atomic_write_text(path: Path, text: str) -> None:
    """Atomic file write with fsync + os.replace so state can never corrupt mid-write."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def state_checksum(st: dict) -> str:
    """Deterministic SHA-256 checksum over core accounting state."""
    core = {
        "cash": st.get("cash"),
        "trade_seq": st.get("trade_seq"),
        "positions": st.get("positions"),
        "open_orders": st.get("open_orders"),
        "closed_count": len(st.get("closed") or []),
    }
    raw = json.dumps(core, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def maker_limit(bid: float, ask: float) -> float:
    """Passive maker limit: bid+1c when spread >= 2c, else bid; never crosses ask."""
    L = round(bid + 0.01, 2) if (ask - bid) >= 0.02 - 1e-9 else round(bid, 2)
    if L >= ask:
        L = round(bid, 2)
    return max(0.01, min(0.99, L))


def queue_ahead_at_limit(levels: list, limit_price: float) -> float:
    return round(sum(f(lv[1]) for lv in (levels or []) if f(lv[0]) >= limit_price - 5e-4), 2)


def _ob_levels(ob, side: str) -> list[tuple[float, float]]:
    """Return [(price_c, qty)] resting bids on `side`, best (highest) bid first. Never raises."""
    out: list[tuple[float, float]] = []
    try:
        book = ob
        if isinstance(book, dict):
            for k in ("orderbook_fp", "orderbook"):
                if isinstance(book.get(k), dict):
                    book = book[k]
                    break
        if not isinstance(book, dict):
            return out
        lv = book.get(f"{side}_dollars")
        dollar_fmt = lv is not None
        if lv is None:
            lv = book.get(side)
        if not isinstance(lv, (list, tuple)):
            return out
        for row in lv:
            try:
                if isinstance(row, dict):
                    p_raw = row.get("price", row.get("price_dollars"))
                    q_raw = row.get("quantity", row.get("count", row.get("size")))
                else:
                    p_raw, q_raw = row[0], row[1]
                p = float(p_raw)
                q = float(q_raw)
                if dollar_fmt or p < 1.0 - 1e-9 or (abs(p - 1.0) < 1e-9 and isinstance(p_raw, (float,)) ) or (abs(p - 1.0) < 1e-9 and isinstance(p_raw, str) and "." in p_raw):
                    p *= 100.0
                if q <= 0:
                    continue
                out.append((round(p, 2), round(q, 2)))
            except Exception:  # noqa: BLE001
                continue
        out.sort(key=lambda x: -x[0])
    except Exception:  # noqa: BLE001
        return []
    return out


def queue_ahead_from_orderbook(ob, side: str, limit_price: float) -> float:
    """Resting contracts on `side` at or above our maker limit (the real FIFO queue ahead).

    Reads Kalshi's `orderbook_fp` (falling back to `orderbook` only if absent) and handles both
    dollar-string levels (yes_dollars/no_dollars) and cent-int levels (yes/no), via the same
    parser as summarize_orderbook, so the result equals summarize_orderbook(...)["limit_queue_qty"].
    """
    s = str(side or "yes").lower()
    if s not in ("yes", "no"):
        s = "yes"
    try:
        lim_c = round(float(limit_price) * 100.0, 2)
    except Exception:  # noqa: BLE001
        return 0.0
    return round(sum(q for p_, q in _ob_levels(ob, s) if p_ >= lim_c - 0.05), 2)


def summarize_orderbook(ob: dict, side: str, limit_price: float) -> dict:
    """Log-only top-3 order-book depth / imbalance summary (never affects trading decisions).

    `ob` may be the full /markets/{tk}/orderbook response ({"orderbook_fp": {...}} or
    {"orderbook": {...}}) or the inner book. Levels may be dollar strings (yes_dollars/no_dollars)
    or cent ints (yes/no). Our side's resting bids = exit/support depth; opposite side's resting
    bids = asks on our side. Never raises.
    """
    empty = {
        "side": side, "limit_c": None, "book_seen": False,
        "side_top3_qty": 0.0, "side_within2c_qty": 0.0,
        "opp_top3_qty": 0.0, "opp_within2c_qty": 0.0,
        "imbalance_top3": None, "side_top_levels": [], "opp_top_levels": [],
        "limit_queue_qty": 0.0,
    }
    try:
        s = str(side or "yes").lower()
        if s not in ("yes", "no"):
            s = "yes"
        opp = "no" if s == "yes" else "yes"
        mine = _ob_levels(ob, s)
        theirs = _ob_levels(ob, opp)
        try:
            lim_c = round(float(limit_price) * 100.0, 2) if limit_price is not None else None
        except Exception:  # noqa: BLE001
            lim_c = None

        def top3(levels):
            return round(sum(q for _, q in levels[:3]), 2)

        def within2(levels):
            if not levels:
                return 0.0
            top = levels[0][0]
            return round(sum(q for p, q in levels if p >= top - 2.0 - 1e-6), 2)

        a, b = top3(mine), top3(theirs)
        imb = round((a - b) / (a + b), 3) if (a + b) > 0 else None
        lq = round(sum(q for p, q in mine if lim_c is not None and p >= lim_c - 0.05), 2)
        return {
            "side": s, "limit_c": lim_c, "book_seen": bool(mine or theirs),
            "side_top3_qty": a, "side_within2c_qty": within2(mine),
            "opp_top3_qty": b, "opp_within2c_qty": within2(theirs),
            "imbalance_top3": imb,
            "side_top_levels": [[p, q] for p, q in mine[:3]],
            "opp_top_levels": [[p, q] for p, q in theirs[:3]],
            "limit_queue_qty": lq,
        }
    except Exception:  # noqa: BLE001
        return empty


class FastApi:
    """Thread-safe Kalshi public REST client with hard timeouts and minimal retries."""

    def __init__(self, base: str, connect_timeout: float = 5.0, read_timeout: float = 8.0, max_retries: int = 2):
        self.base = base.rstrip("/")
        self.timeout = (connect_timeout, read_timeout)
        self.max_retries = max_retries
        self.s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self.s.mount("https://", adapter)
        self.s.mount("http://", adapter)
        self.s.headers.update({"User-Agent": "kalshi-paper-v3/3.0"})
        self._lock = threading.Lock()
        self.calls = 0

    def get(self, path: str, params=None) -> tuple[dict, bytes, str]:
        last_err = None
        for attempt in range(self.max_retries + 1):
            try:
                r = self.s.get(self.base + path, params=params, timeout=self.timeout)
                with self._lock:
                    self.calls += 1
                if r.status_code == 429 or r.status_code >= 500:
                    last_err = f"HTTP {r.status_code}"
                    if attempt < self.max_retries:
                        time.sleep(0.8 * (attempt + 1))
                        continue
                    r.raise_for_status()
                r.raise_for_status()
                return r.json(), r.content, r.url
            except requests.RequestException as exc:
                last_err = str(exc)
                if attempt < self.max_retries:
                    time.sleep(0.6 * (attempt + 1))
                    continue
        raise RuntimeError(f"GET {path} failed: {last_err}")

    def list_series(self, series: str, status: str = "open", max_pages: int = 3) -> list[dict]:
        out, cursor = [], None
        for _ in range(max_pages):
            params = {"series_ticker": series, "status": status, "limit": 200}
            if cursor:
                params["cursor"] = cursor
            resp = self.get("/markets", params)[0]
            out.extend(resp.get("markets") or [])
            cursor = resp.get("cursor")
            if not cursor:
                break
        return out

    def list_series_many(self, series_list: list[str], max_workers: int = 4) -> dict[str, list[dict]]:
        res: dict[str, list[dict]] = {}

        def _one(s: str):
            try:
                return s, self.list_series(s)
            except Exception as exc:  # noqa: BLE001
                log.warning("list_series %s failed: %s", s, exc)
                return s, []

        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(series_list)))) as ex:
            for s, mkts in ex.map(_one, series_list):
                res[s] = mkts
        return res

    def get_markets_many(self, tickers: list[str], max_workers: int = 4) -> dict[str, dict | None]:
        res: dict[str, dict | None] = {}
        uniq = list(dict.fromkeys(tickers))
        if not uniq:
            return res

        def _one(tk: str):
            try:
                d, _, url = self.get(f"/markets/{tk}")
                return tk, {"market": d["market"], "url": url}
            except Exception as exc:  # noqa: BLE001
                log.warning("get_market %s failed: %s", tk, exc)
                return tk, None

        with ThreadPoolExecutor(max_workers=min(max_workers, len(uniq))) as ex:
            for tk, val in ex.map(_one, uniq):
                res[tk] = val
        return res


class V3Desk:
    """Base V3 paper portfolio with variable 1-3% sizing, 3% per-group cap,
    30% max open exposure, 10% DD throttle, atomic state, CLV logging, and SHA-256 proofs."""

    name = "v3_base"
    prefix = "V3"

    def __init__(self, home_dir: Path | None = None):
        self.root = Path(home_dir or os.environ.get("PAPER_HOME", str(CODE))).resolve()
        cfg_path = self.root / "paper.yaml"
        self.cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        self.api = FastApi(self.cfg.get("base_url", "https://api.elections.kalshi.com/trade-api/v2"))
        self.dir_state = self.root / "state"
        self.dir_ledger = self.root / "ledger"
        self.dir_proof = self.root / "proof"
        for sub in ("snapshots", "settlements", "trades", "orders", "exits"):
            (self.dir_proof / sub).mkdir(parents=True, exist_ok=True)
        self.dir_state.mkdir(parents=True, exist_ok=True)
        self.dir_ledger.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir_state / "portfolio.json"
        self.risk = self.cfg.get("risk") or {}
        self.sc = self.cfg.get(self.name) or self.cfg.get("v3") or {}
        self.no_new_trades = False
        self.state = self._load()

    # --------------------------------------------------------- state & proofs
    def _load(self) -> dict:
        if self.state_path.exists():
            st = json.loads(self.state_path.read_text(encoding="utf-8"))
            st.setdefault("open_orders", {})
            st.setdefault("positions", {})
            st.setdefault("closed", [])
            st.setdefault("peak_equity", float(st.get("start_bankroll", 1000.0)))
            st.setdefault("state_version", STATE_VERSION)
            return st
        bankroll = float(self.cfg.get("start_bankroll", 1000.0))
        st = {
            "state_version": STATE_VERSION,
            "strategy": self.name,
            "started_utc": iso(now_utc()),
            "start_bankroll": bankroll,
            "peak_equity": bankroll,
            "cash": bankroll,
            "positions": {},
            "open_orders": {},
            "closed": [],
            "trade_seq": 0,
            "day": None,
            "day_start_equity": bankroll,
            "trades_today": 0,
            "cycles": 0,
            "last_cycle_started_utc": None,
            "last_cycle_finished_utc": None,
            "last_cycle_started_et": None,
            "last_cycle_finished_et": None,
            "cycle_duration_s": None,
            "run_gap_s": None,
        }
        self._save(st)
        return st

    def _save(self, st: dict | None = None) -> None:
        obj = st or self.state
        obj["state_version"] = STATE_VERSION
        obj["checksum"] = state_checksum(obj)
        atomic_write_text(self.state_path, json.dumps(obj, indent=2, sort_keys=True))

    def _append(self, name: str, rec: dict) -> None:
        with open(self.dir_ledger / name, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    def _csv(self, rec: dict) -> None:
        cols = [
            "trade_id", "type", "utc", "eastern", "ticker", "title", "url", "side",
            "contracts", "price", "fee", "cost_or_payout", "pnl", "estimate",
            "ev_per_contract", "tier_pct", "exit_reason", "clv_kalshi_c", "clv_books_c",
            "snapshot_file", "snapshot_sha256",
        ]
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
        atomic_write_bytes(p, data)
        return str(p.relative_to(self.root)), hashlib.sha256(data).hexdigest()

    def _next_id(self) -> str:
        self.state["trade_seq"] = int(self.state.get("trade_seq", 0)) + 1
        return f"{self.prefix}-{self.state['trade_seq']:04d}"

    # --------------------------------------------------------- portfolio math & guards
    def open_positions_cost(self) -> float:
        return round(sum(f(p.get("cost")) for p in self.state["positions"].values()), 4)

    def open_orders_cost(self) -> float:
        return round(sum(f(o.get("cost_est")) for o in self.state["open_orders"].values()), 4)

    def open_exposure(self) -> float:
        return round(self.open_positions_cost() + self.open_orders_cost(), 4)

    def equity(self) -> float:
        mtm = sum(f(p.get("mark_value", p.get("cost"))) for p in self.state["positions"].values())
        return round(f(self.state["cash"]) + mtm, 4)

    def drawdown_pct(self) -> float:
        eq = self.equity()
        pk = max(f(self.state.get("peak_equity"), self.state["start_bankroll"]), eq)
        self.state["peak_equity"] = round(pk, 4)
        return round(max(0.0, (pk - eq) / pk), 6) if pk > 0 else 0.0

    def is_dd_throttled(self) -> bool:
        dd_limit = float(self.risk.get("drawdown_throttle_pct", 0.10))
        return self.drawdown_pct() >= dd_limit - 1e-9

    def max_open_exposure_dollars(self) -> float:
        frac = float(self.risk.get("max_open_exposure_frac", 0.30))
        hard = float(self.risk.get("max_open_exposure", 300.0))
        return min(hard, round(self.equity() * frac, 4))

    def group_exposure(self, group_key: str) -> float:
        tot = 0.0
        for p in self.state["positions"].values():
            if p.get("group_key") == group_key:
                tot += f(p.get("cost"))
        for o in self.state["open_orders"].values():
            if o.get("group_key") == group_key:
                tot += f(o.get("cost_est"))
        return round(tot, 4)

    def group_count(self, group_key: str) -> int:
        n = sum(1 for p in self.state["positions"].values() if p.get("group_key") == group_key)
        n += sum(1 for o in self.state["open_orders"].values() if o.get("group_key") == group_key)
        return n

    def allowed_dollars_for_trade(self, tier_frac: float, group_key: str) -> tuple[float, float]:
        """Apply 1-3% tier, 10% DD throttle (to 1%), 3% per-group cap, and 30% open exposure cap.
        Returns (dollars_allowed, effective_tier_frac)."""
        eq = self.equity()
        eff_frac = min(0.03, max(0.01, float(tier_frac)))
        if self.is_dd_throttled():
            eff_frac = min(eff_frac, 0.01)
        group_cap = round(eq * float(self.risk.get("max_group_frac", 0.03)), 4)
        rem_group = max(0.0, group_cap - self.group_exposure(group_key))
        rem_open = max(0.0, self.max_open_exposure_dollars() - self.open_exposure())
        rem_cash = max(0.0, f(self.state["cash"]))
        want = round(eq * eff_frac, 4)
        allowed = round(min(want, rem_group, rem_open, rem_cash), 4)
        return allowed, eff_frac

    def reset_day_if_needed(self) -> None:
        today = now_utc().astimezone(ET).strftime("%Y-%m-%d")
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_start_equity"] = self.equity()
            self.state["trades_today"] = 0

    def cancel_all_orders(self, reason: str) -> int:
        n = 0
        t = now_utc()
        for oid, o in list(self.state["open_orders"].items()):
            del self.state["open_orders"][oid]
            self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(t), "order_id": oid,
                                          "ticker": o.get("ticker"), "reason": reason})
            n += 1
        return n

    # --------------------------------------------------------- side pricing helpers
    @staticmethod
    def side_bid_ask(m: dict, side: str) -> tuple[float, float]:
        yb = f(m.get("yes_bid_dollars"))
        ya = f(m.get("yes_ask_dollars"))
        if side == "yes":
            return yb, ya
        nb = f(m.get("no_bid_dollars"), round(1.0 - ya, 4) if ya > 0 else 0.0)
        na = f(m.get("no_ask_dollars"), round(1.0 - yb, 4) if yb > 0 else 1.0)
        return nb, na

    @staticmethod
    def side_mid(m: dict, side: str) -> float | None:
        b, a = V3Desk.side_bid_ask(m, side)
        if b > 0 and a > 0:
            return round(0.5 * (b + a), 4)
        if b > 0:
            return round(b, 4)
        if a > 0 and a < 1.0:
            return round(a, 4)
        return None

    # --------------------------------------------------------- settlement, MTM & CLV hook
    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        """Override in subclasses to record true CLV at the right reference time."""
        return None

    def settle_and_mark(self) -> list[dict]:
        out = []
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
        for tk in tickers:
            p = self.state["positions"].get(tk)
            if not p:
                continue
            item = fetched.get(tk)
            if not item:
                continue
            m = item["market"]
            url_m = item["url"]
            status = m.get("status")
            if status in ("settled", "finalized") and m.get("settlement_value_dollars") is not None:
                yes_val = f(m["settlement_value_dollars"])
                per = yes_val if p["side"] == "yes" else 1.0 - yes_val
                payout = round(per * p["contracts"], 4)
                pnl = round(payout - p["cost"], 4)
                t = now_utc()
                fn, sha = self._snapshot(
                    "settlements",
                    f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tk}.json",
                    {"fetched_utc": iso(t), "request": url_m, "market": m},
                )
                self.state["cash"] = round(f(self.state["cash"]) + payout, 4)
                rec = {
                    "type": "SETTLE", "trade_id": p["trade_id"], "utc": iso(t),
                    "eastern": iso(t.astimezone(ET)), "ticker": tk, "title": p["title"],
                    "url": p["url"], "side": p["side"], "contracts": p["contracts"],
                    "price": per, "fee": 0.0, "cost_or_payout": payout, "pnl": pnl,
                    "entry_price": p.get("price"), "entry_cost": p.get("cost"),
                    "tier_pct": p.get("tier_pct"), "group_key": p.get("group_key"),
                    "result": m.get("result"), "settlement_value_dollars": m.get("settlement_value_dollars"),
                    "peak_bid": p.get("peak_bid"), "min_bid": p.get("min_bid"),
                    "clv_kalshi_c": p.get("clv_kalshi_c"), "clv_books_c": p.get("clv_books_c"),
                    "clv_ts_utc": p.get("clv_ts_utc"),
                    "snapshot_file": fn, "snapshot_sha256": sha,
                }
                self._append("trades.jsonl", rec)
                self._csv(rec)
                self.state["closed"].append({
                    **p, "payout": payout, "pnl": pnl, "result": m.get("result"),
                    "settled_utc": iso(t), "early_exit": False, "exit_reason": "settlement",
                })
                del self.state["positions"][tk]
                out.append(rec)
            else:
                bid, ask = self.side_bid_ask(m, p["side"])
                p["mark_bid"] = round(bid, 4)
                p["mark_ask"] = round(ask, 4)
                p["mark_value"] = round(bid * p["contracts"], 4)
                p["unrealized_pnl"] = round(p["mark_value"] - f(p["cost"]), 4)
                if bid > 0:
                    p["peak_bid"] = round(max(f(p.get("peak_bid"), bid), bid), 4)
                    p["min_bid"] = round(min(f(p.get("min_bid"), bid), bid), 4)
                self._maybe_log_clv(tk, p, m)
        return out

    # --------------------------------------------------------- exit execution
    def sell_position(
        self,
        tk: str,
        p: dict,
        m: dict,
        sell_price: float,
        exit_reason: str,
        is_taker: bool = True,
        contracts_to_sell: int | None = None,
    ) -> dict:
        total_n = int(p["contracts"])
        n = total_n if contracts_to_sell is None else max(1, min(total_n, int(contracts_to_sell)))
        is_partial = n < total_n
        rate = float(self.cfg.get("expect", {}).get("taker_rate", 0.07)) if is_taker else float(self.sc.get("maker_rate", 0.0175))
        fee_mult = f(m.get("fee_multiplier"), 1.0)
        fee = round(kalshi_fee(sell_price, n, rate, fee_mult, "centicent"), 4)
        proceeds = round(sell_price * n - fee, 4)
        alloc_cost = round(f(p["cost"]) * (n / total_n), 4)
        pnl = round(proceeds - alloc_cost, 4)
        t = now_utc()
        fn, sha = self._snapshot(
            "exits",
            f"{t.strftime('%Y%m%dT%H%M%SZ')}_{p['trade_id']}_{exit_reason}.json",
            {
                "fetched_utc": iso(t), "exit_reason": exit_reason, "is_taker": is_taker,
                "sell_price": sell_price, "contracts": n, "fee": fee, "proceeds": proceeds,
                "pnl": pnl, "position": p, "market": m,
            },
        )
        self.state["cash"] = round(f(self.state["cash"]) + proceeds, 4)
        rec = {
            "type": "SELL", "trade_id": p["trade_id"], "utc": iso(t),
            "eastern": iso(t.astimezone(ET)), "ticker": tk, "title": p["title"],
            "url": p["url"], "side": p["side"], "contracts": n, "price": sell_price,
            "fee": fee, "cost_or_payout": proceeds, "pnl": pnl,
            "entry_price": p.get("price"), "entry_cost": alloc_cost,
            "tier_pct": p.get("tier_pct"), "group_key": p.get("group_key"),
            "exit_reason": exit_reason, "partial_exit": is_partial,
            "peak_bid": p.get("peak_bid"), "min_bid": p.get("min_bid"),
            "clv_kalshi_c": p.get("clv_kalshi_c"), "clv_books_c": p.get("clv_books_c"),
            "clv_ts_utc": p.get("clv_ts_utc"),
            "snapshot_file": fn, "snapshot_sha256": sha,
        }
        self._append("trades.jsonl", rec)
        self._csv(rec)
        self.state["closed"].append({
            **p, "contracts": n, "cost": alloc_cost, "payout": proceeds, "pnl": pnl,
            "result": f"early_exit_{exit_reason}", "early_exit": True,
            "partial_exit": is_partial, "exit_reason": exit_reason,
            "exit_price": sell_price, "settled_utc": iso(t),
        })
        if is_partial:
            rem_n = total_n - n
            p["contracts"] = rem_n
            p["cost"] = round(f(p["cost"]) - alloc_cost, 4)
            p["fee"] = round(f(p.get("fee")) * (rem_n / total_n), 4)
            p["partial_tp_done"] = True
            p["mark_value"] = round(f(p.get("mark_bid", sell_price)) * rem_n, 4)
        else:
            self.state["positions"].pop(tk, None)
        log.info("[%s] EXIT %s %s n=%d @ %.2f pnl=%+.2f", self.name, exit_reason, tk, n, sell_price, pnl)
        return rec

    # --------------------------------------------------------- fill recording
    def record_buy(
        self,
        m: dict,
        side: str,
        price: float,
        contracts: int,
        fee: float,
        meta: dict,
        extra_proof: dict | None = None,
    ) -> dict:
        t = now_utc()
        tid = self._next_id()
        tk = m["ticker"]
        cost = round(price * contracts + fee, 4)
        fn, sha = self._snapshot(
            "trades",
            f"{t.strftime('%Y%m%dT%H%M%SZ')}_{tid}_{tk}.json",
            {"fetched_utc": iso(t), "side": side, "price": price, "contracts": contracts,
             "fee": fee, "cost": cost, "meta": meta, "market": m, "extra": extra_proof or {}},
        )
        bid, ask = self.side_bid_ask(m, side)
        self.state["cash"] = round(f(self.state["cash"]) - cost, 4)
        self.state["trades_today"] = int(self.state.get("trades_today", 0)) + 1
        pos = {
            "trade_id": tid, "ticker": tk, "event_ticker": m.get("event_ticker"),
            "title": m.get("title", ""), "url": market_url(m), "side": side,
            "contracts": contracts, "price": price, "fee": fee, "cost": cost,
            "opened_utc": iso(t), "mark_bid": round(bid, 4), "mark_ask": round(ask, 4),
            "mark_value": round(bid * contracts, 4), "peak_bid": round(max(bid, price), 4),
            "min_bid": round(bid if bid > 0 else price, 4),
            "snapshot_file": fn, "snapshot_sha256": sha,
            **meta,
        }
        self.state["positions"][tk] = pos
        rec = {
            "type": "BUY", "trade_id": tid, "utc": iso(t), "eastern": iso(t.astimezone(ET)),
            "ticker": tk, "title": pos["title"], "url": pos["url"], "side": side,
            "contracts": contracts, "price": price, "fee": fee, "cost_or_payout": cost,
            "pnl": None, "estimate": meta.get("estimate"), "ev_per_contract": meta.get("entry_edge"),
            "tier_pct": meta.get("tier_pct"), "group_key": meta.get("group_key"),
            "snapshot_file": fn, "snapshot_sha256": sha,
        }
        if isinstance(meta, dict) and meta.get("book_depth") is not None:
            rec["book_depth"] = meta.get("book_depth")  # log-only order-book depth at order placement
        self._append("trades.jsonl", rec)
        self._csv(rec)
        log.info("[%s] BUY %s %s %s n=%d @ %.2f cost=$%.2f tier=%.0f%% edge=%+.3f",
                 self.name, tid, tk, side.upper(), contracts, price, cost,
                 float(meta.get("tier_pct", 0)) * 100, float(meta.get("entry_edge") or 0))
        return rec

    # --------------------------------------------------------- cycle wrapper
    def run_cycle(self, until_dt: datetime) -> dict:
        t0 = time.time()
        started = now_utc()
        prev_fin = ts(self.state.get("last_cycle_finished_utc"))
        run_gap_s = round((started - prev_fin).total_seconds(), 1) if prev_fin else 0.0
        self.api.calls = 0
        self.reset_day_if_needed()

        self.no_new_trades = started >= until_dt
        deadline_cancels = 0
        if self.no_new_trades and self.state["open_orders"]:
            deadline_cancels = self.cancel_all_orders("deadline_reached")

        details = self._cycle_impl()

        finished = now_utc()
        dur = round(time.time() - t0, 2)
        eq = self.equity()
        dd = self.drawdown_pct()
        self.state["cycles"] = int(self.state.get("cycles", 0)) + 1
        self.state["last_cycle_utc"] = iso(finished)
        self.state["last_cycle_started_utc"] = iso(started)
        self.state["last_cycle_finished_utc"] = iso(finished)
        self.state["last_cycle_started_et"] = started.astimezone(ET).strftime("%b %d %I:%M:%S %p ET")
        self.state["last_cycle_finished_et"] = finished.astimezone(ET).strftime("%b %d %I:%M:%S %p ET")
        self.state["cycle_duration_s"] = dur
        self.state["run_gap_s"] = run_gap_s
        self._save()

        rec = {
            "utc": iso(finished),
            "eastern": iso(finished.astimezone(ET)),
            "started_et": self.state["last_cycle_started_et"],
            "status": "ok",
            "strategy": self.name,
            "cash": round(f(self.state["cash"]), 4),
            "open_cost": self.open_exposure(),
            "equity_mtm": eq,
            "peak_equity": self.state["peak_equity"],
            "drawdown_pct": round(dd * 100.0, 2),
            "dd_throttled": self.is_dd_throttled(),
            "open_positions": len(self.state["positions"]),
            "open_orders": len(self.state["open_orders"]),
            "deadline_cancels": deadline_cancels,
            "no_new_trades": self.no_new_trades,
            "api_calls": self.api.calls,
            "secs": dur,
            "run_gap_s": run_gap_s,
            **details,
        }
        self._append("cycles.jsonl", rec)
        self._append("equity.jsonl", {k: rec[k] for k in ("utc", "cash", "open_cost", "equity_mtm", "open_positions")})
        log.info("[%s] cycle #%d done in %.2fs (gap=%.0fs, calls=%d, eq=$%.2f, open=%d, ord=%d)",
                 self.name, self.state["cycles"], dur, run_gap_s, self.api.calls, eq,
                 rec["open_positions"], rec["open_orders"])
        return rec

    def _cycle_impl(self) -> dict:
        raise NotImplementedError


def run_cli(desk_cls, default_until: str = DEFAULT_UNTIL_V3) -> int:
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--until", default=default_until)
    ap.add_argument("--home", default=None)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    desk = desk_cls(home_dir=Path(args.home) if args.home else None)
    until = datetime.fromisoformat(args.until)
    interval = int(desk.cfg.get("interval_seconds", 90))
    kill_path = desk.root / desk.cfg.get("paths", {}).get("kill_switch", "STOP")
    while True:
        if kill_path.exists():
            return 0
        try:
            desk.run_cycle(until)
        except Exception as exc:  # noqa: BLE001
            log.exception("[%s] cycle failed: %s", desk.name, exc)
            desk._append("cycles.jsonl", {"utc": iso(now_utc()), "status": "error", "detail": str(exc)[:500]})
        if args.once:
            return 0
        if desk.no_new_trades and not desk.state["positions"] and not desk.state["open_orders"]:
            atomic_write_text(desk.dir_state / "FINISHED", iso(now_utc()))
            return 0
        for _ in range(interval):
            if kill_path.exists():
                return 0
            time.sleep(1)
