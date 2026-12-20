"""Tests for dashboard bind and live-trading guard rails."""

import pytest

from trading_ai.core import safety
from trading_ai.core.safety import (
    LIVE_CONFIRM_ENV,
    LIVE_CONFIRM_ENV_VALUE,
    check_dashboard_bind,
    confirm_live_trading,
    is_loopback,
    resolve_dashboard_host,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("DASHBOARD_HOST", raising=False)
    monkeypatch.delenv(LIVE_CONFIRM_ENV, raising=False)


class TestDashboardHost:
    def test_defaults_to_loopback(self):
        assert resolve_dashboard_host() == "127.0.0.1"

    def test_env_overrides_default(self, monkeypatch):
        monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
        assert resolve_dashboard_host() == "0.0.0.0"

    def test_cli_overrides_env(self, monkeypatch):
        monkeypatch.setenv("DASHBOARD_HOST", "0.0.0.0")
        assert resolve_dashboard_host("127.0.0.1") == "127.0.0.1"

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "127.0.0.5"])
    def test_loopback(self, host):
        assert is_loopback(host)
        assert check_dashboard_bind(host, debug=True) == []

    @pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "::", "myhost"])
    def test_non_loopback_warns(self, host):
        assert not is_loopback(host)
        assert check_dashboard_bind(host, debug=False)

    def test_debug_on_public_bind_refused(self):
        with pytest.raises(ValueError):
            check_dashboard_bind("0.0.0.0", debug=True)


class TestLiveConfirmation:
    def test_flag_confirms(self):
        assert confirm_live_trading(True, is_interactive=False)

    def test_env_confirms(self, monkeypatch):
        monkeypatch.setenv(LIVE_CONFIRM_ENV, LIVE_CONFIRM_ENV_VALUE)
        assert confirm_live_trading(is_interactive=False)

    def test_wrong_env_value_does_not_confirm(self, monkeypatch):
        monkeypatch.setenv(LIVE_CONFIRM_ENV, "yes")
        assert not confirm_live_trading(is_interactive=False)

    def test_non_interactive_refuses(self):
        assert not confirm_live_trading(is_interactive=False)

    def test_typed_phrase_confirms(self):
        assert confirm_live_trading(prompt=lambda _: "LIVE", is_interactive=True)

    @pytest.mark.parametrize("answer", ["", "y", "yes", "live"])
    def test_other_answers_cancel(self, answer):
        assert not confirm_live_trading(prompt=lambda _: answer, is_interactive=True)

    def test_eof_cancels(self):
        def boom(_):
            raise EOFError
        assert not confirm_live_trading(prompt=boom, is_interactive=True)
