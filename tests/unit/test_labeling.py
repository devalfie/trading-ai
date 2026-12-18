"""
tests/unit/test_labeling.py
=============================
Unit tests for ATR-relative labeling, triple-barrier labeling,
purged/embargoed cross-validation, and meta-labeling.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from tests.conftest import make_ohlcv, make_trending_ohlcv


class TestATRRelativeLabels:
    def test_output_length(self, sample_df):
        from trading_ai.models.labeling import atr_relative_labels
        labels = atr_relative_labels(sample_df, forward_bars=5)
        assert len(labels) == len(sample_df)

    def test_values_in_valid_set(self, sample_df):
        from trading_ai.models.labeling import atr_relative_labels
        labels = atr_relative_labels(sample_df, forward_bars=5)
        assert set(np.unique(labels)).issubset({-1, 0, 1})

    def test_higher_multiplier_means_fewer_directional_labels(self, sample_df):
        """A stricter ATR multiplier should produce more 'flat' (0) labels."""
        from trading_ai.models.labeling import atr_relative_labels
        loose = atr_relative_labels(sample_df, forward_bars=5, atr_multiplier=0.1)
        strict = atr_relative_labels(sample_df, forward_bars=5, atr_multiplier=3.0)
        n_flat_loose  = int((loose == 0).sum())
        n_flat_strict = int((strict == 0).sum())
        assert n_flat_strict >= n_flat_loose

    def test_scales_with_volatility_not_fixed_pct(self):
        """
        Core claim of this module: the SAME pct move should be labeled
        differently depending on volatility regime when using ATR-relative
        thresholds, unlike a fixed-pct scheme.
        """
        from trading_ai.models.labeling import atr_relative_labels
        calm   = make_ohlcv(200, volatility=0.003, seed=1)
        stormy = make_ohlcv(200, volatility=0.04, seed=1)

        calm_labels   = atr_relative_labels(calm, forward_bars=5, atr_multiplier=0.75)
        stormy_labels = atr_relative_labels(stormy, forward_bars=5, atr_multiplier=0.75)

        # Both should produce a reasonable mix of directional calls —
        # the threshold adapted to each regime instead of being swamped
        # by stormy moves or starved in the calm series.
        calm_directional   = float((calm_labels != 0).mean())
        stormy_directional = float((stormy_labels != 0).mean())
        assert 0.05 < calm_directional < 0.95
        assert 0.05 < stormy_directional < 0.95


class TestTripleBarrierLabels:
    def test_output_columns(self, sample_df):
        from trading_ai.models.labeling import triple_barrier_labels
        result = triple_barrier_labels(sample_df)
        expected = {"label", "exit_bars", "exit_return", "upper_barrier", "lower_barrier"}
        assert expected.issubset(set(result.columns))

    def test_labels_in_valid_set(self, sample_df):
        from trading_ai.models.labeling import triple_barrier_labels
        result = triple_barrier_labels(sample_df)
        assert set(result["label"].unique()).issubset({-1, 0, 1})

    def test_upper_above_lower_barrier(self, sample_df):
        from trading_ai.models.labeling import triple_barrier_labels
        result = triple_barrier_labels(sample_df).dropna()
        assert (result["upper_barrier"] > result["lower_barrier"]).all()

    def test_exit_bars_within_horizon(self, sample_df):
        from trading_ai.models.labeling import triple_barrier_labels, TripleBarrierConfig
        cfg = TripleBarrierConfig(max_holding_bars=10)
        result = triple_barrier_labels(sample_df, cfg)
        valid = result[result["exit_bars"] >= 0]
        assert (valid["exit_bars"] <= 10).all()

    def test_tighter_barriers_exit_faster(self, sample_df):
        """Tighter (smaller ATR multiplier) barriers should be hit sooner on average."""
        from trading_ai.models.labeling import triple_barrier_labels, TripleBarrierConfig
        tight = triple_barrier_labels(sample_df, TripleBarrierConfig(
            upper_atr_mult=0.5, lower_atr_mult=0.5, max_holding_bars=20))
        wide = triple_barrier_labels(sample_df, TripleBarrierConfig(
            upper_atr_mult=4.0, lower_atr_mult=4.0, max_holding_bars=20))

        tight_valid = tight[tight["exit_bars"] >= 0]
        wide_valid  = wide[wide["exit_bars"] >= 0]
        assert tight_valid["exit_bars"].mean() <= wide_valid["exit_bars"].mean()

    def test_quality_report_keys(self, sample_df):
        from trading_ai.models.labeling import triple_barrier_labels, label_quality_report
        result = triple_barrier_labels(sample_df)
        report = label_quality_report(result)
        assert "pct_long" in report
        assert "pct_short" in report
        assert 0 <= report["pct_long"] <= 1


class TestPurgedKFold:
    def test_split_count(self):
        from trading_ai.models.validation import PurgedKFold
        X = np.arange(500).reshape(-1, 1)
        pkf = PurgedKFold(n_splits=5, label_horizon=5)
        splits = pkf.split(X)
        assert len(splits) <= 5  # may drop a fold if purge eats it entirely
        assert len(splits) >= 3

    def test_no_overlap_between_train_and_val(self):
        from trading_ai.models.validation import PurgedKFold
        X = np.arange(500).reshape(-1, 1)
        pkf = PurgedKFold(n_splits=5, label_horizon=5, embargo_bars=5)
        for train_idx, val_idx in pkf.split(X):
            assert len(set(train_idx) & set(val_idx)) == 0

    def test_purge_removes_overlap_window(self):
        """
        Training indices within label_horizon bars of the validation
        window must be excluded — this is the entire point of the module.
        """
        from trading_ai.models.validation import PurgedKFold
        X = np.arange(100).reshape(-1, 1)
        horizon = 10
        pkf = PurgedKFold(n_splits=4, label_horizon=horizon, embargo_bars=horizon)
        for train_idx, val_idx in pkf.split(X):
            val_start, val_end = val_idx.min(), val_idx.max()
            # No training index should fall within [val_start - horizon, val_end + embargo]
            forbidden = set(range(max(0, val_start - horizon), min(100, val_end + 1 + horizon)))
            forbidden -= set(val_idx)
            assert len(set(train_idx) & forbidden) == 0

    def test_purged_score_runs(self):
        from trading_ai.models.validation import purged_cv_score
        from sklearn.linear_model import LogisticRegression
        rng = np.random.default_rng(0)
        X = rng.normal(size=(300, 4))
        y = (X[:, 0] > 0).astype(int)
        result = purged_cv_score(lambda: LogisticRegression(), X, y, n_splits=5, label_horizon=3)
        assert 0.0 <= result["mean_score"] <= 1.0
        assert result["n_folds_run"] >= 1


class TestMetaLabeler:
    def test_meta_labeler_fits_without_crashing(self):
        from trading_ai.models.xgboost_model import XGBoostModel
        from trading_ai.models.meta_labeling import MetaLabeler
        from trading_ai.models.labeling import TripleBarrierConfig

        df = make_trending_ohlcv(250, "up")
        primary = XGBoostModel(name="primary", lookback=200)
        primary.train(df)

        meta = MetaLabeler(primary, barrier_config=TripleBarrierConfig(max_holding_bars=8))
        report = meta.fit(df)
        assert "n_samples" in report

    def test_predict_returns_metalabel_even_if_unfitted(self):
        from trading_ai.models.xgboost_model import XGBoostModel
        from trading_ai.models.meta_labeling import MetaLabeler, MetaLabel

        df = make_ohlcv(250)
        primary = XGBoostModel(name="primary", lookback=200)
        primary.train(df)

        meta = MetaLabeler(primary)  # not fit — should degrade gracefully
        result = meta.predict(df)
        assert isinstance(result, MetaLabel)
        assert 0.0 <= result.size_multiplier <= 1.0

    def test_size_multiplier_zero_when_not_taking_trade(self):
        from trading_ai.models.xgboost_model import XGBoostModel
        from trading_ai.models.meta_labeling import MetaLabeler

        df = make_trending_ohlcv(250, "up")
        primary = XGBoostModel(name="primary", lookback=200)
        primary.train(df)
        meta = MetaLabeler(primary, min_probability=0.55)
        meta.fit(df)

        result = meta.predict(df)
        if not result.take_trade:
            assert result.size_multiplier == 0.0
