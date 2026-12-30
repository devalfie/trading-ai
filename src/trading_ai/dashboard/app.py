"""
trading_ai.dashboard.app
========================
Private web dashboard: the desktop view of the same data as the phone app.

* Reads the trade-history database directly, so ``trading-ai dashboard`` works
  on its own; live engine state (pause, breaker, activity) comes from the
  in-process engine or from the phone API with the read token, when available.
* Nothing is shown before login (see ``dashboard.auth``).
* Read-only: no orders, no pause/kill, no money movement from here.
* Self-contained: no CDN stylesheets or fonts, so it works offline and leaks
  nothing to third parties.

Pages: Overview · Positions · Trades · Risk · Activity · Funding & audit.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from typing import Any

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from trading_ai.dashboard.auth import LOGOUT_PATH, DashboardAuth, DashboardSecret
from trading_ai.dashboard.data import DashboardData, since_days
from trading_ai.dashboard.live import ApiLive, EngineLive, LiveSource
from trading_ai.data.fx import PoundRate, Rate, pound_rate_from_env

REFRESH_MS = 10_000

C = {
    "bg": "#0b0f17", "panel": "#121826", "border": "#232c3d", "text": "#d6dde8",
    "muted": "#8592a6", "accent": "#3b82f6", "green": "#22c55e", "red": "#ef4444",
    "amber": "#f59e0b",
}

CSS = f"""
*{{box-sizing:border-box}}
body{{margin:0;background:{C['bg']};color:{C['text']};
font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}}
.wrap{{max-width:1400px;margin:0 auto;padding:16px 20px 40px}}
.top{{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin-bottom:14px}}
.brand{{font-weight:700;font-size:17px;margin-right:8px}}
.grow{{flex:1}}
.badge{{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;
border:1px solid {C['border']};color:{C['muted']}}}
.badge.ok{{color:{C['green']};border-color:#14532d}}
.badge.warn{{color:{C['amber']};border-color:#713f12}}
.badge.bad{{color:{C['red']};border-color:#7f1d1d}}
.muted{{color:{C['muted']}}} .pos{{color:{C['green']}}} .neg{{color:{C['red']}}}
.small{{font-size:12px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:12px 0}}
.kpi{{background:{C['panel']};border:1px solid {C['border']};border-radius:10px;padding:10px 12px}}
.kpi .l{{font-size:12px;color:{C['muted']}}} .kpi .v{{font-size:19px;font-weight:650;margin-top:2px}}
.panel{{background:{C['panel']};border:1px solid {C['border']};border-radius:10px;padding:12px;
margin-bottom:12px}}
.panel h3{{margin:0 0 8px;font-size:14px;font-weight:600}}
.grid2{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
@media(max-width:900px){{.grid2{{grid-template-columns:1fr}}}}
table.tbl{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}
.tbl th{{text-align:left;font-weight:600;color:{C['muted']};font-size:12px;padding:6px 8px;
border-bottom:1px solid {C['border']};white-space:nowrap}}
.tbl td{{padding:6px 8px;border-bottom:1px solid #1a2233;white-space:nowrap}}
.tbl td.num,.tbl th.num{{text-align:right}}
.tbl tr:hover td{{background:#161e2e}}
.scroll{{overflow-x:auto}}
.filters{{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:10px}}
.filters .Select-control,.dash-dropdown{{min-width:150px}}
.logout button{{background:none;border:1px solid {C['border']};color:{C['muted']};
border-radius:8px;padding:5px 10px;cursor:pointer}}
.logout button:hover{{color:{C['text']}}}
.empty{{color:{C['muted']};padding:18px 4px}}
.lvl-warning td:first-child{{border-left:3px solid {C['amber']}}}
.lvl-error td:first-child,.lvl-critical td:first-child{{border-left:3px solid {C['red']}}}
"""

INDEX = """<!DOCTYPE html>
<html lang="en"><head>{%metas%}<meta name="robots" content="noindex">
<title>{%title%}</title>{%favicon%}{%css%}<style>""" + CSS + """</style></head>
<body>{%app_entry%}<footer>{%config%}{%scripts%}{%renderer%}</footer></body></html>"""


# ── formatting ───────────────────────────────────────────────

def money(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v:+,.2f}" if signed else f"{v:,.2f}"


def pct(v: float | None, signed: bool = False, digits: int = 2) -> str:
    if v is None:
        return "—"
    return f"{v:+.{digits}%}" if signed else f"{v:.{digits}%}"


def num(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:,.{digits}f}"


def qty(v: float | None) -> str:
    return "—" if v is None else f"{v:g}"


def when(ts: datetime | None) -> str:
    if ts is None:
        return "—"
    ts = ts if ts.tzinfo else ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def tone(v: float | None) -> str:
    if v is None or v == 0:
        return ""
    return "pos" if v > 0 else "neg"


def side_label(side: str) -> str:
    return "long" if side == "buy" else "short"


# ── layout helpers ───────────────────────────────────────────

def _html() -> Any:
    from dash import html
    return html


def kpi(label: str, value: str, cls: str = "", note: str = "") -> Any:
    html = _html()
    return html.Div([html.Div(label, className="l"), html.Div(value, className=f"v {cls}"),
                     *([html.Div(note, className="muted small")] if note else [])],
                    className="kpi")


def in_pounds(v: float | None, rate: Rate | None, signed: bool = False) -> str:
    """"about £1,234.00", or nothing without a figure and a rate."""
    if v is None or rate is None:
        return ""
    pounds = rate.pounds(v)
    sign = "-" if pounds < 0 else "+" if signed else ""
    return f"about {sign}£{abs(pounds):,.2f}"


def table(columns: Sequence[tuple[str, bool]], rows: Iterable[Sequence[Any]],
          empty: str = "Nothing to show yet.", row_class: Callable[[int], str] | None = None) -> Any:
    """``columns`` = [(header, numeric)], ``rows`` = cells (str or (text, css class))."""
    html = _html()
    body = []
    for i, r in enumerate(rows):
        cells = []
        for (_, numeric), cell in zip(columns, r, strict=False):
            text, cls = cell if isinstance(cell, tuple) else (cell, "")
            cells.append(html.Td(text, className=f"{'num ' if numeric else ''}{cls}".strip()))
        body.append(html.Tr(cells, className=row_class(i) if row_class else None))
    if not body:
        return html.Div(empty, className="empty")
    head = html.Thead(html.Tr([html.Th(h, className="num" if n else None) for h, n in columns]))
    return html.Div(html.Table([head, html.Tbody(body)], className="tbl"), className="scroll")


def panel(title: str, *children: Any) -> Any:
    html = _html()
    return html.Div([html.H3(title), *children], className="panel")


def _fig_layout(fig: go.Figure, height: int) -> go.Figure:
    fig.update_layout(
        height=height, margin=dict(l=50, r=16, t=10, b=30),
        paper_bgcolor=C["panel"], plot_bgcolor=C["panel"],
        font=dict(color=C["text"], size=12), showlegend=False, hovermode="x unified")
    fig.update_xaxes(gridcolor=C["border"], zeroline=False)
    fig.update_yaxes(gridcolor=C["border"], zerolinecolor=C["border"])
    return fig


def equity_figure(curve: list[dict[str, Any]], drawdown: list[dict[str, Any]]) -> go.Figure:
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.72, 0.28],
                        vertical_spacing=0.04)
    xs = [p["t"] for p in curve]
    fig.add_trace(go.Scatter(x=xs, y=[p["equity"] for p in curve], name="Equity",
                             line=dict(color=C["accent"], width=2)), row=1, col=1)
    fig.add_trace(go.Scatter(x=[d["t"] for d in drawdown],
                             y=[d["drawdown"] * 100 for d in drawdown], name="Drawdown %",
                             line=dict(color=C["red"], width=1), fill="tozeroy",
                             fillcolor="rgba(239,68,68,0.15)"), row=2, col=1)
    fig.update_yaxes(ticksuffix="%", row=2, col=1)
    return _fig_layout(fig, 360)


def daily_figure(days: list[dict[str, Any]]) -> go.Figure:
    fig = go.Figure(go.Bar(
        x=[d["date"] for d in days], y=[d["pnl"] for d in days], name="P&L",
        marker_color=[C["green"] if d["pnl"] >= 0 else C["red"] for d in days],
        customdata=[[pct(d["pnl_pct"], True), d["trades"]] for d in days],
        hovertemplate="%{x}<br>%{y:+,.2f} (%{customdata[0]})<br>%{customdata[1]} trades"
                      "<extra></extra>"))
    return _fig_layout(fig, 240)


# ── page renderers (pure: data in, components out) ───────────

def render_overview(o: dict[str, Any], rate: Rate | None = None) -> Any:
    from dash import dcc
    html = _html()
    s = o["summary"]
    latest = o["latest"] or {}
    if latest.get("currency", "USD") != "USD":
        rate = None
    kpis = html.Div([
        kpi("Equity", money(latest.get("equity")),
            note=in_pounds(latest.get("equity"), rate)),
        kpi("Cash", money(latest.get("cash")), note=in_pounds(latest.get("cash"), rate)),
        kpi("P&L (range)", money(s["total_pnl"], True), tone(s["total_pnl"]),
            note=in_pounds(s["total_pnl"], rate, True)),
        kpi("Return", pct(s["total_return"], True), tone(s["total_return"])),
        kpi("Max drawdown", pct(-s["max_drawdown"] if s["max_drawdown"] else 0.0)),
        kpi("Sharpe", num(s["sharpe"])),
        kpi("Win rate", pct(s["win_rate"], digits=0) if s["trades"] else "—"),
        kpi("Profit factor", num(s["profit_factor"])),
        kpi("Trades", str(s["trades"])),
        kpi("Net deposits", money(s["net_deposits"], True)),
        kpi("Interest earned", money(s["interest"], True)),
        *([kpi("Fund mix, realised", money(s["sleeve_realised_pnl"], True))]
          if s["sleeve_trades"] else []),
    ], className="kpis")
    if rate is not None:
        kpis = html.Div([kpis, html.Div(
            f"Pounds are approximate, at £1 = ${rate.dollars_per_pound:.4f} on "
            f"{rate.day:%d %b %Y}.", className="muted small")])
    if not o["curve"]:
        return html.Div([kpis, panel("Equity", html.Div(
            "No balance history for this account in this range yet. It appears once the "
            "engine has run with the database enabled.", className="empty"))])
    days = list(reversed(o["daily"][-15:]))
    return html.Div([
        kpis,
        panel("Equity and drawdown", dcc.Graph(figure=equity_figure(o["curve"], o["drawdown"]),
                                               config={"displayModeBar": False})),
        html.Div([
            panel("Daily P&L", dcc.Graph(figure=daily_figure(o["daily"]),
                                         config={"displayModeBar": False})),
            panel("Recent days", table(
                [("Day", False), ("P&L", True), ("%", True), ("Flows", True), ("Trades", True)],
                [[d["date"], (money(d["pnl"], True), tone(d["pnl"])),
                  (pct(d["pnl_pct"], True), tone(d["pnl"])),
                  money(d["net_flows"], True) if d["net_flows"] else "",
                  str(d["trades"])] for d in days])),
        ], className="grid2"),
        panel("Statistics", table(
            [("Metric", False), ("Value", True)],
            [["Start equity", money(s["start_equity"])], ["End equity", money(s["end_equity"])],
             ["Realised P&L", (money(s["realised_pnl"], True), tone(s["realised_pnl"]))],
             ["Average win", money(s["avg_win"])], ["Average loss", money(s["avg_loss"])],
             ["Expectancy / trade", money(s["expectancy"], True)],
             ["Best trade", money(s["best_trade"], True)],
             ["Worst trade", money(s["worst_trade"], True)],
             ["Sortino", num(s["sortino"])], ["Days", str(s["days"])]])),
    ])


def render_positions(p: dict[str, Any]) -> Any:
    html = _html()
    note = ("Live from the engine." if p["source"] == "live" else
            "Last saved snapshot from the database (engine not reachable).")
    rows = []
    for x in p["items"]:
        rows.append([
            x["symbol"], side_label(x["side"]), qty(x["quantity"]),
            num(x["avg_entry_price"]), num(x["last_price"]), money(x["market_value"]),
            (money(x["unrealised_pnl"], True), tone(x["unrealised_pnl"])),
            (pct(x.get("unrealised_pnl_pct"), True), tone(x["unrealised_pnl"])),
            (num(x["stop_loss"]), "neg" if x["stop_loss"] else ""),
            (num(x["take_profit"]), "pos" if x["take_profit"] else ""),
        ])
    return panel("Open positions", html.Div(note, className="muted small"), table(
        [("Symbol", False), ("Side", False), ("Qty", True), ("Avg entry", True),
         ("Last", True), ("Value", True), ("Unrealised", True), ("%", True),
         ("Stop", True), ("Target", True)], rows, empty="No open positions."))


def render_trades(trades: list[dict[str, Any]]) -> Any:
    html = _html()
    total = sum(t["net_pnl"] for t in trades)
    wins = sum(1 for t in trades if t["net_pnl"] > 0)
    summary = html.Div(
        f"{len(trades)} trades · net {money(total, True)} · "
        f"win rate {pct(wins / len(trades), digits=0) if trades else '—'}",
        className="muted small")
    rows = [[when(t["exit_time"]), t["symbol"], side_label(t["side"]), qty(t["quantity"]),
             num(t["entry_price"]), num(t["exit_price"]), when(t["entry_time"]),
             money(t["commission"]),
             (money(t["net_pnl"], True), tone(t["net_pnl"]))] for t in trades]
    return html.Div([summary, table(
        [("Closed", False), ("Symbol", False), ("Side", False), ("Qty", True),
         ("Entry", True), ("Exit", True), ("Opened", False), ("Fees", True), ("Net P&L", True)],
        rows, empty="No trades match these filters.")])


def render_risk(r: dict[str, Any], status: dict[str, Any] | None) -> Any:
    html = _html()
    parts = []
    br = r.get("circuit_breaker")
    if br:
        state = ("TRIPPED", "bad") if br.get("tripped") else ("armed", "ok")
        parts.append(panel("Circuit breaker", html.Div([
            html.Span(state[0], className=f"badge {state[1]}"),
            html.Span(f"  {br.get('reason') or ''}", className="muted")]), table(
            [("", False), ("", True)],
            [["Daily loss", pct(br.get("daily_loss_pct"))],
             ["Drawdown from peak", pct(br.get("drawdown_pct"))],
             ["Day start equity", money(br.get("day_start_equity"))],
             ["Peak equity", money(br.get("peak_equity"))],
             ["Tripped at", when(br.get("tripped_at"))]])))
    else:
        parts.append(panel("Circuit breaker", html.Div(
            "Live breaker state needs the running engine (start with --with-dashboard, or set "
            "TRADING_API_TOKEN so the dashboard can read the phone API).", className="empty")))
    if status:
        issues = status.get("reconciliation_issues") or []
        parts.append(panel("Engine", table([("", False), ("", False)], [
            ["Mode", status.get("mode") or "—"],
            ["Paused", (f"yes — {status.get('pause_reason') or ''}", "neg")
             if status.get("paused") else ("no", "pos")],
            ["Risk halt", ("yes", "neg") if status.get("risk_halted") else ("no", "pos")],
            ["Reconciliation", "ok" if status.get("reconciliation_ok") is not False
             else ("; ".join(issues) or "mismatch", "neg")],
            ["Symbols", ", ".join(status.get("symbols") or []) or "—"]])))
    usage = []
    if r.get("orders_today") is not None:
        usage = [["Orders last minute", str(r["orders_last_minute"])],
                 ["Orders today", str(r["orders_today"])],
                 ["Gross exposure", pct(r.get("gross_exposure"))]]
    limits = [[k.replace("_", " "), _limit_value(k, v)] for k, v in (r.get("limits") or {}).items()]
    note = "" if r["source"] == "live" else " (configured in this environment)"
    parts.append(html.Div([
        panel("Limits" + note, table([("Limit", False), ("Value", True)], usage + limits)),
        panel("Recent rejections", table(
            [("When", False), ("Symbol", False), ("Side", False), ("Qty", True),
             ("Check", False), ("Reason", False)],
            [[when(x.get("at")), x.get("symbol", ""), x.get("side", ""), qty(x.get("quantity")),
              x.get("check", ""), x.get("reason", "")] for x in r.get("recent_rejections", [])],
            empty="No orders blocked recently." if r["source"] == "live"
            else "Needs the running engine.")),
    ], className="grid2"))
    return html.Div(parts)


def _limit_value(key: str, v: Any) -> str:
    if v is None:
        return "off"
    if isinstance(v, list):
        return ", ".join(v)
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float) and ("pct" in key or "exposure" in key) and v <= 5:
        return pct(v)
    if isinstance(v, float):
        return money(v)
    return str(v)


def render_activity(a: dict[str, Any]) -> Any:
    html = _html()
    items = a["items"]
    note = ("Live engine activity." if a["source"] == "live" else
            "Engine not reachable: showing recent orders from the database.")
    rows = [[when(x["at"]), x.get("kind", ""), x.get("symbol") or "", x.get("message", "")]
            for x in items]
    return panel("Activity", html.Div(note, className="muted small"), table(
        [("When", False), ("Kind", False), ("Symbol", False), ("Message", False)], rows,
        empty="No activity yet.",
        row_class=lambda i: f"lvl-{items[i].get('level', 'info')}"))


def render_funding(f: dict[str, Any] | None, audit: list[dict[str, Any]]) -> Any:
    html = _html()
    parts = []
    if f is None:
        parts.append(panel("Funding", html.Div(
            "Funding has not been set up on this database.", className="empty")))
    else:
        parts.append(html.Div([
            kpi("Net deposited", money(f["net_deposited"])),
            kpi("Pending deposits", money(f["pending_deposits"])),
            kpi("Pending withdrawals", money(f["pending_withdrawals"])),
        ], className="kpis"))
        parts.append(panel("Transfers (read-only — move money from the phone app)", table(
            [("Created", False), ("Direction", False), ("Amount", True), ("Status", False),
             ("Provider", False), ("Updated", False), ("Note", False)],
            [[when(t["created_at"]), t["direction"],
              (money(t["amount"] if t["direction"] == "deposit" else -t["amount"], True),
               "pos" if t["direction"] == "deposit" else "neg"),
              t["status"], t["provider"], when(t["updated_at"]), t["failure_reason"] or ""]
             for t in f["transfers"]], empty="No transfers yet.")))
    parts.append(panel("Audit log", table(
        [("When", False), ("Actor", False), ("Action", False), ("Target", False),
         ("Result", False)],
        [[when(e["at"]), e["actor"], e["action"], e.get("target") or "",
          (e["result"], "" if e["result"] == "ok" else "neg")] for e in audit],
        empty="No audited actions yet.")))
    return html.Div(parts)


def header_badges(live: dict[str, Any], status: dict[str, Any] | None) -> list[Any]:
    html = _html()
    out = []
    if live["available"]:
        out.append(html.Span(live["source"], className="badge ok"))
    elif live["error"]:
        out.append(html.Span(f"{live['source']}: {live['error']}", className="badge warn"))
    else:
        out.append(html.Span(live["source"], className="badge"))
    if status:
        out.append(html.Span(status.get("mode", "?").upper(),
                             className=f"badge {'bad' if status.get('mode') == 'live' else ''}"))
        if status.get("paused"):
            out.append(html.Span("PAUSED", className="badge warn"))
        if status.get("risk_halted"):
            out.append(html.Span("RISK HALT", className="badge bad"))
        if status.get("reconciliation_ok") is False:
            out.append(html.Span("RECONCILIATION", className="badge bad"))
    return out


# ── app factory ──────────────────────────────────────────────

TABS = [("overview", "Overview"), ("positions", "Positions"), ("trades", "Trades"),
        ("risk", "Risk"), ("activity", "Activity"), ("funding", "Funding & audit")]
TAB_STYLE = {"background": C["bg"], "color": C["muted"], "border": "none",
             "padding": "10px 16px"}
TAB_SELECTED = {**TAB_STYLE, "color": C["text"], "fontWeight": "600",
                "borderBottom": f"2px solid {C['accent']}"}
RANGES = [("1d", "1D"), ("1w", "1W"), ("1m", "1M"), ("3m", "3M"), ("1y", "1Y"), ("all", "All")]


def create_dashboard(
    engine: Any | None = None,
    broker: Any | None = None,
    host: str = "127.0.0.1",
    port: int = 8050,
    debug: bool = False,
    title: str = "Trading AI",
    *,
    data: DashboardData | None = None,
    auth: DashboardAuth | None = None,
    db_url: str | None = None,
    book: str | None = None,
    pounds: PoundRate | None = None,
) -> Any:
    """
    Build the Dash app (login-gated). ``engine``/``broker`` give live state when
    run inside ``trading-ai run``; otherwise the phone API is used if
    ``TRADING_API_TOKEN`` is set, and the database alone if not.
    """
    import dash
    from dash import Input, Output, dcc, html
    from dash.exceptions import PreventUpdate
    from flask import has_request_context

    if data is None:
        live: LiveSource | None = (EngineLive(engine, broker) if engine is not None
                                   else ApiLive.from_env())
        data = DashboardData.from_env(db_url, live=live, book=book)
        pounds = pounds or pound_rate_from_env()
    if auth is None:
        auth = DashboardAuth(DashboardSecret.from_env())

    app = dash.Dash(__name__, title=title, update_title=None,
                    suppress_callback_exceptions=True, serve_locally=True)
    app.index_string = INDEX
    auth.install(app.server)

    def serve_layout() -> Any:
        csrf = auth.csrf_token() if has_request_context() else ""
        books = data.books()
        default = data.default_book()
        return html.Div([
            dcc.Interval(id="tick", interval=REFRESH_MS),
            html.Div([
                html.Span("Trading AI", className="brand"),
                html.Span(id="badges"),
                html.Div(className="grow"),
                dcc.Dropdown(id="book", options=[{"label": b, "value": b} for b in books],
                             value=default, clearable=False, placeholder="No account yet",
                             style={"minWidth": "220px", "color": "#111"}),
                html.Span(id="updated", className="muted small"),
                html.Form([dcc.Input(type="hidden", name="csrf", value=csrf),
                           html.Button("Sign out", type="submit")],
                          method="POST", action=LOGOUT_PATH, className="logout"),
            ], className="top"),
            dcc.Tabs(id="tab", value="overview", children=[
                dcc.Tab(label=label, value=key, style=TAB_STYLE, selected_style=TAB_SELECTED)
                for key, label in TABS], style={"borderBottom": f"1px solid {C['border']}"}),
            html.Div([
                html.Div([dcc.RadioItems(id="range", options=[
                    {"label": label, "value": key} for key, label in RANGES],
                    value="1m", inline=True, inputStyle={"marginRight": "4px"},
                    labelStyle={"marginRight": "14px", "color": C["text"]})], id="range-box",
                    className="filters", style={"marginTop": "12px"}),
                html.Div([
                    dcc.Dropdown(id="f-symbol", placeholder="All symbols",
                                 style={"minWidth": "160px", "color": "#111"}),
                    dcc.Dropdown(id="f-side", value="all", clearable=False,
                                 options=[{"label": f"Side: {s}", "value": s}
                                          for s in ("all", "long", "short")],
                                 style={"minWidth": "140px", "color": "#111"}),
                    dcc.Dropdown(id="f-outcome", value="all", clearable=False,
                                 options=[{"label": f"Outcome: {s}", "value": s}
                                          for s in ("all", "win", "loss")],
                                 style={"minWidth": "160px", "color": "#111"}),
                    dcc.Dropdown(id="f-days", value=0, clearable=False,
                                 options=[{"label": "All time", "value": 0},
                                          {"label": "Last 7 days", "value": 7},
                                          {"label": "Last 30 days", "value": 30},
                                          {"label": "Last 90 days", "value": 90}],
                                 style={"minWidth": "150px", "color": "#111"}),
                ], id="trade-filters", className="filters", style={"marginTop": "12px"}),
            ]),
            dcc.Loading(html.Div(id="page", style={"marginTop": "12px"}), type="dot",
                        delay_show=600),
        ], className="wrap")

    app.layout = serve_layout

    @app.callback(Output("range-box", "style"), Output("trade-filters", "style"),
                  Input("tab", "value"))
    def _toggle_filters(tab: str) -> tuple[dict[str, str], dict[str, str]]:
        show, hide = {"marginTop": "12px"}, {"display": "none"}
        return (show if tab == "overview" else hide, show if tab == "trades" else hide)

    @app.callback(Output("f-symbol", "options"), Input("book", "value"))
    def _symbols(book_: str | None) -> list[dict[str, str]]:
        return [{"label": s, "value": s} for s in data.trade_symbols(book_)]

    @app.callback(Output("page", "children"), Output("badges", "children"),
                  Output("updated", "children"),
                  Input("tab", "value"), Input("book", "value"), Input("range", "value"),
                  Input("f-symbol", "value"), Input("f-side", "value"),
                  Input("f-outcome", "value"), Input("f-days", "value"),
                  Input("tick", "n_intervals"))
    def _render(tab: str, book_: str | None, range_key: str, symbol: str | None, side: str,
                outcome: str, days: int, _n: int | None) -> tuple[Any, Any, str]:
        if tab is None:
            raise PreventUpdate
        status = data.status()
        page = render_page(data, tab, book_, range_key or "1m", symbol, side or "all",
                           outcome or "all", days or 0, status, pounds)
        badges = header_badges(data.live_state(), status)
        return page, badges, datetime.now(UTC).strftime("updated %H:%M:%S UTC")

    return app


def render_page(data: DashboardData, tab: str, book: str | None, range_key: str = "1m",
                symbol: str | None = None, side: str = "all", outcome: str = "all",
                days: int = 0, status: dict[str, Any] | None = None,
                pounds: PoundRate | None = None) -> Any:
    """One page's components; errors become a message instead of a broken page."""
    html = _html()
    try:
        if tab == "overview":
            return render_overview(data.overview(book, range_key),
                                   pounds.current() if pounds else None)
        if tab == "positions":
            return render_positions(data.positions(book))
        if tab == "trades":
            return render_trades(data.trades(book, symbol=symbol, side=side, outcome=outcome,
                                             since=since_days(days)))
        if tab == "risk":
            return render_risk(data.risk(), status)
        if tab == "activity":
            return render_activity(data.activity(book))
        if tab == "funding":
            return render_funding(data.funding(), data.audit())
    except Exception as exc:  # noqa: BLE001
        from loguru import logger
        logger.exception(f"dashboard: rendering {tab} failed")
        return panel("Something went wrong",
                     html.Div(f"Could not load this page: {type(exc).__name__}. "
                              "Check the dashboard logs.", className="empty"))
    return html.Div("Unknown page.", className="empty")


def run_dashboard(
    engine: Any | None = None,
    broker: Any | None = None,
    host: str = "127.0.0.1",
    port: int = 8050,
    debug: bool = False,
    *,
    db_url: str | None = None,
    book: str | None = None,
) -> None:
    """Create and run the dashboard (blocking). Refuses any non-loopback host."""
    from trading_ai.core.safety import check_dashboard_bind
    check_dashboard_bind(host)
    app = create_dashboard(engine=engine, broker=broker, host=host, port=port, debug=debug,
                           db_url=db_url, book=book)
    print(f"\n🌐 Dashboard running at http://{host}:{port}  (login required)\n", file=sys.stderr)
    app.run(host=host, port=port, debug=debug)
