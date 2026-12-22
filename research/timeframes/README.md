# Trading timeframes side by side

The engine's live signal replayed on 1, 5, 10, 30 and 60-minute and daily bars.
Tuning years only (2019-2022), AAPL MSFT IBM GOOG SPY QQQ, Alpaca full-market (SIP) bars.
Research only: nothing here changes what the engine does.

Results: being produced; see the pull request.

```bash
python scripts/timeframe_study.py run --data DIR --out RUNS --tf 60m            # cost-free replay
python scripts/timeframe_study.py run --data DIR --out RUNS --tf 60m --gate sma200
python scripts/timeframe_report.py --data DIR --runs RUNS --spreads spreads.json --out results.json
```

`DIR` holds `<SYM>_1m.pkl` (regular session) and `<SYM>_1d.pkl`. Price data is not committed.
