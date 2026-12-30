# Research log

Every strategy experiment goes here: wins *and* failures. An idea only reaches
paper or live trading if it improves **out-of-sample, net-of-cost** numbers
without loosening risk limits.

How to run a study: `python scripts/research.py --symbols ... --start ... --trials N`
(walk-forward per symbol, pooled OOS Sharpe with bootstrap CI, PSR, deflated Sharpe).
Count `--trials` honestly: every configuration ever tried for this strategy family.

Scoreboard columns: OOS Sharpe [95% CI] · PSR · DSR (trials) · max DD · profit factor ·
cost bps · return vs buy-and-hold / SPY · paper-vs-backtest tracking error.

---

## 2026-12-20 · R2-01 · Harness smoke test (synthetic data, NOT evidence)

- Change: vol-target sizing (15% annual, confidence floor 0.5, 1x gross cap),
  new 12-1 time-series momentum source (weight 0.12), research harness.
- Data: `SyntheticProvider` (regime-switching GBM), symbols AAA/BBB/CCC,
  2016–2024, 3 walk-forward windows each, costs 5 bps commission + 2 bps slippage + 1 bp half-spread.
- Result: OOS Sharpe 0.67 [−0.36, 1.81], PSR 0.92, DSR 0.77 (trials=2),
  78% of windows profitable, 56% beat buy-and-hold.
- Verdict: harness works end to end. Synthetic prices have no real edge to find, so
  these numbers prove nothing about live profitability. **Next: rerun on real data
  (Yahoo/Alpaca) for SPY, QQQ, AAPL, MSFT, GLD, TLT, BTC-USD with trials counted.**
- Sandbox note: the cloud build environment cannot reach Yahoo Finance; real-data
  runs must happen on the deployment box or once the Alpaca data provider lands.

## 2026-12-20 · R3-01 · ML champion pipeline smoke test (synthetic, NOT evidence)

- Change: portable (non-pickle) XGBoost save, hashed model registry with champion
  pointer and promotion gate, `SignalGenerator.set_ensemble` hot swap,
  `scripts/train_model.py` (train on first 70%, score on unseen 30% vs no-ML baseline).
- Run: AAA synthetic, 2016→2026, atr_relative labels, purged CV, vol-target sizing.
- Result: purged CV accuracy 0.41 (3-class). OOS with ML: −11.1%, Sharpe −0.84;
  without ML: +1.1%, Sharpe −0.37; hold −45.3%.
- Verdict: the gate correctly **refused to promote** a model that loses to the
  no-ML baseline. ML stays out of live trading until a real-data run beats the baseline.

## 2026-12-20 · R4-00 · Infrastructure: Alpaca market data

- `TRADING_AI_DATA_PROVIDER=alpaca` serves stock bars (IEX free / SIP paid) and crypto bars
  (`BTC-USD` → `BTC/USD`) from Alpaca, so live signals use the same data the broker trades on.
- No performance claim. Enables the first real-data research run from the deployment box:
  `TRADING_AI_DATA_PROVIDER=alpaca python scripts/research.py --symbols SPY,QQQ,AAPL,MSFT,GLD,TLT,BTC-USD --start 2016-01-01`.

## 2026-12-20 · R5-01 · First strategy tournament (synthetic, NOT evidence)

- Change: `StrategySignalAdapter` (any strategy through the same costed backtest),
  `tsmom` strategy kind, walk-forward parameter selection (`backtesting/optimize.py`),
  `scripts/strategy_tournament.py`.
- Run: 4 synthetic symbols, 2012–2024, 3 OOS windows each, vol-target sizing, DSR trials=4.

| strategy | OOS Sharpe [95% CI] | PSR | DSR | worst DD | vs hold | trades |
|---|---|---|---|---|---|---|
| ma_cross_20_50 | 0.77 [−0.01, 1.52] | 0.98 | 0.43 | 14.9% | +14.0% | 60 |
| tsmom_12_1 | 0.00 [−0.76, 0.93] | 0.50 | 0.08 | 39.2% | +8.1% | 26 |
| composite | −0.23 [−1.08, 0.46] | 0.28 | 0.02 | 21.4% | +6.9% | 447 |
| rsi_reversion | −0.85 [−1.63, −0.03] | 0.02 | 0.00 | 23.5% | +5.4% | 96 |

- Reading: on regime-switching synthetic prices the simple MA cross beats the composite,
  which trades ~7× more often (447 trades) and pays for it in costs. Hypothesis for the
  next round: the composite over-trades — test a higher `min_composite_score` and a
  minimum holding period via `walk_forward_optimize`, then confirm on real data.
- None of these numbers justify a live change; the composite stays as is until a
  real-data tournament says otherwise.

## 2026-12-20 · R6-00 · Anti-churn and exit tooling (no performance claim yet)

- Change: `GeneratorConfig.flip_cooldown_bars` (suppress opposite-direction signals for N bars;
  same logic live and in backtests), backtester `trailing_stop_pct` (mirrors engine/exits.py)
  and `max_holding_bars` time stop, `scripts/fit_composite.py` (walk-forward fit of
  threshold × cooldown vs the live baseline).
- Study status: the synthetic walk-forward fit (6 configs × 3 folds × 2 symbols) was cut off
  by a sandbox restart before finishing; it should be run on real data on the deployment box:
  `TRADING_AI_DATA_PROVIDER=alpaca python scripts/fit_composite.py --symbols SPY,QQQ,AAPL,MSFT,GLD`.
- Defaults unchanged (cooldown 0, no trailing/time stop), so live behaviour is identical.

## R6-01 — Live engine replayed through the sim core (WS2), 2026-12-20

**Setup.** New `trading_ai.sim`: the production `DecisionEngine` (decide → gate → breaker →
submit → protective exits) driven bar by bar against `SimBroker` through `run_cycle`, the
body of the live loop. Parity test: the sim and the paper loop send identical orders on one
synthetic tape, and every entry is the order `decide()` sized. Synthetic GBM, 700 daily bars,
260 warm-up, 5 bps commission + 2 bps slippage, default generator.

| seed | live engine (sim): orders / return | legacy Backtester: trades / return | buy & hold |
|---|---|---|---|
| 7  | 13 / +1.24% | 43 / −0.77% | +33.7% |
| 11 | 12 / +1.54% | 51 / +1.88% | +14.2% |
| 23 | 14 / −1.26% | 47 / −1.02% | −19.8% |

**Read.** Synthetic, so not evidence of edge. What it does show:
- The legacy backtester trades 3–4x more than the live engine would. It doesn't model the
  engine's 3-bar cooldown, the risk manager's 55% confidence floor, the $50k position gate or
  pyramiding. Tournament numbers from it (R5) describe a different system from what trades.
  From now on, strategy research that claims live relevance should run through `SimRunner`.
- `fill_timing="next_open"` equals `"close"` here only because synthetic opens equal the prior
  close. Use real data to measure the gap cost.

**Live-engine issues found by replay (sent to the conductor; hot file):**
1. `_signal_count_today` never resets, so after 5 entries per symbol the engine stops entering
   that symbol until restart.
2. The cooldown reads the wall clock. The sim works around it with `EngineClockShim`; an
   injected clock would remove the shim.
3. In `on_bar`, one `try` covers submit, `set_levels` and the event publish. If anything after
   submit raises, a filled position has no stop and no cooldown stamp.
4. The engine adds to a position on every same-direction signal, up to the $50k gate
   (pyramiding). Intended or not, it should be a decision.

## R7-01 — First tournament through the live engine (sim core), 2026-12-20

`scripts/sim_tournament.py`: each contender trades through `TradingService.run_cycle` →
`DecisionEngine`, with the live risk manager, gate, cooldown, daily cap, exits and costs
(5 bps commission + 2 bps slippage, next-open fills). The composite threshold is picked
in-sample (2018-01 → 2020-06) and every contender is scored out-of-sample (2020-07 → 2022-12).
4 synthetic symbols (SPY, QQQ, GLD, TLT names, synthetic provider), DSR charged for 7 trials.

| strategy (OOS) | return | Sharpe | DSR | max DD | orders |
|---|---|---|---|---|---|
| ma_cross_20_50 | +1.5% | 1.19 | 0.83 | −0.4% | 7 |
| tsmom_12_1 | +2.9% | 0.61 | 0.44 | −3.2% | 20 |
| composite 0.15 (live setting) | +1.4% | 0.50 | 0.38 | −1.0% | 33 |
| composite 0.10 (in-sample pick) | +1.1% | 0.37 | 0.30 | −1.4% | 38 |
| rsi_reversion | 0.0% | — | — | 0% | 0 |
| equal-weight buy & hold | +42.4% | | | | |

**Read.** Synthetic, so not evidence. Even so:
- The in-sample threshold pick (0.10) did worse out-of-sample than the live 0.15. In-sample
  Sharpe across thresholds ranged −0.68 to +0.48 with no pattern. There is no case for moving
  the live threshold, so it stays.
- No contender's DSR clears 0.95. The simple MA cross matches or beats the composite again (as in R5).
- Every strategy captures a tiny fraction of the market's move. The live engine is mostly
  flat or small: 5% notional per trade, 55% confidence floor, 3-bar cooldown, no pyramiding.
  Returns are bounded by risk appetite more than by signal quality. That is Alfie's call (the
  5% cap) and needs real-data evidence first.
- rsi_reversion never clears the risk manager's 55% confidence floor (its conviction is lower),
  so it can't trade live at all as configured.
- Bug found and fixed: `SimRunner` trimmed the whole tape to `max_history` bars, so long replays
  ran on only the last 400 bars. A regression test now covers it.

**Next.** Run this on real data (alpaca/yfinance on the deployment box). Calibrate strategy
conviction so baselines can clear the confidence floor. Walk-forward the PR 48 portfolio defaults.

## R7-02 — Per-trade cap 5% vs 10% vs 20% through the live engine, 2026-12-20

Same setup as R7-01 (synthetic, 4 symbols, OOS 2020-07 → 2022-12, next-open fills, 5+2 bps),
composite at the live 0.15. Only `RiskParameters.max_position_size_pct` changes; the hard
pre-trade limits ($25k/order, $50k/position) and the 10% drawdown breaker stay.

| strategy | 5%: return / max DD | 10%: return / max DD | 20%: return / max DD | Sharpe (all caps) |
|---|---|---|---|---|
| ma_cross_20_50 | +1.5% / −0.4% | +3.1% / −0.8% | +6.3% / −1.7% | 1.19 |
| tsmom_12_1 | +2.9% / −3.2% | +5.7% / −6.1% | +11.4% / −11.4% | 0.61–0.63 |
| composite 0.15 | +1.4% / −1.0% | +2.7% / −2.0% | +5.4% / −4.0% | 0.49–0.50 |
| buy & hold | +42.4% | | | |

**Read.** Return and drawdown scale almost linearly with the cap, and Sharpe doesn't move.
A bigger cap buys more of the same edge at proportionally more risk; it does not make a
strategy better. At 20%, TSMOM's drawdown tripped the 10% circuit breaker in one run, so
20% collides with the existing safety limits. The cap is the owner's decision; the
evidence says to settle it on real-data Sharpe first (synthetic numbers are not evidence),
because if the edge is ~0 a larger cap only scales the losses.

## R8-00 — The legacy Backtester now delegates to the live engine, 2026-12-20

`BacktestConfig.engine` defaults to `"live"`: `Backtester.run` (and everything built on it,
including `walk_forward`, `run_research`, `walk_forward_optimize`, `train_model.py`, the
`backtest` CLI and the demo) replays the bars through `trading_ai.sim` (`TradingService.run_cycle`
→ `DecisionEngine`). It keeps the same `PerformanceReport`, with round-trip trades rebuilt from
the fills. `engine="legacy"` keeps the old simplified simulator for its accounting tests and for
comparisons. Results logged before R7 came from the legacy simulator and should be re-run before
anyone relies on them. Example (synthetic, seed 7, 240 bars scored): legacy made 23 trades,
live made 6.
Known differences: with next-open fills the last bar can't trade, and the live engine's own
limits apply (55% confidence floor, $25k/order and $50k/position, cooldown). The legacy-only
settings `sizing_mode="vol_target"`, `trailing_stop_pct` and `max_holding_bars` have no effect
on the live engine until they exist in the engine itself.

## R8-01 — Champion/challenger in shadow + PSI drift (Track E item 4), 2026-12-20

New `trading_ai.mlops`. `ShadowRecorder.observe(symbol, df, champion_signal)` logs on every live
bar the champion's signal and each challenger's signal to `shadow_signals`; nothing is ordered,
and failures are swallowed so shadow work can't disturb trading. The nightly job now also runs
`compare()`. It scores each strategy's shadow book over 30 days (hold 5 bars or until reversed,
7 bps per position change), measures PSI drift of each strategy's confidence against the 90
days before, and recommends "review" when a challenger beats the champion by ≥0.5 Sharpe over
≥20 bars or the champion's confidence drifts (PSI ≥ 0.25). The result goes to `research_runs`
(kind `shadow`, same schema) and to ntfy. Demotion stays with the promotion gates and the owner.
It needs the conductor to wire `observe` into the live loop; until then it records nothing.

## X1-01 — Exits and short selling on real prices, 2026-12-21

**Setup.** Live composite (0.15) through `SimRunner`, AAPL/MSFT/IBM/GOOG daily, next-open fills,
5+2 bps. 54 variants (19 exit rules, 14 short rules, 21 combinations with shorts off), all
compared on 2001-03..2008-12 only. Two candidates were fixed before the holdout was opened.
Reproduce: `python scripts/exit_study.py --csv prices.csv`.

| tuning years, 2001-2008 | return | Sharpe | max DD | trades |
|---|---|---|---|---|
| before | +6.5% | 0.31 | −5.8% | 115 |
| **no new shorts** | +8.1% | 0.63 | −3.1% | 96 |
| no new shorts + 10% trailing stop, no profit target | +14.1% | 0.82 | −4.0% | 47 |

| holdout, 2009-2013 | return | Sharpe | max DD | trades | verdict |
|---|---|---|---|---|---|
| before | +3.3% | 0.64 | −1.86% | 64 | |
| **no new shorts** | +4.1% | 0.82 | −1.86% | 62 | passes, adopted |
| no new shorts + 10% trailing stop, no profit target | +5.9% | 0.81 | −2.23% | 28 | fails (deeper DD) |

**Decision.** `EngineConfig.allow_short` and `run --allow-short/--no-short` now default to off.
A sell signal still closes an open long. Exits are unchanged.

**How strong is this?** Moderate at best.
- The holdout had only 2 shorts, so it barely tests the change. Bootstrap 95% interval for the
  Sharpe gain is −0.02 to +0.52. Most of the case is the 19 shorts of 2001-2008, which lost
  $4,349 in a window with two bear markets.
- S&P 500 and Nasdaq index bars (2000-2018, `arch` package, never used for tuning) disagree:
  there 35 shorts made $1,899 and dropping them cut the Sharpe from 0.09 to 0.02. Shorting may
  work on indices and not on single stocks; revisit with a wider universe.

**Re-check on main after the loss-limit fix (PR 82).** Same TUNE and HOLDOUT figures. HOLDOUT2
(S&P 500, Nasdaq, MSFT, 2013-2017): Sharpe 0.16 → 0.21, max DD −1.1% both, but the window has
only 1 short, so it adds almost no evidence.

**Also learned.**
- Requiring price below the 100/200-day average or negative 12-month momentum removes no
  shorts at all: every short that clears the 55% confidence floor already meets them.
- Profit targets cut winners short. Removing them helped in tuning, on the holdout and on the
  index bars (Sharpe 0.21 against 0.09), but with a deeper holdout drawdown. Best open lead.
- A 5-day time stop looks excellent in tuning (Sharpe 0.86) and is noise: 4 and 6 days give
  0.48 and 0.41.

## H7-01 — Buying the strongest S&P 500 stocks (cross-sectional momentum), 2026-12-21

**Setup.** `strategies/xsmom.py`: on the first trading day of each month, rank the index members of
that day by past return, buy the top N, keep each until it falls out of the top 2N. Through the live
engine (`SimRunner`), default risk limits, 5% per trade, long only, next-open fills, 5+2 bps, fresh
$100k per window. Stocks come from the price corpus with point-in-time membership.
Tuning windows only: 2006-02 → 2008-12 and 2020-02 → 2022-12. 18 variants tried.
Reproduce: `python research/experiments/xsmom/study.py tune` (also `signal`, `control NAME`).

| variant (15 stocks, 12-1 month return, 200-day market filter unless stated) | pooled Sharpe | 2006-08 return / max DD | 2020-22 return / max DD |
|---|---:|---|---|
| 100-day filter | -0.10 | -19.1% / -19.2%, stopped 2006-05 | +6.4% / -31.0%, stopped 2020-06 |
| calm half, top 5 | -0.27 | -1.7% / -5.7% | -5.7% / -7.8% |
| calm half, top 5, daily filter | -0.29 | -5.0% / -6.5% | -2.4% / -6.4% |
| top 5 | -0.53 | -12.4% / -12.4%, stopped 2006-07 | -10.0% / -13.6%, stopped 2021-07 |
| top 5, daily filter | -0.55 | -13.1% / -13.1%, stopped 2006-09 | -8.9% / -13.6%, stopped 2021-07 |
| calm half | -0.56 | -13.2% / -19.6%, stopped 2006-07 | -14.9% / -17.2%, stopped 2020-03 |
| wide buffer | -0.64 | -15.9% / -18.8%, stopped 2006-05 | -15.4% / -17.4%, stopped 2020-03 |
| stop 8 ATR | -0.69 | -26.9% / -27.2%, stopped 2006-06 | -12.5% / -17.4%, stopped 2020-02 |
| 9-1 | -0.69 | -16.4% / -21.4%, stopped 2006-05 | -14.8% / -17.7%, stopped 2020-03 |
| 6-1 | -0.70 | -16.9% / -21.3%, stopped 2006-05 | -11.2% / -14.9%, stopped 2020-02 |
| risk-adjusted | -0.82 | -16.7% / -16.7%, stopped 2006-05 | -9.2% / -11.8%, stopped 2020-02 |
| 12-0 | -0.82 | -22.4% / -23.9%, stopped 2006-06 | -10.4% / -14.6%, stopped 2020-02 |
| top 10 | -0.87 | -14.8% / -14.9%, stopped 2006-05 | -11.2% / -11.9%, stopped 2020-03 |
| no market filter | -0.87 | -19.1% / -19.2%, stopped 2006-05 | -15.8% / -17.8%, stopped 2020-03 |
| base 12-1, top 15, market filter | -0.87 | -19.1% / -19.2%, stopped 2006-05 | -15.8% / -17.8%, stopped 2020-03 |
| daily filter | -0.89 | -14.8% / -14.8%, stopped 2006-06 | -8.8% / -10.9%, stopped 2020-02 |
| no buffer | -0.94 | -17.2% / -17.2%, stopped 2006-05 | -16.2% / -18.1%, stopped 2020-03 |
| stop 2 ATR | -1.00 | -18.4% / -18.6%, stopped 2006-06 | -13.4% / -15.3%, stopped 2020-03 |

"Stopped" means the 10% drawdown breaker paused trading in that month; the engine then stays paused
until someone resumes it, so later months say little about the strategy. The drawdown can pass 10%
because the breaker leaves open positions to their stops.

SPY over the same windows: −29.7% (max DD −51.8%) and +23.8% (max DD −33.7%).

**Is it the ranking or the limits?** The ranking. Two checks that the breaker cannot distort:
- *Picks against the average member, next month, no costs, stops or limits (70 months).* Top 10% by
  12-1 return: −0.43% a month (t −1.0). 6-1: −0.17% (t −0.4). Risk-adjusted: −0.60% (t −1.5). Calm
  half only: −0.07% (t −0.2). None is positive.
- *Random picks in the least bad steady setup (calm half, top 5; never stopped).* Pooled Sharpe −0.27
  against a median of +0.24 for 20 random draws from the same stocks. Momentum lost to all 20. It also
  traded more (105 round trips against roughly 80), which explains only a small part at 7 bps a side.

**Verdict: rejected on tuning data.** No variant made money over the two windows together, so there
was no candidate and **HOLDOUT, HOLDOUT2 and the 2023-26 vault were not opened** for this idea.
`xsmom` is not in the strategy registry, so no config can run it.

**Caveats.**
- Both windows contain a crash and a sharp rebound (2008, 2020), the known worst case for momentum,
  and are only six years. This does not show momentum never works; it shows no case for it here.
- Members with no prices (about 7-21%, mostly bought or failed companies) are left out. That normally
  flatters a long-only result, and the result is still negative.
- No tuning data for 2009-2019: 2009-2017 is held out and 2018 is missing.
- A stock that stops trading is sold at its last price.

**Also found.** A strategy that emits `SignalDirection.CLOSE` through `DecisionEngine` opens a new
short when it holds nothing, even with shorts off: `RiskManager.evaluate` treats anything that is not
LONG as a sell order. No strategy emits CLOSE today. `xsmom` exits with a very low conviction SHORT.

## R9-01 — Why most of the cash sits idle, and what investing more does (real prices), 2026-12-21

Live engine through the sim core on main 7c95f22, just before new shorts were turned off by
default, so "live settings" here still shorts. Next-open fills, 5+2 bps, fresh $100k per
window. TUNE = 2001-03 → 2008-12, HOLDOUT = 2009-01 → 2013-02, LATER = 2013-03 → 2022-12.
"4 stocks" = AAPL, MSFT, IBM, GOOG (real daily bars). "24 stocks" adds 20 large US names from
the `skfolio` package, which has closes only: the daily range is estimated, volume is constant
and orders fill one close later than live. Rebuilding the 4 stocks that way gave 0.93–0.97
signal correlation and similar results (TUNE +4.6% against +6.5%, HOLDOUT +3.5% against +3.3%).
Tool: `scripts/idle_cash_study.py`. It computes each stock's signals once and reuses them; its
live-settings run matches `scripts/benchmark.py` closely (TUNE Sharpe 0.30 against 0.31).

**What keeps cash idle (4 stocks, TUNE).** About 5% of the account was invested.
- The 55% confidence floor: 39% of stock-days had a signal that it rejected. The composite's
  usual confidence is 0.2–0.35, and MSFT cleared the floor on 3% of days.
- No signal: 35% of stock-days. Already holding the stock: 22%. The cooldown: 2%.
- The stock list: 4 names at 5% each can never invest more than about 20%.
  `trading-ai run` defaults to two names, so about 10%.
- The 20-position and 80% exposure limits never bound with 4 stocks.

**Within today's limits.**

| setup | TUNE return / Sharpe / max DD | HOLDOUT return / Sharpe / max DD | invested TUNE / HOLDOUT |
|---|---|---|---|
| 4 stocks, live settings | +6.5% / 0.30 / −5.8% | +3.3% / 0.64 / −1.9% | 5% / 4% |
| 4 stocks, no new shorts (main's default now) | +8.0% / 0.63 / −3.1% | +4.1% / 0.82 / −1.9% | 4% / 4% |
| 24 stocks, live settings | −8.9% / −0.29 / −12.9%, breaker | −4.2% / −0.30 / −10.1%, breaker | 6% / 1% |
| **24 stocks, no new shorts (picked on TUNE)** | +21.0% / 0.67 / −4.9% | +8.9% / 0.55 / −6.5% | 21% / 24% |

**Verdict: rejected.** HOLDOUT Sharpe is lower and the drawdown deeper than either 4-stock row. LATER
(20 close-only names, no new shorts): +14.1%, Sharpe 0.32, max DD −8.0%. The candidate earned
more because it held more stock: against an equal-weight basket of the same names its alpha was
+0.4%/yr on HOLDOUT (t = 0.2) and −1.0%/yr on LATER (t = −0.8), so no stock-picking edge shows.

- A wider list is unsafe while shorting is on. With live settings it hit the 10% drawdown breaker
  in all three windows, and the engine then stays paused until someone resumes it.
- Portfolio vol targeting (12%, 6%, 4%) added nothing once shorts were off (Sharpe 0.68 against
  0.67 at 6%).
- Adding to open positions tripped the breaker on both lists.

**Loosening a limit (evidence for the owner; nothing changed).** No new shorts in all rows.

| change | TUNE, 24 stocks | HOLDOUT, 24 stocks | LATER, 20 stocks |
|---|---|---|---|
| none | +21.0% / −4.9% | +8.9% / −6.5% | +14.1% / −8.0% |
| 10% per trade | +39.4% / −9.5% | +1.4% / −10.0%, breaker | −1.1% / −10.1%, breaker |
| confidence floor 0.45 | +28.8% / −7.6% | +7.7% / −6.8% | +28.0% / −10.2%, breaker |
| confidence floor 0.20 | −5.8% / −9.9%, breaker | +19.1% / −9.1% | not run |

On 4 stocks with shorts on, 10% per trade turned +6.5% into −10.5% on TUNE and tripped the breaker.

**Idle cash in T-bills (arithmetic on the replay, not an engine feature).** Idle cash less a 5%
buffer earns the 3-month T-bill yield minus a 0.15% fund fee. 4 stocks, live settings: TUNE +6.5%
→ +26.7%, max DD −5.8% → −3.0%; HOLDOUT unchanged at +3.3%, because yields were about 0.1%. On
TUNE the engine alone made less than T-bills did. A fund position that size breaks the 5%
per-trade cap and the $50k position cap, so it needs the owner's approval.

**Caveats.** The stock names are survivors chosen with hindsight, which flatters every long-only
row. The original four were a lucky draw: of 40 random 4-stock lists from the 24, only 12% matched
main's TUNE Sharpe and the median was 0.00. Tried on TUNE: 20 settings on two stock lists, plus
those 40 lists. HOLDOUT was repeated once, unchanged, after the loss-limit fix landed.

## R9-02 — Pyramiding, entry threshold, source weights, regime weighting on real prices, 2026-12-21

Real daily prices (AAPL, MSFT, IBM, GOOG; bokeh_sampledata) through the live engine
(`python -m trading_ai.research.engine_study`), composite at the live settings, next-open fills,
5+2 bps. TUNE 2001-03 → 2008-12 only; one logged HOLDOUT check for the final candidate.

TUNE results (live composite: Sharpe 0.31, CAGR +0.81%, max DD −5.8%, 115 trades):

| question | variants (TUNE Sharpe / max DD) | verdict |
|---|---|---|
| pyramiding | off 0.31 / −5.8%; on −0.55 / −10.1% | **keep off** (settles Track E 5) |
| entry threshold | 0.10: 0.40, 0.15: 0.31, 0.20: 0.27, 0.25: 0.34, 0.35: 0.43 | no consistent pattern; keep 0.15 |
| source weights | equal 0.44 / −3.6%; drop tsmom 0.43; drop trend 0.41; drop volume 0.40; drop stat_edge 0.33; drop price_action 0.32; drop momentum 0.26; trend+tsmom heavy 0.24; adaptive off 0.19 | equal best; momentum and the adaptive weighting carry weight |
| regime weighting | trend-follow in trends 0.32; reversed control 0.42 | the hypothesis fails (the control beats it) → noise; option stays off |

Equal weights also won in each half of TUNE (2001–04: −0.27 vs −0.49; 2005–08: 0.71 vs 0.68,
with shallower drawdowns), so it became the final candidate. **HOLDOUT (benchmark.py, vs main
@519b4fe): Sharpe 0.82 → 0.65, max DD −1.9% → −1.9%, HOLDOUT2 0.21 → −0.19. Rejected.** The
TUNE gain didn't survive the unseen years, so the hand-set weights stay.

Lessons: with 4 stocks the spread between variants (~0.1–0.15 Sharpe) is the size of the noise,
and 16 trials on TUNE buys a winner by chance. Also, `engine_study` builds a composite-only
engine, while `benchmark.py` builds what `trading-ai run` builds (main's TUNE Sharpe is 0.63
after the no-new-shorts change). Future studies should use the benchmark's engine builder so
TUNE numbers line up with the scoreboard.

## R9-02 — Paper T-bill sweep and the per-trade cap, 2026-12-22

Four bench stocks, live engine, no new shorts, 5+2 bps. T-bill prices are built from the
3-month yield less a 0.15% fee (no real fund history for these years).

| | TUNE 2001-2008: return / max DD | HOLDOUT 2009-2013: return / Sharpe / max DD |
|---|---|---|
| sweep off | +8.0% / −3.1% | +4.1% / 0.82 / −1.9% |
| sweep on | +28.4% / −2.4% | +4.0% / 0.81 / −1.9% |

The sweep is worth roughly the T-bill yield on the idle cash: large in 2001-2008, slightly
negative (spread costs) when yields were near zero. Its Sharpe on TUNE (2.03) is not a sign of
skill, because Sharpe here is not measured over T-bills. It is off by default.

**Per-trade cap.** TUNE, 4 stocks: 5% +8.0% / −3.1%, 6% +9.6% / −3.8%, 7.5% +12.1% / −4.7%,
10% +16.4% / −6.2%, Sharpe 0.63 throughout. On 24 stocks 10% reached −9.5%, next to the 10%
breaker; 7.5% reached −7.2%. Picked 7.5% on TUNE. `scripts/benchmark.py`: HOLDOUT Sharpe
0.82 → 0.82, CAGR +0.97% → +1.45%, max DD −1.9% → −2.8%; HOLDOUT2 0.21 → 0.21, −1.1% → −1.6%.
A bigger cap is scale, not edge. **The default is still 5%**: the appliance spec (4.1) requires
the loss-at-stop, heat and liquidity floors first.

## R9-03 — Is trend (tsmom 12-1) really better than the composite? 2026-12-21

**Question.** PR 78 showed the shadow trend strategy at +25.6% (Sharpe 0.62) against +8.3%
(0.28) for the live composite, 2001-2013. Is that skill, or just more time in a rising market?

**Rules, fixed before any `wide20` run and before any blend was scored past 2008.** (Composite and
trend over 2001-2013 were already known from PR 78, and `ohlcv4` tune had been read.) Windows:
`tune` to 2008, `holdout` 2009 to Feb 2013, `later` Mar 2013 to 2022, read once. Candidates: trend
alone, `vote` (both strategies tradable in `StrategyRouter`), `gated` (composite only in the
trend's direction), `half_half` (two half-size accounts), `long_200d` (long above the 200-day
average, trend's exits), `vote_long` (`vote` that never opens a short; added after the exits
thread's no-shorts result, before the composite was scored on `wide20`). The pick is the one with the best Sharpe averaged over both price sets on
`tune`. It is worth switching to only if, on `later`, (a) its Sharpe beats the composite's in at
least 95% of paired block-bootstrap resamples, and (b) it also beats `always_long`, a control with
trend's stops and sizing and no signal. (b) separates a trend edge from simply owning shares. The
swarm's merge rule also applies: holdout Sharpe no lower and drawdown no deeper than main.

**Pick, recorded before `holdout` and `later` were run:** `vote_long`, mean tune Sharpe 0.81
(ohlcv4 0.75, wide20 0.87). Next: trend 0.77, `long_200d` 0.71, `half_half` 0.70, `vote` 0.67,
`gated` 0.26. The live composite scores 0.31 on both.

### R9-03 result

Figures below are on the engine after X1-01 (no new shorts) and the loss-limit fix, with trading
resumed 30 days after a safety stop (`--resume-days 30`; without that, a stopped account sat idle
for years). `composite (live)` is today's live setup, `always long` is trend's stops and size with
no signal. Sharpe / max drawdown:

| window | composite (live) | trend | 200-day | pick: `vote_long` | always long |
|---|---|---|---|---|---|
| 4 stocks, 2001-08 (tune) | 0.63 / −3.1% | 0.52 / −8.6% | 0.45 / −7.3% | 0.75 / −6.5% | 0.35 / −14.6% |
| 4 stocks, 2009-13 | 0.82 / −1.9% | 0.82 / −3.5% | 1.17 / −3.1% | 0.63 / −3.5% | 1.24 / −4.1% |
| 20 stocks, 1991-2008 (tune) | 0.70 / −2.4% | 1.03 / −4.3% | 0.92 / −8.0% | 0.93 / −4.4% | 0.87 / −10.3% |
| 20 stocks, 2009-13 | 0.55 / −1.1% | 0.71 / −3.4% | 0.84 / −3.1% | 0.61 / −3.4% | 0.81 / −6.2% |
| 20 stocks, 2013-22 (later) | 0.50 / −1.6% | 0.90 / −5.8% | 1.24 / −4.4% | 0.88 / −5.6% | 1.00 / −7.6% |
| S&P 500 + Nasdaq, 2013-18 | −0.14 / −1.2% | 0.57 / −1.7% | 0.51 / −2.2% | 0.69 / −1.6% | 0.72 / −2.3% |

**Verdict: do not switch.** `vote_long` failed the holdout rule (0.63 / −3.5% against live 0.82 /
−1.9% on the 4 stocks) and the pre-declared test on `later`: it beat live in 91% of resamples (bar:
95%) and beat `always_long` in only 23%. Trend's lead over the composite is mostly more time in the
market (about 3x the money invested, deeper falls); its alpha against holding the stocks is near
zero in every window (t between −2 and 2), and on the original 4 stocks it no longer leads once
shorts are off. On the 20-stock list it does beat live on most stocks (19, 17 and 18 of 20) and
at 4x costs still did about as well as `always_long` (0.82 against 0.77, run before X1-01).

**One lead for later, not evidence yet.** The 200-day filter on 20 stocks in 2013-22 beat both
live (100% of resamples) and `always_long` (99%). It was not the pick, it is one of six candidates,
and it lost to `always_long` on the other lists, so it runs in shadow only.

**Limits of the data.** `wide20` has estimated highs and lows, flat volume, and only companies that
survived to 2022. The composite runs without ML or news sentiment, as in the benchmark. Reproduce
with `scripts/trend_study.py` (see its docstring).

## R9-03 — 7.5% per-trade cap re-run on the hard risk floors, 2026-12-22

On main 378fccc (PR 109), `scripts/benchmark.py`, default cap 5% → 7.5%:

| window | Sharpe | CAGR | max DD |
|---|---|---|---|
| TUNE | 0.63 → 0.63 | +1.00% → +1.49% | −3.1% → −4.7% |
| HOLDOUT | 0.82 → 0.82 | +0.97% → +1.45% | −1.9% → −2.8% |
| HOLDOUT2 | 0.21 → 0.21 | +0.19% → +0.29% | −1.1% → −1.6% |

The floors do not change the figures: none of them binds on the four bench stocks. A bigger
cap is scale, not edge. On 24 stocks (TUNE) 7.5% reaches −7.2% against −4.9% at 5%.

## R9-04 — All-weather ETF trend mix (spec 4.3), 2026-12-22

- Change: new strategy kind `all_weather` (long while the trend is up, CLOSE when it turns,
  never short), arena candidate `config/candidates/all_weather.yaml`, study
  `scripts/all_weather_study.py`. Not in `config/strategies.yaml`, so nothing live changes.
- Data: tuning years only, 2006-03..2008-12 and 2020-02..2022-12; SPY, EFA, EEM, IEF, TLT,
  GLD, DBC (list fixed before any run). Live costs, next-open fills. No holdout or vault run.
- Trials: 38 in suite `allweather` (18 variants, 4 of them the no-signal control, plus the
  champion, on 2 windows) and 16 arena window scores.
- "With sweep" adds T-bill interest on idle cash by arithmetic (5% kept back, 0.15% fee).

CAGR / Sharpe over T-bills / max drawdown, with sweep:

| | 2006-2008 | 2020-2022 |
|---|---|---|
| champion, 7.5% cap (shipped) | +5.40% / 0.75 / -1.8% | +1.75% / 0.71 / -1.1% |
| all-weather sma200, 7.5% cap | +4.85% / 0.35 / -4.6% | +1.40% / 0.32 / -3.2% |
| all-weather sma200, 10% cap | +5.10% / 0.38 / -5.2% | +2.73% / 0.61 / -4.0% |
| always long, 10% cap (control) | +3.44% / -0.01 / -11.5% | -1.01% / -0.40 / -8.8% |
| T-bills | +3.66% / 0 / 0% | +0.65% / 0 / 0% |
| SPY (no sweep) | -12.18% / -0.48 / -51.8% | +7.97% / 0.40 / -33.7% |
| 60/40 SPY/IEF (no sweep) | -4.42% / -0.49 / -30.9% | +3.37% / 0.25 / -21.3% |

- Arena (shipped cap, no sweep, raw Sharpe; ETF10 has no DBC): ETF windows 0.68 and -0.02
  against the champion's 0.18 and 0.79. Crisis suite -0.18 against 0.49, mostly from 2022
  (-1.74) and a 2001-02 window where none of these ETFs trade. Verdict: does not pass.
- The trend filter itself helps: it beat the no-signal control in both windows at every cap,
  with about half the drawdown or less at 10%.
- It invests 19-34%. The control tops out near 60% even at a 20% cap, consistent with the
  6% heat ceiling and the 10% stop assumed when the engine passes no stops (not tested).
- **Verdict: keep as a candidate, do not promote, do not spend a holdout run.** It does not
  beat the champion on risk-adjusted return, and 2022 (stocks and bonds falling together)
  is its worst case.

## A-01 — Pause after repeated stop-losses (idea from Freqtrade's protections), 2026-12-22

- Question: do entries made right after a cluster of stop-outs (any symbol) do worse than other
  entries? Champion replays on TUNE windows only; no engine change, no holdout run.
- Method: recorded the time of each stop-loss exit, then split the closed trades by whether the
  entry followed N or more stop-outs in the previous L bars (4 settings tried: 2/10, 3/10, 3/20,
  4/20). A real pause would also change later trades, which this does not model.

Mean profit per trade in dollars on a $100k account, entries the rule would block (count):

| Window | 2 in 10 | 3 in 10 | 3 in 20 | 4 in 20 | All other trades |
|---|---|---|---|---|---|
| tech4 2001-2008 | -369 (2) | none | none | none | about +130 |
| ETF10 2006-2008 | +27 (8) | -4 (4) | -79 (9) | -119 (6) | about +12 to +28 |
| ETF10 2020-2022 | +74 (12) | +85 (5) | +226 (6) | +85 (5) | about +75 to +92 |

- **Verdict: not built.** Blocked entries were worse in 2006-2008 and the same or better in
  2020-2022, on very few trades. The daily loss, weekly loss and drawdown limits already stop
  buying after large losses.

## R9-05 — Which parts of the composite predict anything? Price action loses its vote, 2026-12-23

**Setup.** 50,000 stock-days from the arena's tuning suites (tech-4 2001-08; 10 ETFs and 20
point-in-time S&P stocks, 2006-08 and 2020-22). Rank correlation of each source's score with the
next 5, 10, 20 and 60 days' return, each symbol's average return removed.

- Nothing predicts much. Mean correlations are within ±0.03.
- The final confidence number does worse than the raw composite it is built from (about zero),
  so raising or calibrating it to the 55% floor has nothing to work with.
- Price action is the one consistent source, in the wrong direction: negative at 5 days in all
  five windows (mean −0.024).

**Candidates, fixed before running.** Price action weight 0; confidence without the agreement
shrink; both. Arena suites, mean Sharpe (today → price action 0): tech-4 0.63 → 0.64, etf
0.28 → 0.31, crisis 0.49 → 0.56. Mixed window by window (etf 2006-08 0.18 → 0.06). Dropping the
agreement shrink did not help (etf 0.27, crisis 0.39).

**One holdout run (price action 0).** HOLDOUT Sharpe 0.82 → 0.85, max DD −2.8% → −2.8%;
HOLDOUT2 0.21 → 0.31, −1.6% → −1.6%; same number of trades. (The script printed FAIL on HOLDOUT
because the drawdowns differ in the ninth decimal.)

**Read.** A small clean-up, not an edge: the gain is smaller than the 0.10-0.15 Sharpe that counts
as noise on four stocks (R9-02). The case for it is that a source that points the wrong way on
every tuning window should not vote.

## R9-06 — A slow trend rule on UK-listed funds, in pounds: how much is luck, 2026-12-23

**Fixed before any result.** IGUS, IGWD, IGLT, GBSP, IUKP (Yahoo, to 2022 only). Hold each while
its month-end close is above the 10-month average, else Bank Rate; 10 bps per trade; 10% per fund
(today's ceiling for these tickers) and 20% for comparison. One run over 2011-13 and 2013-17
(holdout years, logged), 2018-19 and 2020-22. Module `trading_ai.research.uk_trend`, study
`scripts/uk_trend_study.py`.

At 10% each, yearly return (cash) / worst fall:

| | 2011-13 | 2013-17 | 2018-19 | 2020-22 | 2011-22 |
|---|---|---|---|---|---|
| trend rule | 1.5% (0.5) / -3.9% | 2.7% (0.4) / -4.6% | 1.6% (0.7) / -2.9% | 1.2% (0.6) / -5.3% | 2.0% (0.5) / -5.3% |
| same funds, always held | 3.1% / -5.8% | 3.3% / -4.9% | 3.2% / -5.0% | 0.2% / -13.4% | 2.6% / -13.4% |
| always held, at the rule's size | 1.9% / -3.2% | 2.5% / -3.3% | 2.4% / -3.4% | 0.4% / -7.1% | 1.9% / -8.4% |

**Against random timing** (each fund's in/out history slid to a random month, 2,000 draws), the
rule's Sharpe over cash beats 39%, 41%, 20% and 66% of draws in the four periods and 75% over
2011-22. So its timing is not distinguishable from luck. What it earned over cash mostly comes
from holding the funds at all. What it did do is cut the deepest fall (2011-22: -5% against -8%
at the same average size).

**Against cash today (4%).** The rule's past returns (1-3%) were earned while cash paid about
0.5%. The margin over cash was 1.5 points a year at 10% each; nothing says it carries to 4%.

## A-02 — Published timing rules, and order costs and timing, 2026-12-23

Full tables and method: research/real_records/README.md. 41 timing-rule variants on 2006-08 and
2020-22 SPY; one candidate (turn of month, last 4 + first 2 days) failed its single holdout run
(2009-13 +4.9% a year against SPY +14.5%; 2013-17 +2.9% against +14.3%). Dropping commission adds
about 0.2% a year; limit orders add nothing measurable. **Verdict: nothing to change in the engine.**

## A-03 — Dip buying at the close, and waiting for Resume, 2026-12-23

Tables in research/real_records/README.md. IBS dip buying decided at 15:45 did far better than a day
later on 2019-22; its holdout run (best case, filled at the signal close) beat cash but not buy and
hold, so it failed. Auto-resume after a breaker trip helped one replay, hurt the other and deepened
both worst drops (2 trips in 18 replays). **Verdict: change nothing.**

## A-04 — Trying to break the dip-buying rule, 2026-12-23

IBS unchanged on 12 fixed cells (US 1993-2004, FTSE, DAX, Nikkei, to 2022), in pounds against Bank
Rate with a random-timing test. 3 of 12 worked; 8 were needed. **Verdict: dropped.** Table and the
UK question in research/real_records/README.md.

## R9-07 — Simpler composite scores, and source weights rebuilt from the bars, 2026-12-24

**Round 1, fixed before running.** Source weights held fixed (adaptive weighting off), alone and
with momentum, volume, stat_edge or tsmom removed, and trend + tsmom only, on the old close-only
stop replay. Nine arena
tuning periods, mean Sharpe (today 0.46): fixed 0.39, no momentum 0.34, no volume 0.43, no stat_edge
0.31, no tsmom 0.31, trend + tsmom 0.20. **None kept.**

**Flaw found.** The per-source hit-rates lived in memory, so a restarted engine weighed sources
neutrally until it had seen weeks of new bars. On tech-4 2006-08, a just-restarted engine chose a
different action from a long-running one on 66 of the 384 symbol-days where either wanted to buy.

**Change.** The hit-rates are now rebuilt from the last 140 bars at every decision, so they depend
on the bars alone. A restart, and a cooldown that skips a day, no longer change the answer.

Measured on the replay with stops during the day (L-01):

| mean Sharpe / worst fall | before | after |
|---|---|---|
| tech-4 2001-08 | 0.64 / -4.4% | 0.63 / -4.4% |
| 10 ETFs and 20 stocks, 2006-08 and 2020-22 | -0.17 / -9.8% | -0.14 / -9.8% |
| nine periods together | 0.13 | 0.15 |
| one holdout run, 2009-13 | 0.79 / -2.6% | 0.82 / -2.6% |
| same run, indexes 2013-17 | 0.05 / -2.3% | 0.02 / -2.3% |

This is a reliability fix, not an edge: the differences are all noise.

## L-01 — Live against the replay: stops during the day, 2026-12-24

The live loop sold on stops and targets touched at any minute; every replay sold only at the daily
close. The replay now does what the live loop does (day's low and open, through the engine's own
between-bar check), `run` defaults to daily bars, and live gets the same 400 bars.
`tests/parity/test_live_matches_backtest.py` fails if the two part again.

Sharpe / worst drop, chosen on the tuning suites only (arena tech4, etf, crisis):

| | tech4 | mean of 4 etf | mean of 4 crisis |
|---|---|---|---|
| stops and targets at the close (old replay) | 0.64 / -4.7% | 0.31 | 0.56 |
| stops and targets during the day (old live) | 0.71 / -4.0% | -0.21 | 0.23 |
| stops during the day, targets at the close (now) | 0.64 / -4.4% | -0.17 | 0.30 |

Held out, one run of the last row: HOLDOUT 0.79 / -2.6%, HOLDOUT2 0.05 / -2.3% (the old replay
claimed 0.85 and 0.31). **Verdict: earlier numbers flattered the live engine.** Stops during the day
cost return on these prices but cap a fall the same day; `TRADING_EXIT_CHECK_SECONDS=0` goes back to
close-only stops, live and replay together. One etf window is dominated by the daily-loss breaker
latching on 24 Feb 2020, when stocks gapped through their stops.

Still different: live decides 10 minutes before the close on an unfinished bar; it runs the loss
breaker every minute, the replay once a day; a day touching both levels counts as the stop.

## L-02 — Earlier figures re-run with stops counted during the day, 2026-12-24

Evaluation only. **Supersedes** the engine figures in the same-worst-fall comparison of 2026-12-23
and, for daily and 60-minute bars, research/timeframes (its README has the corrected table).

Today's engine in pounds (hedged) against a hedged S&P fund plus cash with the same worst fall,
1994-2022, percent a year:

| Symbols | | Engine | Worst fall | Fund plus cash | Difference | Sharpe over cash |
|---|---|---|---|---|---|---|
| AAPL, MSFT | old | +4.2 | -3.7% | +3.9 | +0.3 | 0.58 |
| AAPL, MSFT | corrected | +3.9 | -3.3% | +3.8 | +0.1 | 0.44 |
| SPY, QQQ | old | +3.2 | -1.7% | +3.5 | -0.3 | 0.18 |
| SPY, QQQ | corrected | +3.1 | -1.4% | +3.4 | -0.3 | 0.04 |

Cash alone made 3.0%. 1994-2000 alone: the difference moved from -0.7 to -0.9 (AAPL, MSFT) and
stayed at -1.1 (SPY, QQQ). The share fund's Sharpe was 0.45. **Verdict: unchanged and firmer.**
The engine adds nothing over holding a little of a share fund with the rest in cash.

Engine rows before 2026-12-24 elsewhere in this log used close-only stops and were not re-run.


## R9-08 — New information for the buy signal: breadth, strength between names, volume, 2026-12-24

**Round 2 of simpler scores** (R9-07's seven, on the replay with stops during the day): none beat
today's score without a deeper worst fall.

**Buy gates, fixed before running** (buys only; sells untouched), nine tuning periods: share of
names above their 200-day or 50-day average, the universe itself above its 200-day average, top
half by 126-day or 63-day return, more volume on up days than down days, and 5-day volume at least
its 50-day average. Then four other volume windows (3/50, 10/50, 5/20, 5/100) and six gates that
skip the same share of days at random. 17 variants.

**Correction, same night.** The first version of the test script let one period's gate leak into the
next, so the nine-period figures first written here were wrong. The volume runs were redone cleanly:

| mean Sharpe over the nine periods | |
|---|---|
| no gate | 0.15 |
| volume 5/50 | 0.15, worst fall no deeper in any period |
| other volume windows | -0.02 to 0.23, most with a deeper fall somewhere |
| random skipping, six draws | about -0.04 to 0.33 |

**Read.** No gain over all periods and well inside random skipping. On tech-4 2001-08 all five volume
windows (0.79 to 1.02) beat all six random draws (0.59 to 0.83), against 0.63 with no gate. On
UK, German and Japanese prices the conductor found it better in 9 of 13 but barely apart from random
blocking (7 of 20 random gates passed every mark). **Verdict: not the default.** Kept as
`volume_confirm`, off.
The breadth, strength and up/down-volume gates are being redone; their first figures are void.

## U-01 — Which markets to trade by default, 2026-12-24

Question: does a spread-out list serve the engine better than AAPL, MSFT, which were picked with
hindsight? Script: `research/experiments/universe/study.py`. Tuning years only (2006-03..2008-12 and
2020-02..2022-12), live engine replay, costs as in the bench. Neither 2009-17 nor 2023-26 was traded.

Lists were fixed before the first run. 8 variants: the 6 below plus a 4-fund list with the
largest ETF position at 15% and 30%. Averages of the two periods; "over Bank Rate" is in pounds,
sterling-hedged, with idle cash earning Bank Rate.

| List | Sharpe | Deepest fall | Over Bank Rate, points a year |
|---|---|---|---|
| AAPL, MSFT (today) | 0.24 | -2.8% | +0.35 |
| 8 funds: SPY EFA EEM IEF TLT GLD VNQ DBC | 0.62 | -2.7% | +1.07 |
| 4 funds: SPY EFA IEF GLD (old-engine run) | -0.07 | -2.1% | -0.13 |
| 10 arena ETFs (old-engine run) | -0.02 | -4.1% | -0.35 |
| 9 US sector funds (old-engine run) | -0.42 | -4.1% | -1.23 |
| 9 sectors + EFA IEF GLD (old-engine run) | -0.31 | -4.1% | -1.19 |
| 20 S&P stocks picked point in time (old-engine run) | -0.32 | -9.8% | -1.56 |

"old-engine" rows ran before PR 188 reached the branch; the first two were re-run after it
(they moved from 0.24/0.55 to 0.24/0.62).

Luck check: the 8-fund list had a higher Sharpe than 23 of 24 random 8-ETF lists (median 0.15).
But the commodity fund DBC made most of its profit (73% of 2006-08; more than all of 2020-22), and
both periods contain a commodity boom. It was also the best of 6 lists, so its figure flatters it.

**Verdict: default unchanged.** The lead rests on one fund in two commodity booms. No HOLDOUT run.

- Sector limit: never the tightest ceiling for any fund list; it bound 13 times for the 20 stocks,
  where unlabelled names share one 30% allowance. No label change needed for the funds tested.
- No correlation limit applies by default (the portfolio overlay is off; `max_correlation` is unused).
- UK: US-listed ETFs are generally not sold to UK retail investors (they need UCITS versions, listed
  in London, which the Alpaca adapter does not trade). An ETF list is paper-only as things stand.
- Since 24 Dec the forward record follows the 8-fund list on trial (`spread`), stored apart from
  the arms: it places no orders and is not scored or counted towards the real-money proof. It uses
  the US funds, because Yahoo's history for the London equivalents (CSPX EXUS EIMI IDTM IDTL IGLN
  IDUP ICOM) has holes and often lacks the newest day.

## H8 — A learned filter that skips weak buys (meta-labelling), 2026-12-24

- Question: can a small model trained on past buy signals tell which ones are worth taking?
- Data: tuning years only (2001-08, 2006-08 and 2020-22; no 2009-17, no 2023-26). 226 price
  series (tech-4, SPX, COMP, 10 ETFs and the 100 most traded point-in-time S&P stocks per window),
  11,384 buy signals at or above the 55% floor. Label: did it make money after 7 bps a side, out on
  its stop (day's low), its target (close) or a sell signal. 18 inputs known at the signal's close.
- Walk-forward by year, training only on trades closed 30+ days before the year starts. 9 variants:
  logistic regression, ridge on return per unit of risk, shallow random forest, each keeping the
  best 80%, 60% or 40%.
- Offline: logistic and ridge do no better than chance (mean AUC 0.52 and 0.50). The forest is a
  little better (AUC 0.53; keeping 60%, -0.07% a trade against -0.20% for all, p 0.007 against the
  same choices slid in time, about 0.06 after allowing for 9 tries). Signal-day rows overlap, so
  this is weaker evidence than the trade count suggests.
- In the engine (forest, 3 keep levels, tech-4, etf and crisis windows), against skipping the same
  share of signals at random (20 seeds, a symbol's month at a time):

| mean over 9 windows | Sharpe | worst-fall average | random: Sharpe (share of seeds at least as good) |
|---|---|---|---|
| take everything | 0.11 | -3.9% | |
| keep 80% | 0.14 | -3.5% | 0.18 (75%) |
| keep 60% | 0.15 | -3.7% | 0.20 (50%) |
| keep 40% | 0.13 | -3.6% | 0.19 (65%) |

- **Verdict: nothing beat it; not built, no holdout run.** Random skipping does as well or better
  and falls less deeply at 60% and 40% kept. The offline edge does not survive the engine's limits
  and ordering. The best arm (keep 80%) moves tech-4 2001-08 from 0.61 to 0.65, inside the noise,
  and still earns about 1.5% a year in pounds, well under Bank Rate then (3.5% or more).
- Replays used signals computed once per bar (tech-4 take-everything 0.61 against the bench's
  0.64), on main before PR 188. Scripts: project files `research/meta_label/`.

## U-02 — Only the strongest few of the eight funds, 2026-12-24

Pass marks written before the first run (script `research/experiments/universe/strongest.py`).

Change tried: the engine may open a fund only while it is among the K strongest of the list by
its return over the last L days (held funds are still managed as usual). K = 2, 3, 4 and
L = 126, 252: 6 variants, each on the 8 funds and on 7 without DBC, plus the 7 ungated: 13 new
variants (21 counting U-01).

A variant passes only if all hold, on 2006-03..2008-12 and 2020-02..2022-12:

1. 8 funds: Sharpe above the ungated 8 funds in both periods.
2. 8 funds: average Sharpe above at least 19 of 20 gates that pick the K at random.
3. 7 funds (no DBC): Sharpe above AAPL, MSFT in both periods, and above Bank Rate in pounds.

No 2009-17 or 2023-26 prices are traded.

**Result: dropped.** No gate beat the ungated 8 funds in both periods (best: top 2 of 126 days,
Sharpe 0.88 and 0.19 against 0.83 and 0.41), so mark 1 failed for all 6 and the random gates were
not run. Without DBC the ungated list fell to 0.31 and -0.04, and all 6 gated versions were lower
still or no better (0.10 to 0.38, then -0.65 to -0.15). The 8-fund lead in U-01 is mostly DBC.

## U-03 — UK-listed stand-ins for the eight funds, 2026-12-24

Data check only, no engine run. Marks set before looking: on Yahoo's daily history a London line is
trustworthy if it (a) misses under 2% of London trading days over its whole history, (b) has monthly
returns correlating over 0.95 with its US fund (0.90 where the index differs) and (c) has no unit
glitch (a day over 20% that the US fund did not have).

**Result.** US dollar lines that pass all three marks:

| US fund | London line | History from | Monthly correlation |
|---|---|---|---|
| SPY | CSPX.L | 2010-09 | 0.965 |
| EFA | EXUS.L (world ex US, so includes Canada) | 2024-03 | 0.978 |
| EEM | EIMI.L | 2014-05 | 0.983 |
| IEF | IDTM.L | 2009-01 | 0.973 |
| TLT | IDTL.L | 2015-01 | 0.984 |
| GLD | IGLN.L | 2011-04 | 0.987 |
| VNQ | IDUP.L | 2009-01 | 0.960 |

DBC has no passing stand-in: CMOD.L and ICOM.L correlate 0.886 and 0.887 (a different commodity
index), and AIGC.L (0.924) hardly trades. Several pence-quoted lines have unit glitches (SGLN, IUSP,
IBTM), so use the dollar lines. Caveat: mark (a) compared London lines with each other. Against
NYSE days the last year shows 6 to 8 gaps per line: UK holidays, plus 18, 21 and 23 December, which
are Yahoo's. So the history is good enough to study, and the newest days are not reliable enough to
record from. London lines start in 2009 or later, so they cannot be used on the 2006-08 window.

## U-04 — Calm stocks instead of the most traded, 2026-12-24

Pass marks written before the first run (script `research/experiments/universe/calm.py`).

One new variant (22 counting U-01 and U-02): of the 200 most traded S&P 500 members on each
window's first day, trade the 20 whose daily returns varied least over the year before. Passes only
if: Sharpe above AAPL, MSFT in both periods (0.39, 0.09); average Sharpe above at least 15 of 16
random 20-stock picks from the same 200; deepest fall no worse than 4.2%. Membership is point in
time; companies with no prices in the corpus are missing, which flatters all 17 lists alike.

**Result: dropped.** The calm 20 made Sharpe -0.38 and -0.25 (falls -6.4% and -5.6%), 3.0 and 1.1
points a year behind Bank Rate, and its average beat only 5 of the 16 random picks. All three
marks failed. Large-stock lists have now lost to AAPL, MSFT however they were picked, but that
pair was chosen with hindsight and most random 20-stock lists lost money too.

## U-05 — The engine on the eight funds against just holding them, 2026-12-24

Pass mark written before computing (script `research/experiments/universe/hold.py`). No engine
run and no new list: the U-01 replay against equal weights of the same 8 funds, rebalanced
daily, the rest in US cash, sized so its deepest fall equals the engine's. Passes only if the
engine is ahead in both periods.

**Result: ahead on this list, after two corrections made once first figures were seen.** (1) As
first computed the engine lost in both periods: the basket's spare cash earned interest and the
engine's none. (2) The next version said the paper engine earns no interest. That was wrong: the
built-in paper account sweeps idle cash into T-bills by default (PR 156); Alpaca paper does not,
and the replay used here does not credit it. So the figures below add the sweep to the replay,
and give the held basket the same terms: 5% of equity never swept, T-bill rate less a 0.09% fund
fee, 2 bps on each change.

| Period | Engine: trading + interest | Held basket, same worst fall | Cash alone, all of it |
|---|---|---|---|
| 2006-08 | +4.6% a year (+1.9 trading, +2.7 interest) | +3.1% | +3.5% |
| 2020-22 | +1.2% (+0.7 trading, +0.6 interest) | +0.9% | +0.8% |

Without any interest the engine made +1.9% and +0.7%, less than cash alone in both periods. With
it, it beat holding the eight funds by 1.5 points in 2006-08 and 0.3 in 2020-22.

## C-01 — Several strategies side by side, and sizing by normal movement, 2026-12-24

Tuning years only (arena suites tech4 and etf, five windows: 2001-08, 2006-08 and
2020-22). No holdout was read. 42 variants. **Nothing replaces today's engine.**

**How related the strategies are** (average daily correlation of returns over
cash): the composite moves with 12-1 momentum (0.51) and the 200-day average
(0.54), much less with a 20/50 moving-average cross (0.21) and RSI dip buying
(0.04). RSI lost in most windows, so being unrelated did not make it useful.

**Separate pots** (30 weighted mixes of the five, worked out from their separate
runs). Mixes holding the cross were steadier: composite plus cross, half each,
had a mean Sharpe over cash of 0.15 against -0.10 for the composite alone. But on
tech4, the bench TUNE years, it was 0.21 against 0.56. The engine also has no
separate pots, so this is not something it can do today.

**One account** (any strategy may open a trade), Sharpe without the cash charge:

| live strategies | tech4 | mean of five | worst fall | invested |
|---|---:|---:|---:|---:|
| composite (today) | 0.64 | -0.01 | -9.7% | 10% |
| + cross | 0.38 | 0.04 | -8.8% | 12% |
| + cross + momentum | 0.58 | 0.15 | -13.5% | 22% |
| momentum + cross | 0.40 | 0.10 | -12.1% | 21% |

All score lower than today on tech4. The one with the best mean also falls
further and holds twice as much. None is clearly above cash.

**Sizing by normal movement.** Today's sizer is meant to do this, but its
movement-based size only falls below the 7.5% cap when a share's daily range is
about 7% of its price or more, so in practice nearly every trade is the flat
cap. Making positions shrink from a 1.5%, 2% or 3% daily range down did no better
than simply making every position smaller by a similar amount.

**Read the 2020-22 stock window with care.** At full size the 3% daily-loss
breaker trips early in 2020, stays latched and the run stops trading. Anything
that trades a little smaller avoids the trip and looks much better for that
reason alone. Without that window, smaller and movement-based sizes score about
the same as today.

## C-02 — The engine on a $1,000 account, 2026-12-24

The practice account holds about $1,000; replays use $100,000. The same composite,
same five tuning windows, at $1,000: the same trades to within a few (141 against
138 in one stock window), and Sharpe within 0.13 in every window, in both
directions. Size alone changes little, because Alpaca takes parts of a share.

Rules checked on Alpaca's pages (fractional trading, orders, fee schedule):
orders from $1; a part share may use market, limit, stop and stop-limit orders,
for the day only, with no bracket and no short. The engine already places a day
stop for a part share and watches the exit itself. Two faults, now fixed:

- A stock that can't be bought in parts got a fractional order, which Alpaca
  refuses. The buy is now rounded down to whole shares, or refused under one.
- With the portfolio limits switched on (off by default), every order was rounded
  down to whole shares, so most orders at this size became zero.

**Costs.** A trade is about $75. The regulatory fees on it are a fraction of a
cent, rounded up to a cent. Moving money is what matters: Alpaca's fee schedule
lists 1.5% for currency conversion on local-currency transfers (capped at $40)
and $35 for an international wire out. Converting in and out at 1.5% is about $30
on $1,000, more than the engine has made in a year in these tests (about $14 on
tech4, less elsewhere). The replay charges neither, and Alpaca's own trading
commission is zero where the replay charges 5 bps.

## C-03 — Today's engine on markets it was never tuned on, 2026-12-24

`scripts/foreign_markets_study.py`: the composite unchanged, one market per
account, in pounds (uninvested money at Bank Rate, unhedged). The pass rule was
written to the holdout log first: at least two of the FTSE 100, DAX and Nikkei
must, before 2009, both beat holding the same index at the same worst fall and
beat 95% of random timings. **It failed: none of the three did.**

| market | years | engine £/yr | cash | that market + cash, same fall | beats random dates | trades |
|---|---|---:|---:|---:|---:|---:|
| FTSE 100 | 1993-2008 | +5.38% | 5.48% | +5.46% | 19% | 52 |
| DAX | 1993-2008 | +5.71% | 5.48% | +5.63% | 90% | 76 |
| Nikkei 225 | 1993-2008 | +5.24% | 5.48% | +5.34% | 2% | 33 |
| FTSE 100 | 2019-22 | +0.53% | 0.63% | +0.66% | 4% | 3 |
| DAX | 2019-22 | +0.54% | 0.64% | +0.74% | 11% | 4 |
| Nikkei 225 | 2019-22 | +0.52% | 0.64% | +0.81% | 25% | 6 |
| ISF.L (UK shares) | 2019-22 | +0.60% | 0.63% | +0.66% | 14% | 1 |
| EXS1.DE (German shares) | 2019-22 | +0.68% | 0.64% | +0.70% | 84% | 4 |
| 1321.T (Japanese shares) | 2019-22 | +0.50% | 0.64% | +0.81% | 12% | 6 |
| IGLT.L (gilts) | 2019-22 | +0.55% | 0.63% | +0.53% | 32% | 7 |
| IGLS.L (short gilts) | 2019-22 | +0.64% | 0.63% | +0.59% | 95% | 2 |
| IUKP.L (UK property) | 2019-22 | +0.45% | 0.63% | +0.59% | 31% | 7 |
| GBSP.L (gold) | 2019-22 | +0.20% | 0.63% | +1.26% | 63% | 8 |

Ten of 13 ended below cash; the other three were ahead by less than 0.25% a year.
One result at 95% in 13 tries is what chance gives.

Limits: the engine had 0.2% to 2% of the account invested, so these gaps are
small in money and a single market gives few trades, especially in 2019-22. The
FTSE and Nikkei series leave out dividends (for the engine and the holding
comparison alike). German prices before 1999 carry no currency move. Costs are
the usual 5 bps commission and 2 bps slippage.

## R-10 — Old choices, nearby settings and removable parts, on the corrected replay, 2026-12-24

**Read first.** These replays ran on pandas 3.0.5, not the pinned 3.1.2. On the same commit TUNE gives
Sharpe 0.51 (104 trades) with 3.0.5 and 0.63 (103 trades) with the pinned lock file. Compare rows with
each other, not with `bench/main.json`; a re-run on the pinned versions has not finished.

**Setup.** Real replays with stops counted during the day, main 0ab7025, the three arena tuning
suites (tech4, etf, crisis: 9 windows). No HOLDOUT, HOLDOUT2 or 2023-26 run. 27 variants. Pass
marks were written before the sensitivity and removal results: a setting is *fragile* if a nearby
value moves mean Sharpe by more than 0.15 or the mean worst fall by more than 0.5 points; a part is
*removable* if without it mean Sharpe is at least today's minus 0.02, no suite loses more than 0.10,
the mean worst fall is no more than 0.2 points deeper and the single worst no more than 0.5.
The re-check of old choices had no pass mark set in advance.

**Today: mean Sharpe 0.14, mean worst fall -3.9%, worst -9.8%.** Most single changes move Sharpe by
0.1 to 0.2 either way, which is as large as the thing being measured. Treat small gains as noise.

Older choices:

| choice | alternative: mean Sharpe / mean worst fall | holds? |
|---|---|---|
| no new short trades | shorts on: -0.14 / -6.1% | yes, clearly |
| price action has no vote | weight 0.07: 0.09 / -3.8% | yes |
| 7.5% cap per trade | 5%: 0.19 / -3.0% (shallower in 8 of 9, same mean yearly return) | open: Alfie's call |
| 55% confidence floor | 50%: 0.18 / -3.9%; 60%: -0.07 / -3.8% | not settled |
| 0.15 signal threshold | 0.10: 0.30 / -3.9%; 0.20: 0.06 / -3.8% (0.05: 0.14, 0.125: 0.26, older main) | not changed |

**The cap, plainly.** At 7.5% a trade the engine earned the same average yearly return as at 5%
(0.24%) and fell further (-3.9% against -3.0% on average, -9.8% against -7.6% at worst). Part of the
Sharpe gap is one window (stocks 2020-22) where the loss breaker stops the 7.5% run; tech4 alone
earns more at 7.5% (1.16% against 0.78% a year). Nothing was changed.

A lower threshold also rescales confidence, so it lowers the bar to buy; not taken (conductor).

Nearby settings (mean Sharpe / mean worst fall):

| setting | lower | higher | verdict |
|---|---|---|---|
| stop distance x0.75, x1.25 | 0.06 / -3.6% | 0.12 / -3.2% | fragile on the fall |
| target distance x0.75, x1.25 | 0.04 / -3.3% | 0.05 / -4.2% | fragile on the fall |
| 12-month momentum lookback 189, 315 days | 0.14 / -3.5% | -0.04 / -3.9% | fragile |
| threshold 0.10, 0.20 | 0.30 | 0.06 | fragile (just) |
| confidence floor 50%, 60% | 0.18 | -0.07 | fragile |
| hit-rate horizon 3, 10 days | 0.26 | 0.11 | holds |
| hit-rate history 70, 200 days | 0.14 | 0.13 | does nothing |

Parts removed one at a time (mean Sharpe / mean worst fall):

| without | result | removable? |
|---|---|---|
| trend score | -0.04 / -4.3% | no |
| 12-month momentum | -0.07 / -4.5% | no |
| per-regime stop and target distances (one rule) | 0.10 / -4.5% | no |
| source hit-rate weighting | 0.15 / -4.1% | no (tech4 -0.11) |
| statistical edge | 0.14 / -4.0% | no (crisis -0.12) |
| volume score | 0.27 / -3.8% | passes |
| momentum score (RSI and friends) | 0.20 / -3.8% | passes |
| agreement shrink | 0.15 / -3.8% | passes |
| high-volatility veto | 0.14 / -3.9% (same trades) | passes: it did nothing here |

**Verdict: nothing changed.** Trend and 12-month momentum carry what little there is. The volume
score, momentum score, agreement shrink and volatility veto pass the removal mark one at a time;
removing several together is untested. Scripts: project files `research/meta_label/` (re-check) and
`research/robustness/`.

## U-06 — Is U-05 more than this one list? 2026-12-24

Pass mark written before computing: the same comparison on the 24 random 8-fund lists of U-01
(already replayed, no new runs). The engine's timing counts as real only if it beats holding the
list in both periods on at least 18 of the 24.

**Result: failed.** The engine beat holding the list in both periods on 6 of 24 random lists
(mark: 18). By period it was ahead on 12 and 10, with a median of +0.1 and -0.3 points a year. So
U-05 is a property of this list, not evidence that the engine times funds better than holding.

## U-07 — Eight funds picked for moving differently, 2026-12-24

Pass mark written before the run (script `research/experiments/universe/unlike.py`). One new
variant: on each window's first day, from the ETFs with 200 days of earlier prices, start with the
pair whose daily returns were least correlated over the year before, then add the fund with the
lowest average absolute correlation with those chosen, up to 8. Passes only if: Sharpe above AAPL,
MSFT in both periods, and average Sharpe above at least 22 of the 24 random lists of U-01.

**Result: dropped.** 2006-08: AGG GLD LQD SHY VNQ XLE XLV XLY, Sharpe -0.49. 2020-22: DBC EEM SLV
TIP USO VNQ XLP XLU, Sharpe 0.60, carried by oil, commodities and silver. The average, 0.06, beat
8 of the 24 random lists (mark: 22).

## X-04 — Stop-losses re-tested with daytime stops, and a far day stop, 2026-12-24

Earlier exit studies ignored stops hit during the day (L-01), so they were run
again. 34 variants on five tuning sets (tech 2001-08; ETFs and 20 S&P 500
stocks in 2006-08 and 2020-22), through the engine as `scripts/benchmark.py`
builds it.

**Candidate:** a long's stop placed 4x further away (watched during the day, held
at the broker, used for sizing), with the signal's own stop acted on only at the
closing price. Positions were sized on the far stop, so no approved order risked
more than the 1% ceiling. The circuit breaker is switched off below for today's
exits: left on, their 2020-22 stock replay stays paused from 2020-02-25, which
flatters anything that trades less.

| set | Sharpe today | Sharpe 4x | max fall today | max fall 4x |
|---|---:|---:|---:|---:|
| tech 2001-08 | 0.63 | 0.64 | -4.4% | -2.6% |
| ETF 2006-08 | 0.01 | -0.23 | -3.1% | -3.0% |
| ETF 2020-22 | 0.10 | 0.65 | -3.8% | -2.2% |
| stocks 2006-08 | -0.17 | 0.37 | -9.8% | -3.6% |
| stocks 2020-22 | 0.13 | 0.41 | -10.2% | -5.2% |

**Unseen markets (UK, German and Japanese, pass mark fixed beforehand): failed.**
Better in 6 cases, worse in 6, median Sharpe change 0.000, median worst fall
deeper, and one fund (GBSP) 1.02 points deeper. Not merged, and no HOLDOUT run.
The code is at commit `a004bee` (branch history of PR 200). Before any revival:
it also set a close stop on fund-sleeve positions and restored intents that were
never widened.

Other findings on the tuning sets, none taken further:

* Stops at closing prices only scored like the candidate but fell deeper than it
  in most sets.
* Waiting 5, 10 or 20 bars to buy back after a stop, or waiting for the price to
  recover, did not give a dependable gain; 5 and 10 bars never helped.
* Trailing stops, a move to break-even and a different profit target did not
  pass (Sharpe up and fall no deeper in at least four of five sets).
* A floor set from each stock's usual daily range changed almost nothing.

**Today's stops under gaps and worse fills** (measurement only, same five sets,
circuit breaker off for the replay):

* 342 stop sales. 54 filled more than 0.2% below the stop level, 29 more than 1%,
  7 more than 3%; the worst 6.8% (BRCM, 2007-10-24). Median shortfall 0.02%.
* No closed trade lost more than 0.95% of equity, inside the 1% ceiling, though
  not by much.
* Costs matter more than the exit rule. Mean Sharpe over the five sets was 0.14
  at 2 bps slippage, 0.03 at 10 bps and -0.10 at 25 bps; mean yearly return
  +0.25%, -0.15% and -0.48%.

**Stops at recent lows** (3 more variants, 37 in all): the stop at the lowest low
of the last 10, 20 or 50 bars, never closer than half today's distance, circuit
breaker off on both sides. Pass mark set first: mean Sharpe up by 0.05, up in at
least four of five sets and no deeper fall in four. None passed: up in 2, 3 and
at most 2 sets (mean Sharpe 0.17, 0.13, 0.18 against 0.14).

**What trading costs, and whether any of it is waste** (same five sets, today's
settings):

* Paper fills cannot yet check the assumption. The Alpaca tests made about 30
  orders and the project kept no quote to compare each fill with, apart from one
  forced trade that bought and sold AAPL at the same price.
* The replay charges 5 bps commission plus 2 bps slippage a side. Alpaca charges
  no commission (small regulatory fees apply), so the commission part is on the
  careful side and is left as it is.
* 572 closed trades, median 14 days held, 2 to 9 times the account traded a
  year. Median order about $7,500 of $100,000. About 220 buys came within a week
  of selling the same symbol, but waiting before buying back did not help (above).
* Order type and fill timing were studied before (`research/real_records/`): no
  gain found. No change made.

## C-04 — A year on $1,000 with its costs, and how big an account would pay them, 2026-12-24

`scripts/small_account_study.py`. Today's composite, the five tuning windows, no
commission, 2 bps of spread and slippage a side, sell-side regulatory fees rounded
up to the cent. 15 full account-years.

| a year on $1,000 | 2 bps a side | 10 bps | 25 bps |
|---|---:|---:|---:|
| mean | +0.53% | | |
| median | +0.73% | | |
| best / worst | +7.63% / -6.48% | | |
| mean without the year the breaker stopped one account | +0.87% | +0.61% | +0.18% |

Regulatory fees are about $0.20 a year and do not matter. Spreads matter: at
25 bps a side most of the return is gone. In those same years a dollar moved
between -11% and +36% against the pound, and the whole account is in dollars, so
the currency decides what a UK holder ends up with, not the engine.

**How big would the account have to be?** Against cash at Bank Rate (about 4%),
no size: the engine earns less than cash. Against leaving the money doing
nothing, with 1.5% currency conversion each way and an assumed $35 a year to run
an always-on laptop:

| money left in for | at the mean of all windows (+0.53%) | at the best window, tech4 (+1.66%) |
|---|---|---|
| 1 year | no size | no size |
| 3 years | no size | $5,275 |
| 5 years | no size | $3,291 |
| 10 years | $15,244 | $2,567 |

tech4 is four shares chosen with hindsight, so its column is the generous one.

## R-11 — Rounding decided some trades, so a pandas patch version moved the benchmark, 2026-12-24

On one commit, TUNE gave Sharpe 0.63 on pandas 3.1.2 (pinned) and 0.51 on 3.0.5. Signals matched to
1e-9 on every day. The first different order was GOOG on 2005-06-03: the risk manager refused it
with "Risk/reward 1.5:1 < minimum 1.5:1". The sideways, high-volatility and unknown regimes build
exits at exactly 1.5, and `(atr*3)/(atr*2)` rounds to 1.4999999999999998 for 7-16% of ATR values,
so the last bit of the ATR decided the trade. About a quarter of TUNE buy signals that pass the
confidence floor are in those regimes (170 of 695).

Fix: the check allows 1e-9 of rounding (1.49 and 1.499999 are still refused).

| TUNE | pandas 3.0.5 | pandas 3.1.2 |
|---|---|---|
| before | 0.51, 104 trades | 0.63, 103 trades |
| after | 0.55, 105 trades | 0.55, 105 trades |

The fixed figure sits between the two old ones: the pinned version's 0.63 was partly luck in which
trades rounding refused. Earlier scores in this log include the same coin flips. No holdout run.

## R-12 — Limits and stops at exactly their level, 2026-12-24

After R-11, every comparison the engine trades on was read for the same fault, and replays were run
with all prices multiplied by 1 + 3e-13.

- Two safety faults, both only when a value sits exactly on its level. A loss of exactly 2% (or 5%)
  in whole cents computes below the limit for 40-48% of starting balances, so the breaker did not
  trip. A price nudged by 1e-13 past an exact stop level did not sell.
- Fix: a limit counts as reached within 1e-9, and a stop counts as crossed within 1e-12 of its
  price, always towards stopping or selling. Live and replay use the same rule.
- TUNE is unchanged (0.55, 105 trades): neither happens in that replay.
- TUNE nudged: the same 210 orders.
- Left alone, rounding can only make them stricter or the gap is allowed on purpose: the order
  gate's ceilings (1e-6 slack) and quantity rounding down to 4 decimals.
- Not changed: `scripts/benchmark.py`'s pass/fail compares drawdowns with no tolerance, so it can
  print FAIL for a difference in the ninth decimal.

## R-13 — Removing four parts of the score together, 2026-12-27

R-10 found the volume score, momentum score, agreement shrink and volatility veto each removable
alone. Removing all four at once, on main 958a498 with the pinned versions, pass mark fixed first:

| nine tuning periods, mean | today | all four removed | today, confidence floor 0.45 (same trade count) |
|---|---|---|---|
| Sharpe | 0.12 | 0.16 | 0.11 |
| worst fall | -3.85% | -4.22% | -3.96% |
| trades | 485 | 643 | 636 |

**Verdict: failed, nothing changed.** Lower in 5 of 9 periods (3 allowed) and a deeper mean fall.
Passing one at a time did not mean they pass together. No unseen years were looked at.

## S-01 — New signals from four directions, one shared count of luck, 2026-12-27

- Question: does any new kind of signal predict prices well enough to help the engine? Four lanes
  registered 51 ideas before testing them: how prices move (12, plus 5 scheduled events), market-wide
  warning signs (12), company data (10), and news and public attention (12). Two more
  make 53: a second setting of a price idea, added after its first result, and the falling-VIX rule
  (R-14), which was tested on 24 Dec, before this count.
- Method: tuning years only (to 2008, and 2019-22); fills at the next open or later; 14 bps a round
  trip where costs apply; p from random date shifts. No holdout or reserved year was opened, and no
  engine code changed. Pass marks: a 10% false-discovery rate over all 53, the expected sign in both
  halves by day and by holding, and half the effect left after one more day.
- **State: 52 finished, 1 waiting (updated 29 Dec). No finished idea passes. The one near miss, company
  bosses buying their own shares (C7), was rebuilt from the raw filings and dropped.**

| Lane | Finished | Best results | Verdict |
|---|---|---|---|
| Price moves | 13 of 13 | Volatility burst: p 0.0011 after two settings, but the sign reverses when each holding counts equally. Lagging the leaders: p 0.008, +0.8 bp a day against 1.4 bp of costs, and mostly dip buying (A-03, A-04) | dropped |
| Scheduled events (SPY) | 5 of 5 | Around Fed decisions: p 0.05; +40 bp an event after costs in 2001-08, -23 in 2019-22. Before holidays: p 0.16, the gain only pays the costs | dropped |
| Market warnings (SPY) | 12 of 12 | Futures speculators heavily long: p 0.10, about -6 bp a day in both halves, but about one random sign in ten does as well. No other is under p 0.32 | dropped |
| Company data | 10 of 10 | Bosses buying $100,000 or more of their own shares (C7): p 0.0075 against a bar of 0.0057, +3.4 bp a day, right sign in both halves and after a day's delay. Dropped after a re-check, see below. Five or more insiders selling (C8): p 0.0025 clears the bar, but -0.5 bp a day with the wrong sign in 2006-08. Short selling, accounts trouble and the rest: p 0.07 or more | dropped |
| News and attention | 12 of 12 | Best p 0.13 (SPY falls after more page views of finance topics), but the sign flips in 2021-22. Next p 0.19 (jump in articles on lawsuits and layoffs), with the sign gone in the second half. Fear in the news before a rise in SPY: p 0.28, but the only one with the right sign that also paid its costs. Page-view spikes on single companies: p 0.38, nothing left after costs | dropped |
| Falling VIX (R-14) | 0 of 1 | on trial on new days, no p value | waiting |

- **Rules changed after a result was seen.** The volatility burst first scored p 0.030 after two
  settings, under the rules fixed beforehand (any date shift, days weighted equally). Two rules were
  added after that, because of what it showed: shifts of 30 days or more, which took it to 0.0011 and
  over the pooled bar of 0.0019, and the expected sign by holding as well, which it fails. It stays
  dropped because the engine holds single stocks, and the typical flagged stock went the wrong way
  in both halves.
- **C7 re-check, from the raw SEC filings with separate code.** The sum was right: +4.5 bp a day
  (+5.2 / +3.7). The first +3.4 had dropped real daily moves over 80% in 2008. But about 60 of 530
  purchases were in companies our price files lack, such as General Growth, CIT and Sovereign. With
  their prices estimated from the trades insiders reported, for every missing index member, it is
  +2.8 (+4.1 / +1.5), and 3.6% of random dates do as well (calibrated p 0.036, against a bar of
  0.0057). On that set it is +1.1 without the five best companies and -0.1 without 2008 and 2020.
  Filing times, late filings, planned buys and share offerings did not explain it. The confirmation
  run on 2009-17 was withdrawn, so those years stay unseen.
- **Missing prices can flatter any idea that buys single companies.** About one index member in ten
  has no prices in our files, mostly companies that failed or were bought, and those did worse than
  the rest: by about 9 bp a day in 2006-08 and 5 in 2020-22, on estimated prices. Count a signal's
  picks among them before trusting it.
- Waiting, 1 row: the falling-VIX rule, which gets no verdict before 252 paired days and
  100 buys. Stocks joining the S&P 500 were never registered: no official announcement dates were found.
- Limits: company-data ideas 1 to 5 use today's index members, so failed companies are missing. The
  rarer price signals could hide an effect under about 5 to 8 bp a day. Market-warning p values used
  shifts of 20 days or more, the others 30.
- Corrected 29 Dec: the scorer's "smallest effect it would find" was too small for baskets that change
  slowly, by up to about 30% for the news ideas (N2 1.7 bp a day, not 1.3). No effect or p changed.
  Slow baskets also pass the 5% line by chance a little more often than 5% (8% for the slowest news
  idea), so their p values are slightly flattering. All of them failed anyway.
- Two traps found. An average that weights every day equally can be made by a few names on quiet
  days. Date shifts too close to the real date contain the signal's own move: this alone moved the
  volatility burst from p 0.015 to 0.0005 for one setting.
- Tool: `trading_ai.research.signals`, `scripts/signal_luck.py`, docs/signal-testing.md. It gives the
  same effects as the scripts first used for the price and event ideas.

## R-14 — Buying only while market fear is falling, put on trial on new days, 2026-12-27

On the tuning periods, buying only while the VIX (the US market's "fear index") closed below its
20-day average lifted the mean Sharpe from 0.12 to 0.30 on main 099d855 and beat six shifted-date
controls. It was not adopted: the gain went when the reading was one day old (0.07), and the ETF
suite's worst fall was slightly deeper. Days that have not happened yet can settle it, so the
forward record now follows a pair, record only. Neither trades, and no engine setting changed.

- **The pair.** `wide` is today's champion on 22 stocks. `wide_calm` is the same, buying only when
  that day's VIX close is strictly below the mean of the last 20 closes, today's included. Sells are
  never blocked. Both are written on the same days from the same prices, or not at all.
- **The list** (frozen): the two stocks in each of Yahoo's 11 sectors with the most dollar volume
  from 1 Jul to 30 Sep 2026, among NYSE and Nasdaq stocks worth over $20bn, reporting in dollars and
  trading since before 1 Jul 2024. It was picked with today's knowledge, so judge the difference
  between the two, not either one's return.
- **A day is left out** if the VIX has no bar for it, or less than an hour has passed since the
  stock close. Only the yes or no is stored, never the VIX value.
- **No verdict before** 252 paired days and 100 buys by `wide`. The rule may be adopted only if a
  97.5% block-bootstrap interval of the mean daily difference, `wide_calm` minus `wide`, lies above
  zero, at that first look or at a second and last one at 504 days. There are two looks, so each is
  stricter than a single 95% test. If neither passes, it is not proven and stays off.
- **What to expect.** The tuning periods say this will probably end as not proven. The daily
  difference is noisy (0.05% to 0.4% of equity) and small, and the periods would have needed from
  about 3,400 to millions of days to show it. After 504 days only an edge of a few percent a year
  would be visible.
- **Watch for** a replay that hits the drawdown circuit breaker: it stays paused, and that arm then
  stops teaching anything.

## I-01 — Interest on idle cash: the replay, and what a UK customer can get, 2026-12-24

**Replay.** `SimRunner(sweep_closes=...)` and `run_window(..., sweep_closes=...)` pay idle cash
through the paper account's own `CashSweep`. Off by default, so benchmark figures are unchanged.
SGOV starts in 2020; for earlier windows pass a series built from a T-bill rate. Alpaca paper does
not pay it.

**Alpaca's published pages (read 24 Dec 2026, some from cached copies).**

- Cash: Trading API users who are not pattern day traders can enrol in a High-Yield Cash Program,
  [up to 3.82% APY](https://alpaca.markets/blog/alpaca-launches-high-yield-cash-program-for-trading-api-users-enabling-growth-on-deposits/)
  on uninvested dollars (as of 11 Dec), variable. The [sweep terms](https://files.alpaca.markets/disclosures/Alpaca+FDIC+Bank+Sweep+Program+Terms+and+Conditions.pdf)
  set no minimum balance; the [docs](https://docs.alpaca.markets/us/docs/fdic-sweep-program)
  require a dollar account. **Not confirmed:** that a UK resident is eligible. No page read says so
  either way.
- Currency: [1.5% each way on local-currency transfers, capped at $40](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf).
- T-bill funds: **not confirmed** whether a UK retail account at Alpaca can buy SGOV or BIL. US
  funds are [generally not sold to UK retail](https://www.justetf.com/academy/us-etfs-how-to-buy-the-best-equivalent-etfs-in-the-uk.html)
  (a third-party page, not Alpaca's).

**A year on $1,000, exchange rate unchanged, before tax.** $985 arrives after the fee, earns about
$37.60 at 3.82%, and about $1,007 comes home after the second fee: **+0.7%**. A UK easy-access
account pays [about 4.5% or more](https://www.moneysavingexpert.com/news/2026/12/base-rate-hold-mortgage-savings/)
(Bank Rate 4%), so roughly +$45 on the same money. Pounds moved into dollars only to earn
interest lose to savings at home, before any exchange-rate risk.

## W-01 — Whole shares only on a $1,000 account: pass marks, 2026-12-24

Written before any replay. Why: Alpaca takes part shares for day orders only, so
only a whole-share position can have a stop that stays at the broker while the
laptop is off.

Tuning periods 2006-03..2008-12 and 2020-02..2022-12, account $1,000, today's
composite. Pool: the 100 most traded S&P 500 members on the first day of each
period (point in time). A name's price is what one share cost on the last day
before the period, not the split-adjusted price in the data.

Two candidate lists: the 8 most traded in the pool at $75 or less (one share fits
a 7.5% position; the main candidate), and at $37.50 or less (two fit).
Comparisons: today's AAPL,MSFT with part shares and with whole shares, the $75
list with part shares, and 16 random 8-name lists from the $75 pool with whole
shares.

A list passes only if, in **both** periods, it (a) makes money, (b) has a Sharpe
at least that of today's part-share AAPL,MSFT, (c) has a worst fall no more than
1 point deeper than today's, (d) loses at most 1 buy in 10 to rounding, and its
mean Sharpe over the two periods (e) beats at least 12 of the 16 random lists.

**Result: neither cheap list passes. Nothing changes.**
`research/experiments/universe/whole_shares.py`, 42 replays, no errors. Each cell
is 2006-08 / 2020-22 on a $1,000 account.

| list | shares | return a year | Sharpe | worst fall | closed trades | buy orders lost to rounding |
|---|---|---:|---:|---:|---:|---:|
| AAPL,MSFT (today) | part | +0.70% / +0.11% | 0.39 / 0.09 | -2.6% / -2.8% | 25 / 31 | none |
| AAPL,MSFT | whole | +0.09% / 0.00% | 0.11 / 0.00 | -1.0% / 0.0% | 9 / 0 | 55 of 64 / 105 of 105 |
| 8 at $75 or less | whole | +0.11% / +0.34% | 0.07 / 0.21 | -2.3% / -4.0% | 39 / 42 | 75 of 114 / 58 of 100 |
| up to 8 at $37.50 or less | whole | +0.05% / -0.04% | 0.03 / -0.01 | -3.0% / -2.9% | 47 / 47 | 0 of 47 / 1 of 49 |
| the $75 list | part | +0.52% / -1.91% | 0.20 / -0.57 | -4.5% / -6.2% | 62 / 63 | none |

- The $75 list failed on Sharpe, worst fall (2020-22) and rounding, and beat 10 of
  16 random lists (bar: 12). A $75 position holds one share only while the price
  stays under $75, so a list chosen there soon outgrows it.
- The $37.50 list kept nearly every order but failed on return and Sharpe, and
  beat 7 of 16. It still spent only 82% / 76% of the money the engine asked for.
  In 2020 only six of the 100 most traded qualified: BAC, PFE, GE, SLB, F, GM.
- The 16 random lists had mean Sharpe from -0.53 to 0.45 (middle 0.05) and lost
  about half their buy orders. Today's pair scored 0.24.
- A lost order is counted each time the engine asked, so one missed entry can
  count several times.
- The typical order was 7.5% of the account, the position cap.

**Apple and Microsoft in whole shares.** At the 23 December 2026 closes ($342.43
and $460.21) one share fits a 7.5% position from about $4,600 and $6,100
(about £3,600 and £4,800 at 1.277 dollars to the pound). At one share, rounding
still loses much of each order. About five shares a position, roughly $23,000 and
$31,000, keeps the loss near a tenth (arithmetic, not replayed).

**Limits.** 23 of the 100 names in 2006 have no Yahoo history and were left out,
mostly companies since bought or closed, which flatters the cheap lists. The
replay checks stops daily for part and whole shares alike, so it does not measure
what a stop left at the broker is worth with the laptop off. 2009-17 and the
reserved years were not traded.

## R-15 — Per-trade cap 5% against 7.5%, re-measured, 2026-12-27

Main 958a498, pinned versions, after the rounding and daytime-stop fixes. Two variants, one run each.
Pass mark fixed before any result: worst fall shallower in at least 7 of 9 tuning cells and 9 of 13
foreign cases, mean yearly return at most 0.05 points lower. No HOLDOUT, no 2023 onward. Each pair is
7.5%, then 5%.

| set | return a year | mean worst fall | fall shallower | Sharpe | return per unit of fall |
|---|---|---|---|---|---|
| 9 tuning cells | +0.23%, +0.19% | -3.85%, -3.07% | 8 of 9 | 0.12, 0.16 | 0.059, 0.062 |
| the 8 where no breaker latched | +0.45%, +0.27% | -3.46%, -2.46% | 8 of 8 | 0.19, 0.18 | 0.129, 0.108 |
| 13 foreign cases, pounds, over cash | -0.09%, -0.06% | -0.56%, -0.35% | 13 of 13 | -0.24, -0.24 | -0.168, -0.170 |
| 12 lists of 20 random S&P stocks (shown, not judged) | -0.43%, -0.25% | -6.62%, -4.81% | 12 of 12 | -0.16, -0.11 | -0.065, -0.052 |

- **It meets the mark, but only because of one cell.** In stocks 2020-22 the 7.5% run lost 3.61% on
  24 February 2020, the daily breaker latched, and it stopped at 13 trades; the 5% run made 188.
  Without that cell 5% earns 0.18 points a year less, beyond the 0.05 allowed.
- The breaker latched in 1 of 34 runs at 7.5% and in none at 5%.
- Where the engine makes money 5% makes less; where it loses 5% loses less. That is scale, not skill.
- On the random lists 5% made more trades (1,554 against 1,447). The cause was not traced.

**Verdict: less risk for less money, not a better engine.** The default stays 7.5%; the size of fall to
accept is Alfie's choice. Script and full tables: project files `research/cap-retest/`.

## R-16 — How fragile the engine's decisions are, and a dividend fault in its stops, 2026-12-27

A test of the measuring stick, not a search for profit. The TUNE window (2001-03 to 2008-12, AAPL,
MSFT, IBM, GOOG; main c1f2a6d, `requirements/dev.lock`) was replayed 109 times in all, mostly under
changes that should not matter. Unchanged it scores Sharpe 0.55, +1.27% a year, worst fall -4.42%, 105 trades.
The loss breaker never paused trading in any run.

| Change | Runs | Sharpe, lowest to highest (sd) | Yearly return, % (sd) | Worst fall, % (sd) | Orders that differ, mean |
|---|---|---|---|---|---|
| Each stock's prices times a constant, 0.8 to 1 | 20 | 0.552 to 0.552 (0) | 1.27 (0) | -4.42 (0) | 0 |
| Start 1 to 20 trading days later | 20 | 0.552 to 0.555 (0.001) | 1.27 to 1.28 (0.004) | -4.42 (0) | 0 |
| Every price nudged by up to 1 bp | 20 | 0.552 to 0.630 (0.025) | 1.27 to 1.46 (0.06) | -4.42 to -3.81 (0.25) | 9 of 210 |
| 260 to 393 bars of history, not 400 | 20 | 0.433 to 0.573 (0.037) | 0.93 to 1.31 (0.09) | -4.65 to -3.91 (0.13) | 12 |
| Undo the price file's rounding to whole cents | 20 | 0.535 to 0.726 (0.058) | 1.23 to 1.68 (0.14) | -4.43 to -3.61 (0.32) | 39 |

- **Smallest difference to believe.** The last row was added after the 1 bp runs: the file stores the
  adjusted close in cents, so AAPL's can be out by 14 bp on a typical day, more than the nudge asked
  for. It is the real measuring error on TUNE. One run against one run needs a gap of about **0.16 in
  Sharpe, 0.4 points of yearly return and 0.9 points of worst fall** (2.8 sd: 95%, with error in both).
  The lowest and highest of 20 runs were 0.19 apart. Averaging both sides over the same 20 nudges
  should shrink this a lot, so future engine tests should do that. This is error in the measurement
  only. Whether eight years stand for the next eight is a separate and larger doubt.
- **The fault: dividends set off stops.** The engine's price history is restated for each dividend, but
  its saved stop, target and high mark stayed in the prices of the day they were set. The replay above
  uses restated prices throughout, so it never showed this. A replay in the prices a live account sees,
  with history restated as Yahoo does on each ex-date, sold MSFT on 15 Nov 2004 because it paid $3 a
  share, bought it back the same day, and changed 8 orders in all. That run happened to score higher
  (0.58), which means nothing.
- **Fixed:** `DividendStops` (portfolio/dividends.py) takes each dividend off the saved levels once, on
  the ex-date, before any price is checked. This is what FINRA rule 5330 has brokers do to resting
  sell stops. With it the live-price replay makes every signal and order of the plain one on the same
  day (Sharpe 0.552). The TUNE score itself does not change. An amount of 25% or more of the stop is
  refused with an alert, and a dividend Yahoo lists late leaves the stop too tight until it appears.
- **Yahoo does not restate volume for dividends,** the bench does. That moved confidence by up to 0.014
  and no order.
- **Other flips are close calls, not faults.** In five nudged runs 398 signals appeared, vanished or
  moved by over 0.1. In 56% on-balance volume crossed its average: it counts a whole day's volume as
  buying or selling on the sign of the price change, and on 65 stock-days the price did not
  change at all. In 24% the score only
  crossed its 0.15 minimum, or the weights moved. In 16% ADX crossed 20, which switches the whole trend
  score on or off. There were no ties made by rounding. Nothing was changed.
- **Short histories have no high-volatility check.** It needs 272 bars; below that the value is missing
  and the check silently says "not volatile". At 260 and 267 bars none of the 420 high-volatility
  signals was labelled so, and 64 to 76 orders changed. Live asks for 400 bars, so this concerns only
  stocks listed for under 13 months. Reported, not changed: it would alter which trades are taken.
- Runs: the baseline twice, 100 in the table and 7 dividend replays. None was a candidate, so none
  counts towards luck. No reserved year was opened.

## MW-01 — Thirteen market-wide warning signs, 2026-12-29

Question: does anything about the whole market say when to be out of US shares? This is the
market-warnings lane of S-01, with its three waiting rows finished. Twelve ideas (13 settings), with directions and pass marks written down first. Scripts:
`research/experiments/warnings/`. A sign read after the close takes SPY out from the next open for
one day. The effect is SPY's mean daily return on warned days less other days, so a useful sign is
negative. Returns are scored in the tuning years only (to 2008, and 2019-22). To have a history to
compare with at the start of 2019, the signs also read some reserved years: 2018 for the daily
series and 2015 to 2018 for futures positions. No returns were scored there. p comes from 5,000
random shifts of the dates that keep the sign's streaks.

| Sign | to 2008, bp a day | 2019-22 | p |
|---|---:|---:|---:|
| Investment-grade bonds lag Treasuries (LQD/IEF under 50 days) | -0.7 | 4.4 | 0.56 |
| High-yield bonds lag Treasuries (HYG/IEF, from 2007) | -11.7 | 4.3 | 0.47 |
| VIX above 3-month VIX (from 2006) | -0.9 | 4.8 | 0.49 |
| Bond-market volatility (MOVE) above 50 days | 3.3 | -9.5 | 0.32 |
| SKEW in the top fifth of its year | 0.7 | 4.0 | 0.65 |
| VVIX in the top fifth of its year (from 2008) | -30.2 | 6.7 | 0.40 |
| Copper/gold under 50 days | -4.4 | 5.4 | 0.39 |
| AUD/JPY under 50 days | -3.8 | 8.3 | 0.59 |
| Utilities beat SPY over 20 days | 9.6 | -17.7 | 0.52 |
| Banks lag SPY | 5.0 | -6.3 | 0.60 |
| Baa yield less 10-year Treasury above 50 days | -4.0 | 9.5 | 0.50 |
| Futures speculators unusually long (CFTC, 3 years) | -6.3 | -5.9 | 0.10 |
| Equity put/call ratio unusually low (from late 2007) | 87.6 | -0.8 | 0.56 |

**Result: no sign passed, and none was tried in the engine.** Eleven of the 13 changed direction
between the two periods, and SKEW pointed the wrong way in both. Futures positioning was the only
one with the expected direction in both, and it held with an extra day of lag (-6.7), but about one
random sign in ten would do as well. It is a lead for unseen years, not a finding.

The test finds a planted sign and passes random ones 4.5% of the time at the 5% line. It could only
notice effects of about 7 to 9 bp a day (15 to 17 for the shortest histories), so weaker warnings
may exist. SKEW, VVIX and part of VIX3M were back-filled by Cboe before those indices were launched.

## P-01 — Is the real-money test fair, and can it be passed? 2026-12-30

Script: `research/experiments/proof/pass_rate.py`. It runs the test's own functions on a replay of
today's engine (AAPL, MSFT) over 2001-08 and 2020-22, then on made-up engines of known skill. No
reserved year was read, and nothing in the engine was changed or tuned.

**Fault corrected.** The cash and fund-mix comparisons earned interest on their cash; the engine's
idle cash (about 95% of the account) earned none. It now earns the T-bill fund's return on the paper
sweep's terms. Counting interest also weakened the dollar check, which compared totals only: with a
falling pound, an engine with no skill passed at some monthly check within five years in 3% of
tries (4% at four times the size). So that check now needs a gap beyond luck as well, which brings
it back to 0% (1.5% at four times the size, as before the change). Position sizes,
the 252 days, the 20 trades and the 95% intervals are unchanged.

| Replay, a year | Trading | With interest | US T-bills | In shares | Orders |
|---|---:|---:|---:|---:|---:|
| 2001-08 | +1.21% | +3.55% | +2.59% | 3.6% | 14.9 |
| 2020-22 | +0.20% | +0.87% | +0.75% | 5.0% | 21.4 |

So trading added about 1.0 point a year over T-bills in 2001-08 (95% interval -0.3 to +2.2) and 0.1
in 2020-22 (-2.1 to +2.0). Neither is beyond luck. **No start month passed**, before or after, over
one, two or five years (105, 81 and 34 overlapping starts).

**Made-up engines** (150 tries each; the engine's own daily pattern with its average set to give the
Sharpe over cash; shares 5% a year over cash, US rate 3.6%, Bank Rate 4%). Chance of passing every
money check, now:

| Sharpe over cash | Size | After 1 year | 3 years | 10 years |
|---|---|---:|---:|---:|
| 0.44 (this engine, 1994-2022) | today's | 0% | 0% | 0% |
| 2.0 (outstanding) | today's | 1% | 3% | 4% |
| 0.44 | four times | 1% | 2% | 1% |
| 2.0 | four times | 17% | 40% | 90% |
| 0.44 | today's, pound held still | 5% | 2% | 2% |
| 2.0 | today's, pound held still | 28% | 75% | 99% |

Two separate reasons it stays locked:

1. **The pound hides the trading.** The account is in dollars and barely invested, so its value in
   pounds is mostly the exchange rate. That also sets the "same worst fall": in 2001-08 the engine
   was matched against a mix with 56% in shares while holding 3.6% itself. Even an outstanding
   engine of this size would almost never pass.
2. **The engine has not shown an edge.** With the pound held still it still passes about 2% of the
   time. Being four times larger does not help: size scales the gain and the noise together.

The 20-trade minimum is not a barrier. It takes about 16 months at 15 orders a year, and the record
has no end date.

**Verdict: the test is now fair about cash, and still very unlikely to be passed.** Leaving the
exchange rate out would let a good engine through, but it would show trading skill and not that the
owner ends up with more pounds, so it lowers the bar and is the owner's choice. It would not unlock
this engine. The dollar check is the one to watch for whether trading itself works.
