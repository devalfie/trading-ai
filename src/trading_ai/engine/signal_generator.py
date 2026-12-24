"""
trading_ai.engine.signal_generator
=====================================
Aggregates signals from technical indicators, ML models, market regime
detection, sentiment analysis, and multi-timeframe analysis into a
single composite Signal object.

Architecture
------------
  Indicators  ──┐
  ML Ensemble  ──┤
  Sentiment   ──┤─→ SignalGenerator → Signal (with confidence + rationale)
  Regime      ──┤
  MTF         ──┘

Each source produces a signed score ∈ [-1, +1] with a weight.
The composite direction and confidence emerge from the weighted average.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.analysis.market_regime import (
    AbstractRegimeDetector,
    RuleBasedRegimeDetector,
)
from trading_ai.analysis.multi_timeframe import MTFAnalyser
from trading_ai.analysis.price_action import breakout_signal, liquidity_sweeps
from trading_ai.analysis.statistical import statistical_edge
from trading_ai.core.models import (
    MarketRegime,
    Signal,
    SignalComponent,
    SignalDirection,
    TimeFrame,
)
from trading_ai.engine.adaptive_weights import AdaptiveWeightTracker
from trading_ai.indicators.cache import indicator_cache
from trading_ai.indicators.momentum import momentum_score
from trading_ai.indicators.trend import trend_score
from trading_ai.indicators.volume import volume_score

# ══════════════════════════════════════════════════════════════
#  Source weights (tunable) — these are the BASE weights; at runtime
#  they're scaled by AdaptiveWeightTracker according to each source's
#  recent hit-rate (see effective_weights() below).
# ══════════════════════════════════════════════════════════════

DEFAULT_WEIGHTS: dict[str, float] = {
    "trend":        0.18,
    "momentum":     0.14,
    "volume":       0.09,
    "stat_edge":    0.07,
    # No vote: on 2001-08 and 2006-08 / 2020-22 prices its 5-day calls pointed the
    # wrong way in every window (docs/research-log.md, R9-05).
    "price_action": 0.0,
    "mtf":          0.19,
    "ml_ensemble":  0.19,
    "sentiment":    0.07,
    "tsmom":        0.12,
}

# Sources computed from `df_primary` alone, with no network I/O and
# cheap CPU cost — these run FIRST. Once they're in, we check whether
# the composite can mathematically still clear the threshold before
# paying for the expensive sources (MTF needs extra data fetches,
# ML ensemble is CPU-heavy, sentiment makes a network call).
CHEAP_SOURCES:      tuple[str, ...] = ("trend", "momentum", "volume", "stat_edge", "price_action", "tsmom")
EXPENSIVE_SOURCES:  tuple[str, ...] = ("mtf", "ml_ensemble", "sentiment")


# ══════════════════════════════════════════════════════════════
#  Signal Generator
# ══════════════════════════════════════════════════════════════

@dataclass
class GeneratorConfig:
    """Configuration for SignalGenerator."""
    weights:              dict[str, float]  = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    min_composite_score:  float             = 0.15    # minimum |score| to emit a signal
    regime_veto:          bool              = True    # high-vol regime vetoes weak signals
    require_mtf_alignment: bool             = False   # require all TFs to agree
    sentiment_lookback_h: int               = 24      # hours of news for sentiment
    enable_adaptive_weights: bool           = True     # scale weights by recent per-source hit-rate
    enable_short_circuit:    bool           = True     # skip expensive sources when math rules them out
    adaptive_eval_horizon_bars: int         = 5        # bars ahead used to score past signal outcomes
    adaptive_history_bars:      int         = 140      # past bars rebuilt from; fits in the 400 live loads
    use_agreement:           bool           = True     # shrink confidence when sources disagree
    # Time-series momentum: 12-month return skipping the last month
    # (Moskowitz, Ooi & Pedersen 2012), volatility-normalised.
    tsmom_lookback:          int            = 252
    tsmom_skip:              int            = 21
    # Long-term trend filter: no longs below the N-bar SMA, no shorts above it.
    trend_filter:            bool           = False
    trend_filter_period:     int            = 200
    # Volume confirmation: no new longs while the last 5 bars traded less than
    # the last 50 did on average. Data without volume passes. Sells are never
    # held back. Off: not shown to beat random skipping (docs/research-log.md, R9-08).
    volume_confirm:          bool           = False
    # Anti-churn: after a signal, ignore OPPOSITE-direction signals for this many
    # bars (same-direction signals still pass). 0 = off. Cuts whipsaw trades
    # that pay spread and commission twice for no edge.
    flip_cooldown_bars:      int            = 0
    # Regime weighting: per-regime multipliers on source weights, e.g.
    # {"trending_bull": {"trend": 1.5, "momentum": 0.5}}. Regimes or sources
    # not listed keep weight x1. Empty = off (default; R9-01 found no gain).
    regime_weights: dict[str, dict[str, float]] = field(default_factory=dict)
    # Stop / target distances in ATRs, per regime. Trends get room to run;
    # ranges take profits quickly; high volatility widens the stop.
    regime_exits: dict[str, tuple[float, float]] = field(default_factory=lambda: {
        "trending_bull":   (2.0, 4.0),
        "trending_bear":   (2.0, 4.0),
        "sideways":        (1.5, 2.25),
        "low_volatility":  (1.5, 2.5),
        "high_volatility": (3.0, 4.5),
        "unknown":         (2.0, 3.0),
    })


class SignalGenerator:
    """
    Composite signal generator.

    Parameters
    ----------
    symbol         : Instrument to generate signals for
    ml_ensemble    : Trained model ensemble (optional — signals still generated without it)
    sentiment_analyser : NewsSentimentAnalyser (optional)
    regime_detector : Market regime classifier
    config         : Weight and threshold configuration
    """

    def __init__(
        self,
        symbol:            str,
        ml_ensemble:       Any | None = None,
        sentiment_analyser: Any | None = None,
        regime_detector:   AbstractRegimeDetector | None = None,
        mtf_analyser:      MTFAnalyser | None = None,
        config:            GeneratorConfig | None = None,
    ) -> None:
        self.symbol             = symbol
        self._ensemble          = ml_ensemble
        self._sentiment         = sentiment_analyser
        self._regime_detector   = regime_detector or RuleBasedRegimeDetector()
        self._mtf               = mtf_analyser or MTFAnalyser()
        self.config             = config or GeneratorConfig()
        self._signal_history: list[Signal] = []
        self._weight_tracker    = AdaptiveWeightTracker(base_weights=self.config.weights)
        self._last_emit: tuple[SignalDirection, Any] | None = None

    def generate(
        self,
        df_primary: pd.DataFrame,
        multi_tf_bars: dict[TimeFrame, pd.DataFrame] | None = None,
        price: float | None = None,
    ) -> Signal | None:
        """Generate a composite Signal (see :meth:`_generate`); indicators shared
        by several sources are computed once per call."""
        with indicator_cache():
            return self._generate(df_primary, multi_tf_bars, price)

    def _generate(
        self,
        df_primary: pd.DataFrame,
        multi_tf_bars: dict[TimeFrame, pd.DataFrame] | None = None,
        price: float | None = None,
    ) -> Signal | None:
        """
        Generate a composite Signal from all available sources.

        Parameters
        ----------
        df_primary     : Primary timeframe OHLCV bars (e.g., H1 or D1)
        multi_tf_bars  : Dict of additional timeframe bars for MTF analysis
        price          : Current price (last bar close if not provided)

        Returns
        -------
        Signal if composite score > threshold, else None.
        """
        if len(df_primary) < 50:
            logger.warning(f"Insufficient bars ({len(df_primary)}) for {self.symbol}")
            return None

        entry_price = price or float(df_primary["close"].iloc[-1])
        components: list[SignalComponent] = []
        scores: dict[str, float] = {}
        history: dict[str, pd.Series] = {}   # sources whose past calls the bars can rebuild

        # ── 1. Market Regime ─────────────────────────────────
        regime_result = self._regime_detector.detect(df_primary)
        regime        = regime_result.regime

        # ── 2. Technical indicators ──────────────────────────
        try:
            history["trend"] = trend_score(df_primary)
            t_score = float(history["trend"].iloc[-1])
            if not pd.isna(t_score):
                scores["trend"] = t_score
                direction = SignalDirection.LONG if t_score > 0 else (
                    SignalDirection.SHORT if t_score < 0 else SignalDirection.NEUTRAL)
                components.append(SignalComponent(
                    source="Trend (EMA/MACD/ADX/SuperTrend/Ichimoku)",
                    direction=direction,
                    confidence=abs(t_score),
                    rationale=f"trend_score={t_score:+.2f}",
                ))
        except Exception as exc:
            logger.debug(f"Trend score failed: {exc}")

        try:
            history["momentum"] = momentum_score(df_primary)
            m_score = float(history["momentum"].iloc[-1])
            if not pd.isna(m_score):
                scores["momentum"] = m_score
                direction = SignalDirection.LONG if m_score > 0 else (
                    SignalDirection.SHORT if m_score < 0 else SignalDirection.NEUTRAL)
                components.append(SignalComponent(
                    source="Momentum (RSI/Stochastic/CCI/Williams%R)",
                    direction=direction,
                    confidence=abs(m_score),
                    rationale=f"momentum_score={m_score:+.2f}",
                ))
        except Exception as exc:
            logger.debug(f"Momentum score failed: {exc}")

        try:
            history["volume"] = volume_score(df_primary)
            v_score = float(history["volume"].iloc[-1])
            if not pd.isna(v_score):
                scores["volume"] = v_score
                direction = SignalDirection.LONG if v_score > 0 else (
                    SignalDirection.SHORT if v_score < 0 else SignalDirection.NEUTRAL)
                components.append(SignalComponent(
                    source="Volume (VWAP/OBV/CMF)",
                    direction=direction,
                    confidence=min(1.0, abs(v_score)),
                    rationale=f"volume_score={v_score:+.2f}",
                ))
        except Exception as exc:
            logger.debug(f"Volume score failed: {exc}")

        # ── 2b. Time-series momentum ──────────────────────────
        ts_series = self._tsmom_series(df_primary)
        history["tsmom"] = ts_series.where(ts_series.abs() > 0.05)
        ts_score = None if pd.isna(ts_series.iloc[-1]) else float(ts_series.iloc[-1])
        if ts_score is not None and abs(ts_score) > 0.05:
            scores["tsmom"] = ts_score
            components.append(SignalComponent(
                source="Time-Series Momentum (12-1 month)",
                direction=SignalDirection.LONG if ts_score > 0 else SignalDirection.SHORT,
                confidence=abs(ts_score),
                rationale=f"tsmom={ts_score:+.2f}",
            ))

        # ── 3. Statistical edge ───────────────────────────────
        try:
            edge = statistical_edge(df_primary)
            history["stat_edge"] = edge.where(edge.abs() > 0.05)
            stat_edge = float(edge.iloc[-1])
            if not pd.isna(stat_edge) and abs(stat_edge) > 0.05:
                scores["stat_edge"] = stat_edge
                direction = SignalDirection.LONG if stat_edge > 0 else SignalDirection.SHORT
                components.append(SignalComponent(
                    source="Statistical (z-score/momentum)",
                    direction=direction,
                    confidence=abs(stat_edge),
                    rationale=f"stat_edge={stat_edge:+.2f}",
                ))
        except Exception:
            pass

        # ── 4. Price Action ───────────────────────────────────
        try:
            # Only run on a short recent window to keep it fast
            pa_window = df_primary.tail(60)
            breakout = int(breakout_signal(pa_window).iloc[-1])
            sweeps   = liquidity_sweeps(pa_window)
            bull_sweep = bool(sweeps["bull_sweep"].iloc[-1])
            bear_sweep = bool(sweeps["bear_sweep"].iloc[-1])

            pa_score = float(breakout)
            if bull_sweep:
                pa_score += 0.4
            if bear_sweep:
                pa_score -= 0.4
            pa_score = max(-1, min(1, pa_score))

            # A source with no vote is not listed as a reason for a trade either.
            if abs(pa_score) > 0.1 and self.config.weights.get("price_action", 0.0) > 0:
                scores["price_action"] = pa_score
                direction = SignalDirection.LONG if pa_score > 0 else SignalDirection.SHORT
                rationale = (
                    f"breakout={breakout}"
                    + (" + bull_sweep" if bull_sweep else "")
                    + (" + bear_sweep" if bear_sweep else "")
                )
                components.append(SignalComponent(
                    source="Price Action (Breakout/Sweeps/Structure)",
                    direction=direction,
                    confidence=abs(pa_score),
                    rationale=rationale,
                ))
        except Exception as exc:
            logger.debug(f"Price action failed: {exc}")

        # ── 5. Multi-Timeframe ────────────────────────────────
        if multi_tf_bars:
            try:
                mtf_result = self._mtf.analyse(multi_tf_bars)
                if mtf_result.composite != 0:
                    scores["mtf"] = mtf_result.composite
                    direction = (SignalDirection.LONG if mtf_result.composite > 0
                                 else SignalDirection.SHORT)
                    components.append(SignalComponent(
                        source="Multi-Timeframe Alignment",
                        direction=direction,
                        confidence=min(1.0, abs(mtf_result.composite)),
                        rationale=(f"composite={mtf_result.composite:+.2f} "
                                   f"alignment={mtf_result.alignment:.0%}"),
                    ))
            except Exception as exc:
                logger.debug(f"MTF analysis failed: {exc}")

        # ── 6. ML Ensemble ───────────────────────────────────
        if self._ensemble is not None and self._ensemble.is_trained:
            try:
                ml_pred = self._ensemble.predict(df_primary)
                if ml_pred.is_actionable:
                    scores["ml_ensemble"] = ml_pred.direction * ml_pred.confidence
                    direction = (SignalDirection.LONG if ml_pred.direction > 0
                                 else SignalDirection.SHORT if ml_pred.direction < 0
                                 else SignalDirection.NEUTRAL)
                    components.append(SignalComponent(
                        source=f"ML Ensemble ({self._ensemble.name})",
                        direction=direction,
                        confidence=ml_pred.confidence,
                        rationale=(f"dir={ml_pred.direction} "
                                   f"prob={ml_pred.probability:.1%} "
                                   f"conf={ml_pred.confidence:.1%}"),
                    ))
            except Exception as exc:
                logger.warning(f"ML prediction failed: {exc}")

        # ── 7. Sentiment ──────────────────────────────────────
        if self._sentiment is not None:
            try:
                sent_result = self._sentiment.get_sentiment(
                    self.symbol, self.config.sentiment_lookback_h
                )
                if sent_result.magnitude > 0.1:
                    scores["sentiment"] = sent_result.score
                    direction = (SignalDirection.LONG if sent_result.score > 0.1
                                 else SignalDirection.SHORT if sent_result.score < -0.1
                                 else SignalDirection.NEUTRAL)
                    components.append(SignalComponent(
                        source="Sentiment (News/Social)",
                        direction=direction,
                        confidence=sent_result.magnitude,
                        rationale=(f"score={sent_result.score:+.2f} "
                                   f"n={sent_result.article_count} articles"),
                    ))
            except Exception as exc:
                logger.debug(f"Sentiment failed: {exc}")

        # ── 8. Composite Aggregation ─────────────────────────
        if not scores:
            logger.debug(f"No valid signals for {self.symbol}")
            return None

        if self.config.enable_adaptive_weights:
            self._weight_tracker = self._track_record(df_primary, history)
            weights = self._weight_tracker.effective_weights()
        else:
            weights = self.config.weights
        tilt = self.config.regime_weights.get(regime.value)
        if tilt:
            weights = {src: w * tilt.get(src, 1.0) for src, w in weights.items()}

        weighted_sum  = 0.0
        total_weight  = 0.0
        for source, score in scores.items():
            w = weights.get(source, 0.1)
            weighted_sum  += score * w
            total_weight  += w

        composite = weighted_sum / total_weight if total_weight > 0 else 0.0
        composite = max(-1.0, min(1.0, composite))

        # Agreement: share of (weighted) sources pointing the same way as the
        # composite. A +0.3 composite from 5 aligned sources is a stronger
        # call than +0.3 from one loud source outvoting four others.
        agreement = 1.0
        if total_weight > 0 and composite != 0:
            agree_w = sum(weights.get(src, 0.1) for src, sc in scores.items()
                          if sc * composite > 0)
            agreement = agree_w / total_weight

        # Regime veto: in HIGH_VOLATILITY, require stronger signal
        if (self.config.regime_veto and regime == MarketRegime.HIGH_VOLATILITY
                and abs(composite) < 0.3):
            logger.debug(f"Signal vetoed by HIGH_VOLATILITY regime (composite={composite:.2f})")
            return None

        # Threshold check
        if abs(composite) < self.config.min_composite_score:
            logger.debug(f"Composite {composite:.2f} below threshold {self.config.min_composite_score}")
            return None

        if composite > 0 and self.config.volume_confirm and self._volume_is_thin(df_primary):
            logger.debug("Buy signal skipped: volume below its 50-bar average")
            return None

        # Long-term trend filter
        if self.config.trend_filter and len(df_primary) >= self.config.trend_filter_period:
            sma = float(df_primary["close"].tail(self.config.trend_filter_period).mean())
            if (composite > 0 and entry_price < sma) or (composite < 0 and entry_price > sma):
                logger.debug(f"Signal blocked by {self.config.trend_filter_period}-bar trend filter")
                return None

        # Determine direction
        if composite > 0:
            final_direction = SignalDirection.LONG
        elif composite < 0:
            final_direction = SignalDirection.SHORT
        else:
            return None

        # Anti-churn cooldown (counted in bars of df_primary, so it works
        # identically in backtests and live)
        if self.config.flip_cooldown_bars > 0 and self._last_emit is not None:
            last_dir, last_ts = self._last_emit
            if final_direction != last_dir:
                idx = df_primary.index
                pos = idx.searchsorted(last_ts)
                bars_since = len(idx) - 1 - pos if pos < len(idx) and idx[pos] == last_ts else None
                if bars_since is not None and bars_since < self.config.flip_cooldown_bars:
                    logger.debug(f"{self.symbol}: flip to {final_direction.value} suppressed "
                                 f"({bars_since} < {self.config.flip_cooldown_bars} bars)")
                    return None

        # Confidence: scale [min_score, 1] → [0, 1]
        confidence = min(1.0, (abs(composite) - self.config.min_composite_score)
                         / (1.0 - self.config.min_composite_score))
        if self.config.use_agreement:
            confidence *= 0.5 + 0.5 * agreement

        # Estimate stop/target from ATR
        stop_loss   = None
        take_profit = None
        risk_reward = None
        try:
            from trading_ai.indicators.volatility import atr as atr_fn
            atr_val = float(atr_fn(df_primary, 14).iloc[-1])
            if atr_val > 0:
                stop_mult, target_mult = self.config.regime_exits.get(
                    regime.value, (2.0, 3.0))
                stop_dist    = atr_val * stop_mult
                reward_dist  = atr_val * target_mult
                risk_reward  = reward_dist / stop_dist
                if final_direction == SignalDirection.LONG:
                    stop_loss   = entry_price - stop_dist
                    take_profit = entry_price + reward_dist
                else:
                    stop_loss   = entry_price + stop_dist
                    take_profit = entry_price - reward_dist
        except Exception:
            pass

        signal = Signal(
            symbol      = self.symbol,
            direction   = final_direction,
            confidence  = confidence,
            components  = tuple(components),
            regime      = regime,
            timestamp   = datetime.now(UTC),
            entry_price = entry_price,
            stop_loss   = stop_loss,
            take_profit = take_profit,
            risk_reward = risk_reward,
            metadata    = {
                "composite": composite,
                "agreement": agreement,
                "scores":    dict(scores),
                "bar_time":  df_primary.index[-1],
            },
        )

        self._last_emit = (final_direction, df_primary.index[-1])
        self._signal_history.append(signal)
        if len(self._signal_history) > 100:
            self._signal_history.pop(0)

        logger.info(
            f"📶 Signal generated: {final_direction.value.upper()} {self.symbol} "
            f"conf={confidence:.0%} RR={(risk_reward or 0):.1f}:1 "
            f"regime={regime.value}"
        )

        return signal

    # ── Model hot-swap ───────────────────────────────────────

    def set_ensemble(self, ensemble: Any | None) -> None:
        """
        Replace the ML ensemble at runtime (e.g. a newly promoted champion).
        Takes effect on the next ``generate`` call; pass None to run without
        ML. A single attribute assignment is atomic in CPython, so no lock
        is needed for the engine's read-on-each-call pattern.
        """
        if ensemble is not None and not getattr(ensemble, "is_trained", False):
            raise ValueError("Refusing to install an untrained ensemble")
        self._ensemble = ensemble
        logger.info(f"{self.symbol}: ML ensemble "
                    f"{'replaced with ' + getattr(ensemble, 'name', '?') if ensemble else 'removed'}")

    @property
    def ensemble(self) -> Any | None:
        return self._ensemble

    # ── Extra sources ────────────────────────────────────────

    def _tsmom_series(self, df: pd.DataFrame) -> pd.Series:
        """
        Volatility-normalised 12-1 momentum in [-1, 1] for every bar: the return
        from ``lookback`` bars ago to ``skip`` bars ago, divided by the
        volatility expected over that span, squashed with tanh. ~+0.76 means a
        1-sigma uptrend. NaN until ``lookback + 1`` bars are available.
        """
        lb, skip = self.config.tsmom_lookback, self.config.tsmom_skip
        close = df["close"]
        if skip >= lb:
            return pd.Series(np.nan, index=df.index)
        ret = close.shift(skip) / close.shift(lb) - 1
        vol = np.log(close).diff().rolling(lb).std()
        return np.tanh(ret / (vol.where(vol > 0) * np.sqrt(lb - skip)))

    @staticmethod
    def _volume_is_thin(df: pd.DataFrame) -> bool:
        """True when 5-bar average volume is under the 50-bar average."""
        volume = df["volume"].to_numpy(dtype=float)
        if len(volume) < 50:
            return False
        recent, usual = volume[-5:].mean(), volume[-50:].mean()
        return bool(recent < usual)         # False when volume is missing (NaN)

    # ── Adaptive weights ─────────────────────────────────────

    def _track_record(
        self, df: pd.DataFrame, history: dict[str, pd.Series],
    ) -> AdaptiveWeightTracker:
        """
        Each source's recent hit-rate, rebuilt from the bars: a past call was
        right if its sign matched the return ``adaptive_eval_horizon_bars``
        later. Only uses bars already in ``df``, never the future.

        Built afresh on every call, so the weights depend on the bars alone:
        a restarted engine weighs sources exactly as one that never stopped,
        and as the backtest does. Sources with no history here (MTF, ML,
        sentiment) keep their base weight.
        """
        tracker = AdaptiveWeightTracker(base_weights=self.config.weights)
        horizon = self.config.adaptive_eval_horizon_bars
        close = df["close"].to_numpy(dtype=float)
        for source, series in history.items():
            calls = series.to_numpy(dtype=float)
            # Counted back from the newest bar, so a series may hold only a tail.
            newest = min(len(calls), len(close))
            oldest_back = min(horizon + self.config.adaptive_history_bars, newest) - 1
            for back in range(oldest_back, horizon - 1, -1):       # oldest first
                call = calls[-1 - back]
                move = close[-1 - back + horizon] - close[-1 - back]
                if np.isfinite(call) and call != 0 and move != 0:
                    tracker.record_outcome(source, bool((call > 0) == (move > 0)))
        return tracker

    @property
    def source_performance(self) -> dict[str, dict[str, float]]:
        """Hit-rate / weight multiplier per source (for dashboard and app)."""
        return self._weight_tracker.status_report()

    @property
    def signal_history(self) -> list[Signal]:
        return list(self._signal_history)
