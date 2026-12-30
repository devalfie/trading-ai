"""
``research_runs``: one row per nightly study, in the trading database.

Kept in its own MetaData (like ``funding/schema.py``) and created on first use,
so it needs no shared schema migration. The phone and dashboard can read the
latest verdicts from here; the full report stays in the JSON file.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    desc,
    insert,
    select,
)
from sqlalchemy.engine import Engine

metadata = MetaData()

research_runs = Table(
    "research_runs", metadata,
    Column("run_id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String(32), nullable=False, index=True),          # nightly | adhoc
    Column("run_date", String(10), nullable=False, index=True),      # YYYY-MM-DD
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("source", String(32), nullable=False),                    # alpaca | yfinance | synthetic
    Column("git_commit", String(40)),
    Column("symbols", Text, nullable=False),                         # comma-separated
    Column("best_strategy", String(64)),
    Column("best_sharpe", Float),
    Column("best_dsr", Float),
    Column("buy_hold", Float),
    Column("summary", Text, nullable=False),
    Column("report_json", Text, nullable=False),
)


class ResearchStore:
    def __init__(self, url: str | None = None, engine: Engine | None = None) -> None:
        if engine is None:
            from trading_ai.storage.store import refuse_unusable, resolve_database_url
            url = resolve_database_url(url)
            refuse_unusable(url)
            engine = create_engine(url)
        self.engine = engine
        metadata.create_all(self.engine)

    def record(self, report: dict[str, Any], kind: str = "nightly") -> int:
        t = report.get("tournament", {})
        best = (t.get("scores") or [{}])[0]
        row = {
            "kind": kind,
            "run_date": report["date"],
            "created_at": datetime.now(UTC),
            "source": report.get("source", ""),
            "git_commit": report.get("git_commit"),
            "symbols": ",".join(t.get("symbols", [])),
            "best_strategy": best.get("name"),
            "best_sharpe": best.get("sharpe"),
            "best_dsr": best.get("dsr"),
            "buy_hold": t.get("buy_hold"),
            "summary": report.get("summary", ""),
            "report_json": json.dumps(report, default=str),
        }
        with self.engine.begin() as conn:
            res = conn.execute(insert(research_runs).values(**row))
            key = res.inserted_primary_key
            return int(key[0]) if key else 0

    def latest(self, kind: str = "nightly", limit: int = 10) -> list[dict[str, Any]]:
        q = (select(research_runs).where(research_runs.c.kind == kind)
             .order_by(desc(research_runs.c.run_id)).limit(limit))
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(q)]
