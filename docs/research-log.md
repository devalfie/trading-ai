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

## 2026-12-20 · R3-01 · ML champion pipeline smoke test (synthetic, NOT evidence)

- Change: portable (non-pickle) XGBoost save, hashed model registry with champion
  pointer and promotion gate, `SignalGenerator.set_ensemble` hot swap,
  `scripts/train_model.py` (train on first 70%, score on unseen 30% vs no-ML baseline).
- Run: AAA synthetic, 2016→2026, atr_relative labels, purged CV, vol-target sizing.
- Result: purged CV accuracy 0.41 (3-class). OOS with ML: −11.1%, Sharpe −0.84;
  without ML: +1.1%, Sharpe −0.37; hold −45.3%.
- Verdict: the gate correctly **refused to promote** a model that loses to the
  no-ML baseline. ML stays out of live trading until a real-data run beats the baseline.

## 2026-12-20 · R4-00 · Infrastructure: Alpaca market data

- `TRADING_AI_DATA_PROVIDER=alpaca` serves stock bars (IEX free / SIP paid) and crypto bars
  (`BTC-USD` → `BTC/USD`) from Alpaca, so live signals use the same data the broker trades on.
- No performance claim. Enables the first real-data research run from the deployment box:
  `TRADING_AI_DATA_PROVIDER=alpaca python scripts/research.py --symbols SPY,QQQ,AAPL,MSFT,GLD,TLT,BTC-USD --start 2016-01-01`.
