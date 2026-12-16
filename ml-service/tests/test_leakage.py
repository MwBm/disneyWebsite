"""Future poisoning: nothing on or after the issue date may reach a forecast issued that day.

Each test runs a path twice, once on clean history and once with every hour
from the issue date on replaced by 999 minutes (closed hours included), and
requires identical output. One test per path: the shared feature builder, the
baseline, the training rows, the CV folds, the backtest and the nightly job
(test_pipeline.py) each slice history their own way, and each slice could be
off by one.
"""

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest

import backtest
from baseline import baseline_slot_predictions
from common import PARK_TZ
from features import (
    HourlyWait,
    WaitGrid,
    build_training_set,
    feature_matrix,
    issue_date_folds,
    serving_rows,
)
from model import WALK_FORWARD_SPLITS
from pipeline import as_of_context_for

ISSUE = date(2026, 11, 20)
RIDES = [(16, 1), (16, 2), (17, 1)]
FIRST = ISSUE - timedelta(days=120)
LAST = ISSUE + timedelta(days=40)
POISON = 999.0


def _clean():
    rng = np.random.default_rng(3)
    return {
        (p, r, FIRST + timedelta(days=d), h): HourlyWait(float(rng.integers(5, 80)), 2)
        for p, r in RIDES for d in range((LAST - FIRST).days + 1) for h in range(9, 22)
        if rng.random() < 0.9
    }


def _poisoned(waits, from_day):
    out = {k: w for k, w in waits.items() if k[2] < from_day}
    day = from_day
    while day <= LAST:
        for p, r in RIDES:
            for h in range(0, 24):
                out[(p, r, day, h)] = HourlyWait(POISON, 2)
        day += timedelta(days=1)
    return out


@pytest.fixture(scope="module")
def clean():
    return _clean()


def _grid(waits):
    return WaitGrid.from_waits(waits, RIDES, first_day=FIRST, last_day=LAST)


def _context_for(park_id, target, issue):
    return None


def test_the_poison_really_changes_the_grid(clean):
    assert not np.array_equal(_grid(clean).values, _grid(_poisoned(clean, ISSUE)).values, equal_nan=True)


@pytest.mark.parametrize("horizon", [0, 1, 6, 7, 13, 14, 28, 29])
def test_features_never_read_the_issue_date_or_later(clean, horizon):
    targets = [(ISSUE + timedelta(days=horizon), h) for h in range(8, 23)]
    clean_grid, poisoned_grid = _grid(clean), _grid(_poisoned(clean, ISSUE))
    clean_rows, _ = serving_rows(clean_grid, RIDES, targets, ISSUE)
    poisoned_rows, _ = serving_rows(poisoned_grid, RIDES, targets, ISSUE)
    np.testing.assert_array_equal(
        feature_matrix(clean_grid, clean_rows, _context_for),
        feature_matrix(poisoned_grid, poisoned_rows, _context_for),
    )


def test_the_baseline_never_reads_the_issue_date_or_later(clean):
    slots = [datetime(ISSUE.year, ISSUE.month, ISSUE.day, 9, tzinfo=PARK_TZ).astimezone(timezone.utc) + timedelta(hours=k) for k in range(0, 24 * 29, 5)]
    assert baseline_slot_predictions(clean, RIDES, slots, ISSUE) == baseline_slot_predictions(_poisoned(clean, ISSUE), RIDES, slots, ISSUE)


def test_training_rows_before_a_day_ignore_that_day_and_later(clean):
    clean_set = build_training_set(_grid(clean), _context_for)
    poisoned_set = build_training_set(_grid(_poisoned(clean, ISSUE)), _context_for)
    cut = _grid(clean).offset(ISSUE)
    keep_clean = clean_set.rows.target_day < cut
    keep_poisoned = poisoned_set.rows.target_day < cut
    np.testing.assert_array_equal(clean_set.X[keep_clean], poisoned_set.X[keep_poisoned])
    np.testing.assert_array_equal(clean_set.y[keep_clean], poisoned_set.y[keep_poisoned])
    assert (poisoned_set.y[~keep_poisoned] == POISON).all()


def test_cv_training_rows_ignore_everything_from_their_validation_block_on(clean):
    grid = _grid(clean)
    training = build_training_set(grid, _context_for)
    ride = training.ride_slice(0, grid.offset(ISSUE))
    target, issue = training.rows.target_day[ride], training.rows.issue_day[ride]
    folds = issue_date_folds(target, issue, WALK_FORWARD_SPLITS)
    assert len(folds) == WALK_FORWARD_SPLITS
    for train, val in folds:
        start = int(issue[val].min())
        assert target[train].max() < start
        poisoned = build_training_set(_grid(_poisoned(clean, grid.day(start))), _context_for)
        np.testing.assert_array_equal(poisoned.X[ride][train], training.X[ride][train])
        np.testing.assert_array_equal(poisoned.y[ride][train], training.y[ride][train])


def _backtest_points(waits, origins):
    grid = _grid(waits)
    context_for = as_of_context_for({}, {})
    training = build_training_set(grid, context_for)
    return backtest.backtest(grid, training, waits, origins, [0, 1, 7, 28], context_for)


@pytest.mark.parametrize("origin", [
    datetime(2026, 11, 20, 14, 0, tzinfo=timezone.utc),  # 06:00 PST on the issue date
    datetime(2026, 11, 21, 6, 17, tzinfo=timezone.utc),  # 22:17 PST: late on the issue date
])
def test_the_backtest_never_reads_the_issue_date_or_later(clean, origin):
    clean_points = _backtest_points(clean, [origin])
    assert clean_points
    assert clean_points == _backtest_points(_poisoned(clean, ISSUE), [origin])
