"""On daily bars the circuit breaker must not wait for the next bar."""

from __future__ import annotations

from tests.unit.test_runtime_service import FakeClock, Provider, ny, service
from trading_ai.engine.exits import Quote


def held_service(clock: FakeClock):
    svc = service(Provider(), clock=clock, fetch_deadline=None)
    svc.run_cycle(now=clock.now())                        # opens a position
    broker = svc.engine.broker
    [pos] = broker.get_positions()
    # Big enough that a fall which stays above the stop still loses over 3%.
    pos.quantity *= 20
    svc.engine.exits.set_levels(pos.symbol, pos.side, pos.avg_entry_price, 1.0, None)
    return svc, pos


def step(svc, clock: FakeClock, symbol: str, price: float) -> None:
    clock.advance(60)
    svc._quotes = lambda _syms: {symbol: Quote(price, clock.now())}
    svc.check_exits_between_bars()


def test_breaker_trips_between_bars_on_two_quotes() -> None:
    clock = FakeClock(ny(2026, 12, 21, 11))
    svc, pos = held_service(clock)
    low = pos.last_price * 0.6
    step(svc, clock, pos.symbol, low)
    assert not svc.engine.is_paused                       # one print proves nothing
    step(svc, clock, pos.symbol, low)
    assert svc.engine.is_paused
    assert svc.engine.broker.get_position(pos.symbol) is not None   # pause, not sell


def test_one_bad_print_does_not_trip_the_breaker() -> None:
    clock = FakeClock(ny(2026, 12, 21, 11))
    svc, pos = held_service(clock)
    normal = pos.last_price
    for price in (normal, normal * 0.6, normal, normal):
        step(svc, clock, pos.symbol, price)
    assert not svc.engine.is_paused


def test_a_failed_broker_read_is_not_a_100_percent_drawdown() -> None:
    svc = service(Provider(), fetch_deadline=None)
    engine = svc.engine
    broker = engine.broker
    engine.check_risk()
    good = broker.get_account

    def down() -> None:
        raise ConnectionError("blip")

    broker.get_account = down                         # type: ignore[method-assign]
    engine.check_risk()
    broker.get_account = good                         # type: ignore[method-assign]
    assert engine._portfolio.snapshot(broker).max_drawdown == 0.0
