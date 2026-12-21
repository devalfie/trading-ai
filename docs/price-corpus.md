# Real-price corpus

Real daily prices for backtests, so an engine change is not judged on four tech
stocks alone. The code and the checksums are in this repository. The prices are
not: they come from third parties and this repository is public. They live in
`/mnt/project-files/research/data/` (or wherever `TRADING_CORPUS_DIR` points).

## What is in it

| Group | Contents | Dates | Use |
|---|---|---|---|
| `etf_2005` | 28 broad ETFs: indices, bonds, commodities, US sectors | 2005-02 to 2017-11 | tune on 2005-2008 only |
| `etf_2019` | 27 of them (no HYG) | 2019-01 to 2022-12 | tuning, 2020 and 2022 falls |
| `stocks_2005` | S&P 500 members, including later failures | 2005-01 to 2012-09 | tune on 2005-2008 only |
| `stocks_2012` | S&P 500 members | 2012-01 to 2017-11 | not for tuning |
| `stocks_2019` | S&P 500 members | 2019-01 to 2022-12 | tuning |
| `vault_etf_2023`, `vault_stocks_2023` | the same funds and index | 2023-01 to 2026-08 | **final test only** |

There are no fund or stock bars for 2017-11 to 2018-12. The engine needs about
260 bars to warm up, so trading can start around 2006-03 and 2020-02.

**Do not tune on 2009-2017, whatever the symbol.** Those are the same years as
the bench's HOLDOUT and HOLDOUT2, so tuning there weakens them. The loader does
not block these years; stop your window at 2008-12-31. The vault is opened only
by the conductor, once per candidate that has already passed HOLDOUT.

## Using it

```python
from trading_ai.research.data import load, universe

prices = load("etf_2005", ["SPY", "TLT", "GLD"])      # {symbol: adjusted OHLCV, UTC index}

uni = universe("stocks_2005", "2008-06-02", 20)       # picked with only what was known then
prices = load("stocks_2005", uni.symbols)
uni.coverage, uni.missing                             # the part of the index we have no prices for
```

`universe` takes the most traded members, or `method="random", seed=1` for a
sample with less large-company bias. To pick stocks for the vault, use
`universe("stocks_2019", "2023-01-03", n)`, which reads no vault prices.

`load` checks every file against its pinned SHA-256 and refuses the vault.
`load_vault(..., who=, change=, log=)` returns it, after writing a line to the
holdout log. It is a guard against accidents, not a security control.

## Where it comes from

Each source is pinned to a commit in `research/data/sources.py`.

| Source | Used for | Licence as stated by the repository |
|---|---|---|
| fja05680/sp500 | index membership, renames, exit reasons | MIT |
| QuantSoftware/QuantSoftwareToolkit | `stocks_2005` | New BSD |
| masaok/kaggle-boris-huge-stock-market-dataset | `etf_2005`, `stocks_2012` | none stated |
| fja05680/brownbear | 2019 onwards | MIT |
| HerdingAI/stock-price-returns | cross-checks only | MIT |

Most prices were first downloaded from Yahoo Finance, whose terms still apply
to the data whatever the repository's licence says. Use them for private
research and do not redistribute them.

## How it was checked

- **Two sources.** Daily returns are compared with a second source where one
  exists. Funds may differ by over 0.5% on at most 2.5% of days, stocks by over
  1% on at most 2% of days. Both sources can trace back to Yahoo, so agreement
  rules out handling errors rather than errors Yahoo made. `etf_2005` is the
  exception: its dividend adjustments differ from Yahoo's, so it looks independent.
- **Jumps.** A one-day move above 60% with no second source must come with heavy volume.
- **Ticker identity.** Tickers get reused: in 2008 `WM` was Washington Mutual,
  but a file saved in 2012 under `WM` is Waste Management. Members are followed
  through renames to the date each file was saved, and a file that carries on
  after its company was bought is rejected.
- **Not used:** MateoBodon/microalpha (its own docs call its price panel
  inadequately sourced) and pandejesal/WSB-Alpha-System (no licence).

`checks.json`, next to the prices, has the result for every symbol.

## Known gaps

Members with usable prices and a year of history on a given day:

| Date | Coverage | | Date | Coverage |
|---|---:|---|---|---:|
| 2006-01-24 | 79% | | 2015-01-02 | 89% |
| 2007-11-23 | 91% | | 2017-01-03 | 96% |
| 2008-09-02 | 93% | | 2020-02-03 | 89% |
| 2012-01-03 | 98% | | 2022-01-03 | 93% |
| 2013-03-01 | 86% | | 2023-01-03 | 95% |

The missing companies are mostly ones that were bought or failed, so results
still flatter buy-and-hold a little. Lehman, Fannie Mae, Freddie Mac and
Wachovia are included. Washington Mutual, Bear Stearns, Merrill Lynch,
Countrywide, Silicon Valley Bank, First Republic and Twitter are not.
`stocks_2012` and `stocks_2019` hold only companies still listed when the files
were saved. Closing the gap needs a paid source with delisted stocks.

## Rebuilding

```bash
pip install pyarrow
python -m trading_ai.research.data.build --src corpus-src --fetch --out /tmp/corpus
```

This fails unless the result matches the committed checksums. `--write-manifest`
accepts a new result; old backtest scores are then no longer comparable.
