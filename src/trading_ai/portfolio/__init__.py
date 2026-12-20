"""Portfolio construction and cross-symbol risk (phase 2 WS3).

* :mod:`risk_model`   EWMA covariance, portfolio vol, VaR/ES, beta.
* :mod:`constraints`  per-symbol / sector / correlation-cluster / gross / net caps.
* :mod:`allocator`    strategy intents → target weights (inverse-vol, vol target, Kelly cap).
* :mod:`rebalancer`   target weights − current book → orders (no-trade band, turnover cap).
* :mod:`overlay`      one-order review against the whole book, for the live engine.
"""

from trading_ai.portfolio.allocator import Allocation, Allocator, TradeStats
from trading_ai.portfolio.constraints import PortfolioConstraints, SectorMap, correlation_clusters
from trading_ai.portfolio.overlay import OverlayResult, PortfolioRiskOverlay
from trading_ai.portfolio.rebalancer import RebalanceOrder, Rebalancer, current_weights
from trading_ai.portfolio.risk_model import RiskModel, ewma_covariance, returns_from_bars

__all__ = [
    "Allocation", "Allocator", "OverlayResult", "PortfolioConstraints", "PortfolioRiskOverlay",
    "RebalanceOrder", "Rebalancer", "RiskModel", "SectorMap", "TradeStats",
    "correlation_clusters", "current_weights", "ewma_covariance", "returns_from_bars",
]
