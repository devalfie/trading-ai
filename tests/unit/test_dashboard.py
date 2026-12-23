"""Private web dashboard v2: data layer, live sources, login gate and page rendering."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import insert

from trading_ai.dashboard import app as dash_app
from trading_ai.dashboard.auth import DashboardAuth, DashboardSecret, LoginLimiter, _safe_next
from trading_ai.dashboard.data import DashboardData, drawdown_series
from trading_ai.dashboard.live import ApiLive, ApiTokenRejected, EngineLive
from trading_ai.funding import schema as fs
from trading_ai.storage import TradingStore
from trading_ai.storage.exits import ExitStore

BOOK = "paper:main"
NOW = datetime.now(UTC).replace(microsecond=0)
SECRET = "correct-horse-battery-staple"


# ── fixtures ─────────────────────────────────────────────────

def _trade(store: TradingStore, tid: str, symbol: str, side: str, pnl: float,
           days_ago: float, book: str = BOOK) -> None:
    exit_t = NOW - timedelta(days=days_ago)
    with store.engine.begin() as conn:
        store.insert_trade(conn, {
            "trade_id": tid, "run_id": "r1", "book": book, "broker": "paper", "mode": "paper",
            "symbol": symbol, "side": side, "quantity": 10.0, "entry_price": 100.0,
            "exit_price": 100.0 + pnl / 10, "entry_time": exit_t - timedelta(hours=3),
            "exit_time": exit_t, "commission": 1.0, "slippage": 0.0,
            "gross_pnl": pnl + 1, "net_pnl": pnl})


@pytest.fixture()
def store(tmp_path):
    st = TradingStore(f"sqlite:///{tmp_path / 'dash.db'}")
    st.start_run("r0", "paper", "paper", "paper:old")
    st.start_run("r1", "paper", "paper", BOOK, symbols=["AAPL", "MSFT"])
    for i, eq in enumerate([100_000, 101_000, 100_500, 112_000, 111_000]):
        st.record_balance(run_id="r1", book=BOOK, broker="paper", cash=eq / 2, equity=eq,
                          timestamp=NOW - timedelta(days=4 - i, hours=1))
    _trade(st, "t1", "AAPL", "buy", 250.0, 3)
    _trade(st, "t2", "MSFT", "sell", -120.0, 2)
    _trade(st, "t3", "AAPL", "buy", 80.0, 1)
    _trade(st, "t9", "TSLA", "buy", 999.0, 1, book="paper:old")
    st.replace_positions(BOOK, "paper", [{
        "symbol": "AAPL", "side": "buy", "quantity": 5.0, "avg_entry_price": 100.0,
        "last_price": 110.0, "market_value": 550.0, "unrealised_pnl": 50.0}])
    ExitStore(st.engine, BOOK).save("AAPL", {
        "side": "buy", "stop_loss": 95.0, "take_profit": 130.0, "trail_pct": 0.05,
        "best_price": 110.0, "broker_managed": False})
    with st.engine.begin() as conn:
        st.upsert_order(conn, {
            "order_id": "o1", "run_id": "r1", "book": BOOK, "broker": "paper", "mode": "paper",
            "symbol": "AAPL", "side": "buy", "order_type": "market", "quantity": 5.0,
            "status": "filled", "filled_qty": 5.0, "filled_price": 100.0,
            "created_at": NOW - timedelta(hours=2), "updated_at": NOW - timedelta(hours=2)})
    return st


def _add_funding(st: TradingStore) -> None:
    fs.metadata.create_all(st.engine)
    base = {"currency": "USD", "bank_account_id": "b1", "provider": "simulated",
            "requested_via": "phone", "confirm_attempts": 0, "book": BOOK}
    with st.engine.begin() as conn:
        conn.execute(insert(fs.transfers), [
            {**base, "transfer_id": "d1", "direction": "deposit", "amount_cents": 1_000_000,
             "status": "settled", "idempotency_key": "k1",
             "created_at": NOW - timedelta(days=1, hours=2),
             "updated_at": NOW - timedelta(days=1, hours=1)},
            {**base, "transfer_id": "w1", "direction": "withdrawal", "amount_cents": 50_000,
             "status": "submitted", "idempotency_key": "k2",
             "created_at": NOW - timedelta(hours=5), "updated_at": NOW - timedelta(hours=5)},
            {**base, "transfer_id": "d2", "direction": "deposit", "amount_cents": 70_000,
             "status": "submitted", "idempotency_key": "k3",
             "created_at": NOW - timedelta(hours=4), "updated_at": NOW - timedelta(hours=4)},
        ])
        conn.execute(insert(fs.ledger), [
            {"txn_id": "x1", "account": "cash", "amount_cents": 1_000_000, "created_at": NOW,
             "book": BOOK},
            {"txn_id": "x1", "account": "bank", "amount_cents": -1_000_000, "created_at": NOW,
             "book": BOOK},
        ])
        conn.execute(insert(fs.audit_log), [
            {"at": NOW, "actor": "phone-control", "action": "control.pause", "result": "ok",
             "detail": "{}"},
            {"at": NOW, "actor": "phone-funding", "action": "funding.confirm",
             "target": "d1", "result": "ok", "detail": "{}"},
        ])


# ── data layer ───────────────────────────────────────────────

def test_books_newest_first_and_default(store) -> None:
    d = DashboardData(store)
    assert d.books() == [BOOK, "paper:old"]
    assert d.default_book() == BOOK
    assert DashboardData(store, book="alpaca:X").books()[0] == "alpaca:X"


def test_overview_kpis_curve_and_drawdown(store) -> None:
    o = DashboardData(store).overview(BOOK, "1m")
    assert len(o["curve"]) == 5 and o["curve"][-1]["equity"] == 111_000
    assert o["summary"]["trades"] == 3
    assert o["summary"]["total_pnl"] == pytest.approx(11_000)
    assert o["latest"]["equity"] == 111_000
    assert min(p["drawdown"] for p in o["drawdown"]) == pytest.approx(111_000 / 112_000 - 1)


def test_overview_removes_deposits_from_pnl(store) -> None:
    _add_funding(store)
    d = DashboardData(store)
    flows = d.flows()
    # settled deposit counts, submitted withdrawal counts, submitted deposit doesn't
    assert sorted(f.amount for f in flows) == [-500.0, 10_000.0]
    s = d.overview(BOOK, "1m")["summary"]
    assert s["net_deposits"] == pytest.approx(9_500)
    assert s["total_pnl"] == pytest.approx(11_000 - 9_500)


def test_drawdown_series() -> None:
    curve = [{"t": i, "equity": e} for i, e in enumerate([100, 120, 90, 130])]
    assert [round(x["drawdown"], 3) for x in drawdown_series(curve)] == [0, 0, -0.25, 0]
    # a 30 withdrawal at t=2 is not a loss: 90 + 30 = 120 is still the peak
    from trading_ai.analytics.performance import Flow
    w = [Flow(datetime(2026, 1, 1, tzinfo=UTC), -30.0)]
    curve_t = [{"t": datetime(2025, 12, 31, tzinfo=UTC), "equity": 120},
               {"t": datetime(2026, 1, 2, tzinfo=UTC), "equity": 90}]
    assert [x["drawdown"] for x in drawdown_series(curve_t, w)] == [0, 0]


def test_trade_filters(store) -> None:
    d = DashboardData(store)
    assert [t["trade_id"] for t in d.trades(BOOK)] == ["t3", "t2", "t1"]
    assert [t["trade_id"] for t in d.trades(BOOK, symbol="AAPL")] == ["t3", "t1"]
    assert [t["trade_id"] for t in d.trades(BOOK, side="short")] == ["t2"]
    assert [t["trade_id"] for t in d.trades(BOOK, outcome="win")] == ["t3", "t1"]
    assert [t["trade_id"] for t in d.trades(BOOK, outcome="loss")] == ["t2"]
    assert [t["trade_id"] for t in d.trades(BOOK, since=NOW - timedelta(days=1.5))] == ["t3"]
    assert d.trade_symbols(BOOK) == ["AAPL", "MSFT"]
    with pytest.raises(ValueError):
        d.trades(BOOK, side="sideways")


def test_saved_positions_show_effective_stop_and_target(store) -> None:
    p = DashboardData(store).positions(BOOK)
    assert p["source"] == "saved"
    (aapl,) = p["items"]
    # trailing 5% from 110 = 104.5 beats the fixed 95 stop on a long
    assert aapl["stop_loss"] == pytest.approx(104.5)
    assert aapl["take_profit"] == 130.0
    assert aapl["unrealised_pnl_pct"] == pytest.approx(0.1)


def test_offline_risk_and_activity_fallbacks(store, monkeypatch) -> None:
    monkeypatch.setenv("TRADING_LIMIT_MAX_ORDER_VALUE", "1234")
    d = DashboardData(store)
    r = d.risk()
    assert r["source"] == "configured" and r["limits"]["max_order_value"] == 1234
    assert r["circuit_breaker"] is None
    a = d.activity(BOOK)
    assert a["source"] == "orders"
    assert a["items"][0]["message"].startswith("BUY 5 AAPL — filled")
    assert d.status() is None
    assert d.live_state() == {"available": False, "source": "database only", "error": None}


def test_funding_and_audit_read_only(store) -> None:
    d = DashboardData(store)
    assert d.funding() is None and d.audit() == []
    _add_funding(store)
    f = d.funding()
    assert f["net_deposited"] == 10_000
    assert {t["transfer_id"] for t in f["transfers"]} == {"d1", "w1", "d2"}
    audit = d.audit()
    assert [e["action"] for e in audit] == ["funding.confirm", "control.pause"]
    assert [e["action"] for e in d.audit(action_prefix="control.")] == ["control.pause"]


def test_dashboard_does_not_create_funding_tables(store) -> None:
    d = DashboardData(store)
    d.funding()
    d.audit()
    d.flows()
    from sqlalchemy import inspect
    assert not inspect(store.engine).has_table("funding_transfers")


def test_live_failure_falls_back_to_database(store) -> None:
    class Broken:
        def positions(self): raise RuntimeError("down")
        def available(self): return False
        def describe(self): return "phone API x"
        def last_error(self): return "unreachable"
    d = DashboardData(store, live=Broken())  # type: ignore[arg-type]
    assert d.positions(BOOK)["source"] == "saved"
    assert d.live_state()["error"] == "unreachable"


# ── live sources ─────────────────────────────────────────────

def _fake_engine():
    from trading_ai.engine.activity import ActivityLog
    from trading_ai.engine.exits import ExitLevels
    from trading_ai.risk.limits import TradingLimits
    act = ActivityLog()
    act.record("blocked", "AAPL blocked: max order value", level="warning", symbol="AAPL")
    pos = SimpleNamespace(symbol="AAPL", side=SimpleNamespace(value="buy"), quantity=5.0,
                          avg_entry_price=100.0, last_price=110.0, market_value=550.0,
                          unrealised_pnl=50.0, unrealised_pnl_pct=0.1, stop_loss=None,
                          take_profit=None)
    levels = {"AAPL": ExitLevels("buy", stop_loss=97.0, take_profit=125.0)}
    rej = SimpleNamespace(at=NOW, symbol="AAPL", side="buy", quantity=1.0,
                          check="max_order_value", reason="too big")
    return SimpleNamespace(
        is_paused=True, pause_reason="manual", risk_halted=False, paper_mode=True,
        symbols=["AAPL"], reconciliation_state=lambda: {"ok": True, "issues": []},
        gate=SimpleNamespace(usage=lambda: {"orders_last_minute": 1, "orders_today": 4},
                             rejections=lambda: [rej]),
        portfolio_snapshot=lambda: SimpleNamespace(exposure=0.4),
        limits=TradingLimits(), breaker=SimpleNamespace(state=lambda: {"tripped": False}),
        activity=act, exits=SimpleNamespace(levels=levels.get),
        broker=SimpleNamespace(get_positions=lambda: [pos]))


def test_engine_live_source(store) -> None:
    live = EngineLive(_fake_engine())
    d = DashboardData(store, live=live)
    assert d.status()["paused"] is True and d.status()["mode"] == "paper"
    r = d.risk()
    assert r["source"] == "live" and r["orders_today"] == 4
    assert r["recent_rejections"][0]["check"] == "max_order_value"
    p = d.positions(BOOK)
    assert p["source"] == "live" and p["items"][0]["stop_loss"] == 97.0
    assert d.activity(BOOK)["items"][0]["kind"] == "blocked"


def _api(handler) -> ApiLive:
    client = httpx.Client(base_url="http://api", transport=httpx.MockTransport(handler))
    return ApiLive("http://api", "tok", client=client)


def test_api_live_reads_and_normalises() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        body = {
            "/api/v1/status": {"paused": False, "mode": "live", "symbols": ["X"],
                               "reconciliation_ok": True, "extra": 1},
            "/api/v1/risk": {"limits": {"max_order_value": 5.0}, "orders_today": 2,
                             "orders_last_minute": 0, "gross_exposure": 0.1,
                             "circuit_breaker": {"tripped": True,
                                                 "tripped_at": "2026-12-20T01:00:00Z"},
                             "recent_rejections": [{"at": "2026-12-20T01:00:00Z",
                                                    "symbol": "X"}]},
            "/api/v1/activity": [{"id": 3, "at": "2026-12-20T01:00:00Z", "kind": "order",
                                  "level": "info", "message": "m", "symbol": None}],
            "/api/v1/positions": [{"symbol": "X", "side": "buy", "quantity": 1,
                                   "stop_loss": 9.0, "opened_at": None}],
        }[req.url.path]
        return httpx.Response(200, json=body)
    api = _api(handler)
    assert "extra" not in api.status()
    r = api.risk()
    assert r["circuit_breaker"]["tripped_at"] == datetime(2026, 12, 20, 1, tzinfo=UTC)
    assert r["recent_rejections"][0]["at"].tzinfo is not None
    assert api.activity(500)[0]["id"] == 3
    assert api.positions()[0]["stop_loss"] == 9.0
    assert api.available()


def test_api_live_stops_after_token_rejected() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        assert req.headers["Authorization"] == "Bearer tok"
        return httpx.Response(401)
    api = _api(handler)
    with pytest.raises(ApiTokenRejected):
        api.status()
    with pytest.raises(ApiTokenRejected):
        api.risk()
    assert calls == ["/api/v1/status"]   # no retry storm against the lockout
    assert not api.available() and "rejected" in (api.last_error() or "")


def test_api_live_from_env() -> None:
    assert ApiLive.from_env({}) is None
    api = ApiLive.from_env({"TRADING_API_TOKEN": "t", "TRADING_API_PORT": "9000"})
    assert api is not None and api.base_url == "http://127.0.0.1:9000"
    api = ApiLive.from_env({"TRADING_API_TOKEN": "t",
                            "TRADING_DASHBOARD_API_URL": "https://box.ts.net/"})
    assert api is not None and api.base_url == "https://box.ts.net"


# ── auth ─────────────────────────────────────────────────────

def test_secret_resolution(capsys) -> None:
    assert DashboardSecret.from_env({"TRADING_DASHBOARD_PASSWORD": "p" * 20,
                                     "TRADING_API_TOKEN": "t"}).source == "password"
    assert DashboardSecret.from_env({"TRADING_API_TOKEN": "t" * 30}).source == "read token"
    gen = DashboardSecret.from_env({})
    assert gen.source == "generated" and len(gen.value) >= 20
    assert gen.value in capsys.readouterr().err


def test_safe_next() -> None:
    assert _safe_next("/x?y=1") == "/x?y=1"
    for bad in (None, "", "http://evil", "//evil.com", "/\\evil.com", "evil"):
        assert _safe_next(bad) == "/"


def test_limiter_blocks_then_expires() -> None:
    t = [0.0]
    lim = LoginLimiter(max_failures=3, window=60, block=100, clock=lambda: t[0])
    for _ in range(3):
        assert lim.retry_after("a") == 0
        lim.failure("a")
    assert lim.retry_after("a") > 0 and lim.retry_after("b") == 0
    t[0] = 101
    assert lim.retry_after("a") == 0


def test_limiter_global_cap() -> None:
    lim = LoginLimiter(max_failures=100, global_max=3, clock=lambda: 0.0)
    for c in "abc":
        lim.failure(c)
    assert lim.retry_after("d") > 0


@pytest.fixture()
def client(store):
    auth = DashboardAuth(DashboardSecret(SECRET, "password"),
                         limiter=LoginLimiter(max_failures=3))
    app = dash_app.create_dashboard(data=DashboardData(store), auth=auth)
    return app.server.test_client()


def _csrf(client) -> str:
    page = client.get("/login").get_data(as_text=True)
    m = re.search(r'name="csrf" value="([^"]+)"', page)
    assert m
    return m.group(1)


def _login(client, secret: str = SECRET, csrf: str | None = None):
    return client.post("/login", data={"secret": secret, "csrf": csrf or _csrf(client),
                                       "next": "/"})


def test_everything_gated_before_login(client) -> None:
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].startswith("/login")
    assert client.get("/_dash-layout").status_code == 401
    assert client.post("/_dash-update-component", json={}).status_code == 401
    assert client.get("/healthz").status_code == 200
    h = client.get("/login").headers
    assert h["Cache-Control"] == "no-store" and h["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"]


def test_login_flow_and_cookie_flags(client) -> None:
    r = _login(client)
    assert r.status_code == 302
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert client.get("/").status_code == 200
    layout = client.get("/_dash-layout")
    assert layout.status_code == 200
    assert "Sign out" in layout.get_data(as_text=True)


def test_wrong_password_and_lockout(client) -> None:
    for _ in range(3):
        assert _login(client, "nope").status_code == 401
    r = _login(client)   # right password, but locked
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    assert client.get("/").status_code == 302


def test_login_requires_csrf(client) -> None:
    _csrf(client)
    r = client.post("/login", data={"secret": SECRET, "csrf": "forged", "next": "/"})
    assert r.status_code == 400
    assert client.get("/").status_code == 302


def _find_prop(node, key, value):
    """Depth-first search of a Dash layout JSON for props with props[key] == value."""
    if isinstance(node, dict):
        props = node.get("props", {})
        if props.get(key) == value:
            return props
        for v in (*props.values(), *node.values()):
            found = _find_prop(v, key, value) if isinstance(v, dict | list) else None
            if found:
                return found
    elif isinstance(node, list):
        for v in node:
            found = _find_prop(v, key, value)
            if found:
                return found
    return None


def test_logout_needs_csrf_and_clears_session(client) -> None:
    _login(client)
    client.post("/logout", data={"csrf": "forged"})
    assert client.get("/").status_code == 200          # forged logout ignored
    token = _find_prop(client.get("/_dash-layout").get_json(), "name", "csrf")
    assert token
    client.post("/logout", data={"csrf": token["value"]})
    assert client.get("/").status_code == 302


def test_no_external_assets(client) -> None:
    _login(client)
    page = client.get("/").get_data(as_text=True)
    # Match URLs, not bare substrings: Dash's random tokens can contain "cdn".
    external = re.findall(r"(?:https?:)?//[^\"'\s<>]*(?:cdn|googleapis)", page, re.IGNORECASE)
    assert not external, external


# ── rendering ────────────────────────────────────────────────

@pytest.mark.parametrize("tab", [t for t, _ in dash_app.TABS])
def test_every_page_renders(store, tab) -> None:
    _add_funding(store)
    d = DashboardData(store, live=EngineLive(_fake_engine()))
    page = dash_app.render_page(d, tab, BOOK, status=d.status())
    text = json.dumps(page.to_plotly_json(), default=str)
    assert "Something went wrong" not in text


@pytest.mark.parametrize("tab", [t for t, _ in dash_app.TABS])
def test_every_page_renders_on_empty_database(tmp_path, tab) -> None:
    d = DashboardData(TradingStore(f"sqlite:///{tmp_path / 'empty.db'}"))
    page = dash_app.render_page(d, tab, None)
    assert "Something went wrong" not in json.dumps(page.to_plotly_json(), default=str)


def test_render_error_is_contained(store) -> None:
    page = dash_app.render_page(DashboardData(store), "overview", BOOK, range_key="bogus")
    assert "Something went wrong" in json.dumps(page.to_plotly_json(), default=str)


def test_render_callback_end_to_end(client) -> None:
    _login(client)
    payload = {
        "output": "..page.children...badges.children...updated.children..",
        "outputs": [{"id": "page", "property": "children"},
                    {"id": "badges", "property": "children"},
                    {"id": "updated", "property": "children"}],
        "inputs": [{"id": "tab", "property": "value", "value": "trades"},
                   {"id": "book", "property": "value", "value": BOOK},
                   {"id": "range", "property": "value", "value": "1m"},
                   {"id": "f-symbol", "property": "value", "value": "AAPL"},
                   {"id": "f-side", "property": "value", "value": "all"},
                   {"id": "f-outcome", "property": "value", "value": "all"},
                   {"id": "f-days", "property": "value", "value": 0},
                   {"id": "tick", "property": "n_intervals", "value": 1}],
        "changedPropIds": ["tab.value"], "state": [],
    }
    r = client.post("/_dash-update-component", json=payload)
    assert r.status_code == 200, r.get_data(as_text=True)[:500]
    text = r.get_data(as_text=True)
    assert "2 trades" in text and "MSFT" not in text


def test_formatters() -> None:
    assert dash_app.money(1234.5) == "1,234.50"
    assert dash_app.money(-3, signed=True) == "-3.00"
    assert dash_app.pct(0.1234, signed=True) == "+12.34%"
    assert dash_app.money(None) == "—"
    assert dash_app.when(datetime(2026, 1, 2, 3, 4)) == "2026-01-02 03:04"
    assert dash_app._limit_value("max_gross_exposure", 1.0) == "100.00%"
    assert dash_app._limit_value("max_order_value", 25_000.0) == "25,000.00"
    assert dash_app._limit_value("allowed_symbols", None) == "off"


def test_overview_shows_pounds_with_the_rate_date_or_nothing() -> None:
    from datetime import date

    from trading_ai.data.fx import Rate

    data = {"summary": {"total_pnl": -125.0, "total_return": None, "max_drawdown": 0, "sharpe": None,
                        "win_rate": None, "trades": 0, "profit_factor": None, "net_deposits": 0,
                        "interest": 0, "sleeve_trades": 0},
            "latest": {"equity": 1250.0, "cash": 1250.0, "currency": "USD"},
            "curve": [], "range": "1m"}
    shown = str(dash_app.render_overview(data, Rate(1.25, date(2026, 12, 23))))
    assert "about £1,000.00" in shown and "about -£100.00" in shown
    assert "23 Dec 2026" in shown
    assert "£" not in str(dash_app.render_overview(data))
    data["latest"]["currency"] = "GBP"
    assert "£" not in str(dash_app.render_overview(data, Rate(1.25, date(2026, 12, 23))))
