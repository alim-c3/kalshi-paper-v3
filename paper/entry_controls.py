"""Runner-level entry controls approved by Logan on Jan 2, 2027. Paper only.
Computer One's locked strategy files remain byte-identical.
"""
import json
import logging
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from paper import portfolio_archive
from paper.engine import ET, now_utc
from paper.v4_computer_one import ComputerOneDesk
from paper.v4_computer_two import ComputerTwoDesk
from paper.v5_weather import V5WeatherNoDesk

log = logging.getLogger("paper.entry_controls")
MAX_PER_DAY = 10
MAX_PER_GAME = 3
PAUSED_LABEL = "Entries paused, settling open bets"
CAP_LABEL = "Max 10 bets a day, 3 per game"


def read_jsonl(path: Path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def et_day(value):
    d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("entry timestamp has no timezone")
    return d.astimezone(ET).date().isoformat()


def game_key(ticker):
    parts = str(ticker or "").upper().split("-")
    if len(parts) >= 2 and re.fullmatch(r"[0-9]{2}[A-Z]{3}[0-9]{2}[A-Z0-9]+", parts[1]):
        return parts[1]
    return None


def entry_counts(home: Path, state: dict, now=None):
    """Filled entries plus all resting orders count. Canceled unfilled orders do not.
    Filled entries remain counted after settlement or an early exit.
    """
    home = Path(home)
    today = et_day(now or now_utc())
    buys = [t for t in read_jsonl(home / "ledger" / "trades.jsonl") if t.get("type") == "BUY"]
    if int(state.get("trade_seq", 0)) > 0 and not buys:
        raise RuntimeError("computer_one trade ledger missing; refusing new entries")

    placed = {}
    filled = {}
    for o in read_jsonl(home / "ledger" / "orders.jsonl"):
        if o.get("event") == "PLACE":
            placed[o.get("order_id")] = o
        elif o.get("event") == "FILL" and o.get("order_id") in placed:
            filled.setdefault(o.get("ticker"), []).append(placed[o["order_id"]])

    daily = filled_today = 0
    games = Counter()
    for b in buys:
        tk = b.get("ticker")
        queue = filled.get(tk) or []
        p = queue.pop(0) if queue else None
        days = {et_day(b["utc"])}
        if p:
            days.add(et_day(p.get("placed_utc") or p["utc"]))
        if today in days:
            daily += 1
            filled_today += 1
        g = game_key(tk)
        if g:
            games[g] += 1

    resting = list((state.get("open_orders") or {}).values())
    for o in resting:
        daily += 1
        g = game_key(o.get("ticker"))
        if g:
            games[g] += 1
    return {"day_et": today, "total": daily, "filled": filled_today, "resting": len(resting),
            "games": dict(games), "max_per_day": MAX_PER_DAY, "max_per_game": MAX_PER_GAME}


def block_reason(counts, ticker):
    g = game_key(ticker)
    if g is None:
        return "unknown_game"
    if counts["total"] >= MAX_PER_DAY:
        return "daily_entry_cap"
    if counts["games"].get(g, 0) >= MAX_PER_GAME:
        return "game_entry_cap"
    return None


class CappedComputerOneDesk(ComputerOneDesk):
    def _counts(self):
        return entry_counts(self.root, self.state)

    def allowed_dollars_v4(self, kelly_frac, group_key, **kwargs):
        result = super().allowed_dollars_v4(kelly_frac, group_key, **kwargs)
        counts = self._counts()
        g = str(group_key).split("|")[0].upper()
        if counts["total"] >= MAX_PER_DAY or counts["games"].get(g, 0) >= MAX_PER_GAME:
            return 0.0, result[1]
        return result

    def place_maker_order_v4(self, m, side, limit_price, contracts, fee_est, ob, book_depth, meta):
        reason = block_reason(self._counts(), m.get("ticker"))
        if reason:
            self._gate_blocked = getattr(self, "_gate_blocked", 0) + 1
            log.info("[computer_one] entry blocked %s: %s", m.get("ticker"), reason)
            return None
        result = super().place_maker_order_v4(m, side, limit_price, contracts, fee_est, ob, book_depth, meta)
        self._gate_placed = getattr(self, "_gate_placed", 0) + 1
        return result

    def _cycle_impl(self):
        self._gate_placed = 0
        self._gate_blocked = 0
        details = super()._cycle_impl()
        details["placed"] = self._gate_placed
        details["entry_cap_blocked"] = self._gate_blocked
        details["entry_limits"] = self._counts()
        return details


class PausedEntriesMixin:
    def _cycle_impl(self):
        # Existing no_new_trades behavior cancels entries before polling;
        # settlement and salvage exits continue normally.
        self.no_new_trades = True
        canceled = self.cancel_all_orders("entries_paused")
        if canceled:
            self._save()
        details = super()._cycle_impl()
        details["cancels"] = details.get("cancels", 0) + canceled
        details["pause_cancels"] = canceled
        details["entries_paused"] = True
        return details

    def place_maker_order_v4(self, *args, **kwargs):
        log.info("[%s] entry blocked: entries paused", self.name)
        return None

    def record_buy(self, *args, **kwargs):
        raise RuntimeError(f"{self.name}: entries are paused")


class PausedComputerTwoDesk(PausedEntriesMixin, ComputerTwoDesk):
    pass


class PausedV5WeatherNoDesk(PausedEntriesMixin, V5WeatherNoDesk):
    pass


PAUSED = {"computer_two": PausedComputerTwoDesk, "v5_weather_no": PausedV5WeatherNoDesk}


# Realistic maker fills (trade_through_v1), approved by Logan on Jan 2, 2027.
# Runner-level wrappers only: locked Computer One files stay byte-identical.
from paper.favorites_big_bets import FavoritesBigBetsDesk  # noqa: E402
from paper.v5_spreads_hold import V5SpreadsHoldDesk  # noqa: E402
from paper.computer_three import ComputerThreeDesk  # noqa: E402
from paper import realistic_fills as rf  # noqa: E402


class RealisticFillsMixin:
    def run_cycle(self, until_dt):
        rf.stamp_state(self.state)
        return super().run_cycle(until_dt)


class RealisticV4Mixin(RealisticFillsMixin):
    def poll_maker_orders_v4(self, **kwargs):
        return rf.poll_maker_orders_v4_realistic(self, **kwargs)


class RealisticFavoritesMixin(RealisticFillsMixin):
    def process_orders(self):
        return rf.process_orders_favorites_realistic(self)


class RealisticRevisedMixin(RealisticFillsMixin):
    def process_orders(self):
        return rf.process_orders_revised_realistic(self)


REALISTIC = {
    "computer_one": RealisticV4Mixin,
    "computer_two": RealisticV4Mixin,
    "v5_weather_no": RealisticV4Mixin,
    "favorites_big_bets": RealisticFavoritesMixin,
    "v5_spreads_hold": RealisticRevisedMixin,
    "computer_three": RealisticFillsMixin,  # ComputerThreeDesk.process_orders calls the shared rule itself
}


def controlled(name, cls):
    cfg = portfolio_archive.config()
    if name in cfg.get("entries_paused", []) or (name in PAUSED and name in cfg["archived"]):
        if name not in PAUSED:
            raise RuntimeError("unsupported paused account: " + name)
        base = PAUSED[name]
    elif name == "computer_one":
        base = CappedComputerOneDesk
    else:
        base = cls
    mixin = REALISTIC.get(name)
    if mixin is None:
        return base
    return type(f"Realistic{base.__name__}", (mixin, base), {})
