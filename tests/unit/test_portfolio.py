"""Phase 2 WS3: portfolio construction and cross-symbol risk."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trading_ai.core.models import (
    Order,
    OrderSide,
    PortfolioSnapshot,
    Position,
    SignalDirection,
)
from trading_ai.portfolio import (
    Allocator,
    PortfolioConstraints,
    PortfolioRiskOverlay,
    Rebalancer,
    RiskModel,
    SectorMap,
    TradeStats,
    correlation_clusters,
    ewma_covariance,
    returns_from_bars,
)
from trading_ai.strategies.base import TargetIntent

# ── helpers ──────────────────────────────────────────────────

def correlated_returns(n: int = 400, rho: float = 0.95, vols: tuple[float, ...] = (0.01, 0.01),
                       names: tuple[str, ...] = ("AAA", "BBB"), seed: int = 7) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    k = len(names)
    corr = np.full((k, k), rho)
    np.fill_diagonal(corr, 1.0)
    cov = corr * np.outer(vols, vols)
    x = rng.multivariate_normal(np.zeros(k), cov, size=n)
    idx = pd.date_range("2025-01-01", periods=n, freq="D")
    return pd.DataFrame(x, index=idx, columns=list(names))


def long(sym: str, conv: float = 1.0, sid: str = "s") -> TargetIntent:
    return TargetIntent(sym, SignalDirection.LONG, conv, strategy_id=sid)


def short(sym: str, conv: float = 1.0, sid: str = "s") -> TargetIntent:
    return TargetIntent(sym, SignalDirection.SHORT, conv, strategy_id=sid)


def pos(sym: str, qty: float, price: float, side: OrderSide = OrderSide.BUY) -> Position:
    return Position(symbol=sym, side=side, quantity=qty, avg_entry_price=price, last_price=price)


def snap(equity: float, positions: tuple[Position, ...] = ()) -> PortfolioSnapshot:
    return PortfolioSnapshot(datetime.now(UTC), equity, equity, positions, (), 0, 0, 0, 0, 0)


# ── risk model ───────────────────────────────────────────────

def test_ewma_cov_matches_sample_cov_for_long_halflife():
    r = correlated_returns(n=2000, rho=0.5)
    ewma = ewma_covariance(r, halflife=1e9).to_numpy()
    sample = r.cov(ddof=0).to_numpy()
    assert np.allclose(ewma, sample, rtol=1e-6)


def test_ewma_weights_recent_turbulence_more():
    calm = correlated_returns(n=300, vols=(0.005, 0.005), seed=1)
    wild = correlated_returns(n=30, vols=(0.03, 0.03), seed=2)
    wild.index = pd.date_range(calm.index[-1] + pd.Timedelta(days=1), periods=30, freq="D")
    r = pd.concat([calm, wild])
    fast = RiskModel.from_returns(r, halflife=10).vol("AAA")
    slow = RiskModel.from_returns(r, halflife=1e9).vol("AAA")
    assert fast > slow * 1.5


def test_portfolio_vol_var_es_beta():
    r = correlated_returns(n=1500, rho=0.0, vols=(0.01, 0.02), names=("SPY", "XYZ"))
    m = RiskModel.from_returns(r, halflife=1e9)
    assert m.vol("SPY") == pytest.approx(0.01 * np.sqrt(252), rel=0.1)
    # Uncorrelated: vol of 50/50 = sqrt(.25 s1^2 + .25 s2^2)
    exp = np.sqrt(0.25 * 0.01**2 + 0.25 * 0.02**2) * np.sqrt(252)
    assert m.portfolio_vol({"SPY": 0.5, "XYZ": 0.5}) == pytest.approx(exp, rel=0.1)
    var, es = m.var_es({"SPY": 1.0}, confidence=0.95)
    assert var == pytest.approx(1.645 * 0.01, rel=0.1) and es > var
    hvar, hes = m.var_es({"SPY": 1.0}, method="historical")
    assert hvar == pytest.approx(var, rel=0.2) and hes >= hvar
    assert m.beta({"SPY": 1.0}) == pytest.approx(1.0)
    assert abs(m.beta({"XYZ": 1.0})) < 0.2
    with pytest.raises(KeyError):
        m.portfolio_vol({"NOPE": 0.1})


def test_returns_from_bars_aligns_and_drops_gaps():
    idx = pd.date_range("2025-01-01", periods=5, freq="D")
    a = pd.DataFrame({"close": [1, 2, 3, 4, 5]}, index=idx)
    b = pd.DataFrame({"close": [10, 11, 12]}, index=idx[2:])
    r = returns_from_bars({"A": a, "B": b})
    assert list(r.columns) == ["A", "B"] and len(r) == 2


# ── constraints ──────────────────────────────────────────────

def test_correlation_clusters_single_linkage():
    corr = pd.DataFrame([[1, .9, .1, .0], [.9, 1, .85, .0], [.1, .85, 1, .0], [0, 0, 0, 1]],
                        index=list("ABCD"), columns=list("ABCD"))
    assert correlation_clusters(corr, 0.8) == [["A", "B", "C"]]


def test_sector_map_loads_shipped_file_and_rejects_duplicates(tmp_path):
    m = SectorMap.load()
    assert m.sector("aapl") == "technology" and m.sector("ZZZZ") is None
    bad = tmp_path / "s.yaml"
    bad.write_text("a: [X]\nb: [X]\n")
    with pytest.raises(ValueError):
        SectorMap.load(bad)


def test_project_never_flips_or_adds():
    c = PortfolioConstraints(max_weight=0.1, max_gross=0.15, allow_short=True)
    out = c.project({"A": 0.3, "B": -0.3, "C": 0.0})
    assert out["A"] > 0 and out["B"] < 0 and out["C"] == 0
    assert c.violations(out) == []


def test_long_only_drops_shorts():
    out = PortfolioConstraints().project({"A": -0.05, "B": 0.05})
    assert out == {"A": 0.0, "B": 0.05}


weights_st = st.dictionaries(st.sampled_from(["AAPL", "MSFT", "NVDA", "XOM", "CVX", "SPY", "QQQ",
                                              "ZZZ"]),
                             st.floats(-2, 2, allow_nan=False), min_size=1, max_size=8)


@settings(max_examples=300, deadline=None)
@given(weights=weights_st,
       mw=st.floats(0, 0.5), ms=st.floats(0, 1), mc=st.floats(0, 1),
       mg=st.floats(0, 2), mn=st.floats(0, 2), short=st.booleans())
def test_property_projection_satisfies_all_constraints(weights, mw, ms, mc, mg, mn, short):
    c = PortfolioConstraints(max_weight=mw, max_sector_weight=ms, max_cluster_weight=mc,
                             max_gross=mg, max_net=mn, allow_short=short, corr_threshold=0.8)
    syms = sorted(weights)
    corr = pd.DataFrame(np.eye(len(syms)), index=syms, columns=syms)
    if "SPY" in syms and "ZZZ" in syms:     # one correlated pair outside any sector
        corr.loc["SPY", "ZZZ"] = corr.loc["ZZZ", "SPY"] = 0.95
    sectors = SectorMap.load()
    out = c.project(weights, sectors=sectors, corr=corr)
    assert c.violations(out, sectors=sectors, corr=corr) == []
    for s, v in out.items():
        assert v * weights[s] >= 0 and abs(v) <= abs(weights[s]) + 1e-12


# ── allocator ────────────────────────────────────────────────

def test_two_highly_correlated_symbols_share_the_cluster_cap():
    r = correlated_returns(rho=0.95)
    risk = RiskModel.from_returns(r)
    c = PortfolioConstraints(max_weight=0.10, max_cluster_weight=0.12, corr_threshold=0.8)
    alloc = Allocator(constraints=c, target_vol=None, method="equal")
    out = alloc.allocate([long("AAA"), long("BBB")], risk)
    assert out.weights["AAA"] + out.weights["BBB"] <= 0.12 + 1e-12
    assert out.weights["AAA"] == pytest.approx(out.weights["BBB"])
    # Uncorrelated pair: each gets the full 10%.
    r2 = correlated_returns(rho=0.0)
    out2 = alloc.allocate([long("AAA"), long("BBB")], RiskModel.from_returns(r2))
    assert out2.weights == pytest.approx({"AAA": 0.10, "BBB": 0.10})


def test_vol_target_scales_down_when_realised_vol_doubles():
    names = tuple(f"S{i}" for i in range(8))
    c = PortfolioConstraints(max_weight=0.25, max_gross=2.0, max_cluster_weight=2.0)
    alloc = Allocator(constraints=c, target_vol=0.10, method="equal")
    intents = [long(n) for n in names]
    calm = RiskModel.from_returns(correlated_returns(rho=0.3, vols=(0.01,) * 8, names=names))
    wild = RiskModel.from_returns(correlated_returns(rho=0.3, vols=(0.02,) * 8, names=names))
    a, b = alloc.allocate(intents, calm), alloc.allocate(intents, wild)
    assert a.ex_ante_vol == pytest.approx(0.10, rel=1e-6)
    assert b.ex_ante_vol == pytest.approx(0.10, rel=1e-6)
    assert b.gross == pytest.approx(a.gross / 2, rel=0.1)


def test_vol_target_never_levers_up_by_default():
    r = correlated_returns(rho=0.0, vols=(0.001, 0.001))
    out = Allocator(target_vol=0.5, method="equal").allocate([long("AAA")],
                                                              RiskModel.from_returns(r))
    assert out.weights["AAA"] == pytest.approx(0.10) and out.vol_scale == 1.0


def test_inverse_vol_gives_volatile_symbol_less():
    r = correlated_returns(rho=0.0, vols=(0.01, 0.04))
    out = Allocator(target_vol=None).allocate([long("AAA"), long("BBB")],
                                              RiskModel.from_returns(r))
    assert out.weights["BBB"] < out.weights["AAA"] / 2


def test_votes_net_with_budgets_and_kelly_caps():
    alloc = Allocator(target_vol=None, method="equal", budgets={"a": 1.0, "b": 0.5},
                      constraints=PortfolioConstraints(allow_short=True))
    assert alloc.scores([long("X", 0.8, "a"), short("X", 0.8, "b")]) == {"X": pytest.approx(0.4)}
    assert alloc.scores([long("X", 1, "a"), short("X", 1, "a")]) == {"X": 0.0}
    out = alloc.allocate([long("X", 1, "a")], stats={"X": TradeStats(0.4, 1.0, 1.0)})
    assert out.weights["X"] == pytest.approx(0.001)  # negative edge → minimum Kelly


# ── rebalancer ───────────────────────────────────────────────

def test_rebalancer_no_orders_inside_band():
    book = [pos("A", 100, 10.0), pos("B", 50, 20.0)]          # 10% each of 10k
    rb = Rebalancer(band=0.02)
    assert rb.plan({"A": 0.11, "B": 0.09}, book, 10_000, {"A": 10.0, "B": 20.0}) == []
    orders = rb.plan({"A": 0.15, "B": 0.09}, book, 10_000, {"A": 10.0, "B": 20.0})
    assert [(o.symbol, o.side, o.quantity) for o in orders] == [("A", OrderSide.BUY, 50.0)]


def test_rebalancer_closes_exactly_sells_first_and_rounds_toward_zero():
    book = [pos("A", 7.3, 10.0), pos("B", 0, 1.0)]
    orders = Rebalancer(band=0.05).plan({"A": 0.0, "C": 0.0999}, book, 1000,
                                         {"A": 10.0, "C": 33.0})
    assert orders[0].symbol == "A" and orders[0].side == OrderSide.SELL
    assert orders[0].quantity == pytest.approx(7.3)
    assert orders[1].symbol == "C" and orders[1].quantity == 3.0   # 3.03 → 3


def test_rebalancer_turnover_cap_and_min_notional():
    rb = Rebalancer(band=0.0, max_turnover=0.10, fractional=True, min_notional=5.0)
    orders = rb.plan({"A": 0.2, "B": 0.2, "C": 0.0004}, [], 10_000,
                     {"A": 10.0, "B": 10.0, "C": 1.0})
    total = sum(o.notional for o in orders) / 10_000
    assert 0.099 < total <= 0.10 + 1e-12   # C's tiny delta counted toward the cap, then dropped
    assert {o.symbol for o in orders} == {"A", "B"}           # C is below min notional


def test_rebalancer_short_positions_and_fractional_small_account():
    book = [pos("A", 2, 50.0, OrderSide.SELL)]                # -100 of 500 = -20%
    orders = Rebalancer(band=0.0, fractional=True).plan({"A": -0.1, "B": 0.05}, book, 500,
                                                        {"A": 50.0, "B": 333.0})
    a = next(o for o in orders if o.symbol == "A")
    assert a.side == OrderSide.BUY and a.quantity == pytest.approx(1.0)
    b = next(o for o in orders if o.symbol == "B")
    assert b.quantity == pytest.approx(25 / 333)
    whole = Rebalancer(band=0.0).plan({"B": 0.05}, [], 500, {"B": 333.0})
    assert whole == []                                         # can't buy 0.075 of a share


# ── live overlay ─────────────────────────────────────────────

def buy(sym: str, qty: float) -> Order:
    return Order(symbol=sym, side=OrderSide.BUY, quantity=qty)


def test_overlay_caps_second_correlated_position():
    r = correlated_returns(rho=0.95)
    ov = PortfolioRiskOverlay(PortfolioConstraints(max_weight=0.10, max_cluster_weight=0.12),
                              target_vol=None)
    book = snap(10_000, (pos("AAA", 100, 10.0),))             # 10% AAA
    res = ov.review(buy("BBB", 100), 10.0, book, r)            # wants 10% BBB
    assert res.modified and res.quantity == 20 and res.binding.startswith("cluster:")
    # Without history the cluster is unknown; only the 10% cap applies.
    assert ov.review(buy("BBB", 100), 10.0, book, None).quantity == 100


def test_overlay_reductions_always_pass_and_shorts_blocked_when_long_only():
    ov = PortfolioRiskOverlay(PortfolioConstraints(max_weight=0.01))
    book = snap(10_000, (pos("AAA", 100, 10.0),))
    sell = Order(symbol="AAA", side=OrderSide.SELL, quantity=50)
    assert ov.review(sell, 10.0, book).quantity == 50
    flip = Order(symbol="AAA", side=OrderSide.SELL, quantity=150)
    res = ov.review(flip, 10.0, book)
    assert res.quantity == 100 and res.binding == "shorting not allowed"
    assert ov.review(Order(symbol="ZZZ", side=OrderSide.SELL, quantity=1), 10.0,
                     snap(10_000)).blocked


def test_overlay_vol_target_and_gross():
    r = correlated_returns(rho=0.0, vols=(0.03, 0.03))         # ~48% annual vol each
    ov = PortfolioRiskOverlay(PortfolioConstraints(max_weight=1.0, max_cluster_weight=1.0),
                              target_vol=0.12)
    res = ov.review(buy("AAA", 1000), 10.0, snap(10_000), r)
    vol = RiskModel.from_returns(r).vol("AAA")
    assert res.binding == "target_vol"
    assert res.quantity == np.floor(0.12 / vol * 1000)
    full = PortfolioRiskOverlay(PortfolioConstraints(max_weight=1.0, max_gross=0.3),
                                target_vol=None)
    book = snap(10_000, (pos("AAA", 200, 10.0),))
    assert full.review(buy("BBB", 500), 10.0, book).quantity == 100


def test_overlay_from_env():
    assert PortfolioRiskOverlay.from_env({}) is None
    ov = PortfolioRiskOverlay.from_env({"TRADING_PORTFOLIO_ENABLED": "true",
                                        "TRADING_PORTFOLIO_MAX_WEIGHT": "0.05",
                                        "TRADING_PORTFOLIO_TARGET_VOL": "0"})
    assert ov is not None and ov.constraints.max_weight == 0.05 and ov.target_vol is None
    assert ov.sectors is not None and ov.sectors.sector("MSFT") == "technology"


def test_overlay_from_env_keeps_fractions_by_default():
    """A $1,000 account buys parts of a share; flooring would block every order."""
    overlay = PortfolioRiskOverlay.from_env({"TRADING_PORTFOLIO_ENABLED": "true"})
    assert overlay is not None and overlay.fractional
