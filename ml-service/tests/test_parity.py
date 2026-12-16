"""Train/serve parity: training, the nightly job and the backtest build identical features.

A training row for (ride, target, horizon h) is issued on target − h. The
nightly job builds the same row from a grid of only the days before its issue
date (pipeline.history_grid); the backtest builds it from a grid of all
history. All three must give the same vector, bit for bit, across horizons on
both sides of every same-weekday boundary, DST changes, gaps and both parks.
"""

from datetime import date, timedelta

import numpy as np
import pytest

from features import (
    FEATURE_LOOKBACK_DAYS,
    FEATURE_NAMES,
    TRAINING_HORIZONS,
    HourlyWait,
    WaitGrid,
    build_training_set,
    feature_matrix,
    serving_rows,
)
from pipeline import history_grid
from schemas import DateContext

PARKS_RIDES = [(16, 1), (16, 2), (17, 1)]
FIRST = date(2026, 1, 1)
LAST = date(2026, 12, 31)
# Days with no data at all (closures, collection outages) and a ride gap.
GAP_DAYS = {date(2026, 3, 1) + timedelta(days=i) for i in range(5)} | {date(2026, 11, 20)}


def _wait(park_id, ride_id, day, hour):
    return float((park_id * 7 + ride_id * 13 + day.toordinal() * 3 + hour * 5) % 90 + 5)


@pytest.fixture(scope="module")
def waits():
    out = {}
    day = FIRST
    while day <= LAST:
        if day not in GAP_DAYS:
            for park_id, ride_id in PARKS_RIDES:
                if ride_id == 2 and date(2026, 6, 1) <= day < date(2026, 6, 20):
                    continue  # one ride's refurbishment
                for hour in range(8, 23):
                    out[(park_id, ride_id, day, hour)] = HourlyWait(_wait(park_id, ride_id, day, hour), 2)
        day += timedelta(days=1)
    return out


def _context_for(park_id, target, issue):
    return DateContext(tier=park_id % 5, temp_high=60 + (target - issue).days, temp_low=50, precip_mm=0.0)


def _same(a, b):
    np.testing.assert_array_equal(a, b)  # NaN == NaN for this assertion


ISSUES = [
    date(2026, 3, 8),    # spring forward
    date(2026, 3, 4),    # inside the gap
    date(2026, 3, 9),    # first day after the gap
    date(2026, 6, 10),   # ride 2 refurbishing
    date(2026, 10, 31),  # day before fall back
    date(2026, 11, 1),   # fall back
    date(2026, 11, 21),  # right after a gap day
]
HORIZONS = [0, 1, 6, 7, 8, 13, 14, 15, 30]


@pytest.mark.parametrize("issue", ISSUES, ids=str)
def test_serving_grid_backtest_grid_and_minimal_grid_give_identical_features(waits, issue):
    full = WaitGrid.from_waits(waits, first_day=FIRST, last_day=LAST + timedelta(days=40))
    serving = history_grid(waits, PARKS_RIDES, issue)
    minimal = WaitGrid.from_waits(
        {k: w for k, w in waits.items() if k[2] < issue}, PARKS_RIDES,
        first_day=issue - timedelta(days=FEATURE_LOOKBACK_DAYS), last_day=issue - timedelta(days=1),
    )
    targets = [(issue + timedelta(days=h), hour) for h in HORIZONS for hour in (8, 14, 22)]
    matrices = []
    for grid in (full, serving, minimal):
        rows, labels = serving_rows(grid, PARKS_RIDES, targets, issue)
        assert len(labels) == len(PARKS_RIDES) * len(targets)
        matrices.append((labels, feature_matrix(grid, rows, _context_for)))
    (labels, reference), *others = matrices
    for other_labels, other in others:
        assert other_labels == labels
        _same(other, reference)


@pytest.mark.parametrize("target", [date(2026, 3, 9), date(2026, 3, 15), date(2026, 6, 25), date(2026, 11, 2), date(2026, 11, 28)], ids=str)
def test_each_training_row_equals_the_serving_row_issued_that_many_days_earlier(waits, target):
    grid = WaitGrid.from_waits(waits, first_day=FIRST, last_day=LAST)
    training = build_training_set(grid, _context_for, before_day=grid.offset(target) + 1)
    on_target = training.rows.target_day == grid.offset(target)
    assert on_target.any()
    for h in TRAINING_HORIZONS:
        issue = target - timedelta(days=h)
        serving = history_grid(waits, PARKS_RIDES, issue)
        for key in PARKS_RIDES:
            i = grid.ride_index[key]
            pick = on_target & (training.rows.ride_idx == i) & (training.rows.target_day - training.rows.issue_day == h)
            if not pick.any():
                continue  # the ride was closed that day: no training row
            hours = training.rows.hour[pick]
            rows, _ = serving_rows(serving, [key], [(target, int(hour)) for hour in hours], issue)
            _same(feature_matrix(serving, rows, _context_for), training.X[pick])


def test_training_rows_carry_the_context_of_their_own_issue_date(waits):
    grid = WaitGrid.from_waits(waits, first_day=FIRST, last_day=LAST)
    training = build_training_set(grid, _context_for)
    temp = training.X[:, FEATURE_NAMES.index("temp_high")]
    horizon = training.rows.target_day - training.rows.issue_day
    np.testing.assert_array_equal(temp, 60 + horizon)

