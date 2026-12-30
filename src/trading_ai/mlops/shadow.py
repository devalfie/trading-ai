"""
Champion/challenger in shadow.

On every live bar, :class:`ShadowRecorder.observe` records the champion's
signal (what the engine actually emitted) and runs each challenger generator on
the same bars, recording its signal too. Nothing is ordered. Nightly,
:func:`compare` scores every strategy on what its signals would have earned
over the following bars, net of a cost per position change, checks PSI drift of
each strategy's confidence against its reference window, and recommends a
demotion when a challenger has beaten the champion by a clear margin.

Signals live in ``shadow_signals`` (own MetaData, created on first use).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from loguru import logger
from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    insert,
    select,
)
from sqlalchemy.engine import Engine

from trading_ai.mlops.drift import drift_level, psi

CHAMPION = "champion"

metadata = MetaData()

shadow_signals = Table(
    "shadow_signals", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("strategy", String(64), nullable=False, index=True),
    Column("symbol", String(32), nullable=False, index=True),
    Column("bar_time", DateTime(timezone=True), nullable=False, index=True),
    Column("position", Integer, nullable=False),        # +1 long, -1 short, 0 flat/none
    Column("confidence", Float, nullable=False),
    Column("close", Float, nullable=False),
    Column("recorded_at", DateTime(timezone=True), nullable=False),
)


def _position(signal: Any) -> int:
    if signal is None:
        return 0
    d = getattr(getattr(signal, "direction", None), "value", "")
    return 1 if d == "long" else -1 if d == "short" else 0


def _utc(ts: Any) -> datetime:
    t = pd.Timestamp(ts)
    return (t.tz_localize(UTC) if t.tzinfo is None else t.tz_convert(UTC)).to_pydatetime()


class ShadowRecorder:
    """
    Parameters
    ----------
    challengers : ``{name: factory(symbol) -> generator}``; each generator needs
                  ``generate(df_primary=...)`` (a SignalGenerator or a
                  StrategySignalAdapter). Built lazily per symbol.
    url / engine: the trading database (``TRADING_AI_DATABASE_URL`` by default).
    """

    def __init__(self, challengers: dict[str, Callable[[str], Any]], url: str | None = None,
                 engine: Engine | None = None) -> None:
        if engine is None:
            from trading_ai.storage.store import refuse_unusable, resolve_database_url
            url = resolve_database_url(url)
            refuse_unusable(url)
            engine = create_engine(url)
        self.engine = engine
        metadata.create_all(self.engine)
        self._factories = dict(challengers)
        self._gens: dict[tuple[str, str], Any] = {}

    def observe(self, symbol: str, df: pd.DataFrame, champion_signal: Any = None) -> None:
        """Record one closed bar. Never raises: shadow work must not disturb trading."""
        if df is None or df.empty:
            return
        try:
            bar_time, close = _utc(df.index[-1]), float(df["close"].iloc[-1])
            rows = [self._row(CHAMPION, symbol, bar_time, close, champion_signal)]
            for name, factory in self._factories.items():
                try:
                    gen = self._gens.get((name, symbol))
                    if gen is None:
                        gen = self._gens[(name, symbol)] = factory(symbol)
                    rows.append(self._row(name, symbol, bar_time, close,
                                          gen.generate(df_primary=df)))
                except Exception as exc:
                    logger.warning(f"Shadow challenger {name} failed on {symbol}: {exc}")
            with self.engine.begin() as conn:
                conn.execute(insert(shadow_signals), rows)
        except Exception as exc:
            logger.warning(f"Shadow recording failed for {symbol}: {exc}")

    @staticmethod
    def _row(strategy: str, symbol: str, bar_time: datetime, close: float,
             signal: Any) -> dict[str, Any]:
        return {"strategy": strategy, "symbol": symbol, "bar_time": bar_time,
                "position": _position(signal),
                "confidence": float(getattr(signal, "confidence", 0.0) or 0.0),
                "close": close, "recorded_at": datetime.now(UTC)}

    def frame(self, since: datetime | None = None) -> pd.DataFrame:
        q = select(shadow_signals)
        if since is not None:
            q = q.where(shadow_signals.c.bar_time >= since)
        with self.engine.connect() as conn:
            return pd.DataFrame([dict(r._mapping) for r in conn.execute(q)])


@dataclass
class StrategyShadowScore:
    strategy: str
    bars: int
    signals: int
    net_return: float
    sharpe: float
    psi: float
    drift: str


@dataclass
class ShadowReport:
    window_start: str
    window_end: str
    scores: list[StrategyShadowScore] = field(default_factory=list)
    recommendation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["scores"] = [asdict(s) for s in self.scores]
        return d


def strategy_returns(df: pd.DataFrame, cost_bps: float = 7.0,
                     hold_bars: int = 5) -> dict[str, pd.Series]:
    """
    Per-strategy bar returns of a simple shadow book: a signal opens a position
    held for ``hold_bars`` bars or until an opposite signal; ``cost_bps`` is
    charged on each position change. Equal weight across symbols.
    """
    out: dict[str, pd.Series] = {}
    if df.empty:
        return out
    df = df.copy()
    df["bar_time"] = pd.to_datetime(df["bar_time"], utc=True)
    for strat, g in df.groupby("strategy"):
        per_symbol = []
        for _sym, s in g.sort_values("bar_time").groupby("symbol"):
            s = s.drop_duplicates("bar_time", keep="last").set_index("bar_time")
            ret = s["close"].pct_change().shift(-1).fillna(0.0)   # next bar's return
            pos = np.zeros(len(s))
            held, left = 0, 0
            for i, p in enumerate(s["position"].to_numpy()):
                if p != 0 and p != held:
                    held, left = int(p), hold_bars
                elif p == held and p != 0:
                    left = hold_bars
                elif left <= 0:
                    held = 0
                pos[i] = held
                left -= 1
            turns = np.abs(np.diff(np.concatenate([[0.0], pos])))
            per_symbol.append(pd.Series(pos * ret.to_numpy() - turns * cost_bps / 10_000,
                                        index=s.index))
        out[str(strat)] = pd.concat(per_symbol, axis=1).fillna(0.0).mean(axis=1).sort_index()
    return out


def compare(recorder: ShadowRecorder, *, window_days: int = 30, reference_days: int = 90,
            now: datetime | None = None, cost_bps: float = 7.0, hold_bars: int = 5,
            margin_sharpe: float = 0.5, min_bars: int = 20,
            periods_per_year: int = 252) -> ShadowReport:
    """Score the last ``window_days`` and check drift against the ``reference_days`` before."""
    now = now or datetime.now(UTC)
    start = now - timedelta(days=window_days)
    ref_start = start - timedelta(days=reference_days)
    data = recorder.frame(since=ref_start)
    report = ShadowReport(window_start=start.date().isoformat(), window_end=now.date().isoformat())
    if data.empty:
        return report
    data["bar_time"] = pd.to_datetime(data["bar_time"], utc=True)
    recent = data[data["bar_time"] >= pd.Timestamp(start)]
    ref = data[data["bar_time"] < pd.Timestamp(start)]
    rets = strategy_returns(recent, cost_bps=cost_bps, hold_bars=hold_bars)
    for strat, r in rets.items():
        sd = float(r.std())
        sharpe = float(r.mean() / sd * math.sqrt(periods_per_year)) if sd > 0 else 0.0
        conf_ref = ref.loc[(ref["strategy"] == strat) & (ref["position"] != 0), "confidence"]
        conf_cur = recent.loc[(recent["strategy"] == strat) & (recent["position"] != 0),
                              "confidence"]
        p = psi(conf_ref, conf_cur) if len(conf_ref) >= 20 and len(conf_cur) >= 5 else 0.0
        sig = int((recent["strategy"] == strat).mul(recent["position"] != 0).sum())
        report.scores.append(StrategyShadowScore(strat, len(r), sig,
                                                 float((1 + r).prod() - 1), sharpe, p,
                                                 drift_level(p)))
    report.scores.sort(key=lambda s: -s.sharpe)
    champ = next((s for s in report.scores if s.strategy == CHAMPION), None)
    best = next((s for s in report.scores if s.strategy != CHAMPION), None)
    if champ and best and champ.bars >= min_bars and best.sharpe - champ.sharpe >= margin_sharpe:
        report.recommendation = (f"review: challenger {best.strategy} beat the champion by "
                                 f"{best.sharpe - champ.sharpe:.2f} Sharpe over {champ.bars} bars")
    elif champ and champ.drift == "drift":
        report.recommendation = f"review: champion confidence drifted (PSI {champ.psi:.2f})"
    return report


def summary_line(report: ShadowReport) -> str:
    if not report.scores:
        return "Shadow check: no shadow signals recorded yet"
    parts = [f"Shadow check {report.window_start}..{report.window_end}:"]
    parts += [f"{s.strategy} {s.sharpe:+.2f}" + (f" [{s.drift} PSI {s.psi:.2f}]"
                                                  if s.drift != "stable" else "")
              for s in report.scores[:4]]
    if report.recommendation:
        parts.append("| " + report.recommendation)
    return " ".join(parts)
