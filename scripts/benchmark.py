#!/usr/bin/env python
"""
The engine scoreboard: one fixed, repeatable backtest on real prices.

    python scripts/benchmark.py                          # run, save <git-sha>.json
    python scripts/benchmark.py --compare main.json      # + markdown table vs a baseline

The engine is built the way ``trading-ai run`` builds it (config/strategies.yaml
through ``build_routers``, default ``RiskParameters``, ``TradingLimits.from_env``,
``ExitConfig.from_env``, the portfolio overlay from env) and replayed bar by
bar through ``SimRunner`` with next-open fills and 5 + 2 bps costs. Each window
starts a fresh $100,000 account.

Windows (fixed; change them only with the conductor):

* ``TUNE``     2001-03-13 .. 2008-12-31  AAPL MSFT IBM GOOG  — tune on this only
* ``HOLDOUT``  2009-01-01 .. 2013-02-28  AAPL MSFT IBM GOOG  — never tune on it
* ``HOLDOUT2`` 2013-03-01 .. 2017-11-10  S&P 500 index, Nasdaq Composite, MSFT —
  other instruments and later years, so wins on four tech names must generalise

Prices are real daily bars (split/dividend adjusted where the source has
``Adj Close``) shipped inside pinned PyPI wheels, downloaded once by URL and
SHA-256 into ``~/.cache/trading-ai/bench`` (no API keys needed):
bokeh_sampledata (the four stocks to 2013), arch (indices 1999-2018) and
pmdarima (MSFT to 2017). The indices are price indices (no dividends) traded
as if they were ETFs.

Any ``TRADING_*`` variables set when it runs are recorded in the JSON, so a
branch can show an option's effect (e.g. an exit or sizing setting) without
changing defaults.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import urllib.request
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import click
import pandas as pd
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from trading_ai.brokers.paper import CommissionModel  # noqa: E402
from trading_ai.core.models import RiskParameters, TimeFrame  # noqa: E402
from trading_ai.sim import FixedSlippage, SimRunner  # noqa: E402
from trading_ai.sim.backtest import round_trips  # noqa: E402

_spec = importlib.util.spec_from_file_location("trading_backtest_report",
                                               ROOT / "scripts" / "backtest_report.py")
assert _spec and _spec.loader
_report = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("trading_backtest_report", _report)
_spec.loader.exec_module(_report)
stats = _report.stats

CAPITAL = 100_000.0
COMMISSION_BPS = 5.0
SLIPPAGE_BPS = 2.0
WARMUP = 260          # bars of history before a window may trade
MAX_HISTORY = 400
CACHE = Path(os.environ.get("TRADING_BENCH_CACHE", Path.home() / ".cache/trading-ai/bench"))


@dataclass(frozen=True)
class Wheel:
    url: str
    sha256: str


WHEELS = {
    "bokeh": Wheel("https://files.pythonhosted.org/packages/d2/85/a2aa02de6c3027005c13da87fc71af"
                   "5103e861871121c86266456a332c37/bokeh_sampledata-2026.3-py3-none-any.whl",
                   "b50d0f4937735d3a8cfe622c268440a56119ef76800c053ecdf2aab04dd54914"),
    "arch": Wheel("https://files.pythonhosted.org/packages/8f/b5/bb4e8a02ea23f6ee5561685c82e2cd"
                  "3c4860dc2bb77de0585e6e33416ec0/arch-9.0.0-cp313-cp313-manylinux2014_x86_64."
                  "manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
                  "6695047576ba188ed1fe3b0fc130c7a40f6430d70119cdd7570c4d8745fc3c8f"),
    "pmdarima": Wheel("https://files.pythonhosted.org/packages/c7/e0/22c7259125343e5ccbd574092"
                      "116a3ccadbf58a84023ef32f4222a321d5b/pmdarima-2.1.1-cp313-cp313-manylinux"
                      "2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl",
                      "b4df5236a8be6e4995cc922573a8cee93f306c1576681b290bbfda3d4c9f6c50"),
}


@dataclass(frozen=True)
class Window:
    name: str
    start: str
    end: str
    symbols: tuple[str, ...]


WINDOWS = (
    Window("TUNE", "2001-03-13", "2008-12-31", ("AAPL", "MSFT", "IBM", "GOOG")),
    Window("HOLDOUT", "2009-01-01", "2013-02-28", ("AAPL", "MSFT", "IBM", "GOOG")),
    Window("HOLDOUT2", "2013-03-01", "2017-11-10", ("SPX", "COMP", "MSFT")),
)
KEYS = ("total_return", "cagr", "sharpe", "max_drawdown", "closed_trades", "win_rate",
        "profit_factor", "profit", "biggest_win", "biggest_loss")


# ── data ─────────────────────────────────────────────────────

def _wheel(name: str) -> zipfile.ZipFile:
    w = WHEELS[name]
    path = CACHE / w.url.rsplit("/", 1)[1]
    if not path.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(w.url, timeout=120) as resp:  # noqa: S310 (pinned https)
            blob = resp.read()
        if hashlib.sha256(blob).hexdigest() != w.sha256:
            raise RuntimeError(f"checksum mismatch for {path.name}")
        path.write_bytes(blob)
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != w.sha256:
        raise RuntimeError(f"checksum mismatch for cached {path} (delete it and re-run)")
    return zipfile.ZipFile(io.BytesIO(blob))


def _bars(df: pd.DataFrame, date_col: str, date_format: str | None = None) -> pd.DataFrame:
    df.columns = [c.strip().lower().replace(" ", "_") for c in df.columns]
    df.index = pd.DatetimeIndex(pd.to_datetime(df[date_col], format=date_format, utc=True),
                                name="timestamp")
    df = df.sort_index()
    if "adj_close" in df.columns:
        factor = df["adj_close"] / df["close"]
        for col in ("open", "high", "low", "close"):
            df[col] = df[col] * factor
        df["volume"] = df["volume"] / factor
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def load_prices() -> dict[str, dict[str, pd.DataFrame]]:
    """{source: {symbol: bars}}; 'MSFT' exists in two sources with different spans."""
    z = _wheel("bokeh")
    raw = pd.read_csv(io.BytesIO(gzip.decompress(z.read("bokeh_sampledata/_data/stocks.csv.gz"))))
    tech = {s: _bars(g.copy(), "date") for s, g in raw.groupby("Ticker")}
    a = _wheel("arch")
    idx = {sym: _bars(pd.read_csv(io.BytesIO(gzip.decompress(
               a.read(f"arch/data/{name}/{name}.csv.gz")))), "date", "%m/%d/%Y")
           for sym, name in (("SPX", "sp500"), ("COMP", "nasdaq"))}
    p = _wheel("pmdarima")
    with tarfile.open(fileobj=io.BytesIO(p.read("pmdarima/datasets/data/msft.tar.gz"))) as tf:
        member = tf.extractfile("msft.csv")
        assert member is not None
        msft = _bars(pd.read_csv(member), "date")
    return {"tech": tech, "later": {**idx, "MSFT": msft}}


def window_tape(prices: dict[str, dict[str, pd.DataFrame]], w: Window) -> dict[str, pd.DataFrame]:
    src = prices["tech"] if w.name in ("TUNE", "HOLDOUT") else prices["later"]
    return {s: src[s].loc[:w.end] for s in w.symbols}


# ── engine (mirrors trading_ai.main.run) ─────────────────────

def engine_factory(symbols: list[str]) -> Any:
    from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
    from trading_ai.engine.exits import ExitConfig, ExitManager
    from trading_ai.portfolio.overlay import PortfolioRiskOverlay
    from trading_ai.risk.limits import TradingLimits
    from trading_ai.strategies.registry import DEFAULT_CONFIG_PATH, default_registry
    from trading_ai.strategies.router import build_routers

    path = os.environ.get("TRADING_AI_STRATEGIES_FILE") or str(ROOT / DEFAULT_CONFIG_PATH)

    def factory(broker: Any, clock: Any) -> Any:
        reg = default_registry()
        gens = dict(build_routers(reg, reg.load(path), symbols, account_mode="paper"))
        return DecisionEngine(
            broker=broker, signal_generators=gens, risk_params=RiskParameters(),
            config=EngineConfig(paper_mode=True, trading_enabled=True, allow_short=True,
                                primary_timeframe=TimeFrame.D1),
            initial_capital=CAPITAL, limits=TradingLimits.from_env(),
            exits=ExitManager(ExitConfig.from_env()),
            portfolio_overlay=PortfolioRiskOverlay.from_env(), clock=clock)
    return factory


def run_window(w: Window) -> dict[str, Any]:
    logger.remove()
    logger.add(sys.stderr, level="ERROR")
    tape = window_tape(load_prices(), w)
    index = sorted(set().union(*(df.index for df in tape.values())))
    start = pd.Timestamp(w.start, tz="UTC")
    warm = max(WARMUP, sum(1 for t in index if t < start))
    runner = SimRunner(engine_factory(list(tape)), timeframe=TimeFrame.D1,
                       initial_capital=CAPITAL,
                       commission=CommissionModel(pct_fee=COMMISSION_BPS / 10_000),
                       slippage=FixedSlippage(bps=SLIPPAGE_BPS), fill_timing="next_open",
                       warmup_bars=warm, max_history=MAX_HISTORY)
    res = runner.run(tape)
    equity = res.equity.astype(float)
    equity.index = pd.DatetimeIndex(equity.index)
    s = stats(equity, round_trips(res.orders), len(res.orders), CAPITAL)
    closes = {sym: df.loc[equity.index[0]:equity.index[-1], "close"] for sym, df in tape.items()}
    hold = [float(c.iloc[-1] / c.iloc[0] - 1) for c in closes.values() if len(c) > 1]
    return {"window": w.name, "start": s["start"], "end": s["end"], "symbols": list(w.symbols),
            "orders": s["orders"], "errors": len(res.errors),
            "buy_hold_equal_weight": sum(hold) / len(hold) if hold else 0.0,
            **{k: s.get(k) for k in KEYS}}


# ── output ───────────────────────────────────────────────────

def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def table(cur: dict[str, Any], base: dict[str, Any] | None) -> str:
    """Markdown table for a PR body: baseline vs this run, per window."""
    rows = ["| window | run | Sharpe | CAGR | max DD | trades | profit factor |",
            "|---|---|---:|---:|---:|---:|---:|"]
    for name in (w.name for w in WINDOWS):
        for label, res in (("main", base), ("this", cur)):
            r = (res or {}).get("windows", {}).get(name)
            if not r or res is None:
                continue
            pf = r.get("profit_factor")
            rows.append(f"| {name} | {label} {res.get('git_sha', '')[:7]} | {r['sharpe']:.2f} | "
                        f"{r['cagr']:+.2%} | {r['max_drawdown']:.1%} | {r['closed_trades']} | "
                        f"{'n/a' if pf is None else f'{pf:.2f}'} |")
    return "\n".join(rows)


def verdict(cur: dict[str, Any], base: dict[str, Any]) -> str:
    """The swarm merge rule on HOLDOUT (plus HOLDOUT2 as a second opinion)."""
    out = []
    for name in ("HOLDOUT", "HOLDOUT2"):
        c, b = cur["windows"].get(name), base["windows"].get(name)
        if not c or not b:
            continue
        ok = c["sharpe"] >= b["sharpe"] and c["max_drawdown"] >= b["max_drawdown"]
        out.append(f"{name}: {'PASS' if ok else 'FAIL'} (Sharpe {b['sharpe']:.2f} → "
                   f"{c['sharpe']:.2f}, max DD {b['max_drawdown']:.1%} → {c['max_drawdown']:.1%})")
    return "\n".join(out)


@click.command()
@click.option("--out", "out_dir", type=click.Path(path_type=Path), default=None,
              help="Directory for <git-sha>.json (default /mnt/project-files/bench if it "
                   "exists, else ./bench-results)")
@click.option("--compare", "compare", type=click.Path(exists=True, path_type=Path),
              default=None, help="Baseline JSON to compare against (e.g. main's)")
@click.option("--windows", default=",".join(w.name for w in WINDOWS), show_default=True)
@click.option("--jobs", default=3, show_default=True, help="Windows run in parallel")
def main(out_dir: Path | None, compare: Path | None, windows: str, jobs: int) -> None:
    wanted = {x.strip().upper() for x in windows.split(",") if x.strip()}
    todo = [w for w in WINDOWS if w.name in wanted]
    if not todo:
        raise click.ClickException(f"no such window; pick from {[w.name for w in WINDOWS]}")
    load_prices()   # download + verify once before forking
    t0 = datetime.now(UTC)
    with ProcessPoolExecutor(max_workers=max(1, min(jobs, len(todo)))) as pool:
        results = list(pool.map(run_window, todo))

    sha = _git("rev-parse", "HEAD") or "unknown"
    dirty = bool(_git("status", "--porcelain", "--untracked-files=no"))
    doc = {
        "git_sha": sha, "dirty": dirty, "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "created": t0.isoformat(timespec="seconds"),
        "seconds": round((datetime.now(UTC) - t0).total_seconds()),
        "settings": {"capital": CAPITAL, "commission_bps": COMMISSION_BPS,
                     "slippage_bps": SLIPPAGE_BPS, "fills": "next_open", "warmup": WARMUP,
                     "max_history": MAX_HISTORY},
        "env": {k: v for k, v in sorted(os.environ.items())
                if k.startswith("TRADING_") and "KEY" not in k and "SECRET" not in k
                and "TOKEN" not in k and "PASSWORD" not in k},
        "windows": {r["window"]: r for r in results},
    }
    if out_dir is None:
        shared = Path("/mnt/project-files/bench")
        out_dir = shared if shared.parent.is_dir() else ROOT / "bench-results"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{sha}{'-dirty' if dirty else ''}.json"
    path.write_text(json.dumps(doc, indent=2, default=str))

    base = json.loads(compare.read_text()) if compare else None
    click.echo(table(doc, base))
    if base:
        click.echo("\n" + verdict(doc, base))
    if dirty:
        click.echo("\nnote: uncommitted changes; commit before quoting this run in a PR")
    click.echo(f"\nwrote {path}")


if __name__ == "__main__":
    main()
