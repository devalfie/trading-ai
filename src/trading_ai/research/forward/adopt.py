"""
Bring the record kept on GitHub to a new laptop.

Until a laptop is set up, ``.github/workflows/forward-record.yml`` writes the
forward record to the ``forward-record`` branch. The engine creates its database
the first time it starts, and two records can't be merged afterwards, so
``setup.ps1`` runs :func:`adopt` before that first start. It only ever fills an
empty place: an existing database is left alone.
"""

from __future__ import annotations

import os
import sqlite3
import urllib.request
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from sqlalchemy import create_engine

from trading_ai.research.forward.book import ACTION

URL = "https://raw.githubusercontent.com/devalfie/trading-ai/forward-record/forward.db"
MAX_BYTES = 100_000_000


class NotAdoptedError(RuntimeError):
    """The download can't be used; the message says why."""


def download(url: str = URL) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310 - fixed https
        data: bytes = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise NotAdoptedError("the download is far too large")
    return data


def adopt(target: Path, fetch: Callable[[], bytes] = download) -> str:
    """Put the downloaded record at ``target`` if nothing is there. Says what happened."""
    if target.exists():
        return f"Kept the database already here ({target.name}); nothing downloaded."
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".download")
    try:
        part.write_bytes(fetch())
        days = _check(part)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    return f"Brought over the forward record kept on GitHub: {days} day(s)."


def _check(path: Path) -> int:
    """The number of recorded days, if this holds a forward record and nothing else."""
    from trading_ai.storage.chain import verify_audit_log

    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            kinds = dict(db.execute("SELECT name, type FROM sqlite_master").fetchall())
            if {"trigger", "view"} & set(kinds.values()) or "audit_log" not in kinds:
                raise NotAdoptedError("it is not a forward record")
            for name, kind in kinds.items():
                if kind == "table" and name != "audit_log" and db.execute(
                        f'SELECT 1 FROM "{name}" LIMIT 1').fetchone():  # noqa: S608
                    raise NotAdoptedError(f"it holds more than a forward record ({name})")
            actions = [a for (a,) in db.execute("SELECT action FROM audit_log")]
        if not actions or any(a != ACTION for a in actions):
            raise NotAdoptedError("it is not a forward record")
        engine = create_engine(f"sqlite:///{path.as_posix()}")
        try:
            if not verify_audit_log(engine).ok:
                raise NotAdoptedError("its audit chain does not add up")
        finally:
            engine.dispose()
    except sqlite3.Error as exc:
        raise NotAdoptedError("it is not a database") from exc
    return len(actions)
