"""Stale-ride suppression: rides with no recent open observation get no forecast.

A ride closed for refurbishment keeps months of history, so without this rule
train.py kept predicting ordinary waits for it, listed it as active in the
catalogue and averaged those phantom waits into the park crowd score.
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import pipeline
from pipeline import PARK_TZ, active_ride_keys, parse_stale_ride_days
from schemas import RideHistory

CONFIG_PATH = Path(__file__).resolve().parents[2] / "src" / "lib" / "ride-config.json"
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)  # 23:00 Pacific, when train runs


def _rec(ride_id, at, *, park_id=16, is_open=True, wait=30):
    return RideHistory(
        ride_id=ride_id, park_id=park_id, ride_name=f"Ride {ride_id}", land_name="Land",
        wait_time=wait, is_open=is_open, recorded_at=at,
    )


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def test_stale_ride_days_comes_from_ride_config():
    config = json.loads(CONFIG_PATH.read_text())
    assert pipeline.STALE_RIDE_DAYS == config["staleRideDays"] == 7


@pytest.mark.parametrize("value", [1, 7, 30])
def test_parse_stale_ride_days_accepts_positive_integers(value):
    assert parse_stale_ride_days({"staleRideDays": value}) == value


@pytest.mark.parametrize("value", [0, -1, 1.5, "7", True, None])
def test_parse_stale_ride_days_rejects_anything_but_a_positive_integer(value):
    # bool is an int subclass in Python; `true` in JSON must not mean "1 day".
    with pytest.raises(ValueError, match="staleRideDays"):
        parse_stale_ride_days({"staleRideDays": value})


def test_parse_stale_ride_days_requires_the_key():
    with pytest.raises(ValueError, match="staleRideDays"):
        parse_stale_ride_days({})


# ---------------------------------------------------------------------------
# active_ride_keys
# ---------------------------------------------------------------------------

def test_empty_history_has_no_active_rides():
    assert active_ride_keys([], NOW, 7) == frozenset()


def test_open_observation_exactly_at_the_cutoff_is_active():
    history = [_rec(1, NOW - timedelta(days=7))]
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_open_observation_just_before_the_cutoff_is_stale():
    history = [_rec(1, NOW - timedelta(days=7, seconds=1))]
    assert active_ride_keys(history, NOW, 7) == frozenset()


def test_recent_closed_observations_do_not_keep_a_ride_active():
    # The refurbishment case: queue-times keeps listing the ride, closed.
    history = [_rec(1, NOW - timedelta(days=60))] + [
        _rec(1, NOW - timedelta(hours=h), is_open=False, wait=0) for h in range(1, 48)
    ]
    assert active_ride_keys(history, NOW, 7) == frozenset()


def test_a_ride_that_was_never_open_is_stale():
    history = [_rec(1, NOW - timedelta(hours=1), is_open=False, wait=0)]
    assert active_ride_keys(history, NOW, 7) == frozenset()


def test_a_brand_new_ride_with_one_open_observation_is_active():
    history = [_rec(1, NOW - timedelta(hours=1))]
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_a_ride_returning_from_refurbishment_is_active_again():
    history = [_rec(1, NOW - timedelta(days=d)) for d in range(90, 120)]
    history.append(_rec(1, NOW - timedelta(days=1)))
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_the_same_ride_id_is_judged_separately_in_each_park():
    history = [
        _rec(1, NOW - timedelta(days=1), park_id=16),
        _rec(1, NOW - timedelta(days=30), park_id=17),
    ]
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_a_naive_now_is_read_as_utc():
    history = [_rec(1, NOW - timedelta(days=7))]
    assert active_ride_keys(history, NOW.replace(tzinfo=None), 7) == {(16, 1)}


def test_a_pacific_now_is_the_same_instant():
    history = [_rec(1, NOW - timedelta(days=7))]
    assert active_ride_keys(history, NOW.astimezone(PARK_TZ), 7) == {(16, 1)}


def test_the_window_length_is_respected():
    history = [_rec(1, NOW - timedelta(days=10))]
    assert active_ride_keys(history, NOW, 7) == frozenset()
    assert active_ride_keys(history, NOW, 14) == {(16, 1)}


def test_active_ride_keys_defaults_to_the_configured_window():
    history = [_rec(1, NOW - timedelta(days=pipeline.STALE_RIDE_DAYS))]
    assert active_ride_keys(history, NOW) == {(16, 1)}


# ---------------------------------------------------------------------------
# generate_forecasts
# ---------------------------------------------------------------------------

RAW_KEY = 'SELECT "parkId", "rideId", "waitTime", "isOpen", "windowedAt" FROM "WaitTimeRecord"'
NAMES_KEY = 'SELECT DISTINCT ON ("parkId", "rideId")'


def _raw_rows(ride_id, first_day_back, n_days, wait=20, park_id=16):
    """RAW_HISTORY_SQL rows: one open record per day, `first_day_back` days before NOW onward."""
    return [
        (park_id, ride_id, wait, True, (NOW - timedelta(days=first_day_back + i)).replace(tzinfo=None))
        for i in range(n_days)
    ]


def _run(fake_db, raw_rows, ride_ids):
    fake_db.results[NAMES_KEY] = [(16, rid, f"Ride {rid}", "Land") for rid in ride_ids]
    fake_db.results[RAW_KEY] = raw_rows
    conn = fake_db.connect("x")
    pipeline.generate_forecasts(conn, NOW, days=2)
    return conn


def _statement(conn, fragment):
    [statement] = [s for s in conn.statements if fragment in s.sql]
    return statement


def test_a_stale_ride_gets_no_slot_or_daily_forecast(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12), [1, 2])

    assert {row[2] for row in _statement(conn, 'INSERT INTO "DailyForecast"').params} == {1}
    assert {row[2] for row in _statement(conn, 'INSERT INTO "RideDayForecast"').params} == {1}
    assert {row[3] for row in _statement(conn, 'INSERT INTO "ForecastEvaluation"').params} == {1}


def test_a_stale_ride_is_left_inactive_in_the_catalogue(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12), [1, 2])

    # Every ride in the park is first marked inactive, then only active rides are re-activated.
    deactivate = _statement(conn, 'UPDATE "RideCatalog" SET "isActive" = false')
    assert deactivate.params == ([16],)
    assert [row[1] for row in _statement(conn, 'INSERT INTO "RideCatalog"').params] == [1]


def test_stale_rides_are_not_trained(fake_db, monkeypatch):
    trained_on: list[set] = []
    real_train = pipeline.train_ride_models

    def spy(records):
        trained_on.append({(r.park_id, r.ride_id) for r in records})
        return real_train(records)

    monkeypatch.setattr(pipeline, "train_ride_models", spy)
    _run(fake_db, _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12), [1, 2])

    assert trained_on == [{(16, 1)}]


def _daytime_rows(ride_id, first_day_back, n_days, base_wait):
    """Open rows at 10:00–19:00 Pacific, inside the crowd-calibration daytime window.

    Waits vary by day and hour so the calibration percentiles are distinct.
    """
    today = NOW.astimezone(PARK_TZ).date()
    rows = []
    for d in range(first_day_back, first_day_back + n_days):
        for hour in range(10, 20):
            local = datetime.combine(today - timedelta(days=d), datetime.min.time(), PARK_TZ) + timedelta(hours=hour)
            wait = base_wait + (d * 7 + hour * 3) % 20
            rows.append((16, ride_id, wait, True, local.astimezone(timezone.utc).replace(tzinfo=None)))
    return rows


ACTIVE_DAYTIME = [(1, 60), (2, 40), (3, 20), (4, 10)]


def _active_daytime_rows():
    return [row for ride_id, base in ACTIVE_DAYTIME for row in _daytime_rows(ride_id, 1, 12, base)]


def test_a_stale_ride_does_not_move_the_crowd_score(fake_db):
    # 120 daytime slots, so calibration uses real percentiles, not the fallback anchors.
    active_only = _run(fake_db, _active_daytime_rows(), [1, 2, 3, 4])
    # Ride 9 had the park's longest waits before it closed. Left in, it would
    # take the only headliner slot and raise every calibration anchor.
    with_stale = _run(fake_db, _active_daytime_rows() + _daytime_rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    def scores(conn):
        return sorted((row[1], row[2], row[3]) for row in _statement(conn, 'INSERT INTO "ParkDayForecast"').params)

    assert scores(active_only), "fixture must produce crowd scores"
    assert scores(with_stale) == scores(active_only)


def test_headliners_are_resolved_from_active_rides_only(fake_db, monkeypatch):
    seen: list[set] = []
    real = pipeline.resolve_headliner_ids

    def spy(history, *args, **kwargs):
        seen.append({(r.park_id, r.ride_id) for r in history})
        return real(history, *args, **kwargs)

    monkeypatch.setattr(pipeline, "resolve_headliner_ids", spy)
    _run(fake_db, _active_daytime_rows() + _daytime_rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    assert seen == [{(16, 1), (16, 2), (16, 3), (16, 4)}]


def test_crowd_calibration_uses_active_rides_only(fake_db, monkeypatch):
    seen: list[set] = []
    real = pipeline.build_crowd_calibration

    def spy(history, headliner_ids):
        seen.append({(r.park_id, r.ride_id) for r in history})
        return real(history, headliner_ids)

    monkeypatch.setattr(pipeline, "build_crowd_calibration", spy)
    _run(fake_db, _active_daytime_rows() + _daytime_rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    assert seen == [{(16, 1), (16, 2), (16, 3), (16, 4)}]


def test_lag_lookups_are_not_fetched_for_stale_rides(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12), [1, 2])

    archive_lag = _statement(conn, 'SELECT "parkId", "rideId", date::date, hour, "avgWait" FROM "HourlyWaitSummary"')
    assert archive_lag.params[1] == [1]


def test_the_model_run_records_how_many_rides_were_stale(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12) + _raw_rows(2, 10, 12) + _raw_rows(3, 30, 3), [1, 2, 3])

    metrics = json.loads(_statement(conn, 'INSERT INTO "ModelRun"').params[4])
    assert metrics["staleRideCount"] == 2
    assert metrics["rideModelCount"] == 1


def test_the_model_run_reports_zero_stale_rides_when_all_are_fresh(fake_db):
    conn = _run(fake_db, _raw_rows(1, 1, 12), [1])

    metrics = json.loads(_statement(conn, 'INSERT INTO "ModelRun"').params[4])
    assert metrics["staleRideCount"] == 0


def test_every_ride_stale_fails_loudly_instead_of_publishing_nothing(fake_db):
    # A week with no open observation anywhere means collection is broken, not
    # that every ride closed; fail the job so the run is logged as a failure.
    fake_db.results[NAMES_KEY] = [(16, 1, "Ride 1", "Land")]
    fake_db.results[RAW_KEY] = _raw_rows(1, 10, 12)
    conn = fake_db.connect("x")

    with pytest.raises(RuntimeError, match="no open observation in the last 7 days"):
        pipeline.generate_forecasts(conn, NOW, days=2)
    assert not any('INSERT INTO "DailyForecast"' in sql for sql in conn.sql)
    assert not any('"RideCatalog"' in sql for sql in conn.sql)


def test_a_park_whose_rides_are_all_stale_gets_no_new_crowd_score(fake_db):
    raw = _raw_rows(1, 1, 12, park_id=16) + _raw_rows(5, 10, 12, park_id=17)
    fake_db.results[NAMES_KEY] = [(16, 1, "Ride 1", "Land"), (17, 5, "Ride 5", "Land")]
    fake_db.results[RAW_KEY] = raw
    conn = fake_db.connect("x")
    pipeline.generate_forecasts(conn, NOW, days=2)

    assert {row[1] for row in _statement(conn, 'INSERT INTO "ParkDayForecast"').params} == {16}
    # Park 17's rides are still deactivated, so the website hides its stale rows.
    assert _statement(conn, 'UPDATE "RideCatalog" SET "isActive" = false').params == ([16, 17],)
