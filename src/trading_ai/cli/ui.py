"""
trading_ai.cli.ui
==================
Shared Rich terminal-UI helpers: panels, tables, progress bars,
colour palette, and the ASCII banner.

Import once, use everywhere — no direct 'rich' imports scattered
across command files.
"""

from __future__ import annotations

import sys
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.rule import Rule
from rich.table import Table
from rich.theme import Theme

# Windows writes redirected output as cp1252, which cannot hold the banner or the
# tick marks: print "?" for those instead of crashing the command.
for _stream in (sys.stdout, sys.stderr):
    if (getattr(_stream, "encoding", None) or "utf-8").lower() != "utf-8":
        _reconfigure = getattr(_stream, "reconfigure", None)
        if _reconfigure is not None:
            _reconfigure(errors="replace")

# ── Palette ──────────────────────────────────────────────────
PALETTE = {
    "accent":  "#00d4ff",
    "green":   "#3fb950",
    "red":     "#f85149",
    "yellow":  "#d29922",
    "purple":  "#bc8cff",
    "orange":  "#ffa657",
    "muted":   "#8b949e",
    "text":    "#e6edf3",
    "surface": "#161b22",
    "border":  "#30363d",
}

_THEME = Theme({
    "accent":    PALETTE["accent"],
    "good":      PALETTE["green"],
    "bad":       PALETTE["red"],
    "warn":      PALETTE["yellow"],
    "purple":    PALETTE["purple"],
    "muted":     PALETTE["muted"],
    "highlight": f"bold {PALETTE['accent']}",
    "section":   f"bold {PALETTE['yellow']}",
    "tick":      PALETTE["green"],
    "cross":     PALETTE["red"],
})

console = Console(theme=_THEME, highlight=False)

# ── Banner ────────────────────────────────────────────────────
BANNER = r"""
  ████████╗██████╗  █████╗ ██████╗ ██╗███╗   ██╗ ██████╗     █████╗ ██╗
     ██╔══╝██╔══██╗██╔══██╗██╔══██╗██║████╗  ██║██╔════╝    ██╔══██╗██║
     ██║   ██████╔╝███████║██║  ██║██║██╔██╗ ██║██║  ███╗   ███████║██║
     ██║   ██╔══██╗██╔══██║██║  ██║██║██║╚██╗██║██║   ██║   ██╔══██║██║
     ██║   ██║  ██║██║  ██║██████╔╝██║██║ ╚████║╚██████╔╝   ██║  ██║██║
     ╚═╝   ╚═╝  ╚═╝╚═╝  ╚═╝╚═════╝ ╚═╝╚═╝  ╚═══╝ ╚═════╝    ╚═╝  ╚═╝╚═╝
"""


def print_banner(subtitle: str = "Professional Autonomous Trading Platform") -> None:
    console.print(BANNER, style="accent", highlight=False)
    console.print(f"  {subtitle}\n", style="muted")


def rule(title: str = "", style: str = "accent") -> None:
    console.print(Rule(title, style=style))


def section(title: str) -> None:
    console.print(f"\n[section]▸ {title}[/section]")


def success(msg: str) -> None:
    console.print(f"  [tick]✓[/tick] {msg}")


def warn(msg: str) -> None:
    console.print(f"  [warn]⚠[/warn]  {msg}")


def error(msg: str) -> None:
    console.print(f"  [bad]✗[/bad] {msg}")


def info(msg: str) -> None:
    console.print(f"  [muted]ℹ[/muted]  {msg}")


def tip(msg: str) -> None:
    console.print(Panel(f"[warn]💡 Tip[/warn]  {msg}", border_style="yellow", padding=(0, 1)))


# ── Progress ─────────────────────────────────────────────────

def make_progress() -> Progress:
    return Progress(
        SpinnerColumn("dots", style="accent"),
        TextColumn("[progress.description]{task.description}", style="text"),
        BarColumn(bar_width=30, style="accent", complete_style="green"),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=False,
    )


@contextmanager
def task(description: str, total: int = 100) -> Generator[tuple[Progress, TaskID], None, None]:
    """Context manager that shows a single progress bar."""
    progress = make_progress()
    with progress:
        tid = progress.add_task(description, total=total)
        yield progress, tid


# ── Tables ────────────────────────────────────────────────────

def metrics_table(metrics_dict: dict[str, Any], title: str = "Performance") -> Table:
    t = Table(
        title=title,
        box=box.ROUNDED,
        border_style=PALETTE["border"],
        header_style=f"bold {PALETTE['accent']}",
        title_style=f"bold {PALETTE['accent']}",
        show_lines=True,
    )
    t.add_column("Metric",  style="bold", min_width=20)
    t.add_column("Value",   justify="right", min_width=14)
    t.add_column("Quality", justify="center", min_width=10)

    def _quality(key: str, val: Any) -> str:
        if not isinstance(val, float):
            return "—"
        good = {
            "total_return": 0, "cagr": 0, "sharpe_ratio": 1.0,
            "sortino_ratio": 1.5, "profit_factor": 1.5, "win_rate": 0.5,
        }
        bad = {
            "max_drawdown": 0.1, "avg_drawdown": 0.05,
        }
        if key in good:
            return "[green]●[/green]" if val > good[key] else "[red]●[/red]"
        if key in bad:
            return "[green]●[/green]" if val < bad[key] else "[red]●[/red]"
        return "[muted]●[/muted]"

    def _fmt(key: str, val: Any) -> str:
        if val is None:
            return "[muted]—[/muted]"
        if isinstance(val, float):
            if "pct" in key or key in ("total_return", "cagr", "annual_return",
                                        "max_drawdown", "avg_drawdown", "volatility",
                                        "win_rate"):
                color = "green" if val >= 0 else "red"
                if "drawdown" in key:
                    color = "red" if val > 0.1 else "green"
                return f"[{color}]{val:+.2%}[/{color}]"
            if key in ("sharpe_ratio", "sortino_ratio", "calmar_ratio", "omega_ratio",
                       "profit_factor"):
                color = "green" if val >= 1.0 else "yellow" if val >= 0 else "red"
                return f"[{color}]{val:.3f}[/{color}]"
            if "pnl" in key or "win" in key or "loss" in key or "trade" in key.lower():
                color = "green" if val >= 0 else "red"
                return f"[{color}]${val:,.2f}[/{color}]"
            return f"{val:.3f}"
        if isinstance(val, int):
            return str(val)
        return str(val)

    DISPLAY_NAMES = {
        "total_return":   "Total Return",
        "cagr":           "CAGR",
        "annual_return":  "Annual Return",
        "volatility":     "Volatility (Ann.)",
        "max_drawdown":   "Max Drawdown",
        "avg_drawdown":   "Avg Drawdown",
        "sharpe_ratio":   "Sharpe Ratio",
        "sortino_ratio":  "Sortino Ratio",
        "calmar_ratio":   "Calmar Ratio",
        "omega_ratio":    "Omega Ratio",
        "total_trades":   "Total Trades",
        "win_rate":       "Win Rate",
        "profit_factor":  "Profit Factor",
        "avg_win":        "Avg Win",
        "avg_loss":       "Avg Loss",
        "expectancy":     "Expectancy / Trade",
        "best_trade":     "Best Trade",
        "worst_trade":    "Worst Trade",
        "avg_holding_bars": "Avg Hold (hrs)",
    }

    for key, val in metrics_dict.items():
        label = DISPLAY_NAMES.get(key, key.replace("_", " ").title())
        t.add_row(label, _fmt(key, val), _quality(key, val))

    return t


def positions_table(positions: list[dict]) -> Table:
    t = Table(box=box.SIMPLE_HEAD, border_style=PALETTE["border"],
              header_style=f"bold {PALETTE['accent']}")
    for col in ("Symbol", "Side", "Qty", "Avg Entry", "Last", "Unreal P&L", "P&L %"):
        t.add_column(col, justify="right" if col not in ("Symbol", "Side") else "left")
    for p in positions:
        pnl = p.get("unrealised_pnl", 0)
        color = "green" if isinstance(pnl, (int, float)) and pnl >= 0 else "red"
        t.add_row(
            p.get("symbol", ""),
            p.get("side", "").upper(),
            str(p.get("quantity", "")),
            str(p.get("avg_entry", "")),
            str(p.get("last_price", "")),
            f"[{color}]{pnl}[/{color}]",
            str(p.get("pnl_pct", "")),
        )
    return t


# ── ASCII equity curve ────────────────────────────────────────

def ascii_equity_curve(values: list[float], width: int = 60, height: int = 12) -> str:
    """Render a tiny equity curve in ASCII for the terminal."""
    if len(values) < 2:
        return "[muted]No equity data[/muted]"

    mn, mx = min(values), max(values)
    span   = mx - mn or 1
    norm   = [(v - mn) / span for v in values]

    # Downsample to width
    step = max(1, len(norm) // width)
    sampled = norm[::step][:width]

    lines = []
    for row in range(height - 1, -1, -1):
        threshold = row / (height - 1)
        line = ""
        for val in sampled:
            if val >= threshold:
                line += "█"
            elif val >= threshold - 1 / (height - 1):
                line += "▄"
            else:
                line += " "
        # Y-axis label
        price = mn + threshold * span
        lines.append(f"  [muted]${price:>9,.0f}[/muted] │[accent]{line}[/accent]")

    # X-axis
    lines.append(f"           └{'─' * width}")
    color = "green" if values[-1] >= values[0] else "red"
    pct   = (values[-1] / values[0] - 1) * 100
    lines.append(f"            [muted]Start[/muted]{' ' * (width - 18)}"
                 f"[{color}]{pct:+.1f}%[/{color}]  [muted]End[/muted]")

    return "\n".join(lines)
