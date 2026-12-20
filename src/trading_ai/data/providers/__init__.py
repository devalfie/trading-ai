"""Market-data providers. All return frames satisfying ``trading_ai.data.validation``."""

from trading_ai.data.providers.alpaca_provider import AlpacaDataProvider
from trading_ai.data.providers.base import DataProvider
from trading_ai.data.providers.csv_provider import CSVProvider
from trading_ai.data.providers.synthetic_provider import SyntheticProvider
from trading_ai.data.providers.yfinance_provider import YFinanceProvider

__all__ = [
    "DataProvider", "YFinanceProvider", "SyntheticProvider", "CSVProvider",
    "AlpacaDataProvider", "get_provider", "default_provider", "PROVIDERS",
]

PROVIDERS: dict[str, type[DataProvider]] = {
    "yfinance": YFinanceProvider,
    "yahoo": YFinanceProvider,
    "synthetic": SyntheticProvider,
    "csv": CSVProvider,
    "alpaca": AlpacaDataProvider,
}


def get_provider(name: str = "yfinance", **kwargs: object) -> DataProvider:
    """Build a provider by name: ``yfinance`` | ``alpaca`` | ``synthetic`` | ``csv``."""
    try:
        return PROVIDERS[name.lower()](**kwargs)  # type: ignore[arg-type]
    except KeyError:
        raise ValueError(f"Unknown data provider {name!r}; choose from {sorted(PROVIDERS)}") from None


def default_provider(**kwargs: object) -> DataProvider:
    """
    Provider chosen by the ``TRADING_AI_DATA_PROVIDER`` env var (default
    ``yfinance``). ``alpaca`` = real-time Alpaca data, ``synthetic`` = offline.
    Keyword args a provider does not accept are dropped.
    """
    import inspect
    import os

    name = os.environ.get("TRADING_AI_DATA_PROVIDER", "yfinance")
    cls = PROVIDERS.get(name.lower())
    if cls is None:
        raise ValueError(f"Unknown TRADING_AI_DATA_PROVIDER={name!r}; choose from {sorted(PROVIDERS)}")
    accepted = inspect.signature(cls).parameters
    return cls(**{k: v for k, v in kwargs.items() if k in accepted})  # type: ignore[arg-type]
