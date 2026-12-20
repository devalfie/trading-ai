# Statements, tax reports, exports and retention

Everything here reads the trading database (`TRADING_AI_DATABASE_URL`, default
`sqlite:///data/trading.db`). **All output is for information only, not tax
advice.** Check figures against your broker's statements before filing.

## Statements

```bash
trading-ai statement --month 2026-11                       # summary in the terminal
trading-ai statement --month 2026-11 --format csv --out reports/2026-11.csv
trading-ai statement --tax-year 2026-27 --format html --out reports/2026-27.html
trading-ai statement --from 2026-01-01 --to 2026-06-30 --book alpaca:ACCOUNT_ID
```

A statement covers one *book* (default: the most recently active one) and
reconciles:

```
opening equity + deposits − withdrawals + realised P&L (net of fees)
  + change in unrealised P&L + unexplained difference = closing equity
```

- Opening equity is the last balance snapshot at or before the start; closing
  is the last one before the end.
- Deposits count when settled, withdrawals when submitted (the same rule the
  engine and the phone's P&L use).
- Realised P&L comes from closed trades (average cost, matching the broker's
  own figures). Fees are already inside it and shown separately for reference.
- The **unexplained difference** should be 0.00. If not, a warning says so:
  some trades, transfers or snapshots are missing for that period.
- Month and day boundaries use `--tz` (default `UTC`, or `TRADING_REPORTING_TZ`).
  `--tax-year` always uses UK time.

Formats: `text`, `csv` (opens in Excel/Sheets; cells that look like formulas are
neutralised), `html` (one self-contained page; print to PDF from a browser or
the phone).

## Capital gains

```bash
# UK (default): HMRC share matching, in sterling
trading-ai gains --tax-year 2026-27 --fx-file rates.csv --format csv --out cgt-2026-27.csv
# Generic FIFO in the account currency (also the US short/long-term view)
trading-ai gains --year 2026 --rules fifo --format csv
```

Only fills of **live** orders count; paper trading is not a disposal
(`--include-paper` shows them anyway, labelled). The whole history is used, so
the Section 104 pool is right and the 30-day rule can look past the year end.

### UK rules (`--rules uk`)

Each disposal (all sales of one symbol on one UK day count as one) is matched
with, in order:

1. shares bought the **same day**;
2. shares bought in the **next 30 days**, earliest first (bed and breakfasting);
3. the **Section 104 pool** at average cost.

Buying commission is added to cost; selling commission is taken off proceeds.
The summary gives the SA108 figures: number of disposals, disposal proceeds,
allowable costs, gains before losses, and losses. Check the annual exempt
amount and reporting limits for the year on gov.uk.

Tested against HMRC's own worked examples (HS284 Example 2, bed and
breakfasting; HS284 Example 3, Section 104 pool). HMRC rounds pool costs to
whole pounds in those examples; this report keeps pence, so results can differ
by under £1.

**Exchange rates.** The account is in USD, so HMRC needs each purchase and sale
converted to GBP at its own date. Give a CSV of `date,rate` rows, where rate is
**USD per £1** (HMRC's convention), e.g.

```
date,usd_per_gbp
2026-04-01,1.2712
2026-05-01,1.2655
```

The rate for a day is the latest row on or before it, so HMRC's monthly rates
(one row per month) or Bank of England daily rates both work. Set
`TRADING_REPORTING_FX_FILE` to use one file by default. `--fx-rate 1.27`
applies one rate to every date (an estimate, not for filing). Without either,
the report stays in USD and says so.

Not handled automatically (flagged with a warning instead): a sale with nothing
to match, i.e. a short sale held more than 30 days or shares bought before the
records begin. It is reported at zero cost so you can fix it by hand.

### FIFO (`--rules fifo`)

First in, first out per symbol, in the account currency. Each line says
short- or long-term (held more than a year) and flags a **possible wash sale**
(a loss with a buy of the same symbol within 30 days either side). The flag is
for information; no basis adjustment is made.

## Raw exports

```bash
trading-ai export fills --from 2026-04-06 --to 2027-04-05 --out fills.csv
trading-ai export audit --format jsonl > audit.jsonl
```

Kinds: `trades`, `fills`, `orders`, `balances`, `transfers`, `audit`, `events`.
Dates are UTC days, both inclusive. Transfer confirmation hashes and
idempotency keys are never exported. Rows are read in batches, so large tables
stream.

## Retention

```bash
trading-ai retention prune          # dry run: what would go
trading-ai retention prune --yes    # do it (take a backup first)
trading-ai retention history        # what earlier prunes summarised
```

| Data | Kept |
|---|---|
| orders, fills, trades, transfers, funding ledger, audit log | forever |
| balance snapshots | raw for `TRADING_RETENTION_SNAPSHOT_DAYS` (90), then the last one per UTC day |
| activity events | `TRADING_RETENTION_EVENTS_DAYS` (180), then removed from the front of the chain |

`0` keeps that data forever. Activity events are hash-chained, so pruning only
removes the oldest rows, keeps warnings and errors (hashes included) in
`events_archive`, and stores a checkpoint with the hash of the last removed row
in `event_checkpoints`. `storage.retention.verify_events` checks the remaining
chain from that checkpoint. Every prune writes a `retention_log` row with the
range and counts it summarised; nothing disappears silently.

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `TRADING_REPORTING_FX_FILE` | unset | USD-per-GBP rates CSV for UK reports |
| `TRADING_REPORTING_TZ` | `UTC` | time zone for statement month/day boundaries |
| `TRADING_RETENTION_SNAPSHOT_DAYS` | `90` | raw balance snapshots kept this long |
| `TRADING_RETENTION_EVENTS_DAYS` | `180` | activity events kept this long |
