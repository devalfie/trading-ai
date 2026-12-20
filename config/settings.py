"""
config.settings
===============
Centralised configuration via pydantic-settings.
Values are read from environment variables (or .env) with sensible defaults.

Usage
-----
    from config.settings import get_settings
    cfg = get_settings()
    print(cfg.risk.max_daily_loss_pct)
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class BrokerConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="BROKER_", extra="ignore")
    name: str = "paper"
    alpaca_api_key: str = ""
    alpaca_secret_key: str = ""
    alpaca_base_url: str = "https://paper-api.alpaca.markets"
    binance_api_key: str = ""
    binance_secret_key: str = ""
    paper_initial_capital: float = 100_000.0


class DataConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DATA_", extra="ignore")
    primary_provider: str = "yfinance"
    cache_dir: Path = Path("data/cache")
    lookback_days: int = 365
    live_feed_retries: int = 5
    reconnect_delay_secs: float = 5.0


class RiskConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="RISK_", extra="ignore")
    max_daily_loss_pct: float = 0.02
    max_weekly_loss_pct: float = 0.05
    max_position_pct: float = 0.05
    max_portfolio_exposure: float = 0.80
    max_leverage: float = 2.0
    max_open_positions: int = 20
    max_correlation: float = 0.70
    kelly_fraction: float = 0.25
    min_risk_reward: float = 1.5
    min_confidence: float = 0.55
    atr_stop_multiplier: float = 2.0
    trailing_stop_pct: float = 0.03


class MLConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ML_", extra="ignore")
    model_dir: Path = Path("models/saved")
    lookback_bars: int = 100
    train_test_split: float = 0.8
    retrain_every_n_bars: int = 500
    ensemble_voting: Literal["soft", "hard", "weighted"] = "weighted"
    min_training_samples: int = 1000
    use_gpu: bool = False


class SentimentConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SENTIMENT_", extra="ignore")
    news_api_key: str = ""
    enabled: bool = False
    weight: float = 0.15


class DashboardConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DASHBOARD_", extra="ignore")
    host: str = "127.0.0.1"
    port: int = 8050
    refresh_interval_ms: int = 2000
    debug: bool = False


class Settings(BaseSettings):
    """Root settings — instantiated once and cached."""
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    log_level: str = "INFO"
    log_dir: Path = Path("logs")
    environment: Literal["development", "staging", "production"] = "development"
    paper_mode: bool = True

    broker: BrokerConfig = Field(default_factory=BrokerConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    ml: MLConfig = Field(default_factory=MLConfig)
    sentiment: SentimentConfig = Field(default_factory=SentimentConfig)
    dashboard: DashboardConfig = Field(default_factory=DashboardConfig)

    @field_validator("environment")
    @classmethod
    def validate_env(cls, v: str) -> str:
        if v == "production" and True:  # paper_mode check handled at runtime
            pass
        return v


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the singleton settings instance (cached after first call)."""
    return Settings()
