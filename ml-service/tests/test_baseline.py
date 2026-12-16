"""Seasonal-naive baseline: the yardstick every model change must beat.

For a target (ride, date, hour) it predicts the median open wait at the same
weekday and hour over the 4 weeks before the issue date. It may only read days strictly before the issue date, the same knowledge
the nightly model has.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

from baseline import (
    BASELINE_LOOKBACK_DAYS,
    BASELINE_WEEKS,
    HourlyWait,
    baseline_ride_day_rows,
    baseline_slot_predictions,
    seasonal_naive,
)
from common import PARK_TZ

ISSUE = date(2026, 12, 6)  # a Sunday
TARGET = date(2026, 12, 10)  # Thursday, horizon 4


def _w(avg, n=2):
    return HourlyWait(avg_wait=float(avg), open_samples=n)


def _same_weekday_before(target, weeks):
    return [target - timedelta(days=7 * k) for k in range(1, weeks + 1)]


def test_median_of_the_last_four_same_weekdays_at_that_hour():
    waits = {(16, 1, d, 14): _w(v) for d, v in zip(_same_weekday_before(TARGET, 5), (10, 40, 20, 30, 999))}
    # The 5th week back is outside the 4-week window.
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) == 25.0


def test_days_on_or_after_the_issue_date_are_never_read():
    # Horizon 7: the target's weekday one week back IS the issue date, which is
    # only partly observed at 22:17, so it must be skipped, not used.
    target = ISSUE + timedelta(days=7)
    waits = {
        (16, 1, ISSUE, 14): _w(999),
        (16, 1, ISSUE - timedelta(days=7), 14): _w(10),
    }
    assert seasonal_naive(waits, 16, 1, target, 14, ISSUE) == 10.0


def test_the_ride_mean_fallback_never_reads_the_issue_date_either():
    waits = {(16, 1, ISSUE, 9): _w(999), (16, 1, ISSUE + timedelta(days=1), 9): _w(999),
             (16, 1, ISSUE - timedelta(days=20), 9): _w(30)}
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) == 30.0


def test_long_horizons_use_the_four_weeks_before_the_issue_date():
    target = ISSUE + timedelta(days=28)
    weeks = [target - timedelta(days=7 * k) for k in range(1, 9)]
    waits = {(16, 1, d, 14): _w(999 if d >= ISSUE else 7 * k) for k, d in enumerate(weeks, 1)}
    # Usable: 5..8 weeks back from the target (35, 42, 49, 56) → median 45.5.
    assert seasonal_naive(waits, 16, 1, target, 14, ISSUE) == 45.5


def test_missing_weeks_use_what_is_there():
    waits = {(16, 1, TARGET - timedelta(days=14), 14): _w(33)}
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) == 33.0


def test_falls_back_to_the_same_hour_over_the_last_two_weeks():
    # No same-weekday history (new ride), but recent days at that hour.
    # Dec 5, 4 and 2: none is a Thursday like the target.
    waits = {(16, 1, ISSUE - timedelta(days=d), 14): _w(v) for d, v in ((1, 10), (2, 20), (4, 60))}
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) == 20.0


def test_same_hour_fallback_ignores_days_older_than_two_weeks():
    waits = {(16, 1, ISSUE - timedelta(days=15), 14): _w(50), (16, 1, ISSUE - timedelta(days=1), 9): _w(12)}
    # Nov 21 is a Saturday, not the target's weekday, and 15 days before the
    # issue date, so neither rule uses it; the ride's mean over everything
    # before the issue date is the last resort: (50 + 12) / 2.
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) == pytest.approx(31.0)


def test_last_resort_is_the_rides_mean_before_the_issue_date():
    waits = {(16, 1, ISSUE - timedelta(days=3), 10): _w(10), (16, 1, ISSUE - timedelta(days=4), 11): _w(30),
             (16, 1, ISSUE, 11): _w(999)}
    assert seasonal_naive(waits, 16, 1, TARGET, 20, ISSUE) == 20.0


def test_the_ride_mean_fallback_reads_only_the_lookback_window():
    # Production fetched only BASELINE_LOOKBACK_DAYS of history while the
    # backtest passed everything; the rule itself now bounds the window, so
    # both read the same days.
    old = ISSUE - timedelta(days=BASELINE_LOOKBACK_DAYS + 1)
    waits = {(16, 1, old, 9): _w(999), (16, 1, ISSUE - timedelta(days=BASELINE_LOOKBACK_DAYS), 9): _w(30)}
    assert seasonal_naive(waits, 16, 1, TARGET, 20, ISSUE) == 30.0
    assert seasonal_naive({(16, 1, old, 9): _w(999)}, 16, 1, TARGET, 20, ISSUE) is None


def test_no_history_at_all_gives_no_prediction():
    waits = {(16, 2, ISSUE - timedelta(days=7), 14): _w(30)}  # another ride
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) is None


def test_rides_are_keyed_by_park():
    waits = {(17, 1, TARGET - timedelta(days=7), 14): _w(80)}
    assert seasonal_naive(waits, 16, 1, TARGET, 14, ISSUE) is None
    assert seasonal_naive(waits, 17, 1, TARGET, 14, ISSUE) == 80.0


def test_the_window_is_four_weeks():
    assert BASELINE_WEEKS == 4


def _slot(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PARK_TZ).astimezone(timezone.utc)


def test_both_half_hour_slots_get_their_hours_prediction():
    waits = {(16, 1, TARGET - timedelta(days=7), 14): _w(30)}
    slots = [_slot(TARGET, 14), _slot(TARGET, 14, 30), _slot(TARGET, 15)]

    predictions = baseline_slot_predictions(waits, [(16, 1)], slots, ISSUE)

    assert predictions[(16, 1, slots[0])] == predictions[(16, 1, slots[1])] == 30.0
    # Hour 15 has no same-weekday or same-hour history; the ride mean fills it.
    assert predictions[(16, 1, slots[2])] == 30.0


def test_slots_without_any_baseline_are_left_out():
    predictions = baseline_slot_predictions({}, [(16, 1)], [_slot(TARGET, 14)], ISSUE)
    assert predictions == {}


def test_daily_rows_average_each_days_slots_with_a_value():
    waits = {
        (16, 1, TARGET - timedelta(days=7), 14): _w(30),
        (16, 1, TARGET - timedelta(days=7), 15): _w(50),
    }
    slots = [_slot(TARGET, 14), _slot(TARGET, 14, 30), _slot(TARGET, 15), _slot(TARGET, 15, 30)]

    [row] = baseline_ride_day_rows(waits, [(16, 1)], slots, ISSUE)

    assert (row.park_id, row.ride_id, row.avg_wait) == (16, 1, 40)
    # Same storage key as the model's rows: UTC midnight of the park date.
    assert row.target_date == datetime(2026, 12, 10, tzinfo=timezone.utc)
    assert row.hourly[14] == 30 and row.hourly[15] == 50 and row.hourly[13] is None


def test_daily_rows_skip_rides_with_no_baseline():
    assert baseline_ride_day_rows({}, [(16, 1)], [_slot(TARGET, 14)], ISSUE) == []


def test_daily_rows_round_like_the_model_rows():
    waits = {(16, 1, TARGET - timedelta(days=7), 14): _w(30), (16, 1, TARGET - timedelta(days=7), 15): _w(31)}
    [row] = baseline_ride_day_rows(waits, [(16, 1)], [_slot(TARGET, 14), _slot(TARGET, 15)], ISSUE)
    assert row.avg_wait == round(30.5)  # Python's round, as build_serving_projection_rows uses
