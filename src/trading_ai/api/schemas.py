"""
trading_ai.api.schemas
======================
JSON shapes served to the phone app. These follow the contract in
docs/mobile-api.md; clients must ignore fields they don't know, so new
fields can be added without breaking the app.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import BaseModel, field_serializer

from trading_ai.brokers.base import AccountInfo
from trading_ai.core.models import PortfolioSnapshot, Position, Trade
from trading_ai.data.fx import Rate


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)  # engine timestamps are UTC
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class _UtcModel(BaseModel):
    @field_serializer("*", when_used="json")
    def _ser(self, v: object) -> object:
        return _iso_utc(v) if isinstance(v, datetime) else v


class PoundsOut(BaseModel):
    """Approximate pounds at one day's exchange rate. For display only."""

    rate: float                 # dollars per pound
    rate_date: str              # YYYY-MM-DD
    equity: float
    cash: float
    total_pnl: float            # today's rate, so it ignores currency moves since the start


class AccountOut(_UtcModel):
    account_id: str
    currency: str
    cash: float
    equity: float
    buying_power: float
    total_pnl: float
    daily_pnl: float
    weekly_pnl: float
    unrealised_pnl: float
    current_drawdown: float
    max_drawdown: float
    open_positions: int
    mode: Literal["paper", "live"]
    as_of: datetime
    gbp: PoundsOut | None = None    # absent for non-dollar accounts or with no recent rate

    @classmethod
    def build(cls, acct: AccountInfo, snap: PortfolioSnapshot, paper: bool,
              rate: Rate | None = None) -> AccountOut:
        gbp = None
        if rate is not None and acct.currency == "USD":
            gbp = PoundsOut(rate=round(rate.dollars_per_pound, 4), rate_date=rate.day.isoformat(),
                            equity=round(rate.pounds(acct.equity), 2),
                            cash=round(rate.pounds(acct.cash), 2),
                            total_pnl=round(rate.pounds(snap.total_pnl), 2))
        return cls(
            gbp=gbp,
            account_id=acct.account_id,
            currency=acct.currency,
            cash=acct.cash,
            equity=acct.equity,
            buying_power=acct.buying_power,
            total_pnl=snap.total_pnl,
            daily_pnl=snap.daily_pnl,
            weekly_pnl=snap.weekly_pnl,
            unrealised_pnl=sum(p.unrealised_pnl for p in snap.positions),
            current_drawdown=snap.current_drawdown,
            max_drawdown=snap.max_drawdown,
            open_positions=snap.position_count,
            mode="paper" if paper else "live",
            as_of=snap.timestamp,
        )


class PositionOut(_UtcModel):
    symbol: str
    side: str
    quantity: float
    avg_entry_price: float
    last_price: float | None
    market_value: float
    unrealised_pnl: float
    unrealised_pnl_pct: float
    stop_loss: float | None
    take_profit: float | None
    opened_at: datetime | None
    # v1.5: a stop order for this position is resting at the broker (False if unknown)
    broker_stop: bool = False
    # Shares whose stop at the broker still works after today. Less than the
    # quantity means only partly protected while the engine is off.
    lasting_stop_quantity: float = 0.0
    # held by the monthly fund mix (the sleeve), not bought on a signal
    sleeve: bool = False

    @classmethod
    def build(cls, p: Position) -> PositionOut:
        return cls(
            symbol=p.symbol,
            side=p.side.value,
            quantity=p.quantity,
            avg_entry_price=p.avg_entry_price,
            last_price=p.last_price,
            market_value=p.market_value,
            unrealised_pnl=p.unrealised_pnl,
            unrealised_pnl_pct=p.unrealised_pnl_pct,
            stop_loss=p.stop_loss,
            take_profit=p.take_profit,
            opened_at=p.opened_at,
        )

    @classmethod
    def from_row(cls, r: dict[str, Any]) -> PositionOut:
        """A stored ``positions`` row (another account's last engine sync)."""
        qty = float(r["quantity"])
        entry = float(r["avg_entry_price"])
        last = float(r["last_price"]) if r.get("last_price") is not None else None
        value = float(r["market_value"]) if r.get("market_value") is not None \
            else qty * (last if last is not None else entry)
        upnl = float(r["unrealised_pnl"]) if r.get("unrealised_pnl") is not None else 0.0
        cost = qty * entry
        return cls(symbol=r["symbol"], side=r["side"], quantity=qty, avg_entry_price=entry,
                   last_price=last, market_value=value, unrealised_pnl=upnl,
                   unrealised_pnl_pct=upnl / cost if cost else 0.0,
                   stop_loss=None, take_profit=None, opened_at=r.get("opened_at"))


class TradeOut(_UtcModel):
    trade_id: str
    symbol: str
    side: str
    quantity: float
    entry_price: float
    exit_price: float
    entry_time: datetime
    exit_time: datetime
    commission: float
    net_pnl: float
    pnl_pct: float
    strategy: str | None
    explanation_id: str | None = None   # non-null: GET /trades/{trade_id}/explanation

    @classmethod
    def build(cls, t: Trade, explanation_id: str | None = None) -> TradeOut:
        return cls(
            trade_id=t.trade_id,
            symbol=t.symbol,
            side=t.side.value,
            quantity=t.quantity,
            entry_price=t.entry_price,
            exit_price=t.exit_price,
            entry_time=t.entry_time,
            exit_time=t.exit_time,
            commission=t.commission,
            net_pnl=t.net_pnl,
            pnl_pct=t.pnl_pct,
            strategy=t.strategy,
            explanation_id=explanation_id,
        )


class TradePage(BaseModel):
    items: list[TradeOut]
    next_cursor: str | None


class StatusOut(_UtcModel):
    paused: bool
    pause_reason: str | None
    paused_at: datetime | None
    risk_halted: bool
    mode: Literal["paper", "live"]
    symbols: list[str]
    controls_enabled: bool
    as_of: datetime
    # None = no reconciliation running (e.g. --no-db)
    reconciliation_ok: bool | None = None
    reconciliation_issues: list[str] = []
    # v1.5: the fixed floor below the account's high. Resume never lifts it.
    drawdown_from_high: float | None = None
    drawdown_floor: float | None = None
    floor_blocked: bool = False


class PauseIn(BaseModel):
    reason: str = "paused from phone"


class KillIn(BaseModel):
    """Kill switch body. `confirm` must be exactly "KILL" so a stray tap can't fire it."""
    confirm: str
    reason: str = "kill switch from phone"


class NoticeOut(BaseModel):
    """One thing the owner should know, already in plain words."""
    key: str
    level: Literal["info", "warning"]
    title: str
    detail: str


class RealMoneyOut(BaseModel):
    locked: bool
    reasons: list[str]


class NoticesOut(_UtcModel):
    notices: list[NoticeOut]
    real_money: RealMoneyOut | None = None      # absent without a database
    as_of: datetime


class RejectionOut(_UtcModel):
    at: datetime
    symbol: str
    side: str
    quantity: float
    check: str
    reason: str


class BreakerOut(_UtcModel):
    tripped: bool
    reason: str | None
    tripped_at: datetime | None
    daily_loss_pct: float
    drawdown_pct: float
    day_start_equity: float | None
    peak_equity: float | None


class RiskOut(_UtcModel):
    limits: dict[str, object]
    orders_last_minute: int
    orders_today: int
    gross_exposure: float
    # What a sudden overnight fall of ``overnight_gap_drop`` would cost the current
    # holdings: stops cannot sell while the market is shut.
    overnight_gap_drop: float
    overnight_gap_loss: float
    overnight_gap_loss_pct: float
    circuit_breaker: BreakerOut
    recent_rejections: list[RejectionOut]
    as_of: datetime


class EquityPoint(_UtcModel):
    t: datetime
    equity: float
    cash: float


class EquityOut(_UtcModel):
    range: str
    points: list[EquityPoint]
    as_of: datetime


class DailyPnlOut(BaseModel):
    date: str
    start_equity: float
    end_equity: float
    net_flows: float
    pnl: float
    pnl_pct: float
    realised_pnl: float
    trades: int
    interest: float = 0.0       # earned on idle cash; not part of pnl


class ExposureOut(BaseModel):
    symbol: str
    market_value: float
    pct_of_equity: float


class PerformanceOut(_UtcModel):
    range: str
    start_equity: float | None
    end_equity: float | None
    net_deposits: float
    total_pnl: float
    total_return: float
    realised_pnl: float
    trades: int
    sleeve_trades: int = 0
    sleeve_realised_pnl: float = 0.0
    win_rate: float
    avg_win: float
    avg_loss: float
    profit_factor: float | None
    expectancy: float
    best_trade: float | None
    worst_trade: float | None
    max_drawdown: float
    sharpe: float | None
    sortino: float | None
    days: int
    exposure: list[ExposureOut]
    interest: float = 0.0       # earned on idle cash; not part of total_pnl
    as_of: datetime


class ActivityOut(_UtcModel):
    id: int
    at: datetime
    kind: str
    level: str
    message: str
    symbol: str | None
    explanation_id: str | None = None   # non-null: GET /orders/{explanation_id}/explanation


class BankAccountOut(_UtcModel):
    account_id: str
    label: str
    last4: str
    withdrawals_allowed_from: datetime


class FundingSummaryOut(_UtcModel):
    currency: str
    provider: str
    manual_url: str | None
    transfers_enabled: bool
    available_to_withdraw: float
    pending_deposits: float
    pending_withdrawals: float
    net_deposited: float
    withdrawn_today: float
    limits: dict[str, float | int]
    accounts: list[BankAccountOut]
    as_of: datetime


class TransferOut(_UtcModel):
    transfer_id: str
    direction: str
    amount: float
    currency: str
    bank_account_id: str
    status: str
    created_at: datetime
    updated_at: datetime
    confirm_by: datetime | None
    provider: str
    failure_reason: str | None
    settled_by: str | None = None            # manual | auto
    matched_activity_id: str | None = None   # broker cash activity that settled it

    @classmethod
    def build(cls, t: Any) -> TransferOut:
        return cls(transfer_id=t.transfer_id, direction=t.direction.value,
                   amount=t.amount_cents / 100.0, currency=t.currency,
                   bank_account_id=t.bank_account_id, status=t.status.value,
                   created_at=t.created_at, updated_at=t.updated_at,
                   confirm_by=t.challenge_expires_at if t.status.value == "awaiting_confirmation"
                   else None,
                   provider=t.provider, failure_reason=t.failure_reason,
                   settled_by=getattr(t, "settled_by", None),
                   matched_activity_id=getattr(t, "matched_activity_id", None))


class TransferRequestIn(BaseModel):
    direction: Literal["deposit", "withdrawal"]
    amount: str                 # decimal string, e.g. "250.00" (no floats for money)
    bank_account_id: str
    idempotency_key: str


class TransferCreatedOut(BaseModel):
    transfer: TransferOut
    challenge: str              # send back with /confirm; shown once


class TransferConfirmIn(BaseModel):
    challenge: str
    amount: str                 # the amount typed again by the user


class ForwardComparisonOut(BaseModel):
    key: str                      # "cash", "fund" or "mix"
    label: str
    engine: float                 # total return over the record, in pounds (0.01 = 1%)
    other: float
    gap_low: float | None = None  # 95% interval of the yearly gap, engine minus other
    gap_high: float | None = None
    state: str                    # "too_early", "unclear", "ahead" or "behind"
    sentence: str


class ForwardPointOut(BaseModel):
    day: date                     # total returns since the record began, at this close
    engine: float
    cash: float
    fund: float
    mix: float


class ForwardOut(_UtcModel):
    # no_record, untrusted, too_early, no_trades, unclear, ahead or behind
    status: str
    headline: str
    detail: str
    days: int                     # market days judged
    min_days: int
    proof_days: int
    trades: int
    missed: int                   # market days with no record
    late: int                     # records written too late to count their orders
    chain_ok: bool
    sources: list[str] = []
    first: date | None = None
    last: date | None = None
    comparisons: list[ForwardComparisonOut] = []
    points: list[ForwardPointOut] = []
    as_of: datetime
