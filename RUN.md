# Kalshi paper trading ($1,000, no account, no real orders)

Results Page: https://cursor.com/canvas/store-bf7c9cef-30f0-469f-a527-db41118eb5d6/1dfbe307-2743-4791-8bc1-59296e06519c (canvas_id 1dfbe307-2743-4791-8bc1-59296e06519c)

## Live paper run (two accounts, $1,000 each, cycle every 300 s, until 2026-12-22 09:00 ET)
- live/favourite: buys the favourite side at an ask of 0.80-0.95, 2% of equity per trade.
- live/calibrated: trades only when calibrated win rate - ask - fee >= $0.01 (quarter Kelly, max 5%).
Both: 2-48 h to scheduled end, open interest >= 1000, spread <= $0.05, top size >= 10, 20 trades/ET day, $600 max open, $100 daily loss stop, STOP file kill switch.

    cd /workspace/kalshi-paper
    ./run.sh start            # (re)start both; one command, safe to repeat
    ./run.sh status           # RUNNING + PID + last cycle
    ./run.sh stop             # halt (leaves a STOP file; start removes it)
    ./run.sh once favourite   # one manual cycle

PID files: live/<account>/state/supervisor.pid (supervisor loop restarts the engine if it crashes).
Logs: live/<account>/logs/engine.log. Ledgers: live/<account>/ledger/{trades.jsonl,trades.csv,cycles.jsonl,equity.jsonl,decisions.jsonl}.
Proof: live/<account>/proof/snapshots (market + order book JSON at each fill) and proof/settlements (official result JSON); SHA-256 of each file is in trades.jsonl.
After Dec 22 the engine opens no new trades but keeps settling open positions for up to 7 days, then writes state/FINISHED.

## Backtest
    cd /workspace/kalshi-paper/backtest
    /workspace/kalshi-desk/.venv/bin/python fetch_all.py   # settled markets Oct 16-Dec 15 (restartable, ~30 min)
    /workspace/kalshi-desk/.venv/bin/python candles.py     # hourly candles for a 6% event sample
    /workspace/kalshi-desk/.venv/bin/python backtest.py    # results/ + state/calibration_live.json
Split: train = markets settled before 2026-11-15 UTC, test = decisions after. old_biased/ holds a discarded run with a look-ahead bug (final-volume filter).

## Refresh the Page data
    /workspace/kalshi-desk/.venv/bin/python summary.py > state/page_data.json
    /workspace/kalshi-desk/.venv/bin/python verify.py      # recompute every proof hash
Then rebuild the DATA constant at the top of the Page from page_data.json (EditCanvas on the canvas_id above).

## Third account: live/refined (added Dec 16, 2026 after the loss review)
Rule: sports SPREAD markets only (paper/families.py), buy the favoured side at an ask of 0.55-0.80, 2-6 h before the
scheduled end, one position per game across all series (total/spread/half/moneyline of one match count as one game),
fixed 2% of equity; same risk limits, proof hashes and end date as the other two. The two original accounts are unchanged
(the engine change is gated on strategy: refined; backups: paper/engine.py.bak-20261216, run.sh/summary.py/RUN.md .bak-20261216).
    ./run.sh start refined     # or ./run.sh start (all three)
Research scripts: backtest/refine_data.py (features), refine_lib.py (simulator), refine_autopsy.py (loss review),
refine_grid.py (train-only grid, 672 rules), refine_test.py (test of every rule), refine_chosen.py (bootstrap, worst fill, slippage).
Results: backtest/results/refine_grid.json, refine_chosen.json.
Note: the box pauses when no agent is active; the engines freeze and resume on wake (cycles.jsonl shows the gaps), settlements catch up.
