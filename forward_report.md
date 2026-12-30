# Forward paper record

## Is the engine ahead?

3 trading days, 0 trades so far.
The engine has not traded yet, so there is nothing to judge.
- **Level with** an index fund plus cash with the same worst drop (4% in the index): engine +0.01%, other +0.00%. Too early to say: 3 trading days, at least 40 needed.
- **Ahead of** holding the index only above its 200-day average: engine +0.01%, other -0.12%. Too early to say: 3 trading days, at least 40 needed.
- **Level with** leaving the money in T-bills: engine +0.01%, other +0.01%. Too early to say: 3 trading days, at least 40 needed.

## In pounds

The account is in dollars, so these include the exchange rate.

- **Ahead of** cash in a UK account at Bank Rate: engine +0.18%, other +0.07%. Too early to say: 3 trading days, at least 40 needed.
- **Ahead of** an S&P 500 fund in pounds plus that cash, with the same worst drop (59% in the fund): engine +0.18%, other +0.06%. Too early to say: 3 trading days, at least 40 needed.

## With interest on idle cash

Interest is not trading profit. The comparisons above count it, because the cash they compare with earns interest too. The scores under Details leave it out.

- Trading alone: +0.00%
- Interest on idle cash: +0.01% (95% of the account on average, at the T-bill fund's return after costs)
- Together: +0.01%, over 3 trading days. All of it in T-bills: +0.01%

The built-in paper account pays this. Alpaca's paper account does not, and it is not confirmed that a UK customer can get it at Alpaca. If the real account does not pay it, the comparisons above flatter the engine.

## Lists on trial

Followed by the same engine, for the record only: never traded, not scored below and no part of the real-money proof. Dollar returns.

- `wide` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): -0.11% from 2026-12-24 to 2026-12-29, 3 days recorded. Champion over the same dates: +0.00%.
- `wide_calm` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): -0.11% from 2026-12-24 to 2026-12-29, 3 days recorded. Champion over the same dates: +0.00%.
- `spread` (DBC, EEM, EFA, GLD, IEF, SPY, TLT, VNQ): +0.00% from 2026-12-24 to 2026-12-29, 3 days recorded. Champion over the same dates: +0.00%.
- Too early to judge `wide_calm` against `wide`: 2 of 252 paired days, 4 of 100 buys by `wide`; the VIX rule allowed buying on 3 of 3 days.

## Details

2026-12-23 to 2026-12-29. Sessions with no record: 0. Records written too late (orders ignored): 0. Prices: yfinance.
Audit head: `e639a879179207b6d8b4086b364aad365422cba22ae0f4a731e83eba8cef70b4`

Intervals are 95%. Sharpe is measured over T-bills.

| Arm | Days | Return | Yearly return (95%) | Worst fall | Worst fall (95%) | Sharpe | Sharpe (95%) | Trades | Invested |
|---|---|---|---|---|---|---|---|---|---|
| champion | 3 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| ma_cross_20_50 | 3 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| rsi_reversion_14 | 3 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| sixty_forty | 3 | -0.17% | - | -0.38% | - | - | - | 2 | 100% |
| sma_trend_200 | 3 | -0.07% | - | -0.13% | - | - | - | 2 | 15% |
| spy | 3 | -0.12% | - | -0.53% | - | - | - | 1 | 100% |
| tbill | 3 | +0.01% | - | -0.01% | - | - | - | 1 | 100% |
| trend_200 | 3 | -0.12% | - | -0.53% | - | - | - | 1 | 100% |
| tsmom_12_1 | 3 | -0.01% | - | -0.05% | - | - | - | 1 | 8% |

## What this shows

- champion: too few days (3) to say anything.
- ma_cross_20_50: too few days (3) to say anything.
- rsi_reversion_14: too few days (3) to say anything.
- sma_trend_200: too few days (3) to say anything.
- tsmom_12_1: too few days (3) to say anything.
- Fills are modelled (next open plus costs). Idle cash in engine arms earns nothing in the table and gaps under Details.
