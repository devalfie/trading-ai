"""
Secrets handling: ``.env`` loading, ``<NAME>_FILE`` twins and log redaction.

* ``<NAME>_FILE=/run/secrets/x`` reads the value of ``NAME`` from that file
  (Docker secrets, systemd ``LoadCredential=``). It wins over a plain
  ``NAME``, so a secret never has to sit in ``.env`` or the unit file.
* ``.env`` readable by group or others is reported (``config check`` fails on
  it; start-up warns, so an existing server isn't stopped by an upgrade).
* ``install_redaction`` adds a loguru patcher that replaces every known
  secret value in log messages with ``***``.
"""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, MutableMapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from trading_ai.settings.registry import SECRET_NAMES

FILE_SUFFIX = "_FILE"
MASK = "***"
_MIN_SECRET_LEN = 6   # shorter values ("0", "paper") would mask ordinary words


class SecretFileError(ValueError):
    """A ``*_FILE`` variable points at a file that can't be read."""

    def __init__(self, var: str, message: str) -> None:
        super().__init__(f"{var}: {message}")
        self.var = var


# ── .env ─────────────────────────────────────────────────────

def parse_env_text(text: str) -> dict[str, str]:
    """Same rules as the CLI's loader: quotes keep the value as-is, otherwise
    ``  # comment`` after the value is dropped. ``export NAME=`` is accepted."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if value[:1] in ('"', "'") and value[1:].find(value[0]) != -1:
            value = value[1:1 + value[1:].find(value[0])]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
        if key:
            out[key] = value
    return out


def env_file_too_open(path: Path) -> bool:
    """True when group or others can read/write the file (POSIX only)."""
    if sys.platform.startswith("win"):
        return False
    return bool(path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO))


def load_env_file(path: Path | str = ".env",
                  environ: MutableMapping[str, str] | None = None) -> dict[str, str]:
    """Load ``path`` into ``environ`` without overriding variables already set.
    Returns what the file contained (empty if it doesn't exist)."""
    environ = os.environ if environ is None else environ
    p = Path(path)
    if not p.exists():
        return {}
    values = parse_env_text(p.read_text(encoding="utf-8"))
    for k, v in values.items():
        environ.setdefault(k, v)
    return values


# ── *_FILE ───────────────────────────────────────────────────

def apply_file_secrets(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """For each ``NAME_FILE`` set, put the file's contents in ``NAME``. Returns
    the names filled. Trailing newlines are stripped; an empty file is an error."""
    environ = os.environ if environ is None else environ
    filled = []
    for key in sorted(k for k in list(environ) if k.endswith(FILE_SUFFIX)):
        name = key[: -len(FILE_SUFFIX)]
        path = (environ.get(key) or "").strip()
        # Only secrets have twins: TRADING_AI_LOG_FILE etc. are real paths, not twins.
        if name not in SECRET_NAMES or not path:
            continue
        try:
            value = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
        except OSError as exc:
            raise SecretFileError(key, f"can't read {path}: {exc.strerror or exc}") from None
        if not value:
            raise SecretFileError(key, f"{path} is empty")
        environ[name] = value
        filled.append(name)
    return filled


# ── redaction ────────────────────────────────────────────────

def secret_values(environ: Mapping[str, str] | None = None,
                  names: Iterable[str] = SECRET_NAMES) -> set[str]:
    """Values to mask: every known secret, and the password inside a database URL."""
    environ = os.environ if environ is None else environ
    out: set[str] = set()
    for name in names:
        value = (environ.get(name) or "").strip()
        if not value:
            continue
        if "://" in value:   # a URL: mask only its password
            try:
                pw = urlsplit(value).password
            except ValueError:
                pw = None
            if pw and len(pw) >= _MIN_SECRET_LEN:
                out.add(pw)
            continue
        if len(value) >= _MIN_SECRET_LEN:
            out.add(value)
    return out


class Redactor:
    """Masks known secret values in text. Longest first, so a secret that
    contains another is masked whole."""

    def __init__(self, values: Iterable[str] = ()) -> None:
        self.update(values)

    def update(self, values: Iterable[str]) -> None:
        vals = sorted({v for v in values if v}, key=len, reverse=True)
        self._re = re.compile("|".join(re.escape(v) for v in vals)) if vals else None

    def __call__(self, text: str) -> str:
        return self._re.sub(MASK, text) if self._re is not None and text else text

    def patch(self, record: Any) -> None:
        """loguru patcher: rewrite the message before any sink sees it."""
        record["message"] = self(record["message"])


def install_redaction(environ: Mapping[str, str] | None = None) -> Redactor:
    """Mask the current secret values in every log line (all sinks)."""
    from loguru import logger
    redactor = Redactor(secret_values(environ))
    logger.configure(patcher=redactor.patch)
    return redactor
