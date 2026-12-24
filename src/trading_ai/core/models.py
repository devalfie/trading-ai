"""
trading_ai.core.models
======================
Immutable, type-safe data classes shared across the entire system.

All domain objects are frozen dataclasses (slots=True for memory efficiency)
so they can be safely shared across threads and queued without copying.

Hierarchy
---------
TimeFrame  ─── Bar  ─── MarketData (multi-TF snapshot)
OrderSide       │
OrderType       └── Signal ─── Order ─── Fill ─── Trade
OrderStatus
MarketRegime ── PortfolioSnapshot ── PerformanceMetrics
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

# ══════════════════════════════════════════════════════════════
#  Enumerations
# ══════════════════════════════════════════════════════════════

class TimeFrame(str, Enum):
    """Canonical timeframe identifiers understood by all data providers."""
    M1   = "1m"
    M5   = "5m"
    M15  = "15m"
    M30  = "30m"
    H1   = "1h"
    H4   = "4h"
    D1   = "1d"
    W1   = "1w"
    MN1  = "1M"

    @property
    def seconds(self) -> int:
        """Duration in seconds (approximate for weekly/monthly)."""
        _map = {
            "1m": 60, "5m": 300, "15m": 900, "30m": 1800,
            "1h": 3600, "4h": 14400, "1d": 86400,
            "1w": 604800, "1M": 2592000,
        }
        return _map[self.value]


class AssetClass(str, Enum):
    """High-level asset classification."""
    STOCK      = "stock"
    ETF        = "etf"
    FOREX      = "forex"
    CRYPTO     = "crypto"
    COMMODITY  = "commodity"
    INDEX      = "index"
    FUTURE     = "future"
    OPTION     = "option"


class OrderSide(str, Enum):
    BUY  = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    MARKET      = "market"
    LIMIT       = "limit"
    STOP        = "stop"
    STOP_LIMIT  = "stop_limit"
    TRAILING_STOP = "trailing_stop"


class OrderStatus(str, Enum):
    PENDING    = "pending"
    SUBMITTED  = "submitted"
    PARTIAL    = "partial"
    FILLED     = "filled"
    CANCELLED  = "cancelled"
    REJECTED   = "rejected"
    EXPIRED    = "expired"


class SignalDirection(str, Enum):
    LONG    = "long"
    SHORT   = "short"
    NEUTRAL = "neutral"
    CLOSE   = "close"       # explicit close of existing position


class MarketRegime(str, Enum):
    """Macro market environment, updated periodically by regime detector."""
    TRENDING_BULL  = "trending_bull"
    TRENDING_BEAR  = "trending_bear"
    SIDEWAYS       = "sideways"
    HIGH_VOLATILITY = "high_volatility"
    LOW_VOLATILITY  = "low_volatility"
    UNKNOWN        = "unknown"


class TradeStatus(str, Enum):
    OPEN   = "open"
    CLOSED = "closed"


# ══════════════════════════════════════════════════════════════
#  Market Data
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class Bar:
    """
    A single OHLCV bar — the atomic unit of market data.

    Attributes
    ----------
    symbol    : Ticker symbol (e.g. "AAPL", "BTC/USD")
    timeframe : Bar resolution
    timestamp : Bar open timestamp (UTC)
    open, high, low, close : Price data
    volume    : Trade volume
    vwap      : Volume-weighted average price (optional)
    trades    : Number of trades in bar (optional)
    """
    symbol:    str
    timeframe: TimeFrame
    timestamp: datetime
    open:      float
    high:      float
    low:       float
    close:     float
    volume:    float
    vwap:      float | None = None
    trades:    int | None   = None

    @property
    def mid(self) -> float:
        return (self.high + self.low) / 2.0

    @property
    def range(self) -> float:
        return self.high - self.low

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def is_bullish(self) -> bool:
        return self.close >= self.open


# ══════════════════════════════════════════════════════════════
#  Signals
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class SignalComponent:
    """
    A single indicator or model contribution to a composite signal.

    Example
    -------
    SignalComponent("RSI", SignalDirection.LONG, 0.7, "RSI=28 (oversold)")
    """
    source:     str               # "RSI", "MACD", "XGBoost", "Sentiment"
    direction:  SignalDirection
    confidence: float             # 0–1
    rationale:  str               # human-readable explanation
    source_key: str = ""          # stable short key for adaptive weight tracking
                                   # (e.g. "trend", "ml_ensemble") — distinct from
                                   # `source`, which may contain dynamic display text


@dataclass(frozen=True, slots=True)
class Signal:
    """
    Composite trading signal produced by the decision engine.

    The signal aggregates contributions from technical indicators,
    ML models, sentiment analysis, and market-regime filters.

    Attributes
    ----------
    signal_id   : Unique identifier
    symbol      : Target instrument
    direction   : Aggregated direction (LONG / SHORT / NEUTRAL / CLOSE)
    confidence  : Weighted composite confidence, 0–1
    components  : Individual signal sources that contributed
    regime      : Market regime at time of signal
    risk_reward : Estimated risk/reward ratio
    stop_loss   : Suggested stop-loss price
    take_profit : Suggested take-profit price
    expires_at  : Signal expiry (auto-cancel after this time)
    metadata    : Arbitrary extra context
    """
    symbol:      str
    direction:   SignalDirection
    confidence:  float
    components:  tuple[SignalComponent, ...]
    regime:      MarketRegime
    timestamp:   datetime
    signal_id:   str              = field(default_factory=lambda: str(uuid.uuid4()))
    risk_reward: float | None     = None
    stop_loss:   float | None     = None
    take_profit: float | None     = None
    entry_price: float | None     = None
    expires_at:  datetime | None  = None
    metadata:    dict[str, Any]   = field(default_factory=dict)

    @property
    def is_actionable(self) -> bool:
        return self.direction not in (SignalDirection.NEUTRAL,)

    def explain(self) -> str:
        """Human-readable signal explanation (AI explainability output)."""
        lines = [
            f"{'🟢 BUY' if self.direction == SignalDirection.LONG else '🔴 SELL' if self.direction == SignalDirection.SHORT else '⬛ CLOSE'} {self.symbol}",
            f"Confidence : {self.confidence:.0%}",
            f"Regime     : {self.regime.value.replace('_', ' ').title()}",
        ]
        if self.risk_reward:
            lines.append(f"Risk/Reward: {self.risk_reward:.1f}:1")
        if self.stop_loss:
            lines.append(f"Stop Loss  : {self.stop_loss:.4f}")
        if self.take_profit:
            lines.append(f"Take Profit: {self.take_profit:.4f}")
        lines.append("\nContributing signals:")
        for c in self.components:
            arrow = "↑" if c.direction == SignalDirection.LONG else "↓" if c.direction == SignalDirection.SHORT else "→"
            lines.append(f"  {arrow} [{c.confidence:.0%}] {c.source}: {c.rationale}")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════
#  Orders & Fills
# ══════════════════════════════════════════════════════════════

@dataclass(slots=True)
class Order:
    """
    A mutable order object — starts as PENDING and transitions through
    the order lifecycle as the broker processes it.
    """
    symbol:       str
    side:         OrderSide
    quantity:     float
    order_type:   OrderType          = OrderType.MARKET
    limit_price:  float | None       = None
    stop_price:   float | None       = None
    time_in_force: str               = "day"   # day | gtc | ioc | fok
    status:       OrderStatus        = OrderStatus.PENDING
    order_id:     str                = field(default_factory=lambda: str(uuid.uuid4()))
    client_id:    str | None         = None    # our internal reference
    signal_id:    str | None         = None    # originating signal
    strategy_id:  str | None         = None    # strategy that produced the signal
    submitted_at: datetime | None    = None
    filled_at:    datetime | None    = None
    filled_qty:   float              = 0.0
    filled_price: float | None       = None
    commission:   float              = 0.0
    slippage:     float              = 0.0
    notes:        str                = ""
    # Protective exit levels for the position this order opens. Enforced by
    # the engine's ExitManager every cycle (brokers don't receive them).
    stop_loss:    float | None       = None
    take_profit:  float | None       = None
    broker_exits: bool               = False   # broker holds the stop/target (bracket order)
    # The price the engine had when it decided; read by execution/cost_log.py.
    expected_price: float | None     = None

    @property
    def is_complete(self) -> bool:
        return self.status in (OrderStatus.FILLED, OrderStatus.CANCELLED,
                               OrderStatus.REJECTED, OrderStatus.EXPIRED)

    @property
    def remaining_qty(self) -> float:
        return self.quantity - self.filled_qty


@dataclass(frozen=True, slots=True)
class Fill:
    """Immutable record of a single order fill (may be partial)."""
    order_id:   str
    symbol:     str
    side:       OrderSide
    quantity:   float
    price:      float
    commission: float
    timestamp:  datetime
    fill_id:    str = field(default_factory=lambda: str(uuid.uuid4()))

    @property
    def gross_value(self) -> float:
        return self.quantity * self.price

    @property
    def net_value(self) -> float:
        multiplier = -1.0 if self.side == OrderSide.BUY else 1.0
        return self.gross_value * multiplier - self.commission


# ══════════════════════════════════════════════════════════════
#  Positions & Trades
# ══════════════════════════════════════════════════════════════

@dataclass(slots=True)
class Position:
    """
    A live open position — updated as fills arrive.

    Tracks average entry price, unrealised PnL, and stop/target levels.
    """
    symbol:         str
    side:           OrderSide
    quantity:       float
    avg_entry_price: float
    asset_class:    AssetClass       = AssetClass.STOCK
    stop_loss:      float | None     = None
    take_profit:    float | None     = None
    trailing_stop:  float | None     = None    # distance in price units
    opened_at:      datetime | None  = None
    signal_id:      str | None       = None
    last_price:     float | None     = None    # updated from live feed

    @property
    def market_value(self) -> float:
        price = self.last_price or self.avg_entry_price
        return self.quantity * price

    @property
    def cost_basis(self) -> float:
        return self.quantity * self.avg_entry_price

    @property
    def unrealised_pnl(self) -> float:
        if self.last_price is None:
            return 0.0
        if self.side == OrderSide.BUY:
            return (self.last_price - self.avg_entry_price) * self.quantity
        return (self.avg_entry_price - self.last_price) * self.quantity

    @property
    def unrealised_pnl_pct(self) -> float:
        if self.cost_basis == 0:
            return 0.0
        return self.unrealised_pnl / self.cost_basis


@dataclass(frozen=True, slots=True)
class Trade:
    """Immutable completed trade record written to the trade log."""
    trade_id:      str
    symbol:        str
    side:          OrderSide
    quantity:      float
    entry_price:   float
    exit_price:    float
    entry_time:    datetime
    exit_time:     datetime
    commission:    float
    slippage:      float
    signal_id:     str | None  = None
    strategy:      str | None  = None
    notes:         str         = ""

    @property
    def gross_pnl(self) -> float:
        if self.side == OrderSide.BUY:
            return (self.exit_price - self.entry_price) * self.quantity
        return (self.entry_price - self.exit_price) * self.quantity

    @property
    def net_pnl(self) -> float:
        return self.gross_pnl - self.commission - self.slippage

    @property
    def pnl_pct(self) -> float:
        cost = self.entry_price * self.quantity
        return self.net_pnl / cost if cost else 0.0

    @property
    def holding_seconds(self) -> float:
        return (self.exit_time - self.entry_time).total_seconds()

    @property
    def is_winner(self) -> bool:
        return self.net_pnl > 0


# ══════════════════════════════════════════════════════════════
#  Portfolio
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """
    Point-in-time portfolio state — immutable, used for reporting
    and for passing to the risk manager without mutation risk.
    """
    timestamp:          datetime
    cash:               float
    equity:             float          # cash + market value of positions
    positions:          tuple[Position, ...]
    open_orders:        tuple[Order, ...]
    total_pnl:          float          # realised + unrealised
    daily_pnl:          float
    weekly_pnl:         float
    max_drawdown:       float          # peak-to-trough since inception
    current_drawdown:   float          # current peak-to-trough
    drawdown_from_high: float = 0.0    # below the highest equity ever; Resume keeps it

    @property
    def exposure(self) -> float:
        """Total long+short notional as fraction of equity."""
        total_notional = sum(p.market_value for p in self.positions)
        return total_notional / self.equity if self.equity else 0.0

    @property
    def position_count(self) -> int:
        return len(self.positions)


# ══════════════════════════════════════════════════════════════
#  Performance Metrics
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class PerformanceMetrics:
    """
    Comprehensive performance statistics for a backtest or live run.
    Populated by backtesting.metrics.MetricsCalculator.
    """
    # Returns
    total_return:      float    # total % return
    cagr:              float    # compound annual growth rate
    annual_return:     float    # annualised arithmetic return

    # Risk
    max_drawdown:      float    # maximum peak-to-trough
    avg_drawdown:      float
    volatility:        float    # annualised standard deviation of returns

    # Risk-adjusted
    sharpe_ratio:      float
    sortino_ratio:     float
    calmar_ratio:      float
    omega_ratio:       float

    # Trade stats
    total_trades:      int
    win_rate:          float
    profit_factor:     float    # gross profit / gross loss
    avg_win:           float
    avg_loss:          float
    expectancy:        float    # avg trade PnL in currency
    avg_holding_bars:  float

    # Extra
    best_trade:        float
    worst_trade:       float
    avg_trade_pnl:     float

    def summary(self) -> str:
        return (
            f"Total Return: {self.total_return:.2%}  |  "
            f"CAGR: {self.cagr:.2%}  |  "
            f"Sharpe: {self.sharpe_ratio:.2f}  |  "
            f"Sortino: {self.sortino_ratio:.2f}  |  "
            f"Max DD: {self.max_drawdown:.2%}  |  "
            f"Win Rate: {self.win_rate:.1%}  |  "
            f"Profit Factor: {self.profit_factor:.2f}"
        )


# ══════════════════════════════════════════════════════════════
#  Risk Config
# ══════════════════════════════════════════════════════════════

@dataclass(frozen=True, slots=True)
class RiskParameters:
    """
    Immutable risk configuration injected into RiskManager.
    Sourced from environment variables / YAML config.
    """
    max_daily_loss_pct:       float = 0.02    # 2 %
    max_weekly_loss_pct:      float = 0.05    # 5 %
    max_position_size_pct:    float = 0.075   # 7.5 % of equity per trade
    max_portfolio_exposure:   float = 0.80    # 80 % total notional
    max_correlation:          float = 0.70    # max pair correlation
    max_leverage:             float = 2.0
    max_open_positions:       int   = 20
    default_atr_multiplier:   float = 2.0     # stop-loss width in ATRs
    kelly_fraction:           float = 0.25    # fraction of Kelly to use
    min_risk_reward:          float = 1.5     # minimum R:R to take trade
    min_confidence:           float = 0.55    # minimum signal confidence
