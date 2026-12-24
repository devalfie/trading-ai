"""
trading_ai.analysis.statistical
=================================
Quantitative / statistical tools for edge detection and risk modelling.

Includes: z-score, rolling regression, cointegration tests, correlation
analysis, momentum z-score, volatility forecasting (GARCH-lite), and
a composite edge score.
"""

from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy import stats

from trading_ai.indicators import arrays as ar

# ══════════════════════════════════════════════════════════════
#  Z-Score
# ══════════════════════════════════════════════════════════════

def zscore(series: pd.Series, window: int = 20) -> pd.Series:
    """
    Rolling z-score: (x - mean) / std over the last `window` bars.

    Values > +2 : overbought / extended
    Values < -2 : oversold / depressed
    """
    mean = series.rolling(window).mean()
    std  = series.rolling(window).std()
    return ((series - mean) / std).rename(f"zscore_{window}")


def price_zscore(df: pd.DataFrame, window: int = 20) -> pd.Series:
    """Z-score of close price relative to its own rolling distribution."""
    return zscore(df["close"], window)


def return_zscore(df: pd.DataFrame, window: int = 20) -> pd.Series:
    """Z-score of log returns — useful for detecting return outliers."""
    log_ret = np.log(df["close"] / df["close"].shift(1))
    return zscore(log_ret, window)


# ══════════════════════════════════════════════════════════════
#  Momentum z-score (cross-asset)
# ══════════════════════════════════════════════════════════════

def momentum_zscore(
    df: pd.DataFrame,
    lookback: int = 252,
    return_period: int = 20,
) -> pd.Series:
    """
    z-score of the `return_period`-bar return over the past `lookback` returns.

    Positive: current return is above historical average → bullish
    Negative: current return is below historical average → bearish
    """
    ret = df["close"].pct_change(return_period)
    return zscore(ret, lookback).rename("momentum_z")


# ══════════════════════════════════════════════════════════════
#  Rolling OLS Regression
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class RollingRegressionResult:
    """Output of rolling_regression."""
    alpha:  pd.Series    # intercept
    beta:   pd.Series    # slope (sensitivity of y to x)
    r2:     pd.Series    # R-squared
    stderr: pd.Series    # standard error of residuals
    residuals: pd.Series # current residual (for mean reversion)


def rolling_regression(
    y: pd.Series,
    x: pd.Series,
    window: int = 60,
) -> RollingRegressionResult:
    """
    Rolling OLS regression of y on x over a sliding window.

    Useful for:
      - Pairs trading (compute hedge ratio from rolling beta)
      - Factor exposure estimation
      - Dynamic beta to a benchmark

    Parameters
    ----------
    y, x   : Price series (aligned, same index)
    window : Rolling window in bars

    Returns
    -------
    RollingRegressionResult with Series for alpha, beta, R², stderr, residuals
    """
    alpha   = pd.Series(np.nan, index=y.index)
    beta    = pd.Series(np.nan, index=y.index)
    r2      = pd.Series(np.nan, index=y.index)
    stderr  = pd.Series(np.nan, index=y.index)
    resids  = pd.Series(np.nan, index=y.index)

    for i in range(window - 1, len(y)):
        yi = y.iloc[i - window + 1:i + 1].values
        xi = x.iloc[i - window + 1:i + 1].values

        if np.std(xi) == 0:
            continue

        slope, intercept, r_value, p_value, std_err = stats.linregress(xi, yi)
        alpha.iloc[i]  = intercept
        beta.iloc[i]   = slope
        r2.iloc[i]     = r_value ** 2
        stderr.iloc[i] = std_err
        resids.iloc[i] = yi[-1] - (intercept + slope * xi[-1])

    return RollingRegressionResult(alpha, beta, r2, stderr, resids)


# ══════════════════════════════════════════════════════════════
#  Cointegration
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class CointegrationResult:
    """Output of engle_granger_cointegration."""
    is_cointegrated: bool
    pvalue:          float
    test_stat:       float
    hedge_ratio:     float     # OLS beta (units of y per unit of x)
    half_life:       float     # mean reversion half-life in bars
    spread:          pd.Series # current spread series

    def __str__(self) -> str:
        status = "COINTEGRATED" if self.is_cointegrated else "NOT cointegrated"
        return (f"{status} (p={self.pvalue:.4f}, "
                f"half_life={self.half_life:.1f} bars, "
                f"hedge={self.hedge_ratio:.4f})")


def cointegration_test(
    y: pd.Series,
    x: pd.Series,
    significance: float = 0.05,
) -> CointegrationResult:
    """
    Engle-Granger two-step cointegration test.

    Step 1: Regress y on x via OLS → get hedge ratio
    Step 2: ADF test on the residual spread

    Parameters
    ----------
    y, x         : Price series of the two assets (log prices recommended)
    significance : p-value threshold for rejecting the null of no cointegration

    Returns
    -------
    CointegrationResult with hedge ratio, half-life, and spread series
    """
    from statsmodels.tsa.stattools import adfuller  # type: ignore[import]

    # OLS hedge ratio
    X_mat = np.column_stack([x.values, np.ones(len(x))])
    beta, alpha = np.linalg.lstsq(X_mat, y.values, rcond=None)[0]

    spread = y - beta * x - alpha

    # ADF test on spread
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        adf_result = adfuller(spread.dropna(), autolag="AIC")

    test_stat = float(adf_result[0])
    pvalue    = float(adf_result[1])

    # Half-life: from AR(1) regression of spread changes
    spread_lag  = spread.shift(1).dropna()
    spread_diff = spread.diff().dropna()
    idx = spread_diff.index.intersection(spread_lag.index)
    if len(idx) > 10:
        ar_beta = np.polyfit(spread_lag.loc[idx], spread_diff.loc[idx], 1)[0]
        half_life = float(-np.log(2) / ar_beta) if ar_beta < 0 else float("inf")
    else:
        half_life = float("inf")

    return CointegrationResult(
        is_cointegrated = pvalue < significance,
        pvalue          = pvalue,
        test_stat       = test_stat,
        hedge_ratio     = float(beta),
        half_life       = half_life,
        spread          = spread,
    )


# ══════════════════════════════════════════════════════════════
#  Correlation Analysis
# ══════════════════════════════════════════════════════════════

def rolling_correlation(
    y: pd.Series,
    x: pd.Series,
    window: int = 60,
) -> pd.Series:
    """Rolling Pearson correlation between two price return series."""
    y_ret = y.pct_change()
    x_ret = x.pct_change()
    return y_ret.rolling(window).corr(x_ret).rename(f"corr_{window}")


def correlation_matrix(
    prices: dict[str, pd.Series],
    window: int = 60,
    method: str = "pearson",
) -> pd.DataFrame:
    """
    Compute the return-correlation matrix across multiple assets.

    Parameters
    ----------
    prices : Dict of symbol → price Series (aligned to the same index)
    window : Use the last `window` bars (None = all history)
    method : 'pearson' | 'spearman' | 'kendall'
    """
    df = pd.DataFrame(prices)
    if window:
        df = df.tail(window)
    returns = df.pct_change().dropna()
    return returns.corr(method=method)


def max_portfolio_correlation(
    symbols: list[str],
    prices:  dict[str, pd.Series],
    window:  int = 60,
) -> float:
    """
    Return the maximum pairwise return correlation among a list of symbols.
    Used by the risk manager to check correlation limits.
    """
    corr_mat = correlation_matrix({s: prices[s] for s in symbols if s in prices}, window)
    # Remove diagonal (self-correlation = 1.0)
    np.fill_diagonal(corr_mat.values, 0)
    return float(corr_mat.abs().values.max())


# ══════════════════════════════════════════════════════════════
#  Mean Reversion
# ══════════════════════════════════════════════════════════════

def mean_reversion_signal(
    df: pd.DataFrame,
    window: int = 20,
    entry_z: float = 2.0,
    exit_z:  float = 0.5,
) -> pd.Series:
    """
    Signal based on price z-score mean reversion.

    +1 : z < -entry_z  (buy — oversold)
    -1 : z >  entry_z  (sell — overbought)
     0 : |z| < exit_z  (exit / flat)
    """
    z = price_zscore(df, window).to_numpy()
    signal = np.where(z > entry_z, -1, np.where(z < -entry_z, 1, 0))
    return pd.Series(signal.astype(np.int64), index=df.index, name="mean_rev_signal")


# ══════════════════════════════════════════════════════════════
#  Volatility Forecasting (GARCH-lite: EWMA variance)
# ══════════════════════════════════════════════════════════════

def ewma_volatility(
    df: pd.DataFrame,
    decay: float = 0.94,   # RiskMetrics λ
    annualise: int = 252,
) -> pd.Series:
    """
    EWMA volatility estimate (JP Morgan RiskMetrics model).
    Faster to update than GARCH, similar forecasting accuracy.

    σ²_t = λ * σ²_{t-1} + (1-λ) * r²_t

    Returns annualised volatility in %.
    """
    log_ret = np.log(df["close"] / df["close"].shift(1))
    ewma_var = log_ret.pow(2).ewm(alpha=1 - decay, adjust=False).mean()
    return (np.sqrt(ewma_var) * np.sqrt(annualise) * 100).rename("ewma_vol")


# ══════════════════════════════════════════════════════════════
#  Statistical Edge Score
# ══════════════════════════════════════════════════════════════

def statistical_edge(df: pd.DataFrame) -> pd.Series:
    """
    Composite statistical edge in [-1, +1]:
    combines mean reversion z-score and momentum z-score.

    Positive: statistically unusual upside move in progress.
    Negative: statistically unusual downside.
    """
    mr  = mean_reversion_signal(df, window=20).to_numpy()       # -1, 0, +1
    mom = ar.clip(momentum_zscore(df, lookback=60).to_numpy(), -3, 3) / 3  # -1 to +1

    # Weight: 50% mean reversion, 50% momentum
    return pd.Series(ar.clip(mr * 0.5 + mom * 0.5, -1, 1), index=df.index, name="stat_edge")
