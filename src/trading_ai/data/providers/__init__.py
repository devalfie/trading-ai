"""Market-data providers. All return frames satisfying ``trading_ai.data.validation``."""

from trading_ai.data.providers.base import DataProvider
from trading_ai.data.providers.csv_provider import CSVProvider
from trading_ai.data.providers.synthetic_provider import SyntheticProvider
from trading_ai.data.providers.yfinance_provider import YFinanceProvider

__all__ = [
    "DataProvider", "YFinanceProvider", "SyntheticProvider", "CSVProvider",
    "get_provider", "default_provider",
]


def get_provider(name: str = "yfinance", **kwargs: object) -> DataProvider:
    """Build a provider by name: ``yfinance`` | ``synthetic`` | ``csv``."""
    providers: dict[str, type[DataProvider]] = {
        "yfinance": YFinanceProvider,
        "yahoo": YFinanceProvider,
        "synthetic": SyntheticProvider,
        "csv": CSVProvider,
    }
    try:
        return providers[name.lower()](**kwargs)  # type: ignore[arg-type]
    except KeyError:
        raise ValueError(f"Unknown data provider {name!r}; choose from {sorted(providers)}") from None


def default_provider(**kwargs: object) -> DataProvider:
    """
    Provider chosen by the ``TRADING_AI_DATA_PROVIDER`` env var (default
    ``yfinance``). Set it to ``synthetic`` to run every command offline.
    Keyword args a provider does not accept are dropped.
    """
    import inspect
    import os

    name = os.environ.get("TRADING_AI_DATA_PROVIDER", "yfinance")
    cls = {"yfinance": YFinanceProvider, "yahoo": YFinanceProvider,
           "synthetic": SyntheticProvider, "csv": CSVProvider}.get(name.lower())
    if cls is None:
        raise ValueError(f"Unknown TRADING_AI_DATA_PROVIDER={name!r}")
    accepted = inspect.signature(cls.__init__).parameters
    return cls(**{k: v for k, v in kwargs.items() if k in accepted})  # type: ignore[arg-type]
