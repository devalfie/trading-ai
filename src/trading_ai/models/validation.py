"""
trading_ai.models.validation
==============================
Purged & embargoed cross-validation for time-series with overlapping
labels (López de Prado, "Advances in Financial Machine Learning", ch. 7).

Why plain TimeSeriesSplit lies to you
---------------------------------------
A label generated at bar i using `forward_bars=5` depends on bars
[i, i+5]. If a CV fold boundary falls inside that window, the training
set on one side and the validation set on the other share overlapping
information — the model effectively gets to peek at validation-adjacent
data through the label construction itself, even though no raw feature
leaks. The result: validation accuracy that's systematically too
optimistic, sometimes dramatically so.

PurgedKFold fixes this by:
  1. PURGING  — removing training samples whose label window overlaps
                the validation window at all.
  2. EMBARGO  — additionally removing a buffer of training samples
                immediately AFTER the validation window, since
                features at those bars (rolling indicators) can still
                leak information backward from the validation set.

This is a drop-in replacement for sklearn's TimeSeriesSplit — it
implements the same `.split(X)` generator protocol.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from loguru import logger


@dataclass
class PurgedKFold:
    """
    K-fold cross-validator for time series with label look-ahead windows.

    Parameters
    ----------
    n_splits      : Number of folds
    label_horizon : How many bars forward each label depends on
                    (must match the `forward_bars` used to build labels)
    embargo_bars  : Extra buffer removed after the validation window,
                    as a guard against indicator-based feature leakage
                    (rolling features computed near the fold boundary
                    can still encode information from the other side).
                    Defaults to label_horizon if not given.

    Usage
    -----
    pkf = PurgedKFold(n_splits=5, label_horizon=5, embargo_bars=5)
    for train_idx, val_idx in pkf.split(X):
        model.fit(X[train_idx], y[train_idx])
        score = model.score(X[val_idx], y[val_idx])
    """
    n_splits:      int = 5
    label_horizon: int = 5
    embargo_bars:  int | None = None

    def __post_init__(self) -> None:
        if self.embargo_bars is None:
            self.embargo_bars = self.label_horizon

    def split(self, X: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
        """
        Generate (train_idx, val_idx) pairs.

        Validation folds are contiguous, non-overlapping, chronologically
        ordered blocks (same as TimeSeriesSplit's test folds conceptually,
        but here every fold is used for validation exactly once, not just
        a growing-window scheme — this matches standard k-fold semantics
        while still respecting the time-series purge/embargo requirement).
        """
        n = len(X)
        fold_sizes = np.full(self.n_splits, n // self.n_splits, dtype=int)
        fold_sizes[: n % self.n_splits] += 1

        indices = np.arange(n)
        current = 0
        folds = []
        for size in fold_sizes:
            folds.append(indices[current: current + size])
            current += size

        splits = []
        h = self.label_horizon
        e = self.embargo_bars

        for fold in folds:
            val_start, val_end = fold[0], fold[-1]

            # Purge window: anything whose label horizon overlaps
            # [val_start, val_end] must be excluded from training.
            purge_start = max(0, val_start - h)
            embargo_end = min(n, val_end + 1 + e)

            train_mask = np.ones(n, dtype=bool)
            train_mask[purge_start: embargo_end] = False

            train_idx = indices[train_mask]
            val_idx   = fold

            if len(train_idx) == 0:
                logger.warning("PurgedKFold: a fold left zero training samples — "
                               "n_splits too high relative to embargo/horizon size")
                continue

            splits.append((train_idx, val_idx))

        return splits

    def get_n_splits(self) -> int:
        return self.n_splits


def purged_cv_score(
    model_factory,
    X: np.ndarray,
    y: np.ndarray,
    n_splits: int = 5,
    label_horizon: int = 5,
    embargo_bars: int | None = None,
    scorer=None,
) -> dict[str, float]:
    """
    Convenience wrapper: run purged CV and return aggregate score stats.

    Parameters
    ----------
    model_factory : Zero-arg callable returning a fresh, unfit estimator
                    (e.g. `lambda: xgb.XGBClassifier(**params)`)
    scorer        : Callable(y_true, y_pred) -> float. Defaults to accuracy.

    Returns
    -------
    dict with mean/std/per-fold scores — directly comparable to the
    naive TimeSeriesSplit numbers so you can see how much the original
    CV was overstating performance.
    """
    from sklearn.metrics import accuracy_score
    scorer = scorer or accuracy_score

    pkf = PurgedKFold(n_splits=n_splits, label_horizon=label_horizon, embargo_bars=embargo_bars)
    scores = []

    for fold_i, (train_idx, val_idx) in enumerate(pkf.split(X)):
        model = model_factory()
        model.fit(X[train_idx], y[train_idx])
        preds = model.predict(X[val_idx])
        score = scorer(y[val_idx], preds)
        scores.append(score)
        logger.debug(f"PurgedKFold fold {fold_i+1}/{n_splits}: "
                     f"train={len(train_idx)} val={len(val_idx)} score={score:.4f}")

    result: dict[str, Any] = {
        "mean_score": float(np.mean(scores)),
        "std_score":  float(np.std(scores)),
        "fold_scores": scores,
        "n_folds_run": len(scores),
    }
    return result


def compare_naive_vs_purged(
    model_factory,
    X: np.ndarray,
    y: np.ndarray,
    n_splits: int = 5,
    label_horizon: int = 5,
) -> dict[str, dict]:
    """
    Run BOTH naive TimeSeriesSplit and PurgedKFold on the same data and
    report both — this is the diagnostic you want when first adopting
    purged CV, to see exactly how inflated the naive number was.
    """
    from sklearn.metrics import accuracy_score
    from sklearn.model_selection import TimeSeriesSplit

    naive_scores = []
    tscv = TimeSeriesSplit(n_splits=n_splits)
    for train_idx, val_idx in tscv.split(X):
        model = model_factory()
        model.fit(X[train_idx], y[train_idx])
        naive_scores.append(accuracy_score(y[val_idx], model.predict(X[val_idx])))

    purged = purged_cv_score(model_factory, X, y, n_splits=n_splits, label_horizon=label_horizon)

    naive_mean = float(np.mean(naive_scores))
    gap = naive_mean - purged["mean_score"]

    logger.info(
        f"CV comparison — naive TimeSeriesSplit: {naive_mean:.4f} | "
        f"purged+embargoed: {purged['mean_score']:.4f} | "
        f"optimism gap: {gap:+.4f}"
    )

    report: dict[str, Any] = {
        "naive":  {"mean_score": naive_mean, "fold_scores": naive_scores},
        "purged": purged,
        "optimism_gap": gap,
    }
    return report
