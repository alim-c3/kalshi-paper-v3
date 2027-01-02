# Archived Kalshi paper portfolios — January 2, 2027

Values when archiving was requested, from v3-state commit fd77ad2d60528b960e9b1bfbfc328c14a74a5b2f. Paper money only.

| Account | Status | Equity | Realized P&L | W–L | Open positions | Resting orders |
|---|---|---:|---:|---:|---:|---:|
| computer_two | Current; closing open positions | $687.90 | -$188.17 | 22–30 | 26 | 0 |
| v5_weather_no | Current; closing open positions | $684.89 | -$144.36 | 13–6 | 20 | 0 |

Both accounts are hidden from the main dashboard and listed only under Archived.
New entries remain blocked. Existing positions continue to settle or be salvaged
under the accounts' existing exit rules until each account is flat.
The GitHub loop then saves the final archive to the v3-state branch under
reports/archive_jan2/ and stops running that account.

## Reopening

Once an account is final, fetch v3-state and run the following on an up-to-date main checkout.
The loop restores the final saved account from v3-state and clears its entry pause:

    python3 scripts/reopen_portfolio.py <account> --until 2027-01-31T23:59:00-05:00

Commit and push the archive and paper/portfolio_archive.json.
