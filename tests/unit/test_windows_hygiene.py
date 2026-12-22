"""Things that work on Linux and break on Windows."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from trading_ai.storage import TradingStore

ROOT = Path(__file__).resolve().parents[2]
# Owned by the data-collection workstream; to be fixed there.
NOT_YET = ("research/data/",)


def _missing_encoding(path: Path) -> Iterator[str]:
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call) or any(k.arg == "encoding" for k in node.keywords):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in ("read_text", "write_text"):
            yield f"{path.relative_to(ROOT)}:{node.lineno} {name}"
        elif name == "open" and isinstance(func, ast.Name):
            mode = next((a.value for a in node.args[1:2] if isinstance(a, ast.Constant)), None)
            mode = mode or next((k.value.value for k in node.keywords
                                 if k.arg == "mode" and isinstance(k.value, ast.Constant)), "r")
            if "b" not in str(mode):
                yield f"{path.relative_to(ROOT)}:{node.lineno} open"
        elif any(k.arg == "text" for k in node.keywords) and name in ("run", "Popen",
                                                                     "check_output"):
            yield f"{path.relative_to(ROOT)}:{node.lineno} {name}(text=True)"


def test_text_io_states_its_encoding() -> None:
    """Windows would read and write cp1252 otherwise."""
    found = [hit for top in ("src", "scripts", "deploy")
             for path in (ROOT / top).rglob("*.py")
             if not any(part in path.as_posix() for part in NOT_YET)
             for hit in _missing_encoding(path)]
    assert not found, "add encoding=\"utf-8\":\n" + "\n".join(found)


def test_sqlite_uses_wal_and_waits_for_locks(tmp_path: Path) -> None:
    store = TradingStore(f"sqlite:///{tmp_path / 'w.db'}")
    try:
        with store.engine.connect() as conn:
            assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
            assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 30_000
    finally:
        store.dispose()
