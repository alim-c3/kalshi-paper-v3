"""V5 shared rules for Logan's Kalshi PAPER desk (Dec 30, 2026).

Additive module. Does not modify computer_one, v3_favorites, or refined.
Paper only: public market data, no keys, no real orders.

Learnings applied to every V5 portfolio:
  1. CLV vs the Kalshi price is the primary metric (per trade + per-portfolio average).
  2/3. Weather rules live in paper.v5_weather.
  4. Cross-bot cap: one bet per game / city-day across the V5 batch (incl. favorites_big_bets).
     Overlaps with computer_one / v3_favorites are logged, not blocked.
  5. Sanity cap: model edge > 20c on a liquid market -> skip + log.
  6. Hold winners to settlement; salvage low-probability losers while a live bid exists.
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
LIVE = CODE / "live"
CROSS_DIR = LIVE / "v5_cross"
CLAIMS = CROSS_DIR / "claims.json"
LOCK = CROSS_DIR / "claims.lock"
CONFLICT_LOG = CROSS_DIR / "conflicts.jsonl"

DEFAULT_UNTIL_V5 = "2027-01-31T23:59:00-05:00"
V5_BATCH = ["favorites_big_bets", "v5_weather_no", "v5_weather_locked", "v5_spreads_hold", "v5_favorites_hold"]
REFERENCE_BOTS = ["computer_one", "computer_two", "v3_favorites", "v3_revised"]
SANITY_EDGE_CAP = 0.20
MONITOR_GAP_MAX_S = 1200.0  # EXP-16: no monitor, no entry (gap > 20 min)

log = logging.getLogger("paper.v5")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def _locked():
    CROSS_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _read_claims() -> dict:
    try:
        return json.loads(CLAIMS.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _write_claims(c: dict) -> None:
    tmp = CLAIMS.with_name(f"claims.json.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(c, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, CLAIMS)


def _log_conflict(rec: dict) -> None:
    CROSS_DIR.mkdir(parents=True, exist_ok=True)
    with open(CONFLICT_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"utc": _now_iso(), **rec}, sort_keys=True) + "\n")


def _reference_keys() -> dict[str, set[str]]:
    """Game / city-day keys currently held (positions or resting orders) by reference bots."""
    from paper.families import game_key
    from paper.v3_weather import event_date

    out: dict[str, set[str]] = {}
    for bot in REFERENCE_BOTS:
        p = LIVE / bot / "state" / "portfolio.json"
        keys: set[str] = set()
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            out[bot] = keys
            continue
        for obj in list((st.get("positions") or {}).values()) + list((st.get("open_orders") or {}).values()):
            tk = obj.get("ticker") or ""
            ev = obj.get("event_ticker") or tk
            series = tk.split("-")[0].upper()
            if series.startswith("KXHIGH"):
                d = event_date(ev or tk)
                if d:
                    keys.add(f"{series}|{d.isoformat()}")
                continue
            keys.add(game_key(ev))
            # props: event ticker KXNBAPTS-26DEC30BOSDEN -> compare on the date+teams tail
        out[bot] = keys
    return out


def _ref_overlap(key: str, refs: dict[str, set[str]]) -> list[str]:
    """Match exact key, or for props match the trailing date+teams token."""
    hits = []
    tail = key[-9:] if len(key) >= 9 else key
    for bot, keys in refs.items():
        for k in keys:
            if k == key or (len(k) >= 9 and len(key) >= 9 and k[-9:] == tail and "|" not in key):
                hits.append(bot)
                break
    return hits


def try_claim(portfolio: str, key: str, ticker: str) -> tuple[bool, str]:
    """Atomically claim a game / city-day for one V5 portfolio. Same portfolio may re-claim its own key."""
    with _locked():
        claims = _read_claims()
        cur = claims.get(key)
        if cur and cur.get("portfolio") != portfolio:
            _log_conflict({"type": "v5_cross_block", "key": key, "portfolio": portfolio,
                           "held_by": cur.get("portfolio"), "ticker": ticker})
            return False, f"held_by:{cur.get('portfolio')}"
        if not cur:
            claims[key] = {"portfolio": portfolio, "ticker": ticker, "claimed_utc": _now_iso()}
            _write_claims(claims)
    try:
        hits = _ref_overlap(key, _reference_keys())
        if hits:
            _log_conflict({"type": "reference_overlap_logged", "key": key, "portfolio": portfolio,
                           "ticker": ticker, "also_held_by": hits})
    except Exception as exc:  # noqa: BLE001
        log.warning("reference overlap check failed: %s", exc)
    return True, "ok"


def sync_claims(portfolio: str, active_keys: set[str]) -> None:
    """Release this portfolio's claims whose order was cancelled before any fill (key no longer active)."""
    with _locked():
        claims = _read_claims()
        drop = [k for k, v in claims.items() if v.get("portfolio") == portfolio and k not in active_keys]
        if drop:
            for k in drop:
                claims.pop(k, None)
            _write_claims(claims)


def monitor_ok(state: dict) -> tuple[bool, float]:
    """EXP-16 no-monitor-no-entry: block new entries if the previous cycle finished > 20 min ago."""
    prev = state.get("last_cycle_finished_utc")
    if not prev:
        return True, 0.0
    try:
        p = datetime.fromisoformat(str(prev).replace("Z", "+00:00"))
    except ValueError:
        return True, 0.0
    gap = (datetime.now(timezone.utc) - p).total_seconds()
    return gap <= MONITOR_GAP_MAX_S, round(gap, 1)


def clv_summary(home: Path) -> dict:
    """Average Kalshi CLV (cents) across positions + closed trades that have a CLV value."""
    vals: dict[str, float] = {}
    try:
        st = json.loads((home / "state" / "portfolio.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        st = {}
    for tk, p in (st.get("positions") or {}).items():
        if p.get("clv_kalshi_c") is not None:
            vals[p.get("trade_id") or tk] = float(p["clv_kalshi_c"])
    led = home / "ledger" / "trades.jsonl"
    if led.exists():
        for line in led.read_text(encoding="utf-8").splitlines():
            try:
                t = json.loads(line)
            except json.JSONDecodeError:
                continue
            if t.get("clv_kalshi_c") is not None:
                vals[t.get("trade_id") or t.get("ticker")] = float(t["clv_kalshi_c"])
    n = len(vals)
    return {"clv_n": n, "avg_clv_kalshi_c": round(sum(vals.values()) / n, 2) if n else None,
            "clv_positive_share": round(sum(1 for v in vals.values() if v > 0) / n, 3) if n else None}
