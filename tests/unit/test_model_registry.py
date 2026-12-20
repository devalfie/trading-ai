"""Portable XGBoost persistence, model registry and runtime ensemble swap."""

from __future__ import annotations

import json

import numpy as np
import pytest

from tests.conftest import make_ohlcv
from trading_ai.engine.signal_generator import SignalGenerator
from trading_ai.models.registry import IntegrityError, ModelRegistry, load_champion_ensemble
from trading_ai.models.xgboost_model import XGBoostModel


@pytest.fixture(scope="module")
def trained():
    df = make_ohlcv(400, seed=3)
    m = XGBoostModel(name="xgb", lookback=400, n_cv_folds=2,
                     params={"n_estimators": 20, "max_depth": 3, "n_jobs": 1})
    m.train(df)
    return m, df


def test_portable_roundtrip_gives_identical_predictions(trained, tmp_path):
    m, df = trained
    m.save_portable(tmp_path / "m")
    assert not list((tmp_path / "m").glob("*.pkl"))
    loaded = XGBoostModel.load_portable(tmp_path / "m")
    a, b = m.predict(df), loaded.predict(df)
    assert a.direction == b.direction
    assert np.allclose(list(a.raw_scores.values()), list(b.raw_scores.values()), atol=1e-6)


def test_portable_rejects_unknown_format(trained, tmp_path):
    m, _ = trained
    d = m.save_portable(tmp_path / "m")
    meta = json.loads((d / "meta.json").read_text())
    meta["format"] = "pickle-please"
    (d / "meta.json").write_text(json.dumps(meta))
    with pytest.raises(ValueError):
        XGBoostModel.load_portable(d)


def test_registry_promotion_gate_and_rollback(trained, tmp_path):
    m, _ = trained
    reg = ModelRegistry(tmp_path, min_improvement=0.1)
    v1 = reg.register(m, "aapl", {"oos_sharpe": 0.5})
    assert reg.champion("AAPL") is None
    assert reg.promote("AAPL", v1.version)              # first champion
    v2 = reg.register(m, "AAPL", {"oos_sharpe": 0.55})
    assert not reg.promote("AAPL", v2.version)          # not better by 0.1
    v3 = reg.register(m, "AAPL", {"oos_sharpe": 0.9})
    assert reg.promote("AAPL", v3.version)
    assert reg.champion("AAPL").version == v3.version
    assert reg.rollback("AAPL")
    assert reg.champion("AAPL").version == v1.version
    assert len(reg.versions("AAPL")) == 3


def test_registry_detects_tampering(trained, tmp_path):
    m, df = trained
    reg = ModelRegistry(tmp_path)
    v = reg.register(m, "MSFT", {"oos_sharpe": 1.0})
    reg.promote("MSFT", v.version)
    assert reg.load_champion("MSFT") is not None
    with open(v.path / "booster.json", "a") as f:
        f.write(" ")
    with pytest.raises(IntegrityError):
        reg.load("MSFT", v.version)
    assert reg.load_champion("MSFT") is None            # live trading falls back to no-ML


def test_registry_rejects_path_tricks(tmp_path):
    reg = ModelRegistry(tmp_path)
    with pytest.raises(ValueError):
        reg.get("AAPL", "../../etc")


def test_champion_ensemble_hot_swap(trained, tmp_path):
    m, df = trained
    reg = ModelRegistry(tmp_path)
    v = reg.register(m, "SPY", {"oos_sharpe": 1.0})
    reg.promote("SPY", v.version)
    ens = load_champion_ensemble("SPY", reg)
    assert ens is not None and ens.is_trained
    gen = SignalGenerator("SPY")
    assert gen.ensemble is None
    gen.set_ensemble(ens)
    assert gen.ensemble is ens
    gen.generate(df)                                     # runs with ML, no exception
    gen.set_ensemble(None)
    assert gen.ensemble is None
    assert load_champion_ensemble("NONE", reg) is None


def test_set_ensemble_refuses_untrained():
    from trading_ai.models.ensemble import ModelEnsemble
    with pytest.raises(ValueError):
        SignalGenerator("X").set_ensemble(ModelEnsemble([XGBoostModel()]))
