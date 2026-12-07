"""Per-ride models, predictions, headliners and the crowd score (model.py).

Feature construction is tested in test_features.py; parity and leakage in
test_parity.py and test_leakage.py.
"""

import json
import os
from datetime import date, timedelta

import numpy as np
import pytest

import model
from features import FEATURE_NAMES, TRAINING_HORIZONS, HourlyWait, WaitGrid, build_training_set, issue_rows, feature_matrix
from model import (
    CROWD_CALIBRATION_PERCENTILES,
    CROWD_CALIBRATION_SCORES,
    CROWD_DAYTIME_END_HOUR,
    CROWD_DAYTIME_START_HOUR,
    CROWD_HEADLINER_WEIGHT,
    CROWD_MIN_CALIBRATION_SLOTS,
    DEFAULT_CROWD_CALIBRATION_ANCHORS,
    FALLBACK_CONFIDENCE,
    MAX_PREDICTED_WAIT,
    MIN_SAMPLES,
    TrainedModel,
    _calibrated_crowd_score,
    _compute_crowd_score,
    _crowd_index,
    _train_ride_model,
    build_crowd_calibration,
    predict_waits,
    resolve_headliner_ids,
    train_ride_models,
)
from schemas import RideForecast

DAY0 = date(2026, 9, 1)
HOURS = range(9, 21)


def _no_context(park_id, target, issue):
    return None


def _waits(ride_id, n_days, *, park_id=16, base=30, hours=HOURS, first=DAY0):
    return {
        (park_id, ride_id, first + timedelta(days=d), h): HourlyWait(float(base + (d % 7) * 2 + (h - 9)), 2)
        for d in range(n_days) for h in hours
    }


def _trained(waits, cross_validate=True, before=None):
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    cut = grid.n_days if before is None else grid.offset(before)
    return grid, training, train_ride_models(grid, training, cut, cross_validate=cross_validate)


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------

def test_a_ride_with_enough_open_hours_gets_an_xgboost_model():
    _, _, models = _trained(_waits(1, 30))  # 360 open hours
    tm = models[(16, 1)]
    assert tm.model is not None
    assert 0 < tm.cv_mae_minutes and 0 <= tm.confidence <= 1


def test_min_samples_counts_open_hours_not_expanded_rows():
    # 12 hours × 16 days = 192 open hours < 200, although that is 1,920 training rows.
    _, training, models = _trained(_waits(1, 16))
    assert len(training.y) == 192 * len(TRAINING_HORIZONS) > MIN_SAMPLES
    assert models[(16, 1)].model is None
    assert models[(16, 1)].confidence == FALLBACK_CONFIDENCE and models[(16, 1)].cv_mae_minutes == 0.0


def test_hour_means_and_global_mean_come_from_hours_before_the_cutoff():
    waits = _waits(1, 10, base=10)
    waits.update({(16, 1, DAY0 + timedelta(days=10), h): HourlyWait(999.0, 2) for h in HOURS})
    _, _, models = _trained(waits, before=DAY0 + timedelta(days=10))
    tm = models[(16, 1)]
    assert max(tm.hour_means.values()) < 100 and tm.global_mean < 100
    assert set(tm.hour_means) == set(HOURS)


def test_a_ride_with_no_open_hour_before_the_cutoff_gets_no_model():
    waits = _waits(1, 30)
    waits.update(_waits(2, 5, first=DAY0 + timedelta(days=40)))
    _, _, models = _trained(waits, before=DAY0 + timedelta(days=30))
    assert (16, 1) in models and (16, 2) not in models


def test_the_same_ride_id_in_two_parks_trains_two_independent_models():
    waits = _waits(1, 30, park_id=16, base=10)
    waits.update(_waits(1, 30, park_id=17, base=80))
    _, _, models = _trained(waits)
    assert models[(16, 1)].global_mean < 40 < models[(17, 1)].global_mean


def test_ride_keys_limit_which_rides_are_trained():
    waits = _waits(1, 30)
    waits.update(_waits(2, 30))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    assert set(train_ride_models(grid, training, grid.n_days, [(16, 2), (16, 99)])) == {(16, 2)}


def test_without_cross_validation_only_the_final_model_is_fitted(monkeypatch):
    fits = []
    real_fit = model._fit
    monkeypatch.setattr(model, "_fit", lambda X, y: fits.append(len(y)) or real_fit(X, y))
    _, _, models = _trained(_waits(1, 30), cross_validate=False)
    assert len(fits) == 1
    assert models[(16, 1)].confidence == FALLBACK_CONFIDENCE and models[(16, 1)].cv_mae_minutes == 0.0


def test_cross_validation_fits_one_model_per_fold_plus_the_final_one(monkeypatch):
    fits = []
    real_fit = model._fit
    monkeypatch.setattr(model, "_fit", lambda X, y: fits.append(len(y)) or real_fit(X, y))
    _trained(_waits(1, 30))
    assert len(fits) == model.WALK_FORWARD_SPLITS + 1
    assert fits[-1] == max(fits)  # the final fit sees every row


def test_cv_mae_is_the_mean_across_folds(monkeypatch):
    grid = WaitGrid.from_waits(_waits(1, 30))
    training = build_training_set(grid, _no_context)

    class Constant:
        def __init__(self, value):
            self.value = value

        def predict(self, X):
            return np.full(len(X), self.value)

    values = iter([0.0, 10.0, 20.0, 30.0, 0.0])
    monkeypatch.setattr(model, "_fit", lambda X, y: Constant(next(values)))
    rows = training.ride_slice(0, grid.n_days)
    folds = model.issue_date_folds(training.rows.target_day[rows], training.rows.issue_day[rows], model.WALK_FORWARD_SPLITS)
    expected = np.mean([np.mean(np.abs(v - training.y[rows][val])) for v, (_, val) in zip([0.0, 10.0, 20.0, 30.0], folds)])
    _, _, cv_mae = _train_ride_model(training, rows, 30.0)
    assert cv_mae == pytest.approx(expected)


def test_no_cv_folds_does_not_yield_maximum_confidence():
    """Zero validation evidence must not report confidence 1.0."""
    grid = WaitGrid.from_waits({(16, 1, DAY0, 10): HourlyWait(40.0, 2)})
    training = build_training_set(grid, _no_context)
    _, confidence, cv_mae = _train_ride_model(training, training.ride_slice(0, grid.n_days), 40.0)
    assert confidence == pytest.approx(FALLBACK_CONFIDENCE)
    assert cv_mae == 0.0


def test_confidence_is_bounded_even_when_cv_error_exceeds_the_mean(monkeypatch):
    class Wild:
        def predict(self, X):
            return np.full(len(X), 1000.0)

    monkeypatch.setattr(model, "_fit", lambda X, y: Wild())
    grid = WaitGrid.from_waits(_waits(1, 30))
    training = build_training_set(grid, _no_context)
    _, confidence, cv_mae = _train_ride_model(training, training.ride_slice(0, grid.n_days), 30.0)
    assert confidence == 0.0 and cv_mae > 30


# ---------------------------------------------------------------------------
# Prediction
# ---------------------------------------------------------------------------

def _matrix(grid, n, hour=14):
    rows = issue_rows([0] * n, [grid.n_days] * n, [hour] * n, [grid.n_days] * n)
    return feature_matrix(grid, rows, _no_context), rows.hour


def test_predictions_are_whole_minutes_within_range():
    grid, _, models = _trained(_waits(1, 30))
    X, hours = _matrix(grid, 5)
    predicted = predict_waits(models[(16, 1)], X, hours)
    assert predicted.dtype.kind == "i" and ((0 <= predicted) & (predicted <= MAX_PREDICTED_WAIT)).all()


@pytest.mark.parametrize("raw,expected", [(29.6, 30), (29.4, 29), (-5.0, 0), (512.0, MAX_PREDICTED_WAIT)])
def test_predictions_are_rounded_and_clipped_not_truncated(raw, expected):
    class Fixed:
        def predict(self, X):
            return np.full(len(X), raw)

    tm = TrainedModel(Fixed(), 0.5, 1.0, {}, 0)
    X = np.zeros((1, len(FEATURE_NAMES)), dtype=np.float32)
    assert predict_waits(tm, X, np.array([14]))[0] == expected


def test_the_fallback_predicts_the_hour_mean_then_the_global_mean():
    tm = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {14: 42}, 17)
    X = np.zeros((2, len(FEATURE_NAMES)), dtype=np.float32)
    assert predict_waits(tm, X, np.array([14, 15])).tolist() == [42, 17]


def test_no_rows_predict_nothing_without_calling_the_model():
    class Exploding:
        def predict(self, X):
            raise AssertionError("XGBoost reads a (0,) array as one column; never call it with no rows")

    tm = TrainedModel(Exploding(), 0.5, 1.0, {}, 0)
    assert predict_waits(tm, np.empty((0, len(FEATURE_NAMES)), dtype=np.float32), np.empty(0)).size == 0


def test_mismatched_rows_and_hours_are_rejected():
    tm = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {}, 0)
    with pytest.raises(ValueError):
        predict_waits(tm, np.zeros((2, len(FEATURE_NAMES)), dtype=np.float32), np.array([9]))


def test_a_matrix_with_the_wrong_columns_is_rejected():
    grid, _, models = _trained(_waits(1, 30))
    with pytest.raises(ValueError, match="columns"):
        predict_waits(models[(16, 1)], np.zeros((1, 3), dtype=np.float32), np.array([9]))


# ---------------------------------------------------------------------------
# Headliners
# ---------------------------------------------------------------------------

def _ride_means(means: dict[int, float]):
    return {(16, ride, DAY0, 12): HourlyWait(mean, 2) for ride, mean in means.items()}


def test_resolve_headliner_ids_prefers_explicit_config():
    assert resolve_headliner_ids(_ride_means({1: 10}), frozenset({7})) == frozenset({7})


def test_resolve_headliner_ids_derives_top_quartile_by_mean_wait():
    waits = _ride_means({r: 10 * r for r in range(1, 9)})
    assert resolve_headliner_ids(waits, frozenset()) == frozenset({8, 7})


def test_resolve_headliner_ids_keeps_at_least_one():
    assert resolve_headliner_ids(_ride_means({1: 5, 2: 50}), frozenset()) == frozenset({2})


def test_resolve_headliner_ids_breaks_ties_by_ride_id():
    assert resolve_headliner_ids(_ride_means({3: 40, 1: 40, 2: 40, 4: 40}), frozenset()) == frozenset({1})


def test_resolve_headliner_ids_on_empty_history():
    assert resolve_headliner_ids({}, frozenset()) == frozenset()


# ---------------------------------------------------------------------------
# Crowd score
# ---------------------------------------------------------------------------

def test_calibration_maps_historical_median_and_busy_percentiles_to_public_scores():
    """A normal historical daytime hour is 50; busy hours occupy the upper scale."""
    waits = {}
    for i in range(CROWD_MIN_CALIBRATION_SLOTS + 5):
        day = DAY0 + timedelta(days=i)
        waits[(16, 1, day, 12)] = HourlyWait(10.0 + i, 2)
        waits[(16, 2, day, 12)] = HourlyWait(10.0 + i, 2)

    calibration = build_crowd_calibration(waits, frozenset({1}))

    assert _calibrated_crowd_score(calibration.anchors[1], calibration) == 50
    assert _calibrated_crowd_score(calibration.anchors[2], calibration) == 75
    assert _calibrated_crowd_score(calibration.anchors[3], calibration) == 90


def test_calibration_ignores_hours_outside_the_daytime_window():
    waits = {(16, 1, DAY0 + timedelta(days=i), CROWD_DAYTIME_END_HOUR): HourlyWait(40.0, 2) for i in range(100)}
    waits.update({(16, 1, DAY0 + timedelta(days=i), CROWD_DAYTIME_START_HOUR - 1): HourlyWait(40.0, 2) for i in range(100)})
    assert build_crowd_calibration(waits, frozenset()).anchors == DEFAULT_CROWD_CALIBRATION_ANCHORS


def test_calibration_falls_back_when_history_has_too_few_daytime_hours():
    waits = {(16, 1, DAY0, 12): HourlyWait(40.0, 2)}
    assert build_crowd_calibration(waits, frozenset()).anchors == DEFAULT_CROWD_CALIBRATION_ANCHORS


def test_crowd_index_weights_resolved_headliners_without_using_ride_count():
    weighted = _crowd_index([(1, 80), (2, 20), (3, 20), (4, 20)], frozenset({1}))
    assert weighted == pytest.approx(57.5)
    assert CROWD_HEADLINER_WEIGHT == pytest.approx(0.5)

    one_ride = _compute_crowd_score([RideForecast(ride_id=1, predicted_wait=45, confidence=1.0)])
    many_rides = _compute_crowd_score([
        RideForecast(ride_id=ride_id, predicted_wait=45, confidence=1.0)
        for ride_id in range(1, 25)
    ])
    assert one_ride == many_rides


def test_crowd_score_is_in_range_and_zero_for_no_forecasts():
    assert _compute_crowd_score([]) == 0
    busy = _compute_crowd_score([RideForecast(ride_id=r, predicted_wait=300, confidence=1.0) for r in range(5)])
    assert 0 <= busy <= 100


def test_crowd_score_calibration_constants_match_ride_config():
    """model.py constants must match ride-config.json (single source of truth)."""
    config_path = os.path.join(os.path.dirname(__file__), "../../src/lib/ride-config.json")
    with open(config_path) as f:
        config = json.load(f)
    assert CROWD_CALIBRATION_PERCENTILES == tuple(config["crowdCalibrationPercentiles"])
    assert CROWD_CALIBRATION_SCORES == tuple(config["crowdCalibrationScores"])
    assert DEFAULT_CROWD_CALIBRATION_ANCHORS == tuple(config["crowdFallbackWaitAnchors"])
    assert CROWD_DAYTIME_START_HOUR == config["crowdDaytimeStartHour"]
    assert CROWD_DAYTIME_END_HOUR == config["crowdDaytimeEndHour"]
    from model import CROWD_DAILY_SCORE_PERCENTILE
    assert CROWD_DAILY_SCORE_PERCENTILE == config["crowdDailyScorePercentile"]
    assert 0 < CROWD_DAILY_SCORE_PERCENTILE <= 1, "a fraction, not a 0–100 percentile"
