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

## Dip buying filled at the close (`scripts/close_fill_study.py`)

The IBS rule (buy when the close is in the bottom fifth of the day's range, sell in the top fifth) on
one-minute SPY and QQQ bars, 2019-22, at 2 bps a side:

| | SPY CAGR / worst drop | QQQ CAGR / worst drop |
|---|---|---|
| Filled at the signal close (ideal) | +28.2% / -10.8% | +33.7% / -11.7% |
| Decided 15:45 New York, filled at the close | +20.2% / -11.6% | +26.0% / -12.6% |
| A day later (what the live loop does) | +15.3% / -23.7% | +8.6% / -21.6% |
| Buy and hold | +10.2% / -33.8% | +11.9% / -35.0% |

RSI-2 (below 10, above the 200-day average) was run the same three ways and did not come close to
holding:

| | SPY CAGR / worst drop | QQQ CAGR / worst drop |
|---|---|---|
| Filled at the signal close | +5.2% / -8.2% | +4.3% / -8.2% |
| Decided 15:45, filled at the close | +4.8% / -11.5% | +3.0% / -10.8% |
| A day later | +3.6% / -7.0% | +2.9% / -8.2% |

**Holdout, one run** (half SPY, half QQQ, daily bars, so filled at the signal close: the best case).
In pounds against UK Bank Rate, which averaged 0.5%:

| 7 bps a side | Dollars CAGR / Sharpe / drop | Pounds CAGR |
|---|---|---|
| 2009-13 rule | +11.9% / 0.86 / -13.1% | +10.4% |
| 2009-13 buy and hold | +18.6% / 0.93 / -22.6% | +17.0% |
| 2013-17 rule | +7.0% / 0.81 / -10.7% | +10.1% |
| 2013-17 buy and hold | +17.5% / 1.30 / -14.3% | +20.9% |

- Pass rule fixed beforehand: beat holding on Sharpe in both periods and beat Bank Rate. It beat Bank
  Rate and **did not beat holding**. At 2 bps it won 2009-13 (1.06 against 0.93) and lost 2013-17
  (1.09 against 1.30).
- 2019-22 flatters it. It trades far more than holding, which matters for UK capital gains tax.
- Not checked: whether a UK account can buy SPY or QQQ, or what currency conversion costs.

## Waiting for Resume (`scripts/auto_resume_study.py`)

The engine on nine tuning and crisis windows, each with next-open and next-close fills. The circuit
breaker tripped in 2 of the 18 replays, both on 20 stocks in 2020-22.

| Fills | Resume | Yearly return | Worst drop |
|---|---|---|---|
| Next open | never | +2.98% | -7.8% |
| Next open | after 1 or 5 days | +1.49% | -10.4% |
| Next open | after 20 days | +1.26% | -10.1% |
| Next close | never | -2.28% | -8.9% |
| Next close | after 1 or 5 days | +0.39% | -10.0% |
| Next close | after 20 days | -0.18% | -9.8% |

- **Auto-resume does not reliably pay.** It helped in one case, hurt in the other, and deepened the
  worst drop in both. Keep waiting for Resume.
- Two events are far too few to settle this. The 20-day runs placed many more orders (334-344
  against about 143), which I have not explained.
- Returns are in dollars. The pound moved enough over 2020-22 to add about 2.6 points a year to a
  dollar account for a UK holder, more than the engine's own return.

## Trying to break the dip result (`scripts/dip_break_study.py`)

The same IBS rule, nothing tuned, on years and markets it had not been run on. The cells and the pass
rule were fixed before the first run: a cell works if, at 7 bps a side and filled at the signal close
(the best case), it beats UK Bank Rate in pounds and fewer than 5% of random timings with the same
holding spells do as well. Survives if 8 of 12 work.

| Cell | Rule, £ a year | Bank Rate | Buy and hold | Rule's worst drop | Luck p | Works |
|---|---|---|---|---|---|---|
| SPY 1993-2000 | +10.5% | 6.3% | +16.0% | -18% | 0.04 | yes |
| SPY 2001-04 | -4.0% | 4.4% | -7.0% | -31% | 0.09 | no |
| QQQ 1999-2004 | +10.4% | 4.8% | -7.7% | -53% | 0.02 | yes |
| FTSE index 1993-2007 | -0.2% | 5.5% | +5.6% | -45% | 0.58 | no |
| FTSE index 2008-22 | -2.2% | 0.8% | +1.0% | -50% | 0.27 | no |
| ISF.L (London FTSE fund) 2009-22 | -5.6% | 0.5% | +4.1% | -63% | 0.92 | no |
| DAX 1999-2007 | -5.8% | 4.9% | +6.5% | -67% | 0.86 | no |
| DAX 2008-22 | -4.8% | 0.8% | +4.6% | -57% | 0.87 | no |
| EXS1.DE (DAX fund) 2009-22 | -5.4% | 0.5% | +7.7% | -63% | 0.94 | no |
| Nikkei 1993-2007 | +2.1% | 5.5% | -0.7% | -41% | 0.01 | no |
| Nikkei 2008-22 | +3.9% | 0.8% | +5.7% | -33% | 0.08 | no |
| 1321.T (Nikkei fund) 2009-22 | +5.8% | 0.5% | +8.0% | -36% | 0.01 | yes |

- **Dropped: 3 of 12 work** (1 of 12 with next-day fills). At 2 bps a side London and Germany still
  lose to cash or barely move.
- What holds up is narrow: US shares before 2001 and the Nasdaq around the 2000 crash.
- Data: Yahoo daily prices. Yahoo's adjusted series for 1321.T goes negative, so it uses raw prices
  without dividends (the first run showed no number for that cell). FTSE and Nikkei are price indices.
  Some DAX bars have high equal to low.

**Could it be run from the UK?** Not in a form worth running.
- A London-listed fund can be bought by anyone, but the rule loses on the one tested (ISF.L). A London
  fund tracking US shares closes at 11:30 New York time, so it cannot trade the US close the rule uses.
- SPY and QQQ need a broker that sells US ETFs to UK retail customers and allows API orders. Our
  earlier notes say Alpaca does (no ISA; not confirmed on a real UK account). Trading 212's API terms
  ban automated trading. Interactive Brokers has an API and an ISA, but UK retail customers generally
  cannot buy US-listed ETFs there.
- Outside an ISA the frequent trades are taxable, and a US ETF without HMRC reporting status has its
  gains taxed as income. Check each fund first. None of this is tax advice.
