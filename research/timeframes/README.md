# Trading timeframes side by side (23 December 2026)

The engine's live signal replayed on 1, 5, 10, 30 and 60-minute and daily bars.

> **Superseded in part, 24 December 2026.** The tables below were made with a replay that sold on
> stop-losses only at a bar's close. The live loop sells when a stop is touched, and the replay now
> does too (research log L-01). Daily bars come out lower than shown here. Use the next section.

## Re-run with stops counted during the bar (24 December 2026)

2019-2022, costs 1.8 bp a side, nothing tuned. "Old" is the old method on today's data and code
(`TRADING_EXIT_CHECK_SECONDS=0`). Daily bars here are Yahoo's, not Alpaca's, so "old" differs a
little from the table below. 60-minute could only be re-run on SPY and QQQ: minute data for the
other four names is no longer kept.

| | old: return / worst drop / Sharpe | corrected: return / worst drop / Sharpe |
|---|---|---|
| Daily, six names | +9.4% / -4.8% / 0.71 | +6.4% / -4.0% / 0.54 |
| Daily, SPY and QQQ | +1.3% / -1.3% / 0.34 | 0.0% / -1.6% / 0.00 |
| 60 min, SPY and QQQ | +0.6% / -1.6% / 0.20 | +0.6% / -1.4% / 0.22 |

At the scoreboard's costs (7 bp a side) the corrected figures are +5.6% (daily, six), -0.3%
(daily, two) and -0.6% (60 min, two).

**What still holds:** keep daily bars, because nothing shows 60-minute doing better and it trades
about five times as often. **What no longer holds:** that daily clearly earns more than 60-minute.
On the two funds they cannot be told apart. 30, 10, 5 and 1-minute were not re-run.

**Verdict: stay on daily bars.** 1 and 5-minute trading lose money. 30 and 60-minute trading
come close to daily on risk, but earn less, stop working at a much lower cost, and their
results swung widely with a setting that should not matter much.

## How it was tested

- AAPL, MSFT, IBM, GOOG, SPY, QQQ, 2019-2022 (tuning years only), Alpaca full-market (SIP)
  bars, regular hours, split and dividend adjusted.
- Today's engine and risk limits, no short selling. Signals on finished bars, fills at the
  next bar's open. Positions are held overnight, as the engine does now.
- Costs: measured half spread (24 sampled days) plus 0.01% slippage, per side. That averages
  about 0.018% per side, or 1.8 basis points (bp).
- 400 bars of history on every timeframe.
- 1-minute covers 2021-2022 only, to save computing time.

## 2019-2022, after costs

| Bars | Return | Worst drop | Sharpe | Trades | Win rate | Return before costs | Cost limit per side |
|---|---|---|---|---|---|---|---|
| Daily | +10.7% | 4.6% | 0.84 | 104 | 53% | +11.1% | 70 bp |
| 60 min | +7.2% | 2.5% | 0.80 | 439 | 48% | +8.3% | 12.5 bp |
| 30 min | +7.3% | 2.7% | 0.77 | 768 | 46% | +9.3% | 8 bp |
| 10 min | +3.1% | 2.5% | 0.35 | 1,614 | 43% | +7.4% | 3 bp |
| 5 min | -7.7% | 8.3% | -0.78 | 2,904 | 40% | 0.0% | none |
| Just holding all six | +112% | 31% | 0.84 | | | | |

"Cost limit" is the cost per side at which the profit is gone.

## 2021-2022, after costs (includes 1-minute)

| Bars | Return | Worst drop | Sharpe | Trades | Win rate | Return before costs | Cost limit per side |
|---|---|---|---|---|---|---|---|
| Daily | +1.1% | 3.1% | 0.23 | 44 | 45% | +1.4% | 20 bp |
| 60 min | +1.7% | 2.6% | 0.43 | 173 | 45% | +2.2% | 8 bp |
| 30 min | +2.8% | 1.5% | 0.65 | 308 | 45% | +3.6% | 7.6 bp |
| 10 min | +0.1% | 2.3% | 0.02 | 721 | 43% | +2.0% | 1.8 bp |
| 5 min | -3.6% | 3.9% | -0.69 | 1,328 | 40% | 0.0% | none |
| 1 min | -10.7% | 11.1% | -2.38 | 6,101 | 39% | +5.9% | 0.6 bp |
| Just holding all six | +3.9% | 28% | 0.20 | | | | |

The order of daily, 60 and 30 minutes changes between the two periods. Over four years a
Sharpe ratio is only good to about ±0.5, so those three cannot be told apart. In 2022 alone
daily lost 2.5%, 60 min lost 1.8%, 30 min broke even and simply holding lost 22%.

## Why the returns are so much smaller than holding

The engine had only about 10% of the money invested on daily, 30 and 60 minutes (less on
faster bars). Holding only that much of the six (the rest in cash) would have made +13% with
a 7.9% drop (Sharpe 0.61), against daily's +10.7% with 4.6%. Cash interest is not counted
on either side.

## What each is like to use, on $1,000

| Bars | Trades a week | Typical time held | Profit, 4 years | Regulatory fees a year |
|---|---|---|---|---|
| Daily | 0.5 | 2-3 weeks | about +$107 | $0.60 |
| 60 min | 2 | 4 days | about +$72 | $1.70 |
| 30 min | 4 | 2 days | about +$73 | $2.30 |
| 10 min | 8 | under a day | about +$31 | $3.00 |
| 5 min | 14 | 2 hours | about -$77 | $3.60 |
| 1 min | 59 | 20 minutes | about -$107 in 2 years | $4.80 |

Fees are on top of the profit column: Alpaca rounds each day's fee up to a cent
([fee schedule](https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf)).

## Mixing a slow signal with fast ones

- **Only buy on fast bars when the daily price is above its 50 or 200-day average.**
  On 60 min it made almost no difference over four years (+7.1% to +7.3% against +7.2%).
  On 30 min it made things worse. The 200-day filter on 60 min looked better in 2021-2022
  (+2.7% against +1.7%), but not over four years.
- **Keep daily signals and time the order better.** Compared with buying at the next open,
  waiting 30 or 60 minutes, buying at the day's average or close, or using a limit order all
  got a worse average price on buys (0.04% to 0.2% worse). Sells did a little better by
  waiting 30 minutes (0.1%, within chance). Not worth changing.

## Practical limits

- **Free price feed.** Live prices come from one exchange (IEX) only; the full market is
  free only when 15 minutes old. Limits are 200 requests a minute and 30 live symbols
  ([Alpaca](https://docs.alpaca.markets/us/docs/about-market-data-api)). In a 2022 replay,
  IEX bars changed the trades a lot: only 514 of 1,258 five-minute fills and 52 of 84 hourly
  fills matched the full-market ones. The tables above use the full market, so fast trading
  on the free feed would not look like them. Daily was not checked this way.
- **Frequent trading rules.** The $25,000 day-trader rule has been replaced by intraday
  margin rules ([FINRA](https://www.finra.org/compliance-tools/weekly-archive/04222026)).
  Alpaca accounts under $2,000 get no borrowing but can reuse sale money at once
  ([Alpaca](https://alpaca.markets/support/alpaca-cash-accounts)).
- **Delay.** Filling one minute later than tested changed the average price by less than
  0.01%, so delay is not the problem. Cost and weak signals are.
- **The app today.** `--timeframe` offers only 15m, 1h, 4h and 1d. 1, 5, 10 and 30-minute
  trading cannot be switched on. 15 and 4-hour bars were not tested here.

## Fragility warning

A first run accidentally gave the engine 160-180 bars of history on 30 and 60 minutes
instead of 400. 30 min then returned -0.7% instead of +7.3%, and 60 min +2.4% instead of
+7.2%. The live service asks for 60 days of intraday bars (about 290 hourly bars), which is
neither of these. Hourly trading should not be trusted until that is pinned down.

## Limits of this study

- These are tuning years; nothing here is an out-of-sample test.
- No setting was tuned for any timeframe. The engine's settings were chosen on daily bars.
- Six large, liquid names. Smaller shares cost much more to trade.
- Each symbol was replayed on its own and the results added. On daily bars this matched a
  single shared account fill for fill in count (208); it was not checked on faster bars.
- Costs are charged after the replay, so position sizes do not shrink as costs add up.

## Run it again

```bash
python scripts/timeframe_study.py run --data DIR --out RUNS --tf 60m            # cost-free replay
python scripts/timeframe_study.py run --data DIR --out RUNS --tf 60m --gate sma200
python scripts/timeframe_report.py --data DIR --runs RUNS --spreads spreads.json --out results.json
```

`DIR` holds `<SYM>_1m.pkl` (regular session) and `<SYM>_1d.pkl`. Price data is not committed.
All figures are in `results.json`.
