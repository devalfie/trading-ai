"""CSV and HTML output for statements and gains reports (no third-party dependencies)."""

from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal
from html import escape
from typing import Any

from trading_ai.reporting.lots import GainsReport
from trading_ai.reporting.money import fmt, fmt_qty
from trading_ai.reporting.statements import DISCLAIMER, Statement

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def cell(value: Any) -> str:
    """One CSV/HTML cell. Text that a spreadsheet would run as a formula gets a
    leading apostrophe (CSV injection); numbers are written plainly."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else ""
    if isinstance(value, Decimal):
        return fmt(value)
    if isinstance(value, float | int):
        return str(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    return "'" + text if text.startswith(_FORMULA_START) else text


def _csv(rows: Iterable[Iterable[Any]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    for row in rows:
        w.writerow([cell(v) for v in row])
    return buf.getvalue()


# ── statements ───────────────────────────────────────────────

def statement_summary(st: Statement) -> list[tuple[str, Any]]:
    return [
        ("Book", st.book),
        ("Period", f"{st.period.label} ({st.period.first_day} to {st.period.last_day}, {st.period.tz})"),
        ("Currency", st.currency),
        ("Opening equity", st.opening_equity),
        ("Deposits", st.deposits),
        ("Withdrawals", -st.withdrawals if st.withdrawals else st.withdrawals),
        ("Realised P&L (net of fees)", st.realised_net),
        ("Change in unrealised P&L", st.unrealised_change),
        ("Interest on idle cash", st.interest),
        ("Dividends", st.dividends),
        ("Unexplained difference", st.unexplained),
        ("Closing equity", st.closing_equity),
        ("Investment result (closing - opening - net deposits)", st.change),
        ("Fees paid in period (included above)", st.fees),
        ("Realised P&L before fees", st.realised_gross),
        ("Closed trades", st.trade_count),
        ("Winning / losing trades", f"{st.wins} / {st.losses}"),
        ("Fills", st.fill_count),
        ("Opening cash", st.opening_cash),
        ("Closing cash", st.closing_cash),
        ("Reconciles to the cent", "yes" if st.reconciles else "no"),
    ]


_TRADE_COLS = ("exit_time", "symbol", "side", "quantity", "entry_price", "exit_price",
               "entry_time", "commission", "gross_pnl", "net_pnl")


def _trade_row(t: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    for c in _TRADE_COLS:
        v = t.get(c)
        if c in ("entry_price", "exit_price"):
            out.append(f"{Decimal(str(v)):.4f}")
        elif c == "quantity":
            out.append(fmt_qty(Decimal(str(v))))
        elif c in ("commission", "gross_pnl", "net_pnl"):
            out.append(Decimal(str(v)))
        else:
            out.append(v)
    return out


def statement_csv(st: Statement) -> str:
    rows: list[list[Any]] = [["Statement", "Value"]]
    rows += [[k, v] for k, v in statement_summary(st)]
    for w in st.warnings:
        rows.append(["Warning", w])
    rows += [[], ["Transfers"], ["at", "direction", "amount", "status", "transfer_id"]]
    rows += [[t["flow_at"], t["direction"], t["amount"], t["status"], t["transfer_id"]]
             for t in st.transfers]
    rows += [[], ["Closed trades"], list(_TRADE_COLS)]
    rows += [_trade_row(t) for t in st.trades]
    rows += [[], [f"Open positions at {st.period.last_day}"], ["symbol", "side", "quantity", "avg_price"]]
    rows += [[p.symbol, p.side, fmt_qty(p.quantity), f"{p.avg_price:.4f}"] for p in st.positions]
    rows += [[], [DISCLAIMER]]
    return _csv(rows)


_CSS = """body{font-family:system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem;color:#1b1b1b}
h1{font-size:1.4rem}h2{font-size:1.1rem;margin-top:2rem}table{border-collapse:collapse;width:100%}
td,th{padding:.3rem .5rem;border-bottom:1px solid #ddd;text-align:left}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.warn{background:#fff4ce;padding:.5rem;border-radius:4px}footer{margin-top:2rem;font-size:.85rem;color:#555}"""


def _table(head: Iterable[str], rows: Iterable[Iterable[Any]], numeric: set[int] | None = None) -> str:
    numeric = numeric or set()
    h = "".join(f'<th{" class=n" if i in numeric else ""}>{escape(x)}</th>' for i, x in enumerate(head))
    body = "".join(
        "<tr>" + "".join(f'<td{" class=n" if i in numeric else ""}>{escape(cell(v))}</td>'
                         for i, v in enumerate(r)) + "</tr>" for r in rows)
    return f"<table><thead><tr>{h}</tr></thead><tbody>{body}</tbody></table>"


def _page(title: str, body: str) -> str:
    return (f"<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{escape(title)}</title><style>{_CSS}</style></head><body>{body}"
            f"<footer>{escape(DISCLAIMER)}</footer></body></html>")


def statement_html(st: Statement) -> str:
    parts = [f"<h1>Statement {escape(st.period.label)}: {escape(st.book)}</h1>"]
    parts += [f"<p class=warn>{escape(w)}</p>" for w in st.warnings]
    parts.append(_table(["", st.currency], statement_summary(st), {1}))
    parts.append("<h2>Transfers</h2>")
    parts.append(_table(["At", "Direction", "Amount", "Status"],
                        [[t["flow_at"], t["direction"], t["amount"], t["status"]] for t in st.transfers], {2}))
    parts.append("<h2>Closed trades</h2>")
    parts.append(_table([c.replace("_", " ") for c in _TRADE_COLS],
                        [_trade_row(t) for t in st.trades], {3, 4, 5, 7, 8, 9}))
    parts.append(f"<h2>Open positions at {st.period.last_day}</h2>")
    parts.append(_table(["Symbol", "Side", "Quantity", "Average price"],
                        [[p.symbol, p.side, fmt_qty(p.quantity), f"{p.avg_price:.4f}"]
                         for p in st.positions], {2, 3}))
    return _page(f"Statement {st.period.label}", "".join(parts))


# ── gains reports ────────────────────────────────────────────

_RULE_TEXT = {"fifo": "FIFO", "same-day": "Same day", "30-day": "30-day (bed and breakfast)",
              "s104": "Section 104 pool", "unmatched": "UNMATCHED"}


def gains_header(rep: GainsReport) -> list[tuple[str, Any]]:
    t = rep.totals()
    title = ("UK capital gains (HMRC share matching)" if rep.rules == "uk"
             else "Realised gains (FIFO)")
    out: list[tuple[str, Any]] = [
        ("Report", title),
        ("Period", f"{rep.start} to {rep.end} ({rep.timezone})"),
        ("Currency", rep.currency),
        ("Exchange rates", rep.fx_source),
        ("Number of disposals", t["disposals"]),
        ("Disposal proceeds", t["proceeds"]),
        ("Allowable costs", t["costs"]),
        ("Gains in the period (before losses)", t["gains"]),
        ("Losses in the period", t["losses"]),
        ("Net gain or loss", t["net"]),
    ]
    if rep.rules == "fifo":
        out += [("Net short-term", t["net_short_term"]), ("Net long-term", t["net_long_term"])]
    return out


def _gain_cols(rep: GainsReport) -> list[str]:
    cols = ["disposal_date", "symbol", "quantity", "proceeds", "cost", "gain",
            "acquired", "matching_rule"]
    if rep.rules == "fifo":
        cols += ["term", "wash_sale_flag"]
    return cols + ["note"]


def _gain_row(rep: GainsReport, ln: Any) -> list[Any]:
    row = [ln.disposed, ln.symbol, fmt_qty(ln.quantity), ln.proceeds, ln.cost, ln.gain,
           ln.acquired or ("pool" if ln.rule == "s104" else ""), _RULE_TEXT.get(ln.rule, ln.rule)]
    if rep.rules == "fifo":
        row += [ln.term, ln.wash_sale]
    return row + [ln.note]


def gains_csv(rep: GainsReport, *, header: bool = True) -> str:
    rows: list[list[Any]] = []
    if header:
        rows += [[k, v] for k, v in gains_header(rep)]
        rows += [["Warning", w] for w in rep.warnings]
        rows.append([])
    rows.append(_gain_cols(rep))
    rows += [_gain_row(rep, ln) for ln in rep.lines]
    if header:
        rows += [[], [DISCLAIMER]]
    return _csv(rows)


def gains_html(rep: GainsReport) -> str:
    head = gains_header(rep)
    parts = [f"<h1>{escape(str(head[0][1]))}</h1>"]
    parts += [f"<p class=warn>{escape(w)}</p>" for w in rep.warnings]
    parts.append(_table(["", rep.currency], head[1:], {1}))
    if rep.rules == "uk":
        parts.append("<p>For Self Assessment (SA108), the totals above map to: number of "
                     "disposals, disposal proceeds, allowable costs, gains before losses and "
                     "losses. Check the annual exempt amount and reporting limits for the year "
                     "on gov.uk.</p>")
    parts.append("<h2>Disposals</h2>")
    cols = _gain_cols(rep)
    parts.append(_table([c.replace("_", " ") for c in cols], [_gain_row(rep, ln) for ln in rep.lines],
                        {2, 3, 4, 5}))
    return _page(str(head[0][1]), "".join(parts))
