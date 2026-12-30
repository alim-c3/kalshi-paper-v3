# Archived Kalshi paper portfolios — December 30, 2026

Source: v3-state commit df8bcc90b7881773358c7a5d204205e151a59d0a.
See each account's README for details and reopening instructions.

| Account | Final equity | Realized P&L | W–L | Last trade |
|---|---:|---:|---:|---|
| [v3_revised](v3_revised/README.md) | $1,016.75 | +$16.75 | 6–3 | Dec 29, 2026 03:05 AM ET |
| [v3_favorites](v3_favorites/README.md) | $1,025.53 | +$25.53 | 14–2 | Dec 29, 2026 07:41 PM ET |
| [v3_underdog_weather](v3_underdog_weather/README.md) | $1,017.35 | +$17.35 | 3–7 | Dec 29, 2026 11:16 AM ET |
| [computer_one](computer_one/README.md) | $1,089.19 | +$89.19 | 12–6 | Dec 29, 2026 03:05 AM ET |
| [computer_two](computer_two/README.md) | $1,033.51 | +$33.51 | 5–3 | Dec 29, 2026 10:43 PM ET |

To reopen an account, choose a future deadline and run:

    python3 scripts/reopen_portfolio.py <account> --until 2027-01-31T23:59:00-05:00

Commit and push paper/portfolio_archive.json to main. The GitHub loop restores the
saved account automatically. Computer One remains locked and its original strategy
and parameters are unchanged.
