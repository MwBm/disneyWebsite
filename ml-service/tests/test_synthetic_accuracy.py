"""Synthetic-truth accuracy: the model must hold its accuracy at long horizons.

Rides follow a known weekly and daily pattern with noise and a persistent
level shift partway through. P2 trained lags relative to the target date but
served them with every day from the issue date on unknown (NaN): the model had
never seen those NaNs and its long-horizon forecasts drifted (production bias
+3.4 at 28 days). The issue-date features fix that by construction; these
tests keep it fixed, and the last one proves the bias check catches the P2
setup.

The world starts in late August so the scored issue dates (January–February)
sit after the shift and away from the summer school break: calendar flags have
no effect in this world, and a history that only ever saw spring break before
the shift would teach the model a spurious "school break = quiet".
"""

from datetime import date, timedelta

import numpy as np
import pytest

from features import (
    HourlyWait,
    WaitGrid,
    build_training_set,
    feature_matrix,
    issue_rows,
    seasonal_naive_values,
    serving_rows,
)
from model import predict_waits, train_ride_models

START = date(2025, 8, 25)
N_DAYS = 230
SHIFT_DAY = 100
RIDES = (1, 2, 3, 4)
HOURS = range(9, 21)
ISSUE_OFFSETS = range(150, 200, 4)  # last issue 198 + 28 days of actuals < N_DAYS
HORIZONS = (7, 14, 28)
MAX_BIAS = 1.0
BASELINE_SLACK = 1.05


def _no_context(park_id, target, issue):
    return None


def build_world(seed: int = 2026) -> WaitGrid:
    rng = np.random.default_rng(seed)
    waits = {}
    for ride in RIDES:
        base = 20 + 10 * ride
        weekly = rng.normal(0, 6, 7)
        for d in range(N_DAYS):
            day = START + timedelta(days=d)
            level = 15.0 if d >= SHIFT_DAY else 0.0
            for hour in HOURS:
                shape = 12 * np.sin((hour - 9) / 11 * np.pi)
                waits[(16, ride, day, hour)] = HourlyWait(max(0.0, base + shape + weekly[day.weekday()] + level + rng.normal(0, 3)), 2)
    return WaitGrid.from_waits(waits)


@pytest.fixture(scope="module")
def grid():
    return build_world()


@pytest.fixture(scope="module")
def errors(grid):
    """horizon -> (model errors, baseline errors), predicted − actual, over every origin, ride and hour."""
    training = build_training_set(grid, _no_context)
    out = {h: ([], []) for h in HORIZONS}
    for issue_offset in ISSUE_OFFSETS:
        models = train_ride_models(grid, training, issue_offset, cross_validate=False).models
        issue = grid.day(issue_offset)
        for horizon, (model_errors, baseline_errors) in out.items():
            rows, labels = serving_rows(grid, sorted(models), [(issue + timedelta(days=horizon), h) for h in HOURS], issue)
            X = feature_matrix(grid, rows, _no_context)
            baseline = seasonal_naive_values(grid, rows)
            actual = grid.values[rows.ride_idx, rows.target_day, rows.hour]
            for key, model in models.items():
                index = np.array([i for i, label in enumerate(labels) if label[0] == key])
                model_errors.extend(predict_waits(model, X[index], rows.hour[index]) - actual[index])
                baseline_errors.extend(baseline[index] - actual[index])
    return {h: (np.asarray(m, dtype=float), np.asarray(b, dtype=float)) for h, (m, b) in out.items()}


@pytest.mark.parametrize("horizon", [14, 28])
def test_long_horizon_forecasts_are_unbiased(errors, horizon):
    model_errors, _ = errors[horizon]
    assert abs(model_errors.mean()) < MAX_BIAS


@pytest.mark.parametrize("horizon", HORIZONS)
def test_the_model_is_no_worse_than_the_seasonal_naive_baseline(errors, horizon):
    model_errors, baseline_errors = errors[horizon]
    assert np.abs(model_errors).mean() <= BASELINE_SLACK * np.abs(baseline_errors).mean()


def test_every_origin_ride_and_hour_is_scored(errors):
    for model_errors, baseline_errors in errors.values():
        assert len(model_errors) == len(baseline_errors) == len(ISSUE_OFFSETS) * len(RIDES) * len(HOURS)


def test_the_bias_check_catches_the_p2_target_anchored_setup(grid):
    """Train at horizon 0 only and serve with target-relative lags, future days unknown: P2's skew."""
    training = build_training_set(grid, _no_context, horizons=(0,))
    errors = []
    for issue_offset in ISSUE_OFFSETS:
        models = train_ride_models(grid, training, issue_offset, cross_validate=False).models
        known = np.arange(grid.n_days)[None, :, None] < issue_offset
        masked = WaitGrid(grid.ride_keys, grid.first_day, np.where(known, grid.values, np.nan))
        target = issue_offset + 28
        for key, model in models.items():
            i = grid.ride_index[key]
            rows = issue_rows([i] * len(HOURS), [target] * len(HOURS), list(HOURS), [target] * len(HOURS))
            predicted = predict_waits(model, feature_matrix(masked, rows, _no_context), rows.hour)
            errors.extend(predicted - grid.values[i, target, list(HOURS)])
    assert abs(np.mean(errors)) >= MAX_BIAS
