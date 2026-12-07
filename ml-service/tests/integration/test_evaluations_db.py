"""ForecastEvaluation SQL against real Postgres.

issue_evaluations and backfill_evaluations produce every accuracy-by-horizon
number the model is judged by, so their date arithmetic and their notion of
"actual average wait" are tested on real rows, not on SQL strings.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from pipeline import backfill_evaluations, create_model_run, forecast_date, issue_evaluations

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")


def _run(pg, now=None):
    return create_model_run(pg, now or datetime.now(timezone.utc), {}, 0)


def _ride_row(park_id, ride_id, target_day: date, avg_wait):
    """A serving-projection ride row; issue_evaluations reads park, ride, date and avgWait."""
    target = datetime.combine(target_day, datetime.min.time(), tzinfo=timezone.utc)
    return (str(uuid.uuid4()), park_id, ride_id, target, avg_wait, avg_wait, 0.5, "unused", datetime.now(timezone.utc))


def _raw(pg, park_id, ride_id, at, wait, is_open=True):
    naive = at.astimezone(timezone.utc).replace(tzinfo=None)
    pg.execute(
        'INSERT INTO "WaitTimeRecord" (id, "parkId", "rideId", "rideName", "landName", "waitTime", "isOpen", "windowedAt", "recordedAt") '
        "VALUES (%s, %s, %s, %s, 'Land', %s, %s, %s, %s)",
        (str(uuid.uuid4()), park_id, ride_id, f"Ride {ride_id}", wait, is_open, naive, naive),
    )


def _bucket(pg, park_id, ride_id, day, hour, avg, open_count, is_open=True):
    pg.execute(
        'INSERT INTO "HourlyWaitSummary" (id, "parkId", "rideId", "rideName", "landName", date, hour, "avgWait", '
        '"peakWait", "sampleCount", "observedSampleCount", "openSampleCount", "isOpen") '
        "VALUES (%s, %s, %s, %s, 'Land', %s, %s, %s, %s, 2, 2, %s, %s)",
        (str(uuid.uuid4()), park_id, ride_id, f"Ride {ride_id}", datetime.combine(day, datetime.min.time()), hour,
         avg, int(avg), open_count, is_open),
    )


def _evaluation(pg, run_id, park_id, ride_id, target_day: date, predicted):
    pg.execute(
        'INSERT INTO "ForecastEvaluation" (id, "modelRunId", "parkId", "rideId", "targetDate", "horizonBucket", "predictedAvgWait") '
        "VALUES (%s, %s, %s, %s, %s, '1_day', %s)",
        (str(uuid.uuid4()), run_id, park_id, ride_id, datetime.combine(target_day, datetime.min.time()), predicted),
    )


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

def test_actual_is_the_mean_of_open_samples_only(pg):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 20)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10, minutes=30), 0, is_open=False)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=15), 40)

    assert backfill_evaluations(pg) == 1
    assert _evaluations(pg)[0][5:] == (30, 5.0)


def test_a_ride_closed_all_day_keeps_a_null_actual(pg):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 0, is_open=False)

    assert backfill_evaluations(pg) == 0
    assert _evaluations(pg)[0][5:] == (None, None)


def test_todays_target_is_not_backfilled_yet(pg):
    day = _today_pt()
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 25)
    _raw(pg, 16, 1, datetime.now(timezone.utc) - timedelta(minutes=1), 40)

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


def test_a_day_split_across_raw_and_archive_uses_both(pg):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    _bucket(pg, 16, 1, day, 9, 10.0, 2)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 40)

    backfill_evaluations(pg)

    assert _evaluations(pg)[0][5] == 20  # (10*2 + 40) / 3


def test_a_fall_back_day_counts_both_one_oclock_hours(pg):
    day = date(2026, 11, 1)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    _raw(pg, 16, 1, datetime(2026, 11, 1, 1, 0, tzinfo=PT, fold=0), 10)
    _raw(pg, 16, 1, datetime(2026, 11, 1, 1, 0, tzinfo=PT, fold=1), 20)
    _raw(pg, 16, 1, datetime(2026, 11, 1, 23, 30, tzinfo=PT), 60)
    _raw(pg, 16, 1, datetime(2026, 11, 2, 0, 0, tzinfo=PT), 999)  # next park day

    backfill_evaluations(pg)

    assert _evaluations(pg)[0][5] == 30


def test_the_same_ride_id_in_two_parks_gets_its_own_actual(pg):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 5, day, 30)
    _evaluation(pg, run_id, 17, 5, day, 30)
    _raw(pg, 16, 5, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 10)
    _raw(pg, 17, 5, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10, minutes=30), 50)

    backfill_evaluations(pg)

    assert [(r[0], r[5]) for r in _evaluations(pg)] == [(16, 10), (17, 50)]


def test_a_filled_actual_is_never_rewritten(pg):
    day = _today_pt() - timedelta(days=3)
    run_id = _run(pg)
    _evaluation(pg, run_id, 16, 1, day, 30)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 40)
    backfill_evaluations(pg)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=11), 100)

    assert backfill_evaluations(pg) == 0
    assert _evaluations(pg)[0][5] == 40


def test_every_run_evaluating_a_date_is_filled(pg):
    day = _today_pt() - timedelta(days=3)
    for predicted in (20, 35):
        _evaluation(pg, _run(pg), 16, 1, day, predicted)
    _raw(pg, 16, 1, datetime.combine(day, datetime.min.time(), PT) + timedelta(hours=10), 30)

    assert backfill_evaluations(pg) == 2
    assert sorted((r[4], r[5], r[6]) for r in _evaluations(pg)) == [(20, 30, 10.0), (35, 30, 5.0)]


# ---------------------------------------------------------------------------
# Backtest lag parity: the in-memory lookup must equal what production reads
# ---------------------------------------------------------------------------

def test_in_memory_lag_lookup_matches_the_database_lookup(pg):
    import math

    from pipeline import (
        build_forecast_slots,
        build_prediction_lag_features,
        fetch_training_history,
        lag_features_for_slots,
        serving_lag_lookup_from_history,
    )

    now = datetime.now(timezone.utc)
    today = now.astimezone(PT).date()
    keys = [(16, 1), (17, 2)]
    for park_id, ride_id in keys:
        # Raw rows for the last 14 days, a closed half-hour in some hours.
        for d in range(1, 15):
            for hour in (9, 12, 18, 23):
                start = datetime.combine(today - timedelta(days=d), datetime.min.time(), PT) + timedelta(hours=hour)
                _raw(pg, park_id, ride_id, start, 10 + d + hour)
                _raw(pg, park_id, ride_id, start + timedelta(minutes=30), 0 if hour == 18 else 5 + d, is_open=hour != 18)
        # Archived buckets further back, integer averages so rounding cannot differ.
        for d in range(15, 30):
            for hour in (9, 12, 18):
                _bucket(pg, park_id, ride_id, today - timedelta(days=d), hour, float(20 + d), 2, is_open=True)
            _bucket(pg, park_id, ride_id, today - timedelta(days=d), 23, 0.0, 0, is_open=False)

    slots = build_forecast_slots(now, days=15)
    from_db = build_prediction_lag_features(pg, keys, slots)
    in_memory = lag_features_for_slots(serving_lag_lookup_from_history(fetch_training_history(pg), now), keys, slots)

    assert from_db.keys() == in_memory.keys()
    assert any(not math.isnan(f.lag_14d_wait) for f in from_db.values()), "fixture must exercise real lags"
    for key, expected in from_db.items():
        for field, value in expected.model_dump().items():
            actual = getattr(in_memory[key], field)
            if math.isnan(value):
                assert math.isnan(actual), (key, field)
            else:
                assert actual == pytest.approx(value), (key, field)
