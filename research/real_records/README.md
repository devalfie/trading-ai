# Published timing rules, and what order costs and timing give up (23 December 2026)

## Result

- **No rule tested beats holding SPY on return.** The one candidate (hold SPY only around the turn of
  each month) failed its holdout run.
- **Costs take about a fifth of the engine's small return.** Filling a day later does not clearly
  cost anything. A limit order instead of a market order gains nothing measurable.
- **One bad day can end a replay.** The daily-loss breaker stays tripped until someone resumes it.

## Rules tested (`scripts/real_records_study.py`)

7 bps a side, idle cash in T-bills, price rules trade at the close after the signal. CAGR / Sharpe
over T-bills / worst drop. Tuning windows only.

| Rule | 2006-08 | 2020-22 |
|---|---|---|
| RSI-2 below 10, above 200-day | +3.0% / -0.11 / -5.5% | +5.0% / 0.64 / -5.3% |
| RSI-2 below 5, above 200-day | +3.2% / -0.11 / -3.4% | +2.4% / 0.32 / -6.2% |
| RSI-2 below 10, no trend filter | -1.4% / -0.28 / -26.8% | +1.5% / 0.14 / -25.5% |
| Buy weak close, sell strong close (IBS) | -2.9% / -0.25 / -33.5% | +10.4% / 0.67 / -23.7% |
| Volatility target 10% | -1.2% / -0.40 / -21.1% | +6.4% / 0.55 / -12.9% |
| Volatility target 15% | -4.2% / -0.49 / -29.8% | +6.2% / 0.43 / -18.2% |
| Volatility target 10% with 200-day filter | +1.5% / -0.25 / -8.8% | +6.0% / 0.64 / -9.8% |
| Volatility target 15% with 200-day filter | +0.1% / -0.37 / -12.3% | +6.2% / 0.53 / -15.1% |
| Turn of month, last 1 + first 3 days | -1.2% / -0.43 / -18.2% | +4.3% / 0.42 / -9.1% |
| Turn of month, last 4 + first 3 days | +8.6% / 0.38 / -14.4% | +7.9% / 0.58 / -9.5% |
| Sell in May | -1.1% / -0.19 / -29.9% | +1.9% / 0.16 / -33.7% |
| Overnight only | -27.8% / -2.51 / -61.3% | -25.0% / -1.64 / -57.9% |
| Intraday only | -37.4% / -2.19 / -76.8% | -28.5% / -1.89 / -63.6% |
| Buy and hold SPY | -11.6% / -0.46 / -51.8% | +7.9% / 0.40 / -33.7% |
| 60/40 SPY/IEF | -4.4% / -0.50 / -30.9% | +3.3% / 0.25 / -21.3% |
| T-bills | +3.7% / 0 / 0% | +0.7% / 0 / 0% |

- The IBS rule makes far more when filled at the very close that gave the signal (at 2 bps:
  +19% and +31% a year). A day later most of it is gone. The live loop decides on finished bars, so
  it cannot do the first.
- A 30-cell turn-of-month grid (last 1-6 days, first 1-5, `--grid`) was then searched. Last 4 +
  first 2 had the best mean Sharpe (0.65) and was fixed as the only candidate. 41 distinct
  variants in all.

### Holdout (one run, `--holdout`)

| | 2009-13 | 2013-17 |
|---|---|---|
| Turn of month, last 4 + first 2 | +4.9% / 0.48 / -13.2% | +2.9% / 0.45 / -9.3% |
| Buy and hold SPY | +14.5% / 0.76 / -27.1% | +14.3% / 1.16 / -13.0% |

Fails. Not proposed.

## Costs and timing (`scripts/cost_timing_study.py`)

The shipped engine, one change at a time, on tech-4 2001-08, ten ETFs 2006-08 and 2020-22, and 20
S&P 500 stocks 2006-08 and 2020-22. Mean yearly return:

| Change | All five windows | Without stocks 2020-22 |
|---|---|---|
| Scoreboard: 5 bps commission + 2 bps slippage, next open | +1.22% | +0.78% |
| No commission, 2 bps slippage (Alpaca charges none) | +1.40% | +0.97% |
| No costs at all | +1.48% | +1.06% |
| 5 + 10 bps | +0.93% | +0.45% |
| Fill at the decision close | +0.26% | +0.61% |
| Fill at the next close (what the live daily schedule does) | +0.11% | +0.71% |

- In stocks 2020-22 the two close-fill runs hit the 3% daily-loss breaker on 24 February 2020 and
  never traded again (26 orders against 94). That is the breaker, not fill timing, so read the
  right-hand column for timing. The replay has nobody to press Resume.
- A day limit at the decision close (market at the close if unfilled), re-priced on 820 orders:
  -1.9 bps an order against a market order at the open (standard error 2.7). No gain.
- Not measured: real bid-ask spreads and time of day within the session (daily bars only).

## Live records behind the rules

- Overnight: the NightShares ETFs that did exactly this
  [closed in 2023](https://www.bloomberg.com/news/articles/2023-07-19/-night-effect-funds-to-shut-down-with-overnight-returns-elusive).
- Turn of month: academic and backtest evidence. One recent
  [write-up](https://www.quantseeker.com/p/turn-of-the-month-strategies-do-they) finds the classic
  form largely gone over the past decade and the wider one much weaker.
- RSI-2 and IBS: practitioner backtests. I found no audited live record (not searched hard).
