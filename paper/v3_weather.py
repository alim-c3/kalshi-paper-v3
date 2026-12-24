"""V3 Portfolio 2: v3_weather (upgraded weather V2 -> V3) — US + European Celsius Daily High Brackets.

Rules (Dec 22-29, 2026):
  - Universe: 24 US °F cities + 5 verified live European °C cities:
      Brussels (KXHIGHCEBBR), Geneva (KXHIGHCLSGG), Berlin (KXHIGHCEDDB),
      Amsterdam (KXHIGHCEHAM), London (KXHIGHCEGLL).
  - Entry: Preferred 8-30c (hard max 45c), local station window 9:00 AM - 4:30 PM local,
    same-day, model edge 6-18c (18c sanity cap), passive maker with FIFO queue sim.
  - Variable sizing (1-3% of equity) + strict city-day correlation cap:
      * Strict max 1 position (open, resting, or already traded/closed) per city-day; 2% max exposure per city-day.
      * 30% max open exposure, 10% DD throttle -> 1%.
  - Exits (Austin T69 convexity rule):
      * Cheap longshots (<25c entry): HOLD for convexity. Lock-in at >=90c; trailing stop once
        peak_bid >= 50c, exit if bid <= peak - 12c; METAR-dead bracket salvage (bid > 1c).
      * Mid-priced entries (>=25c): trailing stop -10c from peak once +10c, hard cap >=92c,
        salvage stop at bid <= 12c (bid >= 2c), immediate METAR-invalidation salvage.
  - True CLV: logged at 2:00 PM local station time (if entered after 14:00 local, at the next
    cycle >= 30 min after entry); any early exit without CLV records (exit mid - entry).
"""
from __future__ import annotations

import json
import logging
import math
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))
sys.path.insert(0, "/workspace/kalshi-desk")

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper import weather_model as wm  # noqa: E402
from paper.engine import ET, f, iso, market_url, now_utc, ts  # noqa: E402
from paper.v3_common import V3Desk, atomic_write_text, maker_limit, queue_ahead_from_orderbook, run_cli, summarize_orderbook  # noqa: E402

log = logging.getLogger("paper.v3_weather")

MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}

# Extend weather_model.CITIES with verified active London °C series without mutating V2 files
V3_CITIES = dict(wm.CITIES)
V3_CITIES["KXHIGHCEGLL"] = {
    "city": "London", "cli": "EGLL", "station": "EGLL",
    "lat": 51.4700, "lon": -0.4543, "tz": "Europe/London", "unit": "C", "neighbors": [],
}
V3_BIAS = dict(wm.STATION_BIAS)
V3_BIAS.setdefault("KXHIGHCEGLL", 0.0)


# ============================================================ WQ-30 physics helpers (shared with v3_underdog_weather)
def _round_settle(x: float, unit: str) -> float:
    """Round an observed temperature the way the settlement report does (integer degF, 0.1 degC)."""
    if unit == "F":
        return float(math.floor(float(x) + 0.5))
    return round(float(x), 1)


def deg_margin(unit: str, f_value: float) -> float:
    """Convert a degF margin to the market unit (0.55 degC per degF, rounded to 0.1)."""
    return float(f_value) if unit == "F" else round(float(f_value) * 5.0 / 9.0, 1)


def bracket_floor_needed(m: dict, unit: str = "F"):
    """Lowest settled value at which YES can win on a `between`/`greater` bracket (None for `less`)."""
    st = m.get("strike_type")
    try:
        if st == "between" and m.get("floor_strike") is not None:
            return float(m["floor_strike"])
        if st == "greater" and m.get("floor_strike") is not None:
            return float(m["floor_strike"]) + (1.0 if unit == "F" else 0.1)
    except (TypeError, ValueError):
        return None
    return None


def bracket_top_value(m: dict, unit: str = "F"):
    """Highest settled value at which YES can win on a `between`/`less` bracket (None for `greater`)."""
    st = m.get("strike_type")
    try:
        if st == "between" and m.get("cap_strike") is not None:
            return float(m["cap_strike"])
        if st == "less" and m.get("cap_strike") is not None:
            return float(m["cap_strike"]) - (1.0 if unit == "F" else 0.1)
    except (TypeError, ValueError):
        return None
    return None


def _yes_mid(m: dict):
    yb = f(m.get("yes_bid_dollars"))
    ya = f(m.get("yes_ask_dollars"))
    if yb > 0 and ya > 0:
        return 0.5 * (yb + ya)
    if ya > 0:
        return ya
    if yb > 0:
        return yb
    return None


def kalshi_implied_temp(markets: list[dict], unit: str = "F"):
    """Kalshi live market-implied expected daily high for one event: bracket representative temps
    weighted by normalized YES mid prices.
      between : (floor_strike + cap_strike) / 2
      less    : cap_strike - 1.5 (F) / cap_strike - 0.85 (C)
      greater : floor_strike + 1.5 (F) / floor_strike + 0.85 (C)
    Returns None if fewer than 2 brackets carry a usable price."""
    tail = 1.5 if unit == "F" else 0.85
    num = den = 0.0
    n = 0
    for m in markets or []:
        if m.get("status") not in (None, "active", "open"):
            continue
        st = m.get("strike_type")
        try:
            if st == "between" and m.get("floor_strike") is not None and m.get("cap_strike") is not None:
                rep = (float(m["floor_strike"]) + float(m["cap_strike"])) / 2.0
            elif st == "less" and m.get("cap_strike") is not None:
                rep = float(m["cap_strike"]) - tail
            elif st == "greater" and m.get("floor_strike") is not None:
                rep = float(m["floor_strike"]) + tail
            else:
                continue
        except (TypeError, ValueError):
            continue
        mid = _yes_mid(m)
        if mid is None or mid <= 0:
            continue
        num += mid * rep
        den += mid
        n += 1
    if n < 2 or den <= 0:
        return None
    return round(num / den, 2)


def upper_tail_peak_guard(m: dict, side: str, sig: dict) -> tuple[bool, str]:
    """Block a YES entry on a bracket the observed high has not yet reached once the day's heating is
    essentially done:
      * local_hour >= t_peak_local - 1.0, or
      * local_hour >= t_peak_local - 2.0 AND current temp already >= 1 degF (0.6 degC) below obs_max.
    Returns (blocked, reason)."""
    if side != "yes" or not sig or sig.get("lead_days") != 0 or sig.get("local_hour") is None:
        return False, ""
    unit = sig.get("unit", "F")
    floor = bracket_floor_needed(m, unit)
    if floor is None:
        return False, ""
    obs_max = (sig.get("obs") or {}).get("obs_max")
    if obs_max is not None and _round_settle(obs_max, unit) >= floor - 1e-9:
        return False, ""  # already reached: not an upper-tail bet
    lh = float(sig["local_hour"])
    tp = float(sig["t_peak_local"]) if sig.get("t_peak_local") is not None else 14.0
    if lh >= tp - 1.0 - 1e-9:
        return True, f"past_peak_window(local={lh:.2f}>=t_peak-1={tp - 1.0:.2f})"
    cur = sig.get("current_temp")
    if lh >= tp - 2.0 - 1e-9 and cur is not None and obs_max is not None:
        if float(obs_max) - float(cur) >= deg_margin(unit, 1.0) - 1e-9:
            return True, f"rolled_over(local={lh:.2f}>=t_peak-2={tp - 2.0:.2f},cur={cur},obs_max={obs_max})"
    return False, ""


def is_outcome_locked_in(pos: dict, market: dict, sig: dict | None, live_bid: float | None = None) -> tuple[bool, str]:
    """True when the held side is physically (near-)certain to settle at $1, so profit-taking would
    only give up cents and pay an exit fee.

    NO locked when:
      - between/less and rounded same-day obs_max >= bracket_top + 2 degF (1.1 degC); or
      - between/greater and past t_peak (+0.5h) and obs_max <= bracket_floor_needed - 2 degF and
        (current temp <= obs_max - 0.5 degF or live NO bid >= 0.88).
    YES locked when:
      - greater and rounded obs_max >= lowest winning value + 1 degF (i.e. floor_strike + 2 degF); or
      - between/less and past t_peak (+0.5h) and rounded obs_max inside the bracket and
        live YES bid >= 0.85 and temps flat/falling (current temp <= obs_max).
    """
    if not sig or sig.get("lead_days") != 0:
        return False, ""
    unit = sig.get("unit", "F")
    obs_max = (sig.get("obs") or {}).get("obs_max")
    if obs_max is None:
        return False, ""
    r_obs = _round_settle(obs_max, unit)
    cur = sig.get("current_temp")
    lh = sig.get("local_hour")
    tp = float(sig["t_peak_local"]) if sig.get("t_peak_local") is not None else 14.0
    post_peak = lh is not None and float(lh) >= tp + 0.5 - 1e-9
    two = deg_margin(unit, 2.0)
    half = deg_margin(unit, 0.5)
    st = market.get("strike_type")
    side = pos.get("side")
    top = bracket_top_value(market, unit)
    floor = bracket_floor_needed(market, unit)
    bid = float(live_bid) if live_bid is not None else 0.0

    if side == "no":
        if st in ("between", "less") and top is not None and r_obs >= top + two - 1e-9:
            return True, f"no_metar_passed_top(obs={r_obs},top={top})"
        if st in ("between", "greater") and floor is not None and post_peak:
            if float(obs_max) <= floor - two + 1e-9:
                falling = cur is not None and float(cur) <= float(obs_max) - half + 1e-9
                if falling or bid >= 0.88 - 1e-9:
                    return True, f"no_below_floor_post_peak(obs_max={obs_max},floor={floor},cur={cur},bid={bid})"
        return False, ""

    if side == "yes":
        if st == "greater" and floor is not None and r_obs >= floor + deg_margin(unit, 1.0) - 1e-9:
            return True, f"yes_greater_cleared(obs={r_obs},lowest_win={floor})"
        if st in ("between", "less") and post_peak:
            inside = (top is None or r_obs <= top + 1e-9) and (floor is None or r_obs >= floor - 1e-9)
            flat = cur is not None and float(cur) <= float(obs_max) + 1e-9
            if inside and flat and bid >= 0.85 - 1e-9:
                return True, f"yes_inside_post_peak(obs={r_obs},cur={cur},bid={bid})"
        return False, ""
    return False, ""


def event_date(event_ticker: str) -> date | None:
    try:
        d = event_ticker.split("-")[1]
        return date(2000 + int(d[:2]), MONTHS[d[2:5]], int(d[5:7]))
    except Exception:  # noqa: BLE001
        return None


# Minimum maker entry price for the v3_weather portfolio (Dec 24, 2026 ring-fence).
V3_WEATHER_MIN_ENTRY_PRICE = 0.25


class V3WeatherDesk(V3Desk):
    name = "v3_weather"
    prefix = "WV3"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.w = self.cfg.get("weather") or self.sc
        self.series_list = [s for s in self.w.get("series", list(V3_CITIES)) if s in V3_CITIES]
        self.obs_max_path = self.dir_state / "obs_max_history.json"
        self.obs_max_history: dict = self._load_obs_max()
        self.signals: dict[tuple[str, date], dict] = {}
        # Make sure weather_model uses V3_CITIES for batched Open-Meteo lookups
        wm.CITIES.setdefault("KXHIGHCEGLL", V3_CITIES["KXHIGHCEGLL"])
        wm.STATION_BIAS.setdefault("KXHIGHCEGLL", 0.0)

    def _load_obs_max(self) -> dict:
        if self.obs_max_path.exists():
            try:
                return json.loads(self.obs_max_path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                return {}
        return {}

    def _save_obs_max(self) -> None:
        cutoff = (now_utc().date() - timedelta(days=2)).isoformat()
        cleaned = {k: v for k, v in self.obs_max_history.items() if k.split("|")[-1] >= cutoff}
        self.obs_max_history = cleaned
        atomic_write_text(self.obs_max_path, json.dumps(cleaned, indent=2, sort_keys=True))

    def _record_mid(self, ticker: str, yes_mid: float) -> None:
        hist = self.state.setdefault("mid_history", {})
        arr = hist.setdefault(ticker, [])
        now_ts = time.time()
        arr.append([round(now_ts, 1), round(yes_mid, 4)])
        cutoff = now_ts - 45 * 60
        hist[ticker] = [pt for pt in arr if pt[0] >= cutoff][-25:]

    def _adverse_momentum(self, ticker: str, side: str, current_yes_mid: float) -> tuple[bool, float]:
        lookback_min = float(self.w.get("momentum_lookback_minutes", 30))
        veto_delta = float(self.w.get("momentum_veto_delta", 0.06))
        arr = (self.state.get("mid_history") or {}).get(ticker) or []
        if not arr:
            return False, 0.0
        cutoff = time.time() - lookback_min * 60
        recent = [pt[1] for pt in arr if pt[0] >= cutoff]
        if not recent:
            return False, 0.0
        cur_side = current_yes_mid if side == "yes" else (1.0 - current_yes_mid)
        peak_side = max((x if side == "yes" else (1.0 - x)) for x in recent)
        drop = peak_side - cur_side
        return drop >= veto_delta - 1e-9, round(-drop, 4)

    def _refresh_signals(self, targets: set[tuple[str, date]]) -> None:
        """Fetch batched Open-Meteo deterministic + ensemble + NWS + METAR for active city-days."""
        if not targets:
            return
        series_needed = sorted({s for s, _ in targets if s in V3_CITIES})
        det_ttl = float(self.w.get("forecast_cache_seconds", 900))
        ens_ttl = float(self.w.get("ensemble_cache_seconds", 1200))
        nws_ttl = float(self.w.get("nws_cache_seconds", 1800))

        det_data: dict = {}
        ens_data: dict = {}
        nws_data: dict = {}
        metar_data: dict = {}

        try:
            det_data = wm.fetch_deterministic_batch(series_needed, ttl_s=det_ttl)
        except Exception as exc:  # noqa: BLE001
            log.warning("det batch fetch failed: %s", exc)
        try:
            ens_data = wm.fetch_ensemble_batch(series_needed, ttl_s=ens_ttl)
        except Exception as exc:  # noqa: BLE001
            log.warning("ens batch fetch failed: %s", exc)
        try:
            nws_data = wm.fetch_nws_batch(series_needed, ttl_s=nws_ttl)
        except Exception as exc:  # noqa: BLE001
            log.warning("NWS batch fetch failed: %s", exc)

        stations = [V3_CITIES[s]["station"] for s in series_needed]
        try:
            metar_data = wm.fetch_metars(stations, hours=30, batch_size=5)
        except Exception as exc:  # noqa: BLE001
            log.warning("METAR fetch failed: %s", exc)

        now = now_utc()
        for s, day in targets:
            meta = V3_CITIES[s]
            unit = meta["unit"]
            tz = meta["tz"]
            z = ZoneInfo(tz)
            loc_now = now.astimezone(z)
            lead_days = (day - loc_now.date()).days
            loc_hr = loc_now.hour + loc_now.minute / 60.0 if lead_days == 0 else None

            det_hi = wm.det_model_highs(det_data.get(s), day, unit)
            mem_hi = wm.ensemble_member_highs(ens_data.get(s), day)
            nws_hi = wm.nws_high(nws_data.get(s), tz, day) if unit == "F" else None

            obs_key = f"{s}|{day.isoformat()}"
            prev_max = self.obs_max_history.get(obs_key)
            obs = wm.observed_max(metar_data.get(meta["station"]), tz, day, unit=unit, prev_max=prev_max)
            if obs.get("obs_max") is not None:
                self.obs_max_history[obs_key] = obs["obs_max"]

            margin = float(self.w.get("obs_rounding_margin_f", 0.5) if unit == "F" else self.w.get("obs_rounding_margin_c", 0.2))
            lower_bound = (obs["obs_max"] - margin) if (lead_days <= 0 and obs.get("obs_max") is not None) else None
            sigma_floor = float(
                (self.w.get("sigma_floor_same_day_f", 1.6) if lead_days <= 0 else self.w.get("sigma_floor_next_day_f", 2.6))
                if unit == "F" else
                (self.w.get("sigma_floor_same_day_c", 0.9) if lead_days <= 0 else self.w.get("sigma_floor_next_day_c", 1.45))
            )
            bias = V3_BIAS.get(s, 0.0) if self.w.get("apply_station_bias", True) else 0.0
            dist = wm.build_distribution(
                det_highs=det_hi,
                member_highs=mem_hi,
                nws_hi=nws_hi,
                unit=unit,
                lead_days=lead_days,
                bias_corr=bias,
                sigma_floor=sigma_floor,
                lower_bound=lower_bound,
                local_hour=loc_hr,
            )
            try:
                peak = wm.forecast_peak_hour(det_data.get(s), ens_data.get(s), day)
            except Exception as exc:  # noqa: BLE001
                log.warning("peak-hour calc failed for %s: %s", s, exc)
                peak = {"t_peak_local": 14.0, "t_peak_source": "fallback_14", "n_families": 0}
            try:
                cur = wm.latest_temp(metar_data.get(meta["station"]), tz, day, unit=unit)
            except Exception:  # noqa: BLE001
                cur = {"current_temp": None, "current_temp_local": None}
            self.signals[(s, day)] = {
                "dist": dist, "obs": obs, "unit": unit, "tz": tz,
                "local_hour": loc_hr, "lead_days": lead_days,
                "t_peak_local": peak.get("t_peak_local", 14.0),
                "t_peak_source": peak.get("t_peak_source"),
                "t_peak_families": peak.get("family_peaks"),
                "current_temp": cur.get("current_temp"),
                "current_temp_local": cur.get("current_temp_local"),
            }
        self._save_obs_max()

    def _model_fair_side(self, m: dict, side: str) -> tuple[float | None, dict | None]:
        series = (m.get("ticker") or "").split("-")[0].upper()
        day = event_date(m.get("event_ticker") or m.get("ticker") or "")
        if not day or (series, day) not in self.signals:
            return None, None
        sig = self.signals[(series, day)]
        p_yes = wm.bucket_prob(sig["dist"], m, unit=sig["unit"])
        if p_yes is None:
            return None, sig
        return (round(p_yes, 4) if side == "yes" else round(1.0 - p_yes, 4)), sig

    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        """Record weather CLV at 2:00 PM local station time.

        If the position was entered at/after 14:00 local, log on the first cycle >= 30 min after entry.
        """
        if p.get("clv_locked") or p.get("clv_kalshi_c") is not None:
            return
        series = tk.split("-")[0].upper()
        meta = V3_CITIES.get(series)
        if not meta:
            return
        day = event_date(p.get("event_ticker") or tk)
        if not day:
            return
        z = ZoneInfo(meta["tz"])
        now = now_utc()
        loc_now = now.astimezone(z)
        loc_hr = loc_now.hour + loc_now.minute / 60.0
        opened = ts(p.get("opened_utc"))
        late_entry = False
        if opened:
            lo = opened.astimezone(z)
            late_entry = lo.date() > day or (lo.date() == day and (lo.hour + lo.minute / 60.0) >= 14.0)
        if late_entry:
            due = (now - opened).total_seconds() >= 30 * 60.0
            ref = "post_entry_30m"
        else:
            due = (loc_now.date() == day and loc_hr >= 14.0) or loc_now.date() > day
            ref = "local_1400"
        if due:
            mid = self.side_mid(m, p["side"])
            entry = f(p.get("price"))
            if mid is not None and entry > 0:
                p["clv_kalshi_c"] = round((mid - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = mid
                p["clv_ts_utc"] = iso(now)
                p["clv_ref"] = ref
                p["clv_locked"] = True

    def sell_position(self, tk, p, m, sell_price, exit_reason, is_taker=True, contracts_to_sell=None):
        """Early exits before the CLV lock still record an honest CLV proxy: exit mid (or bid) - entry."""
        if p.get("clv_kalshi_c") is None:
            entry = f(p.get("price"))
            ref_px = self.side_mid(m, p["side"])
            if ref_px is None:
                ref_px = sell_price
            if entry > 0 and ref_px is not None:
                p["clv_kalshi_c"] = round((ref_px - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = ref_px
                p["clv_ts_utc"] = iso(now_utc())
                p["clv_ref"] = "early_exit_mid"
        return super().sell_position(tk, p, m, sell_price, exit_reason, is_taker=is_taker,
                                     contracts_to_sell=contracts_to_sell)

    def _sig_for(self, tk: str, p_or_m: dict) -> dict | None:
        series = tk.split("-")[0].upper()
        day = event_date(p_or_m.get("event_ticker") or tk)
        return self.signals.get((series, day)) if day else None

    def _tp_locked_skip(self, tk: str, p: dict, m: dict, bid: float, tp_reason: str) -> bool:
        """WQ-30: skip take-profit (hold to $1 settlement) when the outcome is physically locked in."""
        sig = self._sig_for(tk, m)
        locked, why = is_outcome_locked_in(p, m, sig, bid)
        if not locked:
            return False
        p["tp_skipped_locked_in"] = int(p.get("tp_skipped_locked_in") or 0) + 1
        if not p.get("tp_skipped_locked_in_logged"):
            p["tp_skipped_locked_in_logged"] = True
            self._append("orders.jsonl", {
                "event": "TP_SKIPPED_LOCKED_IN", "utc": iso(now_utc()), "ticker": tk,
                "trade_id": p.get("trade_id"), "side": p.get("side"), "bid": bid,
                "tp_reason": tp_reason, "locked_reason": why,
                "t_peak_local": (sig or {}).get("t_peak_local"), "local_hour": (sig or {}).get("local_hour"),
                "obs_max": ((sig or {}).get("obs") or {}).get("obs_max"),
                "current_temp": (sig or {}).get("current_temp"),
            })
        log.info("[%s] TP_SKIPPED_LOCKED_IN %s %s bid=%.2f (%s)", self.name, tk, p.get("side"), bid, why)
        return True

    def manage_exits(self) -> dict:
        """Minimize $0 settlements without killing cheap convexity.
        - Cheap longshots (<25c entry): lock-in >= 90c; trailing stop once peak >= 50c (trail -12c);
          METAR-dead bracket salvage while bid > 1c.
        - Mid-priced (>= 25c entry): hard cap >= 92c; trailing -10c from peak once +10c;
          salvage stop at bid <= 12c (bid >= 2c); METAR-invalidation salvage.
        """
        out = {"tp_exits": 0, "partial_tp_exits": 0, "trail_exits": 0, "salvage_exits": 0,
               "tp_skipped_locked_in": 0}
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
            if m.get("status") not in ("active", "open"):
                continue
            bid, _ = self.side_bid_ask(m, p["side"])
            if bid <= 0:
                continue
            entry = f(p.get("price"))
            peak = max(f(p.get("peak_bid"), bid), bid)
            p["peak_bid"] = round(peak, 4)
            fair, _ = self._model_fair_side(m, p["side"])
            metar_dead = fair is not None and fair <= 0.01

            if entry < 0.25:
                if bid >= 0.90 - 1e-9:
                    if self._tp_locked_skip(tk, p, m, bid, "longshot_lockin_90c"):
                        out["tp_skipped_locked_in"] += 1
                        continue
                    self.sell_position(tk, p, m, bid, "longshot_lockin_90c", is_taker=True)
                    out["tp_exits"] += 1
                elif peak >= 0.50 - 1e-9 and bid <= peak - 0.12 + 1e-9 and bid > 0.01:
                    self.sell_position(tk, p, m, bid, "longshot_trailing_stop_12c", is_taker=True)
                    out["trail_exits"] += 1
                elif metar_dead and bid > 0.01:
                    self.sell_position(tk, p, m, bid, "dead_bracket_salvage", is_taker=True)
                    out["salvage_exits"] += 1
                continue

            if bid >= 0.92 - 1e-9:
                if self._tp_locked_skip(tk, p, m, bid, "tp_92c"):
                    out["tp_skipped_locked_in"] += 1
                    continue
                self.sell_position(tk, p, m, bid, "tp_92c", is_taker=True)
                out["tp_exits"] += 1
            elif peak >= entry + 0.10 - 1e-9 and bid <= peak - 0.10 + 1e-9 and bid >= 0.02:
                self.sell_position(tk, p, m, bid, "trailing_stop_10c", is_taker=True)
                out["trail_exits"] += 1
            elif metar_dead and bid >= 0.02:
                self.sell_position(tk, p, m, bid, "metar_invalidated_salvage", is_taker=True)
                out["salvage_exits"] += 1
            elif 0.02 <= bid <= 0.12 + 1e-9:
                self.sell_position(tk, p, m, bid, "salvage_12c", is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _city_day_traded(self, city_day: str) -> bool:
        """True if this city-day already has an open position, resting order, or any closed trade."""
        if self.group_count(city_day) >= 1:
            return True
        return any(c.get("group_key") == city_day for c in (self.state.get("closed") or []))

    def process_orders(self) -> tuple[int, int]:
        fills = cancels = 0
        if not self.state["open_orders"]:
            return 0, 0
        now = now_utc()
        maker_rate = float(self.w.get("maker_rate", 0.0175))
        max_age_h = float(self.w.get("max_order_age_hours", 0.75))
        cancel_before_m = float(self.w.get("cancel_before_close_minutes", 30.0))
        fetched = self.api.get_markets_many([o["ticker"] for o in self.state["open_orders"].values()])
        for oid, o in list(self.state["open_orders"].items()):
            tk = o["ticker"]
            item = fetched.get(tk)
            if not item:
                continue
            mk = item["market"]
            if mk.get("status") not in ("active", "open"):
                del self.state["open_orders"][oid]
                cancels += 1
                continue
            placed = ts(o.get("placed_utc"))
            if placed and (now - placed).total_seconds() / 3600.0 > max_age_h:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "stale_age"})
                cancels += 1
                continue
            close_dt = ts(mk.get("close_time") or mk.get("expected_expiration_time"))
            if close_dt and (close_dt - now).total_seconds() / 60.0 < cancel_before_m:
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "near_close"})
                cancels += 1
                continue
            fair, _ = self._model_fair_side(mk, o["side"])
            if fair is not None and fair < float(o["estimate"]) - float(self.w.get("cancel_fair_prob_drop", 0.03)):
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "fair_dropped"})
                cancels += 1
                continue

            bid, ask = self.side_bid_ask(mk, o["side"])
            L = float(o["limit_price"])
            if getattr(self, "name", "") == "v3_weather" and L < max(
                    float(self.w.get("min_price", 0.08)), V3_WEATHER_MIN_ENTRY_PRICE) - 1e-9:
                # resting entry below the 25c floor (placed before the ring-fence): cancel, never fill.
                # Open positions are untouched.
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk,
                                             "reason": "below_min_entry_price_25c", "limit_price": L})
                cancels += 1
                continue
            if bid > 0 and bid < L - float(self.w.get("cancel_adverse_bid_drift", 0.03)):
                del self.state["open_orders"][oid]
                self._append("orders.jsonl", {"event": "CANCEL", "utc": iso(now), "order_id": oid, "ticker": tk, "reason": "adverse_bid_drift"})
                cancels += 1
                continue

            vol_now = f(mk.get("volume_fp") or mk.get("volume"))
            vol_delta = max(0.0, vol_now - f(o.get("last_volume"), vol_now))
            o["last_volume"] = vol_now
            crossed = (ask > 0 and ask <= L + 1e-9)
            if not crossed and vol_delta > 0 and bid <= L + 1e-9:
                o["queue_ahead"] = round(max(0.0, f(o.get("queue_ahead")) - vol_delta * 0.5), 2)
            if crossed or f(o.get("queue_ahead")) <= 0.0:
                n = int(o["contracts"])
                fee_mult = f(mk.get("fee_multiplier"), 1.0)
                fee = round(kalshi_fee(L, n, maker_rate, fee_mult, "centicent"), 4)
                del self.state["open_orders"][oid]
                self.record_buy(
                    m=mk,
                    side=o["side"],
                    price=L,
                    contracts=n,
                    fee=fee,
                    meta={
                        "group_key": o["group_key"],
                        "tier_pct": o["tier_pct"],
                        "estimate": o["estimate"],
                        "entry_edge": o["entry_edge"],
                        "unit": o.get("unit"),
                        "fill_trigger": "ask_crossed" if crossed else "queue_cleared",
                        "book_depth": o.get("book_depth"),
                    },
                    extra_proof={"order": o},
                )
                fills += 1
        return fills, cancels

    def scan(self, by_series: dict[str, list[dict]]) -> dict:
        c = {"scanned": 0, "in_window": 0, "placed": 0, "vetoed": 0, "skip_peak_upper_tail": 0}
        if self.no_new_trades:
            return c
        min_p = float(self.w.get("min_price", 0.08))
        # Dec 24 ring-fence: v3_weather only enters at >= 25c; cheaper brackets belong to
        # v3_underdog_weather. Enforced in code because v3-state restores its own paper.yaml
        # (min_price 0.08) over the checkout on every GitHub Actions run. Subclasses
        # (v3_underdog_weather) and computer_two are not affected.
        if getattr(self, "name", "") == "v3_weather":
            min_p = max(min_p, V3_WEATHER_MIN_ENTRY_PRICE)
        max_p = float(self.w.get("max_price", 0.45))
        min_edge = float(self.w.get("min_edge", 0.06))
        max_edge = float(self.w.get("max_edge", 0.18))
        start_hr = float(self.w.get("entry_start_hour_local", 9.0))
        end_hr = float(self.w.get("entry_end_hour_local", 16.5))
        max_spread = float(self.w.get("max_spread", 0.10))
        min_oi = float(self.w.get("min_open_interest", 100.0))
        min_sources = int(self.w.get("min_forecast_sources", 2))
        maker_rate = float(self.w.get("maker_rate", 0.0175))
        min_mins_close = float(self.w.get("min_minutes_to_close", 60.0))
        now = now_utc()

        candidates = []
        for series, markets in by_series.items():
            meta = V3_CITIES.get(series)
            if not meta:
                continue
            for m in markets:
                c["scanned"] += 1
                tk = m["ticker"]
                if tk in self.state["positions"] or any(o["ticker"] == tk for o in self.state["open_orders"].values()):
                    continue
                day = event_date(m.get("event_ticker") or tk)
                if not day or (series, day) not in self.signals:
                    continue
                sig = self.signals[(series, day)]
                if sig["lead_days"] != 0 or sig["local_hour"] is None:
                    continue
                if not (start_hr <= sig["local_hour"] <= end_hr):
                    continue
                c["in_window"] += 1
                dist = sig["dist"]
                if not dist.get("ok") or int(dist.get("n_sources", 0)) < min_sources:
                    continue
                close_dt = ts(m.get("close_time") or m.get("expected_expiration_time"))
                if close_dt and (close_dt - now).total_seconds() / 60.0 < min_mins_close:
                    continue
                oi = f(m.get("open_interest_fp") or m.get("open_interest"))
                vol = f(m.get("volume_fp") or m.get("volume"))
                if max(oi, vol) < min_oi:
                    continue

                ym = self.side_mid(m, "yes")
                if ym is not None:
                    self._record_mid(tk, ym)

                p_yes = wm.bucket_prob(dist, m, unit=sig["unit"])
                if p_yes is None:
                    continue

                for side in ("yes", "no"):
                    bid, ask = self.side_bid_ask(m, side)
                    if bid <= 0 or ask <= 0 or (ask - bid) > max_spread + 1e-9:
                        continue
                    L = maker_limit(bid, ask)
                    if not (min_p <= L <= max_p):
                        continue
                    fee_mult = f(m.get("fee_multiplier"), 1.0)
                    fee_per = kalshi_fee(L, 10, maker_rate, fee_mult, "centicent") / 10.0
                    fair = p_yes if side == "yes" else (1.0 - p_yes)
                    edge = round(fair - (L + fee_per), 4)
                    if not (min_edge <= edge <= max_edge):
                        continue
                    blocked, why = upper_tail_peak_guard(m, side, sig)
                    if blocked:
                        c["skip_peak_upper_tail"] += 1
                        log.info("[v3_weather] SKIP peak upper-tail YES %s L=%.2f %s", tk, L, why)
                        continue
                    if ym is not None:
                        adv, _ = self._adverse_momentum(tk, side, ym)
                        if adv:
                            c["vetoed"] += 1
                            continue
                    city_day = f"{series}|{day.isoformat()}"
                    candidates.append((-edge, m, series, city_day, side, L, bid, ask, fee_per, fair, edge, oi, sig))

        candidates.sort(key=lambda x: x[0])

        for _, m, series, city_day, side, L, bid, ask, fee_per, fair, edge, oi, sig in candidates:
            tk = m["ticker"]
            if tk in self.state["positions"] or any(o["ticker"] == tk for o in self.state["open_orders"].values()):
                continue
            # Strict 1 position per city-day (incl. already-traded/closed brackets)
            if self._city_day_traded(city_day):
                continue

            spread = round(ask - bid, 4)
            n_src = int(sig["dist"].get("n_sources", 0))
            # City-day sizing: single position, capped at 2% of equity
            if 0.15 <= L <= 0.30 + 1e-9 and edge >= 0.10 and oi >= 500.0 and spread <= 0.04 + 1e-9 and n_src >= 3:
                tier = 0.03
            elif 0.15 <= L <= 0.35 + 1e-9 and oi >= 250.0 and spread <= 0.05 + 1e-9:
                tier = 0.02
            else:
                tier = 0.01
            tier = min(tier, 0.02)

            allowed, eff_tier = self.allowed_dollars_for_trade(tier, city_day)
            if allowed < float(self.w.get("min_order_dollars", 4.0)):
                continue
            n = int(math.floor(allowed / (L + fee_per)))
            if n < 1:
                continue

            ob_resp = {}  # log-only book capture
            q_ahead = 20.0
            try:
                ob_resp = self.api.get(f"/markets/{tk}/orderbook", {"depth": 10})[0]
                q_ahead = queue_ahead_from_orderbook(ob_resp, side, L)  # orderbook_fp-aware FIFO queue
            except Exception:  # noqa: BLE001
                pass

            try:  # log-only: top-3 book depth / imbalance from the same orderbook response
                book_depth = summarize_orderbook(ob_resp, side, L)
            except Exception:  # noqa: BLE001
                book_depth = None
            oid = f"ORD-{self._next_id()}"
            order = {
                "order_id": oid, "ticker": tk, "title": m.get("title", ""), "url": market_url(m),
                "side": side, "contracts": n, "limit_price": L,
                "cost_est": round((L + fee_per) * n, 4), "queue_ahead": q_ahead,
                "last_volume": f(m.get("volume_fp") or m.get("volume")),
                "placed_utc": iso(now), "group_key": city_day, "tier_pct": eff_tier,
                "estimate": round(fair, 4), "entry_edge": edge, "unit": sig["unit"],
                "book_depth": book_depth,
            }
            self.state["open_orders"][oid] = order
            self._append("orders.jsonl", {"event": "PLACE", "utc": iso(now), **order})
            c["placed"] += 1
            log.info("[v3_weather] PLACE %s %s L=%.2f n=%d tier=%.0f%% fair=%.3f edge=%+.3f (%s)",
                     tk, side.upper(), L, n, eff_tier * 100, fair, edge, city_day)
        return c

    def _cycle_impl(self) -> dict:
        by_series = self.api.list_series_many(self.series_list, max_workers=4)
        targets: set[tuple[str, date]] = set()
        now = now_utc()
        for series, mkts in by_series.items():
            meta = V3_CITIES.get(series)
            if not meta:
                continue
            loc_today = now.astimezone(ZoneInfo(meta["tz"])).date()
            for m in mkts:
                d = event_date(m.get("event_ticker") or m.get("ticker") or "")
                if d and d == loc_today:
                    targets.add((series, d))
        for tk, p in self.state["positions"].items():
            s = tk.split("-")[0].upper()
            d = event_date(p.get("event_ticker") or tk)
            if s in V3_CITIES and d:
                targets.add((s, d))
        for o in self.state["open_orders"].values():
            s = o["ticker"].split("-")[0].upper()
            d = event_date(o["ticker"])
            if s in V3_CITIES and d:
                targets.add((s, d))

        self._refresh_signals(targets)
        settled = self.settle_and_mark()
        exits = self.manage_exits()
        fills, cancels = self.process_orders()
        scan = self.scan(by_series)
        return {"settled": len(settled), "fills": fills, "cancels": cancels, "active_city_days": len(targets), **exits, **scan}


if __name__ == "__main__":
    sys.exit(run_cli(V3WeatherDesk))
