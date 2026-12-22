"""
Contradictions and unsafe combinations, checked before anything starts.

Each check returns ``Problem(level, var, message)``; ``config check`` exits
non-zero on any ``error``. Messages always name the variable to change and
never print a secret value.
"""

from __future__ import annotations

import ipaddress
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from trading_ai.settings.model import TradingSettings
from trading_ai.settings.registry import SECRET_NAMES
from trading_ai.settings.secrets import env_file_too_open

MIN_TOKEN = 32          # api.config.MIN_TOKEN_LENGTH
MIN_DASHBOARD_PASSWORD = 12
LIVE_CONFIRM = "I_UNDERSTAND_REAL_MONEY"   # core.safety.LIVE_CONFIRM_ENV_VALUE
PLACEHOLDER = re.compile(r"^(your_.*_here|changeme|xxx+|)$", re.I)

# Sanity ceilings: a limit looser than these is almost certainly a typo
# (0.3 typed as 3, an extra zero) and would switch a safety net off.
HARD_MAXIMA: dict[str, float] = {
    "TRADING_LIMIT_MAX_GROSS_EXPOSURE": 2.0,
    "TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT": 0.20,
    "TRADING_LIMIT_MAX_DRAWDOWN_PCT": 0.50,
    "TRADING_LIMIT_PRICE_BAND_PCT": 0.25,
    "TRADING_LIMIT_MAX_ORDERS_PER_MINUTE": 60,
    "TRADING_LIMIT_MAX_ORDERS_PER_DAY": 2_000,
    "TRADING_PORTFOLIO_MAX_GROSS": 2.0,
}
MIN_COOLING_OFF_HOURS = 24.0


@dataclass(frozen=True)
class Problem:
    level: Literal["error", "warning"]
    var: str
    message: str

    def __str__(self) -> str:
        return f"{self.level}: {self.var}: {self.message}"


def _private_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if addr.is_unspecified:
        return False
    return addr.is_loopback or addr in ipaddress.ip_network("100.64.0.0/10") or (
        addr.version == 6 and addr in ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def check(s: TradingSettings, *, live: bool | None = None,
          env_file: Path | None = None) -> list[Problem]:
    """All problems with ``s``. ``live`` overrides TRADING_AI_MODE (``run --live``)."""
    out: list[Problem] = []

    def err(var: str, msg: str) -> None:
        out.append(Problem("error", var, msg))

    def warn(var: str, msg: str) -> None:
        out.append(Problem("warning", var, msg))

    is_live = s.app.mode == "live" if live is None else live

    # ── tokens ──
    tokens = {
        "TRADING_API_TOKEN": s.api.token.get_secret_value(),
        "TRADING_API_CONTROL_TOKEN": s.api.control_token.get_secret_value(),
        "TRADING_API_FUNDING_TOKEN": s.api.funding_token.get_secret_value(),
    }
    set_tokens = {k: v for k, v in tokens.items() if v}
    for k, v in set_tokens.items():
        if len(v) < MIN_TOKEN:
            err(k, f"must be at least {MIN_TOKEN} characters (trading-ai mobile-token)")
    names = list(set_tokens)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            if secrets.compare_digest(set_tokens[a], set_tokens[b]):
                err(b, f"must be different from {a}")
    if not tokens["TRADING_API_TOKEN"] and (tokens["TRADING_API_CONTROL_TOKEN"]
                                            or tokens["TRADING_API_FUNDING_TOKEN"]):
        err("TRADING_API_TOKEN", "is empty but control/funding tokens are set; "
            "the phone API needs the read token first")
    funding_tuned = any(k.startswith("TRADING_FUNDING_MAX") and v.strip()
                        for k, v in s.env.items())
    if funding_tuned and not tokens["TRADING_API_FUNDING_TOKEN"]:
        err("TRADING_API_FUNDING_TOKEN", "funding limits are set but there is no funding "
            "token, so deposits/withdrawals from the phone are off")

    # ── bind addresses ──
    if not _private_host(s.api.host):
        err("TRADING_API_HOST", f"{s.api.host!r} is not loopback or a Tailscale address; "
            "the API refuses to start. Use 127.0.0.1 with `tailscale serve`")
    if not _private_host(s.dashboard.host):
        if not s.dashboard.password.get_secret_value():
            err("DASHBOARD_HOST", f"{s.dashboard.host!r} exposes the dashboard to the network "
                "without TRADING_DASHBOARD_PASSWORD")
        else:
            warn("DASHBOARD_HOST", f"{s.dashboard.host!r} exposes the dashboard beyond this "
                 "machine; prefer 127.0.0.1 behind Tailscale")
    pw = s.dashboard.password.get_secret_value()
    if pw and len(pw) < MIN_DASHBOARD_PASSWORD:
        err("TRADING_DASHBOARD_PASSWORD", f"must be at least {MIN_DASHBOARD_PASSWORD} characters")

    # ── broker and live mode ──
    if s.app.broker == "alpaca" or is_live:
        for k, sec in (("ALPACA_API_KEY", s.alpaca.api_key),
                       ("ALPACA_SECRET_KEY", s.alpaca.secret_key)):
            if PLACEHOLDER.match(sec.get_secret_value()):
                err(k, "is not set (needed for the Alpaca broker)")
    if is_live:
        if s.app.broker != "alpaca" and live is None:
            err("TRADING_AI_BROKER", "live mode needs TRADING_AI_BROKER=alpaca")
        if "paper-api" in s.alpaca.base_url:
            err("ALPACA_BASE_URL", "live mode but the URL points at the paper API")
        if s.app.confirm_live != LIVE_CONFIRM:
            err("TRADING_AI_CONFIRM_LIVE", f"unattended live start needs {LIVE_CONFIRM}")
    elif "paper-api" not in s.alpaca.base_url and s.alpaca.base_url.startswith("https://api."):
        warn("ALPACA_BASE_URL", "points at the LIVE API while TRADING_AI_MODE=paper")

    # ── database ──
    db = s.app.database_url.get_secret_value()
    if db.startswith("postgres") and ":password@" in db:
        err("TRADING_AI_DATABASE_URL", "still uses the example password 'password'")

    # ── limits ──
    lim = s.limits
    for var, ceiling in HARD_MAXIMA.items():
        field = var.removeprefix("TRADING_LIMIT_").lower()
        value = getattr(lim, field, None) if var.startswith("TRADING_LIMIT_") else None
        # TradingLimits clamps to the risk envelope, so look at what was typed:
        # a typo should still be reported, not silently replaced.
        raw = s.env.get(var, "").strip()
        if raw and value is not None:
            value = float(raw)
        if var == "TRADING_PORTFOLIO_MAX_GROSS" and s.portfolio is not None:
            value = s.portfolio.constraints.max_gross
        if value is not None and value > ceiling:
            err(var, f"{value:g} is looser than the hard maximum {ceiling:g}")
    if lim.max_order_value > lim.max_position_value:
        err("TRADING_LIMIT_MAX_ORDER_VALUE", "is larger than TRADING_LIMIT_MAX_POSITION_VALUE, "
            "so one order could exceed the position limit")
    if lim.daily_loss_limit_pct > lim.max_drawdown_pct:
        warn("TRADING_LIMIT_DAILY_LOSS_LIMIT_PCT", "is larger than the drawdown limit, so the "
             "drawdown breaker always trips first")
    ex = s.exits
    if ex.default_stop_pct is not None and ex.default_stop_pct > lim.max_drawdown_pct:
        warn("TRADING_EXIT_DEFAULT_STOP_PCT", "is wider than TRADING_LIMIT_MAX_DRAWDOWN_PCT")

    # ── funding ──
    fl = s.funding
    if fl.max_withdrawal_cents > fl.max_daily_withdrawal_cents:
        err("TRADING_FUNDING_MAX_WITHDRAWAL", "is larger than "
            "TRADING_FUNDING_MAX_DAILY_WITHDRAWAL, so the per-transfer cap can never be reached")
    if fl.cooling_off_hours < MIN_COOLING_OFF_HOURS:
        err("TRADING_FUNDING_COOLING_OFF_HOURS", f"{fl.cooling_off_hours:g} h is below the "
            f"minimum {MIN_COOLING_OFF_HOURS:g} h that protects a new bank account")
    if fl.max_pending < 1:
        err("TRADING_FUNDING_MAX_PENDING", "must be at least 1")

    # ── production hygiene ──
    if s.app.env == "production" and s.env.get("DASHBOARD_DEBUG", "").lower() in ("1", "true"):
        err("DASHBOARD_DEBUG", "must be off in production (it runs a code console)")

    # ── the .env file itself ──
    real_secret = any(not PLACEHOLDER.match(s.env.get(n, "").strip())
                      for n in SECRET_NAMES - {"TRADING_AI_DATABASE_URL"})
    if (env_file is not None and real_secret and env_file.exists()
            and env_file_too_open(env_file)):
        err(str(env_file), f"is readable by other users. Run: chmod 600 {env_file}")
    return out
