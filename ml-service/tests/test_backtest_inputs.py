"""Backtest inputs must equal what production saw at the issue time, and no more."""

import math
from datetime import datetime, timedelta, timezone

import numpy as np

from model import FALLBACK_CONFIDENCE, MIN_SAMPLES, train_ride_models
from pipeline import PARK_TZ, compute_lag_features, serving_lag_lookup_from_history
from schemas import RideHistory

T = datetime(2026, 11, 20, 6, 17, tzinfo=timezone.utc)  # 22:17 PST on Nov 19


def _rec(at, wait, *, ride_id=1, is_open=True):
    return RideHistory(ride_id=ride_id, park_id=16, ride_name="R", land_name="L",
                       wait_time=wait, is_open=is_open, recorded_at=at)


def test_serving_lookup_ignores_records_at_or_after_the_issue_time():
    history = [
        _rec(T - timedelta(minutes=17), 40),   # 22:00 PST, before T
        _rec(T, 999),                          # exactly at T
        _rec(T + timedelta(minutes=13), 999),  # 22:30 PST, after T
    ]
    assert serving_lag_lookup_from_history(history, T) == {(16, 1, "2026-11-19", 22): 40.0}


def test_serving_lookup_averages_closed_samples_like_the_raw_sql():
    hour = datetime(2026, 11, 10, 12, 0, tzinfo=PARK_TZ)
    history = [_rec(hour, 40), _rec(hour + timedelta(minutes=30), 0, is_open=False)]
    assert serving_lag_lookup_from_history(history, T) == {(16, 1, "2026-11-10", 12): 20.0}


def test_serving_lookup_keys_on_park_local_date_and_hour_across_fall_back():
    first = datetime(2026, 11, 1, 1, 0, tzinfo=PARK_TZ, fold=0)
    second = datetime(2026, 11, 1, 1, 0, tzinfo=PARK_TZ, fold=1)
    lookup = serving_lag_lookup_from_history([_rec(first, 10), _rec(second, 30)], T)
    assert lookup == {(16, 1, "2026-11-01", 1): 20.0}


def test_serving_lookup_accepts_a_naive_issue_time_as_utc():
    history = [_rec(T - timedelta(hours=1), 10)]
    assert serving_lag_lookup_from_history(history, T.replace(tzinfo=None)) == serving_lag_lookup_from_history(history, T)


def test_training_lags_computed_once_equal_lags_computed_on_the_cut_history():
    """The backtest enriches the full history once and then cuts it per origin.

    That is only honest if a record's lag features read nothing at or after its
    own date, so enriching first and cutting second gives the same rows as
    cutting first.
    """
    rng = np.random.default_rng(0)
    start = datetime(2026, 10, 1, 17, 0, tzinfo=timezone.utc)
    history = [
        _rec(start + timedelta(days=d, hours=h), int(rng.integers(5, 90)), ride_id=ride)
        for d in range(60) for h in range(0, 8) for ride in (1, 2)
    ]
    cut = [r for r in history if r.recorded_at < T]

    enriched_then_cut = [r for r in compute_lag_features(history) if r.recorded_at < T]
    cut_then_enriched = compute_lag_features(cut)

    assert len(enriched_then_cut) == len(cut_then_enriched)
    for a, b in zip(enriched_then_cut, cut_then_enriched):
        for field, value in a.lag_features.model_dump().items():
            other = getattr(b.lag_features, field)
            assert (math.isnan(value) and math.isnan(other)) or value == other


def _ride_records(n):
    start = datetime(2026, 9, 1, 17, 0, tzinfo=timezone.utc)
    return [_rec(start + timedelta(hours=3 * i), 20 + i % 40) for i in range(n)]


def test_training_without_cross_validation_skips_the_folds(monkeypatch):
    import model

    fits = []
    real = model.xgb.XGBRegressor

    class Counting(real):
        def fit(self, *args, **kwargs):
            fits.append(1)
            return super().fit(*args, **kwargs)

    monkeypatch.setattr(model.xgb, "XGBRegressor", Counting)
    [tm] = train_ride_models(_ride_records(MIN_SAMPLES + 50), cross_validate=False).values()

    assert len(fits) == 1
    assert tm.model is not None
    assert (tm.confidence, tm.cv_mae_minutes) == (FALLBACK_CONFIDENCE, 0.0)


def test_training_without_cross_validation_fits_the_same_final_model():
    records = _ride_records(MIN_SAMPLES + 50)
    [with_cv] = train_ride_models(records).values()
    [without_cv] = train_ride_models(records, cross_validate=False).values()

    X = np.array([[12, 2, 11, 0, 0, 0, 0, 0, 75, 20, 0, 0, 0, 24, 0, 22, 0,
                   np.nan, np.nan, np.nan, np.nan, 1, 0]], dtype=float)
    assert with_cv.model.predict(X) == without_cv.model.predict(X)
