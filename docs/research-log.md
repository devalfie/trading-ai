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
