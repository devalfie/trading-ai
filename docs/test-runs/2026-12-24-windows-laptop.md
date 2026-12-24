# Windows laptop test run, 24 December 2026

The first test run on a real laptop. Windows 11 Home, 6-core Ryzen 5 4500U, 8 GB of memory,
integrated graphics. Commit `3250306`, Python 3.12, locked library versions (`requirements/dev.lock`).

All tests ran at below-normal priority in a separate copy without keys, while the installed
service kept running on built-in practice money. No Alpaca account was involved and the US
market was shut, so this says nothing about real paper fills.

## Installed service

`check.ps1` found no problems. The task, engine, price data, forward record, backup, database,
clock and library versions all said `WORKS`. Not set up yet: dashboard password, phone alerts,
Tailscale and phone pairing. The engine still answered after the unit tests.

## Unit, end-to-end and contract tests

| Command | Result | Time |
|---|---|---|
| `pytest tests/ -n 4 --no-cov -q` | stopped by hand: free memory fell to 0.91 GB | 95 s |
| `pytest tests/ -n 2 --no-cov -q` | 1732 passed, 2 failed, 11 skipped | 319 s |

With 2 workers the tests used up to 1.34 GB and left at least 1.43 GB free. The processor
reached 100%. On an 8 GB laptop, memory is the limit rather than cores: use `-n 2`.

Both failures were in `tests/unit/test_dashboard.py` and came and went. On a re-run one passed
and one failed. Two engine runs started back to back could get the same start time, and the
dashboard could then pick the older account. The times tied in 11 of 60 tries on this laptop.
`TradingStore.start_run` now keeps the later run strictly later.
