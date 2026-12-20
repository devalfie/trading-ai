"""
trading_ai.settings
===================
One typed configuration for the whole system (phase 3, P6).

    from trading_ai.settings import bootstrap, load_settings, check
    bootstrap()                    # .env, *_FILE secrets, log redaction
    settings = load_settings()     # every section, all errors at once
    problems = check(settings)     # contradictions and unsafe combinations

Named ``settings`` so it doesn't collide with the legacy top-level ``config/``.
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from trading_ai.settings.checks import Problem, check
from trading_ai.settings.model import SettingsError, TradingSettings, load_settings
from trading_ai.settings.registry import BY_NAME, SECRET_NAMES, VARS, Var
from trading_ai.settings.secrets import (
    Redactor,
    SecretFileError,
    apply_file_secrets,
    env_file_too_open,
    install_redaction,
    load_env_file,
)


def bootstrap(env_file: Path | str = ".env") -> Redactor:
    """
    Call once at CLI start-up, before logging is configured: loads ``.env``
    (existing variables win), fills ``*_FILE`` secrets, and masks every secret
    value in logs. A group/world-readable ``.env`` is a warning here (so an
    upgrade never stops a running server) and an error in ``config check``.
    """
    path = Path(env_file)
    load_env_file(path)
    apply_file_secrets()
    redactor = install_redaction()
    if path.exists() and env_file_too_open(path):
        logger.warning(f"{path} can be read by other users. Run: chmod 600 {path}")
    return redactor


__all__ = [
    "BY_NAME", "SECRET_NAMES", "VARS", "Problem", "Redactor", "SecretFileError",
    "SettingsError", "TradingSettings", "Var", "apply_file_secrets", "bootstrap", "check",
    "install_redaction", "load_env_file", "load_settings",
]
