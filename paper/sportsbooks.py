"""Free, no-signup multi-sportsbook consensus odds fetcher and Kalshi matcher.

Uses Action Network's public scoreboard JSON for 6 independent major sportsbooks:
  - bet365 (79), BetMGM (75), DraftKings (68), FanDuel (69), Caesars NV (49), BetRivers (71)

Requires >= min_books (default 3) independent books to quote both sides of a market,
strips the vig from each book via multiplicative normalization, and returns the median
fair probability plus the inter-book disagreement range.
"""
from __future__ import annotations

import logging
import math
import re
import statistics
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("paper.sportsbooks")
ET = ZoneInfo("America/New_York")

# Six independent major sportsbooks (excludes synthetic Consensus=15, Open=30, and duplicate state feeds).
MAJOR_BOOKS: dict[int, str] = {
    79: "bet365",
    75: "BetMGM",
    68: "DraftKings",
    69: "FanDuel",
    49: "Caesars",
    71: "BetRivers",
}
BOOK_IDS_PARAM = ",".join(str(k) for k in MAJOR_BOOKS)

# Strict major-sports-only Kalshi series -> (Action Network league, market_kind)
SERIES_MAP: dict[str, tuple[str, str]] = {
    "KXNBAGAME": ("nba", "moneyline"),
    "KXNBASPREAD": ("nba", "spread"),
    "KXNHLGAME": ("nhl", "moneyline"),
    "KXNHLSPREAD": ("nhl", "spread"),
    "KXNFLGAME": ("nfl", "moneyline"),
    "KXNFLSPREAD": ("nfl", "spread"),
    "KXNCAAMBGAME": ("ncaab", "moneyline"),
    "KXNCAAMBSPREAD": ("ncaab", "spread"),
    "KXNCAAWBSPREAD": ("ncaaw", "spread"),
    "KXNCAAFGAME": ("ncaaf", "moneyline"),
    "KXNCAAFSPREAD": ("ncaaf", "spread"),
    "KXEPLGAME": ("soccer", "moneyline3"),
    "KXUCLGAME": ("soccer", "moneyline3"),
    "KXLALIGAGAME": ("soccer", "moneyline3"),
    "KXSERIEAGAME": ("soccer", "moneyline3"),
    "KXBUNDESLIGAGAME": ("soccer", "moneyline3"),
}

# Common Kalshi vs sportsbook abbreviation aliases
ABBR_ALIASES: dict[str, set[str]] = {
    "GSW": {"GS", "GSW"}, "GS": {"GS", "GSW"},
    "NOP": {"NO", "NOP"}, "NO": {"NO", "NOP"},
    "NYK": {"NY", "NYK"}, "NY": {"NY", "NYK"},
    "SAS": {"SA", "SAS"}, "SA": {"SA", "SAS"},
    "PHX": {"PHO", "PHX"}, "PHO": {"PHO", "PHX"},
    "WAS": {"WSH", "WAS"}, "WSH": {"WSH", "WAS"},
    "UTA": {"UTAH", "UTA"}, "UTAH": {"UTAH", "UTA"},
    "BKN": {"BKN", "BRK", "NJ"}, "BRK": {"BKN", "BRK"},
    "CHA": {"CHA", "CHO"},
    "LAK": {"LA", "LAK"}, "TBL": {"TB", "TBL"}, "TB": {"TB", "TBL"},
    "NJD": {"NJ", "NJD"}, "SJS": {"SJ", "SJS"}, "VGK": {"VGK", "VEG"},
    "LAR": {"LA", "LAR"}, "LVR": {"LV", "LVR"}, "LV": {"LV", "LVR"},
    "JAX": {"JAC", "JAX"}, "JAC": {"JAC", "JAX"},
    "GBP": {"GB", "GBP"}, "GB": {"GB", "GBP"},
    "KCC": {"KC", "KCC"}, "KC": {"KC", "KCC"},
    "SFO": {"SF", "SFO"}, "SF": {"SF", "SFO"},
    "NEP": {"NE", "NEP"}, "NE": {"NE", "NEP"},
}


def american_to_prob(odds: float) -> float:
    o = float(odds)
    if o == 0:
        return 0.5
    return (-o) / (-o + 100.0) if o < 0 else 100.0 / (o + 100.0)


def devig_power(raw_probs: list[float]) -> list[float] | None:
    """Power de-vigging: solve sum(p_i^k) = 1 for k > 0 via bisection."""
    if not raw_probs or any(p <= 0.0 or p >= 1.0 for p in raw_probs):
        return None
    ov = sum(raw_probs)
    if not (1.00 <= ov <= 1.20):
        return None
    if abs(ov - 1.0) < 1e-9:
        return list(raw_probs)
    lo, hi = 1.0, 2.0
    while sum(p ** hi for p in raw_probs) > 1.0 and hi < 100.0:
        hi *= 2.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if sum(p ** mid for p in raw_probs) > 1.0:
            lo = mid
        else:
            hi = mid
    k = 0.5 * (lo + hi)
    probs = [p ** k for p in raw_probs]
    s = sum(probs)
    return [p / s for p in probs] if s > 0 else None


def devig_probs(raw_probs: list[float], method: str = "multiplicative") -> list[float] | None:
    if method == "power":
        return devig_power(raw_probs)
    ov = sum(raw_probs)
    if not (1.00 <= ov <= 1.20):
        return None
    return [p / ov for p in raw_probs]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _team_tokens(team: dict) -> set[str]:
    toks = set()
    for key in ("abbr", "location", "display_name", "short_name", "full_name"):
        v = (team.get(key) or "").strip()
        if not v:
            continue
        toks.add(v.lower())
        toks.add(_norm(v))
    abbr = (team.get("abbr") or "").upper()
    for a in ABBR_ALIASES.get(abbr, {abbr} if abbr else set()):
        toks.add(a.lower())
    return {t for t in toks if len(t) >= 2}


class SportsbookConsensus:
    def __init__(self, min_books: int = 3, max_disagreement: float = 0.06, cache_ttl_s: int = 240,
                 spread_fix: bool = False, devig_method: str = "multiplicative"):
        # spread_fix: matches real Kalshi spread titles ('wins by over 7.5 points').
        # devig_method: 'multiplicative' (legacy default) or 'power' (exact p1^k + p2^k = 1).
        self.spread_fix = spread_fix
        self.devig_method = devig_method
        self.min_books = min_books
        self.max_disagreement = max_disagreement
        self.cache_ttl_s = cache_ttl_s
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
        )
        self._cache: dict[str, tuple[float, list[dict]]] = {}

    def fetch_league(self, league: str, days_ahead: int = 2) -> list[dict]:
        now_t = time.time()
        if league in self._cache and (now_t - self._cache[league][0]) < self.cache_ttl_s:
            return self._cache[league][1]
        seen: dict[int, dict] = {}
        base_dt = datetime.now(ET)
        for d_off in range(days_ahead + 1):
            dt_s = (base_dt + timedelta(days=d_off)).strftime("%Y%m%d")
            url = f"https://api.actionnetwork.com/web/v2/scoreboard/{league}?bookIds={BOOK_IDS_PARAM}&date={dt_s}"
            try:
                r = self.session.get(url, timeout=20)
                if r.status_code != 200:
                    log.warning("Action Network %s %s HTTP %s", league, dt_s, r.status_code)
                    continue
                for g in r.json().get("games") or []:
                    if g.get("status") in ("scheduled", "pre"):
                        seen[g["id"]] = g
            except Exception as exc:  # noqa: BLE001
                log.warning("Action Network %s %s failed: %s", league, dt_s, exc)
            time.sleep(0.15)
        games = list(seen.values())
        self._cache[league] = (now_t, games)
        return games

    def _match_game(self, league: str, market: dict) -> tuple[dict | None, dict | None, str | None]:
        """Match a Kalshi market to an Action Network game and YES-side team (or 'TIE')."""
        exp_s = market.get("expected_expiration_time") or market.get("close_time")
        if not exp_s:
            return None, None, None
        exp_ts = datetime.fromisoformat(exp_s.replace("Z", "+00:00")).timestamp()
        title = (market.get("title") or "").lower()
        title_norm = _norm(title)
        sub = (market.get("yes_sub_title") or "").strip()
        sub_l = sub.lower()
        sub_n = _norm(sub)
        ev = (market.get("event_ticker") or "").upper()
        tk_suf = (market.get("ticker") or "").split("-")[-1].upper()
        # Strip trailing digits from spread suffix e.g. PHI8 -> PHI
        tk_team_suf = re.sub(r"[0-9]+$", "", tk_suf)

        for g in self.fetch_league(league):
            st_s = g.get("start_time")
            if not st_s:
                continue
            gt = datetime.fromisoformat(st_s.replace("Z", "+00:00")).timestamp()
            # Kalshi expected_expiration_time is typically start_time + 2.5 to 4.5 hours
            if not (-2 * 3600 <= (exp_ts - gt) <= 9 * 3600):
                continue
            teams = g.get("teams") or []
            if len(teams) != 2:
                continue
            matched_both = 0
            yes_team = None
            for t in teams:
                abbr = (t.get("abbr") or "").upper()
                abbrs = ABBR_ALIASES.get(abbr, {abbr} if abbr else set())
                loc = (t.get("location") or "").lower()
                disp = (t.get("display_name") or "").lower()
                full = (t.get("full_name") or "").lower()
                in_title = (
                    (loc and len(loc) >= 3 and loc in title)
                    or (disp and len(disp) >= 3 and disp in title)
                    or (_norm(full) and _norm(full) in title_norm)
                    or any(a and len(a) >= 2 and a in ev for a in abbrs)
                )
                if in_title:
                    matched_both += 1
                is_yes = (
                    (tk_team_suf and tk_team_suf in abbrs)
                    or (sub_l and (sub_l == loc or sub_l == disp or sub_l == full or (len(sub_l) >= 4 and sub_l in full)))
                    or (sub_n and len(sub_n) >= 4 and (sub_n == _norm(loc) or sub_n == _norm(disp) or sub_n == _norm(full)))
                )
                if is_yes and yes_team is None:
                    yes_team = t
            if matched_both >= 2:
                if tk_suf == "TIE" or "tie" in sub_l or "draw" in sub_l:
                    return g, None, "TIE"
                if yes_team is not None:
                    return g, yes_team, "TEAM"
        return None, None, None

    def _parse_kalshi_spread(self, market: dict) -> float | None:
        """Extract spread value from Kalshi spread title e.g. 'wins by over 7.5 points' -> -7.5."""
        title = (market.get("title") or "").lower()
        if getattr(self, "spread_fix", False):
            # 'Toronto wins by over 7.5 points' / 'Arsenal wins by more than 3.5 goals?' -> YES team spread -7.5 / -3.5
            m = re.search(r"wins by (?:over|more than) ([0-9]+(?:\.[0-9]+)?)\s*(?:points?|goals?|runs?)", title)
            if m:
                return -float(m.group(1))
            fs = market.get("floor_strike")
            if fs is not None and "wins by" in title:
                try:
                    return -float(fs)
                except (TypeError, ValueError):
                    return None
            return None
        m = re.search(r"wins by over ([0-9]+(?:.[0-9]+)?)s+(?:points|goals|runs)", title)
        if not m:
            return None
        return -float(m.group(1))

    def evaluate_market(self, market: dict) -> dict | None:
        """Return de-vigged consensus fair probability for YES on this Kalshi market, or None."""
        series = (market.get("ticker") or "").split("-")[0].upper()
        if series not in SERIES_MAP:
            return None
        league, kind = SERIES_MAP[series]
        g, yes_team, match_type = self._match_game(league, market)
        if g is None:
            return None

        per_book: dict[str, dict] = {}
        target_spread = self._parse_kalshi_spread(market) if kind == "spread" else None
        if kind == "spread" and target_spread is None:
            return None

        for bid_s, mkt in (g.get("markets") or {}).items():
            bid = int(bid_s)
            if bid not in MAJOR_BOOKS:
                continue
            bname = MAJOR_BOOKS[bid]
            ev = mkt.get("event") or {}

            if kind == "moneyline":
                if yes_team is None:
                    continue
                mls = ev.get("moneyline") or []
                if len(mls) != 2:
                    continue
                odds_vals = [x.get("odds") for x in mls]
                if any(o is None for o in odds_vals):
                    continue
                dv = devig_probs([american_to_prob(o) for o in odds_vals], method=self.devig_method)
                if not dv:
                    continue
                for x, p in zip(mls, dv):
                    if x.get("team_id") == yes_team["id"]:
                        per_book[bname] = {"fair_yes": round(p, 4), "raw_odds": x.get("odds")}
                        break

            elif kind == "moneyline3":
                mls = ev.get("moneyline") or []
                if len(mls) != 3:
                    continue
                odds_vals = [x.get("odds") for x in mls]
                if any(o is None for o in odds_vals):
                    continue
                dv = devig_probs([american_to_prob(o) for o in odds_vals], method=self.devig_method)
                if not dv:
                    continue
                for x, p in zip(mls, dv):
                    if match_type == "TIE" and x.get("side") == "draw":
                        per_book[bname] = {"fair_yes": round(p, 4), "raw_odds": x.get("odds")}
                        break
                    if match_type == "TEAM" and yes_team and x.get("team_id") == yes_team["id"]:
                        per_book[bname] = {"fair_yes": round(p, 4), "raw_odds": x.get("odds")}
                        break

            elif kind == "spread":
                if yes_team is None or target_spread is None:
                    continue
                sps = ev.get("spread") or []
                if len(sps) != 2:
                    continue
                odds_vals = [x.get("odds") for x in sps]
                if any(o is None for o in odds_vals):
                    continue
                yes_entry = next((x for x in sps if x.get("team_id") == yes_team["id"]), None)
                if not yes_entry or yes_entry.get("value") is None:
                    continue
                # Require exact spread match (e.g. -7.5 == -7.5)
                if abs(float(yes_entry["value"]) - target_spread) > 0.01:
                    continue
                dv = devig_probs([american_to_prob(o) for o in odds_vals], method=self.devig_method)
                if not dv:
                    continue
                for x, p in zip(sps, dv):
                    if x.get("team_id") == yes_team["id"]:
                        per_book[bname] = {
                            "fair_yes": round(p, 4),
                            "raw_odds": x.get("odds"),
                            "spread": float(x["value"]),
                        }
                        break

        if len(per_book) < self.min_books:
            return None

        vals = [v["fair_yes"] for v in per_book.values()]
        med = round(statistics.median(vals), 4)
        spread_rng = round(max(vals) - min(vals), 4)
        teams_summary = [
            {"id": t.get("id"), "abbr": t.get("abbr"), "full_name": t.get("full_name")}
            for t in (g.get("teams") or [])
        ]
        return {
            "source": "actionnetwork_public_v2",
            "league": league,
            "kind": kind,
            "an_game_id": g.get("id"),
            "start_time": g.get("start_time"),
            "teams": teams_summary,
            "yes_team": yes_team.get("full_name") if yes_team else "TIE",
            "target_spread": target_spread,
            "fair_yes": med,
            "fair_no": round(1.0 - med, 4),
            "devig_method": self.devig_method,
            "book_count": len(per_book),
            "book_disagreement": spread_rng,
            "disagreement_veto": spread_rng > self.max_disagreement,
            "books": per_book,
        }


# Margin-of-victory std dev (points) for Normal alternate-spread interpolation.
ALT_SPREAD_SIGMA: dict[str, float] = {
    "ncaab": 11.0,
    "ncaaw": 11.5,
    "nba": 12.0,
    "nfl": 13.5,
    "ncaaf": 14.5,
}
ALT_SPREAD_MAX_DIST = 5.5


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Inverse standard-normal CDF (Acklam approximation, |err| < 1.2e-8)."""
    p = min(max(p, 1e-9), 1.0 - 1e-9)
    a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
         1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00]
    b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
         6.680131188771972e+01, -1.328068155288572e+01]
    c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
         -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00]
    d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
         3.754408661907416e+00]
    pl = 0.02425
    if p < pl:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    if p > 1.0 - pl:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0]*q+c[1])*q+c[2])*q+c[3])*q+c[4])*q+c[5]) / ((((d[0]*q+d[1])*q+d[2])*q+d[3])*q+1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0]*r+a[1])*r+a[2])*r+a[3])*r+a[4])*r+a[5])*q / (((((b[0]*r+b[1])*r+b[2])*r+b[3])*r+b[4])*r+1.0)


def alt_spread_fair_yes(book_line: float, book_fair_yes: float, kalshi_line: float, sigma: float) -> float:
    """Fair P(YES) for Kalshi spread `kalshi_line` from a book's main line.

    Sign convention (same as _parse_kalshi_spread / Action Network): the line is the YES
    team's spread, negative when the YES team must WIN by more than |line|.
    YES covers line L  <=>  margin_yes > -L.  With margin_yes ~ Normal(mu_m, sigma):
      p_book = P(margin > -book_line)  =>  mu_m = -book_line + sigma * Phi^-1(p_book)
      P(margin > -L) = Phi((mu_m + L) / sigma)
    So a team whose main line is -7.5 is >50% to cover -5.5 and <50% to cover -9.5.
    """
    mu_m = -float(book_line) + sigma * _norm_ppf(float(book_fair_yes))
    return _norm_cdf((mu_m + float(kalshi_line)) / sigma)


def _alt_spread_eval(self, market: dict) -> dict | None:
    """Alternate-line spread pricing via Normal margin model (basketball/football only).

    Used when no exact main-line match exists. Requires >= min_books major books quoting a
    main spread for the matched game, and |kalshi_line - consensus_main_line| <= 5.5.
    """
    series = (market.get("ticker") or "").split("-")[0].upper()
    if series not in SERIES_MAP:
        return None
    league, kind = SERIES_MAP[series]
    sigma = ALT_SPREAD_SIGMA.get(league)
    if kind != "spread" or sigma is None:
        return None
    target = self._parse_kalshi_spread(market)
    if target is None:
        return None
    g, yes_team, _ = self._match_game(league, market)
    if g is None or yes_team is None:
        return None
    per_book: dict[str, dict] = {}
    for bid_s, mkt in (g.get("markets") or {}).items():
        bid = int(bid_s)
        if bid not in MAJOR_BOOKS:
            continue
        sps = (mkt.get("event") or {}).get("spread") or []
        if len(sps) != 2:
            continue
        odds_vals = [x.get("odds") for x in sps]
        if any(o is None for o in odds_vals):
            continue
        ye = next((x for x in sps if x.get("team_id") == yes_team["id"]), None)
        if not ye or ye.get("value") is None:
            continue
        dv = devig_probs([american_to_prob(o) for o in odds_vals], method=self.devig_method)
        if not dv:
            continue
        p_yes = next((p for x, p in zip(sps, dv) if x.get("team_id") == yes_team["id"]), None)
        if p_yes is None:
            continue
        bl = float(ye["value"])
        per_book[MAJOR_BOOKS[bid]] = {
            "spread": bl,
            "main_fair_yes": round(p_yes, 4),
            "fair_yes": round(alt_spread_fair_yes(bl, p_yes, target, sigma), 4),
            "raw_odds": ye.get("odds"),
        }
    if len(per_book) < self.min_books:
        return None
    # Drop books whose "main" line is an alternate (e.g. +13.5 at -600) far from the consensus line.
    med_line = statistics.median(v["spread"] for v in per_book.values())
    per_book = {k: v for k, v in per_book.items() if abs(v["spread"] - med_line) <= 3.0}
    if len(per_book) < self.min_books:
        return None
    main_line = statistics.median(v["spread"] for v in per_book.values())
    if abs(target - main_line) > ALT_SPREAD_MAX_DIST + 1e-9:
        return None
    vals = [v["fair_yes"] for v in per_book.values()]
    med = round(statistics.median(vals), 4)
    rng = round(max(vals) - min(vals), 4)
    return {
        "source": "actionnetwork_public_v2_alt_normal",
        "league": league,
        "kind": kind,
        "an_game_id": g.get("id"),
        "start_time": g.get("start_time"),
        "yes_team": yes_team.get("full_name"),
        "target_spread": target,
        "consensus_main_spread": main_line,
        "sigma": sigma,
        "alt_line": True,
        "fair_yes": med,
        "fair_no": round(1.0 - med, 4),
        "devig_method": self.devig_method,
        "book_count": len(per_book),
        "book_disagreement": rng,
        "disagreement_veto": rng > self.max_disagreement,
        "books": per_book,
    }


SportsbookConsensus.evaluate_spread_alt = _alt_spread_eval
