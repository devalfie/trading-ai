"""
trading_ai.models.xgboost_model
================================
XGBoost gradient-boosted tree classifier for directional prediction.

Features:
  - Optionally uses SHAP for feature importance (AI explainability)
  - Walk-forward cross-validation built in
  - Automatic hyperparameter search via Optuna (optional)
  - Class-weight handling for imbalanced labels
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sklearn.metrics import accuracy_score
from sklearn.model_selection import TimeSeriesSplit

from trading_ai.models.base import AbstractMLModel, Prediction
from trading_ai.models.labeling import (
    TripleBarrierConfig,
    atr_relative_labels,
    triple_barrier_labels,
)
from trading_ai.models.validation import PurgedKFold


class XGBoostModel(AbstractMLModel):
    """
    XGBoost directional classifier.

    Predicts whether the asset will go UP (+1), DOWN (-1), or FLAT (0)
    over the next `forward_bars` bars.

    Parameters
    ----------
    name             : Model identifier
    lookback         : Training window in bars
    forward_bars     : Prediction horizon in bars (used by "fixed_pct" and
                       "atr_relative" labeling; ignored by "triple_barrier",
                       which uses TripleBarrierConfig.max_holding_bars instead)
    n_cv_folds       : Cross-validation folds for evaluation
    labeling_scheme  : "fixed_pct" (original behaviour, default — kept for
                       backward compatibility) | "atr_relative" (threshold
                       scales with market volatility) | "triple_barrier"
                       (path-dependent TP/SL/time-exit labeling — the most
                       honest of the three, see models.labeling)
    validation_scheme: "naive" (original TimeSeriesSplit, default) |
                       "purged" (PurgedKFold — removes label-overlap leakage,
                       see models.validation). Purged CV will report a lower,
                       more honest accuracy number; that's expected and correct.
    barrier_config   : TripleBarrierConfig, only used when
                       labeling_scheme="triple_barrier"
    """

    DEFAULT_PARAMS: dict[str, Any] = {
        "n_estimators":       500,
        "learning_rate":      0.05,
        "max_depth":          6,
        "min_child_weight":   5,
        "subsample":          0.8,
        "colsample_bytree":   0.8,
        "gamma":              0.1,
        "reg_alpha":          0.1,
        "reg_lambda":         1.0,
        "use_label_encoder":  False,
        "eval_metric":        "mlogloss",
        "random_state":       42,
        "n_jobs":             -1,
        "verbosity":          0,
    }

    def __init__(
        self,
        name:         str   = "xgboost",
        lookback:     int   = 500,
        forward_bars: int   = 5,
        n_cv_folds:   int   = 5,
        params:       dict[str, Any] | None = None,
        labeling_scheme:   str = "fixed_pct",
        validation_scheme: str = "naive",
        barrier_config:    TripleBarrierConfig | None = None,
    ) -> None:
        super().__init__(name, lookback)
        self.forward_bars = forward_bars
        self.n_cv_folds   = n_cv_folds
        self._params      = {**self.DEFAULT_PARAMS, **(params or {})}
        self._label_map   = {-1: 0, 0: 1, 1: 2}   # XGBoost needs 0-indexed labels
        self._inv_label   = {0: -1, 1: 0, 2: 1}

        valid_labeling = {"fixed_pct", "atr_relative", "triple_barrier"}
        valid_validation = {"naive", "purged"}
        if labeling_scheme not in valid_labeling:
            raise ValueError(f"labeling_scheme must be one of {valid_labeling}")
        if validation_scheme not in valid_validation:
            raise ValueError(f"validation_scheme must be one of {valid_validation}")

        self.labeling_scheme   = labeling_scheme
        self.validation_scheme = validation_scheme
        self.barrier_config    = barrier_config or TripleBarrierConfig()
        self.last_cv_report:   dict[str, Any] = {}

    def _import_xgb(self) -> Any:
        try:
            import xgboost as xgb  # type: ignore[import]
            return xgb
        except ImportError as exc:
            raise ImportError(
                "XGBoost not found. Install with: pip install xgboost"
            ) from exc

    # ── Training ─────────────────────────────────────────────

    def train(self, df: pd.DataFrame, forward_bars: int | None = None) -> dict[str, float]:
        """
        Train XGBoost on OHLCV data.

        Labels come from self.labeling_scheme; CV comes from
        self.validation_scheme. Both default to the original
        fixed-percentage / naive-TimeSeriesSplit behaviour for backward
        compatibility — set them explicitly in __init__ to opt into the
        more honest (and more conservative) alternatives.
        """
        xgb = self._import_xgb()
        fwd  = forward_bars or self.forward_bars

        df = df.tail(self.lookback).copy()
        logger.info(
            f"Training XGBoostModel on {len(df)} bars (fwd={fwd}, "
            f"labels={self.labeling_scheme}, cv={self.validation_scheme})"
        )

        X = self.feature_engineer.fit_transform(df)
        y_raw, trim = self._build_labels(df, fwd)

        # Remove tail rows whose label couldn't be fully evaluated
        X     = X[:-trim] if trim > 0 else X
        y_raw = y_raw[:-trim] if trim > 0 else y_raw

        # Map to 0-indexed classes
        y = np.array([self._label_map.get(int(lbl), 1) for lbl in y_raw])

        cv_accs, cv_report = self._run_cv(xgb, X, y, fwd)
        self.last_cv_report = cv_report

        # Final model on all data
        self._model = xgb.XGBClassifier(**self._params)
        self._model.fit(X, y, verbose=False)
        self._trained = True

        mean_acc = float(np.mean(cv_accs)) if cv_accs else 0.0
        logger.info(f"XGBoost trained — CV accuracy ({self.validation_scheme}): {mean_acc:.3f}")

        return {
            "cv_accuracy":     mean_acc,
            "cv_accuracy_std": float(np.std(cv_accs)) if cv_accs else 0.0,
            "n_features":      X.shape[1],
            "n_samples":       X.shape[0],
            "labeling_scheme": self.labeling_scheme,
            "validation_scheme": self.validation_scheme,
        }

    def _build_labels(self, df: pd.DataFrame, fwd: int) -> tuple[np.ndarray, int]:
        """
        Dispatch to the configured labeling scheme.

        Returns (labels, n_trailing_rows_to_drop) — the trailing rows are
        ones whose label couldn't be fully evaluated (insufficient forward
        data) and must be excluded from both X and y before fitting.
        """
        if self.labeling_scheme == "fixed_pct":
            return self._make_labels(df, forward_bars=fwd, threshold=0.003), fwd

        if self.labeling_scheme == "atr_relative":
            labels = atr_relative_labels(df, forward_bars=fwd, atr_multiplier=0.75)
            return labels, fwd

        # triple_barrier
        barriers = triple_barrier_labels(df, self.barrier_config)
        labels = barriers["label"].values
        return labels, self.barrier_config.max_holding_bars

    def _run_cv(self, xgb: Any, X: np.ndarray, y: np.ndarray, fwd: int) -> tuple[list[float], dict[str, Any]]:
        """Dispatch to naive TimeSeriesSplit or PurgedKFold, returning per-fold accuracies."""
        cv_accs: list[float] = []

        if self.validation_scheme == "purged":
            label_horizon = (self.barrier_config.max_holding_bars
                             if self.labeling_scheme == "triple_barrier" else fwd)
            pkf = PurgedKFold(n_splits=self.n_cv_folds, label_horizon=label_horizon)
            splits = pkf.split(X)
        else:
            tscv = TimeSeriesSplit(n_splits=self.n_cv_folds)
            splits = list(tscv.split(X))

        for fold, (train_idx, val_idx) in enumerate(splits):
            if len(train_idx) == 0 or len(val_idx) == 0:
                continue
            model_tmp = xgb.XGBClassifier(**self._params)
            model_tmp.fit(
                X[train_idx], y[train_idx],
                eval_set=[(X[val_idx], y[val_idx])],
                verbose=False,
            )
            preds = model_tmp.predict(X[val_idx])
            acc   = accuracy_score(y[val_idx], preds)
            cv_accs.append(acc)
            logger.debug(f"  Fold {fold+1}/{self.n_cv_folds} [{self.validation_scheme}]: acc={acc:.3f}")

        return cv_accs, {"scheme": self.validation_scheme, "n_folds": len(cv_accs)}

    # ── Prediction ───────────────────────────────────────────

    def predict(self, df: pd.DataFrame) -> Prediction:
        """Predict direction from the last bar in df."""
        self._require_trained()

        X = self.feature_engineer.transform(df)[-1].reshape(1, -1)

        label_idx    = int(self._model.predict(X)[0])
        probabilities = self._model.predict_proba(X)[0]

        direction = self._inv_label.get(label_idx, 0)
        prob      = float(probabilities[label_idx])
        confidence = (prob - 0.333) / 0.667  # rescale: 1/3 → 1.0

        return Prediction(
            direction=direction,
            probability=prob,
            confidence=max(0.0, min(1.0, confidence)),
            raw_scores={
                "short": float(probabilities[0]),
                "flat":  float(probabilities[1]),
                "long":  float(probabilities[2]),
            },
            model_name=self.name,
        )

    # ── Portable persistence (no pickle) ─────────────────────

    PORTABLE_FORMAT = "trading-ai/xgboost/v1"

    def save_portable(self, directory: Path | str) -> Path:
        """
        Save as plain files that cannot execute code when loaded:
        ``booster.json`` (XGBoost's own JSON format) and ``meta.json``
        (settings, feature names, scaler statistics, CV report).
        Unlike pickle, a tampered file can at worst give bad predictions.
        """
        self._require_trained()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self._model.get_booster().save_model(str(directory / "booster.json"))
        fe = self.feature_engineer
        scaler = fe._scaler
        meta = {
            "format":            self.PORTABLE_FORMAT,
            "name":              self.name,
            "lookback":          self.lookback,
            "forward_bars":      self.forward_bars,
            "n_cv_folds":        self.n_cv_folds,
            "params":            {k: v for k, v in self._params.items()
                                  if isinstance(v, (int, float, str, bool)) or v is None},
            "labeling_scheme":   self.labeling_scheme,
            "validation_scheme": self.validation_scheme,
            "feature_names":     list(fe.feature_names),
            "fe_settings":       {"lookback": fe.lookback, "n_lags": fe.n_lags,
                                  "include_time": fe.include_time, "standardise": fe.standardise},
            "scaler_mean":       scaler.mean_.tolist() if fe.standardise else None,
            "scaler_scale":      scaler.scale_.tolist() if fe.standardise else None,
            "cv_report":         _jsonable(self.last_cv_report),
        }
        (directory / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return directory

    @classmethod
    def load_portable(cls, directory: Path | str) -> XGBoostModel:
        """Load a model written by :meth:`save_portable`."""
        directory = Path(directory)
        meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
        if meta.get("format") != cls.PORTABLE_FORMAT:
            raise ValueError(f"Unsupported model format: {meta.get('format')!r}")
        model = cls(
            name=meta["name"], lookback=meta["lookback"], forward_bars=meta["forward_bars"],
            n_cv_folds=meta["n_cv_folds"], params=meta["params"],
            labeling_scheme=meta["labeling_scheme"], validation_scheme=meta["validation_scheme"],
        )
        xgb = model._import_xgb()
        clf = xgb.XGBClassifier(**model._params)
        clf.load_model(str(directory / "booster.json"))
        model._model = clf

        fe = model.feature_engineer
        settings = meta["fe_settings"]
        fe.lookback, fe.n_lags = settings["lookback"], settings["n_lags"]
        fe.include_time, fe.standardise = settings["include_time"], settings["standardise"]
        fe.feature_names = list(meta["feature_names"])
        if fe.standardise:
            mean = np.asarray(meta["scaler_mean"], dtype=float)
            scale = np.asarray(meta["scaler_scale"], dtype=float)
            fe._scaler.mean_ = mean
            fe._scaler.scale_ = scale
            fe._scaler.var_ = scale**2
            fe._scaler.n_features_in_ = len(mean)
            fe._scaler.n_samples_seen_ = 1
        fe._fitted = True
        model.last_cv_report = meta.get("cv_report") or {}
        model._trained = True
        return model

    # ── Feature Importance ───────────────────────────────────

    def feature_importance(self) -> pd.Series:
        """Return feature importances sorted descending."""
        self._require_trained()
        importances = self._model.feature_importances_
        names       = (self.feature_engineer.feature_names
                       if self.feature_engineer.feature_names
                       else [f"feat_{i}" for i in range(len(importances))])
        return pd.Series(importances, index=names[:len(importances)]).sort_values(ascending=False)

    def shap_values(self, df: pd.DataFrame) -> dict[str, float] | None:
        """
        Compute SHAP values for the last bar.

        Returns dict of feature → shap_value (for the predicted class),
        or None if shap is not installed.
        """
        try:
            import shap  # type: ignore[import]
            X = self.feature_engineer.transform(df)[-10:]
            explainer = shap.TreeExplainer(self._model)
            values    = explainer.shap_values(X)
            # values shape: (n_classes, n_samples, n_features)
            last_vals  = values[self._model.predict(X[-1:])[0]][-1]
            names      = self.feature_engineer.feature_names or [f"f{i}" for i in range(len(last_vals))]
            result: dict[str, float] = dict(zip(names, [float(v) for v in last_vals]))
            return dict(sorted(result.items(), key=lambda x: abs(x[1]), reverse=True))
        except ImportError:
            return None

    # ── Optuna hyperparameter search (optional) ──────────────

    def tune(self, df: pd.DataFrame, n_trials: int = 50) -> dict[str, Any]:
        """
        Run Optuna hyperparameter optimisation.

        Requires: pip install optuna
        """
        try:
            import optuna  # type: ignore[import]
            optuna.logging.set_verbosity(optuna.logging.WARNING)
        except ImportError:
            logger.warning("Optuna not installed — skipping hyperparameter tuning")
            return self._params

        xgb   = self._import_xgb()
        fwd   = self.forward_bars
        df    = df.tail(self.lookback).copy()
        X     = self.feature_engineer.fit_transform(df)
        y_raw = self._make_labels(df, forward_bars=fwd, threshold=0.003)
        X     = X[:-fwd]
        y     = np.array([self._label_map.get(int(l), 1) for l in y_raw[:-fwd]])
        tscv  = TimeSeriesSplit(n_splits=3)

        def objective(trial: Any) -> float:
            params = {
                "n_estimators":     trial.suggest_int("n_estimators", 100, 1000),
                "learning_rate":    trial.suggest_float("learning_rate", 0.01, 0.3, log=True),
                "max_depth":        trial.suggest_int("max_depth", 3, 10),
                "min_child_weight": trial.suggest_int("min_child_weight", 1, 10),
                "subsample":        trial.suggest_float("subsample", 0.6, 1.0),
                "colsample_bytree": trial.suggest_float("colsample_bytree", 0.6, 1.0),
                "gamma":            trial.suggest_float("gamma", 0.0, 1.0),
                "reg_alpha":        trial.suggest_float("reg_alpha", 0.0, 1.0),
                "use_label_encoder": False,
                "eval_metric":      "mlogloss",
                "verbosity":        0,
            }
            accs = []
            for train_idx, val_idx in tscv.split(X):
                m = xgb.XGBClassifier(**params)
                m.fit(X[train_idx], y[train_idx], verbose=False)
                accs.append(accuracy_score(y[val_idx], m.predict(X[val_idx])))
            return float(np.mean(accs))

        study = optuna.create_study(direction="maximize")
        study.optimize(objective, n_trials=n_trials, show_progress_bar=False)

        best_params = {**self.DEFAULT_PARAMS, **study.best_params}
        self._params = best_params
        logger.info(f"Optuna best CV accuracy: {study.best_value:.3f}")
        return best_params


def _jsonable(obj: Any) -> Any:
    """Best-effort conversion of numpy/pandas values for json.dumps."""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (int, float, str, bool)) or obj is None:
        return obj
    return str(obj)
