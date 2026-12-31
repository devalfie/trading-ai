# Forward paper record

## Is the engine ahead?

5 trading days, 0 trades so far.
The engine has not traded yet, so there is nothing to judge.
- **Ahead of** an index fund plus cash with the same worst drop (2% in the index): engine +0.08%, other +0.04%. Too early to say: 5 trading days, at least 40 needed.
- **Ahead of** holding the index only above its 200-day average: engine +0.08%, other -1.33%. Too early to say: 5 trading days, at least 40 needed.
- **Level with** leaving the money in T-bills: engine +0.08%, other +0.08%. Too early to say: 5 trading days, at least 40 needed.

## In pounds

The account is in dollars, so these include the exchange rate.

- **Ahead of** cash in a UK account at Bank Rate: engine +0.75%, other +0.09%. Too early to say: 5 trading days, at least 40 needed.
- **Ahead of** an S&P 500 fund in pounds plus that cash, with the same worst drop (21% in the fund): engine +0.75%, other -0.18%. Too early to say: 5 trading days, at least 40 needed.

## With interest on idle cash

Interest is not trading profit. The comparisons above count it, because the cash they compare with earns interest too. The scores under Details leave it out.

- Trading alone: +0.00%
- Interest on idle cash: +0.08% (95% of the account on average, at the T-bill fund's return after costs)
- Together: +0.08%, over 5 trading days. All of it in T-bills: +0.08%

The built-in paper account pays this. Alpaca's paper account does not, and it is not confirmed that a UK customer can get it at Alpaca. If the real account does not pay it, the comparisons above flatter the engine.

## Lists on trial

Followed by the same engine, for the record only: never traded, not scored below and no part of the real-money proof. Dollar returns.

- `wide` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): -0.03% from 2026-12-24 to 2026-12-30, 4 days recorded. Champion over the same dates: +0.00%.
- `wide_calm` (AMZN, BE, CEG, COST, CVX, EQIX, FCX, GEV, GOOGL, JPM, LIN, LLY, META, MRNA, MU, NEE, NVDA, TSLA, V, WELL, WMT, XOM): -0.03% from 2026-12-24 to 2026-12-30, 4 days recorded. Champion over the same dates: +0.00%.
- `spread` (DBC, EEM, EFA, GLD, IEF, SPY, TLT, VNQ): +0.00% from 2026-12-24 to 2026-12-31, 5 days recorded. Champion over the same dates: +0.00%.
- Too early to judge `wide_calm` against `wide`: 3 of 252 paired days, 4 of 100 buys by `wide`; the VIX rule allowed buying on 4 of 4 days.

## Details

2026-12-23 to 2026-12-31. Sessions with no record: 0. Records written too late (orders ignored): 0. Prices: yfinance.
Audit head: `bae4a6a71bdc8798c75fc30bdd2b996c48ff91e913cd4e659be1149a406d5e71`

Intervals are 95%. Sharpe is measured over T-bills.

| Arm | Days | Return | Yearly return (95%) | Worst fall | Worst fall (95%) | Sharpe | Sharpe (95%) | Trades | Invested |
|---|---|---|---|---|---|---|---|---|---|
| champion | 5 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| ma_cross_20_50 | 5 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| rsi_reversion_14 | 5 | +0.00% | - | +0.00% | - | - | - | 0 | 0% |
| sixty_forty | 5 | -1.55% | - | -1.76% | - | - | - | 2 | 100% |
| sma_trend_200 | 5 | -0.28% | - | -0.33% | - | - | - | 2 | 15% |
| spy | 5 | -1.86% | - | -2.27% | - | - | - | 1 | 100% |
| tbill | 5 | +0.08% | - | -0.01% | - | - | - | 1 | 100% |
| trend_200 | 5 | -1.33% | - | -1.74% | - | - | - | 3 | 100% |
| tsmom_12_1 | 5 | -0.14% | - | -0.18% | - | - | - | 1 | 7% |

## What this shows

- champion: too few days (5) to say anything.
- ma_cross_20_50: too few days (5) to say anything.
- rsi_reversion_14: too few days (5) to say anything.
- sma_trend_200: too few days (5) to say anything.
- tsmom_12_1: too few days (5) to say anything.
- Fills are modelled (next open plus costs). Idle cash in engine arms earns nothing in the table and gaps under Details.
