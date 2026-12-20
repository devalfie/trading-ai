"""The .env loader must not keep inline comments as part of values."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from trading_ai.main import _load_env_file


def test_inline_comments_and_quotes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("A", "B", "C", "D", "E"):
        monkeypatch.delenv(k, raising=False)
    env = tmp_path / ".env"
    env.write_text(
        "A=127.0.0.1           # loopback only\n"
        'B="has # hash"  # comment\n'
        "C=abc#def\n"
        "D=\n"
        "# E=ignored\n",
        encoding="utf-8",
    )
    _load_env_file(env)
    assert os.environ["A"] == "127.0.0.1"
    assert os.environ["B"] == "has # hash"
    assert os.environ["C"] == "abc#def"
    assert os.environ["D"] == ""
    assert "E" not in os.environ
