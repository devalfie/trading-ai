#!/usr/bin/env python
"""
Is the trend strategy (tsmom 12-1) really better than the live composite?

    pip install bokeh_sampledata
    pip download --no-deps skfolio arch -d /tmp/dl      # then unzip both wheels there
    # and from conda-forge r-tidyquant 1.0.9: lib/R/library/tidyquant/data/Rdata.rdb (pip: rdata)
    python scripts/trend_study.py cache  --wheels /tmp/dl --out /tmp/study   # slow, once
    python scripts/trend_study.py run    --wheels /tmp/dl --out /tmp/study --windows tune
    python scripts/trend_study.py report --out /tmp/study --windows tune

Every figure comes from the live engine (``SimRunner`` → ``DecisionEngine``) with
the live risk limits. Real price sets, all read from public packages:

* ``ohlcv4``  AAPL, MSFT, IBM, GOOG, full daily bars 2000-2013 (bokeh_sampledata).
* ``wide20``  20 large US stocks, adjusted closes 1990-2022 (skfolio). Highs, lows
  and opens are estimated from closes (see ``bars_from_closes``) and volume is flat.
  It trades as five accounts of four stocks each, the size of the live setup, and
  the five equity curves are averaged. All 20 companies still existed in 2022, so
  every long strategy looks better here than it would have at the time.
* ``index2``  S&P 500 and Nasdaq levels with real highs, lows and volume, 1999-2018 (arch).
* ``fang4``   META, AMZN, NFLX, GOOG, full bars 2013-2016 (tidyquant), picked by its
  authors because they had soared, so only comparisons on it mean anything.
* ``approx4`` ohlcv4 rebuilt from closes, to see what that estimate costs each strategy.

Windows: ``tune`` ends 2008, ``holdout`` is 2009 to Feb 2013, ``later`` is Mar 2013
to 2022. Choices are made on ``tune``; ``later`` is read once, at the end.

``cache`` stores each bar's indicator scores, which depend only on the bars, so
replays with other costs, dates or blends reuse them and give identical results.
"""

from __future__ import annotations

import functools
import gzip
import itertools
import json
import os
import pickle
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
    os.environ.setdefault(_v, "1")

import click  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from loguru import logger  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from backtest_report import load_csv  # noqa: E402

import trading_ai.engine.signal_generator as sg  # noqa: E402
import trading_ai.indicators.volatility as volmod  # noqa: E402
import trading_ai.strategies.baselines as basemod  # noqa: E402
import trading_ai.strategies.tsmom as tsmod  # noqa: E402
from trading_ai.analysis.market_regime import RegimeResult, RuleBasedRegimeDetector  # noqa: E402
from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import SignalDirection, TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.base import StrategyMode  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402
from trading_ai.strategies.router import StrategyRouter  # noqa: E402

HISTORY = 400          # bars the engine sees each day (same as backtest_report.py)
CAPITAL = 100_000.0
WINDOWS = {"tune": ("1991-03-01", "2008-12-31"), "holdout": ("2009-01-01", "2013-02-28"),
           "later": ("2013-03-01", "2022-12-28"),
           "bench": ("2001-03-01", "2013-02-28")}      # PR 78's span, to check we match it

# ── data ────────────────────────────────────────────────────────


def bars_from_closes(close: pd.Series, k: float) -> pd.DataFrame:
    """Daily bars from closes alone: open = previous close, high/low extend past
    open and close by ``k`` × the last 20 days' volatility (known the day before)."""
    prev = close.shift(1)
    vol = np.log(close).diff().ewm(span=20, min_periods=5).std().shift(1).bfill()
    df = pd.DataFrame({"open": prev, "close": close}).iloc[1:]
    pad = 1 + k * vol.reindex(df.index)
    df["high"] = df[["open", "close"]].max(axis=1) * pad
    df["low"] = df[["open", "close"]].min(axis=1) / pad
    df["volume"] = 1e6
    return df[["open", "high", "low", "close", "volume"]].astype(float)


RANGE_K = 0.35         # makes the 14-day ATR match real bars on ohlcv4 up to 2008


def _tidyquant_fang(wheels: Path) -> dict[str, pd.DataFrame]:
    """META, AMZN, NFLX, GOOG 2013-2016 with real volume, from the R package's data file."""
    import warnings
    import zlib

    import rdata
    warnings.filterwarnings("ignore", module="rdata")
    blob = next(wheels.glob("**/Rdata.rdb")).read_bytes()          # 4-byte length, then zlib
    long = rdata.conversion.convert(rdata.parser.parse_data(zlib.decompress(blob[4:])))
    out = {}
    for sym, d in long.groupby("symbol", observed=True):
        d = d.set_index(pd.DatetimeIndex(pd.to_datetime(d["date"], unit="D", utc=True)))
        adj = d["adjusted"] / d["close"]
        out[str(sym)] = pd.DataFrame({**{c: d[c] * adj for c in ("open", "high", "low", "close")},
                                      "volume": d["volume"] / adj}).astype(float).sort_index()
    return out


def load_tapes(wheels: Path) -> dict[str, dict[str, pd.DataFrame]]:
    import bokeh_sampledata
    raw = Path(bokeh_sampledata.__file__).parent / "_data" / "stocks.csv.gz"
    real = load_csv(raw, ["AAPL", "MSFT", "IBM", "GOOG"])
    px = pd.read_csv(next(wheels.glob("**/skfolio/datasets/data/sp500_dataset.csv.gz")),
                     index_col=0, parse_dates=True)
    px.index = pd.DatetimeIndex(px.index).tz_localize("UTC")
    wide = {s: bars_from_closes(px[s].dropna(), RANGE_K) for s in sorted(px.columns)}
    approx = {s: bars_from_closes(real[s]["close"], RANGE_K) for s in real}
    index2 = {}
    for s in ("sp500", "nasdaq"):
        d = pd.read_csv(next(wheels.glob(f"**/arch/data/{s}/{s}.csv.gz")))
        d.index = pd.DatetimeIndex(pd.to_datetime(d["Date"], format="%m/%d/%Y", utc=True))
        d.columns = d.columns.str.lower()
        index2[s] = d[["open", "high", "low", "close", "volume"]].astype(float)
    return {"ohlcv4": real, "wide20": wide, "approx4": approx, "index2": index2,
            "fang4": _tidyquant_fang(wheels)}


def risk_free(wheels: Path, index: pd.DatetimeIndex) -> pd.Series:
    """Daily T-bill return: Ken French's monthly RF, then yearly averages from Dec 2018."""
    ff = pd.read_csv(next(wheels.glob("**/arch/data/frenchdata/frenchdata.csv.gz")))
    monthly = {int(d): r / 100 for d, r in zip(ff["Date"], ff["RF"], strict=True)}
    late = {2018: 0.0190, 2019: 0.0215, 2020: 0.0045, 2021: 0.0004, 2022: 0.0143}
    return pd.Series([monthly[t.year * 100 + t.month] / 21
                      if t.year * 100 + t.month in monthly else late[t.year] / 252
                      for t in index], index=index)


# ── indicator cache ─────────────────────────────────────────────

MEMO: dict[tuple[Any, ...], Any] = {}
_ORIG: dict[str, Any] = {}


def _key(name: str, df: pd.DataFrame, extra: tuple[Any, ...]) -> tuple[Any, ...]:
    c, h = df["close"].to_numpy(), df["high"].to_numpy()
    return (name, len(df), df.index[-1].value, float(c[0]), float(c[-1]), float(h[-1]), extra)


class _Last:
    """Stands in for a Series whose reader only wants ``.iloc[-1]``."""

    __slots__ = ("iloc",)

    def __init__(self, value: Any) -> None:
        self.iloc = (value,)


def _memo(name: str, fn: Any) -> Any:
    """Remember the last value(s) of ``fn(df, ...)`` per bar."""
    @functools.wraps(fn)
    def wrapped(df: pd.DataFrame, *a: Any, **kw: Any) -> Any:
        key = _key(name, df, (*a, *sorted(kw.items())))
        if key not in MEMO:
            out = fn(df, *a, **kw)
            MEMO[key] = ({c: out[c].iloc[-1].item() for c in out} if isinstance(out, pd.DataFrame)
                         else out.iloc[-1].item())
        v = MEMO[key]
        return {c: _Last(x) for c, x in v.items()} if isinstance(v, dict) else _Last(v)
    return wrapped


def install_cache() -> None:
    """The engine only reads the last row of each of these, so that is all we keep."""
    if _ORIG:
        return
    for name in ("trend_score", "momentum_score", "volume_score", "statistical_edge",
                 "breakout_signal", "liquidity_sweeps"):
        _ORIG[name] = getattr(sg, name)
        setattr(sg, name, _memo(name, _ORIG[name]))
    _ORIG["atr"] = volmod.atr
    volmod.atr = tsmod.atr = basemod.atr = _memo("atr", _ORIG["atr"])
    _ORIG["regime"] = RuleBasedRegimeDetector.detect

    def detect(self: Any, df: pd.DataFrame) -> RegimeResult:
        key = _key("regime", df, ())
        if key not in MEMO:
            MEMO[key] = _ORIG["regime"](self, df).regime
        return RegimeResult(regime=MEMO[key], confidence=0.0, indicators={})

    RuleBasedRegimeDetector.detect = detect  # type: ignore[method-assign]


def cache_file(out: Path, tape: str, sym: str) -> Path:
    return out / "cache" / f"{tape}-{sym}.pkl.gz"


def build_cache(job: tuple[Path, Path, str, str, int, int]) -> str:
    """Score every bar of one symbol (part ``part`` of ``parts``)."""
    wheels, out, tape, sym, part, parts = job
    logger.remove()
    path = cache_file(out, tape, f"{sym}.{part}")
    if path.exists():
        return f"{path.name} (kept)"
    install_cache()
    df = load_tapes(wheels)[tape][sym]
    gen = sg.SignalGenerator(sym, config=sg.GeneratorConfig(enable_adaptive_weights=False,
                                                            min_composite_score=0.0,
                                                            regime_veto=False))
    ends = np.array_split(np.arange(50, len(df) + 1), parts)[part]
    for e in ends:
        w = df.iloc[max(0, e - HISTORY):e]
        gen.generate(df_primary=w)
        volmod.atr(w, 14)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wb", compresslevel=1) as fh:
        pickle.dump(MEMO, fh)
    MEMO.clear()
    tmp.rename(path)
    return path.name


# ── contenders ──────────────────────────────────────────────────

@dataclass(frozen=True)
class Contender:
    kind: str                                   # composite | tsmom | vote | gated | always_long | long_200d
    params: dict[str, Any] = field(default_factory=dict)
    allow_short: bool = True


CONTENDERS: dict[str, Contender] = {
    "composite": Contender("composite"),                       # live until shorts were turned off
    "trend": Contender("tsmom"),                               # the shadow strategy
    "vote": Contender("vote"),                                 # both tradable in StrategyRouter
    "gated": Contender("gated"),                               # composite, only with the trend
    "long_200d": Contender("long_200d"),                       # long above the 200-day average
    "vote_long": Contender("vote", allow_short=False),         # vote, never opening a short
    # Controls: not candidates.
    "composite_long": Contender("composite", allow_short=False),   # live since X1-01
    "always_long": Contender("always_long"),                   # same exits, no signal at all
}
SENSITIVITY: dict[str, Contender] = {
    **{f"trend_lb{lb}": Contender("tsmom", {"lookback": lb}) for lb in (126, 189, 315)},
    **{f"trend_stop{s}": Contender("tsmom", {"stop_atr": float(s)}) for s in (2, 3, 6)},
    "trend_noskip": Contender("tsmom", {"skip": 0}),
    "trend_short": Contender("tsmom", {"allow_short": True}),
}


class AlwaysLong:
    """Trend's exits, position size and long-only rule, minus its signal."""

    def __init__(self, symbol: str) -> None:
        self._symbol = symbol

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Any:
        if len(df_primary) < 254:
            return None
        price = float(df_primary["close"].iloc[-1])
        a = float(volmod.atr(df_primary, 20).iloc[-1])
        return replace(LONG_TEMPLATE, symbol=self._symbol, entry_price=price,
                       stop_loss=price - 4 * a, timestamp=df_primary.index[-1].to_pydatetime())


class Gated:
    """The composite, but a signal against the 12-1 trend is dropped."""

    def __init__(self, composite: Any, lookback: int = 252, skip: int = 21) -> None:
        self._gen, self._lb, self._skip = composite, lookback, skip

    def generate(self, df_primary: pd.DataFrame, **kw: Any) -> Any:
        sig = self._gen.generate(df_primary, **kw)
        c = df_primary["close"]
        if sig is None or len(c) <= self._lb:
            return None
        up = float(c.iloc[-1 - self._skip] / c.iloc[-1 - self._lb] - 1) > 0
        return sig if up == (sig.direction == SignalDirection.LONG) else None


def _template() -> Any:
    from datetime import UTC, datetime

    from trading_ai.core.models import MarketRegime, Signal
    return Signal(symbol="X", direction=SignalDirection.LONG, confidence=0.8, components=(),
                  regime=MarketRegime.UNKNOWN, timestamp=datetime(2000, 1, 1, tzinfo=UTC),
                  entry_price=1.0, stop_loss=None, take_profit=None, risk_reward=None,
                  metadata={"strategy_id": "always_long"})


LONG_TEMPLATE = _template()


def make_generator(c: Contender, sym: str) -> Any:
    reg = default_registry()
    comp = StrategySpec(id="composite", kind="composite", mode=StrategyMode.LIVE,
                        params={"min_composite_score": 0.15})
    trend = StrategySpec(id="tsmom", kind="tsmom", mode=StrategyMode.LIVE, params=c.params)
    if c.kind == "always_long":
        return AlwaysLong(sym)
    if c.kind == "long_200d":
        return StrategySignalAdapter(reg.build(
            StrategySpec(id="sma_trend", kind="sma_trend"), sym), sym)
    if c.kind == "vote":
        return StrategyRouter(sym, [(s, reg.build(s, sym)) for s in (comp, trend)])
    if c.kind == "gated":
        return Gated(StrategySignalAdapter(reg.build(comp, sym), sym))
    return StrategySignalAdapter(reg.build(comp if c.kind == "composite" else trend, sym), sym)


class Resumed:
    """Models an owner who presses resume ``days`` after a safety stop paused trading.
    Without this, one stop ends an account's trading for the rest of a window."""

    def __init__(self, inner: Any, engine: dict[str, Any], clock: Any, days: int,
                 log: list[Any]) -> None:
        self._inner, self._engine, self._clock = inner, engine, clock
        self._wait, self._log = pd.Timedelta(days=days), log

    def generate(self, df_primary: pd.DataFrame, **kw: Any) -> Any:
        eng, now = self._engine["engine"], self._clock()
        if eng.is_paused or eng.risk_halted:
            since = self._engine.setdefault("since", now)
            if now - since >= self._wait:
                eng.resume()
                # Re-base the drawdown peak on every resume, so a stop can't fire again at once.
                # resume() now does this itself, but only when the drawdown stop was reached.
                eng._portfolio.peak_equity = eng.broker.get_account().equity
                self._engine.pop("since")
                self._log.append(now)
        return self._inner.generate(df_primary, **kw)


# ── replay ──────────────────────────────────────────────────────

def baskets(tape: str, symbols: list[str]) -> list[list[str]]:
    """Fixed alphabetical groups of four (the live setup's size)."""
    return [symbols] if tape != "wide20" else [symbols[i:i + 4] for i in range(0, 20, 4)]


def replay(job: dict[str, Any]) -> dict[str, Any]:
    """One account, one contender, one window; returns daily equity and net exposure."""
    logger.remove()
    install_cache()
    c: Contender = job["contender"]
    tape = load_tapes(job["wheels"])[job["tape"]]
    t0, t1 = (pd.Timestamp(t, tz="UTC") for t in job["window"])
    sliced: dict[str, pd.DataFrame] = {}
    for s in job["symbols"]:
        df = tape[s].loc[:t1]
        sliced[s] = df.iloc[max(0, df.index.searchsorted(t0) - HISTORY):]
    _load_cache(job["out"], job["tape"], job["symbols"])
    index = sorted(set().union(*(d.index for d in sliced.values())))
    warm = max(260, int(np.searchsorted(pd.DatetimeIndex(index), t0)))

    resumes: list[Any] = []

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        gens = {s: make_generator(c, s) for s in sliced}
        ref: dict[str, Any] = {}
        if job["resume_days"]:
            gens = {s: Resumed(g, ref, clock, job["resume_days"], resumes) for s, g in gens.items()}
        ref["engine"] = DecisionEngine(broker, gens, config=EngineConfig(  # type: ignore[arg-type]
            primary_timeframe=TimeFrame.D1, allow_short=c.allow_short),
            initial_capital=CAPITAL, clock=clock)
        return ref["engine"]  # type: ignore[no-any-return]

    m = job["cost_mult"]
    res = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=CAPITAL,
                    commission=CommissionModel(pct_fee=5e-4 * m),
                    slippage=FixedSlippage(bps=2.0 * m), fill_timing="next_open",
                    warmup_bars=warm, max_history=HISTORY).run(sliced)
    eq = res.equity.astype(float)
    eq.index = pd.DatetimeIndex(eq.index)
    net = pd.Series(0.0, index=eq.index)
    contrib = {}
    for s, df in sliced.items():
        q = pd.Series(0.0, index=eq.index)
        cash = 0.0
        for o in res.orders:
            if o.symbol == s and o.status in ("filled", "partial") and o.price:
                d = o.quantity if o.side == "buy" else -o.quantity
                q.loc[q.index >= o.time] += d
                cash -= d * o.price + o.commission
        close = df["close"].reindex(eq.index).ffill()
        net += (q * close.fillna(0)) / eq
        contrib[s] = float(cash + q.iloc[-1] * close.iloc[-1])
    return {**{k: job[k] for k in ("name", "tape", "window_name", "cost_mult", "basket")},
            "equity": eq, "net": net, "contrib": contrib, "orders": len(res.orders),
            "entries": sum(1 for o in res.orders if o.notes.startswith("confidence=")),
            "errors": len(res.errors), "resumes": resumes}


_LOADED: list[tuple[str, tuple[str, ...]]] = []


def _load_cache(out: Path, tape: str, symbols: list[str]) -> None:
    """Keep one basket's scores in memory at a time."""
    if [(tape, tuple(symbols))] == _LOADED:
        return
    MEMO.clear()
    for s in symbols:
        for p in out.glob(f"cache/{tape}-{s}.*.pkl.gz"):
            with gzip.open(p) as fh:
                MEMO.update(pickle.load(fh))
    _LOADED[:] = [(tape, tuple(symbols))]


# ── scoring ─────────────────────────────────────────────────────

def sharpe(r: np.ndarray) -> float:
    sd = r.std()
    return float(r.mean() / sd * np.sqrt(252)) if sd > 0 else 0.0


def alpha_beta(y: np.ndarray, x: np.ndarray, lags: int = 10) -> tuple[float, float, float]:
    """Annual alpha, its Newey-West t-statistic, and beta."""
    X = np.column_stack([np.ones_like(x), x])
    inv = np.linalg.inv(X.T @ X)
    b = inv @ X.T @ y
    u = X * (y - X @ b)[:, None]
    S = u.T @ u
    for k in range(1, lags + 1):
        g = u[k:].T @ u[:-k]
        S += (1 - k / (lags + 1)) * (g + g.T)
    se = np.sqrt((inv @ S @ inv)[0, 0])
    return float(b[0] * 252), float(b[0] / se) if se > 0 else 0.0, float(b[1])


def bootstrap_diff(a: np.ndarray, b: np.ndarray, n: int = 2000, block: int = 60,
                   seed: int = 0) -> tuple[float, float, float]:
    """Sharpe(a) − Sharpe(b): 5th and 95th percentile, share of resamples above zero.
    Whole blocks of days are drawn for both at once, so shared market moves cancel."""
    rng = np.random.default_rng(seed)
    n_obs, k = len(a), int(np.ceil(len(a) / block))
    d = np.empty(n)
    for i in range(n):
        idx = (rng.integers(0, n_obs, k)[:, None] + np.arange(block)).ravel()[:n_obs] % n_obs
        d[i] = sharpe(a[idx]) - sharpe(b[idx])
    return float(np.quantile(d, .05)), float(np.quantile(d, .95)), float((d > 0).mean())


def combine(rows: list[dict[str, Any]]) -> tuple[pd.Series, pd.Series]:
    """Average the accounts' daily returns and net exposure."""
    r = pd.concat([x["equity"].pct_change().fillna(x["equity"].iloc[0] / CAPITAL - 1)
                   for x in rows], axis=1).mean(axis=1)
    return r, pd.concat([x["net"] for x in rows], axis=1).mean(axis=1)


def score(r: pd.Series, net: pd.Series, mkt: pd.Series, rf: pd.Series) -> dict[str, float]:
    eq = (1 + r).cumprod()
    years = len(r) / 252
    # Money tied up in positions could have earned T-bill interest.
    ex = (r - net.shift(1).fillna(0) * rf).to_numpy()
    a, t, b = alpha_beta(ex, (mkt - rf).to_numpy())
    vol = float(r.std() * np.sqrt(252))
    return {"ret": float(eq.iloc[-1] - 1), "cagr": float(eq.iloc[-1] ** (1 / years) - 1),
            "sharpe": sharpe(r.to_numpy()), "sharpe_ex": sharpe(ex), "vol": vol,
            "dd": float((eq / eq.cummax().clip(lower=1) - 1).min()), "net": float(net.mean()),
            "alpha": a, "alpha_t": t, "beta": b,
            "cagr_3vol": float(r.mean() * 252 * 0.03 / vol) if vol else 0.0}


# ── commands ────────────────────────────────────────────────────

@click.group()
def cli() -> None:
    logger.remove()


_wheels = click.option("--wheels", type=click.Path(path_type=Path), required=True)
_out = click.option("--out", type=click.Path(path_type=Path), required=True)
_workers = click.option("--workers", default=os.cpu_count() or 1, show_default=True)


@cli.command()
@_wheels
@_out
@_workers
@click.option("--tapes", default="ohlcv4,approx4,index2,fang4,wide20", show_default=True)
def cache(wheels: Path, out: Path, workers: int, tapes: str) -> None:
    """Score every bar once (about 25 minutes on 4 cores)."""
    data = load_tapes(wheels)
    parts = 4
    jobs = [(wheels, out, t, s, p, parts)
            for t in tapes.split(",") for s in data[t] for p in range(parts)]
    with ProcessPoolExecutor(workers) as ex:
        for done in ex.map(build_cache, jobs):
            click.echo(done)


@cli.command()
@_wheels
@_out
@_workers
@click.option("--windows", default="tune", show_default=True)
@click.option("--tapes", default="ohlcv4,wide20", show_default=True)
@click.option("--names", default=",".join(CONTENDERS), show_default=True)
@click.option("--sensitivity", is_flag=True, help="Trend parameter variants instead")
@click.option("--resume-days", default=30, show_default=True,
              help="Resume this many days after a safety stop; 0 = never")
@click.option("--costs", default="1", show_default=True, help="Cost multiples of 5+2 bps")
def run(wheels: Path, out: Path, workers: int, windows: str, tapes: str, names: str,
        sensitivity: bool, resume_days: int, costs: str) -> None:
    """Replay the contenders and save one pickle per run."""
    data = load_tapes(wheels)
    pool = SENSITIVITY if sensitivity else {n: CONTENDERS[n] for n in names.split(",")}
    jobs: list[dict[str, Any]] = []
    for t, w in itertools.product(tapes.split(","), windows.split(",")):
        for i, syms in enumerate(baskets(t, list(data[t]))):
            for (n, c), m in itertools.product(pool.items(), map(float, costs.split(","))):
                f = out / "runs" / f"{t}-{w}-{n}-{m:g}-{i}.pkl"
                first, last = data[t][syms[0]].index[[0, -1]]
                w0, w1 = (pd.Timestamp(x, tz="UTC") for x in WINDOWS[w])
                # A year of warm-up plus a few months to trade, or there is nothing to score.
                if f.exists() or min(last, w1) - max(first + pd.Timedelta(days=380), w0) \
                        < pd.Timedelta(days=90):
                    continue
                jobs.append({"wheels": wheels, "out": out, "tape": t, "window_name": w,
                             "window": WINDOWS[w], "symbols": syms, "basket": i, "name": n,
                             "contender": c, "cost_mult": m, "resume_days": resume_days, "file": f})
    (out / "runs").mkdir(parents=True, exist_ok=True)
    with ProcessPoolExecutor(workers) as ex:
        for job, res in zip(jobs, ex.map(replay, jobs), strict=True):
            job["file"].write_bytes(pickle.dumps(res))
            if res["errors"]:
                click.echo(f"{job['file'].name}: {res['errors']} errors")
    click.echo(f"{len(jobs)} runs")


@cli.command()
@_wheels
@_out
@click.option("--windows", default="tune", show_default=True)
def report(wheels: Path, out: Path, windows: str) -> None:
    """Print the tables."""
    data = load_tapes(wheels)
    runs: dict[tuple[str, str, float, str], list[dict[str, Any]]] = {}
    for f in sorted((out / "runs").glob("*.pkl")):
        x = pickle.loads(f.read_bytes())
        if x["window_name"] in windows.split(","):
            runs.setdefault((x["tape"], x["window_name"], x["cost_mult"], x["name"]), []).append(x)
    summary: dict[str, Any] = {}
    for k in [k for k, v in runs.items() if len(v) < len(baskets(k[0], list(data[k[0]])))]:
        click.echo(f"skipping {k}: only {len(runs.pop(k))} accounts finished")
    for tape, w, m in sorted({k[:3] for k in runs}):
        group = {k[3]: v for k, v in runs.items() if k[:3] == (tape, w, m)}
        order = [n for n in (*CONTENDERS, *SENSITIVITY) if n in group]
        rets = {n: combine(group[n]) for n in order}
        if {"composite", "trend"} <= set(rets):       # two half-size accounts side by side
            rets["half_half"] = tuple((rets["composite"][i] + rets["trend"][i]) / 2  # type: ignore[assignment]
                                      for i in (0, 1))
        idx = next(iter(rets.values()))[0].index
        px = pd.concat({s: d["close"] for s, d in data[tape].items()}, axis=1)
        mkt = px.pct_change(fill_method=None).reindex(idx).mean(axis=1).fillna(0)
        rf = risk_free(wheels, idx)
        click.echo(f"\n== {tape} {w} costs x{m:g}  {idx[0].date()}..{idx[-1].date()}  "
                   f"hold-all Sharpe {sharpe((mkt - rf).to_numpy()):.2f}")
        click.echo(f"{'':15s}{'return':>8s}{'CAGR':>7s}{'Sharpe':>7s}{'xs.Shp':>7s}{'maxDD':>7s}"
                   f"{'invest':>7s}{'beta':>6s}{'alpha':>7s}{'t':>6s}{'@3%vol':>7s}{'trades':>7s}{'stops':>6s}"
                   f"  Sharpe minus composite [5%, 95%] P(>0)")
        for n, (r, net) in rets.items():
            s: dict[str, Any] = score(r, net, mkt, rf)
            trades = sum(x["entries"] for x in group.get(n, []))
            stops = sum(len(x["resumes"]) for x in group.get(n, []))
            line = (f"{n:15s}{s['ret']:+8.1%}{s['cagr']:+7.2%}{s['sharpe']:7.2f}"
                    f"{s['sharpe_ex']:7.2f}{s['dd']:7.1%}{s['net']:7.1%}{s['beta']:6.2f}"
                    f"{s['alpha']:+7.2%}{s['alpha_t']:6.1f}{s['cagr_3vol']:+7.2%}{trades:7d}{stops:6d}")
            if "composite" in rets and n != "composite":
                lo, hi, p = bootstrap_diff(r.to_numpy(), rets["composite"][0].to_numpy())
                line += f"  [{lo:+.2f}, {hi:+.2f}] {p:.0%}"
                s.update(diff_lo=lo, diff_hi=hi, p_better=p)
            if "composite_long" in rets and n != "composite_long":
                lo, hi, p = bootstrap_diff(r.to_numpy(), rets["composite_long"][0].to_numpy())
                line += f"  vs composite_long [{lo:+.2f}, {hi:+.2f}] {p:.0%}"
                s.update(p_better_composite_long=p)
            if "always_long" in rets and n not in ("always_long",):
                lo, hi, p = bootstrap_diff(r.to_numpy(), rets["always_long"][0].to_numpy())
                line += f"  vs always_long {p:.0%}"
                s.update(p_better_always_long=p)
            click.echo(line)
            s["trades"], s["safety_stops"] = trades, stops
            s["by_year"] = {str(y): float((1 + g).prod() - 1) for y, g in r.groupby(r.index.year)}
            s["per_symbol"] = {k: v for x in group.get(n, []) for k, v in x["contrib"].items()}
            summary[f"{tape}/{w}/x{m:g}/{n}"] = s
    (out / f"summary-{windows.replace(',', '_')}.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")


if __name__ == "__main__":
    cli()
