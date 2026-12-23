"""The monthly fund signal: the research rule, a message and a record, never an order."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_ai.notify.background import BackgroundNotifier
from trading_ai.notify.base import MemoryNotifier
from trading_ai.notify.webpush import CombinedNotifier
from trading_ai.portfolio.fund_signal import (
    FUNDS,
    FundSignal,
    StalePricesError,
    enabled,
    hold_at_last_month_end,
)

NOW = datetime(2027, 1, 4, 18, tzinfo=UTC)
RISING = ("IGUS.L", "IGWD.L")


def _closes(end: str = "2027-01-04") -> dict[str, pd.Series]:
    days = pd.bdate_range("2025-10-01", end)
    ramp = np.linspace(100.0, 130.0, len(days))
    return {f: pd.Series(ramp if f in RISING else ramp[::-1], index=days) for f in FUNDS}


def _signal(tmp_path: Path, closes: dict[str, pd.Series],
            notifier: MemoryNotifier) -> FundSignal:
    return FundSignal(notifier, tmp_path / "signals.jsonl",
                      fetch=lambda fund, start, end: closes[fund])


def test_off_by_default() -> None:
    assert not enabled({})
    assert enabled({"TRADING_FUND_SIGNAL_ENABLED": "true"})


def test_sends_once_a_month_and_keeps_a_record(tmp_path: Path) -> None:
    phone = MemoryNotifier()
    signal = _signal(tmp_path, _closes(), phone)
    assert signal.run(NOW)
    assert not _signal(tmp_path, _closes(), phone).run(NOW)     # also after a restart
    [alert] = phone.alerts
    assert "Hold (10% of the account each): IGUS, IGWD. Cash: IGLT, GBSP, IUKP." in alert.message
    assert "not advice" in alert.message and "luck" in alert.message
    lines = [json.loads(x) for x in (tmp_path / "signals.jsonl").read_text("utf-8").splitlines()]
    assert lines[0]["hold"] == list(RISING) and lines[0]["as_of"] == "2026-12-31"
    assert lines[1] == {"month": "2027-01", "sent": True}


def test_says_what_changed(tmp_path: Path) -> None:
    (tmp_path / "signals.jsonl").write_text(
        json.dumps({"month": "2026-12", "hold": ["IGUS.L", "GBSP.L"]}) + "\n", encoding="utf-8")
    phone = MemoryNotifier()
    assert _signal(tmp_path, _closes(), phone).run(NOW)
    assert "Changed: now hold IGWD; now cash GBSP." in phone.alerts[0].message


@pytest.mark.parametrize("spoil", [
    lambda c: c.pop("GBSP.L"),                                            # missing
    lambda c: c.update({"IGLT.L": c["IGLT.L"][:"2026-12-18"]}),           # stopped updating
    lambda c: c.update({"IGLT.L": c["IGLT.L"].drop(c["IGLT.L"]["2026-06"].index)}),
    lambda c: c.update({"IUKP.L": c["IUKP.L"].where(
        c["IUKP.L"].index < pd.Timestamp("2026-11-10"), 11_000.0)}),      # changed units
])
def test_bad_prices_send_no_signal_and_say_so_once(tmp_path: Path, spoil) -> None:  # type: ignore[no-untyped-def]
    closes = _closes()
    spoil(closes)
    phone = MemoryNotifier()
    signal = _signal(tmp_path, closes, phone)
    assert not signal.run(NOW)                       # early in the month: wait quietly
    assert phone.alerts == []
    assert not signal.run(NOW.replace(day=6))
    assert not signal.run(NOW.replace(day=7))
    assert [a.title for a in phone.alerts] == ["Monthly fund signal not sent"]


def test_waits_until_the_new_month_has_a_price() -> None:
    with pytest.raises(StalePricesError):
        hold_at_last_month_end(_closes("2026-12-31"), "2027-01")


def test_a_failed_send_is_retried_with_the_same_signal(tmp_path: Path) -> None:
    class Down(MemoryNotifier):
        def send(self, alert: object) -> bool:
            return False

    assert not _signal(tmp_path, _closes(), Down()).run(NOW)
    phone = MemoryNotifier()
    assert _signal(tmp_path, {}, phone).run(NOW)     # no new download needed
    assert "IGUS, IGWD" in phone.alerts[0].message


def test_a_queued_alert_that_never_arrives_is_not_marked_sent(tmp_path: Path) -> None:
    class Down(MemoryNotifier):
        def send(self, alert: object) -> bool:
            return False

    queued = BackgroundNotifier(Down())
    for wrapped in (queued, CombinedNotifier(queued, BackgroundNotifier(Down())), None):
        assert not _signal(tmp_path, _closes(), wrapped).run(NOW)  # type: ignore[arg-type]
    assert "sent" not in (tmp_path / "signals.jsonl").read_text("utf-8")
    phone = MemoryNotifier()
    assert _signal(tmp_path, _closes(), BackgroundNotifier(phone)).run(NOW)  # type: ignore[arg-type]
    assert len(phone.alerts) == 1


def test_the_tick_does_not_wait_and_does_not_repeat_at_once(tmp_path: Path) -> None:
    phone = MemoryNotifier()
    signal = _signal(tmp_path, _closes(), phone)
    signal.tick(NOW)
    assert signal._worker is not None
    signal._worker.join(5)
    worker = signal._worker
    signal.tick(NOW)
    assert signal._worker is worker and len(phone.alerts) == 1


@pytest.mark.parametrize("damage", [
    b'{"month": "2026-12", "hol',               # power lost mid-write: no newline
    b'\x00\x00\x00\x00',
    b'\xff\xfe garbage\n',
    b'5\n"text"\n{"hold": ["IGUS.L"]}\n',       # valid JSON, not our lines
])
def test_a_damaged_record_does_not_resend_or_stop_the_signal(tmp_path: Path,
                                                             damage: bytes) -> None:
    (tmp_path / "signals.jsonl").write_bytes(damage)
    phone = MemoryNotifier()
    assert _signal(tmp_path, _closes(), phone).run(NOW)
    assert not _signal(tmp_path, _closes(), phone).run(NOW)
    assert len(phone.alerts) == 1
    kept = (tmp_path / "signals.jsonl").read_text("utf-8", errors="replace").splitlines()
    assert any(x.startswith('{"month": "2027-01"') and '"hold"' in x for x in kept)


def test_a_full_disk_after_sending_does_not_send_again(tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    phone = MemoryNotifier()
    signal = _signal(tmp_path, _closes(), phone)
    write = signal._append

    def full(entry: dict) -> None:  # type: ignore[type-arg]
        if entry.get("sent"):
            raise OSError("no space left on device")
        write(entry)

    monkeypatch.setattr(signal, "_append", full)
    signal.run(NOW)
    signal.run(NOW + timedelta(hours=6))
    assert len(phone.alerts) == 1
