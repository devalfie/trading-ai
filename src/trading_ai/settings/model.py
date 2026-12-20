"""
``TradingSettings``: the whole configuration as one typed object.

The engine's sections keep their own ``from_env`` (``TradingLimits``,
``FundingLimits``, ``ExitConfig``, ...), so callers don't change and values
resolve exactly as before. This module composes them, adds typed models for
the variables that were read ad hoc (app, broker, API), and collects *every*
problem at once instead of failing on the first one.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from trading_ai.settings.registry import BY_NAME


class SettingsError(ValueError):
    """One or more variables are invalid. ``problems`` is ``[(var, message)]``."""

    def __init__(self, problems: list[tuple[str, str]]) -> None:
        self.problems = problems
        super().__init__("; ".join(f"{v}: {m}" for v, m in problems))


class _Section(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="ignore")


class AppSettings(_Section):
    env: Literal["development", "staging", "production"] = Field(
        "development", alias="TRADING_AI_ENV")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        "INFO", alias="TRADING_AI_LOG_LEVEL")
    broker: Literal["paper", "alpaca"] = Field("paper", alias="TRADING_AI_BROKER")
    mode: Literal["paper", "live"] = Field("paper", alias="TRADING_AI_MODE")
    confirm_live: str = Field("", alias="TRADING_AI_CONFIRM_LIVE")
    paper_book: str = Field("", alias="TRADING_AI_PAPER_BOOK")
    database_url: SecretStr = Field(SecretStr("sqlite:///data/trading.db"),
                                    alias="TRADING_AI_DATABASE_URL")
    data_provider: Literal["yfinance", "alpaca", "synthetic", "csv"] = Field(
        "yfinance", alias="TRADING_AI_DATA_PROVIDER")


class AlpacaSettings(_Section):
    api_key: SecretStr = Field(SecretStr(""), alias="ALPACA_API_KEY")
    secret_key: SecretStr = Field(SecretStr(""), alias="ALPACA_SECRET_KEY")
    base_url: str = Field("https://paper-api.alpaca.markets", alias="ALPACA_BASE_URL")
    data_feed: Literal["iex", "sip"] = Field("iex", alias="ALPACA_DATA_FEED")


class ApiSection(_Section):
    token: SecretStr = Field(SecretStr(""), alias="TRADING_API_TOKEN")
    control_token: SecretStr = Field(SecretStr(""), alias="TRADING_API_CONTROL_TOKEN")
    funding_token: SecretStr = Field(SecretStr(""), alias="TRADING_API_FUNDING_TOKEN")
    host: str = Field("127.0.0.1", alias="TRADING_API_HOST")
    port: int = Field(8765, ge=1, le=65535, alias="TRADING_API_PORT")
    public_url: str = Field("", alias="TRADING_API_PUBLIC_URL")


class DashboardSection(_Section):
    host: str = Field("127.0.0.1", alias="DASHBOARD_HOST")
    port: int = Field(8050, ge=1, le=65535, alias="DASHBOARD_PORT")
    password: SecretStr = Field(SecretStr(""), alias="TRADING_DASHBOARD_PASSWORD")


@dataclass(frozen=True)
class TradingSettings:
    app: AppSettings
    alpaca: AlpacaSettings
    api: ApiSection
    dashboard: DashboardSection
    # Engine sections, built by their own from_env (unchanged behaviour).
    limits: Any = None          # risk.limits.TradingLimits
    exits: Any = None           # engine.exits.ExitConfig
    funding: Any = None         # funding.models.FundingLimits
    matcher: Any = None         # funding.matcher.MatcherSettings
    security: Any = None        # api.security.SecuritySettings
    retention: Any = None       # storage.retention.RetentionPolicy
    portfolio: Any = None       # portfolio.overlay.PortfolioRiskOverlay | None (None = off)
    env: Mapping[str, str] = field(default_factory=dict, repr=False)

    def redacted(self) -> dict[str, Any]:
        """Effective configuration for display; secrets show as set/unset only."""
        out: dict[str, Any] = {}
        for name in ("app", "alpaca", "api", "dashboard"):
            sec: BaseModel = getattr(self, name)
            out[name] = {k: (("***" if v.get_secret_value() else "") if isinstance(v, SecretStr)
                             else v) for k, v in sec}
        for name in ("limits", "exits", "funding", "matcher", "security", "retention"):
            obj = getattr(self, name)
            d = obj.as_dict() if hasattr(obj, "as_dict") else dict(vars(obj))
            out[name] = {k: (sorted(v) if isinstance(v, frozenset) else v) for k, v in d.items()
                         if not k.startswith("_")}
        out["portfolio"] = "off" if self.portfolio is None else "on"
        return out


@contextlib.contextmanager
def _environ(env: Mapping[str, str]) -> Iterator[None]:
    """Some sections only read os.environ; give them ``env`` for the duration."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


# section → (builder, variable prefix used to name the culprit in errors)
def _engine_sections() -> dict[str, tuple[Any, str]]:
    from trading_ai.api.security import SecuritySettings
    from trading_ai.engine.exits import ExitConfig
    from trading_ai.funding.matcher import MatcherSettings
    from trading_ai.funding.models import FundingLimits
    from trading_ai.portfolio.overlay import PortfolioRiskOverlay
    from trading_ai.risk.limits import TradingLimits
    from trading_ai.storage.retention import RetentionPolicy
    return {
        "limits": (lambda e: TradingLimits.from_env(dict(e)), "TRADING_LIMIT_"),
        "exits": (lambda e: ExitConfig.from_env(dict(e)), "TRADING_EXIT_"),
        "funding": (lambda e: FundingLimits.from_env(dict(e)), "TRADING_FUNDING_"),
        "matcher": (lambda e: MatcherSettings.from_env(dict(e)), "TRADING_FUNDING_"),
        "security": (lambda e: SecuritySettings.from_env(), "TRADING_API_"),
        "retention": (lambda e: RetentionPolicy.from_env(dict(e)), "TRADING_RETENTION_"),
        "portfolio": (lambda e: PortfolioRiskOverlay.from_env(dict(e)), "TRADING_PORTFOLIO_"),
    }


def _culprit(env: Mapping[str, str], prefix: str, message: str) -> str:
    """Best guess at which variable an error is about: one named in the message,
    else the only one set with that prefix, else the prefix itself."""
    named = [k for k in env if k.startswith(prefix) and k in message]
    if named:
        return max(named, key=len)
    set_ = [k for k in env if k.startswith(prefix) and env[k].strip()]
    if len(set_) == 1:
        return set_[0]
    for k in set_:   # field name in the message, e.g. "max_order_value must be positive"
        if k[len(prefix):].lower() in message:
            return k
    return prefix + "*"


def load_settings(env: Mapping[str, str] | None = None) -> TradingSettings:
    """Build every section from ``env`` (default: os.environ). Raises
    ``SettingsError`` listing every invalid variable."""
    swap = env is not None
    env = dict(os.environ) if env is None else dict(env)
    problems: list[tuple[str, str]] = []
    present = {k: v for k, v in env.items() if k in BY_NAME and v.strip() != ""}

    def model(cls: type[_Section]) -> Any:
        try:
            return cls.model_validate(present)
        except ValidationError as exc:
            for err in exc.errors():
                var = str(err["loc"][0]) if err["loc"] else cls.__name__
                problems.append((var, err["msg"]))
            return cls()

    sections: dict[str, Any] = {
        "app": model(AppSettings), "alpaca": model(AlpacaSettings),
        "api": model(ApiSection), "dashboard": model(DashboardSection)}
    with _environ(env) if swap else contextlib.nullcontext():
        for name, (build, prefix) in _engine_sections().items():
            try:
                sections[name] = build(env)
            except (ValueError, TypeError, OSError) as exc:
                problems.append((_culprit(env, prefix, str(exc)), str(exc)))
    if problems:
        raise SettingsError(problems)
    return TradingSettings(**sections, env=env)

