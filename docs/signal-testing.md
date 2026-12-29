# Testing a signal idea

Every signal idea is scored by the same code, `trading_ai.research.signals`, so results from
different people can be compared and pooled. Prices are not in this repository
(see [price-corpus.md](price-corpus.md)).

## 1. Write the idea down first

Add a row to your own file in the shared register (`/mnt/project-files/research/register/`)
before looking at any result: the idea, the expected direction ("plus" or "minus"), when the data
is really known, and how many settings you will try.

## 2. Score it

```python
from trading_ai.research.signals import (
    future_leaks, hold_after, members_panel, score_signals, self_check)

panel = members_panel("stocks_2019", "2020-02-03", "2022-12-30")   # one half
opens = panel.prices["open"]

def make_signals(prices):                      # True where the signal fires at that day's close
    volume = prices["volume"]
    return volume > 3 * volume.rolling(50).median().shift(1)

assert future_leaks(make_signals, panel.prices) == 0
half = (("2020-02-03", "2022-12-30"),)
score = score_signals(make_signals(panel.prices), opens, "plus", hold=10,
                      members=panel.members, halves=half)
print(score.register_cells())                  # paste into the row: p, then the result
print(self_check(hold_after(make_signals(panel.prices), 10), opens,
                 members=panel.members, halves=half))
```

If you try more than one setting of an idea, multiply the best p by the number of settings before
you write it in the row (1 at most). `register_cells()` gives the p for one setting only.

Use both halves for a real test: reindex the two panels to the same columns (members with
`fill_value=False`), join them with `pd.concat`, and leave `halves` at its default. The example
uses one half to stay short.

For dates known in advance, such as Fed meetings, build the held days yourself and use
`score_held`. For anything worked out from prices use `score_signals`, which enforces the lag.

`members_panel` leaves out index members that have no price file, about one in ten, mostly companies
that failed or were bought. For an idea that buys single companies, count its picks among them (compare
with `membership.csv`) and say how many there were. In one test they cut the effect by a third.

## What the score contains

| Figure | Meaning |
|---|---|
| `by_day` | average return a day held, each day counting the same |
| `by_holding` | the same, each name held on each day counting the same |
| `effect` | bps a day. Several symbols: over the members' average. One symbol: over its other days |
| `extra_lag` | the effect if everything is done one trading day later |
| `net` | after 14 bps a round trip, charged on a holding's first scored day. None for "minus" ideas |
| `p` | share of random date shifts, each 30 days or more, that do at least as well |
| `detectable` | an effect this size, measured like `effect`, would be found about 80% of the time. Smaller ones can be missed |

`right_sign`, `survives_lag` and `pays_costs` apply the project's pass marks to both averages.
The two averages can disagree. On 27 December 2026 a volatility signal looked strong by day
(p 0.0005) and had the wrong sign by holding, because a few names on quiet days made the score.

It refuses 2009-18 and 2023 onward, which are kept unseen for final checks, and it refuses a lag
of zero.

`detectable` is worked out by planting effects on random dates. A basket that changes slowly still
holds many of the same names weeks later, so the shifted versions pick up part of the effect and it
needs to be larger to stand out. Figures from before 29 December 2026 left this out and were up to
about 30% too small for the slow baskets tried so far. For one that changes less than about once in
200 days it is still a little too small: found 65% of the time, not 80%. `effect` and `p` have not changed.

`self_check` plants an effect the test should find and scores random dates it should not. It stays
30 days away from the signal's own dates, because a signal made from past moves has unusual returns
there. Run it once for each new kind of holding pattern, with at least 150 days in each period.
Slow baskets give a few more false alarms than 5% (about 8% for one held 20 days at a time), so
treat a p just under the line with care, and use `trials=2000` if the check fails narrowly.

## 3. Allow for luck across all ideas

```bash
python scripts/signal_luck.py
```

This reads every file in the register and applies the Benjamini-Hochberg rule at a 10%
false-discovery rate. Unfinished ideas count towards the total as if they had failed. A row it
cannot read stops the command, because skipping one would lower the bar. So does a table row with no
heading above it, such as one below a blank line, so keep other tables out of these files.

Clearing this rule is only the first step. The command does not read the signs, the lag or the
costs, so check those in the row.
