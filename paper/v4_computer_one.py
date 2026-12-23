"""Computer One (V4): NBA Player Props Multi-Factor Paper Portfolio.

Series: KXNBAPTS, KXNBAAST, KXNBAREB (Phase 1).
Fair value: Multi-factor projection (usage x projected minutes x pace x matchup vs position
  x rest x EWMA form) -> Negative Binomial distribution -> monotonic ladder P(YES).
Entry rules:
  - Net edge >= 4c after Kalshi maker fee (0.0175 * P * (1-P))
  - Disagreement cap 18c (|fair - mid| <= 0.18 and |fair - limit| <= 0.18)
  - Active microstructure veto on real orderbook_fp (top-3 imbalance < -0.35 or
    resting size within 2c < max(25, 2.0 * order_qty))
  - Pre-tipoff window: 0.25h to 12.0h before scheduled tipoff
Sizing:
  - Fractional Kelly (0.25-0.45 confidence-scaled by player sample size) clamped 0.5%-2.5% equity
  - 3% per player-game group cap, 30% max open exposure, 10% DD throttle to 1%
  - NO max_trades_per_day
Exits:
  - Default hold to settlement
  - Exit early ONLY if model fair collapses < 0.05 (with live bid >= 0.02 to salvage)
    or outcome is locked loser (e.g. ruled out pre-game) with live bid >= 0.02
  - Locked winners hold to $1.00. NO fixed +Xc take-profit. NO early salvage that cuts winners.
Execution & Proofs:
  - Passive maker preference, real orderbook_fp FIFO queue simulation, T-15m CLV logging,
    atomic state + SHA-256 proofs. Paper only.
"""
from __future__ import annotations

import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

CODE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CODE))

from kalshi_desk.agents.expect import kalshi_fee  # noqa: E402
from paper import nba_model as nm  # noqa: E402
from paper.engine import ET, f, iso, now_utc, ts  # noqa: E402
from paper.v3_common import maker_limit, run_cli  # noqa: E402
from paper.v4_common import (  # noqa: E402
    DEFAULT_UNTIL_V4,
    V4Desk,
    evaluate_microstructure,
    fractional_kelly_frac,
)

log = logging.getLogger("paper.v4_computer_one")

DEFAULT_SERIES = ["KXNBAPTS", "KXNBAAST", "KXNBAREB"]


class ComputerOneDesk(V4Desk):
    name = "computer_one"
    prefix = "C1"

    def __init__(self, home_dir: Path | None = None):
        super().__init__(home_dir=home_dir)
        self.c1 = self.cfg.get("computer_one") or self.sc
        self.series_list = list(self.c1.get("series", DEFAULT_SERIES))
        self.nba = nm.EspnNbaClient(cache_dir=self.dir_state / "nba_cache")
        # Cycle caches
        self._scoreboards: dict[date, dict] = {}
        self._pts_against: dict[str, float] = {}
        self._league_pa: float = 113.0
        self._team_stats: dict[str, dict] = {}
        self._league_pace: float = 98.0
        self._league_reb: float = 44.0
        self._rosters: dict[str, dict] = {}
        self._injuries: dict[str, str] = {}
        self._team_out: dict[str, int] = {}
        self._rest_cache: dict[tuple[str, date], int] = {}
        self._proj_cache: dict[tuple[str, str, date, str], dict | None] = {}

    def _tipoff_for(self, parsed: dict) -> tuple[datetime | None, str]:
        day = parsed["game_date"]
        sb = self._scoreboards.get(day) or {}
        info = sb.get((parsed["away_team"], parsed["home_team"]))
        if not info:
            # Check adjacent date in case of UTC/ET date boundary
            for delta in (-1, 1):
                sb2 = self._scoreboards.get(day + timedelta(days=delta)) or {}
                info = sb2.get((parsed["away_team"], parsed["home_team"]))
                if info:
                    break
        if not info:
            return None, ""
        return ts(info.get("tipoff_utc")), str(info.get("status") or "")

    def _project(self, parsed: dict) -> dict | None:
        key = (parsed["player_team"], parsed["player_norm"], parsed["game_date"], parsed["stat"])
        if key in self._proj_cache:
            return self._proj_cache[key]

        roster = self._rosters.get(parsed["player_team"]) or {}
        ath = roster.get(parsed["player_norm"])
        if not ath:
            self._proj_cache[key] = None
            return None

        inj = self._injuries.get(parsed["player_norm"], "")
        if inj.strip().lower() in ("out", "doubtful", "suspended"):
            res = {"playable": False, "reason": f"injury_{inj.lower()}", "mu": 0.0, "var": 0.0, "n_games": 0}
            self._proj_cache[key] = res
            return res

        gamelog = self.nba.get_athlete_gamelog(ath["id"])
        rk = (parsed["player_team"], parsed["game_date"])
        if rk not in self._rest_cache:
            self._rest_cache[rk] = self.nba.get_team_rest_days(parsed["player_team"], parsed["game_date"])

        t_st = self._team_stats.get(parsed["player_team"]) or {"pace": self._league_pace, "avg_reb": self._league_reb}
        o_st = self._team_stats.get(parsed["opp_team"]) or {"pace": self._league_pace, "avg_reb": self._league_reb}
        # Cap teammate-out boost to meaningful absences (exclude self)
        out_cnt = min(2, int(self._team_out.get(parsed["player_team"], 0)))

        proj = nm.project_player_stat(
            gamelog,
            parsed["stat"],
            position=ath.get("position", "F"),
            team_pace=t_st["pace"],
            opp_pace=o_st["pace"],
            league_pace=self._league_pace,
            opp_pts_against=self._pts_against.get(parsed["opp_team"], self._league_pa),
            league_pts_against=self._league_pa,
            opp_reb=o_st["avg_reb"],
            league_reb=self._league_reb,
            rest_days=self._rest_cache[rk],
            injury_status=inj,
            key_teammates_out=out_cnt,
            min_games=int(self.c1.get("min_games", 4)),
        )
        self._proj_cache[key] = proj
        return proj

    def _fair_for_market(self, m: dict, side: str) -> tuple[float | None, dict | None, dict | None]:
        parsed = nm.parse_kalshi_nba_market(m)
        if not parsed:
            return None, None, None
        proj = self._project(parsed)
        if not proj:
            return None, parsed, None
        if not proj.get("playable", True):
            # Ruled out -> YES probability collapses to 0, NO to 1 (Kalshi voids or settles NO depending on rule; treat YES fair as 0.0)
            p_yes = 0.0
        else:
            p_yes = nm.neg_binom_ge(parsed["threshold"], proj["mu"], proj["var"])
        fair = round(p_yes if side == "yes" else 1.0 - p_yes, 4)
        return fair, parsed, proj

    def _maybe_log_clv(self, tk: str, p: dict, m: dict) -> None:
        """Record Kalshi mid CLV at T-15m before scheduled tipoff."""
        if p.get("clv_locked") or p.get("clv_kalshi_c") is not None:
            return
        tip = ts(p.get("tipoff_utc"))
        if not tip:
            return
        now = now_utc()
        if (tip - now).total_seconds() <= 15 * 60.0:
            mid = self.side_mid(m, p["side"])
            entry = f(p.get("price"))
            if mid is not None and entry > 0:
                p["clv_kalshi_c"] = round((mid - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = mid
                p["clv_ts_utc"] = iso(now)
                p["clv_ref"] = "T-15m"
                p["clv_locked"] = True

    def sell_position(self, tk, p, m, sell_price, exit_reason, is_taker=True, contracts_to_sell=None):
        if p.get("clv_kalshi_c") is None:
            entry = f(p.get("price"))
            ref_px = self.side_mid(m, p["side"]) or sell_price
            if entry > 0 and ref_px is not None:
                p["clv_kalshi_c"] = round((ref_px - entry) * 100.0, 2)
                p["clv_kalshi_mid"] = ref_px
                p["clv_ts_utc"] = iso(now_utc())
                p["clv_ref"] = "early_exit_mid"
        return super().sell_position(tk, p, m, sell_price, exit_reason, is_taker=is_taker,
                                     contracts_to_sell=contracts_to_sell)

    def manage_exits(self) -> dict:
        """Hold to settlement by default.

        Exit early ONLY if:
        - Model fair collapses < 0.05 (e.g. player ruled OUT or projection collapses)
          AND live bid >= 0.02 exists to salvage value.
        - Locked winners ALWAYS hold to $1.00. NO fixed +Xc take-profit.
        """
        out = {"salvage_exits": 0}
        tickers = list(self.state["positions"].keys())
        if not tickers:
            return out
        fetched = self.api.get_markets_many(tickers)
        fair_floor = float(self.c1.get("exit_fair_collapse", 0.05))
        min_salvage_bid = float(self.c1.get("min_salvage_bid", 0.02))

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
            side = p["side"]
            bid, _ = self.side_bid_ask(m, side)
            if bid < min_salvage_bid - 1e-9:
                continue
            # Never cut a locked/strong winner
            if bid >= 0.85:
                continue
            cur_fair, _, proj = self._fair_for_market(m, side)
            if cur_fair is None:
                continue
            # Only exit pre-game / when model fair collapses < 0.05
            if cur_fair < fair_floor - 1e-9:
                reason = "injury_out_salvage" if (proj and not proj.get("playable", True)) else "fair_collapse_salvage"
                self.sell_position(tk, p, m, bid, reason, is_taker=True)
                out["salvage_exits"] += 1
        return out

    def _cycle_impl(self) -> dict:
        t_now = now_utc()
        today_et = t_now.astimezone(ET).date()
        self._proj_cache.clear()

        # 1. Refresh NBA league context (scoreboards for today & tomorrow, standings, injuries)
        self._scoreboards = {
            today_et: self.nba.get_scoreboard(today_et),
            today_et + timedelta(days=1): self.nba.get_scoreboard(today_et + timedelta(days=1)),
        }
        self._pts_against, self._league_pa = self.nba.get_standings_defense()
        self._injuries, self._team_out = self.nba.get_injuries()

        # 2. Settle & mark existing positions
        settled = self.settle_and_mark()

        # 3. Fetch open NBA prop markets across phase-1 series
        by_series = self.api.list_series_many(self.series_list, max_workers=3)
        all_markets = [m for mkts in by_series.values() for m in mkts]

        # Collect teams playing in upcoming markets & prefetch team stats/rosters in parallel
        parsed_rows: list[tuple[dict, dict, datetime]] = []
        teams_needed: set[str] = set()
        min_hrs = float(self.c1.get("min_hours_to_tipoff", 0.25))
        max_hrs = float(self.c1.get("max_hours_to_tipoff", 12.0))

        # Also include teams for open positions/orders so exits & polls have fresh data
        for p in list(self.state["positions"].values()) + list(self.state["open_orders"].values()):
            parsed_p = nm.parse_kalshi_nba_market({"ticker": p.get("ticker", ""), "title": p.get("title", "")})
            if parsed_p:
                teams_needed.add(parsed_p["player_team"])
                teams_needed.add(parsed_p["opp_team"])

        for m in all_markets:
            if m.get("status") not in ("active", "open"):
                continue
            parsed = nm.parse_kalshi_nba_market(m)
            if not parsed:
                continue
            tip, gstat = self._tipoff_for(parsed)
            if not tip or gstat not in ("STATUS_SCHEDULED", ""):
                continue
            hrs = (tip - t_now).total_seconds() / 3600.0
            if hrs < min_hrs or hrs > max_hrs:
                continue
            teams_needed.add(parsed["player_team"])
            teams_needed.add(parsed["opp_team"])
            parsed_rows.append((m, parsed, tip))

        self._team_stats, self._rosters = self.nba.prefetch_teams(teams_needed, max_workers=6)
        if self._team_stats:
            self._league_pace = sum(v["pace"] for v in self._team_stats.values()) / len(self._team_stats)
            self._league_reb = sum(v["avg_reb"] for v in self._team_stats.values()) / len(self._team_stats)

        # 4. Poll resting maker orders (FIFO orderbook_fp + cancel-before-fill)
        maker_rate = float(self.c1.get("maker_rate", 0.0175))
        cancel_mins = float(self.c1.get("cancel_before_tipoff_minutes", 10.0))

        def _fair_cb(m: dict, side: str, o: dict) -> float | None:
            fv, _, _ = self._fair_for_market(m, side)
            return fv

        def _cancel_cb(o: dict, m: dict, cur_fair: float | None) -> str | None:
            tip = ts(o.get("tipoff_utc"))
            if tip and (tip - now_utc()).total_seconds() <= cancel_mins * 60.0:
                return "pre_tipoff_cutoff"
            if cur_fair is not None and cur_fair < 0.05:
                return "fair_collapsed"
            return None

        poll_res = self.poll_maker_orders_v4(
            fair_fn=_fair_cb,
            cancel_check_fn=_cancel_cb,
            maker_rate=maker_rate,
            max_order_age_hours=float(self.c1.get("max_order_age_hours", 0.75)),
            cancel_adverse_bid_drift=float(self.c1.get("cancel_adverse_bid_drift", 0.03)),
            cancel_fair_prob_drop=float(self.c1.get("cancel_fair_prob_drop", 0.03)),
        )

        # 5. Manage exits (hold-to-settlement default; only fair < 0.05 salvage)
        exit_res = self.manage_exits()

        # 6. Scan for new entries (NO max_trades_per_day)
        placed = 0
        vetoed_micro = 0
        vetoed_edge_or_cap = 0
        candidates: list[dict] = []

        if not self.no_new_trades and parsed_rows:
            min_edge = float(self.c1.get("min_edge", 0.04))
            max_disagree = float(self.c1.get("max_disagreement", 0.18))
            min_price = float(self.c1.get("min_price", 0.05))
            max_price = float(self.c1.get("max_price", 0.92))
            max_spread = float(self.c1.get("max_spread", 0.12))
            min_kelly_m = float(self.c1.get("kelly_mult_min", 0.25))
            max_kelly_m = float(self.c1.get("kelly_mult_max", 0.45))
            min_frac = float(self.c1.get("min_size_frac", 0.005))
            max_frac = float(self.c1.get("max_size_frac", 0.025))
            min_dollars = float(self.c1.get("min_order_dollars", 4.0))

            existing_tks = set(self.state["positions"].keys()) | {
                o["ticker"] for o in self.state["open_orders"].values()
            }

            # Prefetch athlete gamelogs for unique matched players in parallel
            ath_ids: set[str] = set()
            for _, parsed, _ in parsed_rows:
                ath = (self._rosters.get(parsed["player_team"]) or {}).get(parsed["player_norm"])
                if ath:
                    ath_ids.add(ath["id"])
            if ath_ids:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    list(ex.map(self.nba.get_athlete_gamelog, sorted(ath_ids)))

            for m, parsed, tip in parsed_rows:
                tk = m["ticker"]
                if tk in existing_tks:
                    continue
                proj = self._project(parsed)
                if not proj or not proj.get("playable", True):
                    continue
                p_yes = nm.neg_binom_ge(parsed["threshold"], proj["mu"], proj["var"])
                fee_mult = f(m.get("fee_multiplier"), 1.0)

                best_side = None
                for side in ("yes", "no"):
                    bid, ask = self.side_bid_ask(m, side)
                    if bid <= 0 or ask <= 0 or ask >= 1.0:
                        continue
                    if (ask - bid) > max_spread + 1e-9:
                        continue
                    lim = maker_limit(bid, ask)
                    if lim < min_price - 1e-9 or lim > max_price + 1e-9:
                        continue
                    mid = 0.5 * (bid + ask)
                    fair = p_yes if side == "yes" else (1.0 - p_yes)
                    disagree_mid = abs(fair - mid)
                    disagree_lim = abs(fair - lim)
                    if disagree_mid > max_disagree + 1e-9 or disagree_lim > max_disagree + 1e-9:
                        vetoed_edge_or_cap += 1
                        continue
                    # Confidence-scaled Kelly multiplier within [0.25, 0.45] by player sample size
                    n_g = int(proj.get("n_games", 4))
                    conf = max(0.0, min(1.0, (n_g - 4.0) / 11.0))
                    k_mult = min_kelly_m + conf * (max_kelly_m - min_kelly_m)
                    k_frac, f_star, net_edge = fractional_kelly_frac(
                        fair, lim,
                        kelly_mult=k_mult, min_frac=min_frac, max_frac=max_frac,
                        maker_rate=maker_rate, fee_mult=fee_mult,
                    )
                    if net_edge < min_edge - 1e-9 or k_frac <= 0:
                        continue
                    cand = {
                        "m": m, "parsed": parsed, "proj": proj, "tip": tip,
                        "side": side, "lim": lim, "bid": bid, "ask": ask, "mid": mid,
                        "fair": round(fair, 4), "net_edge": round(net_edge, 4),
                        "k_frac": k_frac, "k_mult": round(k_mult, 3), "f_star": f_star,
                        "fee_mult": fee_mult,
                    }
                    if best_side is None or cand["net_edge"] > best_side["net_edge"]:
                        best_side = cand
                if best_side:
                    candidates.append(best_side)

            # Rank by net edge descending and apply sizing + active microstructure veto
            candidates.sort(key=lambda c: -c["net_edge"])
            for c in candidates:
                if self.open_exposure() >= self.max_open_exposure_dollars() - min_dollars:
                    break
                gk = c["parsed"]["group_key"]
                dollars, eff_frac = self.allowed_dollars_v4(
                    c["k_frac"], gk, min_frac=min_frac, max_frac=max_frac,
                )
                if dollars < min_dollars:
                    continue
                n_ct, fee_est = self.compute_contracts(dollars, c["lim"], maker_rate, c["fee_mult"])
                if n_ct <= 0:
                    continue

                # Fetch real orderbook_fp and run ACTIVE microstructure veto
                try:
                    ob, _, _ = self.api.get(f"/markets/{c['m']['ticker']}/orderbook")
                except Exception as exc:
                    log.warning("[%s] orderbook %s failed: %s", self.name, c["m"]["ticker"], exc)
                    continue

                ok_micro, micro_reason, bd = evaluate_microstructure(
                    ob, c["side"], c["lim"], n_ct,
                    min_imbalance=float(self.c1.get("micro_min_imbalance", -0.35)),
                    min_within2c_contracts=float(self.c1.get("micro_min_within2c", 25.0)),
                    within2c_order_mult=float(self.c1.get("micro_depth_order_mult", 2.0)),
                )
                if not ok_micro:
                    vetoed_micro += 1
                    self._append("orders.jsonl", {
                        "event": "MICRO_VETO", "utc": iso(now_utc()),
                        "ticker": c["m"]["ticker"], "side": c["side"], "limit": c["lim"],
                        "order_qty": n_ct, "net_edge": c["net_edge"], "fair": c["fair"],
                        "reason": micro_reason, "book_depth": bd,
                    })
                    continue

                meta = {
                    "estimate": c["fair"],
                    "entry_edge": c["net_edge"],
                    "tier_pct": eff_frac,
                    "kelly_mult": c["k_mult"],
                    "full_kelly": c["f_star"],
                    "group_key": gk,
                    "sleeve": "nba_props",
                    "stat": c["parsed"]["stat"],
                    "player_name": c["parsed"]["player_name"],
                    "threshold": c["parsed"]["threshold"],
                    "tipoff_utc": iso(c["tip"]),
                    "projection": c["proj"],
                }
                self.place_maker_order_v4(c["m"], c["side"], c["lim"], n_ct, fee_est, ob, bd, meta)
                placed += 1

        return {
            "scanned": len(all_markets),
            "in_window": len(parsed_rows),
            "candidates": len(candidates),
            "placed": placed,
            "fills": poll_res["fills"],
            "cancels": poll_res["cancels"],
            "settled": len(settled),
            "salvage_exits": exit_res["salvage_exits"],
            "vetoed_micro": vetoed_micro,
            "vetoed_cap": vetoed_edge_or_cap,
        }


if __name__ == "__main__":
    sys.exit(run_cli(ComputerOneDesk, default_until=DEFAULT_UNTIL_V4))
