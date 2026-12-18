"""
trading_ai.engine.adaptive_weights
=====================================
Tracks the recent hit-rate of each signal SOURCE (trend, momentum,
ML ensemble, sentiment, ...) and adjusts how much weight that source
gets in the composite signal — the same idea the model ensemble
already applies across ML models (WeightingStrategy.PERFORMANCE),
extended down to the indicator/source level.

A source that's been wrong for its last N calls should not keep
voting at full strength; a source on a hot streak should get more
say. This is exponentially-weighted so it adapts within a few dozen
bars rather than needing a huge sample, but is damped so a single
lucky/unlucky call doesn't swing weight wildly.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from loguru import logger


@dataclass
class SourceTrack:
    """Rolling outcome history for one signal source."""
    outcomes: deque = field(default_factory=lambda: deque(maxlen=40))
    ewma_hit_rate: float = 0.5     # starts neutral
    n_observed: int = 0


class AdaptiveWeightTracker:
    """
    Maintains a performance-adjusted multiplier per signal source.

    Usage
    -----
    tracker = AdaptiveWeightTracker(base_weights=DEFAULT_WEIGHTS)

    # After each bar resolves (e.g. forward_bars later, or at trade close):
    tracker.record_outcome("trend", was_correct=True)
    tracker.record_outcome("ml_ensemble", was_correct=False)

    # When building a signal:
    effective_weights = tracker.effective_weights()
    """

    def __init__(
        self,
        base_weights:   dict[str, float],
        ewma_alpha:     float = 0.08,    # smoothing factor — lower = slower adaptation
        min_multiplier: float = 0.35,    # floor: never zero out a source entirely
        max_multiplier: float = 1.75,    # ceiling: never let one source dominate
        min_observations: int = 8,       # require this many outcomes before adapting at all
    ) -> None:
        self.base_weights    = dict(base_weights)
        self.ewma_alpha      = ewma_alpha
        self.min_multiplier  = min_multiplier
        self.max_multiplier  = max_multiplier
        self.min_observations = min_observations
        self._tracks: dict[str, SourceTrack] = {s: SourceTrack() for s in base_weights}

    def record_outcome(self, source: str, was_correct: bool) -> None:
        """
        Record whether a source's directional call turned out correct.
        Call this once the outcome is knowable (e.g. forward_bars later).
        """
        track = self._tracks.setdefault(source, SourceTrack())
        track.outcomes.append(1 if was_correct else 0)
        track.n_observed += 1

        target = 1.0 if was_correct else 0.0
        track.ewma_hit_rate = (
            self.ewma_alpha * target + (1 - self.ewma_alpha) * track.ewma_hit_rate
        )

    def multiplier(self, source: str) -> float:
        """
        Performance multiplier for a source, in [min_multiplier, max_multiplier].

        A source with a 50% hit rate (no edge, no anti-edge) gets multiplier
        1.0 — neutral, falls back to its base weight. Above 50% scales up
        toward max_multiplier; below 50% scales down toward min_multiplier.
        """
        track = self._tracks.get(source)
        if track is None or track.n_observed < self.min_observations:
            return 1.0  # not enough data yet — trust the base weight as-is

        # hit_rate of 0.5 → 1.0x ; hit_rate of 1.0 → max_multiplier ; 0.0 → min_multiplier
        hr = track.ewma_hit_rate
        if hr >= 0.5:
            frac = (hr - 0.5) / 0.5
            return 1.0 + frac * (self.max_multiplier - 1.0)
        else:
            frac = (0.5 - hr) / 0.5
            return 1.0 - frac * (1.0 - self.min_multiplier)

    def effective_weights(self) -> dict[str, float]:
        """
        Return base_weights scaled by each source's current performance
        multiplier, renormalised to sum to the same total as base_weights
        (so the overall signal scale doesn't drift over time).
        """
        base_total = sum(self.base_weights.values())
        scaled = {s: w * self.multiplier(s) for s, w in self.base_weights.items()}
        scaled_total = sum(scaled.values())

        if scaled_total <= 0:
            return dict(self.base_weights)

        renorm_factor = base_total / scaled_total
        return {s: w * renorm_factor for s, w in scaled.items()}

    def status_report(self) -> dict[str, dict[str, float]]:
        """Diagnostic snapshot — useful for the dashboard / logs."""
        return {
            source: {
                "hit_rate":    round(track.ewma_hit_rate, 3),
                "n_observed":  track.n_observed,
                "multiplier":  round(self.multiplier(source), 3),
                "base_weight": self.base_weights.get(source, 0.0),
            }
            for source, track in self._tracks.items()
        }

    def reset(self, source: str | None = None) -> None:
        """Reset tracking for one source, or all sources if None."""
        if source is None:
            self._tracks = {s: SourceTrack() for s in self.base_weights}
        else:
            self._tracks[source] = SourceTrack()
        logger.debug(f"AdaptiveWeightTracker reset: {source or 'all sources'}")
