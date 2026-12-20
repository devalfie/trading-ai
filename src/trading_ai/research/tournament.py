"""Strategy tournament through the live engine, scored out-of-sample."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

import numpy as np
import pandas as pd

from trading_ai.backtesting.research import deflated_sharpe_ratio, sharpe_ratio
from trading_ai.brokers.paper import CommissionModel
from trading_ai.core.models import RiskParameters, TimeFrame
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.sim import FixedSlippage, SimRunner
from trading_ai.strategies.adapter import StrategySignalAdapter
from trading_ai.strategies.registry import StrategySpec, default_registry

BASELINES: dict[str, dict[str, Any]] = {
    "ma_cross_20_50": {"kind": "ma_cross", "params": {"fast": 20, "slow": 50}},
    "rsi_reversion":  {"kind": "rsi_reversion", "params": {}},
    "tsmom_12_1":     {"kind": "tsmom", "params": {}},
}
LIVE_THRESHOLD = 0.15


@dataclass
class Score:
    name: str
    ret: float = 0.0
    sharpe: float = 0.0
    dsr: float = 0.0
    max_dd: float = 0.0
    orders: int = 0


@dataclass
class TournamentResult:
    split: str
    symbols: list[str]
    n_trials: int
    is_threshold_sharpes: dict[str, float]
    picked_threshold: float
    scores: list[Score] = field(default_factory=list)
    buy_hold: float = 0.0
    settings: dict[str, Any] = field(default_factory=dict)

    def best(self) -> Score | None:
        return max(self.scores, key=lambda s: s.sharpe) if self.scores else None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["scores"] = [asdict(s) for s in self.scores]
        return d


def score_equity(name: str, equity: pd.Series, orders: int, n_trials: int) -> Score:
    rets = equity.pct_change().dropna()
    if len(rets) < 20:
        return Score(name, orders=orders)
    return Score(
        name=name,
        ret=float(equity.iloc[-1] / equity.iloc[0] - 1),
        sharpe=float(sharpe_ratio(rets)),
        dsr=float(deflated_sharpe_ratio(rets, n_trials=n_trials)),
        max_dd=float((equity / equity.cummax() - 1).min()),
        orders=orders,
    )


def run_spec(tape: dict[str, pd.DataFrame], spec: StrategySpec, *, warmup: int,
             commission_bps: float = 5.0, slippage_bps: float = 2.0,
             fill_timing: Literal["close", "next_open"] = "next_open",
             timeframe: TimeFrame = TimeFrame.D1,
             engine_config: EngineConfig | None = None,
             max_position_pct: float | None = None) -> tuple[pd.Series, int]:
    """
    Replay ``tape`` with one strategy kind on every symbol, through the live engine.
    ``max_position_pct`` overrides the per-trade cap for this replay only (evidence
    for the owner's decision; the hard pre-trade limits stay as they are).
    """
    reg = default_registry()
    cfg = engine_config or EngineConfig(primary_timeframe=timeframe)
    risk = (None if max_position_pct is None
            else replace(RiskParameters(), max_position_size_pct=max_position_pct))

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        gens = {s: StrategySignalAdapter(reg.build(spec, s), s) for s in tape}
        return DecisionEngine(broker, gens, config=cfg,  # type: ignore[arg-type]
                              risk_params=risk, initial_capital=100_000, clock=clock)

    runner = SimRunner(factory, timeframe=timeframe,
                       commission=CommissionModel(pct_fee=commission_bps / 10_000),
                       slippage=FixedSlippage(bps=slippage_bps), fill_timing=fill_timing,
                       warmup_bars=warmup, max_history=400)
    res = runner.run(tape)
    return res.equity, len(res.orders)


def run_tournament(tape: dict[str, pd.DataFrame], *, thresholds: tuple[float, ...] = (
                       0.10, 0.15, 0.25, 0.35),
                   oos_frac: float = 0.5, warmup: int = 260, commission_bps: float = 5.0,
                   slippage_bps: float = 2.0,
                   fill_timing: Literal["close", "next_open"] = "next_open",
                   baselines: dict[str, dict[str, Any]] | None = None,
                   max_position_pct: float | None = None,
                   progress: Any = None) -> TournamentResult:
    """
    Pick the composite threshold in-sample, then score the pick, the live
    setting and every baseline out-of-sample (in-sample bars are warm-up only).
    """
    baselines = BASELINES if baselines is None else baselines
    index = sorted(set().union(*(df.index for df in tape.values())))
    split = index[int(len(index) * (1 - oos_frac))]
    oos_warm = max(warmup, sum(1 for t in index if t < split))
    n_trials = len(thresholds) + len(baselines)
    kw: dict[str, Any] = dict(commission_bps=commission_bps, slippage_bps=slippage_bps,
                              fill_timing=fill_timing, max_position_pct=max_position_pct)
    say = progress or (lambda _m: None)

    is_tape = {s: df.loc[:split] for s, df in tape.items()}
    is_sharpes: dict[str, float] = {}
    for th in thresholds:
        spec = StrategySpec(id=f"composite_{th}", kind="composite",
                            params={"min_composite_score": th})
        eq, n = run_spec(is_tape, spec, warmup=warmup, **kw)
        is_sharpes[f"{th:.2f}"] = score_equity("is", eq, n, n_trials).sharpe
        say(f"in-sample threshold {th:.2f}: Sharpe {is_sharpes[f'{th:.2f}']:.2f}, orders {n}")
    picked = float(max(is_sharpes, key=lambda k: is_sharpes[k]))

    contenders: dict[str, dict[str, Any]] = {
        f"composite_{picked:.2f}_is_pick": {"kind": "composite",
                                            "params": {"min_composite_score": picked}},
        **({} if picked == LIVE_THRESHOLD else {
            f"composite_{LIVE_THRESHOLD:.2f}_live": {
                "kind": "composite", "params": {"min_composite_score": LIVE_THRESHOLD}}}),
        **baselines,
    }
    scores = []
    for name, d in contenders.items():
        spec = StrategySpec(id=name, kind=d["kind"], params=d["params"])
        eq, n = run_spec(tape, spec, warmup=oos_warm, **kw)
        scores.append(score_equity(name, eq, n, n_trials))
        say(f"OOS {name}: Sharpe {scores[-1].sharpe:.2f}, orders {n}")
    hold = [float(df.loc[split:]["close"].iloc[-1] / df.loc[split:]["close"].iloc[0] - 1)
            for df in tape.values() if len(df.loc[split:]) > 1]
    return TournamentResult(
        split=str(pd.Timestamp(split).date()), symbols=sorted(tape), n_trials=n_trials,
        is_threshold_sharpes=is_sharpes, picked_threshold=picked,
        scores=sorted(scores, key=lambda s: -s.sharpe),
        buy_hold=float(np.mean(hold)) if hold else 0.0,
        settings={"oos_frac": oos_frac, "warmup": warmup, "commission_bps": commission_bps,
                  "slippage_bps": slippage_bps, "fill_timing": fill_timing,
                  "max_position_pct": max_position_pct},
    )
