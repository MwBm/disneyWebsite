"""The wait model, predictions, headliners and the crowd score (model.py).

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


@pytest.fixture
def unguarded(monkeypatch):
    """Turn the runtime guard off, for tests of training mechanics.

    _waits repeats exactly every week, so the seasonal-naive baseline is
    nearly perfect on it and the guard rightly trips on any real model.
    """
    monkeypatch.setattr(model, "GUARD_MIN_ROWS", 10**12)


def _trained(waits, cross_validate=True, before=None):
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    cut = grid.n_days if before is None else grid.offset(before)
    return grid, training, train_ride_models(grid, training, cut, cross_validate=cross_validate).models


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------

def test_a_ride_with_enough_open_hours_gets_the_learned_model(unguarded):
    _, _, models = _trained(_waits(1, 30))  # 360 open hours
    tm = models[(16, 1)]
    assert isinstance(tm.model, model.RideModel)
    assert 0 < tm.cv_mae_minutes and 0 <= tm.confidence <= 1


def test_min_samples_counts_open_hours_not_expanded_rows():
    # 12 hours × 16 days = 192 open hours < 200, although that is 1,920 training rows.
    _, training, models = _trained(_waits(1, 16))
    assert len(training.y) == 192 * len(TRAINING_HORIZONS) > MIN_SAMPLES
    assert models[(16, 1)].model is None
    assert models[(16, 1)].confidence == FALLBACK_CONFIDENCE and models[(16, 1)].cv_mae_minutes == 0.0


def test_a_small_ride_falls_back_while_the_others_share_the_model(unguarded):
    waits = _waits(1, 30)
    waits.update(_waits(2, 16))
    _, _, models = _trained(waits)
    assert isinstance(models[(16, 1)].model, model.RideModel) and models[(16, 2)].model is None


def test_only_fallback_rides_fit_nothing(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: pytest.fail("no ride has enough hours to fit"))
    _, _, models = _trained(_waits(1, 16))
    assert models[(16, 1)].model is None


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


def _predict_next_day(grid, models, key, hour=14):
    i = grid.ride_index[key]
    rows = issue_rows([i], [grid.n_days], [hour], [grid.n_days])
    return int(predict_waits(models[key], feature_matrix(grid, rows, _no_context), rows.hour)[0])


def test_the_same_ride_id_in_two_parks_is_two_rides(unguarded):
    waits = _waits(1, 30, park_id=16, base=10)
    waits.update(_waits(1, 30, park_id=17, base=80))
    grid, _, models = _trained(waits)
    assert models[(16, 1)].global_mean < 40 < models[(17, 1)].global_mean
    assert models[(16, 1)].model.ride_idx != models[(17, 1)].model.ride_idx
    assert _predict_next_day(grid, models, (16, 1)) < 40 < _predict_next_day(grid, models, (17, 1))


def test_rides_share_one_fit_but_keep_their_own_level():
    waits = _waits(1, 30, base=10)
    waits.update(_waits(2, 30, base=70))
    grid, _, models = _trained(waits, cross_validate=False)
    assert models[(16, 1)].model.booster is models[(16, 2)].model.booster
    assert _predict_next_day(grid, models, (16, 1)) < 40 < _predict_next_day(grid, models, (16, 2))


def test_ride_keys_limit_which_rides_are_trained():
    waits = _waits(1, 30)
    waits.update(_waits(2, 30))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    assert set(train_ride_models(grid, training, grid.n_days, [(16, 2), (16, 99)]).models) == {(16, 2)}


def test_rides_outside_ride_keys_never_reach_the_fit(monkeypatch):
    waits = _waits(1, 30)
    waits.update(_waits(2, 30, base=500))
    seen = []
    real_fit = model._fit
    monkeypatch.setattr(model, "_fit", lambda X, y: seen.append(float(y.max())) or real_fit(X, y))
    grid = WaitGrid.from_waits(waits)
    train_ride_models(grid, build_training_set(grid, _no_context), grid.n_days, [(16, 1)], cross_validate=False)
    assert seen and max(seen) < 500


def test_training_is_deterministic():
    waits = _waits(1, 30)
    waits.update(_waits(2, 30, base=50))
    first_grid, _, first = _trained(waits, cross_validate=False)
    second_grid, _, second = _trained(waits, cross_validate=False)
    for key in first:
        i = first_grid.ride_index[key]
        rows = issue_rows([i] * len(HOURS), [first_grid.n_days] * len(HOURS), list(HOURS), [first_grid.n_days] * len(HOURS))
        X = feature_matrix(first_grid, rows, _no_context)
        np.testing.assert_array_equal(first[key].model.predict(X), second[key].model.predict(X))


def test_without_cross_validation_only_the_final_model_is_fitted(monkeypatch):
    fits = []
    real_fit = model._fit
    monkeypatch.setattr(model, "_fit", lambda X, y: fits.append(len(y)) or real_fit(X, y))
    _, _, models = _trained(_waits(1, 30), cross_validate=False)
    assert len(fits) == 1
    assert models[(16, 1)].confidence == FALLBACK_CONFIDENCE and models[(16, 1)].cv_mae_minutes == 0.0
    assert not models[(16, 1)].guarded  # no CV evidence, no guard


def test_cross_validation_fits_one_model_per_fold_plus_the_final_one_however_many_rides(monkeypatch):
    fits = []
    real_fit = model._fit
    monkeypatch.setattr(model, "_fit", lambda X, y: fits.append(len(y)) or real_fit(X, y))
    waits = _waits(1, 30)
    waits.update(_waits(2, 30))
    _trained(waits)
    assert len(fits) == model.WALK_FORWARD_SPLITS + 1
    assert fits[-1] == max(fits)  # the final fit sees every row


class _Constant:
    def __init__(self, value):
        self.value = value

    def predict(self, X):
        return np.full(len(X), self.value)


def test_cv_mae_is_each_rides_mean_across_folds_over_its_own_rows(monkeypatch, unguarded):
    waits = _waits(1, 30, base=10)
    waits.update(_waits(2, 30, base=60))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    values = iter([0.0, 10.0, 20.0, 30.0, 0.0])
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(next(values)))
    models = train_ride_models(grid, training, grid.n_days).models

    index = np.arange(len(training.y))
    folds = model.issue_date_folds(training.rows.target_day[index], training.rows.issue_day[index], model.WALK_FORWARD_SPLITS)
    for key in [(16, 1), (16, 2)]:
        i = grid.ride_index[key]
        expected = np.mean([
            np.mean(np.abs(v - training.y[val][training.rows.ride_idx[val] == i]))
            for v, (_, val) in zip([0.0, 10.0, 20.0, 30.0], folds)
        ])
        assert models[key].cv_mae_minutes == pytest.approx(expected)
    assert models[(16, 1)].cv_mae_minutes != models[(16, 2)].cv_mae_minutes


def test_no_validation_evidence_does_not_yield_maximum_confidence():
    """Zero validation evidence must not report confidence 1.0."""
    assert model._confidence([], 40.0) == (FALLBACK_CONFIDENCE, 0.0)


def test_confidence_comes_from_the_cv_error_relative_to_the_mean():
    assert model._confidence([5.0, 15.0], 40.0) == (pytest.approx(0.75), 10.0)
    assert model._confidence([1.0], 0.0) == (0.0, 1.0)  # a zero mean counts as one minute


def test_confidence_is_bounded_even_when_cv_error_exceeds_the_mean(monkeypatch, unguarded):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    _, _, models = _trained(_waits(1, 30))
    assert models[(16, 1)].confidence == 0.0 and models[(16, 1)].cv_mae_minutes > 30


def test_ride_columns_are_the_park_and_the_rides_grid_index():
    grid = WaitGrid.from_waits({(16, 5, DAY0, 9): HourlyWait(1.0, 1), (17, 5, DAY0, 9): HourlyWait(1.0, 1)})
    X = np.zeros((2, len(FEATURE_NAMES)), dtype=np.float32)
    out = model.with_ride_columns(X, grid, np.array([1, 0]))
    assert out.dtype == np.float32 and out.shape == (2, len(model.MODEL_COLUMNS))
    assert out[:, -2:].tolist() == [[17.0, 1.0], [16.0, 0.0]]
    assert model.MODEL_COLUMNS[-2:] == ["park_id", "ride_code"]


# ---------------------------------------------------------------------------
# Runtime guard (P6)
# ---------------------------------------------------------------------------

class _SeasonalNaive:
    """A stand-in model that predicts the baseline itself, plus `offset` for the ride codes in `off`."""

    def __init__(self, offset=0.0, off=()):
        self.offset, self.off = offset, set(off)

    def predict(self, X):
        out = np.nan_to_num(X[:, model.SEASONAL_NAIVE_COLUMN].astype(float), nan=0.0)
        codes = X[:, model.MODEL_COLUMNS.index("ride_code")].astype(int)
        out[np.isin(codes, list(self.off))] += self.offset
        return out


def _noisy_waits(ride_id, n_days, *, base=40, first=DAY0):
    """Waits that do not repeat weekly, so the seasonal-naive baseline is far from perfect."""
    return {
        (16, ride_id, first + timedelta(days=d), h): HourlyWait(float(base + (d * 37 + ride_id * 11 + h * 5) % 17 - 8), 2)
        for d in range(n_days) for h in HOURS
    }


def _fits(monkeypatch, *models):
    """Make the CV folds' fits, then the final fit, return these stand-ins in order."""
    queue = iter(models)
    monkeypatch.setattr(model, "_fit", lambda X, y: next(queue))


def _latest_fold(training):
    folds = model.issue_date_folds(training.rows.target_day, training.rows.issue_day, model.WALK_FORWARD_SPLITS)
    return folds, folds[-1][1]


def _paired_baseline_mae(training, val, ride_idx):
    """The baseline's MAE over one ride's validation rows that have a baseline, computed independently."""
    mine = val[training.rows.ride_idx[val] == ride_idx]
    baseline = training.X[mine, model.SEASONAL_NAIVE_COLUMN]
    known = ~np.isnan(baseline)
    return float(np.abs(baseline[known] - training.y[mine][known]).mean())


@pytest.mark.parametrize("rows,model_error,baseline_error,expected", [
    (200, 105.0, 100.0, False),      # exactly GUARD_RATIO × the baseline is "no worse"
    (200, 105.01, 100.0, True),
    (199, 10_000.0, 1.0, False),     # too few paired rows to judge
    (0, 0.0, 0.0, False),
    (200, 0.0, 0.0, False),          # both perfect
    (200, 1.0, 0.0, True),           # a perfect baseline beats any error
    (200, 50.0, 100.0, False),
])
def test_the_guard_trips_only_beyond_the_ratio_on_enough_rows(rows, model_error, baseline_error, expected):
    assert model.GUARD_RATIO == 1.05 and model.GUARD_MIN_ROWS == 200
    assert model.PairedErrors(rows, model_error, baseline_error).tripped() is expected


def test_paired_errors_accumulate_and_average():
    errors = model.PairedErrors()
    assert (errors.model_mae, errors.baseline_mae, errors.ratio) == (0.0, 0.0, None)
    errors.add(np.array([1.0, 3.0]), np.array([2.0, 2.0]))
    errors.add(np.array([5.0]), np.array([2.0]))
    assert (errors.rows, errors.model_error, errors.baseline_error) == (3, 9.0, 6.0)
    assert (errors.model_mae, errors.baseline_mae, errors.ratio) == (3.0, 2.0, 1.5)
    assert model.PairedErrors(5, 1.0, 0.0).ratio is None  # perfect baseline: no finite ratio


def test_the_guard_metrics_show_the_headroom_whether_or_not_it_tripped():
    quiet = model.PairedErrors(1000, 4567.891, 5000.0).as_metrics()
    assert quiet == {"rows": 1000, "modelMae": 4.568, "baselineMae": 5.0, "ratio": 0.9136, "limit": 1.05, "tripped": False}
    assert model.PairedErrors(1000, 6000.0, 5000.0).as_metrics()["tripped"] is True
    assert model.PairedErrors(1000, 1.0, 0.0).as_metrics()["ratio"] is None
    json.dumps(quiet)


def test_the_seasonal_naive_column_is_the_baseline_feature():
    assert FEATURE_NAMES[model.SEASONAL_NAIVE_COLUMN] == "seasonal_naive"


def test_a_model_that_loses_to_the_baseline_guards_every_boosted_ride(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    waits = _waits(1, 30, base=10)
    waits.update(_waits(2, 30, base=60))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    trained = train_ride_models(grid, training, grid.n_days)

    assert trained.guard.tripped() and trained.guard.ratio is None  # the weekly baseline is perfect
    _, val = _latest_fold(training)
    for key in [(16, 1), (16, 2)]:
        tm = trained.models[key]
        assert tm.guarded and tm.model is None
        expected = _paired_baseline_mae(training, val, grid.ride_index[key])
        assert (tm.confidence, tm.cv_mae_minutes) == pytest.approx(model._confidence([expected], float(tm.global_mean)))


def test_the_real_model_trips_the_guard_where_the_baseline_is_nearly_perfect(caplog):
    """_waits repeats every week: the baseline's error is tiny, the model's is not."""
    _, _, models = _trained(_waits(1, 30))
    assert models[(16, 1)].guarded
    assert "Runtime guard tripped" in caplog.text and "publish the seasonal-naive baseline" in caplog.text


def test_a_model_that_ties_the_baseline_does_not_trip_the_guard(monkeypatch, caplog):
    caplog.set_level("INFO", logger=model.logger.name)
    monkeypatch.setattr(model, "_fit", lambda X, y: _SeasonalNaive())
    grid = WaitGrid.from_waits(_noisy_waits(1, 30))
    trained = train_ride_models(grid, build_training_set(grid, _no_context), grid.n_days)
    assert trained.guard.ratio == pytest.approx(1.0) and not trained.guard.tripped()
    assert not trained.models[(16, 1)].guarded and trained.models[(16, 1)].model is not None
    assert "Runtime guard: model/baseline MAE ratio 1.000" in caplog.text


def test_one_ride_losing_does_not_trip_the_guard_when_the_model_holds_overall(monkeypatch):
    waits = {}
    for ride in range(1, 11):
        waits.update(_noisy_waits(ride, 30))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    loser = grid.ride_index[(16, 1)]
    monkeypatch.setattr(model, "_fit", lambda X, y: _SeasonalNaive(offset=8.0, off=[loser]))
    X = model.with_ride_columns(training.X, grid, training.rows.ride_idx)
    evidence = model._cross_validate(X, training.y, training.rows.ride_idx, training.rows.target_day, training.rows.issue_day)
    assert evidence.last_fold_by_ride[loser].tripped()  # judged alone, this ride would be guarded
    assert not evidence.last_fold.tripped()

    trained = train_ride_models(grid, training, grid.n_days)
    assert not trained.guard.tripped()
    assert not any(tm.guarded for tm in trained.models.values())


def test_only_the_latest_fold_decides(monkeypatch):
    grid = WaitGrid.from_waits(_noisy_waits(1, 60))
    training = build_training_set(grid, _no_context)
    folds, _ = _latest_fold(training)
    assert len(folds) >= 2

    _fits(monkeypatch, *[_Constant(1000.0)] * (len(folds) - 1), _SeasonalNaive(), _SeasonalNaive())
    calm = train_ride_models(grid, training, grid.n_days)
    assert not calm.guard.tripped() and not calm.models[(16, 1)].guarded

    _fits(monkeypatch, *[_SeasonalNaive()] * (len(folds) - 1), _Constant(1000.0), _SeasonalNaive())
    tripped = train_ride_models(grid, training, grid.n_days)
    assert tripped.guard.tripped() and tripped.models[(16, 1)].guarded


def test_too_few_paired_rows_never_trip_the_guard(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    monkeypatch.setattr(model, "GUARD_MIN_ROWS", 10**12)
    grid, _, _ = _trained(_waits(1, 30))
    trained = train_ride_models(grid, build_training_set(grid, _no_context), grid.n_days)
    assert not trained.guard.tripped() and not trained.models[(16, 1)].guarded


def test_a_fallback_ride_is_never_guarded(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    waits = _waits(1, 30)
    waits.update(_waits(2, 16))
    _, _, models = _trained(waits)
    assert models[(16, 1)].guarded
    assert not models[(16, 2)].guarded and models[(16, 2)].confidence == FALLBACK_CONFIDENCE


def test_a_guarded_ride_the_latest_fold_never_validated_gets_the_fallback_confidence(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    waits = _waits(1, 60)
    waits.update(_waits(2, 20))  # ends long before the latest fold's block
    _, _, models = _trained(waits)
    assert models[(16, 1)].guarded and models[(16, 2)].guarded
    assert (models[(16, 2)].confidence, models[(16, 2)].cv_mae_minutes) == (FALLBACK_CONFIDENCE, 0.0)


def test_without_cross_validation_there_is_no_guard(monkeypatch):
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(1000.0))
    grid = WaitGrid.from_waits(_waits(1, 30))
    trained = train_ride_models(grid, build_training_set(grid, _no_context), grid.n_days, cross_validate=False)
    assert trained.guard is None and not trained.models[(16, 1)].guarded


def test_no_boosted_ride_means_no_guard():
    grid = WaitGrid.from_waits(_waits(1, 16))  # under MIN_SAMPLES
    assert train_ride_models(grid, build_training_set(grid, _no_context), grid.n_days).guard is None


def test_no_possible_fold_means_no_cv_evidence():
    one_day = np.zeros(3, dtype=int)
    X = np.zeros((3, len(model.MODEL_COLUMNS)), dtype=np.float32)
    assert model._cross_validate(X, np.zeros(3), one_day, one_day, one_day) is None


def test_the_guard_pairs_only_latest_fold_rows_that_have_a_baseline(monkeypatch):
    waits = _noisy_waits(1, 30)
    waits.update(_noisy_waits(2, 30, base=70))
    grid = WaitGrid.from_waits(waits)
    training = build_training_set(grid, _no_context)
    X = model.with_ride_columns(training.X, grid, training.rows.ride_idx)
    X[::2, model.SEASONAL_NAIVE_COLUMN] = np.nan
    monkeypatch.setattr(model, "_fit", lambda X, y: _Constant(0.0))
    evidence = model._cross_validate(X, training.y, training.rows.ride_idx, training.rows.target_day, training.rows.issue_day)

    folds, val = _latest_fold(training)
    known = val[~np.isnan(X[val, model.SEASONAL_NAIVE_COLUMN])]
    assert 0 < evidence.last_fold.rows == len(known) < len(val)
    assert evidence.last_fold.model_error == pytest.approx(float(np.abs(training.y[known]).sum()))
    assert evidence.last_fold.baseline_error == pytest.approx(
        float(np.abs(X[known, model.SEASONAL_NAIVE_COLUMN] - training.y[known]).sum()))
    by_ride = evidence.last_fold_by_ride.values()
    assert sum(e.rows for e in by_ride) == evidence.last_fold.rows
    assert sum(e.model_error for e in by_ride) == pytest.approx(evidence.last_fold.model_error)
    # Each ride's own CV MAE still covers every validation row of every fold.
    i = grid.ride_index[(16, 1)]
    assert evidence.fold_maes[i] == pytest.approx([
        np.abs(training.y[v][training.rows.ride_idx[v] == i]).mean() for _, v in folds
    ])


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
            raise AssertionError("never call the model with no rows")

    tm = TrainedModel(Exploding(), 0.5, 1.0, {}, 0)
    assert predict_waits(tm, np.empty((0, len(FEATURE_NAMES)), dtype=np.float32), np.empty(0)).size == 0


def test_mismatched_rows_and_hours_are_rejected():
    tm = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {}, 0)
    with pytest.raises(ValueError):
        predict_waits(tm, np.zeros((2, len(FEATURE_NAMES)), dtype=np.float32), np.array([9]))


def _guarded(hour_means=None, global_mean=0):
    return TrainedModel(None, 0.8, 2.0, hour_means or {}, global_mean, guarded=True)


def _with_baseline(values):
    X = np.zeros((len(values), len(FEATURE_NAMES)), dtype=np.float32)
    X[:, model.SEASONAL_NAIVE_COLUMN] = values
    return X


def test_a_guarded_ride_publishes_the_rounded_clipped_baseline():
    X = _with_baseline([29.6, 29.4, -3.0, 512.0])
    assert predict_waits(_guarded(), X, np.array([14] * 4)).tolist() == [30, 29, 0, MAX_PREDICTED_WAIT]


def test_a_guarded_ride_without_a_baseline_uses_the_hour_mean_then_the_global_mean():
    X = _with_baseline([np.nan, np.nan, 12.0])
    assert predict_waits(_guarded({14: 42}, 17), X, np.array([14, 15, 16])).tolist() == [42, 17, 12]


def test_a_guarded_ride_rejects_a_matrix_with_the_wrong_columns():
    with pytest.raises(ValueError, match="columns"):
        predict_waits(_guarded(), np.zeros((1, len(FEATURE_NAMES) - 1), dtype=np.float32), np.array([14]))


def test_a_guarded_ride_with_no_rows_predicts_nothing():
    assert predict_waits(_guarded(), np.empty((0, len(FEATURE_NAMES)), dtype=np.float32), np.empty(0)).size == 0


def test_trained_models_are_unguarded_by_default():
    assert TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {}, 0).guarded is False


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
