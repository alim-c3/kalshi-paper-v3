"""Fill missing candles (older settled markets) from /historical/markets/{ticker}/candlesticks using processes."""
import json, sys, time, datetime as dt
from multiprocessing import Pool
from pathlib import Path
import requests

B = "https://api.elections.kalshi.com/trade-api/v2"
OUT = Path(__file__).parent / "data"
KEEP = ("end_period_ts", "yes_bid", "yes_ask", "price", "volume_fp", "volume")

def fetch_one(m):
    close = dt.datetime.fromisoformat(m["close_time"].replace("Z", "+00:00"))
    s = int((close - dt.timedelta(hours=40)).timestamp()); e = int(close.timestamp()) + 3600
    for i in range(5):
        try:
            r = requests.get(f"{B}/historical/markets/{m['ticker']}/candlesticks",
                             params={"start_ts": s, "end_ts": e, "period_interval": 60}, timeout=30)
            if r.status_code == 429:
                time.sleep(2 * (i + 1)); continue
            if r.status_code != 200:
                return m["ticker"], []
            cs = r.json().get("candlesticks") or []
            return m["ticker"], [{k: c.get(k) for k in KEEP} for c in cs]
        except Exception:
            time.sleep(1 + i)
    return m["ticker"], []

def main():
    for fp in sorted(OUT.glob("KXHIGH*.json")):
        rows = json.loads(fp.read_text())
        todo = [r["m"] for r in rows if not r["candles"] and not r.get("hist_tried")]
        if not todo:
            continue
        t = time.time()
        with Pool(4) as pool:
            got = dict(pool.map(fetch_one, todo, chunksize=4))
        for r in rows:
            if r["m"]["ticker"] in got:
                r["candles"] = got[r["m"]["ticker"]]
                r["hist_tried"] = True
        fp.write_text(json.dumps(rows))
        print(fp.stem, len(todo), sum(1 for r in rows if r["candles"]), len(rows), round(time.time() - t, 1), flush=True)

if __name__ == "__main__":
    main()
