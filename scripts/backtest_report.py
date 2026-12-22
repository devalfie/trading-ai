#!/usr/bin/env python
"""
Backtest the live trading setup on past daily prices and print a plain report.

    python scripts/backtest_report.py --csv prices.csv --symbols AAPL,MSFT,IBM,GOOG
    TRADING_AI_DATA_PROVIDER=alpaca python scripts/backtest_report.py --symbols SPY,QQQ \
        --start 2016-01-01

Every bar is replayed through the production engine (``SimRunner`` →
``TradingService.run_cycle`` → ``DecisionEngine``) with the live strategy
settings, risk manager, per-trade cap, cooldown, daily cap, exits and costs, so
the figures describe what the engine as configured today would have done.

``--csv`` takes a long table with columns Ticker, Date, Open, High, Low, Close,
Volume and optionally ``Adj Close``. When ``Adj Close`` is present, prices are
back-adjusted for splits and dividends (factor = Adj Close / Close), otherwise
a stock split shows up as a fake crash.

``--json`` writes every figure (and the closed trades) for later use.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import click
import numpy as np
import pandas as pd
from loguru import logger

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from trading_ai.backtesting.research import sharpe_ratio  # noqa: E402
from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import TimeFrame  # noqa: E402
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig  # noqa: E402
from trading_ai.research.tournament import BASELINES, LIVE_THRESHOLD  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402
from trading_ai.strategies.adapter import StrategySignalAdapter  # noqa: E402
from trading_ai.strategies.registry import StrategySpec, default_registry  # noqa: E402


def load_csv(path: Path, symbols: list[str]) -> dict[str, pd.DataFrame]:
    """Long OHLCV table → {symbol: bars}, split/dividend adjusted when possible."""
    raw = pd.read_csv(path)
    raw.columns = [c.strip().lower().replace(" ", "_") for c in raw.columns]
    sym_col = "ticker" if "ticker" in raw.columns else "symbol"
    tape: dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = raw[raw[sym_col].str.upper() == sym].copy()
        if df.empty:
            continue
        df.index = pd.DatetimeIndex(pd.to_datetime(df["date"], utc=True), name="timestamp")
        df = df.sort_index()
        if "adj_close" in df.columns:
            factor = df["adj_close"] / df["close"]
            for col in ("open", "high", "low", "close"):
                df[col] = df[col] * factor
            df["volume"] = df["volume"] / factor
        tape[sym] = df[["open", "high", "low", "close", "volume"]].astype(float)
    return tape


def run(tape: dict[str, pd.DataFrame], spec: StrategySpec, *, warmup: int, capital: float,
        commission_bps: float, slippage_bps: float) -> tuple[pd.Series, pd.DataFrame, int]:
    """One replay through the live engine; returns equity, closed trades, order count."""
    reg = default_registry()

    def factory(broker: Any, clock: Any) -> DecisionEngine:
        gens = {s: StrategySignalAdapter(reg.build(spec, s), s) for s in tape}
        return DecisionEngine(broker, gens,  # type: ignore[arg-type]
                              config=EngineConfig(primary_timeframe=TimeFrame.D1),
                              initial_capital=capital, clock=clock)

    runner = SimRunner(factory, timeframe=TimeFrame.D1, initial_capital=capital,
                       commission=CommissionModel(pct_fee=commission_bps / 10_000),
                       slippage=FixedSlippage(bps=slippage_bps), fill_timing="next_open",
                       warmup_bars=warmup, max_history=400)
    res = runner.run(tape)
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    return equity, round_trips(res.orders), len(res.orders)


def stats(equity: pd.Series, trades: pd.DataFrame, orders: int, capital: float) -> dict[str, Any]:
    """Headline figures for one run."""
    rets = equity.pct_change().dropna()
    years = max((equity.index[-1] - equity.index[0]).days / 365.25, 1e-9)
    dd = equity / equity.cummax() - 1
    trough = dd.idxmin()
    yearly = equity.resample("YE").last()
    yearly = pd.concat([pd.Series([equity.iloc[0]], index=[equity.index[0]]), yearly])
    by_year = yearly.pct_change().dropna()
    out: dict[str, Any] = {
        "start": str(equity.index[0].date()), "end": str(equity.index[-1].date()),
        "years": round(years, 2), "start_equity": capital, "end_equity": float(equity.iloc[-1]),
        "profit": float(equity.iloc[-1] - capital),
        "total_return": float(equity.iloc[-1] / capital - 1),
        "cagr": float((equity.iloc[-1] / capital) ** (1 / years) - 1),
        "sharpe": float(sharpe_ratio(rets)) if len(rets) > 20 else 0.0,
        "ann_vol": float(rets.std() * np.sqrt(252)),
        "max_drawdown": float(dd.min()),
        "max_drawdown_cash": float((equity - equity.cummax()).min()),
        "max_drawdown_peak": str(equity.loc[:trough].idxmax().date()),
        "max_drawdown_trough": str(trough.date()),
        "best_day": float(rets.max()), "worst_day": float(rets.min()),
        "best_day_cash": float(equity.diff().max()), "worst_day_cash": float(equity.diff().min()),
        "best_year": [str(by_year.idxmax().year), float(by_year.max())] if len(by_year) else None,
        "worst_year": [str(by_year.idxmin().year), float(by_year.min())] if len(by_year) else None,
        "by_year": {str(k.year): float(v) for k, v in by_year.items()},
        "orders": orders, "closed_trades": int(len(trades)),
    }
    if len(trades):
        wins, losses = trades[trades.pnl > 0], trades[trades.pnl <= 0]
        held = (pd.to_datetime(trades.exit_time) - pd.to_datetime(trades.entry_time)).dt.days
        best, worst = trades.loc[trades.pnl.idxmax()], trades.loc[trades.pnl.idxmin()]
        out.update({
            "win_rate": float(len(wins) / len(trades)),
            "avg_win": float(wins.pnl.mean()) if len(wins) else 0.0,
            "avg_loss": float(losses.pnl.mean()) if len(losses) else 0.0,
            "profit_factor": float(wins.pnl.sum() / -losses.pnl.sum())
            if len(losses) and losses.pnl.sum() < 0 else float("inf"),
            "biggest_win": _trade(best), "biggest_loss": _trade(worst),
            "best_trade_pct": float(trades.pnl_pct.max()),
            "worst_trade_pct": float(trades.pnl_pct.min()),
            "avg_days_held": float(held.mean()), "longest_hold_days": int(held.max()),
            "longest_losing_streak": _streak(trades.sort_values("exit_time").pnl <= 0),
            "commission_paid": float(trades.commission.sum()),
            "longs": int((trades.side == "buy").sum()), "shorts": int((trades.side == "sell").sum()),
            "per_symbol": {s: {"trades": int(len(g)), "pnl": float(g.pnl.sum()),
                               "win_rate": float((g.pnl > 0).mean())}
                           for s, g in trades.groupby("symbol")},
        })
    return out


def _trade(t: pd.Series) -> dict[str, Any]:
    return {"symbol": t.symbol, "side": "long" if t.side == "buy" else "short",
            "pnl": float(t.pnl), "pnl_pct": float(t.pnl_pct), "quantity": float(t.quantity),
            "entry": str(pd.Timestamp(t.entry_time).date()), "entry_price": float(t.entry_price),
            "exit": str(pd.Timestamp(t.exit_time).date()), "exit_price": float(t.exit_price)}


def _streak(flags: pd.Series) -> int:
    best = cur = 0
    for f in flags:
        cur = cur + 1 if f else 0
        best = max(best, cur)
    return best


@click.command()
@click.option("--csv", "csv_path", type=click.Path(exists=True, path_type=Path), default=None,
              help="Long OHLCV table (else the configured data provider)")
@click.option("--symbols", default="AAPL,MSFT,IBM,GOOG", show_default=True)
@click.option("--start", default=None, help="Provider only: first date (YYYY-MM-DD)")
@click.option("--end", default=None)
@click.option("--capital", default=100_000.0, show_default=True)
@click.option("--warmup", default=260, show_default=True, help="Bars of history before trading")
@click.option("--commission-bps", default=5.0, show_default=True)
@click.option("--slippage-bps", default=2.0, show_default=True)
@click.option("--baselines/--no-baselines", default=True, show_default=True,
              help="Also run the shadow baselines for comparison")
@click.option("--json", "json_path", type=click.Path(path_type=Path), default=None)
def main(csv_path: Path | None, symbols: str, start: str | None, end: str | None,
         capital: float, warmup: int, commission_bps: float, slippage_bps: float,
         baselines: bool, json_path: Path | None) -> None:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if csv_path:
        tape = load_csv(csv_path, syms)
    else:
        from trading_ai.data import default_provider
        provider = default_provider(cache_ttl_seconds=3600, disk_cache=True)
        t0 = datetime.fromisoformat(start or "2015-01-01")
        t1 = datetime.fromisoformat(end) if end else datetime.utcnow()
        tape = {s: provider.get_bars(s, TimeFrame.D1, start=t0, end=t1) for s in syms}
    tape = {s: df for s, df in tape.items() if len(df) > warmup + 100}
    if not tape:
        raise click.ClickException("no symbol has enough bars")

    kw = dict(warmup=warmup, capital=capital, commission_bps=commission_bps,
              slippage_bps=slippage_bps)
    live = StrategySpec(id="composite", kind="composite",
                        params={"min_composite_score": LIVE_THRESHOLD})
    equity, trades, n = run(tape, live, **kw)  # type: ignore[arg-type]
    report: dict[str, Any] = {"symbols": sorted(tape), "live": stats(equity, trades, n, capital),
                              "settings": {**kw, "threshold": LIVE_THRESHOLD,
                                           "fills": "next_open"}}

    # Buy and hold the same symbols in equal parts over the same dates, no costs.
    span = {s: df.loc[equity.index[0]:equity.index[-1], "close"] for s, df in tape.items()}
    report["buy_hold"] = {s: float(c.iloc[-1] / c.iloc[0] - 1) for s, c in span.items() if len(c)}
    report["buy_hold_equal_weight"] = float(np.mean(list(report["buy_hold"].values())))

    if baselines:
        report["baselines"] = {}
        for name, d in BASELINES.items():
            eq, tr, k = run(tape, StrategySpec(id=name, kind=d["kind"], params=d["params"]),
                            **kw)  # type: ignore[arg-type]
            s = stats(eq, tr, k, capital)
            report["baselines"][name] = {k2: s.get(k2) for k2 in (
                "total_return", "cagr", "sharpe", "max_drawdown", "closed_trades", "win_rate")}

    _print(report)
    if json_path:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        report["trades"] = json.loads(trades.to_json(orient="records", date_format="iso"))
        json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        click.echo(f"\nwrote {json_path}")


def _print(r: dict[str, Any]) -> None:
    s = r["live"]
    m = lambda x: f"${x:,.0f}"  # noqa: E731
    click.echo(f"\nLive setup on {', '.join(r['symbols'])}: {s['start']} → {s['end']} "
               f"({s['years']} years)")
    click.echo(f"  {m(s['start_equity'])} → {m(s['end_equity'])}  profit {m(s['profit'])} "
               f"({s['total_return']:+.1%}, {s['cagr']:+.2%}/yr)")
    click.echo(f"  Sharpe {s['sharpe']:.2f}, volatility {s['ann_vol']:.1%}/yr, max drawdown "
               f"{s['max_drawdown']:.1%} ({m(s['max_drawdown_cash'])}, "
               f"{s['max_drawdown_peak']} → {s['max_drawdown_trough']})")
    click.echo(f"  best day {s['best_day']:+.2%} ({m(s['best_day_cash'])}), worst day "
               f"{s['worst_day']:+.2%} ({m(s['worst_day_cash'])})")
    if s.get("best_year"):
        click.echo(f"  best year {s['best_year'][0]} {s['best_year'][1]:+.1%}, worst year "
                   f"{s['worst_year'][0]} {s['worst_year'][1]:+.1%}")
    click.echo(f"  orders {s['orders']}, closed trades {s['closed_trades']}")
    if s["closed_trades"]:
        bw, bl = s["biggest_win"], s["biggest_loss"]
        click.echo(f"  win rate {s['win_rate']:.1%}, avg win {m(s['avg_win'])}, avg loss "
                   f"{m(s['avg_loss'])}, profit factor {s['profit_factor']:.2f}")
        click.echo(f"  biggest win  {m(bw['pnl'])} ({bw['pnl_pct']:+.1%}) {bw['side']} "
                   f"{bw['symbol']} {bw['entry']} → {bw['exit']}")
        click.echo(f"  biggest loss {m(bl['pnl'])} ({bl['pnl_pct']:+.1%}) {bl['side']} "
                   f"{bl['symbol']} {bl['entry']} → {bl['exit']}")
        click.echo(f"  avg hold {s['avg_days_held']:.0f} days, longest {s['longest_hold_days']}, "
                   f"longest losing streak {s['longest_losing_streak']}, "
                   f"costs {m(s['commission_paid'])}, longs {s['longs']} / shorts {s['shorts']}")
        for sym, p in s["per_symbol"].items():
            click.echo(f"    {sym:6s} {p['trades']:4d} trades  {m(p['pnl']):>10s}  "
                       f"win {p['win_rate']:.0%}")
    click.echo(f"  buy & hold, equal weight: {r['buy_hold_equal_weight']:+.1%}  " + ", ".join(
        f"{k} {v:+.0%}" for k, v in r["buy_hold"].items()))
    for name, b in r.get("baselines", {}).items():
        click.echo(f"  baseline {name:16s} {b['total_return']:+8.1%}  Sharpe {b['sharpe']:.2f}  "
                   f"max DD {b['max_drawdown']:.1%}  trades {b['closed_trades']}")


if __name__ == "__main__":
    main()
