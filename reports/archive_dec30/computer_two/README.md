# computer_two — archived paper portfolio

Archived from v3-state commit df8bcc90b7881773358c7a5d204205e151a59d0a. Paper money only.
At archive time: **0 open positions, 0 resting orders**.

| Field | Final value |
|---|---|
| Final equity | $1,033.51 |
| Realized P&L | +$33.51 |
| W–L | 5–3 |
| Last trade | Dec 29, 2026 10:43 PM ET |
| Last entry | Dec 25, 2026 10:38 AM ET |

Proof verification before archiving: 16 OK, 0 mismatches, 0 missing.

Saved files: original state/, ledger/, proof/, paper.yaml; journal.json (closed trades,
underdog journal and order history); snapshot.json (final dashboard data); SHA256SUMS.

## How to reopen

From an up-to-date checkout of the bot repository's main branch:

    python3 scripts/reopen_portfolio.py computer_two --until 2027-01-31T23:59:00-05:00
    python3 scripts/check_computer_one_lock.py
    git add paper/portfolio_archive.json
    git commit -m "Reopen computer_two"
    git push origin main

Choose any future deadline with a timezone. The next GitHub Actions loop copies the
saved state, ledger, proofs and parameters back into live/computer_two/, resumes the account,
and includes it in verification and active dashboard totals. Do not write directly
to v3-state; the loop is its only writer.

Manual alternative: remove computer_two from "archived" in paper/portfolio_archive.json and
add {"computer_two": {"until": "<future ISO datetime with timezone>"}} to "reopened".
The original deadline (Dec 29, 2026 9:00 AM ET) has expired, so a new deadline is required.
Leave paper/v4_computer_one.py, live/computer_one/paper.yaml and locks/computer_one.lock.json unchanged.
