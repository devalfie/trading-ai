"""
Postgres test suite: the same storage, lease, chains, e2e flow and DR drill
that the SQLite suites cover, run against a real Postgres server.

Skipped unless ``TRADING_AI_TEST_PG_URL`` points at a server where the user
may create databases, e.g.::

    eval "$(tests/pg/local_pg.sh start)"      # throwaway local cluster
    python -m pytest tests/pg
    tests/pg/local_pg.sh stop

Each test gets its own fresh database (``trading_ai_test_<random>``), dropped
afterwards, so tests never see each other's rows and never touch real data.
Needs ``psycopg`` (``uv pip install -r requirements/postgres.lock``).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import pytest

PG_ENV = "TRADING_AI_TEST_PG_URL"


def _server_url():  # type: ignore[no-untyped-def]
    raw = os.environ.get(PG_ENV, "").strip()
    if not raw:
        pytest.skip(f"{PG_ENV} not set (see tests/pg/conftest.py)")
    pytest.importorskip("psycopg", reason="psycopg not installed (requirements/postgres.lock)")
    from sqlalchemy.engine import make_url
    url = make_url(raw)
    if url.get_backend_name() != "postgresql":
        pytest.skip(f"{PG_ENV} is not a Postgres URL")
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    return url


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    for var in ("TRADING_API_TOKEN", "TRADING_API_CONTROL_TOKEN", "TRADING_API_FUNDING_TOKEN",
                "TRADING_NOTIFY_NTFY_URL", "TRADING_NOTIFY_NTFY_TOPIC"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def pg_server():  # type: ignore[no-untyped-def]
    """SQLAlchemy URL of the server (maintenance database)."""
    return _server_url()


@pytest.fixture
def pg_url(pg_server) -> Iterator[str]:  # type: ignore[no-untyped-def]
    """A fresh, empty database for one test; dropped afterwards."""
    from sqlalchemy import create_engine, text
    name = f"trading_ai_test_{uuid.uuid4().hex[:10]}"
    admin = create_engine(pg_server, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield pg_server.set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
