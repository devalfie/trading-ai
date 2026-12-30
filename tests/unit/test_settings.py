"""Typed settings (settings/): loading, contradictions, *_FILE secrets, redaction, docs."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from click.testing import CliRunner
from loguru import logger

from trading_ai.api.security import SecuritySettings
from trading_ai.cli.config_cmd import config
from trading_ai.engine.exits import ExitConfig
from trading_ai.funding.matcher import MatcherSettings
from trading_ai.funding.models import FundingLimits
from trading_ai.risk.limits import TradingLimits
from trading_ai.settings import (
    SecretFileError,
    SettingsError,
    apply_file_secrets,
    check,
    install_redaction,
    load_settings,
)
from trading_ai.settings.docs import render
from trading_ai.settings.registry import BY_NAME
from trading_ai.settings.secrets import Redactor, parse_env_text

ROOT = Path(__file__).resolve().parents[2]
A, B, C = "a" * 43, "b" * 43, "c" * 43
GOOD = {"TRADING_API_TOKEN": A, "TRADING_API_CONTROL_TOKEN": B, "TRADING_API_FUNDING_TOKEN": C}


def _errors(env: dict[str, str], **kw) -> set[str]:  # noqa: ANN003
    return {p.var for p in check(load_settings(env), **kw) if p.level == "error"}


# ── resolution: same values as the old from_env functions ───

def test_defaults_match_the_sections() -> None:
    s = load_settings({})
    assert s.limits == TradingLimits() and s.exits == ExitConfig()
    assert s.funding == FundingLimits() and s.matcher == MatcherSettings()
    assert s.security == SecuritySettings() and s.portfolio is None
    assert s.api.host == "127.0.0.1" and s.api.port == 8765
    assert check(s) == []


def test_overrides_match_the_sections() -> None:
    env = {**GOOD, "TRADING_LIMIT_MAX_ORDER_VALUE": "5000", "TRADING_FUNDING_MAX_WITHDRAWAL": "500",
           "TRADING_EXIT_TRAILING_PCT": "0.04", "TRADING_FUNDING_STALE_DAYS": "7",
           "TRADING_API_WRITE_BURST": "3", "TRADING_PORTFOLIO_ENABLED": "true"}
    s = load_settings(env)
    assert s.limits == TradingLimits.from_env(env)
    assert s.funding == FundingLimits.from_env(env)
    assert s.exits == ExitConfig.from_env(env)
    assert s.matcher == MatcherSettings.from_env(env)
    assert s.security.write_burst == 3        # read from env, not the test process
    assert s.portfolio is not None
    assert "TRADING_API_WRITE_BURST" not in os.environ


def test_every_invalid_variable_is_reported_at_once() -> None:
    with pytest.raises(SettingsError) as e:
        load_settings({"TRADING_API_PORT": "99999", "TRADING_AI_MODE": "yolo",
                       "TRADING_EXIT_TRAILING_PCT": "5", "TRADING_LIMIT_MAX_ORDER_VALUE": "-1"})
    vars_ = {v for v, _ in e.value.problems}
    assert {"TRADING_API_PORT", "TRADING_AI_MODE", "TRADING_EXIT_TRAILING_PCT",
            "TRADING_LIMIT_MAX_ORDER_VALUE"} <= vars_


# ── contradictions (table-driven) ───────────────────────────

CASES = [
    ({"TRADING_API_CONTROL_TOKEN": A}, "TRADING_API_CONTROL_TOKEN"),            # == read
    ({"TRADING_API_FUNDING_TOKEN": B}, "TRADING_API_FUNDING_TOKEN"),            # == control
    ({"TRADING_API_TOKEN": "short"}, "TRADING_API_TOKEN"),
    ({"TRADING_API_TOKEN": "", "TRADING_API_CONTROL_TOKEN": B}, "TRADING_API_TOKEN"),
    ({"TRADING_API_FUNDING_TOKEN": "", "TRADING_FUNDING_MAX_WITHDRAWAL": "200"},
     "TRADING_API_FUNDING_TOKEN"),
    ({"TRADING_API_HOST": "0.0.0.0"}, "TRADING_API_HOST"),
    ({"TRADING_API_HOST": "192.168.1.5"}, "TRADING_API_HOST"),
    ({"DASHBOARD_HOST": "0.0.0.0"}, "DASHBOARD_HOST"),
    ({"DASHBOARD_HOST": "192.168.1.5", "TRADING_DASHBOARD_PASSWORD": "x" * 20}, "DASHBOARD_HOST"),
    ({"TRADING_DASHBOARD_PASSWORD": "short"}, "TRADING_DASHBOARD_PASSWORD"),
    ({"TRADING_AI_MODE": "live", "TRADING_AI_BROKER": "alpaca", "ALPACA_API_KEY": "k" * 20,
      "ALPACA_SECRET_KEY": "s" * 40, "TRADING_AI_CONFIRM_LIVE": "I_UNDERSTAND_REAL_MONEY"},
     "ALPACA_BASE_URL"),                                                         # paper URL
    ({"TRADING_AI_MODE": "live", "TRADING_AI_BROKER": "alpaca",
      "ALPACA_BASE_URL": "https://api.alpaca.markets"}, "TRADING_AI_CONFIRM_LIVE"),
    ({"TRADING_AI_MODE": "live"}, "TRADING_AI_BROKER"),
    ({"TRADING_AI_BROKER": "alpaca", "ALPACA_API_KEY": "your_alpaca_key_here"}, "ALPACA_API_KEY"),
    ({"TRADING_AI_DATABASE_URL": "postgresql+psycopg://t:password@db/x"},
     "TRADING_AI_DATABASE_URL"),
    ({"TRADING_LIMIT_MAX_GROSS_EXPOSURE": "10"}, "TRADING_LIMIT_MAX_GROSS_EXPOSURE"),
    ({"TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT": "3"}, "TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT"),
    ({"TRADING_LIMIT_MAX_ORDERS_PER_MINUTE": "600"}, "TRADING_LIMIT_MAX_ORDERS_PER_MINUTE"),
    ({"TRADING_LIMIT_MAX_ORDER_VALUE": "90000"}, "TRADING_LIMIT_MAX_ORDER_VALUE"),
    ({"TRADING_PORTFOLIO_ENABLED": "1", "TRADING_PORTFOLIO_MAX_GROSS": "5"},
     "TRADING_PORTFOLIO_MAX_GROSS"),
    ({"TRADING_FUNDING_MAX_WITHDRAWAL": "5000"}, "TRADING_FUNDING_MAX_WITHDRAWAL"),
    ({"TRADING_FUNDING_COOLING_OFF_HOURS": "1"}, "TRADING_FUNDING_COOLING_OFF_HOURS"),
]


@pytest.mark.parametrize(("change", "var"), CASES, ids=[c[1] + f"-{i}" for i, c in enumerate(CASES)])
def test_contradiction_names_the_variable(change: dict[str, str], var: str) -> None:
    assert _errors({**GOOD, **change}) >= {var}


def test_clean_config_has_no_errors() -> None:
    assert _errors(GOOD) == set()


def test_live_flag_overrides_mode() -> None:
    assert "ALPACA_BASE_URL" in _errors({**GOOD, "ALPACA_API_KEY": "k" * 20,
                                         "ALPACA_SECRET_KEY": "s" * 40}, live=True)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_world_readable_env_with_secrets_is_an_error(tmp_path: Path) -> None:
    f = tmp_path / ".env"
    f.write_text(f"TRADING_API_TOKEN={A}\n")
    f.chmod(0o644)
    assert str(f) in _errors(GOOD, env_file=f)
    f.chmod(0o600)
    assert str(f) not in _errors(GOOD, env_file=f)


# ── *_FILE secrets ──────────────────────────────────────────

def test_file_twin_overrides_plain_variable(tmp_path: Path) -> None:
    secret = tmp_path / "token"
    secret.write_text(B + "\n")
    env = {"TRADING_API_TOKEN": A, "TRADING_API_TOKEN_FILE": str(secret),
           "TRADING_AI_LOG_FILE": "logs/x.log"}   # a path setting, not a twin
    assert apply_file_secrets(env) == ["TRADING_API_TOKEN"]
    assert env["TRADING_API_TOKEN"] == B
    assert "TRADING_AI_LOG" not in env


@pytest.mark.parametrize("content", [None, ""])
def test_unreadable_or_empty_secret_file_fails(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "s"
    if content is not None:
        path.write_text(content)
    with pytest.raises(SecretFileError) as e:
        apply_file_secrets({"ALPACA_SECRET_KEY_FILE": str(path)})
    assert e.value.var == "ALPACA_SECRET_KEY_FILE"


# ── redaction ───────────────────────────────────────────────

def test_log_line_with_a_token_prints_mask() -> None:
    lines: list[str] = []
    sink = logger.add(lines.append, format="{message}")
    try:
        install_redaction({"TRADING_API_TOKEN": A,
                           "TRADING_AI_DATABASE_URL": "postgresql://u:hunter22pw@db/x"})
        logger.warning(f"token={A} url=postgresql://u:hunter22pw@db/x")
    finally:
        logger.remove(sink)
        logger.configure(patcher=None)
    assert lines and A not in lines[0] and "hunter22pw" not in lines[0]
    assert "token=***" in lines[0] and "u:***@db" in lines[0]


def test_redactor_masks_longest_first_and_ignores_short_values() -> None:
    r = Redactor(["abcdefgh", "abcdefghijkl"])
    assert r("x abcdefghijkl y") == "x *** y"
    from trading_ai.settings.secrets import secret_values
    assert secret_values({"TRADING_PUSH_DISABLED": "1", "NEWS_API_KEY": "abc"}) == set()


# ── files in the repo ───────────────────────────────────────

def test_env_example_passes_unchanged() -> None:
    r = CliRunner().invoke(config, ["check", "--env-file", str(ROOT / ".env.example")])
    assert r.exit_code == 0, r.output


def test_env_example_names_are_known() -> None:
    names = set(parse_env_text((ROOT / ".env.example").read_text()))
    commented = set(re.findall(r"^#\s*([A-Z][A-Z0-9_]+)=", (ROOT / ".env.example").read_text(),
                               re.M))
    unknown = (names | commented) - set(BY_NAME)
    assert not unknown, f"add to settings/registry.py: {sorted(unknown)}"


def test_every_listed_variable_is_read_somewhere() -> None:
    """A documented setting that nothing reads looks like it works and does not."""
    built_from_prefix = ("TRADING_LIMIT_", "TRADING_PORTFOLIO_", "TRADING_FUNDING_MAX_")
    hidden_only = {"BINANCE_API_KEY", "BINANCE_SECRET_KEY", "ALPHA_VANTAGE_KEY"}
    only_describe = {"registry.py", "setup_wizard.py", "status.py"}
    text = "\n".join(p.read_text(encoding="utf-8")
                     for d in ("src", "scripts", "deploy") for p in (ROOT / d).rglob("*")
                     if p.suffix in (".py", ".sh", ".ps1") and p.name not in only_describe)
    unread = {n for n in BY_NAME if not n.startswith(built_from_prefix)
              and not re.search(rf"\b{n}\b", text)}
    assert unread == hidden_only


def test_registry_covers_every_variable_in_the_code() -> None:
    pat = re.compile(r"[\"'`]((?:TRADING|ALPACA)_[A-Z0-9_]*[A-Z0-9])[\"'`]")
    found: set[str] = set()
    for p in (ROOT / "src" / "trading_ai").rglob("*.py"):
        found |= set(pat.findall(p.read_text(encoding="utf-8")))
    prefixes = {"TRADING_LIMIT", "TRADING_FUNDING", "TRADING_FUNDING_MAX", "TRADING_PORTFOLIO",
                "TRADING_EXIT"}
    missing = {n for n in found
               if n not in BY_NAME and n not in prefixes
               and not (n.endswith("_FILE") and n[:-5] in BY_NAME)}
    assert not missing, f"add to settings/registry.py: {sorted(missing)}"


def test_configuration_docs_are_current() -> None:
    assert (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8") == render(), \
        "run: trading-ai config docs --write"
