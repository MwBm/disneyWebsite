"""The nightly job records the seasonal-naive baseline beside the model.

Each run writes a second ModelRun (version seasonal-naive-v1) and baseline
ForecastEvaluation rows for the same rides and horizons, so the model's error
can be compared with the baseline's on the same target days as they finish.
"""

import json
from datetime import date, datetime, timedelta, timezone

import pipeline
from baseline import BASELINE_LOOKBACK_DAYS, BASELINE_VERSION
from common import PARK_TZ

NOW = datetime(2026, 12, 7, 6, 17, tzinfo=timezone.utc)  # 22:17 PST, Dec 6
ISSUE = date(2026, 12, 6)
RAW_KEY = 'SELECT "parkId", "rideId", "waitTime", "isOpen", "windowedAt" FROM "WaitTimeRecord"'
NAMES_KEY = 'SELECT DISTINCT ON ("parkId", "rideId")'
HOURLY_KEY = 'FROM "HourlyWait"'


def _raw_rows(ride_id, first_day_back, n_days, park_id=16):
    return [
        (park_id, ride_id, 20, True, (NOW - timedelta(days=first_day_back + i)).replace(tzinfo=None))
        for i in range(n_days)
    ]


def _hourly(ride_id, days_back, hours, wait, park_id=16):
    return [(park_id, ride_id, ISSUE - timedelta(days=d), h, float(wait), 2) for d in days_back for h in hours]


def _run(fake_db, raw, rides, hourly, days=30):
    fake_db.results[NAMES_KEY] = [(16, r, f"Ride {r}", "Land") for r in rides]
    fake_db.results[RAW_KEY] = raw
    fake_db.results[HOURLY_KEY] = hourly
    conn = fake_db.connect("x")
    pipeline.generate_forecasts(conn, NOW, days=days)
    return conn


def _model_runs(conn):
    return [s.params for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql]


def _evaluation_batches(conn):
    return [s.params for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql]


def test_a_baseline_run_is_recorded_beside_the_model_run(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1], _hourly(1, range(1, 29), range(8, 24), 30))

    model_run, baseline_run = _model_runs(conn)
    assert model_run[1] == pipeline.MODEL_VERSION
    assert baseline_run[1] == BASELINE_VERSION
    assert json.loads(baseline_run[4]) == {"rideCount": 1, "lookbackDays": BASELINE_LOOKBACK_DAYS}


def test_baseline_evaluations_cover_the_same_horizons_under_the_baseline_run(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1], _hourly(1, range(1, 29), range(8, 24), 30))

    [(baseline_run_id, *_)] = [p for p in _model_runs(conn) if p[1] == BASELINE_VERSION]
    model_rows, baseline_rows = _evaluation_batches(conn)
    assert {row[1] for row in baseline_rows} == {baseline_run_id}
    assert sorted(row[5] for row in baseline_rows) == sorted(row[5] for row in model_rows)
    assert {row[6] for row in baseline_rows} == {30}


def test_the_baseline_reads_only_days_before_the_issue_date(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1], _hourly(1, range(1, 29), range(8, 24), 30))

    [query] = [s for s in conn.statements if HOURLY_KEY in s.sql]
    assert query.params == (ISSUE - timedelta(days=BASELINE_LOOKBACK_DAYS), ISSUE)


def test_stale_rides_get_no_baseline_either(fake_db):
    raw = _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12)
    hourly = _hourly(1, range(1, 29), range(8, 24), 30) + _hourly(2, range(10, 29), range(8, 24), 90)
    conn = _run(fake_db, raw, [1, 2], hourly)

    _, baseline_rows = _evaluation_batches(conn)
    assert {row[3] for row in baseline_rows} == {1}


def test_no_hourly_history_writes_no_baseline_run(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1], [])

    assert [p[1] for p in _model_runs(conn)] == [pipeline.MODEL_VERSION]
    assert len(_evaluation_batches(conn)) == 1


def test_baseline_rows_outside_the_evaluation_horizons_write_no_run(fake_db):
    fake_db.results[HOURLY_KEY] = _hourly(1, range(1, 29), range(8, 24), 30)
    conn = fake_db.connect("x")
    # Dec 8 is horizon 2, which is not an evaluation horizon.
    slots = [datetime(2026, 12, 8, h, 0, tzinfo=PARK_TZ).astimezone(timezone.utc) for h in range(9, 12)]

    assert pipeline.issue_baseline_evaluations(conn, NOW, [(16, 1)], slots) == 0
    assert _model_runs(conn) == []
    assert _evaluation_batches(conn) == []


def test_baseline_daily_value_is_the_mean_over_that_days_slots(fake_db):
    # Hours 8–15 average 10 and hours 16–23 average 50 on every past day.
    hourly = _hourly(1, range(1, 29), range(8, 16), 10) + _hourly(1, range(1, 29), range(16, 24), 50)
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1], hourly)

    _, baseline_rows = _evaluation_batches(conn)
    one_day = [row for row in baseline_rows if row[5] == "1_day"]
    assert [row[6] for row in one_day] == [30]
