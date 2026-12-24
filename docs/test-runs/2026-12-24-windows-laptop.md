# Windows laptop test run, 24 December 2026

The first test run on a real laptop. Windows 11 Home, 6-core Ryzen 5 4500U, 8 GB of memory,
integrated graphics. Commit `3250306`, Python 3.12, locked library versions (`requirements/dev.lock`).

All tests ran at below-normal priority in a separate copy without keys, while the installed
service kept running on built-in practice money. No Alpaca account was involved and the US
market was shut, so this says nothing about real paper fills.

## Installed service

`check.ps1` found no problems. The task, engine, price data, forward record, backup, database,
clock and library versions all said `WORKS`. The engine still answered after the unit tests.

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

Re-checked on the laptop with the fix (`a921ee3`): the dashboard and storage tests passed 10 times
out of 10, and 60 of 60 quick starts got different times.

The full suite with the fix (`-n 2`, 326 s): 1734 passed, 1 failed, 11 skipped. The new failure
was `test_partial_fills_from_async_broker`, also a matter of timing. Two fills saved in the same
instant came back in the wrong order. After a restart, a sale could then have been replayed
before its purchase. `TradeRecorder` now gives each fill of a symbol its own time.

## Stress test

`scripts/soak.py --cycles 4000 --seed N`: invented prices with sudden jumps, random deposits,
withdrawals, pauses, kill switches and restarts, checking the books after every cycle. Seeds 11 to
14 ran side by side, 15 alongside the replays. All five passed: 20,000 cycles, no broken rules
and no errors.

| Seed | Option | Orders | Restarts | Price shocks | Kills | Time | 95% of cycles under |
|---|---|---|---|---|---|---|---|
| 11 | none | 381 | 39 | 202 | 8 | 169 s | 35 ms |
| 12 | `--allow-short` | 940 | 39 | 215 | 4 | 225 s | 46 ms |
| 13 | `--smart-exec` | 398 | 39 | 201 | 7 | 203 s | 41 ms |
| 14 | `--loop` | 426 | 39 | 188 | 5 | 177 s | 34 ms |
| 15 | `--allow-short --smart-exec` | 586 | 39 | 182 | 5 | 221 s | 44 ms |

Each used up to 0.28 GB. The whole machine peaked at 95.5% processor use, with at least 1.43 GB
free. 

### Longer runs

`--cycles 40000 --restart-every 250` on `a921ee3`, side by side:

| Seed | Option | Result | Restarts | Price shocks | Kills | Time | Memory |
|---|---|---|---|---|---|---|---|
| 21 | none | passed | 159 | 2008 | 90 | 2755 s | 230 to 413 MB |
| 22 | `--allow-short` | failed the cash check | 159 | 1985 | 75 | 2407 s | 230 to 432 MB |
| 23 | `--smart-exec` | stopped early to free memory, no faults in 12,000 cycles | | | | 614 s | |

* **Cash check:** the practice broker used unrounded prices and fees while the database keeps 8
  decimals. An invented price fell to about $0.016, orders reached 272,738 shares, and the two
  drifted apart by up to 2.65 cents. `PaperBroker` now rounds the same way. The replay figures
  below did not change at the precision shown.
  Seed 22 repeated with the fix (`4c3e321`, 40,000 cycles, 2418 s) passed, with no drift at any
  snapshot and no two fills of a symbol at the same time. It was not an exact repeat: the practice
  broker's slippage is random and `--seed` does not control it.
* **Memory:** use levelled off within about half an hour. On Linux it stayed flat when the test's
  simulated restarts were turned off and grew faster with more of them. A real restart is a new
  process. These runs do not cover days of running.
* **Trades at the same instant** do happen in full runs: 48 of 1999 fills for seed 22, 26 of 791
  for seed 21. One pair in seed 23 was a buy and a sell of the same symbol.

## Trading replays on real past prices

`scripts/benchmark.py --jobs 3 --no-ledger`, 193 s, up to 0.64 GB. The Sharpe ratios match the
project's recorded baseline for this version.

| Window | Sharpe | Yearly return | Largest fall | Trades | Profit factor |
|---|---|---|---|---|---|
| TUNE (2001-2008) | 0.55 | +1.27% | -4.4% | 105 | 1.43 |
| HOLDOUT (2009-2013) | 0.72 | +1.25% | -3.1% | 66 | 1.46 |
| HOLDOUT2 (2013-2017) | 0.01 | +0.01% | -2.3% | 65 | 1.02 |

The software runs reliably here, but the strategy made very little, and nothing in the last window.

The graphics chip was not used: tests and replays run on the processor.
