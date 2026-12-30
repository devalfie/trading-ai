# Going live: promotion gates and the sign-off checklist

Real money is reached in two separate steps, and both are yours:

1. **A strategy earns a live stage** through the promotion gates below, approved from your phone.
2. **The server is started with `--live`**, after you have signed off the checklist at the end of
   this page. Until then every strategy, whatever its stage, trades the Alpaca **paper** account.

Nothing in the promotion system can do step 2.

## Proof before real money

A real account cannot buy anything until the engine has proved itself on its forward paper record
(`scripts/forward_report.py record`, which the Windows supervisor runs for you). Check where it
stands at any time:

```
python -m trading_ai.governance.proof            # or ... proof AAPL,MSFT,NVDA
```

Every one of these must hold. Anything missing or unreadable counts as a fail.

| Check | Bar |
|---|---|
| Length | 252 trading days (about a year) on the strategy settings in use now; changing them restarts the count |
| Cash | Beat cash at UK Bank Rate, in pounds after costs, by more than luck would explain (95% interval above zero). A Bank Rate set below 4% is counted as 4% |
| Fund mix | The same against an S&P 500 fund plus that cash, mixed to the same worst fall |
| Trading itself | Also ahead of US T-bills in dollars, by more than luck would explain, so neither a falling pound nor interest can pass for skill |
| Record quality | Real market prices, unaltered audit chain, newest entry at most 7 days old, at most 5% of days missing or late, at least 20 trades |
| Same trading | Same shares, daily timeframe, no short selling |
| Approval | Each strategy set `mode: live` is approved for a live stage on the phone, and no other is. To trade one that was in shadow, set it `live` in the yaml first, which restarts the record |

Idle cash earns interest on both sides. The engine's idle dollars are paid a US T-bill fund's
return, on the paper account's terms: 5% kept back, a cost on every change, nothing on money in
shares. A real account must actually pay that for the comparison to hold (see the sign-off list).

**No setting, file or flag changes this bar.** With `--live` and no proof the engine refuses to
start. If the account already holds shares it starts sell-only, so they stay protected. The check
is repeated every 15 minutes while running, so buying stops if the evidence goes stale or the
engine falls behind.

Keep the paper record being written while you trade live, or buying stops after 7 days. It is honest
to expect this to stay locked: no tested strategy has so far beaten cash by more than luck.
At today's size the pound's swings against the dollar are also far larger than anything the engine
makes, so even a very good engine would rarely pass (research log, P-01).

## The lifecycle

| Stage | What the strategy does | How it gets there |
|---|---|---|
| Research | Nothing in the engine; it exists in the research log | Disabled in `config/strategies.yaml` |
| Shadow | Runs every cycle and logs what it *would* do | Approval only |
| Paper | Places orders on paper accounts | 5 days in shadow + approval |
| Live (small) | May trade live, capped at **5% of equity** | Paper record passes the gates + approval |
| Live (full) | May trade live with its configured budget | Live-small record passes stricter gates + approval |

Strategies move **up one stage at a time** and can be moved **down any number of stages at once**.
A strategy seen for the first time starts at its `strategies.yaml` mode, except that `live` starts
at **paper**: nothing begins in a live stage without passing a gate.

## The gates (`config/promotion.yaml`)

Gates are measured only on days *after* the strategy entered its current stage, so the record is
out of sample. Flat days count. Missing evidence (too few days for a Sharpe, no simulator record to
compare with) is a **fail**, never a pass.

| Gate | to Live (small) | to Live (full) |
|---|---|---|
| Days in stage | ≥ 28 | ≥ 56 |
| Trades in stage | ≥ 30 | ≥ 60 |
| Sharpe (annualised, daily) | ≥ 0.75 | ≥ 1.0 |
| Probabilistic Sharpe vs 0 | ≥ 0.90 | ≥ 0.95 |
| Worst drawdown | ≤ 10% | ≤ 8% |
| Paper vs simulator tracking error | ≤ 5% | ≤ 5% |
| Commissions per traded value | ≤ 10 bps | ≤ 10 bps |

Shares still held are valued at each day's closing price (from the forward record; today, at the
price the engine last saved, if under 36 hours old), so a loss not yet taken counts. If a held share
has no up-to-date price, the Sharpe, confidence and drawdown gates fail.

The tracking-error gate compares the paper account with the tested engine replayed on the same
prices (the forward record), valuing both at the same closes. It needs at least 20 compared days
covering 90% of the market days since the stage began, drift on no more than 5% of them, and the
strategy must be the only one trading. Otherwise it has no number and fails.

**Drift** is a gap that prices cannot explain: one side holds a share the other does not (2% of the
account or more), the same share differs by more than 5% of the account, or a day's results differ
by more than 1%. Being one day ahead of the test is not drift: the engine trades just before the
close, the test fills at the next open. After two such days in a row the phone gets one alert,
for the paper account and for a real-money one. A live stage is demoted for tracking error, or for
drift on more than 5% of at least 20 compared days, even when the record is too poor to pass a gate. The check runs with each
day's forward record; keep a named paper account (the Windows supervisor uses `main`), or a
restart looks like a new account.

## Step-up approval

1. **Request** (phone, control permission): allowed only when every gate for the next stage passes.
   The gate values are stored with the request. Requests expire after 24 hours.
2. **Approve** (phone, control permission, biometrics; live steps also need the typed word): the
   phone sends back the request id *and* the stage it is approving, so an old screen can't approve a
   different step. The gates are checked **again** at approval time.
3. Every request, approval, rejection, expiry and demotion is written to the hash-chained audit log
   and sent as a phone alert.

## Automatic demotion

Checked every engine cycle. A breach drops the strategy at once and cancels any open request:

| Stage | Demoted to | When |
|---|---|---|
| Paper | Shadow | drawdown > 20% |
| Live (small) | Paper | drawdown > 12%, a day losing > 3%, or tracking error > 10% (after 10 days) |
| Live (full) | Live (small) | drawdown > 10%, a day losing > 3%, or tracking error > 10% (after 10 days) |

You can also demote any strategy by hand from the phone at any time.

## P&L attribution

`GET /api/v1/strategies/attribution` splits profit and loss by strategy, symbol and long/short, with
commissions as their own line. It is computed in exact decimals from the stored fills, and the report
says whether every breakdown sums to the total within one cent (`reconciles`).

## Sign-off checklist before `--live`

Tick every line yourself. If any line can't be ticked, stay on paper.

- [ ] At least 4 weeks of Alpaca **paper** trading on the server, with no unexplained stops.
- [ ] At least one strategy has reached **Live (small)** through the gates, approved from your phone.
- [ ] Its tracking error vs the simulator is inside the 5% budget.
- [ ] The research log has real-data `SimRunner` verdicts for every strategy that will trade live.
- [ ] Attribution reconciles (`reconciles: true`) and matches the Alpaca paper statement.
- [ ] `trading-ai config check` passes with your live `.env`; live Alpaca keys are in `.env` (or
      `*_FILE` secrets) on the server only, never in the repository.
- [ ] Hard limits in `.env` (`TRADING_LIMIT_*`) are set to amounts you can afford to lose.
- [ ] The kill switch works from your phone (test it on paper first).
- [ ] Last night's backup restores (`scripts/dr_drill.py`) and phone alerts arrive.
- [ ] The real account pays interest on idle dollars, near the US T-bill rate. The proof counts it;
      without it, treat the proof as not passed.
- [ ] You have decided the tax jurisdiction and per-trade cap (phase 3 owner action 4).
- [ ] You start the server with `--live` yourself. No thread, script or schedule ever does this.
