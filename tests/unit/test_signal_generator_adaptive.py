"""Adaptive weighting, agreement and regime exits in SignalGenerator."""

from __future__ import annotations

from types import SimpleNamespace

from tests.conftest import make_ohlcv, make_trending_ohlcv
from trading_ai.core.models import SignalDirection, TimeFrame
from trading_ai.engine.signal_generator import DEFAULT_WEIGHTS, GeneratorConfig, SignalGenerator


def test_adaptive_weights_learn_from_past_bars_only():
    df = make_trending_ohlcv(400, "up")
    gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                      adaptive_eval_horizon_bars=5,
                                                      adaptive_history_bars=100))
    gen.generate(df)
    perf = gen.source_performance
    observed = {k: v for k, v in perf.items() if v["n_observed"] > 0}
    assert observed, "sources should have been scored"
    assert all(v["n_observed"] <= 100 for v in observed.values())

    # Bars after the decision bar can't change what was learned before it.
    later = df.copy()
    later.iloc[300:, later.columns.get_loc("close")] *= 0.5
    for frame in (df, later):
        gen.generate(frame.iloc[:300])
        perf = gen.source_performance
        if frame is df:
            first = perf
    assert perf == first


def test_restarted_engine_weighs_sources_like_one_that_never_stopped():
    df = make_ohlcv(400)
    cfg = GeneratorConfig(min_composite_score=0.01)
    running = SignalGenerator("T", config=cfg)
    for end in range(300, 401):
        kept = running.generate(df.iloc[:end])
    restarted = SignalGenerator("T", config=cfg)
    fresh = restarted.generate(df)

    assert restarted.source_performance == running.source_performance
    assert (fresh is None) == (kept is None)
    if fresh is not None:
        assert fresh.confidence == kept.confidence
        assert fresh.metadata["composite"] == kept.metadata["composite"]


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


def test_flip_cooldown_suppresses_quick_reversals():
    import pandas as pd

    from trading_ai.core.models import SignalDirection

    up = make_trending_ohlcv(300, "up")
    gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                      flip_cooldown_bars=10,
                                                      enable_adaptive_weights=False))
    first = gen.generate(up)
    assert first is not None and first.direction == SignalDirection.LONG
    # Append a sharp 3-bar crash: the opposite signal must be held back
    idx = pd.date_range(up.index[-1] + pd.Timedelta(days=1), periods=3, freq="B")
    last = float(up["close"].iloc[-1])
    crash = pd.DataFrame({"open": [last * f for f in (0.9, 0.8, 0.7)],
                          "high": [last * f for f in (0.91, 0.81, 0.71)],
                          "low": [last * f for f in (0.85, 0.75, 0.65)],
                          "close": [last * f for f in (0.86, 0.76, 0.66)],
                          "volume": 3e6}, index=idx)
    df2 = pd.concat([up, crash])
    sig = gen.generate(df2)
    assert sig is None or sig.direction == SignalDirection.LONG
    # Without cooldown the same generator logic is free to flip
    free = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                       enable_adaptive_weights=False))
    free.generate(up)
    free.generate(df2)  # no assertion on direction; must simply not raise


def test_regime_weights_tilt_the_composite():
    from trading_ai.core.models import MarketRegime

    class _Fixed:
        def detect(self, df):
            class R:
                regime = MarketRegime.TRENDING_BULL
            return R()

    df = make_ohlcv(320, seed=11)
    base_cfg = GeneratorConfig(min_composite_score=0.0, enable_adaptive_weights=False)
    tilt_cfg = GeneratorConfig(min_composite_score=0.0, enable_adaptive_weights=False,
                               regime_weights={"trending_bull": {"trend": 50.0}})
    base = SignalGenerator("X", regime_detector=_Fixed(), config=base_cfg).generate(df)
    tilted = SignalGenerator("X", regime_detector=_Fixed(), config=tilt_cfg).generate(df)
    assert base is not None and tilted is not None
    trend = tilted.metadata["scores"]["trend"]
    # A huge trend multiplier pulls the composite towards the trend score.
    assert abs(tilted.metadata["composite"] - trend) < abs(base.metadata["composite"] - trend)


def test_price_action_has_no_vote_by_default():
    df = make_ohlcv(60, seed=123)
    last = df.index[-1]
    close = df["high"].iloc[-21:-1].max() * 1.02        # a breakout on heavy volume
    df.loc[last, ["open", "high", "low", "close"]] = close * 0.999, close * 1.002, close * 0.998, close
    df.loc[last, "volume"] *= 10
    off = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.0)).generate(df)
    on = SignalGenerator("T", config=GeneratorConfig(
        min_composite_score=0.0, weights={"trend": 0.2, "price_action": 0.07})).generate(df)
    assert "price_action" in on.metadata["scores"]
    assert "price_action" not in off.metadata["scores"]


def test_sources_the_engine_never_feeds_have_no_vote_by_default():
    class News:
        calls = 0

        def get_sentiment(self, symbol, hours):
            self.calls += 1
            return SimpleNamespace(magnitude=0.9, score=-0.9, article_count=3)

    df = make_trending_ohlcv(400, "up")
    bars = {TimeFrame.D1: df, TimeFrame.H4: df}
    plain = SignalGenerator("T").generate(df)
    news = News()
    fed = SignalGenerator("T", sentiment_analyser=news).generate(df, multi_tf_bars=bars)
    assert news.calls == 0
    assert fed.metadata["scores"] == plain.metadata["scores"]
    assert fed.metadata["composite"] == plain.metadata["composite"]

    weights = {**DEFAULT_WEIGHTS, "mtf": 0.2, "sentiment": 0.1}
    voting = SignalGenerator("T", sentiment_analyser=news, config=GeneratorConfig(
        weights=weights, min_composite_score=0.0)).generate(df, multi_tf_bars=bars)
    assert {"mtf", "sentiment"} <= set(voting.metadata["scores"])


def test_volume_confirm_holds_back_buys_on_thin_volume_only():
    df = make_trending_ohlcv(400, "up")
    thin, busy = df.copy(), df.copy()
    thin.iloc[-5:, thin.columns.get_loc("volume")] *= 0.1
    busy.iloc[-5:, busy.columns.get_loc("volume")] *= 3.0

    def buys(frame, **cfg):
        gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01, **cfg))
        signal = gen.generate(frame)
        return signal is not None and signal.direction == SignalDirection.LONG

    assert buys(busy, volume_confirm=True)
    assert not buys(thin, volume_confirm=True)
    assert buys(thin)                     # off by default

    down = make_trending_ohlcv(400, "down")
    down.iloc[-5:, down.columns.get_loc("volume")] *= 0.1
    gen = SignalGenerator("T", config=GeneratorConfig(min_composite_score=0.01,
                                                      volume_confirm=True))
    sell = gen.generate(down)
    assert sell is not None and sell.direction == SignalDirection.SHORT
