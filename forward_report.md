# Forward paper record

## Is the engine ahead?

1 trading days, 0 trades so far.
The engine has not traded yet, so there is nothing to judge.
- **Behind** an index fund plus cash with the same worst drop (100% in the index): engine +0.00%, other +0.42%. Too early to say: 1 trading days, at least 40 needed.
- **Behind** holding the index only above its 200-day average: engine +0.00%, other +0.42%. Too early to say: 1 trading days, at least 40 needed.
- **Ahead of** leaving the money in T-bills: engine +0.00%, other -0.01%. Too early to say: 1 trading days, at least 40 needed.

## In pounds

The account is in dollars, so these include the exchange rate.

- **Level with** cash in a UK account at Bank Rate: engine +0.02%, other +0.01%. Too early to say: 1 trading days, at least 40 needed.
- **Behind** an S&P 500 fund in pounds plus that cash, with the same worst drop (100% in the fund): engine +0.02%, other +0.44%. Too early to say: 1 trading days, at least 40 needed.

## With interest on idle cash

Interest is not trading profit. It is shown here only, and no score, comparison or proof on this page counts it.

- Trading alone: +0.00%
- Interest on idle cash: -0.01% (95% of the account on average, at the T-bill fund's return after costs)
- Together: -0.01%, over 1 trading days. All of it in T-bills: -0.01%

The built-in paper account pays this. Alpaca's paper account does not, and it is not confirmed that a UK customer can get it at Alpaca.

## Lists on trial

Followed by the same engine, for the record only: never traded, not scored below and no part of the real-money proof. Dollar returns.

- `wide` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): +0.00% from 2026-12-24 to 2026-12-24, 1 days recorded. Champion over the same dates: +0.00%.
- `wide_calm` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): +0.00% from 2026-12-24 to 2026-12-24, 1 days recorded. Champion over the same dates: +0.00%.
- `spread` (DBC, EEM, EFA, GLD, IEF, SPY, TLT, VNQ): +0.00% from 2026-12-24 to 2026-12-24, 1 days recorded. Champion over the same dates: +0.00%.
- Too early to judge `wide_calm` against `wide`: 0 of 252 paired days, 2 of 100 buys by `wide`; the VIX rule allowed buying on 1 of 1 days.

## Details

2026-12-23 to 2026-12-24. Sessions with no record: 0. Records written too late (orders ignored): 0. Prices: yfinance.
Audit head: `453068d9f769e54d6d8d041f96a39c02b551491e4fe8ee619909107359c21e06`

Intervals are 95%. Sharpe is measured over T-bills.

| Arm | Days | Return | Yearly return (95%) | Worst fall | Worst fall (95%) | Sharpe | Sharpe (95%) | Trades | Invested |
|---|---|---|---|---|---|---|---|---|---|
| champion | 1 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| ma_cross_20_50 | 1 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| rsi_reversion_14 | 1 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| sixty_forty | 1 | +0.22% | - | +0.00% | - | - | - | 2 | 100% |
| sma_trend_200 | 1 | +0.06% | - | +0.00% | - | - | - | 2 | 15% |
| spy | 1 | +0.42% | - | +0.00% | - | - | - | 1 | 100% |
| tbill | 1 | -0.01% | - | -0.01% | - | - | - | 1 | 100% |
| trend_200 | 1 | +0.42% | - | +0.00% | - | - | - | 1 | 100% |
| tsmom_12_1 | 1 | +0.04% | - | +0.00% | - | - | - | 1 | 8% |

## What this shows

- champion: too few days (1) to say anything.
- ma_cross_20_50: too few days (1) to say anything.
- rsi_reversion_14: too few days (1) to say anything.
- sma_trend_200: too few days (1) to say anything.
- tsmom_12_1: too few days (1) to say anything.
- Fills are modelled (next open plus costs). Idle cash in engine arms earns nothing in every figure except the section on interest.
