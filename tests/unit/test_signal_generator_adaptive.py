"""Adaptive weighting, agreement and regime exits in SignalGenerator."""

from __future__ import annotations

from tests.conftest import make_ohlcv, make_trending_ohlcv
from trading_ai.engine.signal_generator import GeneratorConfig, SignalGenerator


def test_adaptive_weights_learn_from_past_bars_only():
    df = make_trending_ohlcv(400, "up")
    gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                      adaptive_eval_horizon_bars=5))
    for end in range(250, 400):
        gen.generate(df.iloc[:end])
    perf = gen.source_performance
    observed = {k: v for k, v in perf.items() if v["n_observed"] > 0}
    assert observed, "sources should have been scored"
    # Nothing can be scored for the last `horizon` bars yet
    assert all(v["n_observed"] <= 400 - 250 - 5 for v in observed.values())


def test_adaptive_disabled_keeps_base_weights():
    gen = SignalGenerator("T", config=GeneratorConfig(enable_adaptive_weights=False))
    df = make_ohlcv(300)
    for end in range(250, 300):
        gen.generate(df.iloc[:end])
    assert all(v["n_observed"] == 0 for v in gen.source_performance.values())


def test_signal_metadata_and_regime_exits():
    df = make_trending_ohlcv(300, "up")
    gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01))
    sig = gen.generate(df)
    assert sig is not None
    assert 0.0 <= sig.metadata["agreement"] <= 1.0
    assert sig.metadata["bar_time"] == df.index[-1]
    stop_mult, target_mult = gen.config.regime_exits[sig.regime.value]
    assert sig.risk_reward is not None
    assert abs(sig.risk_reward - target_mult / stop_mult) < 1e-9


def test_disagreement_lowers_confidence():
    df = make_ohlcv(300, seed=7)
    on = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                     enable_adaptive_weights=False))
    off = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                      enable_adaptive_weights=False,
                                                      use_agreement=False))
    a, b = on.generate(df), off.generate(df)
    if a is not None and b is not None:
        assert a.confidence <= b.confidence + 1e-12
