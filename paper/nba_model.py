"""Live NBA Multi-Factor Player Props Model (Phase 1: PTS, AST, REB).

Data sources (100% free, public, unauthenticated ESPN NBA API):
- Scoreboard (exact tipoff UTC, home/away teams, live/scheduled status)
- Standings (opponent avgPointsAgainst / league average)
- Team statistics (pace proxy = FGA + 0.44*FTA - OREB + TOV, team rebounding)
- Team schedule (exact rest days since last completed game: B2B vs rested)
- League injuries (Out/Doubtful exclusion, Questionable haircut, teammate-out boost)
- Team rosters + Athlete gamelogs (last 15 regular-season games with MIN >= 8)

Fair value pipeline:
  EWMA form (per-min rate & minutes) x usage factor x pace factor
  x matchup-vs-position factor x rest factor -> projected mean (mu)
  -> Negative Binomial (overdispersed count distribution) -> monotonic ladder P(X >= k).

Transparent data-source note:
  Free ESPN public endpoints do not publish paid position-by-position Defense-vs-Position (DvP)
  tables, so matchup-vs-position uses opponent avgPointsAgainst + opponent rebounding rate
  scaled by player position (G / F / C) sensitivity. All factors are shrunk and clamped to
  prevent noisy inflated edges.
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("paper.nba_model")

ET = ZoneInfo("America/New_York")
MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

SERIES_TO_STAT = {
    "KXNBAPTS": "pts",
    "KXNBAAST": "ast",
    "KXNBAREB": "reb",
}

# Kalshi 3-letter team code -> ESPN team abbreviation
KALSHI_TO_ESPN = {
    "ATL": "ATL", "BOS": "BOS", "BKN": "BKN", "CHA": "CHA", "CHI": "CHI",
    "CLE": "CLE", "DAL": "DAL", "DEN": "DEN", "DET": "DET", "GSW": "GS",
    "HOU": "HOU", "IND": "IND", "LAC": "LAC", "LAL": "LAL", "MEM": "MEM",
    "MIA": "MIA", "MIL": "MIL", "MIN": "MIN", "NOP": "NO",  "NYK": "NY",
    "OKC": "OKC", "ORL": "ORL", "PHI": "PHI", "PHX": "PHX", "POR": "POR",
    "SAC": "SAC", "SAS": "SA",  "TOR": "TOR", "UTA": "UTAH","WAS": "WSH",
}
ESPN_TO_KALSHI = {v: k for k, v in KALSHI_TO_ESPN.items()}
# Handle occasional ESPN aliases
ESPN_TO_KALSHI.update({"GSW": "GSW", "NOP": "NOP", "NYK": "NYK", "SAS": "SAS", "UTA": "UTA", "WAS": "WAS", "PHO": "PHX"})

# Variance-to-mean ratio priors for NBA count stats (overdispersion)
PRIOR_VMR = {
    "pts": 2.40,
    "ast": 1.55,
    "reb": 1.65,
}

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


def normalize_name(name: str) -> str:
    """Normalize player name for reliable Kalshi <-> ESPN matching."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode("ascii")
    s = s.lower().strip()
    s = re.sub(r"[^a-z0-9\s]", "", s)
    parts = [p for p in s.split() if p not in ("jr", "sr", "ii", "iii", "iv", "v")]
    return " ".join(parts)


def parse_kalshi_nba_market(m: dict) -> dict | None:
    """Parse a Kalshi KXNBAPTS / KXNBAAST / KXNBAREB market dict.

    Example ticker: KXNBAPTS-26DEC23DETATL-DETPREED7-20
    Example title:  "Paul Reed: 20+ points"
    floor_strike:   19.5 (strike_type == "greater" -> P(YES) = P(stat >= 20))
    """
    tk = str(m.get("ticker") or "")
    parts = tk.split("-")
    if len(parts) < 4:
        return None
    series = parts[0].upper()
    stat = SERIES_TO_STAT.get(series)
    if not stat:
        return None

    ev_seg = parts[1].upper()  # e.g. 26DEC23DETATL
    if len(ev_seg) < 13:
        return None
    try:
        game_day = date(2000 + int(ev_seg[:2]), MONTHS[ev_seg[2:5]], int(ev_seg[5:7]))
    except Exception:
        return None
    teams_part = ev_seg[7:]
    if len(teams_part) != 6:
        return None
    away_k, home_k = teams_part[:3], teams_part[3:]
    if away_k not in KALSHI_TO_ESPN or home_k not in KALSHI_TO_ESPN:
        return None

    player_seg = parts[2].upper()
    player_team_k = player_seg[:3] if player_seg[:3] in (away_k, home_k) else None
    if not player_team_k:
        return None
    opp_team_k = home_k if player_team_k == away_k else away_k

    # Parse player name from title ("Paul Reed: 20+ points")
    title = str(m.get("title") or "")
    if ":" not in title:
        return None
    player_name = title.split(":", 1)[0].strip()
    if not player_name:
        return None

    # Strike threshold k for P(X >= k)
    fs = m.get("floor_strike")
    if fs is not None:
        k = int(math.floor(float(fs)) + 1)
    else:
        try:
            k = int(parts[3])
        except Exception:
            return None
    if k <= 0:
        return None

    return {
        "ticker": tk,
        "event_ticker": m.get("event_ticker") or f"{series}-{ev_seg}",
        "series": series,
        "stat": stat,
        "game_date": game_day,
        "away_team": away_k,
        "home_team": home_k,
        "player_team": player_team_k,
        "opp_team": opp_team_k,
        "is_home": player_team_k == home_k,
        "player_key": player_seg,
        "player_name": player_name,
        "player_norm": normalize_name(player_name),
        "threshold": k,
        "group_key": f"{ev_seg}|{player_seg}",
    }


def neg_binom_ge(k: int, mu: float, var: float) -> float:
    """Exact discrete Negative Binomial survival probability P(X >= k).

    Strictly monotonic decreasing in k for k >= 1. Falls back to Poisson if var <= mu.
    """
    if k <= 0:
        return 1.0
    if mu <= 1e-6:
        return 0.0
    if var <= mu * 1.01:
        # Poisson fallback
        cdf = 0.0
        log_mu = math.log(mu)
        for x in range(k):
            cdf += math.exp(-mu + x * log_mu - math.lgamma(x + 1.0))
        return max(0.0, min(1.0, 1.0 - cdf))

    r = (mu * mu) / (var - mu)
    p = r / (r + mu)
    log_p = math.log(max(1e-12, p))
    log_1mp = math.log(max(1e-12, 1.0 - p))
    lg_r = math.lgamma(r)
    cdf = 0.0
    for x in range(k):
        lp = math.lgamma(x + r) - lg_r - math.lgamma(x + 1.0) + r * log_p + x * log_1mp
        cdf += math.exp(lp)
    return max(0.0, min(1.0, 1.0 - cdf))


def ewma_stats(values: list[float], halflife: float = 5.0) -> tuple[float, float]:
    """Exponentially weighted mean & variance; values[0] is most recent."""
    if not values:
        return 0.0, 0.0
    weights = [0.5 ** (i / halflife) for i in range(len(values))]
    wsum = sum(weights)
    mean = sum(w * v for w, v in zip(weights, values)) / wsum
    var = sum(w * ((v - mean) ** 2) for w, v in zip(weights, values)) / wsum
    return mean, var


def project_player_stat(
    gamelog: list[dict],
    stat: str,
    *,
    position: str = "F",
    team_pace: float = 98.0,
    opp_pace: float = 98.0,
    league_pace: float = 98.0,
    opp_pts_against: float = 113.0,
    league_pts_against: float = 113.0,
    opp_reb: float = 44.0,
    league_reb: float = 44.0,
    rest_days: int = 1,
    injury_status: str = "",
    key_teammates_out: int = 0,
    min_games: int = 4,
    min_minutes_filter: float = 8.0,
) -> dict | None:
    """Multi-factor NBA player stat projection:
        usage x projected_minutes x pace x matchup_vs_position x rest x EWMA_form
    Returns projected mean, calibrated variance, factor breakdown, and sample count.
    """
    inj = (injury_status or "").strip().lower()
    if inj in ("out", "doubtful", "suspended"):
        return {
            "playable": False,
            "reason": f"injury_{inj}",
            "mu": 0.0,
            "var": 0.0,
            "n_games": 0,
        }

    valid = [g for g in gamelog if float(g.get("min", 0.0)) >= min_minutes_filter][:15]
    if len(valid) < min_games:
        return None

    mins = [float(g["min"]) for g in valid]
    vals = [float(g[stat]) for g in valid]
    rates = [v / max(1.0, m) for v, m in zip(vals, mins)]
    usg_pm = [
        (float(g.get("fga", 0.0)) + 0.44 * float(g.get("fta", 0.0)) + float(g.get("tov", 0.0))) / max(1.0, float(g["min"]))
        for g in valid
    ]

    ewma_min, _ = ewma_stats(mins, halflife=5.0)
    season_min = sum(mins) / len(mins)
    ewma_rate, _ = ewma_stats(rates, halflife=5.0)
    season_rate = sum(vals) / max(1.0, sum(mins))
    ewma_usg, _ = ewma_stats(usg_pm, halflife=5.0)
    season_usg = sum(usg_pm) / len(usg_pm)

    # 1. EWMA form (Empirical-Bayes shrunk toward season rate)
    n = len(valid)
    w_ewma = min(0.70, n / (n + 5.0))
    base_rate = w_ewma * ewma_rate + (1.0 - w_ewma) * season_rate

    # 2. Rest factor (0 days = B2B fatigue, 1 day = neutral, 2+ days = slight boost)
    if rest_days <= 0:
        rest_min_mult = 0.96
        rest_eff_mult = 0.975
    elif rest_days >= 2:
        rest_min_mult = 1.01
        rest_eff_mult = 1.012
    else:
        rest_min_mult = 1.00
        rest_eff_mult = 1.00

    # 3. Projected minutes (EWMA blended with season, adjusted for rest, injury, teammates out)
    proj_min = (0.70 * ewma_min + 0.30 * season_min) * rest_min_mult
    if inj in ("questionable", "day-to-day"):
        proj_min *= 0.92
    if key_teammates_out > 0:
        proj_min *= min(1.08, 1.0 + 0.03 * key_teammates_out)
    proj_min = max(8.0, min(40.0, proj_min))

    # 4. Usage factor (recent usage trend shrunk toward 1.0 + teammate-out redistribution)
    if season_usg > 0.05 and stat in ("pts", "ast"):
        raw_usg_ratio = ewma_usg / season_usg
        usg_trend = 1.0 + 0.35 * (raw_usg_ratio - 1.0)
    else:
        usg_trend = 1.0
    if key_teammates_out > 0:
        usg_trend *= min(1.07, 1.0 + 0.025 * key_teammates_out)
    usage_factor = max(0.88, min(1.14, usg_trend))

    # 5. Pace factor (geometric mean of team & opponent pace vs league average)
    lp = max(85.0, float(league_pace))
    tp = max(85.0, float(team_pace))
    op = max(85.0, float(opp_pace))
    raw_pace = math.sqrt((tp * op) / (lp * lp))
    pace_factor = max(0.92, min(1.09, 1.0 + 0.85 * (raw_pace - 1.0)))

    # 6. Matchup vs position factor (opponent defense allowed, weighted by position sensitivity)
    pos = (position or "F").upper()
    lpa = max(95.0, float(league_pts_against))
    opa = max(95.0, float(opp_pts_against))
    pts_ratio = opa / lpa
    lreb = max(35.0, float(league_reb))
    oreb = max(35.0, float(opp_reb))
    reb_ratio = lreb / oreb  # opponent with fewer rebounds leaves more available

    if stat == "pts":
        sens = 0.85 if "G" in pos else (0.75 if "F" in pos else 0.65)
        matchup_raw = 1.0 + sens * (pts_ratio - 1.0)
    elif stat == "ast":
        sens = 0.80 if "G" in pos else 0.60
        matchup_raw = 1.0 + sens * (pts_ratio - 1.0)
    else:  # reb
        sens = 0.80 if "C" in pos else (0.65 if "F" in pos else 0.45)
        matchup_raw = 1.0 + sens * (0.5 * (reb_ratio - 1.0) + 0.5 * (pts_ratio - 1.0))
    matchup_factor = max(0.90, min(1.12, matchup_raw))

    mu = max(0.1, base_rate * proj_min * usage_factor * pace_factor * matchup_factor * rest_eff_mult)

    # Calibrated variance (shrunk empirical variance + stat-class overdispersion prior)
    _, emp_var = ewma_stats(vals, halflife=6.0)
    prior_var = mu * PRIOR_VMR.get(stat, 1.8)
    w_var = min(0.65, n / (n + 8.0))
    var = max(mu * 1.12, w_var * emp_var + (1.0 - w_var) * prior_var)

    return {
        "playable": True,
        "stat": stat,
        "n_games": n,
        "mu": round(mu, 4),
        "var": round(var, 4),
        "sigma": round(math.sqrt(var), 4),
        "proj_min": round(proj_min, 2),
        "base_rate_pm": round(base_rate, 4),
        "usage_factor": round(usage_factor, 4),
        "pace_factor": round(pace_factor, 4),
        "matchup_factor": round(matchup_factor, 4),
        "rest_factor": round(rest_eff_mult, 4),
        "rest_days": rest_days,
        "injury_status": injury_status or "active",
        "key_teammates_out": key_teammates_out,
        "position": pos,
    }


class EspnNbaClient:
    """Thread-safe ESPN public NBA data client with disk + memory TTL caching."""

    def __init__(self, cache_dir: Path, timeout: float = 8.0):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.s = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self.s.mount("https://", adapter)
        self.s.headers.update({"User-Agent": UA})
        self._mem: dict[str, tuple[float, object]] = {}

    def _get_cached(self, key: str, url: str, ttl_s: float) -> dict | None:
        now = time.time()
        if key in self._mem and (now - self._mem[key][0]) < ttl_s:
            return self._mem[key][1]  # type: ignore[return-value]
        fp = self.cache_dir / f"{key}.json"
        if fp.exists() and (now - fp.stat().st_mtime) < ttl_s:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                self._mem[key] = (now, data)
                return data
            except Exception:
                pass
        try:
            r = self.s.get(url, timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
            self._mem[key] = (now, data)
            try:
                fp.write_text(json.dumps(data), encoding="utf-8")
            except Exception:
                pass
            return data
        except Exception as exc:
            log.warning("ESPN fetch %s failed: %s", key, exc)
            if fp.exists():
                try:
                    return json.loads(fp.read_text(encoding="utf-8"))
                except Exception:
                    return None
            return None

    def get_scoreboard(self, day: date) -> dict[tuple[str, str], dict]:
        """Return {(away_kalshi, home_kalshi): {tipoff_utc, status, event_id}} for a date."""
        ds = day.strftime("%Y%m%d")
        data = self._get_cached(
            f"sb_{ds}",
            f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates={ds}",
            ttl_s=180.0,
        )
        out: dict[tuple[str, str], dict] = {}
        if not data:
            return out
        for ev in data.get("events") or []:
            comp = (ev.get("competitions") or [{}])[0]
            home = away = None
            for c in comp.get("competitors") or []:
                abbr = (c.get("team") or {}).get("abbreviation", "").upper()
                k_abbr = ESPN_TO_KALSHI.get(abbr, abbr)
                if c.get("homeAway") == "home":
                    home = k_abbr
                elif c.get("homeAway") == "away":
                    away = k_abbr
            if home and away:
                st_name = ((ev.get("status") or {}).get("type") or {}).get("name", "")
                out[(away, home)] = {
                    "event_id": ev.get("id"),
                    "tipoff_utc": ev.get("date"),
                    "status": st_name,
                }
        return out

    def get_standings_defense(self) -> tuple[dict[str, float], float]:
        """Return ({kalshi_abbr: avg_pts_against}, league_avg_pts_against)."""
        data = self._get_cached(
            "standings",
            "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings",
            ttl_s=3600.0,
        )
        pts_against: dict[str, float] = {}
        if not data:
            return pts_against, 113.0
        for conf in data.get("children") or []:
            for entry in (conf.get("standings") or {}).get("entries") or []:
                abbr = (entry.get("team") or {}).get("abbreviation", "").upper()
                k_abbr = ESPN_TO_KALSHI.get(abbr, abbr)
                for s in entry.get("stats") or []:
                    if s.get("name") == "avgPointsAgainst" and s.get("value") is not None:
                        pts_against[k_abbr] = float(s["value"])
        avg = sum(pts_against.values()) / len(pts_against) if pts_against else 113.0
        return pts_against, round(avg, 3)

    def get_team_stats(self, kalshi_abbr: str) -> dict:
        """Return {pace, avg_reb} for a team."""
        espn_abbr = KALSHI_TO_ESPN.get(kalshi_abbr, kalshi_abbr).lower()
        data = self._get_cached(
            f"tstats_{kalshi_abbr}",
            f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{espn_abbr}/statistics",
            ttl_s=3600.0,
        )
        vals: dict[str, float] = {}
        if data:
            for cat in ((data.get("results") or {}).get("stats") or {}).get("categories") or []:
                for s in cat.get("stats") or []:
                    if s.get("name") and s.get("value") is not None:
                        try:
                            vals[s["name"]] = float(s["value"])
                        except Exception:
                            pass
        fga = vals.get("avgFieldGoalsAttempted", 88.0)
        fta = vals.get("avgFreeThrowsAttempted", 22.0)
        oreb = vals.get("avgOffensiveRebounds", 10.5)
        tov = vals.get("avgTurnovers", 13.5)
        pace = max(88.0, min(110.0, fga + 0.44 * fta - oreb + tov))
        avg_reb = vals.get("avgRebounds", 44.0)
        return {"pace": round(pace, 3), "avg_reb": round(avg_reb, 3)}

    def get_team_rest_days(self, kalshi_abbr: str, game_day: date) -> int:
        """Exact rest days before game_day from team schedule."""
        espn_abbr = KALSHI_TO_ESPN.get(kalshi_abbr, kalshi_abbr).lower()
        data = self._get_cached(
            f"tsched_{kalshi_abbr}",
            f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{espn_abbr}/schedule",
            ttl_s=1800.0,
        )
        if not data:
            return 1
        prev_days: list[date] = []
        for ev in data.get("events") or []:
            ds = ev.get("date")
            if not ds:
                continue
            try:
                dt = datetime.fromisoformat(ds.replace("Z", "+00:00")).astimezone(ET).date()
            except Exception:
                continue
            if dt < game_day:
                prev_days.append(dt)
        if not prev_days:
            return 2
        last_game = max(prev_days)
        gap = (game_day - last_game).days - 1
        return max(0, min(5, gap))

    def get_injuries(self) -> tuple[dict[str, str], dict[str, int]]:
        """Return ({norm_player_name: status}, {kalshi_team_abbr: count_of_out_players})."""
        data = self._get_cached(
            "injuries",
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries",
            ttl_s=600.0,
        )
        player_status: dict[str, str] = {}
        team_out: dict[str, int] = {}
        if not data:
            return player_status, team_out
        for team_blk in data.get("injuries") or []:
            for item in team_blk.get("injuries") or []:
                st = str(item.get("status") or "").strip()
                ath = item.get("athlete") or {}
                nm = normalize_name(ath.get("displayName") or ath.get("fullName") or "")
                abbr = ((ath.get("team") or {}).get("abbreviation") or "").upper()
                k_abbr = ESPN_TO_KALSHI.get(abbr, abbr)
                if nm:
                    player_status[nm] = st
                if st.lower() in ("out", "doubtful") and k_abbr:
                    team_out[k_abbr] = team_out.get(k_abbr, 0) + 1
        return player_status, team_out

    def get_team_roster(self, kalshi_abbr: str) -> dict[str, dict]:
        """Return {norm_player_name: {id, full_name, position}}."""
        espn_abbr = KALSHI_TO_ESPN.get(kalshi_abbr, kalshi_abbr).lower()
        data = self._get_cached(
            f"roster_{kalshi_abbr}",
            f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{espn_abbr}/roster",
            ttl_s=3600.0,
        )
        out: dict[str, dict] = {}
        if not data:
            return out
        for ath in data.get("athletes") or []:
            aid = str(ath.get("id") or "")
            fn = ath.get("fullName") or ath.get("displayName") or ""
            pos = ((ath.get("position") or {}).get("abbreviation") or "F").upper()
            if aid and fn:
                out[normalize_name(fn)] = {"id": aid, "full_name": fn, "position": pos}
        return out

    def get_athlete_gamelog(self, athlete_id: str) -> list[dict]:
        """Return list of recent regular-season games [{min, fga, fta, tov, pts, ast, reb, date}], newest first."""
        data = self._get_cached(
            f"glog_{athlete_id}",
            f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{athlete_id}/gamelog",
            ttl_s=3600.0,
        )
        if not data:
            return []
        names = data.get("names") or []
        idx = {n: i for i, n in enumerate(names)}
        events_meta = data.get("events") or {}

        def _parse_pair_att(val: str) -> float:
            if "-" in str(val):
                try:
                    return float(str(val).split("-", 1)[1])
                except Exception:
                    return 0.0
            try:
                return float(val)
            except Exception:
                return 0.0

        def _flt(arr: list, key: str) -> float:
            i = idx.get(key)
            if i is None or i >= len(arr):
                return 0.0
            try:
                return float(arr[i])
            except Exception:
                return 0.0

        rows: list[dict] = []
        for st in data.get("seasonTypes") or []:
            # Regular Season only (skip preseason/playoffs if separate)
            st_name = str(st.get("displayName") or "").lower()
            if "preseason" in st_name:
                continue
            for cat in st.get("categories") or []:
                for ev in cat.get("events") or []:
                    eid = str(ev.get("eventId") or "")
                    arr = ev.get("stats") or []
                    if not arr:
                        continue
                    gdate = (events_meta.get(eid) or {}).get("gameDate", "")
                    fg_i = idx.get("fieldGoalsMade-fieldGoalsAttempted")
                    ft_i = idx.get("freeThrowsMade-freeThrowsAttempted")
                    rows.append({
                        "event_id": eid,
                        "date": gdate,
                        "min": _flt(arr, "minutes"),
                        "fga": _parse_pair_att(arr[fg_i]) if fg_i is not None and fg_i < len(arr) else 0.0,
                        "fta": _parse_pair_att(arr[ft_i]) if ft_i is not None and ft_i < len(arr) else 0.0,
                        "tov": _flt(arr, "turnovers"),
                        "pts": _flt(arr, "points"),
                        "ast": _flt(arr, "assists"),
                        "reb": _flt(arr, "totalRebounds"),
                    })
        rows.sort(key=lambda r: r.get("date") or "", reverse=True)
        return rows

    def prefetch_teams(self, teams: set[str], max_workers: int = 6) -> tuple[dict[str, dict], dict[str, dict]]:
        """Prefetch team stats & rosters in parallel."""
        tstats: dict[str, dict] = {}
        rosters: dict[str, dict] = {}
        if not teams:
            return tstats, rosters

        def _one(ab: str):
            return ab, self.get_team_stats(ab), self.get_team_roster(ab)

        with ThreadPoolExecutor(max_workers=min(max_workers, len(teams))) as ex:
            for ab, ts_d, ros_d in ex.map(_one, sorted(teams)):
                tstats[ab] = ts_d
                rosters[ab] = ros_d
        return tstats, rosters
