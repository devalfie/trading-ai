"""
trading_ai.models.base
=======================
Abstract ML model interface and the shared feature-engineering pipeline.

Every concrete model (XGBoost, LSTM, Ensemble …) inherits from
AbstractMLModel and implements train() and predict().

FeatureEngineer converts OHLCV DataFrames into the flat feature matrix
that tree-based models consume (NaN-filled, standardised, lag-enriched).
"""

from __future__ import annotations

import abc
import pickle
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sklearn.preprocessing import StandardScaler

from trading_ai.core.exceptions import ModelNotTrainedError
from trading_ai.indicators.fibonacci import auto_levels
from trading_ai.indicators.momentum import momentum_score, rsi
from trading_ai.indicators.trend import adx, ema, macd, supertrend, trend_score
from trading_ai.indicators.volatility import atr, bollinger_bands, historical_volatility
from trading_ai.indicators.volume import cmf, obv, volume_score


# ══════════════════════════════════════════════════════════════
#  Prediction result
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Prediction:
    """A single model prediction."""
    direction:   int          # +1 long / -1 short / 0 flat
    probability: float        # P(correct direction), 0–1
    confidence:  float        # scaled 0–1 (probability minus 0.5 / 0.5)
    raw_scores:  dict[str, float] = field(default_factory=dict)  # class probabilities
    model_name:  str          = ""
    timestamp:   datetime     = field(default_factory=datetime.utcnow)

    @property
    def is_actionable(self) -> bool:
        return self.confidence >= 0.1


# ══════════════════════════════════════════════════════════════
#  Feature Engineering
# ══════════════════════════════════════════════════════════════

class FeatureEngineer:
    """
    Converts OHLCV DataFrames into a flat, model-ready feature matrix.

    Features include:
      - Price returns (multiple lags)
      - Indicator values (RSI, MACD, ATR, BB, ADX …)
      - Composite scores (trend, momentum, volume)
      - Time-of-day / day-of-week encodings (for intraday)
      - Rolling statistical features

    Output is always a clean 2-D float array (no NaN).
    """

    def __init__(
        self,
        lookback:         int   = 20,
        n_lags:           int   = 5,
        include_time:     bool  = False,
        standardise:      bool  = True,
    ) -> None:
        self.lookback     = lookback
        self.n_lags       = n_lags
        self.include_time = include_time
        self.standardise  = standardise
        self._scaler      = StandardScaler()
        self._fitted      = False
        self.feature_names: list[str] = []

    def build_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Build the full feature DataFrame from OHLCV bars.

        Does NOT standardise — call transform() for a model-ready array.
        """
        feats = pd.DataFrame(index=df.index)

        # ── Returns (1, 3, 5, 10, 20 bars) ──────────────────
        for lag in [1, 3, 5, 10, 20]:
            feats[f"ret_{lag}"] = df["close"].pct_change(lag)

        # ── Log returns (1 bar lags) ─────────────────────────
        log_ret = np.log(df["close"] / df["close"].shift(1))
        for i in range(1, self.n_lags + 1):
            feats[f"log_ret_lag{i}"] = log_ret.shift(i - 1)

        # ── RSI ──────────────────────────────────────────────
        try:
            feats["rsi_14"]   = rsi(df, 14)
            feats["rsi_norm"] = (feats["rsi_14"] - 50) / 50
        except Exception:
            feats["rsi_14"]   = 50.0
            feats["rsi_norm"] = 0.0

        # ── MACD ─────────────────────────────────────────────
        try:
            m = macd(df)
            feats["macd_line"]   = m["macd_line"]
            feats["macd_signal"] = m["macd_signal"]
            feats["macd_hist"]   = m["macd_hist"]
            feats["macd_hist_norm"] = m["macd_hist"] / df["close"]
        except Exception:
            feats[["macd_line", "macd_signal", "macd_hist", "macd_hist_norm"]] = 0.0

        # ── ATR ──────────────────────────────────────────────
        try:
            feats["atr_14"]     = atr(df, 14)
            feats["atr_pct"]    = feats["atr_14"] / df["close"]
        except Exception:
            feats[["atr_14", "atr_pct"]] = 0.0

        # ── Bollinger Bands ───────────────────────────────────
        try:
            bb = bollinger_bands(df)
            feats["bb_pct"]   = bb["bb_pct"]
            feats["bb_width"] = bb["bb_width"]
        except Exception:
            feats[["bb_pct", "bb_width"]] = 0.5

        # ── ADX ──────────────────────────────────────────────
        try:
            adx_df = adx(df)
            feats["adx"]      = adx_df["adx"]
            feats["di_plus"]  = adx_df["di_plus"]
            feats["di_minus"] = adx_df["di_minus"]
        except Exception:
            feats[["adx", "di_plus", "di_minus"]] = 20.0

        # ── SuperTrend ───────────────────────────────────────
        try:
            st = supertrend(df)
            feats["st_direction"] = st["direction"]
        except Exception:
            feats["st_direction"] = 0

        # ── EMA ratios ───────────────────────────────────────
        try:
            e20  = ema(df, 20)
            e50  = ema(df, 50)
            e200 = ema(df, 200)
            feats["price_to_ema20"]   = df["close"] / e20 - 1
            feats["price_to_ema50"]   = df["close"] / e50 - 1
            feats["price_to_ema200"]  = df["close"] / e200 - 1
            feats["ema20_to_ema50"]   = e20 / e50 - 1
        except Exception:
            feats[["price_to_ema20", "price_to_ema50",
                   "price_to_ema200", "ema20_to_ema50"]] = 0.0

        # ── OBV trend ────────────────────────────────────────
        try:
            o = obv(df)
            o_sma = o.rolling(20).mean()
            feats["obv_trend"] = (o - o_sma) / (o_sma.abs() + 1e-9)
        except Exception:
            feats["obv_trend"] = 0.0

        # ── CMF ──────────────────────────────────────────────
        try:
            feats["cmf_20"] = cmf(df, 20)
        except Exception:
            feats["cmf_20"] = 0.0

        # ── Historical Volatility ────────────────────────────
        try:
            feats["hv_20"] = historical_volatility(df, 20) / 100
        except Exception:
            feats["hv_20"] = 0.2

        # ── Composite scores ─────────────────────────────────
        try:
            feats["trend_score"]    = trend_score(df)
            feats["momentum_score"] = momentum_score(df)
            feats["volume_score"]   = volume_score(df)
        except Exception:
            feats[["trend_score", "momentum_score", "volume_score"]] = 0.0

        # ── Volume relative to average ───────────────────────
        try:
            avg_vol = df["volume"].rolling(20).mean()
            feats["rel_volume"] = df["volume"] / avg_vol
        except Exception:
            feats["rel_volume"] = 1.0

        # ── Time features ────────────────────────────────────
        if self.include_time and hasattr(df.index, "hour"):
            feats["hour_sin"] = np.sin(2 * np.pi * df.index.hour / 24)
            feats["hour_cos"] = np.cos(2 * np.pi * df.index.hour / 24)
            feats["dow_sin"]  = np.sin(2 * np.pi * df.index.dayofweek / 5)
            feats["dow_cos"]  = np.cos(2 * np.pi * df.index.dayofweek / 5)

        return feats

    def fit_transform(self, df: pd.DataFrame) -> np.ndarray:
        """Build features, fit scaler, return standardised array."""
        feats   = self.build_features(df).ffill().fillna(0)
        self.feature_names = list(feats.columns)
        arr = feats.values.astype(np.float32)
        if self.standardise:
            arr = self._scaler.fit_transform(arr)
        self._fitted = True
        return arr

    def transform(self, df: pd.DataFrame) -> np.ndarray:
        """Build features and apply fitted scaler (no refitting)."""
        feats = self.build_features(df).ffill().fillna(0)
        arr   = feats.values.astype(np.float32)
        if self.standardise and self._fitted:
            arr = self._scaler.transform(arr)
        return arr

    def save(self, path: Path) -> None:
        """Persist the scaler to disk."""
        with open(path, "wb") as f:
            pickle.dump(self._scaler, f)

    def load(self, path: Path) -> None:
        """Load a previously saved scaler."""
        with open(path, "rb") as f:
            self._scaler = pickle.load(f)
        self._fitted = True


# ══════════════════════════════════════════════════════════════
#  Abstract Model
# ══════════════════════════════════════════════════════════════

class AbstractMLModel(abc.ABC):
    """
    Base class for all machine learning trading models.

    Each model takes OHLCV bars as input and outputs a Prediction.
    The model is responsible for its own feature engineering via
    FeatureEngineer, or may implement custom pipelines.
    """

    def __init__(self, name: str, lookback: int = 500) -> None:
        self.name     = name
        self.lookback = lookback
        self._trained = False
        self.feature_engineer = FeatureEngineer(standardise=True)
        self._model: Any = None

    @property
    def is_trained(self) -> bool:
        return self._trained

    # ── Training ─────────────────────────────────────────────

    @abc.abstractmethod
    def train(self, df: pd.DataFrame, forward_bars: int = 5) -> dict[str, float]:
        """
        Train the model on historical OHLCV data.

        Parameters
        ----------
        df            : OHLCV DataFrame (sorted by time, ascending)
        forward_bars  : How many bars ahead to predict (label generation)

        Returns
        -------
        dict of training metrics (accuracy, f1, etc.)
        """

    def _make_labels(
        self,
        df: pd.DataFrame,
        forward_bars: int = 5,
        threshold: float = 0.005,
    ) -> np.ndarray:
        """
        Generate classification labels from future returns.

        +1 : forward return >  threshold
        -1 : forward return < -threshold
         0 : |forward return| <= threshold (neutral — often excluded)
        """
        future_ret = df["close"].shift(-forward_bars) / df["close"] - 1
        labels = np.where(future_ret > threshold, 1,
                 np.where(future_ret < -threshold, -1, 0))
        return labels

    # ── Prediction ───────────────────────────────────────────

    @abc.abstractmethod
    def predict(self, df: pd.DataFrame) -> Prediction:
        """
        Predict direction from the most recent bar.

        Parameters
        ----------
        df : OHLCV DataFrame.  Only the last `lookback` bars are used.

        Returns
        -------
        Prediction with direction, probability, confidence.
        """

    def predict_proba(self, df: pd.DataFrame) -> dict[str, float]:
        """Return raw class probabilities as a dict."""
        pred = self.predict(df)
        return pred.raw_scores

    # ── Persistence ──────────────────────────────────────────

    def save(self, directory: Path | str) -> Path:
        """Save model to disk. Returns path to saved file."""
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.name}.pkl"
        with open(path, "wb") as f:
            pickle.dump(self, f)
        logger.info(f"Model saved: {path}")
        return path

    @classmethod
    def load(cls, path: Path | str) -> "AbstractMLModel":
        """Load a previously saved model from disk."""
        with open(path, "rb") as f:
            model = pickle.load(f)
        logger.info(f"Model loaded: {path}")
        return model

    def _require_trained(self) -> None:
        if not self._trained:
            raise ModelNotTrainedError(self.name)

    def __repr__(self) -> str:
        status = "trained" if self._trained else "untrained"
        return f"{type(self).__name__}(name={self.name!r}, {status})"
