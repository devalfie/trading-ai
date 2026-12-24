"""
trading_ai.analysis.market_regime
===================================
Automatic market regime classification.

Regimes
-------
  TRENDING_BULL  : sustained upward trend (ADX > 25, price > MA200)
  TRENDING_BEAR  : sustained downward trend
  SIDEWAYS       : low-ADX range-bound market
  HIGH_VOLATILITY: elevated vol (VIX-proxy or HV spike)
  LOW_VOLATILITY : compressed volatility (Bollinger squeeze)

Detectors
---------
  RuleBasedRegimeDetector  : fast, interpretable, no training required
  HMMRegimeDetector        : Hidden Markov Model (optional, scipy/hmmlearn)
  EnsembleRegimeDetector   : combines both with confidence weighting
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger

from trading_ai.core.models import MarketRegime
from trading_ai.indicators import arrays as ar
from trading_ai.indicators.trend import adx, ema
from trading_ai.indicators.volatility import (
    historical_volatility,
    squeeze_momentum,
)

# ══════════════════════════════════════════════════════════════
#  Base Detector
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class RegimeResult:
    """Result from a regime detector."""
    regime:     MarketRegime
    confidence: float            # 0–1
    indicators: dict[str, float] # supporting indicator values

    def __str__(self) -> str:
        return (f"{self.regime.value} "
                f"(confidence={self.confidence:.0%})")


class AbstractRegimeDetector(abc.ABC):
    @abc.abstractmethod
    def detect(self, df: pd.DataFrame) -> RegimeResult:
        """Classify the current market regime from OHLCV data."""

    def detect_history(self, df: pd.DataFrame, window: int = 1) -> list[RegimeResult]:
        """Detect regime for each rolling window of `window` bars."""
        results = []
        for i in range(window, len(df) + 1):
            results.append(self.detect(df.iloc[i - window:i]))
        return results


# ══════════════════════════════════════════════════════════════
#  Rule-Based Detector
# ══════════════════════════════════════════════════════════════

class RuleBasedRegimeDetector(AbstractRegimeDetector):
    """
    Fast, interpretable regime classifier using threshold rules on
    ADX, EMA positioning, and Bollinger Band width / squeeze.

    Decision tree (in order of priority):
    1. HIGH_VOLATILITY  : HV z-score > 1.5
    2. TRENDING_BULL    : ADX > 25, price > EMA50 > EMA200
    3. TRENDING_BEAR    : ADX > 25, price < EMA50 < EMA200
    4. LOW_VOLATILITY   : Bollinger squeeze (BB inside KC) AND ADX < 20
    5. SIDEWAYS         : ADX < 20 (default)

    Parameters
    ----------
    adx_trend_threshold   : ADX above which we call a trend (default 25)
    hv_z_threshold        : HV z-score above which we call high vol (default 1.5)
    squeeze_min_bars      : Consecutive squeeze bars to trigger LOW_VOL
    """

    def __init__(
        self,
        adx_trend_threshold: float = 25.0,
        hv_z_threshold:      float = 1.5,
        squeeze_min_bars:    int   = 5,
    ) -> None:
        self.adx_threshold   = adx_trend_threshold
        self.hv_z_threshold  = hv_z_threshold
        self.squeeze_min_bars = squeeze_min_bars

    def detect(self, df: pd.DataFrame) -> RegimeResult:
        """Classify regime from the last bar in df."""
        if len(df) < 210:
            return RegimeResult(
                regime=MarketRegime.UNKNOWN,
                confidence=0.0,
                indicators={},
            )

        close = df["close"]

        # ── ADX ──────────────────────────────────────────────
        adx_df    = adx(df, 14)
        adx_val   = float(adx_df["adx"].iloc[-1])
        di_plus   = float(adx_df["di_plus"].iloc[-1])
        di_minus  = float(adx_df["di_minus"].iloc[-1])

        # ── EMA alignment ────────────────────────────────────
        ema50  = float(ema(df, 50).iloc[-1])
        ema200 = float(ema(df, 200).iloc[-1])
        price  = float(close.iloc[-1])

        # ── Volatility ───────────────────────────────────────
        try:
            hv = historical_volatility(df, 20).to_numpy()
            with np.errstate(divide="ignore", invalid="ignore"):
                hv_z = float((hv[-1] - ar.rolling_mean(hv, 252)[-1]) / ar.rolling_std(hv, 252)[-1])
        except Exception:
            hv_z = 0.0

        # ── Squeeze ──────────────────────────────────────────
        try:
            sq = squeeze_momentum(df)
            squeeze_bars = int(sq["squeeze"].iloc[-self.squeeze_min_bars:].sum())
        except Exception:
            squeeze_bars = 0

        # ── Decision rules ───────────────────────────────────
        indicators = {
            "adx":         adx_val,
            "di_plus":     di_plus,
            "di_minus":    di_minus,
            "ema50":       ema50,
            "ema200":      ema200,
            "price":       price,
            "hv_z":        hv_z,
            "squeeze_bars": squeeze_bars,
        }

        # 1. High volatility
        if hv_z > self.hv_z_threshold:
            conf = min(1.0, (hv_z - self.hv_z_threshold) / 1.5 + 0.5)
            return RegimeResult(MarketRegime.HIGH_VOLATILITY, conf, indicators)

        # 2. Trending Bull
        if (adx_val > self.adx_threshold
                and price > ema50 > ema200
                and di_plus > di_minus):
            conf = min(1.0, (adx_val - self.adx_threshold) / 25 + 0.5)
            return RegimeResult(MarketRegime.TRENDING_BULL, conf, indicators)

        # 3. Trending Bear
        if (adx_val > self.adx_threshold
                and price < ema50 < ema200
                and di_minus > di_plus):
            conf = min(1.0, (adx_val - self.adx_threshold) / 25 + 0.5)
            return RegimeResult(MarketRegime.TRENDING_BEAR, conf, indicators)

        # 4. Low volatility / squeeze
        if squeeze_bars >= self.squeeze_min_bars and adx_val < 20:
            conf = min(1.0, squeeze_bars / (self.squeeze_min_bars * 2) + 0.4)
            return RegimeResult(MarketRegime.LOW_VOLATILITY, conf, indicators)

        # 5. Sideways / default
        conf = max(0.4, 1.0 - adx_val / 30)
        return RegimeResult(MarketRegime.SIDEWAYS, conf, indicators)


# ══════════════════════════════════════════════════════════════
#  Statistical Regime Detector (HMM-like via clustering)
# ══════════════════════════════════════════════════════════════

class StatisticalRegimeDetector(AbstractRegimeDetector):
    """
    Gaussian Mixture Model-based regime detector.

    Fits a GMM on rolling return / volatility features and classifies
    the current observation into one of N states.

    Requires scikit-learn (always available).
    """

    N_COMPONENTS = 4

    def __init__(self, n_components: int = 4, lookback: int = 252) -> None:
        self.n_components = n_components
        self.lookback     = lookback
        self._model: Any = None

    def _extract_features(self, df: pd.DataFrame) -> np.ndarray:
        """Extract [return, vol, trend] features."""
        close = df["close"]
        ret   = close.pct_change().fillna(0)
        vol   = ret.rolling(10).std().fillna(0)
        trend = close / close.rolling(20).mean().fillna(close) - 1

        return np.column_stack([ret, vol, trend])

    def fit(self, df: pd.DataFrame) -> None:
        """Fit GMM on historical data."""
        from sklearn.mixture import GaussianMixture  # type: ignore[import]
        X = self._extract_features(df)
        model = GaussianMixture(
            n_components=self.n_components,
            covariance_type="full",
            random_state=42,
        )
        model.fit(X)
        self._model = model
        logger.debug(f"StatisticalRegimeDetector fitted on {len(df)} bars")

    def detect(self, df: pd.DataFrame) -> RegimeResult:
        if self._model is None:
            self.fit(df.tail(self.lookback))

        X = self._extract_features(df)
        state   = int(self._model.predict(X[-1:].reshape(1, -1))[0])
        probs   = self._model.predict_proba(X[-1:].reshape(1, -1))[0]
        conf    = float(probs[state])

        # Map GMM state index → MarketRegime heuristically
        # (ordered by component means of volatility feature)
        vol_means = self._model.means_[:, 1]
        sorted_states = np.argsort(vol_means)  # lowest → highest vol
        rank = int(np.where(sorted_states == state)[0][0])

        regime_map = {
            0: MarketRegime.LOW_VOLATILITY,
            1: MarketRegime.SIDEWAYS,
            2: MarketRegime.TRENDING_BULL,
            3: MarketRegime.HIGH_VOLATILITY,
        }
        regime = regime_map.get(rank, MarketRegime.UNKNOWN)

        return RegimeResult(
            regime=regime,
            confidence=conf,
            indicators={"gmm_state": state, "gmm_conf": conf},
        )


# ══════════════════════════════════════════════════════════════
#  Ensemble Detector
# ══════════════════════════════════════════════════════════════

class EnsembleRegimeDetector(AbstractRegimeDetector):
    """
    Combines rule-based and statistical detectors with confidence weighting.
    Falls back to rule-based if statistical detector is not fitted.
    """

    def __init__(self, statistical_weight: float = 0.4) -> None:
        self._rule   = RuleBasedRegimeDetector()
        self._stat   = StatisticalRegimeDetector()
        self._stat_w = statistical_weight
        self._rule_w = 1.0 - statistical_weight
        self._stat_fitted = False

    def fit(self, df: pd.DataFrame) -> None:
        self._stat.fit(df)
        self._stat_fitted = True

    def detect(self, df: pd.DataFrame) -> RegimeResult:
        rule_result = self._rule.detect(df)

        if not self._stat_fitted:
            return rule_result

        stat_result = self._stat.detect(df)

        if rule_result.regime == stat_result.regime:
            # Agreement — boost confidence
            conf = min(1.0, rule_result.confidence * self._rule_w
                       + stat_result.confidence * self._stat_w + 0.1)
            return RegimeResult(rule_result.regime, conf,
                                {**rule_result.indicators, **stat_result.indicators})

        # Disagreement — use higher-confidence detector
        if rule_result.confidence >= stat_result.confidence:
            return RegimeResult(rule_result.regime,
                                rule_result.confidence * 0.85,
                                rule_result.indicators)
        return RegimeResult(stat_result.regime,
                            stat_result.confidence * 0.85,
                            stat_result.indicators)


# ── Convenience function ─────────────────────────────────────
_default_detector: AbstractRegimeDetector | None = None


def detect_regime(df: pd.DataFrame) -> RegimeResult:
    """Detect regime using the module-level default (rule-based) detector."""
    global _default_detector
    if _default_detector is None:
        _default_detector = RuleBasedRegimeDetector()
    return _default_detector.detect(df)
