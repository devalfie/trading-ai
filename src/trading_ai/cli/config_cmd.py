"""
`trading-ai config check | show | docs` — the typed configuration (settings/).

    trading-ai config check                  # the running environment (+ .env)
    trading-ai config check --env-file .env.example
    trading-ai config check --live           # also the real-money rules
    trading-ai config show                   # effective values, secrets as ***
    trading-ai config docs --write           # regenerate docs/configuration.md
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click

from trading_ai.cli.ui import error, info, print_banner, success, warn

DOCS_PATH = Path("docs/configuration.md")


def _env(env_file: str | None) -> tuple[dict[str, str], Path | None]:
    from trading_ai.settings.secrets import apply_file_secrets, parse_env_text
    if env_file:
        path = Path(env_file)
        if not path.exists():
            raise click.ClickException(f"{path} not found")
        env = parse_env_text(path.read_text(encoding="utf-8"))
    else:
        path = Path(".env")
        env = dict(os.environ)
    apply_file_secrets(env)
    return env, path


@click.group("config")
def config() -> None:
    """⚙️  Check and document the configuration (.env)."""


@config.command("check")
@click.option("--env-file", default=None, metavar="PATH",
              help="Check this file alone instead of the current environment")
@click.option("--live", is_flag=True, default=None, help="Apply the live-trading rules")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def check_cmd(env_file: str | None, live: bool | None, as_json: bool) -> None:
    """Fail (exit 1) on invalid values, contradictions or unsafe settings."""
    from trading_ai.settings import SecretFileError, SettingsError, check, load_settings
    from trading_ai.settings.checks import Problem

    problems: list[Problem]
    try:
        env, path = _env(env_file)
        settings = load_settings(env)
        problems = check(settings, live=live or None, env_file=path)
    except SecretFileError as exc:
        problems = [Problem("error", exc.var, str(exc).split(": ", 1)[-1])]
    except SettingsError as exc:
        problems = [Problem("error", var, msg) for var, msg in exc.problems]

    errors = [p for p in problems if p.level == "error"]
    if as_json:
        click.echo(json.dumps([p.__dict__ for p in problems], indent=2))
    else:
        print_banner("Config check")
        for p in problems:
            (error if p.level == "error" else warn)(f"{p.var}: {p.message}")
        if not errors:
            success(f"Configuration OK ({len(problems)} warning(s)).")
    sys.exit(1 if errors else 0)


@config.command("show")
@click.option("--env-file", default=None, metavar="PATH")
def show_cmd(env_file: str | None) -> None:
    """Print the effective configuration with secrets masked."""
    from trading_ai.settings import SettingsError, load_settings
    env, _ = _env(env_file)
    try:
        settings = load_settings(env)
    except SettingsError as exc:
        for var, msg in exc.problems:
            error(f"{var}: {msg}")
        sys.exit(1)
    click.echo(json.dumps(settings.redacted(), indent=2, default=str))


@config.command("docs")
@click.option("--write", is_flag=True, help=f"Write {DOCS_PATH} instead of printing")
def docs_cmd(write: bool) -> None:
    """Generate the configuration reference from the registry."""
    from trading_ai.settings.docs import render
    text = render()
    if write:
        DOCS_PATH.write_text(text, encoding="utf-8")
        info(f"wrote {DOCS_PATH}")
    else:
        click.echo(text, nl=False)
