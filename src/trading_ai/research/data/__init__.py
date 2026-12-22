"""Real daily prices for backtests: broad ETFs and point-in-time S&P 500 stocks.

The prices themselves are not in this public repository (see ``docs/price-corpus.md``).
``manifest.json`` pins every file by SHA-256 and every source by commit.
"""

from trading_ai.research.data.loader import (
    CorpusError,
    CorpusMissingError,
    Universe,
    VaultLockedError,
    corpus_dir,
    load,
    load_vault,
    universe,
)

__all__ = ["CorpusError", "CorpusMissingError", "Universe", "VaultLockedError", "corpus_dir", "load",
           "load_vault", "universe"]
