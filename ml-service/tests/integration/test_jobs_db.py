"""The ml-service jobs against real Postgres: SQL, transactions, enum casts."""

import json
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
import pytest

import archive
import check_freshness
import train
from collect import upsert_wait_records
from common import log_collect_run, run_logged_job
from model import MIN_SAMPLES
import pipeline
from pipeline import build_forecast_slots

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")
RIDE = {"id": 1, "park_id": 16, "name": "Space Mountain", "land_name": "Tomorrowland", "is_open": True, "wait_time": 45}


def _count(pg, table, where="TRUE", params=()):
    return pg.execute(f'SELECT count(*) FROM "{table}" WHERE {where}', params).fetchone()[0]


def _runs(pg):
    return pg.execute('SELECT job::text, "rowsUpserted", success, "errorMessage" FROM "CollectRun" ORDER BY "ranAt"').fetchall()


# ---------------------------------------------------------------------------
# run_logged_job / log_collect_run
# ---------------------------------------------------------------------------

def test_success_commits_the_work_and_its_run_row_together(pg):
    now = datetime.now(timezone.utc)

    assert run_logged_job("collect", lambda conn: upsert_wait_records(conn, [RIDE], now, now)) == 0

    assert _count(pg, "WaitTimeRecord") == 1
    assert _runs(pg) == [("collect", 1, True, None)]


def test_failure_rolls_back_the_work_and_logs_the_error(pg):
    now = datetime.now(timezone.utc)

    def work(conn):
        upsert_wait_records(conn, [RIDE], now, now)
        raise RuntimeError("exploded after writing")

    assert run_logged_job("collect", work) == 1

    assert _count(pg, "WaitTimeRecord") == 0
    assert _runs(pg) == [("collect", 0, False, "exploded after writing")]


def test_a_sql_error_in_the_work_is_logged_not_raised(pg):
    def work(conn):
        conn.execute('SELECT * FROM "NoSuchTable"')
        return 0

    assert run_logged_job("train", work) == 1

    [(job, rows, success, error)] = _runs(pg)
    assert (job, rows, success) == ("train", 0, False)
    assert 'relation "NoSuchTable" does not exist' in error


@pytest.mark.parametrize("job", ["collect", "train", "archive"])
def test_every_job_name_casts_into_the_jobkind_enum(pg, job):
    log_collect_run(pg, job, 7, success=True)

    assert pg.execute('SELECT job::text, pg_typeof(job)::text FROM "CollectRun"').fetchone() == (job, '"JobKind"')


def test_the_database_rejects_a_job_outside_the_enum(pg):
    with pytest.raises(psycopg.errors.InvalidTextRepresentation):
        pg.execute(
            'INSERT INTO "CollectRun" (id, job, "rowsUpserted", success) VALUES (%s, %s, 0, true)',
            (str(uuid.uuid4()), "cleanup"),
        )


def test_job_defaults_to_collect_for_writers_that_omit_it(pg):
    pg.execute('INSERT INTO "CollectRun" (id, "rowsUpserted", success) VALUES (%s, 3, true)', (str(uuid.uuid4()),))

    assert _runs(pg) == [("collect", 3, True, None)]


# ---------------------------------------------------------------------------
# collect
# ---------------------------------------------------------------------------

def test_upserting_the_same_window_twice_updates_in_place(pg):
    window = datetime(2026, 9, 13, 17, 0, tzinfo=timezone.utc)
    first = datetime(2026, 9, 13, 17, 1, tzinfo=timezone.utc)
    second = datetime(2026, 9, 13, 17, 14, tzinfo=timezone.utc)

    with pg.transaction():
        upsert_wait_records(pg, [RIDE], window, first)
    with pg.transaction():
        upsert_wait_records(pg, [{**RIDE, "wait_time": 60, "is_open": False}], window, second)

    rows = pg.execute('SELECT "waitTime", "isOpen", "recordedAt" FROM "WaitTimeRecord"').fetchall()
    assert rows == [(60, False, second.replace(tzinfo=None))]


# ---------------------------------------------------------------------------
# train, end to end
# ---------------------------------------------------------------------------

def _seed_training_data(pg, now):
    """Ride 1 gets enough raw history for a real XGBoost model; ride 2 only enough for the fallback."""
    raw = []
    for ride_id, days in ((1, 29), (2, 2)):
        for d in range(1, days + 1):
            for h in range(8, 23):
                local = datetime.combine((now.astimezone(PT) - timedelta(days=d)).date(), datetime.min.time(), PT)
                recorded = (local + timedelta(hours=h)).astimezone(timezone.utc).replace(tzinfo=None)
                raw.append((str(uuid.uuid4()), ride_id, f"Ride {ride_id}", "Land", 20 + (h * 7 + d) % 40,
                            True, recorded, recorded))
    assert sum(1 for r in raw if r[1] == 1) >= MIN_SAMPLES
    with pg.cursor() as cur:
        cur.executemany(
            'INSERT INTO "WaitTimeRecord" (id, "rideId", "rideName", "landName", "waitTime", "isOpen", "windowedAt", "recordedAt") '
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            raw,
        )
        today = now.astimezone(PT).date()
        cur.executemany(
            'INSERT INTO "HourlyWaitSummary" (id, "rideId", "rideName", "landName", date, hour, "avgWait", "peakWait", '
            '"sampleCount", "observedSampleCount", "openSampleCount", "isOpen") '
            "VALUES (%s, 1, 'Ride 1', 'Land', %s, %s, %s, %s, 2, 2, 2, true)",
            [(str(uuid.uuid4()), datetime.combine(today - timedelta(days=d), datetime.min.time()), h, 30.0 + h, 40 + h)
             for d in range(31, 60) for h in range(8, 23)],
        )
        cur.executemany(
            'INSERT INTO "DateContext" (id, date, tier, "isHoliday", "isSchoolBreak", "tempHigh", "tempLow", "precipMm", "isRainy") '
            "VALUES (%s, %s, %s, false, false, 85, 62, 0, false)",
            [(str(uuid.uuid4()), datetime.combine(today + timedelta(days=k), datetime.min.time()), k % 5)
             for k in range(-60, 32)],
        )


def test_train_writes_the_full_window_and_reruns_upsert_in_place(pg, open_meteo):
    now = datetime.now(timezone.utc)
    _seed_training_data(pg, now)

    assert train.main() == 0
    first_count = _count(pg, "DailyForecast")
    assert train.main() == 0

    slots_now = build_forecast_slots(datetime.now(timezone.utc), days=train.FORECAST_DAYS)
    # A slot can pass between the two runs; the first run's rows for it remain.
    assert _count(pg, "DailyForecast") == first_count
    assert first_count in (2 * len(slots_now), 2 * (len(slots_now) + 1))
    assert _count(pg, "DailyForecast", '"predictedWait" < 0 OR "predictedWait" > 300') == 0

    horizon = pg.execute('SELECT max("forecastFor") FROM "DailyForecast"').fetchone()[0]
    assert horizon.replace(tzinfo=timezone.utc) - now > timedelta(days=28)
    runs = _runs(pg)
    assert [(job, success) for job, _, success, _ in runs] == [("train", True), ("train", True)]
    assert runs[0][1] == first_count


def test_once_per_day_skips_a_second_run_on_the_same_pacific_date(pg, open_meteo):
    now = datetime.now(timezone.utc)
    _seed_training_data(pg, now)

    assert train.main(["--once-per-day"]) == 0
    first = _count(pg, "ModelRun", "version = %s", (pipeline.MODEL_VERSION,))
    assert train.main(["--once-per-day"]) == 0

    assert first == 1
    assert _count(pg, "ModelRun", "version = %s", (pipeline.MODEL_VERSION,)) == 1
    assert [(job, success) for job, _, success, _ in _runs(pg)] == [("train", True)]
    # Without the flag (a forced dispatch) it trains again.
    assert train.main() == 0
    assert _count(pg, "ModelRun", "version = %s", (pipeline.MODEL_VERSION,)) == 2


def _model_run(pg, version, cutoff):
    pg.execute(
        'INSERT INTO "ModelRun" (id, version, "featureVersion", "trainingCutoff", metrics) VALUES (%s, %s, %s, %s, %s)',
        (str(uuid.uuid4()), version, "f", cutoff, "{}"),
    )


@pytest.mark.parametrize(
    ("cutoff", "now", "issued"),
    [
        # 05:03 PST on Dec 7 issued Dec 7: a later run that day skips.
        (datetime(2026, 12, 7, 13, 3), datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc), True),
        # 23:10 PST on Dec 6 is still Dec 6 in the park, though Dec 7 in UTC.
        (datetime(2026, 12, 7, 7, 10), datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc), False),
        (datetime(2026, 12, 7, 7, 10), datetime(2026, 12, 7, 7, 50, tzinfo=timezone.utc), True),
        # Yesterday's pre-open run does not count for today.
        (datetime(2026, 12, 6, 13, 3), datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc), False),
        # PDT: 05:00 PDT on Jul 4 is 12:00 UTC.
        (datetime(2026, 7, 4, 12, 0), datetime(2026, 7, 5, 6, 59, tzinfo=timezone.utc), True),
        (datetime(2026, 7, 4, 12, 0), datetime(2026, 7, 5, 7, 0, tzinfo=timezone.utc), False),
    ],
)
def test_issued_today_compares_pacific_dates(pg, cutoff, now, issued):
    _model_run(pg, pipeline.MODEL_VERSION, cutoff)
    assert train.issued_on_issue_date(pg, now) is issued


def test_issued_today_ignores_other_model_versions_and_the_baseline(pg):
    cutoff = datetime(2026, 12, 7, 13, 3)
    _model_run(pg, "xgboost-per-ride-v2", cutoff)
    _model_run(pg, "seasonal-naive-v1", cutoff)
    assert train.issued_on_issue_date(pg, datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)) is False


def test_train_deactivates_a_stale_ride_and_writes_it_no_forecast(pg, open_meteo):
    now = datetime.now(timezone.utc)
    _seed_training_data(pg, now)
    # Ride 3 was open for two weeks, then closed for refurbishment 10 days ago.
    for d in range(10, 25):
        _insert_raw(pg, 3, now - timedelta(days=d), 45)
    _insert_raw(pg, 3, now - timedelta(hours=2), 0, is_open=False)
    # A previous run listed it as active.
    pg.execute(
        'INSERT INTO "RideCatalog" ("parkId", "rideId", "rideName", "landName", "isActive") '
        "VALUES (16, 3, 'Ride 3', 'Land', true)"
    )

    assert train.main() == 0

    active = dict(pg.execute('SELECT "rideId", "isActive" FROM "RideCatalog" ORDER BY "rideId"').fetchall())
    assert active == {1: True, 2: True, 3: False}
    assert _count(pg, "DailyForecast", '"rideId" = 3') == 0
    assert _count(pg, "RideDayForecast", '"rideId" = 3') == 0
    assert _count(pg, "DailyForecast", '"rideId" = 1') > 0
    [metrics] = [row[0] for row in pg.execute(
        'SELECT metrics FROM "ModelRun" WHERE version = %s', (pipeline.MODEL_VERSION,)
    ).fetchall()]
    assert metrics["staleRideCount"] == 1
    # The runtime guard's state round-trips through jsonb, quiet on this healthy history.
    guard = metrics["guard"]
    assert set(guard) == {"rows", "modelMae", "baselineMae", "ratio", "limit", "tripped"}
    assert guard["rows"] > 0 and guard["limit"] == 1.05 and guard["tripped"] is False
    assert 0 < guard["ratio"] < 1.05
    assert (metrics["guardedRideCount"], metrics["guardedRides"]) == (0, [])


def test_train_records_the_seasonal_naive_baseline_beside_the_model(pg, open_meteo):
    from baseline import BASELINE_VERSION

    now = datetime.now(timezone.utc)
    _seed_training_data(pg, now)

    assert train.main() == 0

    runs = dict(pg.execute('SELECT version, id FROM "ModelRun"').fetchall())
    assert set(runs) == {pipeline.MODEL_VERSION, BASELINE_VERSION}
    baseline = pg.execute(
        'SELECT "rideId", "horizonBucket", "predictedAvgWait" FROM "ForecastEvaluation" WHERE "modelRunId" = %s',
        (runs[BASELINE_VERSION],),
    ).fetchall()
    model = pg.execute(
        'SELECT "rideId", "horizonBucket" FROM "ForecastEvaluation" WHERE "modelRunId" = %s',
        (runs[pipeline.MODEL_VERSION],),
    ).fetchall()
    # Ride 1 has four weeks of history; ride 2 only two days, both covered by a fallback rule.
    assert sorted((r, b) for r, b, _ in baseline) == sorted(model)
    assert all(0 <= wait <= 300 for _, _, wait in baseline)


# ---------------------------------------------------------------------------
# archive, end to end
# ---------------------------------------------------------------------------

def _insert_raw(pg, ride_id, at_utc, wait, is_open=True):
    naive = at_utc.astimezone(timezone.utc).replace(tzinfo=None)
    pg.execute(
        'INSERT INTO "WaitTimeRecord" (id, "rideId", "rideName", "landName", "waitTime", "isOpen", "windowedAt", "recordedAt") '
        "VALUES (%s, %s, %s, 'Land', %s, %s, %s, %s)",
        (str(uuid.uuid4()), ride_id, f"Ride {ride_id}", wait, is_open, naive, naive),
    )


def test_archive_aggregates_old_rows_by_park_hour_and_keeps_recent_ones(pg):
    old_day = datetime(2026, 6, 1, tzinfo=PT)
    _insert_raw(pg, 1, old_day + timedelta(hours=14), 30)
    _insert_raw(pg, 1, old_day + timedelta(hours=14, minutes=30), 50, is_open=False)
    _insert_raw(pg, 2, old_day + timedelta(hours=14), 10)
    recent = datetime.now(timezone.utc) - timedelta(days=2)
    _insert_raw(pg, 1, recent, 99)

    assert archive.main() == 0

    buckets = pg.execute(
        'SELECT "rideId", date, hour, "avgWait", "peakWait", "sampleCount", "isOpen" FROM "HourlyWaitSummary" ORDER BY "rideId"'
    ).fetchall()
    assert buckets == [
        (1, datetime(2026, 6, 1), 14, 30.0, 30, 2, True),
        (2, datetime(2026, 6, 1), 14, 10.0, 10, 1, True),
    ]
    assert _count(pg, "WaitTimeRecord") == 1
    assert _count(pg, "WaitTimeRecord", '"waitTime" = 99') == 1
    assert _runs(pg) == [("archive", 2, True, None)]


def test_archive_buckets_across_both_dst_transitions(pg):
    # Fall back, Nov 2 2025 (first Sunday of November): 01:30 PDT (08:30 UTC)
    # and 01:30 PST (09:30 UTC) are one park hour.
    _insert_raw(pg, 1, datetime(2025, 11, 2, 8, 30, tzinfo=timezone.utc), 20)
    _insert_raw(pg, 1, datetime(2025, 11, 2, 9, 30, tzinfo=timezone.utc), 40)
    # Spring forward, Mar 8 2026: 01:30 PST is followed directly by 03:00 PDT.
    _insert_raw(pg, 2, datetime(2026, 3, 8, 9, 30, tzinfo=timezone.utc), 5)
    _insert_raw(pg, 2, datetime(2026, 3, 8, 10, 0, tzinfo=timezone.utc), 15)

    assert archive.main() == 0

    buckets = pg.execute(
        'SELECT "rideId", date, hour, "avgWait", "sampleCount" FROM "HourlyWaitSummary" ORDER BY "rideId", hour'
    ).fetchall()
    assert buckets == [
        (1, datetime(2025, 11, 2), 1, 30.0, 2),
        (2, datetime(2026, 3, 8), 1, 5.0, 1),
        (2, datetime(2026, 3, 8), 3, 15.0, 1),
    ]


def test_archive_with_nothing_old_logs_a_zero_row_success(pg):
    _insert_raw(pg, 1, datetime.now(timezone.utc) - timedelta(hours=1), 20)

    assert archive.main() == 0

    assert _count(pg, "HourlyWaitSummary") == 0
    assert _count(pg, "WaitTimeRecord") == 1
    assert _runs(pg) == [("archive", 0, True, None)]


# ---------------------------------------------------------------------------
# archive: merge, renames, cutoff, retention
# ---------------------------------------------------------------------------

def _bucket(pg, ride_id):
    return pg.execute(
        'SELECT "rideName", "avgWait", "peakWait", "sampleCount", "isOpen" FROM "HourlyWaitSummary" WHERE "rideId" = %s',
        (ride_id,),
    ).fetchall()


def test_archive_merges_into_an_existing_bucket_instead_of_dropping_rows(pg):
    """Every archived raw row must be counted in a bucket, even when that bucket already exists."""
    pg.execute(
        'INSERT INTO "HourlyWaitSummary" (id, "rideId", "rideName", "landName", date, hour, "avgWait", "peakWait", "sampleCount", "isOpen") '
        "VALUES ('existing', 7, 'Old Name', 'Land', '2026-06-05', 3, 20.0, 25, 2, false)"
    )
    hour_start = datetime(2026, 6, 5, 3, 0, tzinfo=PT)
    _insert_raw(pg, 7, hour_start + timedelta(minutes=30), 40)
    _insert_raw(pg, 7, hour_start + timedelta(minutes=45), 60)

    assert archive.main() == 0

    # The pre-existing samples were all closed, so only observed open waits
    # affect the training target: (40 + 60) / 2 = 50.
    assert _bucket(pg, 7) == [("Ride 7", 50.0, 60, 4, True)]
    assert _count(pg, "WaitTimeRecord") == 0
    assert _runs(pg) == [("archive", 1, True, None)]


def test_archive_keeps_the_latest_name_when_a_ride_is_renamed_inside_an_hour(pg):
    hour_start = datetime(2026, 6, 1, 15, 0, tzinfo=PT)
    for minute, name in ((0, "Soarin' Over California"), (30, "Soarin' Around the World")):
        naive = (hour_start + timedelta(minutes=minute)).astimezone(timezone.utc).replace(tzinfo=None)
        pg.execute(
            'INSERT INTO "WaitTimeRecord" (id, "rideId", "rideName", "landName", "waitTime", "isOpen", "windowedAt", "recordedAt") '
            "VALUES (%s, 312, %s, 'Grizzly Peak', 50, true, %s, %s)",
            (str(uuid.uuid4()), name, naive, naive),
        )

    assert archive.main() == 0

    assert _bucket(pg, 312) == [("Soarin' Around the World", 50.0, 50, 2, True)]


def test_archive_never_splits_the_hour_containing_the_cutoff(pg):
    cutoff = archive.raw_cutoff(datetime.now(timezone.utc))
    _insert_raw(pg, 1, cutoff - timedelta(minutes=30), 11)   # before the cutoff hour: archived
    _insert_raw(pg, 2, cutoff, 22)                            # first half of the cutoff hour
    _insert_raw(pg, 2, cutoff + timedelta(minutes=30), 33)    # second half of the cutoff hour

    assert archive.main() == 0

    assert _count(pg, "WaitTimeRecord", '"rideId" = 1') == 0
    # If the clock crossed an hour mid-test both ride-2 rows are archived
    # together; what must never happen is one row archived and one left behind.
    assert _count(pg, "WaitTimeRecord", '"rideId" = 2') in (0, 2)


def test_archive_deletes_forecasts_older_than_the_retention_window(pg):
    now = datetime.now(timezone.utc)
    for label, days_ago in (("expired", 36), ("kept-old", 34), ("kept-future", -5)):
        pg.execute(
            'INSERT INTO "DailyForecast" (id, "rideId", "rideName", "landName", "forecastFor", "predictedWait", "crowdScore", "mlConfidence") '
            "VALUES (%s, 1, 'R', 'L', %s, 10, 10, 0.5)",
            (label, (now - timedelta(days=days_ago)).replace(tzinfo=None)),
        )

    assert archive.main() == 0

    remaining = {row[0] for row in pg.execute('SELECT id FROM "DailyForecast"').fetchall()}
    assert remaining == {"kept-old", "kept-future"}


# ---------------------------------------------------------------------------
# training history reads
# ---------------------------------------------------------------------------

def test_training_history_includes_raw_rows_older_than_the_retention_window(pg):
    """A late archive must not open a gap in training data."""
    from pipeline import load_hourly_history

    now = datetime.now(timezone.utc)
    _insert_raw(pg, 1, now - timedelta(days=45), 30)   # unarchived, older than 30 days
    _insert_raw(pg, 1, now - timedelta(days=2), 40)

    waits, _ = load_hourly_history(pg)

    assert sorted(w.avg_wait for w in waits.values()) == [30, 40]


def test_training_history_uses_the_most_recent_name_across_both_tables(pg):
    from pipeline import load_hourly_history

    pg.execute(
        'INSERT INTO "HourlyWaitSummary" (id, "rideId", "rideName", "landName", date, hour, "avgWait", "peakWait", "sampleCount", "isOpen") '
        "VALUES ('h1', 312, 'Soarin'' Over California', 'Grizzly Peak', '2026-05-01', 12, 45.0, 50, 2, true)"
    )
    _insert_raw(pg, 312, datetime.now(timezone.utc) - timedelta(days=1), 55)
    pg.execute('UPDATE "WaitTimeRecord" SET "rideName" = %s', ("Soarin' Around the World",))

    waits, names = load_hourly_history(pg)

    assert names == {(16, 312): ("Soarin' Around the World", "Land")}  # the newest sighting, raw
    assert len(waits) == 1  # the archived hour has no open sample, so it is not an hour of data


def test_generate_forecasts_refuses_to_run_after_other_statements_in_its_transaction(pg):
    """REPEATABLE READ can only be chosen first; a caller breaking that fails loudly."""
    from pipeline import generate_forecasts

    with pytest.raises(psycopg.errors.ActiveSqlTransaction):
        with pg.transaction():
            pg.execute("SELECT 1")
            generate_forecasts(pg, datetime.now(timezone.utc), days=2)


# ---------------------------------------------------------------------------
# check_freshness
# ---------------------------------------------------------------------------

def test_fetch_status_on_an_empty_database(pg):
    assert check_freshness.fetch_status(pg) == (None, None, None)


def test_fetch_status_only_counts_successful_train_runs(pg):
    base = datetime(2026, 9, 14, 6, 0)
    for job, success, ran_at in [
        ("train", True, base - timedelta(days=1)),
        ("train", False, base),                       # newer, but failed
        ("collect", True, base + timedelta(hours=5)),  # newer, wrong job
    ]:
        pg.execute(
            'INSERT INTO "CollectRun" (id, job, "ranAt", "rowsUpserted", success) VALUES (%s, %s, %s, 0, %s)',
            (str(uuid.uuid4()), job, ran_at, success),
        )
    for forecast_for in (datetime(2026, 10, 1), datetime(2026, 10, 12, 6, 30)):
        pg.execute(
            'INSERT INTO "DailyForecast" (id, "rideId", "rideName", "landName", "forecastFor", "predictedWait", "crowdScore", "mlConfidence") '
            "VALUES (%s, 1, 'R', 'L', %s, 10, 10, 0.5)",
            (str(uuid.uuid4()), forecast_for),
        )
    _insert_raw(pg, 1, datetime(2026, 8, 20, 12, 0, tzinfo=timezone.utc), 10)
    _insert_raw(pg, 1, datetime(2026, 9, 13, 12, 0, tzinfo=timezone.utc), 10)

    assert check_freshness.fetch_status(pg) == (
        base - timedelta(days=1),
        datetime(2026, 10, 12, 6, 30),
        datetime(2026, 8, 20, 12, 0),
    )


def _model_run_with(pg, version, cutoff, metrics):
    pg.execute(
        'INSERT INTO "ModelRun" (id, version, "featureVersion", "trainingCutoff", metrics) VALUES (%s, %s, %s, %s, %s)',
        (str(uuid.uuid4()), version, "f", cutoff, json.dumps(metrics)),
    )


def test_fetch_latest_guard_on_an_empty_database(pg):
    assert check_freshness.fetch_latest_guard(pg) == (None, None)


def test_fetch_latest_guard_reads_the_newest_run_that_recorded_one(pg):
    base = datetime(2026, 12, 15, 13, 0)
    tripped = {"rows": 650000, "modelMae": 7.8, "baselineMae": 6.9, "ratio": 1.1304, "limit": 1.05, "tripped": True}
    _model_run_with(pg, pipeline.MODEL_VERSION, base - timedelta(days=1), {"guard": {**tripped, "tripped": False}})
    _model_run_with(pg, pipeline.MODEL_VERSION, base, {"guard": tripped})
    _model_run_with(pg, "seasonal-naive-v1", base + timedelta(seconds=1), {"rideCount": 50})  # newer, no guard
    _model_run_with(pg, "xgboost-per-ride-v4", base + timedelta(hours=1), {"meanCvMae": 5.0})  # pre-P6, no guard

    ran_at, guard = check_freshness.fetch_latest_guard(pg)

    assert ran_at == base
    assert guard == tripped and guard["tripped"] is True and guard["ratio"] == 1.1304  # jsonb types round-trip


def test_fetch_latest_guard_returns_a_null_guard_as_none(pg):
    cutoff = datetime(2026, 12, 15, 13, 0)
    _model_run_with(pg, pipeline.MODEL_VERSION, cutoff, {"guard": None})  # a run without CV evidence
    assert check_freshness.fetch_latest_guard(pg) == (cutoff, None)


def test_train_stores_observed_weather_and_trains_on_it(pg, open_meteo):
    now = datetime.now(timezone.utc)
    _seed_training_data(pg, now)
    today = now.astimezone(PT).date()
    yesterday, older = today - timedelta(days=1), today - timedelta(days=3)
    open_meteo.days = {yesterday: (66.0, 48.0, 0.0), older: (58.0, 45.0, 7.5)}

    assert train.main() == 0

    stored = pg.execute(
        'SELECT date::date, "tempHigh", "tempLow", "precipMm", source FROM "WeatherObservation" ORDER BY date'
    ).fetchall()
    assert stored == [(older, 58.0, 45.0, 7.5, "open-meteo-archive"), (yesterday, 66.0, 48.0, 0.0, "open-meteo-archive")]
    [metrics] = pg.execute(
        'SELECT metrics FROM "ModelRun" WHERE version = %s', (pipeline.MODEL_VERSION,)
    ).fetchone()
    coverage = metrics["contextCoverage"]
    # Training coverage counts (park, day)s with training hours: 29 raw days and 29
    # archived days in park 16. Observed weather covers 2 of them.
    assert coverage["training"]["n"] == 58
    assert coverage["training"]["weather"] == pytest.approx(2 / 58, abs=1e-4)
    assert coverage["training"]["tier"] == 1.0
    assert coverage["serving"]["tier"] == 1.0 and coverage["serving"]["weather"] == 1.0


def test_train_succeeds_when_the_weather_archive_is_down(pg, open_meteo):
    _seed_training_data(pg, datetime.now(timezone.utc))
    open_meteo.status = 503

    assert train.main() == 0

    assert _count(pg, "WeatherObservation") == 0
    assert _count(pg, "DailyForecast") > 0
