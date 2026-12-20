"""
trading_ai.dashboard.app
==========================
Professional Plotly Dash dashboard for real-time portfolio monitoring.

Panels
------
  1. Header bar  — equity, daily PnL, risk score, regime badge
  2. Equity curve — live chart with drawdown overlay
  3. Open positions table with unrealised PnL
  4. Portfolio allocation donut
  5. Recent signals with confidence bars
  6. Trade history with filtering
  7. AI confidence gauge
  8. Risk monitor gauges (daily loss %, drawdown %)

Auto-refreshes every 5 seconds in live mode.
"""

from __future__ import annotations

import os
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots


# ══════════════════════════════════════════════════════════════
#  Colour palette
# ══════════════════════════════════════════════════════════════

COLORS = {
    "bg":        "#0a0e1a",
    "surface":   "#0d1117",
    "surface2":  "#161b22",
    "border":    "#30363d",
    "text":      "#c9d1d9",
    "muted":     "#8b949e",
    "accent":    "#00d4ff",
    "green":     "#3fb950",
    "red":       "#f85149",
    "yellow":    "#d29922",
    "purple":    "#bc8cff",
    "orange":    "#ffa657",
}

_DARK_TEMPLATE = dict(
    layout=go.Layout(
        paper_bgcolor=COLORS["bg"],
        plot_bgcolor =COLORS["surface"],
        font         =dict(color=COLORS["text"], family="'Segoe UI', sans-serif"),
        xaxis        =dict(gridcolor=COLORS["border"], zerolinecolor=COLORS["border"]),
        yaxis        =dict(gridcolor=COLORS["border"], zerolinecolor=COLORS["border"]),
        margin       =dict(l=40, r=20, t=40, b=40),
    )
)


# ══════════════════════════════════════════════════════════════
#  Dashboard factory
# ══════════════════════════════════════════════════════════════

def create_dashboard(
    engine:     Any | None = None,
    broker:     Any | None = None,
    host:       str   = "127.0.0.1",
    port:       int   = 8050,
    debug:      bool  = False,
    title:      str   = "Trading AI — Live Monitor",
) -> Any:
    """
    Build and return a Dash app instance.

    Parameters
    ----------
    engine  : DecisionEngine (optional — for live data)
    broker  : AbstractBroker (optional — for account/position data)
    host    : Dashboard host
    port    : Dashboard port
    debug   : Enable Dash debug mode

    Returns
    -------
    dash.Dash application (call .run() to start)
    """
    try:
        import dash
        from dash import dcc, html, dash_table
        from dash.dependencies import Input, Output, State
        import dash_bootstrap_components as dbc
    except ImportError as exc:
        raise ImportError(
            "Dash required: pip install dash dash-bootstrap-components"
        ) from exc

    app = dash.Dash(
        __name__,
        external_stylesheets=[dbc.themes.DARKLY],
        title=title,
        suppress_callback_exceptions=True,
        update_title=None,
    )

    # ── Shared state store ────────────────────────────────────
    # In production this would be backed by Redis; here we use in-memory
    _state: dict[str, Any] = {
        "equity_history": [],
        "trades":         [],
        "signals":        [],
        "last_update":    "—",
    }

    # ── Layout helpers ────────────────────────────────────────

    def _stat_card(label: str, value: str, color: str = COLORS["accent"],
                   card_id: str | None = None) -> Any:
        return dbc.Card([
            dbc.CardBody([
                html.P(label, className="text-muted mb-0", style={"fontSize": "0.75rem"}),
                html.H4(value, id=card_id or label.lower().replace(" ", "-"),
                        style={"color": color, "fontWeight": "700", "margin": "4px 0 0"}),
            ])
        ], style={"background": COLORS["surface2"], "border": f"1px solid {COLORS['border']}",
                  "borderRadius": "8px"})

    def _section(title: str, children: list) -> Any:
        return dbc.Card([
            dbc.CardHeader(title, style={
                "background": COLORS["surface2"],
                "color": COLORS["accent"],
                "fontWeight": "600",
                "borderBottom": f"1px solid {COLORS['border']}",
            }),
            dbc.CardBody(children, style={"padding": "12px"}),
        ], style={"background": COLORS["surface"], "border": f"1px solid {COLORS['border']}",
                  "borderRadius": "8px", "marginBottom": "16px"})

    # ── Layout ────────────────────────────────────────────────

    app.layout = dbc.Container([
        dcc.Interval(id="refresh-interval", interval=5_000, n_intervals=0),
        dcc.Store(id="portfolio-store"),

        # Header
        dbc.Row([
            dbc.Col(html.H2("🤖 Trading AI", style={"color": COLORS["accent"],
                    "fontWeight": "800", "margin": 0}), width="auto"),
            dbc.Col(html.Span(id="mode-badge",
                    children="● PAPER MODE",
                    style={"color": COLORS["yellow"], "fontWeight": "600",
                           "alignSelf": "center", "paddingLeft": "12px"}), width="auto"),
            dbc.Col(html.Small(id="last-update", children="",
                    style={"color": COLORS["muted"], "alignSelf": "center"}),
                    className="ms-auto", width="auto"),
        ], align="center", className="mb-3",
           style={"background": COLORS["surface2"], "padding": "16px 20px",
                  "borderRadius": "10px", "marginBottom": "16px",
                  "border": f"1px solid {COLORS['border']}"}),

        # KPI cards row
        dbc.Row([
            dbc.Col(_stat_card("Portfolio Equity", "$100,000", COLORS["accent"], "equity-value"), width=2),
            dbc.Col(_stat_card("Daily P&L",        "$0.00",    COLORS["green"],  "daily-pnl"),   width=2),
            dbc.Col(_stat_card("Total Return",     "+0.00%",   COLORS["green"],  "total-return"),width=2),
            dbc.Col(_stat_card("Open Positions",   "0",        COLORS["text"],   "open-pos"),     width=2),
            dbc.Col(_stat_card("Risk Score",       "Low",      COLORS["green"],  "risk-score"),   width=2),
            dbc.Col(_stat_card("Market Regime",    "Unknown",  COLORS["purple"], "regime-badge"), width=2),
        ], className="mb-3"),

        # Main row: charts
        dbc.Row([
            # Left: equity curve
            dbc.Col([
                _section("📈 Equity Curve & Drawdown", [
                    dcc.Graph(id="equity-chart", style={"height": "320px"},
                              config={"displayModeBar": False}),
                ])
            ], width=8),

            # Right: allocation donut + AI gauge
            dbc.Col([
                _section("🍩 Allocation", [
                    dcc.Graph(id="allocation-chart", style={"height": "150px"},
                              config={"displayModeBar": False}),
                ]),
                _section("🎯 AI Confidence", [
                    dcc.Graph(id="confidence-gauge", style={"height": "140px"},
                              config={"displayModeBar": False}),
                ]),
            ], width=4),
        ], className="mb-3"),

        # Positions + Risk
        dbc.Row([
            dbc.Col([
                _section("📋 Open Positions", [
                    dash_table.DataTable(
                        id="positions-table",
                        columns=[
                            {"name": "Symbol",    "id": "symbol"},
                            {"name": "Side",      "id": "side"},
                            {"name": "Qty",       "id": "quantity"},
                            {"name": "Avg Entry", "id": "avg_entry"},
                            {"name": "Last",      "id": "last_price"},
                            {"name": "Unreal PnL","id": "unrealised_pnl"},
                            {"name": "PnL %",     "id": "pnl_pct"},
                        ],
                        data=[],
                        style_table={"overflowX": "auto"},
                        style_header={"backgroundColor": COLORS["surface2"],
                                      "color": COLORS["accent"], "fontWeight": "600",
                                      "border": f"1px solid {COLORS['border']}"},
                        style_cell={"backgroundColor": COLORS["surface"],
                                    "color": COLORS["text"], "border": f"1px solid {COLORS['border']}",
                                    "textAlign": "center", "padding": "8px"},
                        style_data_conditional=[
                            {"if": {"filter_query": "{side} = 'buy'"},
                             "color": COLORS["green"]},
                            {"if": {"filter_query": "{side} = 'sell'"},
                             "color": COLORS["red"]},
                        ],
                        page_size=10,
                    )
                ])
            ], width=8),

            dbc.Col([
                _section("⚠️ Risk Monitor", [
                    dcc.Graph(id="risk-gauges", style={"height": "180px"},
                              config={"displayModeBar": False}),
                ])
            ], width=4),
        ], className="mb-3"),

        # Signals + Trade history
        dbc.Row([
            dbc.Col([
                _section("📡 Recent Signals", [
                    html.Div(id="signals-list",
                             style={"maxHeight": "220px", "overflowY": "auto"})
                ])
            ], width=5),
            dbc.Col([
                _section("📓 Trade History", [
                    dash_table.DataTable(
                        id="trades-table",
                        columns=[
                            {"name": "Symbol", "id": "symbol"},
                            {"name": "Side",   "id": "side"},
                            {"name": "Entry",  "id": "entry_price"},
                            {"name": "Exit",   "id": "exit_price"},
                            {"name": "PnL $",  "id": "pnl"},
                            {"name": "PnL %",  "id": "pnl_pct"},
                            {"name": "Reason", "id": "reason"},
                        ],
                        data=[],
                        style_table={"overflowX": "auto"},
                        style_header={"backgroundColor": COLORS["surface2"],
                                      "color": COLORS["accent"], "fontWeight": "600",
                                      "border": f"1px solid {COLORS['border']}"},
                        style_cell={"backgroundColor": COLORS["surface"],
                                    "color": COLORS["text"], "border": f"1px solid {COLORS['border']}",
                                    "padding": "6px", "fontSize": "0.82rem"},
                        style_data_conditional=[
                            {"if": {"filter_query": "{pnl} > 0"},
                             "color": COLORS["green"]},
                            {"if": {"filter_query": "{pnl} < 0"},
                             "color": COLORS["red"]},
                        ],
                        page_size=8,
                        sort_action="native",
                        filter_action="native",
                    )
                ])
            ], width=7),
        ]),

    ], fluid=True,
       style={"background": COLORS["bg"], "minHeight": "100vh",
              "padding": "20px", "fontFamily": "'Segoe UI', sans-serif"})

    # ══════════════════════════════════════════════════════════
    #  Callbacks
    # ══════════════════════════════════════════════════════════

    @app.callback(
        [Output("equity-chart", "figure"),
         Output("allocation-chart", "figure"),
         Output("confidence-gauge", "figure"),
         Output("risk-gauges", "figure"),
         Output("positions-table", "data"),
         Output("trades-table", "data"),
         Output("signals-list", "children"),
         Output("equity-value", "children"),
         Output("daily-pnl", "children"),
         Output("total-return", "children"),
         Output("open-pos", "children"),
         Output("risk-score", "children"),
         Output("regime-badge", "children"),
         Output("last-update", "children")],
        Input("refresh-interval", "n_intervals"),
    )
    def update_dashboard(n: int) -> tuple:
        import datetime as dt

        # ── Pull live data ────────────────────────────────────
        equity      = 100_000.0
        daily_pnl   = 0.0
        positions   = []
        trades_data = []
        signals_html = []
        regime_str  = "Unknown"
        confidence  = 0.0
        initial_cap = 100_000.0
        equity_hist: list[float] = [100_000.0]
        equity_times: list = [dt.datetime.utcnow()]

        if broker is not None:
            try:
                acct     = broker.get_account()
                equity   = acct.equity
                pos_list = broker.get_positions()
                positions = [
                    {
                        "symbol":         p.symbol,
                        "side":           p.side.value,
                        "quantity":       f"{p.quantity:.4f}",
                        "avg_entry":      f"{p.avg_entry_price:.4f}",
                        "last_price":     f"{(p.last_price or 0):.4f}",
                        "unrealised_pnl": f"${p.unrealised_pnl:+,.2f}",
                        "pnl_pct":        f"{p.unrealised_pnl_pct:+.2%}",
                    }
                    for p in pos_list
                ]

                ec_series = getattr(broker, "equity_curve", None)
                if ec_series is not None and hasattr(ec_series, "__call__"):
                    ec = ec_series()
                    if not ec.empty:
                        equity_hist  = ec.values.tolist()
                        equity_times = ec.index.tolist()

                fills = getattr(broker, "fills", [])
                trades_data = [
                    {
                        "symbol":      f.symbol,
                        "side":        f.side.value,
                        "entry_price": f"{f.price:.4f}",
                        "exit_price":  "—",
                        "pnl":         f"{f.net_value:+.2f}",
                        "pnl_pct":     "—",
                        "reason":      "fill",
                    }
                    for f in fills[-20:]
                ]
            except Exception:
                pass

        if engine is not None:
            try:
                status   = engine.status()
                daily_pnl = status.get("daily_pnl", 0.0)
                risk_halted = status.get("risk_halted", False)

                gen_items = getattr(engine, "_generators", {})
                for sym, gen in gen_items.items():
                    hist = getattr(gen, "signal_history", [])
                    for sig in hist[-5:]:
                        color = COLORS["green"] if sig.direction.value == "long" else COLORS["red"]
                        conf_bar = int(sig.confidence * 20)
                        signals_html.append(
                            html.Div([
                                html.Span(f"{'↑' if sig.direction.value=='long' else '↓'} {sig.symbol}",
                                          style={"color": color, "fontWeight": "700"}),
                                html.Span(f" {sig.confidence:.0%}",
                                          style={"color": COLORS["muted"], "marginLeft": "8px"}),
                                html.Div("█" * conf_bar + "░" * (20 - conf_bar),
                                         style={"color": color, "fontSize": "0.7rem",
                                                "letterSpacing": "1px"}),
                                html.Small(sig.regime.value.replace("_", " "),
                                           style={"color": COLORS["purple"]}),
                            ], style={"padding": "6px", "borderBottom": f"1px solid {COLORS['border']}",
                                      "fontSize": "0.85rem"})
                        )
                        confidence = max(confidence, sig.confidence)
            except Exception:
                pass

        total_return = (equity / initial_cap - 1) if initial_cap > 0 else 0.0

        # ── Equity Chart ─────────────────────────────────────
        eq_fig = go.Figure()
        eq_fig.add_trace(go.Scatter(
            x=equity_times, y=equity_hist,
            name="Equity", line=dict(color=COLORS["accent"], width=2.5),
            fill="tozeroy", fillcolor="rgba(0,212,255,0.06)",
        ))
        if len(equity_hist) > 1:
            ec_s = pd.Series(equity_hist, index=equity_times)
            dd   = (ec_s / ec_s.cummax() - 1) * 100
            eq_fig.add_trace(go.Scatter(
                x=equity_times, y=dd.values,
                name="Drawdown %", line=dict(color=COLORS["red"], width=1.2, dash="dot"),
                yaxis="y2", fill="tozeroy", fillcolor="rgba(248,81,73,0.06)",
            ))
        _layout = _DARK_TEMPLATE["layout"].to_plotly_json()
        _layout["margin"] = dict(l=50, r=50, t=10, b=30)
        _layout["yaxis2"] = dict(overlaying="y", side="right", gridcolor="rgba(0,0,0,0)",
                                  showgrid=False, ticksuffix="%")
        _layout["legend"] = dict(orientation="h", y=1.02)
        eq_fig.update_layout(**_layout)

        # ── Allocation donut ──────────────────────────────────
        alloc_fig = go.Figure()
        if positions:
            labels  = [p["symbol"] for p in positions]
            values  = [1] * len(positions)
            palette = [COLORS["accent"], COLORS["green"], COLORS["purple"],
                       COLORS["orange"], COLORS["yellow"]]
            alloc_fig.add_trace(go.Pie(
                labels=labels, values=values,
                hole=0.6,
                marker_colors=palette[:len(labels)],
                textinfo="label+percent",
            ))
        else:
            alloc_fig.add_trace(go.Pie(
                labels=["Cash"], values=[1], hole=0.6,
                marker_colors=[COLORS["muted"]],
            ))
        _layout = _DARK_TEMPLATE["layout"].to_plotly_json()
        _layout["margin"] = dict(l=10, r=10, t=10, b=10)
        _layout["showlegend"] = False
        alloc_fig.update_layout(**_layout)

        # ── AI Confidence gauge ───────────────────────────────
        conf_fig = go.Figure(go.Indicator(
            mode="gauge+number",
            value=confidence * 100,
            number={"suffix": "%", "font": {"color": COLORS["accent"]}},
            gauge=dict(
                axis=dict(range=[0, 100], tickfont={"color": COLORS["text"]}),
                bar=dict(color=COLORS["accent"]),
                steps=[
                    dict(range=[0, 40],  color=COLORS["surface2"]),
                    dict(range=[40, 70], color=COLORS["surface"]),
                    dict(range=[70, 100], color="rgba(0,212,255,0.1)"),
                ],
                threshold=dict(line=dict(color=COLORS["green"], width=3), value=70),
            ),
        ))
        _layout = _DARK_TEMPLATE["layout"].to_plotly_json()
        _layout["margin"] = dict(l=20, r=20, t=10, b=10)
        conf_fig.update_layout(**_layout)

        # ── Risk gauges ───────────────────────────────────────
        daily_loss_pct = max(0, -daily_pnl / initial_cap * 100)
        risk_fig = make_subplots(rows=1, cols=2, specs=[[{"type":"indicator"}]*2])
        risk_fig.add_trace(go.Indicator(
            mode="gauge+number",
            value=daily_loss_pct,
            title={"text": "Daily Loss %", "font": {"color": COLORS["text"], "size": 11}},
            number={"suffix": "%", "font": {"color": COLORS["red"]}},
            gauge=dict(
                axis=dict(range=[0, 5]),
                bar=dict(color=COLORS["red"]),
                steps=[dict(range=[0, 2], color=COLORS["surface2"]),
                       dict(range=[2, 5], color="rgba(248,81,73,0.1)")],
                threshold=dict(line=dict(color=COLORS["yellow"], width=3), value=2),
            ),
        ), row=1, col=1)
        risk_fig.add_trace(go.Indicator(
            mode="gauge+number",
            value=0.0,
            title={"text": "Drawdown %", "font": {"color": COLORS["text"], "size": 11}},
            number={"suffix": "%", "font": {"color": COLORS["orange"]}},
            gauge=dict(
                axis=dict(range=[0, 20]),
                bar=dict(color=COLORS["orange"]),
                steps=[dict(range=[0, 10], color=COLORS["surface2"]),
                       dict(range=[10, 20], color="rgba(255,166,87,0.1)")],
                threshold=dict(line=dict(color=COLORS["red"], width=3), value=10),
            ),
        ), row=1, col=2)
        _layout = _DARK_TEMPLATE["layout"].to_plotly_json()
        _layout["margin"] = dict(l=20, r=20, t=10, b=10)
        risk_fig.update_layout(**_layout)

        # ── KPI strings ───────────────────────────────────────
        eq_color    = COLORS["green"]   if equity >= initial_cap    else COLORS["red"]
        pnl_color   = COLORS["green"]   if daily_pnl >= 0           else COLORS["red"]
        ret_color   = COLORS["green"]   if total_return >= 0        else COLORS["red"]
        risk_label  = "🟢 Low"          if daily_loss_pct < 1.0     else (
                      "🟡 Medium"       if daily_loss_pct < 2.0     else "🔴 High")

        import datetime as dt
        now_str = dt.datetime.utcnow().strftime("Updated %H:%M:%S UTC")

        return (
            eq_fig,
            alloc_fig,
            conf_fig,
            risk_fig,
            positions,
            trades_data,
            signals_html or [html.P("No signals yet", style={"color": COLORS["muted"]})],
            f"${equity:,.2f}",
            f"${daily_pnl:+,.2f}",
            f"{total_return:+.2%}",
            str(len(positions)),
            risk_label,
            f"🏷 {regime_str}",
            now_str,
        )

    return app


def run_dashboard(
    engine: Any | None = None,
    broker: Any | None = None,
    host:   str  = "127.0.0.1",
    port:   int  = 8050,
    debug:  bool = False,
) -> None:
    """Create and run the dashboard (blocking call)."""
    app = create_dashboard(engine=engine, broker=broker, host=host, port=port, debug=debug)
    print(f"\n🌐 Dashboard running at http://localhost:{port}\n")
    app.run(host=host, port=port, debug=debug)
