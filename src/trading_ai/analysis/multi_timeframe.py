"""
trading_ai.analysis.multi_timeframe
=====================================
Multi-Timeframe (MTF) analysis — the higher the timeframe, the more
authoritative the signal.

Pattern: top-down analysis.
  1. Weekly  → macro trend direction (highest weight)
  2. Daily   → intermediate trend and key S/R levels
  3. 4-hour  → timing and entry/exit refinement
  4. 1-hour  → intraday momentum confirmation
  5. 15-min  → entry precision and stop placement

The MTFAnalyser aggregates signals from each timeframe into a single
composite score with configurable weights.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd
from loguru import logger

from trading_ai.core.models import TimeFrame
from trading_ai.indicators.momentum import momentum_score
from trading_ai.indicators.trend import trend_score
from trading_ai.indicators.volume import volume_score


# ── Weight configuration ─────────────────────────────────────
DEFAULT_TF_WEIGHTS: dict[TimeFrame, float] = {
    TimeFrame.W1:  0.30,
    TimeFrame.D1:  0.25,
    TimeFrame.H4:  0.20,
    TimeFrame.H1:  0.15,
    TimeFrame.M15: 0.10,
}


@dataclass
class TimeframeScore:
    """Signal scores for a single timeframe."""
    timeframe:  TimeFrame
    trend:      float        # -1 to +1
    momentum:   float        # -1 to +1
    volume:     float        # -1 to +1
    composite:  float        # weighted aggregate

    def __str__(self) -> str:
        return (f"[{self.timeframe.value:>3}] "
                f"trend={self.trend:+.2f} "
                f"mom={self.momentum:+.2f} "
                f"vol={self.volume:+.2f} "
                f"→ {self.composite:+.2f}")


@dataclass
class MTFResult:
    """Aggregated multi-timeframe analysis result."""
    scores:      list[TimeframeScore]
    composite:   float                 # overall -1 to +1
    direction:   int                   # +1 / -1 / 0
    alignment:   float                 # 0–1, how much TFs agree
    dominant_tf: TimeFrame             # highest-weight aligned TF
    metadata:    dict = field(default_factory=dict)

    @property
    def is_aligned(self) -> bool:
        """True if all timeframes point in the same direction."""
        return self.alignment > 0.7

    def __str__(self) -> str:
        direction_str = "↑ LONG" if self.direction == 1 else "↓ SHORT" if self.direction == -1 else "→ NEUTRAL"
        return (f"MTF {direction_str}  "
                f"composite={self.composite:+.2f}  "
                f"alignment={self.alignment:.0%}")


class MTFAnalyser:
    """
    Multi-Timeframe Analyser.

    Usage
    -----
    analyser = MTFAnalyser()

    # Provide pre-fetched DataFrames per timeframe
    bars = {
        TimeFrame.D1:  daily_df,
        TimeFrame.H4:  h4_df,
        TimeFrame.H1:  h1_df,
    }
    result = analyser.analyse(bars)
    print(result)
    """

    def __init__(
        self,
        weights:       dict[TimeFrame, float] | None = None,
        trend_w:       float = 0.40,
        momentum_w:    float = 0.35,
        volume_w:      float = 0.25,
        min_bars:      int   = 50,
    ) -> None:
        self.weights    = weights or DEFAULT_TF_WEIGHTS
        self.trend_w    = trend_w
        self.momentum_w = momentum_w
        self.volume_w   = volume_w
        self.min_bars   = min_bars

    def _score_timeframe(self, df: pd.DataFrame, tf: TimeFrame) -> TimeframeScore | None:
        """Compute scores for a single timeframe's DataFrame."""
        if len(df) < self.min_bars:
            logger.warning(f"MTF: insufficient bars for {tf.value} ({len(df)} < {self.min_bars})")
            return None

        try:
            trend   = float(trend_score(df).iloc[-1])
            momentum = float(momentum_score(df).iloc[-1])
            vol     = float(volume_score(df).iloc[-1])
        except Exception as exc:
            logger.warning(f"MTF: score calculation failed for {tf.value}: {exc}")
            return None

        # Handle NaN
        trend    = trend    if not pd.isna(trend)    else 0.0
        momentum = momentum if not pd.isna(momentum) else 0.0
        vol      = vol      if not pd.isna(vol)      else 0.0

        composite = (
            self.trend_w    * trend
            + self.momentum_w * momentum
            + self.volume_w   * vol
        )

        return TimeframeScore(
            timeframe=tf,
            trend=trend,
            momentum=momentum,
            volume=vol,
            composite=composite,
        )

    def analyse(self, bars: dict[TimeFrame, pd.DataFrame]) -> MTFResult:
        """
        Analyse all provided timeframes and return an MTFResult.

        Parameters
        ----------
        bars : Dict mapping TimeFrame → OHLCV DataFrame.
               Only timeframes in self.weights are used.
               Missing timeframes are skipped (not an error).
        """
        scored: list[TimeframeScore] = []
        total_weight = 0.0

        for tf, weight in sorted(self.weights.items(),
                                  key=lambda x: x[1], reverse=True):
            if tf not in bars:
                continue
            tf_score = self._score_timeframe(bars[tf], tf)
            if tf_score is not None:
                scored.append(tf_score)
                total_weight += weight

        if not scored:
            return MTFResult(
                scores=[], composite=0.0, direction=0,
                alignment=0.0, dominant_tf=TimeFrame.D1,
            )

        # Weighted average composite
        composite = sum(
            tf_s.composite * self.weights.get(tf_s.timeframe, 0)
            for tf_s in scored
        ) / total_weight if total_weight > 0 else 0.0

        # Alignment: fraction of TFs agreeing with composite direction
        direction = 1 if composite > 0.1 else -1 if composite < -0.1 else 0
        agreeing  = sum(
            1 for s in scored
            if (direction == 1 and s.composite > 0)
            or (direction == -1 and s.composite < 0)
            or direction == 0
        )
        alignment = agreeing / len(scored) if scored else 0.0

        # Dominant timeframe: highest-weight TF that agrees with composite
        dominant_tf = TimeFrame.D1
        for tf, _ in sorted(self.weights.items(), key=lambda x: x[1], reverse=True):
            if any(s.timeframe == tf for s in scored):
                dominant_tf = tf
                break

        return MTFResult(
            scores=scored,
            composite=float(composite),
            direction=direction,
            alignment=alignment,
            dominant_tf=dominant_tf,
        )

    def log_summary(self, result: MTFResult) -> None:
        """Log a formatted MTF summary at DEBUG level."""
        logger.debug("=" * 50)
        logger.debug(f"Multi-Timeframe Analysis: {result}")
        for s in result.scores:
            logger.debug(f"  {s}")
        logger.debug("=" * 50)
