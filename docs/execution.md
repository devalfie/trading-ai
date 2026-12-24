# Order execution quality

Package: `src/trading_ai/execution/` (phase 3 stream X). **Off by default** (`TRADING_EXEC_MODE=off`).

## What it does

With `TRADING_EXEC_MODE=smart`, the engine's market orders are not sent to the broker as
market orders. `SmartExecutionBroker` wraps the real broker and works each one (the *parent*):

1. **Arrival quote.** Bid/ask from Alpaca's data API for stocks; for the paper broker,
   crypto, or a missing quote, the last price with an assumed half spread
   (`TRADING_EXEC_HALF_SPREAD_BPS`).
2. **TWAP for large orders.** Orders worth at least `TRADING_EXEC_TWAP_MIN_NOTIONAL` are
   split into `TRADING_EXEC_TWAP_SLICES` equal slices, `TRADING_EXEC_TWAP_INTERVAL_S` apart.
   Whole-share orders stay in whole shares.
3. **Marketable limit per slice.** Buy at ask + `LIMIT_OFFSET_BPS`, sell at bid − offset,
   never further than `MAX_SLIPPAGE_BPS` from the mid. It normally fills at once at the
   touch or better. If it hasn't filled after `LIMIT_TIMEOUT_S` it is cancelled, and the
   rest goes out as a market order (`FALLBACK=market`) or is dropped (`FALLBACK=cancel`).
4. **TCA.** Every finished child order writes one row to `execution_tca` (book, arrival
   bid/ask/mid, fill price, slippage in bps, cost in dollars, latency).

Only the first slice is placed while the engine waits. The rest are worked by a
background thread (`start()`), so a TWAP never blocks the trading cycle.

## Safety rules

* Protective exits and the kill switch (`close_position`, `close_all_positions`) first
  stop any working order for that symbol, then go to the real broker as **plain market
  orders**.
* `halted()` returning true (engine paused, risk-halted, or the engine lease lost)
  cancels all working orders on the next tick. If the check itself fails, orders stop.
* The pre-trade gate sees the parent once. Child orders never count against the
  orders-per-minute or per-day limits.
* Child client ids are the parent's `tai-…` id plus `-s<n>` (limit) or `-s<n>m` (market
  fallback). Children are hidden from `get_open_orders` and `get_recent_orders`; the
  parent (the same `Order` object the engine holds) carries the total fill and average
  price, and `get_order_status(parent.order_id)` returns it. So the trade recorder and
  reconciliation see each fill once, against the engine's order.
* Smart-routed entries are never Alpaca bracket orders (brackets need a market entry), so
  their stop and target are enforced by the engine's ExitManager, which is the default anyway.

## Reading the numbers

* `slippage_bps`: fill vs the parent's arrival mid; positive = cost. For a TWAP this
  includes the market moving during the slices (implementation shortfall).
* `slice_slippage_bps`: fill vs the mid when that child was placed: the pure cost of
  crossing the spread.
* `limit_fill_share` (summary): share of notional filled by limit orders. Low values mean
  the timeout is too short or the offset too small.

On the paper broker the quote is synthetic, so slippage there only reflects the assumed
half spread plus the offset. Real measurement needs the Alpaca paper account.

API (read scope): `GET /api/v1/execution/fills?limit=&symbol=`, `GET /api/v1/execution/summary?days=`.

## Wiring (conductor, `main.py` and `api/app.py`)

```python
from trading_ai.execution import ExecutionConfig, SmartExecutionBroker, TcaStore

exec_cfg = ExecutionConfig.from_env()
smart = None
if exec_cfg.enabled:
    tca_store = TcaStore(engine=store.engine, book=book) if store is not None else None
    smart = SmartExecutionBroker(broker_instance, exec_cfg, tca=tca_store)
    broker = smart                      # hand this to DecisionEngine, recorder, reconciler
# ... after the engine (and lease) exist:
if smart is not None:
    smart.halted = lambda: engine.is_paused or engine.risk_halted or (lease is not None and not lease.held)
    smart.start()
# ... on shutdown, before recorder.stop(broker):
if smart is not None:
    smart.stop()                        # cancels anything still working

# api/app.py
from trading_ai.execution.api import tca_router
app.include_router(tca_router(tca_store, dependencies=read))
```

For simulations, pass `clock=` (the sim clock) and call `smart.tick(now)` once per bar
instead of `start()`.

## Trading costs with smart execution off

Every market order the engine sends is also logged to `execution_tca` (when there is a
database): `arrival_mid` is the price the engine had when it decided, `slice_mid` the
market's mid just after the order went out, and `price` the fill. `slippage_bps` is then
the cost against the decision, the figure to compare with the replay's assumption (2 bps
slippage a side), and `slice_slippage_bps` the cost against the market. See
`GET /api/v1/tca/summary`. A background thread does the quote and the write, so it cannot
delay an order. If that quote fails, the row is still kept with `quote_source` `none` and
is left out of the average spread and at-send slippage. Not covered: stops resting at the
broker, orders still unfilled when the engine restarts, kill-switch sales, and sales
whose answer from the broker was lost (those two have no expected price).
