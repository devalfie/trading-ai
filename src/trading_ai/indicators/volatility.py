"""
trading_ai.indicators.volatility
=================================
Volatility measurement and envelope indicators.

Included: Bollinger Bands, ATR, Keltner Channels, Donchian Channels,
Historical Volatility (HV), Chaikin Volatility, and Squeeze Momentum.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from trading_ai.core.exceptions import InsufficientDataError
from trading_ai.indicators import arrays as ar
from trading_ai.indicators.cache import memoize


def _require_bars(df: pd.DataFrame, minimum: int, name: str) -> None:
    if len(df) < minimum:
        raise InsufficientDataError(required=minimum, available=len(df), indicator=name)


# ══════════════════════════════════════════════════════════════
#  Average True Range (ATR)
# ══════════════════════════════════════════════════════════════

@memoize
def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """
    Average True Range — measures market volatility.

    True Range = max(H-L, |H-Cprev|, |L-Cprev|)
    ATR = Wilder EMA of TR over period bars.
    """
    _require_bars(df, period + 1, f"ATR({period})")
    tr = ar.true_range(ar.values(df, "high"), ar.values(df, "low"), ar.values(df, "close"))
    return pd.Series(ar.ewm_mean(tr, alpha=1 / period), index=df.index, name=f"atr_{period}")


def atr_pct(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """ATR as a percentage of close price — normalised volatility."""
    return (atr(df, period) / df["close"] * 100).rename(f"atr_pct_{period}")


# ══════════════════════════════════════════════════════════════
#  Bollinger Bands
# ══════════════════════════════════════════════════════════════

def bollinger_bands(
    df: pd.DataFrame,
    period: int = 20,
    std_dev: float = 2.0,
    col: str = "close",
) -> pd.DataFrame:
    """
    Bollinger Bands — volatility envelope around an SMA.

    Returns
    -------
    DataFrame with columns: bb_upper, bb_mid, bb_lower, bb_width, bb_pct
      bb_pct  : %B — where price is relative to bands (0=lower, 1=upper)
      bb_width: band width / mid (squeeze indicator)
    """
    _require_bars(df, period, f"BB({period},{std_dev})")
    price = ar.values(df, col)
    mid   = ar.rolling_mean(price, period)
    std   = ar.rolling_std(price, period)
    upper = mid + std_dev * std
    lower = mid - std_dev * std
    with np.errstate(divide="ignore", invalid="ignore"):
        width = (upper - lower) / mid
        pct_b = (price - lower) / (upper - lower)

    return pd.DataFrame({
        "bb_upper": upper,
        "bb_mid":   mid,
        "bb_lower": lower,
        "bb_width": width,
        "bb_pct":   pct_b,
    }, index=df.index)


def bollinger_signal(df: pd.DataFrame, period: int = 20, std_dev: float = 2.0) -> pd.Series:
    """
    +1 when price crosses back above lower band (mean reversion long entry).
    -1 when price crosses back below upper band (mean reversion short entry).
    0  otherwise.
    """
    bb = bollinger_bands(df, period, std_dev)
    close = df["close"]
    signal = pd.Series(0, index=df.index, name="bb_signal")

    # Cross back above lower band
    was_below = close.shift() <= bb["bb_lower"].shift()
    now_above = close > bb["bb_lower"]
    signal[was_below & now_above] =  1

    # Cross back below upper band
    was_above = close.shift() >= bb["bb_upper"].shift()
    now_below = close < bb["bb_upper"]
    signal[was_above & now_below] = -1

    return signal


# ══════════════════════════════════════════════════════════════
#  Keltner Channels
# ══════════════════════════════════════════════════════════════

def keltner_channels(
    df: pd.DataFrame,
    ema_period:  int   = 20,
    atr_period:  int   = 10,
    multiplier:  float = 2.0,
) -> pd.DataFrame:
    """
    Keltner Channels — ATR-based envelope.

    Returns columns: kc_upper, kc_mid, kc_lower
    """
    _require_bars(df, max(ema_period, atr_period) + 1, "KeltnerChannels")
    mid   = ar.ewm_mean(ar.values(df, "close"), span=ema_period)
    a     = atr(df, atr_period).to_numpy()
    return pd.DataFrame({
        "kc_upper": mid + multiplier * a,
        "kc_mid":   mid,
        "kc_lower": mid - multiplier * a,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Donchian Channels
# ══════════════════════════════════════════════════════════════

def donchian_channels(df: pd.DataFrame, period: int = 20) -> pd.DataFrame:
    """
    Donchian Channels — rolling high/low range.

    Breakout above upper = bullish.  Breakout below lower = bearish.
    Returns columns: dc_upper, dc_mid, dc_lower
    """
    _require_bars(df, period, f"Donchian({period})")
    upper = df["high"].rolling(period).max()
    lower = df["low"].rolling(period).min()
    return pd.DataFrame({
        "dc_upper": upper,
        "dc_mid":   (upper + lower) / 2,
        "dc_lower": lower,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Historical Volatility
# ══════════════════════════════════════════════════════════════

@memoize
def historical_volatility(
    df: pd.DataFrame,
    period:  int = 20,
    annualise_factor: int = 252,
) -> pd.Series:
    """
    Annualised historical volatility (standard deviation of log returns).

    Parameters
    ----------
    annualise_factor : 252 for daily bars, 52 for weekly, 365 for crypto
    """
    _require_bars(df, period + 1, f"HV({period})")
    close = ar.values(df, "close")
    with np.errstate(divide="ignore", invalid="ignore"):
        log_ret = np.log(close / ar.shift(close))
    hv = ar.rolling_std(log_ret, period) * np.sqrt(annualise_factor) * 100
    return pd.Series(hv, index=df.index, name=f"hv_{period}")


def volatility_regime(df: pd.DataFrame, period: int = 20, z_window: int = 252) -> pd.Series:
    """
    Return a z-score of current HV relative to its own history.

    > +1.0 : elevated volatility
    < -1.0 : compressed volatility (potential expansion coming)
    """
    hv = historical_volatility(df, period)
    hv_mean = hv.rolling(z_window).mean()
    hv_std  = hv.rolling(z_window).std()
    return ((hv - hv_mean) / hv_std).rename("vol_regime_z")


# ══════════════════════════════════════════════════════════════
#  Squeeze Momentum (Lazybear / TTM)
# ══════════════════════════════════════════════════════════════

def squeeze_momentum(
    df: pd.DataFrame,
    bb_period:  int   = 20,
    bb_std:     float = 2.0,
    kc_period:  int   = 20,
    kc_mult:    float = 1.5,
    mom_period: int   = 12,
) -> pd.DataFrame:
    """
    Squeeze Momentum indicator (TTM Squeeze).

    Detects when Bollinger Bands are inside Keltner Channels (compression)
    indicating an imminent volatility expansion.

    Returns columns:
      squeeze     : True when BB inside KC (volatility compressed)
      momentum    : Oscillator value (positive = bullish, negative = bearish)
      mom_color   : +1 increasing momentum, -1 decreasing
    """
    _require_bars(df, max(bb_period, kc_period, mom_period) + 1, "Squeeze")
    bb = bollinger_bands(df, bb_period, bb_std)
    kc = keltner_channels(df, kc_period, kc_period, kc_mult)

    squeeze = ((bb["bb_upper"].to_numpy() < kc["kc_upper"].to_numpy())
               & (bb["bb_lower"].to_numpy() > kc["kc_lower"].to_numpy()))

    # Momentum oscillator (delta bars)
    close        = ar.values(df, "close")
    highest_high = ar.rolling_max(ar.values(df, "high"), mom_period)
    lowest_low   = ar.rolling_min(ar.values(df, "low"), mom_period)
    mid_hl       = (highest_high + lowest_low) / 2
    momentum_raw = close - (mid_hl + ar.ewm_mean(close, span=mom_period)) / 2
    momentum_smooth = ar.ewm_mean(momentum_raw, span=mom_period)

    mom_color = np.where(momentum_smooth < ar.shift(momentum_smooth), -1, 1).astype(np.int64)

    return pd.DataFrame({
        "squeeze":   squeeze,
        "momentum":  momentum_smooth,
        "mom_color": mom_color,
    }, index=df.index)


# ══════════════════════════════════════════════════════════════
#  Composite Volatility Score
# ══════════════════════════════════════════════════════════════

def volatility_score(df: pd.DataFrame) -> pd.Series:
    """
    Normalised volatility composite in [0, 1].

    0 = very low volatility (compressed)
    1 = very high volatility (expanded)

    Combines ATR %, BB width, and HV z-score.
    """
    atr_pct_v = atr_pct(df, 14).clip(0, 5) / 5          # norm to [0,1]
    bb_w      = bollinger_bands(df)["bb_width"].clip(0, 0.2) / 0.2
    hv_z      = volatility_regime(df).clip(-3, 3)
    hv_norm   = (hv_z + 3) / 6                            # [-3,3] → [0,1]

    return ((atr_pct_v + bb_w + hv_norm) / 3).rename("volatility_score")
