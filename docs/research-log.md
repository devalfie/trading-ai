# Research log

Every strategy experiment goes here: wins *and* failures. An idea only reaches
paper or live trading if it improves **out-of-sample, net-of-cost** numbers
without loosening risk limits.

How to run a study: `python scripts/research.py --symbols ... --start ... --trials N`
(walk-forward per symbol, pooled OOS Sharpe with bootstrap CI, PSR, deflated Sharpe).
Count `--trials` honestly: every configuration ever tried for this strategy family.

Scoreboard columns: OOS Sharpe [95% CI] · PSR · DSR (trials) · max DD · profit factor ·
cost bps · return vs buy-and-hold / SPY · paper-vs-backtest tracking error.

---

## 2026-12-20 · R2-01 · Harness smoke test (synthetic data, NOT evidence)

- Change: vol-target sizing (15% annual, confidence floor 0.5, 1x gross cap),
  new 12-1 time-series momentum source (weight 0.12), research harness.
- Data: `SyntheticProvider` (regime-switching GBM), symbols AAA/BBB/CCC,
  2016–2024, 3 walk-forward windows each, costs 5 bps commission + 2 bps slippage + 1 bp half-spread.
- Result: OOS Sharpe 0.67 [−0.36, 1.81], PSR 0.92, DSR 0.77 (trials=2),
  78% of windows profitable, 56% beat buy-and-hold.
- Verdict: harness works end to end. Synthetic prices have no real edge to find, so
  these numbers prove nothing about live profitability. **Next: rerun on real data
  (Yahoo/Alpaca) for SPY, QQQ, AAPL, MSFT, GLD, TLT, BTC-USD with trials counted.**
- Sandbox note: the cloud build environment cannot reach Yahoo Finance; real-data
  runs must happen on the deployment box or once the Alpaca data provider lands.
