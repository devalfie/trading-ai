"""
tests/e2e/harness.py
====================
A whole trading-ai deployment in one process, wired the same way as
``trading-ai run --paper-book NAME --with-api`` (see ``main.run``), but with:

* prices we control (``PriceFeed``: synthetic history plus scripted moves,
  shocks and gaps) instead of a market-data provider,
* a signal source we control (``ScriptedGenerator`` / ``RandomGenerator``)
  instead of the indicator ensemble, so tests can say "go long AAPL now",
* the phone API through FastAPI's ``TestClient`` instead of uvicorn,
* no sleeping: one call to ``Stack.cycle()`` is one pass of the run loop.

Everything else is the real code: PaperBroker, DecisionEngine (risk manager,
pre-trade gate, circuit breaker, exits), TradeRecorder on SQLite, Reconciler,
ExitStore, FundingService with the simulated provider, AuditLog, the API app
and its security middleware.

``check_invariants(stack)`` returns the list of broken system-wide rules; the
e2e tests and ``scripts/soak.py`` both call it after every step.

If ``main.run`` changes how it wires things, update ``Stack.__init__`` and
``Stack.cycle`` to match (they are a line-by-line mirror on purpose).
"""

from __future__ import annotations

import random
import time
import uuid
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from trading_ai.api.app import create_app
from trading_ai.api.config import ApiSettings
from trading_ai.api.devices import DeviceRegistry
from trading_ai.api.history import HistorySource
from trading_ai.brokers.paper import PaperBroker
from trading_ai.controls import BoundedLimits, LimitOverrideStore
from trading_ai.controls.bounded import apply_to_engine
from trading_ai.core.events import EventBus
from trading_ai.core.models import (
    MarketRegime,
    OrderSide,
    RiskParameters,
    Signal,
    SignalComponent,
    SignalDirection,
    TimeFrame,
)
from trading_ai.data.providers.synthetic_provider import SyntheticProvider
from trading_ai.engine.decision_engine import DecisionEngine, EngineConfig
from trading_ai.engine.exits import ExitConfig, ExitManager
from trading_ai.engine.reconciliation import Reconciler, signed_positions
from trading_ai.funding import (
    FundingLimits,
    FundingService,
    FundingStore,
    SimulatedProvider,
)
from trading_ai.funding import schema as funding_schema
from trading_ai.notify.webpush import PushStore
from trading_ai.risk.limits import TradingLimits
from trading_ai.runtime.lease import EngineLease, LeaseHeldError
from trading_ai.storage import StoredTradeSource, TradeRecorder, TradingStore, restore_paper_account
from trading_ai.storage import schema as storage_schema
from trading_ai.storage.audit import AuditLog
from trading_ai.storage.engine_state import EngineStateStore
from trading_ai.storage.events import EventStore
from trading_ai.storage.exits import ExitStore
from trading_ai.storage.explanations import ExplanationStore

# Test-only tokens (>= 32 chars, all different). Never real secrets.
READ_TOKEN = "e2e-read-token-" + "r" * 32
CONTROL_TOKEN = "e2e-control-token-" + "c" * 32
FUNDING_TOKEN = "e2e-funding-token-" + "f" * 32

TOL = 0.01  # money tolerance (one cent)


# ══════════════════════════════════════════════════════════════
#  Prices
# ══════════════════════════════════════════════════════════════

class PriceFeed:
    """
    Per-symbol OHLCV frames that grow by one bar per ``step``. History is
    seeded from ``SyntheticProvider`` so indicators (ATR sizing) have data.
    """

    def __init__(self, symbols: list[str], seed: int = 7, history_bars: int = 250,
                 timeframe: TimeFrame = TimeFrame.H1, bar_vol: float = 0.004) -> None:
        self.timeframe = timeframe
        self.bar_vol = bar_vol
        self.rng = np.random.default_rng(seed)
        provider = SyntheticProvider(seed=seed)
        end = datetime(2026, 12, 1, tzinfo=UTC)
        start = end - timedelta(seconds=timeframe.seconds * history_bars * 2)
        self.frames: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            df = provider.get_bars(sym, timeframe, start=start, end=end)
            self.frames[sym] = df.tail(history_bars).copy()

    def last(self, symbol: str) -> float:
        return float(self.frames[symbol]["close"].iloc[-1])

    def step(self, moves: dict[str, float] | None = None) -> dict[str, float]:
        """
        Add one bar to every symbol. ``moves`` forces a return for some
        symbols (e.g. ``{"AAPL": -0.08}`` is an 8% gap down); the rest move
        randomly. Returns the new closes.
        """
        moves = moves or {}
        out: dict[str, float] = {}
        for sym, df in self.frames.items():
            prev = float(df["close"].iloc[-1])
            ret = moves.get(sym, float(self.rng.normal(0.0, self.bar_vol)))
            close = max(prev * (1.0 + ret), 0.01)
            # A gap opens at the new level; a normal bar opens at the old close.
            open_ = close if sym in moves else prev
            span = abs(float(self.rng.normal(0.0, self.bar_vol * 0.5)))
            ts = df.index[-1] + pd.Timedelta(seconds=self.timeframe.seconds)
            bar = pd.DataFrame(
                {"open": [open_], "high": [max(open_, close) * (1 + span)],
                 "low": [min(open_, close) * (1 - span)], "close": [close],
                 "volume": [float(self.rng.lognormal(13.5, 0.4))]},
                index=pd.DatetimeIndex([ts]))
            self.frames[sym] = pd.concat([df.iloc[1:], bar])
            out[sym] = close
        return out


class _FeedProvider:
    """Market-data provider facade over a PriceFeed (for TradingService)."""

    def __init__(self, feed: PriceFeed) -> None:
        self.feed = feed

    def get_bars(self, symbol: str, timeframe: TimeFrame, start: Any = None,
                 end: Any = None, limit: int | None = None) -> pd.DataFrame:
        return self.feed.frames[symbol].copy()   # live providers return a fresh frame


# ══════════════════════════════════════════════════════════════
#  Signals
# ══════════════════════════════════════════════════════════════

def make_signal(symbol: str, direction: SignalDirection, price: float,
                confidence: float = 0.8, stop_pct: float = 0.03,
                reward_risk: float = 2.0) -> Signal:
    """A signal like SignalGenerator makes, with stop/target around ``price``."""
    sign = 1.0 if direction == SignalDirection.LONG else -1.0
    stop = price * (1 - sign * stop_pct)
    target = price * (1 + sign * stop_pct * reward_risk)
    return Signal(
        symbol=symbol, direction=direction, confidence=confidence,
        components=(SignalComponent("e2e", direction, confidence, "scripted"),),
        regime=MarketRegime.UNKNOWN, timestamp=datetime.now(UTC),
        risk_reward=reward_risk, stop_loss=stop, take_profit=target, entry_price=price,
    )


class ScriptedGenerator:
    """Stands in for SignalGenerator: emits queued directions, one per bar."""

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.queue: deque[tuple[SignalDirection, dict[str, Any]]] = deque()

    def push(self, direction: SignalDirection, **kw: Any) -> None:
        self.queue.append((direction, kw))

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Signal | None:
        if not self.queue:
            return None
        direction, kw = self.queue.popleft()
        return make_signal(self.symbol, direction, float(df_primary["close"].iloc[-1]), **kw)


class RandomGenerator:
    """Seeded random signals for soak runs."""

    def __init__(self, symbol: str, rng: random.Random, p_signal: float = 0.25,
                 allow_short: bool = False) -> None:
        self.symbol = symbol
        self.rng = rng
        self.p = p_signal
        self.directions = [SignalDirection.LONG]
        if allow_short:
            self.directions.append(SignalDirection.SHORT)

    def generate(self, df_primary: pd.DataFrame, **_: Any) -> Signal | None:
        if self.rng.random() >= self.p:
            return None
        return make_signal(self.symbol, self.rng.choice(self.directions),
                           float(df_primary["close"].iloc[-1]),
                           confidence=self.rng.uniform(0.6, 0.95),
                           stop_pct=self.rng.uniform(0.01, 0.05))


# ══════════════════════════════════════════════════════════════
#  The stack
# ══════════════════════════════════════════════════════════════

@dataclass
class StackConfig:
    symbols: list[str] = field(default_factory=lambda: ["AAPL", "MSFT"])
    capital: float = 100_000.0
    paper_book: str = "e2e"
    allow_short: bool = False
    limits: TradingLimits = field(default_factory=TradingLimits)
    # No 48h cooling-off: tests add a bank account and withdraw right away.
    funding_limits: FundingLimits = field(
        default_factory=lambda: FundingLimits(cooling_off_hours=0.0))
    exit_config: ExitConfig = field(default_factory=ExitConfig)
    # No wall-clock cooldown between signals: cycles run back-to-back.
    min_bars_between_signals: int = 0
    max_signals_per_day: int = 1_000_000
    security: bool = True
    # main.run uses interval * 3 + 300 seconds.
    heartbeat_max_age: float = 3 * 3600 + 300
    lease_ttl: float = 30.0
    lease_clock: Callable[[], float] = time.time
    # Drive cycles through runtime.TradingService.run_cycle, as main.run does
    # since PR 55. False = the old loop body (kept for the parity test).
    use_service: bool = True
    # Bounded phone limit controls (PR 74): ``limits`` are the .env ceilings.
    # main.run ticks them from a 30s thread; the harness ticks once per cycle.
    loosen_delay: timedelta = timedelta(hours=1)
    controls_clock: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    # DecisionEngine(clock=): None = wall clock, as main.run. Tests that cross
    # days or weeks (loss limits) pass a clock they move forward.
    engine_clock: Callable[[], datetime] | None = None
    # Shadow challengers {name: factory(symbol) -> generator}: main.run builds a
    # ShadowRecorder from TRADING_SHADOW_CHALLENGERS and hands it to the service.
    shadow_challengers: dict[str, Callable[[str], Any]] | None = None
    # Smart execution (TRADING_EXEC_MODE=smart): main.run wraps the broker right
    # after the recorder starts. ``exec_clock`` drives TWAP slices and time-outs;
    # ``exec_ticks`` worker ticks run per cycle, each ``smart_exec.tick_interval_s`` apart.
    smart_exec: Any = None                       # ExecutionConfig | None
    exec_clock: Callable[[], datetime] | None = None
    exec_ticks: int = 3


@dataclass
class CycleResult:
    signals: list[Signal]
    exits: list[str]
    tripped: str | None


class Stack:
    """One "process" of the engine + API. Build a new one on the same DB to restart."""

    def __init__(self, db_url: str, cfg: StackConfig | None = None,
                 generator_factory: Any = ScriptedGenerator) -> None:
        self.cfg = cfg = cfg or StackConfig()
        self.db_url = db_url
        self.symbols = cfg.symbols
        self.event_bus = EventBus()
        self.broker = PaperBroker(initial_capital=cfg.capital)
        self.broker.connect()

        # ── storage + paper-book restore (main.run: "if not no_db") ──
        self.store = TradingStore(db_url)
        self.book = f"paper:{cfg.paper_book}"
        self.restored = restore_paper_account(self.store, self.book, self.broker)
        self.recorder = TradeRecorder(self.store, broker_name="paper", mode="paper",
                                      book=self.book)
        self.recorder.start(self.symbols, cfg.capital, self.event_bus)

        # ── smart execution wraps the broker (main.run: after the recorder) ──
        self.paper = self.broker
        self.smart: Any = None
        self.tca: Any = None
        if cfg.smart_exec is not None:
            from trading_ai.execution import SmartExecutionBroker, TcaStore
            self.tca = TcaStore(engine=self.store.engine, book=self.book)
            self.smart = SmartExecutionBroker(self.paper, cfg.smart_exec, tca=self.tca,
                                              clock=cfg.exec_clock)
            self.broker = self.smart

        self.generators = {s: generator_factory(s) for s in self.symbols}
        self.engine = DecisionEngine(
            broker=self.broker,
            signal_generators=self.generators,
            risk_params=RiskParameters(),
            event_bus=self.event_bus,
            config=EngineConfig(
                paper_mode=True, trading_enabled=True, allow_short=cfg.allow_short,
                primary_timeframe=TimeFrame.H1,
                min_bars_between_signals=cfg.min_bars_between_signals,
                max_signals_per_day=cfg.max_signals_per_day,
            ),
            initial_capital=cfg.capital,
            limits=cfg.limits,
            exits=ExitManager(cfg.exit_config),
            clock=cfg.engine_clock,
        )

        # ── one engine per book, durable activity (main.run order) ──
        self.lease = EngineLease(self.store.engine, self.book, ttl_seconds=cfg.lease_ttl,
                                 clock=cfg.lease_clock)
        try:
            self.lease.acquire()   # main.run exits 75 (EXIT_LEASE_HELD) here
        except LeaseHeldError:
            self.recorder.stop(self.broker)
            self.store.dispose()
            raise
        self.engine.activity.attach_store(EventStore(self.store.engine, self.book))
        if self.smart is not None:   # main.run: smart.halted, then smart.start()
            _lease, _engine = self.lease, self.engine
            self.smart.halted = lambda: (_engine.is_paused or _engine.risk_halted
                                         or not _lease.held)
        self.explanations = ExplanationStore(self.store.engine, book=self.book)
        self.engine.attach_explanations(self.explanations)

        # ── reconciliation + saved exits ──
        self.reconciler = Reconciler(
            self.broker,
            expected=self.recorder.expected_positions,
            adopt_order=self.recorder.record_order,
            known_order=self.recorder.knows_order,
            on_mismatch=lambda reason: self.engine.pause(reason),
        )
        self.startup_report = self.reconciler.startup()
        self.engine.attach_reconciler(self.reconciler)
        self.engine.exits.attach_store(ExitStore(self.store.engine, self.book))
        self.engine.attach_state_store(EngineStateStore(self.store.engine, self.book))

        # ── bounded limit controls (main.run: after the state store) ──
        self.limit_store = LimitOverrideStore(self.store.engine)
        self.limit_store.create_tables()
        self.bounded = BoundedLimits(
            cfg.limits, store=self.limit_store, audit=AuditLog(self.store.engine),
            on_change=apply_to_engine(self.engine), loosen_delay=cfg.loosen_delay,
            clock=cfg.controls_clock)

        # ── funding (simulated provider: named paper book) ──
        self.funding_store = FundingStore(self.store.engine, book=self.book)
        self.funding = FundingService(
            self.funding_store, SimulatedProvider(self.broker),
            available_cash=lambda: self.broker.get_account().cash,
            limits=cfg.funding_limits,
            on_flow=lambda amount, t: self.engine.record_cash_flow(amount, t.transfer_id),
        )

        # ── phone API ──
        self.settings = ApiSettings(token=READ_TOKEN, control_token=CONTROL_TOKEN,
                                    funding_token=FUNDING_TOKEN)
        history = HistorySource(self.store, book=self.book)
        history.flows = self.funding.flows
        self.audit = AuditLog(self.store.engine)
        self.devices = DeviceRegistry(self.store.engine)
        # Push subscriptions table; no VAPID key in tests, so nothing is sent.
        self.push_store = PushStore(self.store.engine)
        self.push_store.create_tables()
        app = create_app(self.engine, self.settings,
                         StoredTradeSource(self.store, book=self.book), history,
                         self.funding, self.audit, devices=self.devices,
                         explanations=self.explanations,
                         reports=(self.store.engine, self.book),
                         push=(self.push_store, None),
                         controls=self.bounded)
        if cfg.security:
            from trading_ai.api.security import install_security
            install_security(app, self.settings)
        self.client = TestClient(app, client=("127.0.0.1", 50000))
        self._service: Any = None
        self.shadow: Any = None
        if cfg.shadow_challengers:
            from trading_ai.mlops.shadow import ShadowRecorder
            self.shadow = ShadowRecorder(cfg.shadow_challengers, engine=self.store.engine)

    # ── one pass of the run loop ─────────────────────────────

    def cycle(self, feed: PriceFeed, moves: dict[str, float] | None = None) -> CycleResult:
        """One pass of the run loop (``main.run``'s loop body, or TradingService)."""
        self.bounded.tick()   # main.run: BoundedLimits.start() thread, every 30 s
        self.exec_ticks()
        if self.cfg.use_service:
            return self._service_cycle(feed, moves)
        self.engine.heartbeat(max_age_seconds=self.cfg.heartbeat_max_age)
        self.lease.renew()   # main.run renews from a heartbeat thread every ttl/3
        feed.step(moves)
        signals: list[Signal] = []
        for sym in self.symbols:
            df = feed.frames[sym]
            self.broker.set_price(sym, float(df["close"].iloc[-1]))
            sig = self.engine.on_bar(sym, df)
            if sig is not None:
                signals.append(sig)
        exits = self.engine.check_exits()
        self.recorder.sync(self.broker)
        self.funding.refresh()
        self.engine.reconcile()
        tripped = self.engine.check_risk()
        return CycleResult(signals, exits, tripped)

    def _service_cycle(self, feed: PriceFeed, moves: dict[str, float] | None) -> CycleResult:
        """The same pass through ``TradingService.run_cycle`` (phase 2 P1b)."""
        from trading_ai.runtime.service import ServiceConfig, TradingService

        if self._service is None:
            self._service = TradingService(
                self.engine, _FeedProvider(feed),
                config=ServiceConfig(timeframe=TimeFrame.H1, fetch_deadline=None,
                                     closed_bars_only=False,   # feed bars are complete
                                     heartbeat_max_age=self.cfg.heartbeat_max_age),
                symbols=self.symbols, recorder=self.recorder, funding=self.funding,
                lease=self.lease, shadow=self.shadow)
        self.lease.renew()
        feed.step(moves)
        # "now" = the newest bar's close, so the stale-data guard sees fresh bars;
        # symbols passed explicitly so the market calendar doesn't skip weekends.
        now = max(df.index[-1] for df in feed.frames.values()).to_pydatetime()
        report = self._service.run_cycle(symbols=self.symbols, now=now)
        errors = [r for r in report.results if r.status not in ("signal", "no signal")]
        if errors:
            raise RuntimeError(f"service cycle problems: {errors}")
        return CycleResult(report.signals, list(report.exits), report.breaker)

    def exec_ticks(self) -> None:
        """The smart-execution worker thread's ticks between two cycles (main.run: every 1 s)."""
        if self.smart is None:
            return
        clock = self.cfg.exec_clock
        for _ in range(self.cfg.exec_ticks):
            if clock is not None and hasattr(clock, "advance"):
                clock.advance(seconds=self.cfg.smart_exec.tick_interval_s)
            self.smart.tick()

    def stop(self) -> None:
        """Clean shutdown (Ctrl+C path): positions kept, final snapshot saved."""
        if self.smart is not None:
            self.smart.stop()   # main.run: cancel working children before close
        self.recorder.stop(self.broker)
        self.lease.release()
        self.client.close()
        self.store.dispose()

    def crash(self) -> None:
        """The process dies: no final sync, no lease release, nothing flushed."""
        self.client.close()
        self.store.dispose()

    # ── phone helpers ────────────────────────────────────────

    @staticmethod
    def auth(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def get(self, path: str, token: str = READ_TOKEN, **params: Any) -> Any:
        r = self.client.get(path, headers=self.auth(token), params=params)
        assert r.status_code == 200, f"GET {path}: {r.status_code} {r.text}"
        return r.json()

    def control(self, action: str, body: dict[str, Any] | None = None) -> Any:
        r = self.client.post(f"/api/v1/control/{action}", headers=self.auth(CONTROL_TOKEN),
                             json=body)
        assert r.status_code == 200, f"control {action}: {r.status_code} {r.text}"
        return r.json()

    def pause(self, reason: str = "e2e pause") -> Any:
        return self.control("pause", {"reason": reason})

    def resume(self) -> Any:
        return self.control("resume")

    def kill(self, reason: str = "e2e kill") -> Any:
        return self.control("kill", {"confirm": "KILL", "reason": reason})

    def bank_account(self) -> str:
        accts = self.funding_store.list_bank_accounts()
        if accts:
            return str(accts[0].account_id)
        return str(self.funding.add_bank_account("E2E Bank", "4242").account_id)

    def transfer(self, direction: str, amount: float) -> dict[str, Any]:
        """The phone's deposit/withdraw flow: request → challenge → confirm."""
        h = self.auth(FUNDING_TOKEN)
        r = self.client.post("/api/v1/funding/transfers", headers=h, json={
            "direction": direction, "amount": f"{amount:.2f}",
            "bank_account_id": self.bank_account(),
            "idempotency_key": uuid.uuid4().hex})
        assert r.status_code == 201, f"{direction} request: {r.status_code} {r.text}"
        created = r.json()
        tid = created["transfer"]["transfer_id"]
        r = self.client.post(f"/api/v1/funding/transfers/{tid}/confirm", headers=h,
                             json={"challenge": created["challenge"], "amount": f"{amount:.2f}"})
        assert r.status_code == 200, f"{direction} confirm: {r.status_code} {r.text}"
        return r.json()  # type: ignore[no-any-return]


# ══════════════════════════════════════════════════════════════
#  Invariants
# ══════════════════════════════════════════════════════════════

def check_invariants(stack: Stack, initial_capital: float | None = None,
                     control_actions: Counter[str] | None = None,
                     snapshot: bool = True) -> list[str]:
    """
    System-wide rules that must hold after every cycle. Returns broken ones.

    initial_capital  — starting cash of the paper book (first run), for the
                       cash-conservation check.
    control_actions  — phone control calls made so far, e.g.
                       Counter({"control.pause": 2}); each must be in the audit log.
    snapshot         — also compare the last saved balance with the broker. Only
                       valid right after ``Stack.cycle`` (a transfer or kill since
                       then legitimately changes equity until the next sync).
    """
    problems: list[str] = []
    eng = stack.store.engine

    # 1. Funding ledger: every transaction balances, so everything sums to zero.
    led = funding_schema.ledger
    with eng.connect() as conn:
        unbalanced = conn.execute(
            select(led.c.txn_id, func.sum(led.c.amount_cents)).group_by(led.c.txn_id)
            .having(func.sum(led.c.amount_cents) != 0)).all()
    if unbalanced:
        problems.append(f"funding ledger: unbalanced transactions {unbalanced}")
    balances = stack.funding_store.balances()
    if sum(balances.values()) != 0:
        problems.append(f"funding ledger: accounts sum to {sum(balances.values())} cents")

    # 2. Recorded positions (ledger from stored fills) == broker positions.
    expected = {k: v for k, v in stack.recorder.expected_positions().items() if abs(v) > 1e-9}
    actual = signed_positions(stack.broker.get_positions())
    for sym in set(expected) | set(actual):
        if abs(expected.get(sym, 0.0) - actual.get(sym, 0.0)) > 1e-6:
            problems.append(f"positions: {sym} recorded {expected.get(sym, 0.0):g} "
                            f"but broker has {actual.get(sym, 0.0):g}")

    # 3. Every order has a unique client id; fills never exceed the order.
    o, f = storage_schema.orders, storage_schema.fills
    with eng.connect() as conn:
        rows = conn.execute(select(o.c.order_id, o.c.client_id, o.c.quantity, o.c.filled_qty)
                            .where(o.c.book == stack.book)).all()
        fill_qty = dict(conn.execute(select(f.c.order_id, func.sum(f.c.quantity))
                                     .where(f.c.book == stack.book)
                                     .group_by(f.c.order_id)).all())
    missing = [r.order_id for r in rows if not r.client_id]
    if missing:
        problems.append(f"orders without client_id: {missing[:5]}")
    dupes = [cid for cid, n in Counter(r.client_id for r in rows if r.client_id).items() if n > 1]
    if dupes:
        problems.append(f"duplicate client_id: {dupes[:5]}")
    for r in rows:
        got = float(fill_qty.get(r.order_id, 0.0))
        if abs(got - float(r.filled_qty or 0.0)) > 1e-6 or got > float(r.quantity) + 1e-6:
            problems.append(f"order {r.order_id}: fills sum {got:g}, filled_qty "
                            f"{r.filled_qty}, quantity {r.quantity}")

    # 4. Cash conservation: cash = start + net transfers + sells − buys − commission.
    if initial_capital is not None:
        with eng.connect() as conn:
            fills = conn.execute(select(f.c.side, f.c.quantity, f.c.price, f.c.commission)
                                 .where(f.c.book == stack.book)).all()
        trading = sum((1 if r.side == OrderSide.SELL.value else -1) * r.quantity * r.price
                      - (r.commission or 0.0) for r in fills)
        net_flows = balances.get("cash", 0) / 100.0
        want = initial_capital + net_flows + trading
        cash = stack.broker.get_account().cash
        if abs(cash - want) > TOL:
            problems.append(f"cash: broker {cash:,.2f} but fills+transfers imply {want:,.2f}")

    # 5. Saved balance matches the broker (after this cycle's sync).
    if snapshot:
        latest = stack.store.latest_balance(stack.book)
        acct = stack.broker.get_account()
        if latest is None or abs(float(latest["equity"]) - acct.equity) > TOL:
            problems.append(f"balance snapshot: saved {latest and latest['equity']} "
                            f"!= broker equity {acct.equity}")

    # 6. Every phone control call is in the audit log.
    if control_actions:
        logged = Counter(e["action"] for e in stack.audit.entries(10_000, "control."))
        for action, n in control_actions.items():
            if logged[action] < n:
                problems.append(f"audit: {n} × {action} made, {logged[action]} logged")

    return problems
