#!/usr/bin/env python
"""
Turn ``timeframe_study.py`` replays into comparison tables.

    python scripts/timeframe_report.py --data DIR --runs DIR --spreads FILE --out FILE.json

Replays are cost-free. Costs are charged here to every fill: ``c`` basis points
of the traded value per side. Sizing is not recomputed with costs, which is a
close approximation while positions are a few percent of equity.

``--spreads`` is JSON ``{SYM: {"open+1m"|"10:30"|"13:00"|"15:55": [median
half-spread bps, p90, n]}}``. "Realistic" cost = half spread + 1 bp slippage.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from timeframe_study import CAPITAL, END, MINUTES, START, SYMBOLS  # noqa: E402

from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.sim.runner import OrderRecord  # noqa: E402

LEVELS = (0.0, 1.0, 2.0, 5.0, 7.0, 10.0)
SLIP_BPS = 1.0
SEC_RATE = 0.0000206        # Alpaca fee schedule, sells; each fee type rounds up to 1c a day


def realistic_bps(spreads: dict[str, Any], tf: str) -> dict[str, float]:
    keys = ("open+1m",) if tf == "1d" else ("10:30", "13:00", "15:55")
    return {s: float(np.mean([spreads[s][k][0] for k in keys])) + SLIP_BPS for s in spreads}


def sharpe(daily: pd.Series) -> float:
    return float(daily.mean() / daily.std() * np.sqrt(252)) if daily.std() > 0 else 0.0


def metrics(equity: pd.Series) -> dict[str, float]:
    day = equity.groupby(equity.index.date).last()
    rets = day / day.shift(1, fill_value=CAPITAL) - 1
    years = (pd.Timestamp(day.index[-1]) - pd.Timestamp(day.index[0])).days / 365.25
    full = np.concatenate([[CAPITAL], equity.to_numpy()])
    by_year = day.groupby([d.year for d in day.index]).last()
    return {"total_return": float(day.iloc[-1] / CAPITAL - 1),
            "cagr": float((day.iloc[-1] / CAPITAL) ** (1 / years) - 1),
            "sharpe": sharpe(rets),
            "max_drawdown": float((full / np.maximum.accumulate(full) - 1).min()),
            "by_year": {int(y): float(v) for y, v in
                        (by_year / by_year.shift(1, fill_value=CAPITAL) - 1).items()}}


class Book:
    """All replays of one (timeframe, gate) added into one account."""

    def __init__(self, runs: list[dict[str, Any]], first_year: int) -> None:
        runs = [r for r in runs if int(r["start"][:4]) >= first_year or r["start"][:4] == "2019"]
        index = runs[0]["equity"].index
        for r in runs[1:]:
            index = index.union(r["equity"].index)
        start = pd.Timestamp(f"{first_year}-01-01", tz="UTC")
        self.index = index[index >= start]
        pnl = pd.Series(0.0, index=index)
        held = pd.Series(0.0, index=index)
        fills, trades = [], []
        for symbol in sorted({r["symbols"][0] for r in runs}):
            chunks = sorted((r for r in runs if r["symbols"][0] == symbol),
                            key=lambda r: r["start"])
            carry, parts = 0.0, []
            for r in chunks:
                part = r["equity"] - CAPITAL + carry
                carry = float(part.iloc[-1])
                parts.append(part)
                f = r["fills"]
                if len(f):
                    signed = f.quantity.where(f.side == "buy", -f.quantity)
                    qty = signed.cumsum().where(lambda q: q.abs() > 1e-6, 0.0)
                    value = (qty.abs() * f.price).groupby(f.time).last()
                    own = value.reindex(r["equity"].index, method="ffill").fillna(0.0)
                    held = held.add(own.reindex(index, fill_value=0.0), fill_value=0.0)
                    fills.append(f)
                    orders = [OrderRecord(**row) for row in f.to_dict("records")]
                    trades.append(round_trips(orders))
            joined = pd.concat(parts)
            pnl = pnl.add(joined.reindex(index).ffill().fillna(0.0), fill_value=0.0)
        base = pnl[pnl.index < start]
        self.pnl = pnl[pnl.index >= start] - (float(base.iloc[-1]) if len(base) else 0.0)
        self.exposure = float(held[held.index >= start].mean() / CAPITAL)
        f = pd.concat(fills, ignore_index=True)
        self.fills = f[pd.to_datetime(f.time, utc=True) >= start].reset_index(drop=True)
        t = pd.concat(trades, ignore_index=True)
        self.trades = t[pd.to_datetime(t.entry_time, utc=True) >= start].reset_index(drop=True)
        self.notional = self.fills.quantity * self.fills.price

    def equity(self, bps: float | dict[str, float]) -> pd.Series:
        rate = self.fills.symbol.map(bps) if isinstance(bps, dict) else bps
        cost = pd.Series((self.notional * rate / 1e4).to_numpy(),
                         index=pd.DatetimeIndex(self.fills.time)).groupby(level=0).sum()
        paid = cost.reindex(self.index.union(cost.index), fill_value=0.0).cumsum()
        return CAPITAL + self.pnl - paid.reindex(self.index)

    def trade_stats(self, bps: float | dict[str, float]) -> dict[str, float]:
        t = self.trades
        rate = t.symbol.map(bps) if isinstance(bps, dict) else bps
        net = t.pnl - t.quantity * (t.entry_price + t.exit_price) * rate / 1e4
        return {"win_rate": float((net > 0).mean()),
                "profit_factor": float(net[net > 0].sum() / -net[net < 0].sum())}

    def summary(self, spreads: dict[str, Any], tf: str) -> dict[str, Any]:
        real = realistic_bps(spreads, tf)
        years = (self.index[-1] - self.index[0]).days / 365.25
        gross_pnl = float(self.pnl.iloc[-1])
        traded = float(self.notional.sum())
        t = self.trades
        hours = (pd.to_datetime(t.exit_time) - pd.to_datetime(t.entry_time)).dt.total_seconds()
        days = pd.to_datetime(self.fills.time, utc=True).dt.date
        fee_year = 0.01 * (days[self.fills.side == "sell"].nunique() + days.nunique()) / years
        return {
            "fills": int(len(self.fills)), "trades": int(len(t)),
            "trades_per_year": len(t) / years, "exposure": self.exposure,
            "turnover_per_year": traded / CAPITAL / years,
            "median_hold_hours": float(hours.median() / 3600),
            "gross_bps_per_trade": float((t.pnl / (t.quantity * t.entry_price)).mean() * 1e4),
            "breakeven_bps_per_side": gross_pnl / traded * 1e4,
            "realistic_bps": float((self.fills.symbol.map(real) * self.notional).sum() / traded),
            "fees_per_year_on_1000_usd": fee_year,
            "before_costs": {**metrics(self.equity(0.0)), **self.trade_stats(0.0)},
            "after_costs": {**metrics(self.equity(real)), **self.trade_stats(real)},
            "cost_levels": {str(int(c)): metrics(self.equity(c))["total_return"] for c in LEVELS},
        }


def buy_hold(data: Path, first_year: int, scale: float = 1.0) -> dict[str, float]:
    """Equal amounts of each symbol bought once; ``scale`` < 1 keeps the rest in cash."""
    start = pd.Timestamp(f"{first_year}-01-01", tz="UTC")
    curves = []
    for s in SYMBOLS:
        d = pd.read_pickle(data / f"{s}_1d.pkl").loc[start:pd.Timestamp(END, tz="UTC")
                                                     + pd.Timedelta(days=1)]
        curves.append(d.close / d.open.iloc[0])
    basket = pd.concat(curves, axis=1).ffill().mean(axis=1)
    return metrics(CAPITAL * (1 + scale * (basket - 1)))


def late_fill_bps(book: Book, data: Path, tf: str, minutes: int = 1) -> float:
    """Extra cost per side if each order filled ``minutes`` after the next bar opened."""
    extra = traded = 0.0
    for symbol, f in book.fills.groupby("symbol"):
        opens = pd.read_pickle(data / f"{symbol}_1m.pkl").open
        due = pd.DatetimeIndex(f.time) + pd.Timedelta(minutes=MINUTES[tf] + minutes)
        at = np.minimum(opens.index.searchsorted(due), len(opens) - 1)
        sign = np.where(f.side == "buy", 1.0, -1.0)
        extra += float((sign * (opens.iloc[at].to_numpy() - f.price.to_numpy()) * f.quantity).sum())
        traded += float((f.quantity * f.price).sum())
    return extra / traded * 1e4


def entry_timing(book: Book, data: Path) -> dict[str, Any]:
    """Daily signals, smarter fills: price improvement (bps) over buying at the next open."""
    out: dict[str, list[tuple[str, float]]] = {}
    for symbol, f in book.fills.groupby("symbol"):
        minute = pd.read_pickle(data / f"{symbol}_1m.pkl")
        by_day = {d: g for d, g in minute.groupby(minute.index.date)}
        days = sorted(by_day)
        for o in f.itertuples():
            i = int(np.searchsorted(np.array(days), pd.Timestamp(o.time).date(), side="right"))
            if i >= len(days):
                continue
            g = by_day[days[i]]
            first, sign = float(g.open.iloc[0]), 1.0 if o.side == "buy" else -1.0
            limit = first * (1 - sign * 0.0025)
            touched = (g.low <= limit).any() if sign > 0 else (g.high >= limit).any()
            options = {
                "30 minutes after the open": float(g.open.iloc[min(30, len(g) - 1)]),
                "one hour after the open": float(g.open.iloc[min(60, len(g) - 1)]),
                "day's volume-weighted average": float((g.close * g.volume).sum()
                                                       / g.volume.sum()),
                "at the close": float(g.close.iloc[-1]),
                "limit 0.25% better, else close": limit if touched else float(g.close.iloc[-1]),
            }
            for name, price in options.items():
                out.setdefault(name, []).append((o.side, sign * (first - price) / first * 1e4))
    result = {}
    for name, rows in out.items():
        frame = pd.DataFrame(rows, columns=["side", "bps"])
        result[name] = {side: {"mean_bps": float(g.bps.mean()),
                               "std_err": float(g.bps.std() / np.sqrt(len(g))), "n": int(len(g))}
                        for side, g in frame.groupby("side")}
    return result


@click.command()
@click.option("--data", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--runs", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--spreads", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--out", type=click.Path(path_type=Path), required=True)
def main(data: Path, runs: Path, spreads: Path, out: Path) -> None:
    spread = json.loads(spreads.read_text(encoding="utf-8"))
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for p in sorted(runs.glob("*.pkl")):
        r = pd.read_pickle(p)
        if r["errors"]:
            raise click.ClickException(f"{p.name}: {r['errors'][:3]}")
        groups.setdefault((r["tf"], r["gate"]), []).append(r)

    report: dict[str, Any] = {"symbols": SYMBOLS, "start": START, "end": END,
                              "spreads_half_bps": spread, "periods": {}}
    for first_year in (2019, 2021, 2022):
        rows: dict[str, Any] = {}
        for (tf, gate), rs in groups.items():
            years = {(r["symbols"][0], y) for r in rs
                     for y in range(int(r["start"][:4]), int(r["end"][:4]) + 1)}
            if len(years & {(s, y) for s in SYMBOLS for y in range(first_year, 2023)}) < (
                    len(SYMBOLS) * (2023 - first_year)):
                click.echo(f"{tf}-{gate}: incomplete for {first_year}-2022, left out")
                continue
            book = Book(rs, first_year)
            row = book.summary(spread, tf)
            row["buy_hold_same_exposure"] = buy_hold(data, first_year, book.exposure)
            if tf != "1d":
                row["late_fill_bps"] = late_fill_bps(book, data, tf)
            elif first_year == 2019:
                report["daily_entry_timing"] = entry_timing(book, data)
            rows[f"{tf}" if gate == "none" else f"{tf}+{gate}"] = row
        report["periods"][f"{first_year}-2022"] = {"buy_hold": buy_hold(data, first_year),
                                                   "runs": rows}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1), encoding="utf-8")
    for period, block in report["periods"].items():
        click.echo(f"\n{period}  buy&hold {block['buy_hold']['total_return']:+.1%} "
                   f"dd {block['buy_hold']['max_drawdown']:.1%} "
                   f"sharpe {block['buy_hold']['sharpe']:.2f}")
        for name, r in sorted(block["runs"].items()):
            b, a = r["before_costs"], r["after_costs"]
            click.echo(f"{name:12} gross {b['total_return']:+.2%} net {a['total_return']:+.2%} "
                       f"dd {a['max_drawdown']:.1%} sh {a['sharpe']:+.2f} n {r['trades']} "
                       f"win {a['win_rate']:.0%} expo {r['exposure']:.1%} "
                       f"breakeven {r['breakeven_bps_per_side']:.1f} real {r['realistic_bps']:.1f}")


if __name__ == "__main__":
    main()
