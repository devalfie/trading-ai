#!/usr/bin/env python3
"""
Check a deployment .env before starting the engine:  python deploy/check_env.py [.env]

Exit code 0 = fine (warnings may be printed), 1 = something will break or is unsafe.
Standard library only. Never prints secret values.
"""

from __future__ import annotations

import ipaddress
import re
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

MIN_TOKEN = 32
TOKENS = ("TRADING_API_TOKEN", "TRADING_API_CONTROL_TOKEN", "TRADING_API_FUNDING_TOKEN")
LIVE_CONFIRM = "I_UNDERSTAND_REAL_MONEY"
PLACEHOLDER = re.compile(r"^(your_.*_here|changeme|xxx+|)$", re.I)
LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def parse_env(text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return (values, raw) where raw keeps anything after the '=' untouched."""
    values: dict[str, str] = {}
    raw: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = LINE.match(line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        raw[key] = val
        v = val.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        else:
            v = re.split(r"\s+#", v, maxsplit=1)[0].strip()
        values[key] = v
    return values, raw


def check(values: dict[str, str], raw: dict[str, str]) -> Report:
    r = Report()

    # Tokens
    if not values.get("TRADING_API_TOKEN"):
        r.error("TRADING_API_TOKEN is empty. Run: trading-ai mobile-token")
    present = {k: values[k] for k in TOKENS if values.get(k)}
    for k, v in present.items():
        if len(v) < MIN_TOKEN:
            r.error(f"{k} is shorter than {MIN_TOKEN} characters.")
    if len(set(present.values())) != len(present):
        r.error("The read, control and funding tokens must all be different.")
    if "TRADING_API_CONTROL_TOKEN" not in present:
        r.warn("TRADING_API_CONTROL_TOKEN is empty: pause/resume/kill from the phone are off.")
    if "TRADING_API_FUNDING_TOKEN" not in present:
        r.warn("TRADING_API_FUNDING_TOKEN is empty: deposits/withdrawals from the phone are off.")

    # Inline comments: Docker strips them, systemd does not.
    commented = [k for k, val in raw.items()
                 if (v := val.strip()) and v[0] not in "'\"" and re.search(r"\s#", v)]
    for k in (k for k in commented if k.startswith("TRADING_API_")):
        r.error(f"{k} has a '# comment' after its value; the API would read it as part "
                "of the value under systemd. Move the comment to its own line.")
    others = [k for k in commented if not k.startswith("TRADING_API_")]
    if others:
        r.warn("'# comment' after the value (fine for Docker, wrong under systemd): "
               + ", ".join(others))

    # Bind address
    host = values.get("TRADING_API_HOST", "127.0.0.1")
    if host != "localhost":
        try:
            addr = ipaddress.ip_address(host)
            ok = addr.is_loopback or addr in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            ok = False
        if not ok:
            r.error(f"TRADING_API_HOST={host} is not loopback or a Tailscale address; "
                    "the API will refuse to start. Use 127.0.0.1 with `tailscale serve`.")

    # Broker and mode
    broker = values.get("TRADING_AI_BROKER", "paper")
    mode = values.get("TRADING_AI_MODE", "paper")
    if broker not in ("paper", "alpaca"):
        r.error(f"TRADING_AI_BROKER must be paper or alpaca, not {broker!r}.")
    if mode not in ("paper", "live"):
        r.error(f"TRADING_AI_MODE must be paper or live, not {mode!r}.")
    if broker == "alpaca":
        for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
            if PLACEHOLDER.match(values.get(k, "")):
                r.error(f"{k} is not set (needed for TRADING_AI_BROKER=alpaca).")
    if mode == "live":
        if broker != "alpaca":
            r.error("TRADING_AI_MODE=live needs TRADING_AI_BROKER=alpaca.")
        if values.get("TRADING_AI_CONFIRM_LIVE") != LIVE_CONFIRM:
            r.error(f"Live mode needs TRADING_AI_CONFIRM_LIVE={LIVE_CONFIRM}; "
                    "without it the engine refuses to start unattended.")
        if "paper-api" in values.get("ALPACA_BASE_URL", "paper-api"):
            r.error("TRADING_AI_MODE=live but ALPACA_BASE_URL points at the paper API.")

    # Database
    db = values.get("TRADING_AI_DATABASE_URL", "")
    if db.startswith("postgres"):
        if ":password@" in db:
            r.error("TRADING_AI_DATABASE_URL still uses the example password 'password'.")
        if not values.get("POSTGRES_PASSWORD"):
            r.warn("POSTGRES_PASSWORD is empty: fine for an external server, but the "
                   "compose `postgres` profile needs it (same password as the URL).")
    return r


def check_file(path: Path, r: Report) -> None:
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        r.warn(f"{path} can be read by other users. Run: chmod 600 {path}")
    try:
        tracked = subprocess.run(["git", "ls-files", "--error-unmatch", str(path)],
                                 cwd=path.parent, capture_output=True).returncode == 0
    except OSError:
        tracked = False
    if tracked:
        r.error(f"{path} is tracked by git. The repo is public: remove it with "
                f"`git rm --cached {path.name}` and rotate every secret in it.")


def main(argv: list[str]) -> int:
    path = Path(argv[1] if len(argv) > 1 else ".env")
    if not path.exists():
        print(f"error: {path} not found. Start from: cp .env.example .env", file=sys.stderr)
        return 1
    values, raw = parse_env(path.read_text(encoding="utf-8"))
    r = check(values, raw)
    check_file(path, r)
    for w in r.warnings:
        print(f"warning: {w}")
    for e in r.errors:
        print(f"error: {e}", file=sys.stderr)
    if not r.errors:
        print(f"OK: {path} looks ready ({len(r.warnings)} warning(s)).")
    return 1 if r.errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
