"""
Portfolio risk model: how the symbols move *together*.

Everything here is a pure function of a returns table (rows = bars,
columns = symbols, simple returns). Weights are signed fractions of
equity (+0.10 = 10% long, -0.05 = 5% short).

* EWMA covariance (RiskMetrics style, half-life in bars) so recent
  turbulence counts more than last year's calm.
* Ex-ante portfolio volatility, parametric (normal) and historical
  VaR / Expected Shortfall, beta to a benchmark (SPY by default).

Volatilities are annualised with ``periods_per_year`` (252 for daily bars).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

import numpy as np
import pandas as pd
from scipy.stats import norm

TRADING_DAYS = 252


def returns_from_bars(bars: Mapping[str, pd.DataFrame], column: str = "close") -> pd.DataFrame:
    """Simple returns per symbol from OHLCV frames, aligned on their index.

    Rows where any symbol is missing are dropped, so every row is a bar all
    symbols traded (covariance needs paired observations).
    """
    closes = {sym: df[column].astype(float) for sym, df in bars.items()
              if df is not None and column in df and len(df) > 1}
    if not closes:
        return pd.DataFrame()
    prices = pd.DataFrame(closes).sort_index()
    return prices.pct_change().replace([np.inf, -np.inf], np.nan).dropna(how="any")


def ewma_covariance(returns: pd.DataFrame, halflife: float = 30.0) -> pd.DataFrame:
    """Exponentially weighted covariance of per-bar returns (not annualised).

    Uses demeaned returns and normalised weights, so a constant series has
    zero variance and the result is symmetric positive semi-definite.
    """
    if returns.empty:
        return pd.DataFrame(dtype=float)
    if halflife <= 0:
        raise ValueError("halflife must be > 0")
    x = returns.to_numpy(dtype=float)
    n = x.shape[0]
    decay = 0.5 ** (1.0 / halflife)
    w = decay ** np.arange(n - 1, -1, -1, dtype=float)   # newest row gets weight 1
    w /= w.sum()
    mean = w @ x
    d = x - mean
    cov = (d * w[:, None]).T @ d
    cov = (cov + cov.T) / 2.0
    return pd.DataFrame(cov, index=returns.columns, columns=returns.columns)


def correlation_from_cov(cov: pd.DataFrame) -> pd.DataFrame:
    """Correlation matrix; a zero-variance symbol is uncorrelated with all others."""
    if cov.empty:
        return cov.copy()
    sd = np.sqrt(np.clip(np.diag(cov.to_numpy()), 0.0, None))
    with np.errstate(divide="ignore", invalid="ignore"):
        corr = cov.to_numpy() / np.outer(sd, sd)
    corr = np.nan_to_num(corr, nan=0.0, posinf=0.0, neginf=0.0)
    np.fill_diagonal(corr, 1.0)
    corr = np.clip(corr, -1.0, 1.0)
    return pd.DataFrame(corr, index=cov.index, columns=cov.columns)


@dataclass(frozen=True)
class RiskModel:
    """Covariance view of a universe, built from recent returns.

    Build with :meth:`from_returns`. Symbols the model has never seen are
    treated as having no history: :meth:`vol` raises ``KeyError`` for them,
    and :meth:`portfolio_vol` ignores zero weights only.
    """

    cov: pd.DataFrame                  # per-bar covariance
    returns: pd.DataFrame              # the returns the model was built from
    periods_per_year: int = TRADING_DAYS

    @classmethod
    def from_returns(cls, returns: pd.DataFrame, *, halflife: float = 30.0,
                     periods_per_year: int = TRADING_DAYS) -> RiskModel:
        returns = returns.dropna(how="any")
        return cls(cov=ewma_covariance(returns, halflife), returns=returns,
                   periods_per_year=periods_per_year)

    @property
    def symbols(self) -> list[str]:
        return [str(s) for s in self.cov.index]

    @property
    def corr(self) -> pd.DataFrame:
        return correlation_from_cov(self.cov)

    def __contains__(self, symbol: object) -> bool:
        return symbol in self.cov.index

    # ── single symbols ───────────────────────────────────────
    def vol(self, symbol: str) -> float:
        """Annualised volatility of one symbol."""
        var = float(self.cov.at[symbol, symbol])
        return math.sqrt(max(var, 0.0) * self.periods_per_year)

    # ── portfolios ───────────────────────────────────────────
    def _vector(self, weights: Mapping[str, float]) -> np.ndarray:
        unknown = [s for s, w in weights.items() if w != 0.0 and s not in self.cov.index]
        if unknown:
            raise KeyError(f"no return history for {sorted(unknown)}")
        return np.array([float(weights.get(s, 0.0)) for s in self.cov.index])

    def portfolio_vol(self, weights: Mapping[str, float]) -> float:
        """Ex-ante annualised volatility of a weight vector."""
        if self.cov.empty:
            return 0.0
        w = self._vector(weights)
        var = float(w @ self.cov.to_numpy() @ w)
        return math.sqrt(max(var, 0.0) * self.periods_per_year)

    def var_es(self, weights: Mapping[str, float], *, confidence: float = 0.95,
               horizon_bars: int = 1, method: str = "parametric") -> tuple[float, float]:
        """Value at Risk and Expected Shortfall as positive fractions of equity.

        ``parametric``: normal, zero mean, sqrt-time scaling.
        ``historical``: empirical quantile of past portfolio returns at these
        weights (one bar), scaled by sqrt(horizon).
        """
        if not 0.5 < confidence < 1.0:
            raise ValueError("confidence must be in (0.5, 1)")
        if self.cov.empty:
            return 0.0, 0.0
        scale = math.sqrt(max(horizon_bars, 1))
        w = self._vector(weights)
        if method == "parametric":
            sigma = math.sqrt(max(float(w @ self.cov.to_numpy() @ w), 0.0)) * scale
            z = float(norm.ppf(confidence))
            return sigma * z, sigma * float(norm.pdf(z)) / (1.0 - confidence)
        if method == "historical":
            port = self.returns[self.cov.index].to_numpy(dtype=float) @ w
            if port.size == 0:
                return 0.0, 0.0
            cutoff = float(np.quantile(port, 1.0 - confidence))
            tail = port[port <= cutoff]
            var = max(-cutoff, 0.0) * scale
            es = max(-float(tail.mean()), 0.0) * scale if tail.size else var
            return var, max(es, var)
        raise ValueError(f"unknown VaR method {method!r}")

    def beta(self, weights: Mapping[str, float], benchmark: str = "SPY") -> float:
        """Beta of the portfolio to ``benchmark`` (which must be in the model)."""
        if benchmark not in self.cov.index:
            raise KeyError(f"benchmark {benchmark!r} not in risk model")
        bench_var = float(self.cov.at[benchmark, benchmark])
        if bench_var <= 0:
            return 0.0
        w = self._vector(weights)
        return float(w @ self.cov[benchmark].to_numpy()) / bench_var
