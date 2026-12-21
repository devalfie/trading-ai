# Testing

trading-ai has three layers of tests. All of them run offline: no market data
from the internet, no broker account, no real database.

| Layer | Where | What it proves | Time |
|---|---|---|---|
| Unit | `tests/unit/` | each module on its own (risk limits, funding rules, API auth, …) | ~1 min |
| End-to-end | `tests/e2e/` | the whole system wired together behaves correctly | ~5 s |
| Soak | `scripts/soak.py` | the whole system keeps behaving correctly over thousands of cycles | 5–30 s |

## Setup

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Running

```bash
# everything pytest knows about
.venv/bin/pytest -q --no-cov

# one layer
.venv/bin/pytest -q --no-cov tests/unit
.venv/bin/pytest -q --no-cov tests/e2e

# soak (defaults: 500 cycles, 3 symbols, restart every 100 cycles)
.venv/bin/python scripts/soak.py
.venv/bin/python scripts/soak.py --cycles 5000 --seed 7 --restart-every 250 --progress 500
```

Run the e2e tests and a soak run before merging anything that touches the
engine, broker, storage, funding or API code.

## End-to-end tests

`tests/e2e/harness.py` builds one complete "process" the same way
`trading-ai run --paper-book NAME --with-api` does (it mirrors `main.run` line
by line): paper broker, decision engine with its risk manager, pre-trade gate,
circuit breaker and protective exits, the trade recorder on a temporary SQLite
file, reconciliation, saved exit levels, funding with the simulated provider,
the audit log, and the phone API with its security middleware.

Three things are swapped so tests are fast and deterministic:

* **Prices** come from `PriceFeed`: synthetic history, then one bar per cycle.
  Tests can force a move, e.g. `stack.cycle(feed, moves={"AAPL": -0.08})` is an
  8% gap down.
* **Signals** come from `ScriptedGenerator`: `stack.generators["AAPL"].push(LONG)`
  makes the next bar emit a long signal with a stop and target.
* **The phone** is FastAPI's `TestClient`, using the real read, control and
  funding tokens (test-only values).

One `stack.cycle(feed)` is one pass of the run loop: new bar → signals →
orders → exits → save history → funding refresh → reconcile → circuit breaker.
To test a restart, stop the stack and build a new one on the same database
(`Checked.restart()` in `conftest.py`).

What the tests cover:

* `test_trading_flow.py`: a signal becomes an order, a position, an activity
  entry and an equity point; take-profit and stop-loss exits (including a gap
  through the stop) record trades that show up in `/trades`, `/performance`
  and `/pnl/daily`; the pre-trade gate blocks an oversized order; the circuit
  breaker trips on a gap, pauses trading, and resume re-bases it; controls need
  the control token, kill needs `"KILL"`, and every control call is audited.
* `test_funding_and_restart.py`: deposit and withdrawal through the phone flow
  (request → challenge → confirm) move cash but don't count as profit or trip
  the breaker; only the funding token can move money; a restart restores cash,
  positions and stop/target levels, reconciles cleanly, doesn't duplicate fills
  or re-apply transfers, and restored stops still fire; a kill or pause survives
  restarts until someone resumes (durable engine state); `/healthz` returns 503
  when the loop stops ticking.
* `test_lease_and_devices.py`: a second engine on the same book is refused
  (`trading-ai run` exits 75); a crashed engine's lease frees after its TTL and
  the next engine restores everything without duplicate fills; activity ids keep
  increasing across restarts so the phone's `after_id` poll has no gaps; a phone
  paired by QR code works, can't use controls with a read scope, and revoking it
  takes effect on the next request and survives restarts.
* `test_service_parity.py`: the same scripted session (entries, take-profit and
  stop exits, a deposit, a kill, a restart, a resume) driven through the old loop
  body and through `runtime.TradingService.run_cycle` places the same orders.
  Stacks use the service by default, as `main.run` does since PR 55;
  `StackConfig(use_service=False)` drives the old loop body.
* `test_run_with_api.py`: starts the real `trading-ai run --with-api` command
  (real uvicorn on a free loopback port), runs one service cycle, then calls the
  API over HTTP like the phone: read endpoints, 401 without a token, 403 for a
  read token on controls, a pause with the control token that shows in status
  and the audit log, and a clean stop. This is the one test that catches
  mistakes in `main.run`'s own wiring (like the PR 55 startup crash). A second
  test runs many real service cycles while a phone thread polls every read
  endpoint and changes limits at the same time: no 5xx, every cycle finishes,
  the audit hash chain verifies, and the engine ends on the limits the phone set.
  It runs 40 cycles by default, 300 with `check.sh --full`, or
  `TRADING_E2E_RUN_CYCLES=N`. Synthetic daily bars are often "stale", so this
  soak mainly tests the API, the engine and threads running side by side, not
  trading volume (`scripts/soak.py` covers that).
* `test_loss_limits.py`: the risk manager's 2% daily and 5% weekly loss
  limits with real orders, prices that fall while positions are open, and an
  engine clock (`StackConfig.engine_clock`) that crosses days and weeks. A loss
  later in the day blocks new entries, the next day and the next week start
  fresh (across a restart too), and a withdrawal is not a loss. Three of them
  are strict xfail until the PR 78 bugs are fixed; the fix removes the markers.
* `test_backtest_integrity.py`: the scoreboard can't lie. It runs the
  benchmark's own replay (`scripts/backtest_report.run`, next-open fills, 5 bps
  commission and 2 bps slippage) and checks: the same tape twice is identical;
  changing every price after day k leaves every order and equity point before
  day k unchanged (no look-ahead); every fill is the next bar's open moved
  2 bps against the trader, with 5 bps commission; final equity = fills −
  commission + open positions at the last close. It runs the live composite by
  default, plus a baseline strategy with `check.sh --full`
  (`TRADING_E2E_FULL_BACKTEST=1`).
* `test_shadow.py`: with shadow challengers configured (one always long, one
  that raises, one that scribbles on its bars), every bar gets a champion row
  and a row per working challenger, and the same seeded session with and
  without shadow places the same orders.
* `test_smart_execution.py`: `TRADING_EXEC_MODE=smart` with every order a
  5-slice TWAP that lasts about 3 cycles (`StackConfig.smart_exec`,
  `exec_clock`, `exec_ticks`). While orders are half filled, positions match
  the broker and the reconciler doesn't pause; the database holds one order per
  engine decision; TCA has a row per child. The kill switch, a pause, a lost
  lease and a restart stop the remaining slices. `scripts/soak.py --smart-exec`
  runs the same setup for thousands of random cycles.
* `test_lease_and_devices.py::test_standby_takes_over…`: the real
  `trading-ai run --standby` waits while the book is held, takes over after the
  active engine crashes, and restores its positions.
* `test_limit_controls.py`: bounded phone limits (PR 74). A tighten applies at
  once and really blocks orders; a loosen waits for the delay (test clock) and
  then applies on the next cycle; `/risk`, `/controls/limits`, the gate and the
  breaker all show the effective values; overrides and pending loosens survive
  a restart, and one that came due while the engine was down applies at start;
  read tokens get 403, values above the ceiling get 422 (all or nothing);
  cancelling is audited. The harness wires `BoundedLimits` like `main.run` and
  ticks it once per cycle (`StackConfig.loosen_delay`, `controls_clock`).
* `test_soak_smoke.py`: a 60-cycle soak run passes, so the script keeps working.

### Invariants

`check_invariants(stack, initial_capital, control_actions)` is called after
every step. It returns the rules that are broken:

1. **Funding ledger balances**: every ledger transaction sums to zero, so all
   accounts together sum to zero.
2. **Positions agree**: positions implied by the recorded fills equal the
   broker's positions.
3. **Orders are unique and consistent**: every order has a client id, no two
   share one, and fills never add up to more than the order.
4. **Cash is conserved**: broker cash = starting capital + net transfers +
   sells − buys − commission, from the fills in the database.
5. **History is current**: the last saved balance equals the broker's equity
   (checked right after a cycle).
6. **Control actions are audited**: every pause, resume and kill sent from the
   phone, including refused ones, is in the audit log.

## Soak test

`scripts/soak.py` runs the same stack for N cycles with no sleeping. Each
cycle prices move randomly, with occasional shocks and gaps (`--shock-prob`,
`--max-gap`); signals are random (`--p-signal`); an "operator" randomly
deposits, withdraws, pauses and kills from the phone, resumes a paused engine
after `--resume-after` cycles, and the process restarts on the same database
every `--restart-every` cycles. Invariants are checked after every cycle.

The report lists signals, orders, fills, trades, exits, breaker trips, why the
engine paused, funding activity, restarts, equity and time per cycle:

```
Soak test report
────────────────
cycles      2000  (seed 2, symbols AAPL, MSFT, NVDA)
trading     898 signals, 112 orders, 112 fills, 32 closed trades, 29 protective exits
safety      0 breaker trips, 0 reconciliation pauses, 7 kills, 8 pauses, 14 resumes
funding     33 deposits, 13 withdrawals, 11 refused, net +89,793.14
process     7 restarts, 105 price shocks
equity      100,000.00 → 192,546.22
timing      per cycle p50 4.79 ms, p95 7.72 ms, max 16.36 ms; total 25.12 s
result      PASS: no invariant violations
```

(Equity grows mostly from the random deposits; refused transfers are ones the
funding limits correctly turned down, such as the daily withdrawal cap.)

It exits with status 1 if any invariant broke, any cycle raised, or the p95
cycle time is over `--max-cycle-ms`. Useful flags: `--fail-fast`, `--json
report.json`, `--db path.db` (keep the database to inspect it), `--verbose`
(engine logs and tracebacks), `--allow-short` (paper shorts), `--loop`
(drive cycles through the old loop body instead of `TradingService.run_cycle`). The soak lifts the pre-trade
gate's orders-per-minute/day limits: they count wall-clock time, and a soak
squeezes weeks of bars into seconds, so they would stop all trading after 200
orders. The e2e tests keep the real limits.

## Known issues found by these tests

None open. Fixed since: paper shorts (PR 23), pause reason growing on every
restart (PR 26).
