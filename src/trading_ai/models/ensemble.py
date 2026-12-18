"""
trading_ai.models.ensemble
===========================
Ensemble that combines multiple ML models with dynamic weighting.

Weighting strategies
--------------------
  EQUAL       : all models weighted equally
  CONFIDENCE  : weight by each model's prediction confidence
  PERFORMANCE : weight by recent rolling accuracy on a holdout
  STACKING    : meta-learner trained on model outputs (logistic regression)

The ensemble exposes the same AbstractMLModel interface so it can
be hot-swapped with any single model in the decision engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.models.base import AbstractMLModel, Prediction


class WeightingStrategy(str, Enum):
    EQUAL       = "equal"
    CONFIDENCE  = "confidence"
    PERFORMANCE = "performance"
    STACKING    = "stacking"


@dataclass
class ModelWeight:
    """Tracks a model's current weight and rolling performance."""
    model:          AbstractMLModel
    weight:         float   = 1.0
    recent_acc:     float   = 0.5     # rolling accuracy on recent bars
    recent_correct: int     = 0
    recent_total:   int     = 0
    history:        list[tuple[int, int]] = field(default_factory=list)  # (predicted, actual)


class ModelEnsemble(AbstractMLModel):
    """
    Confidence-weighted ensemble of heterogeneous ML models.

    Parameters
    ----------
    models    : List of trained AbstractMLModel instances
    strategy  : How to weight model votes (default: CONFIDENCE)
    min_models: Minimum models required for a prediction (default: 1)
    """

    def __init__(
        self,
        models:     list[AbstractMLModel] | None = None,
        strategy:   WeightingStrategy = WeightingStrategy.CONFIDENCE,
        min_models: int   = 1,
        lookback:   int   = 500,
    ) -> None:
        super().__init__(name="ensemble", lookback=lookback)
        self._model_weights: list[ModelWeight] = []
        self.strategy   = strategy
        self.min_models = min_models
        self._meta_model: Any = None   # for STACKING

        if models:
            for m in models:
                self.add_model(m)

    # ── Model management ────────────────────────────────────

    def add_model(self, model: AbstractMLModel, initial_weight: float = 1.0) -> None:
        """Add a model to the ensemble."""
        self._model_weights.append(ModelWeight(model=model, weight=initial_weight))
        logger.debug(f"Ensemble: added {model.name!r} (total models: {len(self._model_weights)})")

    def remove_model(self, name: str) -> bool:
        """Remove a model by name. Returns True if found."""
        before = len(self._model_weights)
        self._model_weights = [mw for mw in self._model_weights if mw.model.name != name]
        return len(self._model_weights) < before

    @property
    def models(self) -> list[AbstractMLModel]:
        return [mw.model for mw in self._model_weights]

    # ── Training ────────────────────────────────────────────

    def train(self, df: pd.DataFrame, forward_bars: int = 5) -> dict[str, float]:
        """
        Train all member models on df.

        For STACKING: additionally trains a meta-learner on the
        out-of-fold predictions of each member.
        """
        all_metrics: dict[str, float] = {}

        for mw in self._model_weights:
            logger.info(f"Training ensemble member: {mw.model.name}")
            try:
                metrics = mw.model.train(df, forward_bars)
                all_metrics.update({f"{mw.model.name}_{k}": v for k, v in metrics.items()})
            except Exception as exc:
                logger.error(f"Failed to train {mw.model.name!r}: {exc}")

        self._trained = any(mw.model.is_trained for mw in self._model_weights)

        if self.strategy == WeightingStrategy.STACKING and self._trained:
            self._fit_stacker(df, forward_bars)

        return all_metrics

    def _fit_stacker(self, df: pd.DataFrame, forward_bars: int) -> None:
        """Train a logistic regression meta-learner on member predictions."""
        from sklearn.linear_model import LogisticRegression

        # Collect member predictions on a holdout slice
        holdout = df.tail(200)
        meta_X: list[list[float]] = []
        meta_y: list[int] = []
        label_map = {-1: 0, 0: 1, 1: 2}

        for i in range(30, len(holdout)):
            chunk = holdout.iloc[:i]
            row_feats = []
            for mw in self._model_weights:
                if mw.model.is_trained:
                    try:
                        pred = mw.model.predict(chunk)
                        scores = pred.raw_scores
                        row_feats.extend([scores.get("short", 0),
                                          scores.get("flat", 0),
                                          scores.get("long", 0)])
                    except Exception:
                        row_feats.extend([0.33, 0.33, 0.33])

            future_ret = (holdout["close"].iloc[min(i + forward_bars, len(holdout) - 1)]
                          / holdout["close"].iloc[i]) - 1
            raw_label  = 1 if future_ret > 0.003 else -1 if future_ret < -0.003 else 0
            meta_X.append(row_feats)
            meta_y.append(label_map.get(raw_label, 1))

        if len(set(meta_y)) < 2:
            return

        self._meta_model = LogisticRegression(max_iter=500, random_state=42)
        self._meta_model.fit(np.array(meta_X), np.array(meta_y))
        logger.info("Ensemble stacker fitted")

    # ── Prediction ──────────────────────────────────────────

    def predict(self, df: pd.DataFrame) -> Prediction:
        """
        Generate ensemble prediction.

        Each trained member casts a vote; votes are weighted by the
        chosen strategy and aggregated into a final direction + confidence.
        """
        self._require_trained()

        predictions = self._collect_predictions(df)
        if len(predictions) < self.min_models:
            return Prediction(direction=0, probability=0.33, confidence=0.0,
                              model_name=self.name)

        if self.strategy == WeightingStrategy.STACKING and self._meta_model is not None:
            return self._stack_predict(predictions)

        return self._weighted_vote(predictions)

    def _collect_predictions(self, df: pd.DataFrame) -> list[tuple[ModelWeight, Prediction]]:
        """Get predictions from all trained members."""
        results = []
        for mw in self._model_weights:
            if not mw.model.is_trained:
                continue
            try:
                pred = mw.model.predict(df)
                results.append((mw, pred))
            except Exception as exc:
                logger.warning(f"Prediction failed for {mw.model.name!r}: {exc}")
        return results

    def _weighted_vote(
        self,
        predictions: list[tuple[ModelWeight, Prediction]],
    ) -> Prediction:
        """Aggregate votes via weighted sum of class probabilities."""
        weights = self._get_weights(predictions)

        # Weighted average of class probabilities
        short_score = 0.0
        flat_score  = 0.0
        long_score  = 0.0
        total_w     = sum(weights)

        for (mw, pred), w in zip(predictions, weights):
            short_score += pred.raw_scores.get("short", 0.33) * w
            flat_score  += pred.raw_scores.get("flat",  0.33) * w
            long_score  += pred.raw_scores.get("long",  0.33) * w

        if total_w > 0:
            short_score /= total_w
            flat_score  /= total_w
            long_score  /= total_w

        probs = np.array([short_score, flat_score, long_score])
        probs /= probs.sum()

        label_idx    = int(np.argmax(probs))
        direction    = {0: -1, 1: 0, 2: 1}[label_idx]
        probability  = float(probs[label_idx])
        confidence   = max(0.0, min(1.0, (probability - 0.333) / 0.667))

        # Agreement bonus: if all models agree, boost confidence
        directions = [pred.direction for _, pred in predictions]
        agreement  = directions.count(direction) / len(directions)
        confidence = min(1.0, confidence * (0.7 + 0.3 * agreement))

        return Prediction(
            direction=direction,
            probability=probability,
            confidence=confidence,
            raw_scores={"short": float(probs[0]), "flat": float(probs[1]), "long": float(probs[2])},
            model_name=self.name,
        )

    def _stack_predict(self, predictions: list[tuple[ModelWeight, Prediction]]) -> Prediction:
        """Use meta-learner for final prediction."""
        row: list[float] = []
        for mw, pred in predictions:
            row.extend([pred.raw_scores.get("short", 0.33),
                        pred.raw_scores.get("flat",  0.33),
                        pred.raw_scores.get("long",  0.33)])

        probs       = self._meta_model.predict_proba([row])[0]
        label_idx   = int(np.argmax(probs))
        direction   = {0: -1, 1: 0, 2: 1}[label_idx]
        probability = float(probs[label_idx])
        confidence  = max(0.0, min(1.0, (probability - 0.333) / 0.667))

        return Prediction(
            direction=direction,
            probability=probability,
            confidence=confidence,
            raw_scores={"short": float(probs[0]), "flat": float(probs[1]), "long": float(probs[2])},
            model_name=f"{self.name}+stack",
        )

    def _get_weights(
        self,
        predictions: list[tuple[ModelWeight, Prediction]],
    ) -> list[float]:
        """Compute per-model weights based on strategy."""
        if self.strategy == WeightingStrategy.EQUAL:
            return [1.0] * len(predictions)

        elif self.strategy == WeightingStrategy.CONFIDENCE:
            return [max(0.01, pred.confidence) for _, pred in predictions]

        elif self.strategy == WeightingStrategy.PERFORMANCE:
            return [max(0.01, mw.recent_acc) for mw, _ in predictions]

        return [1.0] * len(predictions)

    def update_performance(self, symbol: str, actual_direction: int, bars_back: int = 1) -> None:
        """
        Update each model's rolling accuracy based on whether recent
        predictions were correct. Call this after each bar closes.
        """
        window = 20
        for mw in self._model_weights:
            if mw.history:
                predicted, _ = mw.history[-bars_back] if len(mw.history) >= bars_back else (0, 0)
                correct = 1 if predicted == actual_direction else 0
                mw.history.append((predicted, actual_direction))
                if len(mw.history) > window:
                    mw.history.pop(0)
                mw.recent_acc = sum(1 for p, a in mw.history if p == a) / max(len(mw.history), 1)

    # ── Diagnostics ─────────────────────────────────────────

    def summary(self) -> pd.DataFrame:
        """Return a summary DataFrame of all member models."""
        rows = []
        for mw in self._model_weights:
            rows.append({
                "model":      mw.model.name,
                "trained":    mw.model.is_trained,
                "weight":     mw.weight,
                "recent_acc": f"{mw.recent_acc:.1%}",
            })
        return pd.DataFrame(rows)
