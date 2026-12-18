"""
trading_ai.models.meta_labeling
==================================
Meta-labeling: a secondary model that predicts whether the PRIMARY
model's directional call will actually be profitable, used purely to
filter/size trades rather than to pick direction.

Why this helps
----------------
A primary model optimised for directional accuracy treats a "should I
go long or short" decision as one job. But "was this specific long call
actually a good trade" is a DIFFERENT, narrower question that a second
model can specialise in — and getting it right trades recall for
precision, which is the right trade once trading costs are real: it's
far cheaper to skip a few mediocre setups than to pay commission and
slippage on them.

Pipeline
--------
  1. Primary model (e.g. XGBoostModel) makes a directional call.
  2. For every historical bar, check via triple-barrier whether THAT
     call would have been profitable (label = 1) or not (label = 0).
  3. Train a secondary classifier on [primary model's features +
     primary model's own confidence] → P(profitable | primary said X).
  4. At inference time: only act on the primary's call if the
     secondary model's P(profitable) clears a threshold; use that
     probability to scale position size.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from loguru import logger
from sklearn.ensemble import RandomForestClassifier

from trading_ai.models.base import AbstractMLModel, FeatureEngineer, Prediction
from trading_ai.models.labeling import TripleBarrierConfig, triple_barrier_labels


@dataclass(frozen=True)
class MetaLabel:
    """Output of the meta-labeling layer for a single bar."""
    primary_direction: int       # what the primary model said: -1/0/+1
    take_trade:        bool      # secondary model's verdict
    p_profitable:      float     # secondary model's confidence
    size_multiplier:   float     # suggested position-size scaling, 0–1


class MetaLabeler:
    """
    Wraps a trained primary AbstractMLModel with a secondary filter.

    Usage
    -----
    primary  = XGBoostModel(...)
    primary.train(df)

    meta = MetaLabeler(primary)
    meta.fit(df)                       # trains the secondary filter

    verdict = meta.predict(df)
    if verdict.take_trade:
        size = base_size * verdict.size_multiplier
    """

    def __init__(
        self,
        primary_model: AbstractMLModel,
        barrier_config: TripleBarrierConfig | None = None,
        min_probability: float = 0.55,
    ) -> None:
        self.primary = primary_model
        self.barrier_config = barrier_config or TripleBarrierConfig(max_holding_bars=10)
        self.min_probability = min_probability
        self._secondary: RandomForestClassifier | None = None
        self._fitted = False

    def fit(self, df: pd.DataFrame) -> dict[str, float]:
        """
        Train the secondary model.

        For each historical bar, get the primary model's directional call
        (would have been made if the model existed then), label whether
        that specific call was actually profitable using triple-barrier
        outcomes, and fit a classifier on [features, primary_confidence]
        → was_profitable.
        """
        if not self.primary.is_trained:
            raise ValueError("Primary model must be trained before fitting MetaLabeler")

        barriers = triple_barrier_labels(df, self.barrier_config)
        n = len(df)
        max_hold = self.barrier_config.max_holding_bars

        # Walk forward generating primary predictions in a leakage-safe way:
        # at bar i, only features up to and including bar i are visible.
        meta_X: list[list[float]] = []
        meta_y: list[int] = []

        min_lookback = 60  # don't bother predicting on tiny histories
        for i in range(min_lookback, n - max_hold):
            window = df.iloc[: i + 1]
            try:
                pred = self.primary.predict(window)
            except Exception:
                continue

            if pred.direction == 0:
                continue  # primary said "flat" — nothing for meta-labeler to judge

            barrier_label = int(barriers["label"].iloc[i])
            # Was the primary's call correct in direction AND did it hit
            # the favourable barrier (not just drift in the right direction)?
            was_profitable = 1 if (
                (pred.direction == 1 and barrier_label == 1) or
                (pred.direction == -1 and barrier_label == -1)
            ) else 0

            feature_row = list(pred.raw_scores.values()) if pred.raw_scores else [pred.confidence]
            feature_row = feature_row + [pred.confidence, float(pred.direction)]
            meta_X.append(feature_row)
            meta_y.append(was_profitable)

        if len(meta_X) < 30 or len(set(meta_y)) < 2:
            logger.warning(
                f"MetaLabeler: insufficient/degenerate training data "
                f"(n={len(meta_X)}, classes={set(meta_y)}) — secondary filter disabled"
            )
            self._fitted = False
            return {"n_samples": len(meta_X), "fitted": False}

        X_arr = np.array(meta_X, dtype=np.float64)
        y_arr = np.array(meta_y, dtype=np.int64)

        self._secondary = RandomForestClassifier(
            n_estimators=200,
            max_depth=4,
            min_samples_leaf=10,
            class_weight="balanced",
            random_state=42,
            n_jobs=-1,
        )
        self._secondary.fit(X_arr, y_arr)
        self._fitted = True

        base_rate = float(y_arr.mean())
        train_acc = float(self._secondary.score(X_arr, y_arr))
        logger.info(
            f"MetaLabeler fitted: n={len(meta_X)} base_profitable_rate={base_rate:.1%} "
            f"train_acc={train_acc:.1%}"
        )
        return {"n_samples": len(meta_X), "base_rate": base_rate,
                "train_accuracy": train_acc, "fitted": True}

    def predict(self, df: pd.DataFrame) -> MetaLabel:
        """
        Get the primary model's call and the secondary filter's verdict
        on whether to actually take it.
        """
        pred = self.primary.predict(df)

        if pred.direction == 0:
            return MetaLabel(primary_direction=0, take_trade=False,
                             p_profitable=0.0, size_multiplier=0.0)

        if not self._fitted or self._secondary is None:
            # No secondary filter available — pass through primary's call
            # unfiltered (degrades gracefully rather than blocking trading).
            return MetaLabel(
                primary_direction=pred.direction,
                take_trade=pred.is_actionable,
                p_profitable=pred.probability,
                size_multiplier=1.0,
            )

        feature_row = list(pred.raw_scores.values()) if pred.raw_scores else [pred.confidence]
        feature_row = np.array([feature_row + [pred.confidence, float(pred.direction)]])

        p_profitable = float(self._secondary.predict_proba(feature_row)[0][1])
        take_trade   = p_profitable >= self.min_probability

        # Size multiplier: scale smoothly from min_probability→1.0 maps to 0→1,
        # rather than a hard cliff, so sizing responds proportionally to
        # how confident the secondary filter is.
        size_multiplier = 0.0
        if take_trade:
            span = max(1e-6, 1.0 - self.min_probability)
            size_multiplier = float(np.clip((p_profitable - self.min_probability) / span, 0.0, 1.0))
            size_multiplier = 0.3 + 0.7 * size_multiplier  # floor at 30% so a just-barely-passing trade isn't zeroed

        return MetaLabel(
            primary_direction=pred.direction,
            take_trade=take_trade,
            p_profitable=p_profitable,
            size_multiplier=size_multiplier,
        )

    @property
    def is_fitted(self) -> bool:
        return self._fitted
