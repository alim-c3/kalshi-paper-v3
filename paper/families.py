"""Market family classifier shared by the backtest research (backtest/refine_*.py) and the paper engine.
Uses only the series ticker and the series category (both known before trading)."""
import re

TENNIS_LOW = ("ITF", "CHALLENGER")
ESPORTS = ("CS2", "DOTA2", "VALORANT", "LOL", "ESOCCER", "EBASKETBALL", "OVERWATCH", "R6", "COD", "EFOOTBALL", "ECRICKET", "EHOCKEY")
PROPS = ("PTS", "AST", "REB", "3PT", "TD", "YDS", "PASS", "RSH", "REC", "NHLGOAL", "FIRSTTD", "SOG", "HITS", "KS", "HR", "RBI", "SAVES", "BLK", "STL")
WEATHER = ("HIGH", "LOWT", "RAIN", "SNOW", "TEMP", "WIND", "HURR")
ECON = ("BTC", "ETH", "SOL", "XRP", "DOGE", "INX", "NASDAQ", "SPX", "CPI", "FED", "YIELD", "DIR", "GDP", "JOBS", "PAYROLL", "EURUSD", "USDJPY", "GOLD", "OIL", "WTI", "TNOTE", "GAS", "TREAS")


def family(series: str, cat=None) -> str:
    s = series[2:] if series.startswith("KX") else series
    if any(k in s for k in TENNIS_LOW): return "tennis_lower"
    if any(s.startswith(k) for k in ESPORTS): return "esports"
    if s.startswith(("ATP", "WTA")): return "tennis_main"
    if cat == "Climate and Weather" or s.startswith(WEATHER): return "weather"
    if cat in ("Economics", "Financials", "Crypto", "Commodities") or s.startswith(ECON): return "econ_fin"
    sportsy = cat == "Sports" or re.search(r"(GAME|MATCH|TOTAL|SPREAD|1H|SCORE|WINMARGIN|NBA|NFL|NHL|MLB|NCAA|UFC|BOX|LEAGUE|LIGA|PL$|CUP)", s)
    if sportsy:
        if any(k in s for k in PROPS) and not ("TOTAL" in s or "SPREAD" in s): return "sports_prop"
        if "1H" in s or "2H" in s or "1Q" in s: return "sports_half"
        if "TOTAL" in s: return "sports_total"
        if "SPREAD" in s or "WINMARGIN" in s: return "sports_spread"
        return "sports_moneyline"
    return "other"


def game_key(event_ticker: str) -> str:
    """'KXSAUDIPLTOTAL-26DEC15HAZQAD' -> '26DEC15HAZQAD': the same match across total/spread/half/moneyline series."""
    return event_ticker.split("-", 1)[1] if "-" in event_ticker else event_ticker
