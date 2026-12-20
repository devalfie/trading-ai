"""Fixtures for end-to-end tests: a fresh SQLite database and a running stack."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.e2e.harness import PriceFeed, Stack, StackConfig, check_invariants


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    # Never touch the network or a real .env during e2e runs.
    monkeypatch.setenv("TRADING_AI_DATA_PROVIDER", "synthetic")
    for var in ("TRADING_API_TOKEN", "TRADING_API_CONTROL_TOKEN", "TRADING_API_FUNDING_TOKEN",
                "TRADING_NOTIFY_NTFY_URL", "TRADING_NOTIFY_NTFY_TOPIC"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'e2e.db'}"


@pytest.fixture
def feed() -> PriceFeed:
    return PriceFeed(["AAPL", "MSFT"], seed=11)


class Checked:
    """A stack plus the bookkeeping needed to check invariants after each step."""

    def __init__(self, db_url: str, cfg: StackConfig) -> None:
        self.db_url, self.cfg = db_url, cfg
        self.controls: Counter[str] = Counter()
        self.stack = Stack(db_url, cfg)

    def check(self) -> None:
        problems = check_invariants(self.stack, self.cfg.capital, self.controls)
        assert not problems, "\n".join(problems)

    def restart(self) -> Stack:
        self.stack.stop()
        self.stack = Stack(self.db_url, self.cfg)
        return self.stack

    def pause(self) -> None:
        self.stack.pause()
        self.controls["control.pause"] += 1

    def resume(self) -> None:
        self.stack.resume()
        self.controls["control.resume"] += 1

    def kill(self) -> None:
        self.stack.kill()
        self.controls["control.kill"] += 1


@pytest.fixture
def make_system(db_url: str) -> Iterator[Callable[..., Checked]]:
    made: list[Checked] = []

    def make(cfg: StackConfig | None = None) -> Checked:
        made.append(Checked(db_url, cfg or StackConfig()))
        return made[-1]
    yield make
    for c in made:
        c.stack.stop()


@pytest.fixture
def system(make_system: Callable[..., Checked]) -> Checked:
    return make_system()
