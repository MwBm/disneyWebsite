"""ForecastEvaluation SQL against real Postgres.

issue_evaluations and backfill_evaluations produce every accuracy-by-horizon
number the model is judged by, so their date arithmetic and their notion of
"actual average wait" are tested on real rows, not on SQL strings.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from common import RideDaySummary
from pipeline import backfill_evaluations, create_model_run, forecast_date, issue_evaluations

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")


def _run(pg, now=None):
    return create_model_run(pg, now or datetime.now(timezone.utc), {}, 0)


def _ride_row(park_id, ride_id, target_day: date, avg_wait, hourly=None):
    """A ride-day summary as issue_evaluations records it."""
    target = datetime.combine(target_day, datetime.min.time(), tzinfo=timezone.utc)
    return RideDaySummary(park_id, ride_id, target, avg_wait, tuple(hourly or [None] * 24))


def _bucket(pg, park_id, ride_id, day, hour, avg, open_count, is_open=True):
    pg.execute(
        'INSERT INTO "HourlyWaitSummary" (id, "parkId", "rideId", "rideName", "landName", date, hour, "avgWait", '
        '"peakWait", "sampleCount", "observedSampleCount", "openSampleCount", "isOpen") '
        "VALUES (%s, %s, %s, %s, 'Land', %s, %s, %s, %s, 2, 2, %s, %s)",
        (str(uuid.uuid4()), park_id, ride_id, f"Ride {ride_id}", datetime.combine(day, datetime.min.time()), hour,
         avg, int(avg), open_count, is_open),
    )


def _evaluation(pg, run_id, park_id, ride_id, target_day: date, predicted, hourly=None):
    pg.execute(
        'INSERT INTO "ForecastEvaluation" (id, "modelRunId", "parkId", "rideId", "targetDate", "horizonBucket", '
        '"predictedAvgWait", "predictedHourly") '
        "VALUES (%s, %s, %s, %s, %s, '1_day', %s, %s)",
        (str(uuid.uuid4()), run_id, park_id, ride_id, datetime.combine(target_day, datetime.min.time()), predicted, hourly),
    )


def _open_hour_errors(pg):
    return pg.execute('SELECT "maeHourlyOpen", "maeDailyOpen" FROM "ForecastEvaluation" ORDER BY "targetDate"').fetchall()


def _evaluations(pg):
    return pg.execute(
        'SELECT "parkId", "rideId", "targetDate"::date, "horizonBucket", "predictedAvgWait", "actualAvgWait", mae '
        'FROM "ForecastEvaluation" ORDER BY "targetDate", "parkId", "rideId"'
    ).fetchall()


def _today_pt() -> date:
    return datetime.now(timezone.utc).astimezone(PT).date()


# ---------------------------------------------------------------------------
# issue_evaluations
# ---------------------------------------------------------------------------

def test_horizons_count_park_days_not_utc_days(pg):
    # 22:17 PST on Dec 6 is already Dec 7 in UTC; horizons are counted from Dec 6.
    now = datetime(2026, 12, 6, 22, 17, tzinfo=PT)
    run_id = _run(pg, now)
    targets = [date(2026, 12, 6), date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9),
               date(2026, 12, 13), date(2026, 12, 20), date(2027, 1, 3), date(2027, 1, 4)]

    issued = issue_evaluations(pg, run_id, [_ride_row(16, 1, d, 30) for d in targets], now)

    assert issued == 6
    assert [(row[2], row[3]) for row in _evaluations(pg)] == [
        (date(2026, 12, 6), "same_day"),
        (date(2026, 12, 7), "1_day"),
        (date(2026, 12, 9), "3_days"),
        (date(2026, 12, 13), "7_days"),
        (date(2026, 12, 20), "14_days"),
        (date(2027, 1, 3), "28_days"),
    ]


def test_target_keys_from_forecast_date_round_trip_across_a_dst_change(pg):
    # Issued the night before fall-back; the 1-day target is the 25-hour day.
    now = datetime(2026, 10, 31, 22, 17, tzinfo=PT)
    run_id = _run(pg, now)
    slot = datetime(2026, 11, 1, 1, 30, tzinfo=PT, fold=1)
    row = _ride_row(16, 1, forecast_date(slot).date(), 30)

    issue_evaluations(pg, run_id, [row], now)

    assert [(r[2], r[3]) for r in _evaluations(pg)] == [(date(2026, 11, 1), "1_day")]


def test_reissuing_for_the_same_run_updates_in_place(pg):
    now = datetime(2026, 12, 6, 22, 17, tzinfo=PT)
    run_id = _run(pg, now)

    issue_evaluations(pg, run_id, [_ride_row(16, 1, date(2026, 12, 7), 30)], now)
    issue_evaluations(pg, run_id, [_ride_row(16, 1, date(2026, 12, 7), 45)], now)

    assert [(r[3], r[4]) for r in _evaluations(pg)] == [("1_day", 45)]


def test_no_selected_horizon_writes_nothing(pg):
    now = datetime(2026, 12, 6, 22, 17, tzinfo=PT)
    assert issue_evaluations(pg, _run(pg, now), [_ride_row(16, 1, date(2026, 12, 8), 30)], now) == 0
    assert _evaluations(pg) == []


# ---------------------------------------------------------------------------
# backfill_evaluations
# ---------------------------------------------------------------------------

def test_actual_is_the_mean_of_open_samples_only(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 20)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10, minutes=30), 0, is_open=False)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=15), 40)

    assert backfill_evaluations(pg) == 1
    assert _evaluations(pg)[0][5:] == (30, 5.0)


def test_a_ride_closed_all_day_keeps_a_null_actual(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 0, is_open=False)

    assert backfill_evaluations(pg) == 0
    assert _evaluations(pg)[0][5:] == (None, None)


def test_todays_target_is_not_backfilled_yet(pg, insert_raw):
    day = _today_pt()
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    insert_raw(16, 1, datetime.now(timezone.utc) - timedelta(minutes=1), 40)

    assert backfill_evaluations(pg) == 0


def test_a_target_older_than_raw_retention_fills_from_the_archive(pg):
    # Previously the backfill read only the last 31 days of raw rows, so a
    # missed night left these NULL forever once archive.py had moved them.
    day = _today_pt() - timedelta(days=45)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    _bucket(pg, 16, 1, day, 10, 20.0, 2)
    _bucket(pg, 16, 1, day, 11, 50.0, 1)
    _bucket(pg, 16, 1, day, 12, 0.0, 0, is_open=False)

    assert backfill_evaluations(pg) == 1
    # Weighted by open samples: (20*2 + 50*1) / 3 = 30.
    assert _evaluations(pg)[0][5:] == (30, 5.0)


def test_a_day_split_across_raw_and_archive_uses_both(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    _bucket(pg, 16, 1, day, 9, 10.0, 2)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 40)

    backfill_evaluations(pg)

    assert _evaluations(pg)[0][5] == 20  # (10*2 + 40) / 3


def test_a_fall_back_day_counts_both_one_oclock_hours(pg, insert_raw):
    day = date(2026, 11, 1)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    insert_raw(16, 1, datetime(2026, 11, 1, 1, 0, tzinfo=PT, fold=0), 10)
    insert_raw(16, 1, datetime(2026, 11, 1, 1, 0, tzinfo=PT, fold=1), 20)
    insert_raw(16, 1, datetime(2026, 11, 1, 23, 30, tzinfo=PT), 60)
    insert_raw(16, 1, datetime(2026, 11, 2, 0, 0, tzinfo=PT), 999)  # next park day

    backfill_evaluations(pg)

    assert _evaluations(pg)[0][5] == 30


def test_the_same_ride_id_in_two_parks_gets_its_own_actual(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 5, day, 30)
    _evaluation(pg, run_id, 17, 5, day, 30)
    insert_raw(16, 5, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 10)
    insert_raw(17, 5, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10, minutes=30), 50)

    backfill_evaluations(pg)

    assert [(r[0], r[5]) for r in _evaluations(pg)] == [(16, 10), (17, 50)]


def test_a_filled_actual_is_never_rewritten(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 40)
    backfill_evaluations(pg)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=11), 100)

    assert backfill_evaluations(pg) == 0
    assert _evaluations(pg)[0][5] == 40


def test_every_run_evaluating_a_date_is_filled(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    for predicted in (20, 35):
        _evaluation(pg, _run(pg), 16, 1, day, predicted)
    insert_raw(16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 30)

    assert backfill_evaluations(pg) == 2
    assert sorted((r[4], r[5], r[6]) for r in _evaluations(pg)) == [(20, 30, 10.0), (35, 30, 5.0)]


def test_hourly_predictions_are_stored_with_nulls_for_hours_not_predicted(pg):
    now = datetime(2026, 12, 6, 22, 17, tzinfo=PT)
    hourly = [None] * 8 + [float(h) for h in range(8, 24)]
    issue_evaluations(pg, _run(pg, now), [_ride_row(16, 1, date(2026, 12, 7), 30, hourly)], now)

    [(stored,)] = pg.execute('SELECT "predictedHourly" FROM "ForecastEvaluation"').fetchall()
    assert stored == hourly


# ---------------------------------------------------------------------------
# Open-hour errors
# ---------------------------------------------------------------------------

def _at(day, hour, minute=0):
    return datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=hour, minutes=minute)


def test_open_hour_errors_score_only_open_hours_with_a_prediction(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    hourly = [None] * 24
    hourly[10], hourly[11], hourly[12] = 30.0, 10.0, 99.0
    _evaluation(pg, _run(pg), 16, 1, day, 40, hourly)
    insert_raw(16, 1, _at(day, 10), 20)             # hour 10: one open sample, 20
    insert_raw(16, 1, _at(day, 11), 30)             # hour 11: 30 and 50, mean 40, two samples
    insert_raw(16, 1, _at(day, 11, 30), 50)
    insert_raw(16, 1, _at(day, 12), 0, is_open=False)  # hour 12 closed: never scored
    insert_raw(16, 1, _at(day, 13), 70)             # hour 13 open but not predicted

    assert backfill_evaluations(pg) == 1
    [(hourly_mae, daily_mae)] = _open_hour_errors(pg)
    assert hourly_mae == pytest.approx((10 + 30) / 2)
    # Weighted by open samples: predictions (30*1 + 10*2)/3 vs actuals (20*1 + 40*2)/3.
    assert daily_mae == pytest.approx(abs((30 + 20) / 3 - (20 + 80) / 3))
    # The all-slot actual still counts every open hour, hour 13 included.
    assert _evaluations(pg)[0][5] == round((20 + 30 + 50 + 70) / 4)


def test_open_hour_errors_read_archived_hours_too(pg):
    day = _today_pt() - timedelta(days=45)
    hourly = [None] * 24
    hourly[10] = 25.0
    _evaluation(pg, _run(pg), 16, 1, day, 25, hourly)
    _bucket(pg, 16, 1, day, 10, 20.0, 2)

    backfill_evaluations(pg)

    assert _open_hour_errors(pg) == [(5.0, 5.0)]


def test_rows_without_hourly_predictions_keep_null_open_hour_errors(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    _evaluation(pg, _run(pg), 16, 1, day, 25)
    insert_raw(16, 1, _at(day, 10), 20)

    assert backfill_evaluations(pg) == 1
    assert _evaluations(pg)[0][5:] == (20, 5.0)
    assert _open_hour_errors(pg) == [(None, None)]


def test_predictions_only_for_closed_hours_give_null_open_hour_errors(pg, insert_raw):
    day = _today_pt() - timedelta(days=3)
    hourly = [None] * 24
    hourly[22] = 15.0
    _evaluation(pg, _run(pg), 16, 1, day, 25, hourly)
    insert_raw(16, 1, _at(day, 10), 20)

    backfill_evaluations(pg)

    assert _open_hour_errors(pg) == [(None, None)]


# ---------------------------------------------------------------------------
# DB parity: features from Postgres equal features from the same hours in memory
# ---------------------------------------------------------------------------

def test_features_from_the_hourly_wait_view_equal_features_from_the_same_hours_in_memory(pg, insert_raw):
    import numpy as np

    from features import HourlyWait, WaitGrid, feature_matrix, fetch_hourly_waits, serving_rows

    today = _today_pt()
    keys = [(16, 1), (17, 2)]
    expected = {}
    for park_id, ride_id in keys:
        # Raw rows for the last 14 days; at 18:00 the second half-hour is closed.
        for d in range(1, 15):
            day = today - timedelta(days=d)
            for hour in (9, 12, 18, 23):
                first, second = 10 + d + hour, (0 if hour == 18 else 5 + d)
                insert_raw(park_id, ride_id, _at(day, hour), first)
                insert_raw(park_id, ride_id, _at(day, hour, 30), second, is_open=hour != 18)
                expected[(park_id, ride_id, day, hour)] = (
                    HourlyWait(float(first), 1) if hour == 18 else HourlyWait((first + second) / 2, 2)
                )
        # Archived hours further back; a closed bucket is not an hour of data.
        for d in range(15, 40):
            day = today - timedelta(days=d)
            for hour in (9, 12, 18):
                _bucket(pg, park_id, ride_id, day, hour, float(20 + d), 2)
                expected[(park_id, ride_id, day, hour)] = HourlyWait(float(20 + d), 2)
            _bucket(pg, park_id, ride_id, day, 23, 0.0, 0, is_open=False)

    from_db = fetch_hourly_waits(pg)
    assert from_db == expected

    targets = [(today + timedelta(days=h), hour) for h in (0, 1, 7, 14, 28) for hour in (9, 12, 18, 23)]
    matrices = []
    for waits in (from_db, expected):
        grid = WaitGrid.from_waits(waits, keys, first_day=today - timedelta(days=60), last_day=today - timedelta(days=1))
        rows, _ = serving_rows(grid, keys, targets, today)
        matrices.append(feature_matrix(grid, rows, lambda *a: None))
    np.testing.assert_array_equal(*matrices)
    from features import FEATURE_NAMES
    for name in ("same_weekday_1", "same_weekday_2", "recent_mean_7d", "recent_std_7d", "seasonal_naive"):
        assert not np.isnan(matrices[0][:, FEATURE_NAMES.index(name)]).all(), f"fixture must exercise {name}"
