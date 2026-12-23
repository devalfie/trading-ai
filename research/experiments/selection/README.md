# Which stocks to hold: monthly rotation (2026-12-23)

**Result: rejected.** The best rule on the tuning years lost to SPY, to an
equal-weight pool and to the median random pick in both unseen windows.

`study.py` ranks that day's S&P 500 members at each month end, buys the picks in
equal weight at the next open and pays 7 bps a side. It is its own simulator, not
the engine: no stops, position caps, sector caps or drawdown breaker.

56 variants were tried: 7 signals (12-1 and 6-1 month momentum, nearness to the
52-week high, price over 200-day average, low volatility, momentum over
volatility, 1-month reversal), times 10 or 30 names, times all members or the 100
most traded, times with or without cash while SPY is under its 200-day average.
The rule for choosing one (highest lower-window Sharpe among those beating SPY
and the pool in both windows) was in the script before the first run. 21 passed.

Chosen: the 10 names nearest their 52-week high, with the SPY filter.

| Sharpe (CAGR, max drawdown) | chosen rule | SPY | pool | random 10, same filter (median Sharpe) |
|---|---|---|---|---|
| tuning 2006-08 | 0.81 (+10%, -11%) | -0.32 (-11%, -52%) | -0.33 (-13%, -58%) | 0.29 |
| tuning 2020-22 | 0.93 (+14%, -13%) | 0.42 (+8%, -34%) | 0.47 (+10%, -40%) | 0.48 |
| unseen 2009-02 to 2012-09 | 0.60 (+8%, -19%) | 0.90 (+18%, -22%) | 1.03 (+25%, -25%) | 0.75 |
| unseen 2013-02 to 2017-11 | 0.59 (+7%, -26%) | 1.17 (+14%, -13%) | 1.03 (+13%, -18%) | 0.74 |

- One holdout run, logged beforehand in the project's `bench/holdout-log.md`.
- On the tuning years the rule sat at about the 95th percentile or better of
  random picks, which is what the best of 56 tries looks like by luck.
- Most of the tuning gain over SPY came from the 200-day filter in 2008. In
  2009-2017 the filter lowered Sharpe: the filtered pool scored 0.89 and 0.95
  against 1.03 and 1.03.
- Members with no prices (mostly bought or failed firms) are missing, which
  flatters the pool and the picks, not SPY. Cash earns nothing.

Reproduce: `python research/experiments/selection/study.py tune`.
