"""Tests for deploy/check_env.py (pre-flight check of a deployment .env)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[2] / "deploy" / "check_env.py"
_spec = importlib.util.spec_from_file_location("deploy_check_env", _PATH)
assert _spec and _spec.loader
ce = importlib.util.module_from_spec(_spec)
sys.modules["deploy_check_env"] = ce
_spec.loader.exec_module(ce)

A, B, C = "a" * 43, "b" * 43, "c" * 43


def _run(text: str):  # type: ignore[no-untyped-def]
    return ce.check(*ce.parse_env(text))


def test_minimal_paper_setup_passes() -> None:
    r = _run(f"TRADING_API_TOKEN={A}\nTRADING_API_CONTROL_TOKEN={B}\nTRADING_API_FUNDING_TOKEN={C}\n")
    assert r.errors == [] and r.warnings == []


def test_missing_and_short_and_duplicate_tokens() -> None:
    assert any("empty" in e for e in _run("TRADING_API_TOKEN=\n").errors)
    assert any("shorter" in e for e in _run("TRADING_API_TOKEN=abc\n").errors)
    dup = _run(f"TRADING_API_TOKEN={A}\nTRADING_API_CONTROL_TOKEN={A}\n")
    assert any("different" in e for e in dup.errors)


def test_inline_comment_on_api_var_is_an_error() -> None:
    r = _run(f"TRADING_API_TOKEN={A}\nTRADING_API_HOST=127.0.0.1   # loopback\n")
    assert any("TRADING_API_HOST" in e for e in r.errors)
    # parsed value still strips the comment, so the host check itself passes
    assert not any("not loopback" in e for e in r.errors)


def test_inline_comment_elsewhere_is_a_warning() -> None:
    r = _run(f"TRADING_API_TOKEN={A}\nTRADING_AI_LOG_LEVEL=INFO  # level\n")
    assert r.errors == []
    assert any("TRADING_AI_LOG_LEVEL" in w for w in r.warnings)


def test_public_bind_host_rejected() -> None:
    for host in ("0.0.0.0", "192.168.1.5", "example.com"):
        assert any("not loopback" in e for e in _run(f"TRADING_API_TOKEN={A}\nTRADING_API_HOST={host}\n").errors)
    assert not _run(f"TRADING_API_TOKEN={A}\nTRADING_API_HOST=100.101.102.103\n").errors


def test_live_mode_requirements() -> None:
    base = f"TRADING_API_TOKEN={A}\nTRADING_AI_MODE=live\n"
    errs = " ".join(_run(base).errors)
    assert "TRADING_AI_BROKER=alpaca" in errs and "TRADING_AI_CONFIRM_LIVE" in errs
    ok = (base + "TRADING_AI_BROKER=alpaca\nALPACA_API_KEY=k1\nALPACA_SECRET_KEY=k2\n"
          "ALPACA_BASE_URL=https://api.alpaca.markets\nTRADING_AI_CONFIRM_LIVE=I_UNDERSTAND_REAL_MONEY\n")
    assert _run(ok).errors == []
    paper_url = ok.replace("https://api.alpaca.markets", "https://paper-api.alpaca.markets")
    assert any("paper API" in e for e in _run(paper_url).errors)


def test_alpaca_placeholders_rejected() -> None:
    r = _run(f"TRADING_API_TOKEN={A}\nTRADING_AI_BROKER=alpaca\nALPACA_API_KEY=your_alpaca_key_here\n")
    assert sum("ALPACA_" in e for e in r.errors) == 2


def test_postgres_example_password_rejected() -> None:
    url = "TRADING_AI_DATABASE_URL=postgresql+psycopg://trading:password@localhost:5432/trading_ai\n"
    assert any("example password" in e for e in _run(f"TRADING_API_TOKEN={A}\n{url}POSTGRES_PASSWORD=x\n").errors)


def test_main_reports_permissions(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    env = tmp_path / ".env"
    env.write_text(f"TRADING_API_TOKEN={A}\n")
    env.chmod(0o644)
    assert ce.main(["x", str(env)]) == 0
    assert "chmod 600" in capsys.readouterr().out
    assert ce.main(["x", str(tmp_path / "missing")]) == 1


def test_example_env_parses() -> None:
    example = Path(__file__).resolve().parents[2] / ".env.example"
    values, _ = ce.parse_env(example.read_text())
    assert values["TRADING_API_HOST"] == "127.0.0.1"
    assert values["ALPACA_BASE_URL"] == "https://paper-api.alpaca.markets"
