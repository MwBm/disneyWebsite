"""features.py: the one feature builder shared by training, serving and the backtest."""

import math
from datetime import date, timedelta

import numpy as np
import pytest

import features
from features import (
    BASELINE_LOOKBACK_DAYS,
    FEATURE_LOOKBACK_DAYS,
    FEATURE_NAMES,
    TRAINING_HORIZONS,
    HourlyWait,
    WaitGrid,
    build_training_set,
    calendar_values,
    context_values,
    feature_matrix,
    issue_date_folds,
    issue_lag_features,
    issue_rows,
    same_weekday_weeks_back,
    seasonal_naive_values,
    serving_rows,
    training_rows,
)
from schemas import DateContext

ISSUE = date(2026, 12, 6)  # a Sunday


def _w(avg, n=2):
    return HourlyWait(float(avg), n)


def _no_context(park_id, target, issue):
    return None


def _grid(waits, first=ISSUE - timedelta(days=60), last=ISSUE + timedelta(days=40), rides=None):
    return WaitGrid.from_waits(waits, rides, first_day=first, last_day=last)


def _row(grid, target, hour, issue=ISSUE, ride=(16, 1)):
    return issue_rows([grid.ride_index[ride]], [grid.offset(target)], [hour], [grid.offset(issue)])


def _lags(grid, target, hour, issue=ISSUE, ride=(16, 1)):
    return {k: float(v[0]) for k, v in issue_lag_features(grid, _row(grid, target, hour, issue, ride)).items()}


# ---------------------------------------------------------------------------
# Grid
# ---------------------------------------------------------------------------

def test_grid_places_each_wait_at_its_ride_day_and_hour_and_nan_elsewhere():
    grid = _grid({(16, 1, ISSUE, 14): _w(30), (17, 1, ISSUE, 14): _w(50)})
    assert grid.ride_keys == ((16, 1), (17, 1))
    assert grid.values[0, grid.offset(ISSUE), 14] == 30
    assert grid.values[1, grid.offset(ISSUE), 14] == 50
    assert np.isnan(grid.values[0, grid.offset(ISSUE), 15])
    assert np.isnan(grid.values).sum() == grid.values.size - 2


def test_grid_bounds_default_to_the_data():
    grid = WaitGrid.from_waits({(16, 1, ISSUE, 9): _w(1), (16, 1, ISSUE + timedelta(days=3), 9): _w(2)})
    assert grid.first_day == ISSUE and grid.n_days == 4


def test_grid_drops_waits_outside_its_days_or_rides():
    waits = {(16, 1, ISSUE - timedelta(days=100), 9): _w(1), (16, 2, ISSUE, 9): _w(2), (16, 1, ISSUE, 9): _w(3)}
    grid = _grid(waits, rides=[(16, 1)])
    assert grid.ride_keys == ((16, 1),)
    assert np.nansum(grid.values) == 3


def test_grid_with_no_waits_but_bounds_is_all_nan():
    grid = WaitGrid.from_waits({}, [(16, 1)], first_day=ISSUE, last_day=ISSUE + timedelta(days=1))
    assert grid.values.shape == (1, 2, 24) and np.isnan(grid.values).all()


def test_grid_with_last_day_before_first_has_no_days():
    grid = WaitGrid.from_waits({}, [(16, 1)], first_day=ISSUE, last_day=ISSUE - timedelta(days=1))
    assert grid.n_days == 0
    assert np.isnan(grid.gather(np.array([0]), np.array([0]), np.array([9])))[0]


def test_gather_outside_the_grid_is_nan_not_an_error():
    grid = _grid({(16, 1, ISSUE, 9): _w(5)})
    out = grid.gather(np.array([0, 0, 0]), np.array([-1, grid.offset(ISSUE), grid.n_days + 5]), np.array([9, 9, 9]))
    assert np.isnan(out[0]) and out[1] == 5 and np.isnan(out[2])


def test_window_mean_averages_every_open_hour_in_the_day_range():
    waits = {(16, 1, ISSUE - timedelta(days=2), 9): _w(10), (16, 1, ISSUE - timedelta(days=2), 10): _w(20),
             (16, 1, ISSUE - timedelta(days=1), 9): _w(60), (16, 1, ISSUE, 9): _w(999)}
    grid = _grid(waits)
    i = grid.offset(ISSUE)
    assert grid.window_mean(np.array([0]), np.array([i - 2]), np.array([i]))[0] == 30
    assert np.isnan(grid.window_mean(np.array([0]), np.array([i - 10]), np.array([i - 5]))[0])
    # Clipped to the grid at both ends.
    assert grid.window_mean(np.array([0]), np.array([-500]), np.array([10_000]))[0] == pytest.approx((10 + 20 + 60 + 999) / 4)


def test_grid_rejects_values_of_the_wrong_shape():
    with pytest.raises(ValueError):
        WaitGrid([(16, 1)], ISSUE, np.zeros((2, 3, 24)))
    with pytest.raises(ValueError):
        WaitGrid([(16, 1)], ISSUE, np.zeros((1, 3, 23)))


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------

def test_issue_rows_rejects_a_target_before_its_issue_date():
    with pytest.raises(ValueError, match="before its issue date"):
        issue_rows([0], [5], [9], [6])


def test_issue_rows_rejects_an_impossible_hour():
    with pytest.raises(ValueError, match="hour"):
        issue_rows([0], [5], [24], [5])


def test_issue_rows_rejects_ragged_columns():
    with pytest.raises(ValueError, match="same length"):
        issue_rows([0, 0], [5], [9], [5])


@pytest.mark.parametrize("horizon,weeks", [(0, 1), (1, 1), (6, 1), (7, 2), (8, 2), (13, 2), (14, 3), (28, 5), (29, 5)])
def test_the_latest_same_weekday_before_the_issue_date(horizon, weeks):
    assert int(same_weekday_weeks_back(np.array([horizon]))[0]) == weeks
    target = ISSUE + timedelta(days=horizon)
    latest = target - timedelta(days=7 * weeks)
    assert latest < ISSUE <= latest + timedelta(days=7)


# ---------------------------------------------------------------------------
# Issue-date lag features
# ---------------------------------------------------------------------------

def test_same_weekday_lags_are_the_last_two_same_weekdays_before_the_issue_date():
    target = ISSUE + timedelta(days=9)  # horizon 9: target − 7 is after the issue date
    waits = {(16, 1, target - timedelta(days=7 * k), 14): _w(10 * k) for k in range(1, 5)}
    lags = _lags(_grid(waits), target, 14)
    assert lags["same_weekday_1"] == 20  # two weeks back: the latest before the issue date
    assert lags["same_weekday_2"] == 30


def test_a_closed_same_weekday_is_nan_not_skipped_and_not_zero():
    target = ISSUE + timedelta(days=1)
    waits = {(16, 1, target - timedelta(days=14), 14): _w(40)}  # last week closed
    lags = _lags(_grid(waits), target, 14)
    assert math.isnan(lags["same_weekday_1"])
    assert lags["same_weekday_2"] == 40


def test_recent_stats_cover_the_seven_days_before_the_issue_date_at_that_hour():
    waits = {(16, 1, ISSUE - timedelta(days=d), 14): _w(v) for d, v in ((1, 10), (3, 20), (7, 30), (8, 999))}
    waits[(16, 1, ISSUE, 14)] = _w(999)
    waits[(16, 1, ISSUE - timedelta(days=1), 15)] = _w(999)  # another hour
    lags = _lags(_grid(waits), ISSUE + timedelta(days=20), 14)
    assert lags["recent_mean_7d"] == 20
    assert lags["recent_std_7d"] == pytest.approx(np.std([10, 20, 30]))


def test_recent_std_of_a_single_value_is_nan_not_zero():
    waits = {(16, 1, ISSUE - timedelta(days=2), 14): _w(25)}
    lags = _lags(_grid(waits), ISSUE, 14)
    assert lags["recent_mean_7d"] == 25
    assert math.isnan(lags["recent_std_7d"])


def test_no_history_at_all_makes_every_wait_feature_nan():
    lags = _lags(_grid({(16, 2, ISSUE - timedelta(days=1), 14): _w(5)}, rides=[(16, 1), (16, 2)]), ISSUE + timedelta(days=3), 14)
    for name in ("same_weekday_1", "same_weekday_2", "recent_mean_7d", "recent_std_7d", "seasonal_naive"):
        assert math.isnan(lags[name]), name


def test_an_issue_date_before_the_grid_starts_reads_nothing():
    grid = _grid({(16, 1, ISSUE, 14): _w(5)}, first=ISSUE)
    lags = _lags(grid, ISSUE + timedelta(days=1), 14, issue=ISSUE)
    assert math.isnan(lags["recent_mean_7d"]) and math.isnan(lags["seasonal_naive"])


# ---------------------------------------------------------------------------
# Seasonal naive (the baseline and the feature)
# ---------------------------------------------------------------------------

def _naive(waits, target, hour, issue=ISSUE):
    grid = _grid(waits, first=issue - timedelta(days=80))
    return float(seasonal_naive_values(grid, _row(grid, target, hour, issue))[0])


def test_seasonal_naive_is_the_median_of_the_four_weeks_before_the_issue_date():
    target = ISSUE + timedelta(days=4)
    waits = {(16, 1, target - timedelta(days=7 * k), 14): _w(v) for k, v in zip(range(1, 6), (10, 40, 20, 30, 999))}
    assert _naive(waits, target, 14) == 25.0


def test_seasonal_naive_never_reads_the_issue_date_or_later():
    target = ISSUE + timedelta(days=7)
    waits = {(16, 1, ISSUE, 14): _w(999), (16, 1, ISSUE - timedelta(days=7), 14): _w(10)}
    assert _naive(waits, target, 14) == 10.0


def test_seasonal_naive_fallback_ride_mean_reads_only_the_lookback_window():
    target = ISSUE + timedelta(days=4)
    waits = {
        (16, 1, ISSUE - timedelta(days=BASELINE_LOOKBACK_DAYS + 1), 9): _w(999),  # too old
        (16, 1, ISSUE - timedelta(days=BASELINE_LOOKBACK_DAYS), 9): _w(40),       # oldest day in the window
        (16, 1, ISSUE - timedelta(days=20), 9): _w(20),
    }
    assert _naive(waits, target, 15) == 30.0


def test_seasonal_naive_same_hour_fallback_uses_two_weeks():
    waits = {(16, 1, ISSUE - timedelta(days=d), 14): _w(v) for d, v in ((1, 10), (2, 20), (4, 60), (15, 999))}
    assert _naive(waits, ISSUE + timedelta(days=4), 14) == 20.0


def test_seasonal_naive_matches_a_plain_python_reading_of_the_rule():
    rng = np.random.default_rng(7)
    waits = {
        (16, 1, ISSUE - timedelta(days=d), h): _w(rng.integers(5, 90))
        for d in range(1, 60) for h in range(9, 21) if rng.random() < 0.6
    }

    def reference(target, hour):
        weekday = [waits[(16, 1, target - timedelta(days=7 * k), hour)].avg_wait
                   for k in range(1, 20)
                   if ISSUE - timedelta(days=28) <= target - timedelta(days=7 * k) < ISSUE
                   and (16, 1, target - timedelta(days=7 * k), hour) in waits]
        if weekday:
            return float(np.median(weekday))
        same = [waits[(16, 1, ISSUE - timedelta(days=d), hour)].avg_wait for d in range(1, 15)
                if (16, 1, ISSUE - timedelta(days=d), hour) in waits]
        if same:
            return float(np.median(same))
        rest = [w.avg_wait for (p, r, d, h), w in waits.items() if ISSUE - timedelta(days=35) <= d < ISSUE]
        return float(np.mean(rest)) if rest else math.nan

    for horizon in (0, 1, 3, 6, 7, 13, 14, 20, 28, 29):
        for hour in (9, 14, 20):
            target = ISSUE + timedelta(days=horizon)
            assert _naive(waits, target, hour) == pytest.approx(reference(target, hour)), (horizon, hour)


# ---------------------------------------------------------------------------
# Context and calendar values
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["tier", "has_special_event", "temp_high", "temp_range", "precip_mm", "is_rainy", "is_extreme_heat"])
def test_unknown_context_is_nan_never_a_default(name):
    assert math.isnan(context_values(None)[name])
    assert math.isnan(context_values(DateContext())[name])


def test_a_known_false_special_event_is_zero_not_nan():
    assert context_values(DateContext(has_special_event=False))["has_special_event"] == 0.0


def test_temp_range_is_nan_when_either_temperature_is_unknown():
    assert math.isnan(context_values(DateContext(temp_high=80))["temp_range"])
    assert context_values(DateContext(temp_high=80, temp_low=60))["temp_range"] == 20


@pytest.mark.parametrize("precip,rainy", [(0.0, 0.0), (2.49, 0.0), (2.5, 1.0), (10.0, 1.0)])
def test_rain_is_derived_from_precipitation_at_the_shared_threshold(precip, rainy):
    assert context_values(DateContext(precip_mm=precip))["is_rainy"] == rainy


@pytest.mark.parametrize("high,hot", [(95.0, 0.0), (95.1, 1.0)])
def test_extreme_heat_is_above_95(high, hot):
    assert context_values(DateContext(temp_high=high))["is_extreme_heat"] == hot


def test_calendar_values_come_from_the_park_date():
    christmas = calendar_values(date(2026, 12, 25))
    assert christmas["is_holiday"] == 1.0 and christmas["is_school_break"] == 1.0 and christmas["weekday"] == 4.0
    ordinary = calendar_values(date(2026, 10, 14))
    assert ordinary["is_holiday"] == 0.0 and ordinary["is_school_break"] == 0.0
    assert calendar_values(date(2026, 12, 6))["is_weekend"] == 1.0


def test_removed_context_fields_are_rejected():
    with pytest.raises(Exception):
        DateContext(is_holiday=True)


# ---------------------------------------------------------------------------
# Feature matrix
# ---------------------------------------------------------------------------

def test_feature_matrix_has_every_feature_in_order_as_float32():
    waits = {(16, 1, ISSUE - timedelta(days=7), 14): _w(30)}
    grid = _grid(waits)
    target = ISSUE + timedelta(days=0)
    context = DateContext(tier=3, has_special_event=True, temp_high=80, temp_low=60, precip_mm=0)
    X = feature_matrix(grid, _row(grid, target, 14), lambda p, t, i: context)
    assert X.dtype == np.float32 and X.shape == (1, len(FEATURE_NAMES))
    row = dict(zip(FEATURE_NAMES, X[0]))
    assert row["hour"] == 14 and row["weekday"] == ISSUE.weekday() and row["month"] == 12
    assert row["tier"] == 3 and row["has_special_event"] == 1 and row["temp_range"] == 20
    assert not any(name.endswith(("_x_weekday", "_x_weekend", "_x_school_break")) for name in FEATURE_NAMES)
    assert row["same_weekday_1"] == 30 and row["seasonal_naive"] == 30


def test_feature_names_are_unique_and_the_issue_features_are_present():
    assert len(set(FEATURE_NAMES)) == len(FEATURE_NAMES)
    assert {"same_weekday_1", "same_weekday_2", "recent_mean_7d", "recent_std_7d", "seasonal_naive"} <= set(FEATURE_NAMES)
    # A global model learned drift from horizon_days (P5); the lags' ages carry the horizon instead.
    assert "horizon_days" not in FEATURE_NAMES
    # Dropped in P3: they cannot be known for a future slot.
    assert not {"pct_rides_open", "is_headliner_open", "lag_7d_wait", "rolling_7d_mean"} & set(FEATURE_NAMES)


def test_context_for_is_asked_with_the_park_target_and_issue_dates():
    calls = []
    grid = _grid({(17, 5, ISSUE - timedelta(days=1), 14): _w(30)})
    feature_matrix(grid, _row(grid, ISSUE + timedelta(days=3), 14, ride=(17, 5)), lambda p, t, i: calls.append((p, t, i)))
    assert calls == [(17, ISSUE + timedelta(days=3), ISSUE)]


def test_context_is_computed_once_per_park_target_and_issue(monkeypatch):
    calls = []
    grid = _grid({(16, 1, ISSUE - timedelta(days=1), h): _w(30) for h in range(9, 21)})
    rows = issue_rows([0] * 24, [grid.offset(ISSUE + timedelta(days=d)) for d in (1, 2) for _ in range(12)],
                      [h for _ in (1, 2) for h in range(9, 21)], [grid.offset(ISSUE)] * 24)
    feature_matrix(grid, rows, lambda p, t, i: calls.append(t))
    assert sorted(calls) == [ISSUE + timedelta(days=1), ISSUE + timedelta(days=2)]


def test_feature_matrix_in_chunks_equals_one_pass(monkeypatch):
    waits = {(16, 1, ISSUE - timedelta(days=d), h): _w(d + h) for d in range(1, 40) for h in range(9, 21)}
    grid = _grid(waits)
    rows, _ = training_rows(grid, before_day=grid.offset(ISSUE))
    whole = feature_matrix(grid, rows, _no_context)
    monkeypatch.setattr(features, "FEATURE_CHUNK_ROWS", 37)
    np.testing.assert_array_equal(feature_matrix(grid, rows, _no_context), whole)


def test_feature_matrix_of_no_rows_is_empty():
    grid = _grid({})
    assert feature_matrix(grid, issue_rows([], [], [], []), _no_context).shape == (0, len(FEATURE_NAMES))


# ---------------------------------------------------------------------------
# Training rows
# ---------------------------------------------------------------------------

def test_every_open_hour_becomes_one_row_per_training_horizon():
    waits = {(16, 1, ISSUE - timedelta(days=1), 14): _w(30), (16, 1, ISSUE - timedelta(days=2), 15): _w(40)}
    grid = _grid(waits)
    rows, y = training_rows(grid, before_day=grid.offset(ISSUE))
    assert len(rows) == 2 * len(TRAINING_HORIZONS)
    assert sorted(set((rows.target_day - rows.issue_day).tolist())) == sorted(TRAINING_HORIZONS)
    assert sorted(set(y.tolist())) == [30, 40]


def test_training_rows_stop_before_the_cutoff_day():
    waits = {(16, 1, ISSUE - timedelta(days=1), 14): _w(30), (16, 1, ISSUE, 14): _w(999), (16, 1, ISSUE + timedelta(days=1), 14): _w(999)}
    grid = _grid(waits)
    rows, y = training_rows(grid, before_day=grid.offset(ISSUE))
    assert set(y.tolist()) == {30} and (rows.target_day < grid.offset(ISSUE)).all()


def test_training_rows_are_sorted_by_ride_then_target_day():
    waits = {(p, r, ISSUE - timedelta(days=d), 9): _w(1) for p, r in ((16, 2), (16, 1), (17, 1)) for d in (5, 1, 3)}
    grid = _grid(waits)
    rows, _ = training_rows(grid)
    order = list(zip(rows.ride_idx.tolist(), rows.target_day.tolist()))
    assert order == sorted(order)


def test_training_rows_reject_a_negative_horizon():
    grid = _grid({(16, 1, ISSUE, 9): _w(1)})
    with pytest.raises(ValueError):
        training_rows(grid, horizons=(0, -1))


def test_training_set_ride_slice_selects_one_ride_before_a_day():
    waits = {(p, r, ISSUE - timedelta(days=d), 9): _w(d) for p, r in ((16, 1), (16, 2)) for d in range(1, 11)}
    grid = _grid(waits)
    training = build_training_set(grid, _no_context, horizons=(0,))
    cut = grid.offset(ISSUE - timedelta(days=4))
    rows = training.ride_slice(grid.ride_index[(16, 2)], cut)
    assert (training.rows.ride_idx[rows] == grid.ride_index[(16, 2)]).all()
    assert sorted(training.y[rows].tolist()) == [5, 6, 7, 8, 9, 10]


def test_training_set_ride_slice_of_an_unknown_ride_is_empty():
    grid = _grid({(16, 1, ISSUE - timedelta(days=1), 9): _w(1)})
    training = build_training_set(grid, _no_context)
    rows = training.ride_slice(99, grid.n_days)
    assert rows.stop - rows.start == 0


# ---------------------------------------------------------------------------
# Issue-date folds
# ---------------------------------------------------------------------------

def _fold_rows(n_days, horizons=TRAINING_HORIZONS):
    target = np.repeat(np.arange(n_days), len(horizons))
    issue = target - np.tile(np.asarray(horizons), n_days)
    return target, issue


def test_every_validation_row_was_issued_after_all_its_training_targets():
    target, issue = _fold_rows(100)
    folds = issue_date_folds(target, issue, 4)
    assert len(folds) == 4
    for train, val in folds:
        assert target[train].max() < issue[val].min()


def test_training_windows_expand_fold_by_fold():
    target, issue = _fold_rows(100)
    sizes = [len(train) for train, _ in issue_date_folds(target, issue, 4)]
    assert sizes == sorted(sizes) and len(set(sizes)) == 4


def test_long_horizon_rows_validate_in_the_block_of_their_issue_date():
    target, issue = _fold_rows(100, horizons=(28,))
    for train, val in issue_date_folds(target, issue, 4):
        # Every h28 validation row's own target lies 28 days after its block.
        assert (target[val] - issue[val] == 28).all()
        assert target[train].max() < issue[val].min()


@pytest.mark.parametrize("n_days", [0, 1])
def test_too_few_days_for_any_fold_gives_no_folds(n_days):
    target, issue = _fold_rows(n_days)
    assert issue_date_folds(target, issue, 4) == []


def test_folds_are_capped_by_the_number_of_days():
    target, issue = _fold_rows(3, horizons=(0,))
    assert len(issue_date_folds(target, issue, 4)) == 2


# ---------------------------------------------------------------------------
# Serving rows
# ---------------------------------------------------------------------------

def test_serving_rows_cover_every_ride_and_target_and_skip_unknown_rides():
    grid = _grid({(16, 1, ISSUE - timedelta(days=1), 9): _w(1), (16, 2, ISSUE - timedelta(days=1), 9): _w(1)})
    targets = [(ISSUE, 9), (ISSUE + timedelta(days=1), 9), (ISSUE, 9)]
    rows, labels = serving_rows(grid, [(16, 1), (16, 2), (16, 99)], targets, ISSUE)
    assert len(rows) == len(labels) == 4
    assert {label[0] for label in labels} == {(16, 1), (16, 2)}
    assert (rows.issue_day == grid.offset(ISSUE)).all()


def test_the_lookback_constant_covers_every_rule():
    # same_weekday_2 at the longest served horizon (29) reads target − 42 = issue − 13;
    # the seasonal naive's ride-mean fallback reads 35 days back.
    assert FEATURE_LOOKBACK_DAYS >= max(BASELINE_LOOKBACK_DAYS, 7 * int(same_weekday_weeks_back(np.array([29]))[0] + 1) - 29)
