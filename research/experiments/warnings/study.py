"""Do market-wide warning signs come before falls in US shares? (tuning years only)

    python research/experiments/warnings/fetch.py DATA_DIR
    python research/experiments/warnings/study.py DATA_DIR

The signs, directions and pass marks were registered before the first run. A sign read
after the close of day t takes SPY out from the open of t+1 to the open of t+2. The effect
is SPY's mean daily return on warned days less the mean on all other days, so a useful
warning is negative. p comes from random circular shifts, which keep the sign's streaks.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd
from pandas.tseries.holiday import USFederalHolidayCalendar

HALVES = {"to 2008": ("2001-01-01", "2008-12-31"), "2019-22": ("2019-01-01", "2022-12-31")}
WARMUP = {"to 2008": "2000-01-01", "2019-22": "2018-01-01"}
LONG_WARMUP = {"COT": {"to 2008": "2000-01-01", "2019-22": "2015-01-01"}}  # positions, not prices
SHUFFLES = 5000
MIN_SHIFT = 20

Load = Callable[[str], pd.Series]


def below(series: pd.Series, days: int = 50) -> pd.Series:
    """On when the series is under its own moving average; empty until there is enough history."""
    mean = series.rolling(days).mean()
    return (series < mean).astype(float).where(mean.notna())


def extreme(series: pd.Series, days: int, top: bool = True) -> pd.Series:
    """On in the top (or bottom) fifth of the past window, today included."""
    rank = series.rolling(days).rank(pct=True)
    return (rank > 0.8 if top else rank <= 0.2).astype(float).where(rank.notna())


def ratio(a: pd.Series, b: pd.Series) -> pd.Series:
    return (a / b).dropna()


def vix_curve(load: Load) -> pd.Series:
    curve = ratio(load("VIX"), load("VIX3M"))
    return (curve > 1).astype(float)


def utilities(load: Load) -> pd.Series:
    relative = ratio(load("XLU"), load("SPY")).pct_change(20)
    return (relative > 0).astype(float).where(relative.notna())


def baa(load: Load) -> pd.Series:
    """Each day's yields appear the next working day, so the sign is read one day later."""
    return (1 - below(load("BAA"))).shift(1)


def speculators(load: Load) -> pd.Series:
    """Net position in the top fifth of three years, dated by when it was published."""
    sign = extreme(load("COT"), 156)
    sign.index = [published(day) for day in sign.index]
    return sign[~sign.index.duplicated(keep="last")]


def published(tuesday: pd.Timestamp) -> pd.Timestamp:
    """Friday of the same week, or a cautious date for reports held up by the 2018-19 shutdown."""
    if pd.Timestamp("2018-12-24") <= tuesday <= pd.Timestamp("2019-03-05"):
        return pd.Timestamp("2019-03-08")
    friday = tuesday + pd.Timedelta(days=(4 - tuesday.weekday()) % 7)
    # Holidays push the release to the next Monday; the market's own calendar is not needed for that.
    holidays = USFederalHolidayCalendar().holidays(tuesday, friday)
    return friday + pd.Timedelta(days=3) if len(holidays) else friday


def complacency(load: Load) -> pd.Series:
    return extreme(load("PUTCALL").rolling(10).mean(), 252, top=False)


SIGNS: dict[str, Callable[[Load], pd.Series]] = {
    "1a LQD/IEF under 50d": lambda g: below(ratio(g("LQD"), g("IEF"))),
    "1b HYG/IEF under 50d": lambda g: below(ratio(g("HYG"), g("IEF"))),
    "2 VIX above VIX3M": vix_curve,
    "3 MOVE above 50d": lambda g: 1 - below(g("MOVE")),
    "4 SKEW top fifth": lambda g: extreme(g("SKEW"), 252),
    "5 VVIX top fifth": lambda g: extreme(g("VVIX"), 252),
    "6 copper/gold under 50d": lambda g: below(ratio(g("HG_F"), g("GC_F"))),
    "7 AUD/JPY under 50d": lambda g: below(g("AUDJPY_X")),
    "8 utilities beat SPY 20d": utilities,
    "9 banks/SPY under 50d": lambda g: below(ratio(g("XLF"), g("SPY"))),
    "10 Baa spread above 50d": baa,
    "11 speculators long, top fifth": speculators,
    "12 put/call bottom fifth": complacency,
}


def read(folder: Path, name: str, half: str) -> pd.DataFrame:
    frame = pd.read_csv(folder / f"{name}.csv", index_col=0, parse_dates=True, encoding="utf-8")
    return frame.loc[LONG_WARMUP.get(name, WARMUP)[half]:HALVES[half][1]]


def load(folder: Path, half: str, name: str) -> pd.Series:
    return read(folder, name, half)["adj"]


def held_returns(spy: pd.DataFrame) -> pd.Series:
    """Return from the open of t+1 to the open of t+2, dividends in, labelled t."""
    opening = spy["open"] * spy["adj"] / spy["close"]
    return opening.shift(-2) / opening.shift(-1) - 1


def halves(folder: Path, sign: Callable[[Load], pd.Series], lag: int = 0) -> dict[str, pd.DataFrame]:
    out = {}
    for half, (start, end) in HALVES.items():
        spy = read(folder, "SPY", half)
        raw = sign(partial(load, folder, half)).dropna()
        warned = raw.reindex(spy.index, method="ffill", limit=5).shift(lag)
        frame = pd.DataFrame({"warned": warned, "ret": held_returns(spy)})
        out[half] = frame.loc[start:end].dropna()
    return out


def effect(frames: list[pd.DataFrame]) -> float:
    joined = pd.concat(frames)
    on = joined["warned"] == 1
    return float(joined.loc[on, "ret"].mean() - joined.loc[~on, "ret"].mean())


def shuffled(frames: list[pd.DataFrame], rng: np.random.Generator) -> np.ndarray:
    """Effects of ``SHUFFLES`` random shifts, each half moved by its own amount."""
    total_on = np.zeros(SHUFFLES)
    count = sum(f["warned"].sum() for f in frames)
    days = sum(len(f) for f in frames)
    everything = sum(f["ret"].sum() for f in frames)
    for f in frames:
        size = len(f)
        spectrum = np.conj(np.fft.fft(f["warned"].to_numpy())) * np.fft.fft(f["ret"].to_numpy())
        by_shift = np.fft.ifft(spectrum).real  # sum of returns on warned days, per shift
        total_on += by_shift[rng.integers(MIN_SHIFT, size - MIN_SHIFT, SHUFFLES)]
    return total_on / count - (everything - total_on) / (days - count)


def pounds(folder: Path, data: dict[str, pd.DataFrame]) -> tuple[float, float]:
    """Yearly return in pounds of (SPY unless warned, else cash) and of SPY always."""
    logs = []
    for half, frame in data.items():
        fx = read(folder, "GBPUSD_X", half)["close"].reindex(frame.index, method="ffill")
        cash = read(folder, "IRX", half)["close"].reindex(frame.index, method="ffill") / 100 / 252
        move = np.log(fx.shift(-1) / fx).fillna(0)
        warned = frame["warned"] == 1
        cost = 0.0007 * frame["warned"].diff().abs().fillna(0)
        timed = np.log1p(frame["ret"].where(~warned, cash) - cost) - move
        logs.append(pd.DataFrame({"timed": timed, "held": np.log1p(frame["ret"]) - move}))
    yearly = np.expm1(pd.concat(logs).dropna().mean() * 252) * 100
    return float(yearly["timed"]), float(yearly["held"])


def main() -> None:
    folder = Path(sys.argv[1])
    rng = np.random.default_rng(2026)
    rows = []
    for name, sign in SIGNS.items():
        data = halves(folder, sign)
        frames = list(data.values())
        chance = shuffled(frames, rng)
        actual = effect(frames)
        timed, held = pounds(folder, data)
        rows.append({
            "sign": name, "from": frames[0].index[0].date(),
            "on %": round(100 * pd.concat(frames)["warned"].mean()),
            **{f"{h} bp": round(1e4 * effect([f]), 1) for h, f in data.items()},
            "both bp": round(1e4 * actual, 1),
            "p": round((1 + (chance <= actual).sum()) / (1 + SHUFFLES), 4),
            "lag+1 bp": round(1e4 * effect(list(halves(folder, sign, lag=1).values())), 1),
            "chance 5% bp": round(1e4 * float(np.quantile(chance, 0.05)), 1),
            "GBP timed %": round(timed, 1), "GBP held %": round(held, 1),
        })
    print(pd.DataFrame(rows).to_string(index=False))


if __name__ == "__main__":
    main()
