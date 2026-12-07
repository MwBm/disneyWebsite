"""Stale-ride suppression: rides with no recent open observation get no forecast.

A ride closed for refurbishment keeps months of history, so without this rule
train.py kept predicting ordinary waits for it, listed it as active in the
catalogue and averaged those phantom waits into the park crowd score.
Closed hours are not in HourlyWait at all, so only open hours count.
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import pipeline
from factories import HOURLY_KEY, NAMES_KEY, hourly_rows, ride_names
from features import HourlyWait
from pipeline import PARK_TZ, active_ride_keys, parse_stale_ride_days

CONFIG_PATH = Path(__file__).resolve().parents[2] / "src" / "lib" / "ride-config.json"
NOW = datetime(2026, 12, 6, 7, 0, tzinfo=timezone.utc)  # 23:00 Pacific on Dec 5
TODAY = NOW.astimezone(PARK_TZ).date()


def _open(ride_id, at: datetime, *, park_id=16, wait=30.0):
    """The open hour containing `at`, as an HourlyWaits entry."""
    local = at.astimezone(PARK_TZ)
    return {(park_id, ride_id, local.date(), local.hour): HourlyWait(wait, 2)}


def _merge(*parts):
    out = {}
    for part in parts:
        out.update(part)
    return out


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
    assert active_ride_keys({}, NOW, 7) == frozenset()


def test_an_open_hour_starting_exactly_at_the_cutoff_is_active():
    assert active_ride_keys(_open(1, NOW - timedelta(days=7)), NOW, 7) == {(16, 1)}


def test_an_open_hour_starting_just_before_the_cutoff_is_stale():
    assert active_ride_keys(_open(1, NOW - timedelta(days=7, hours=1)), NOW, 7) == frozenset()


def test_an_hour_that_has_not_started_yet_does_not_count():
    assert active_ride_keys(_open(1, NOW + timedelta(hours=1)), NOW, 7) == frozenset()


def test_the_current_hour_counts():
    assert active_ride_keys(_open(1, NOW), NOW, 7) == {(16, 1)}


def test_a_ride_returning_from_refurbishment_is_active_again():
    history = _merge(*(_open(1, NOW - timedelta(days=d)) for d in range(90, 120)), _open(1, NOW - timedelta(days=1)))
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_the_same_ride_id_is_judged_separately_in_each_park():
    history = _merge(_open(1, NOW - timedelta(days=1), park_id=16), _open(1, NOW - timedelta(days=30), park_id=17))
    assert active_ride_keys(history, NOW, 7) == {(16, 1)}


def test_a_naive_now_is_read_as_utc():
    assert active_ride_keys(_open(1, NOW - timedelta(days=7)), NOW.replace(tzinfo=None), 7) == {(16, 1)}


def test_a_pacific_now_is_the_same_instant():
    assert active_ride_keys(_open(1, NOW - timedelta(days=7)), NOW.astimezone(PARK_TZ), 7) == {(16, 1)}


def test_the_window_length_is_respected():
    history = _open(1, NOW - timedelta(days=10))
    assert active_ride_keys(history, NOW, 7) == frozenset()
    assert active_ride_keys(history, NOW, 14) == {(16, 1)}


def test_active_ride_keys_defaults_to_the_configured_window():
    assert active_ride_keys(_open(1, NOW - timedelta(days=pipeline.STALE_RIDE_DAYS)), NOW) == {(16, 1)}


def test_the_repeated_fall_back_hour_is_read_as_its_first_occurrence():
    # 01:00 on Nov 1 2026 happens twice; HourlyWait folds both into hour 1. The
    # first (PDT) starts at 08:00 UTC, the second (PST) at 09:00 UTC. A cutoff
    # at 08:30 UTC between them shows which one is used.
    history = {(16, 1, date(2026, 11, 1), 1): HourlyWait(5.0, 2)}
    assert active_ride_keys(history, datetime(2026, 11, 8, 8, 30, tzinfo=timezone.utc), 7) == frozenset()
    assert active_ride_keys(history, datetime(2026, 11, 8, 7, 59, tzinfo=timezone.utc), 7) == {(16, 1)}


# ---------------------------------------------------------------------------
# generate_forecasts
# ---------------------------------------------------------------------------

def _rows(ride_id, first_day_back, n_days, wait=20.0, park_id=16, hours=range(10, 20)):
    """HourlyWait rows for `n_days` park days, the first `first_day_back` days before today."""
    days = [TODAY - timedelta(days=first_day_back + i) for i in range(n_days)]
    return hourly_rows(ride_id, days, hours, wait if callable(wait) else (lambda d, h: wait + (d.day * 7 + h * 3) % 20), park_id=park_id)


def _run(fake_db, rows, ride_ids, park_names=None):
    fake_db.results[NAMES_KEY] = park_names or ride_names(ride_ids)
    fake_db.results[HOURLY_KEY] = rows
    conn = fake_db.connect("x")
    pipeline.generate_forecasts(conn, NOW, days=2)
    return conn


def _statement(conn, fragment):
    [statement] = [s for s in conn.statements if fragment in s.sql]
    return statement


def _model_metrics(conn):
    [run] = [s for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql and s.params[1] == pipeline.MODEL_VERSION]
    return json.loads(run.params[4])


def _evaluated_rides(conn):
    model_eval = [s for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql][0]
    return {row[3] for row in model_eval.params}


def test_a_stale_ride_gets_no_slot_or_daily_forecast(fake_db):
    conn = _run(fake_db, _rows(1, 1, 12) + _rows(2, 10, 12), [1, 2])

    assert {row[2] for row in _statement(conn, 'INSERT INTO "DailyForecast"').params} == {1}
    assert {row[2] for row in _statement(conn, 'INSERT INTO "RideDayForecast"').params} == {1}
    assert _evaluated_rides(conn) == {1}


def test_a_stale_ride_is_left_inactive_in_the_catalogue(fake_db):
    conn = _run(fake_db, _rows(1, 1, 12) + _rows(2, 10, 12), [1, 2])

    deactivate = _statement(conn, 'UPDATE "RideCatalog" SET "isActive" = false')
    assert deactivate.params == ([16],)
    assert [row[1] for row in _statement(conn, 'INSERT INTO "RideCatalog"').params] == [1]


def test_stale_rides_are_not_trained(fake_db, monkeypatch):
    trained_on: list[set] = []
    real_train = pipeline.train_ride_models

    def spy(grid, training, before_day, ride_keys=None, **kwargs):
        trained_on.append(set(grid.ride_keys))
        return real_train(grid, training, before_day, ride_keys, **kwargs)

    monkeypatch.setattr(pipeline, "train_ride_models", spy)
    _run(fake_db, _rows(1, 1, 12) + _rows(2, 10, 12), [1, 2])

    assert trained_on == [{(16, 1)}]


ACTIVE_DAYTIME = [(1, 60), (2, 40), (3, 20), (4, 10)]


def _active_daytime_rows():
    return [row for ride_id, base in ACTIVE_DAYTIME for row in _rows(ride_id, 1, 12, base)]


def test_a_stale_ride_does_not_move_the_crowd_score(fake_db):
    # 120 daytime hours, so calibration uses real percentiles, not the fallback anchors.
    active_only = _run(fake_db, _active_daytime_rows(), [1, 2, 3, 4])
    # Ride 9 had the park's longest waits before it closed. Left in, it would
    # take the only headliner slot and raise every calibration anchor.
    with_stale = _run(fake_db, _active_daytime_rows() + _rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    def scores(conn):
        return sorted((row[1], row[2], row[3]) for row in _statement(conn, 'INSERT INTO "ParkDayForecast"').params)

    assert scores(active_only), "fixture must produce crowd scores"
    assert scores(with_stale) == scores(active_only)


def test_headliners_are_resolved_from_active_rides_only(fake_db, monkeypatch):
    seen: list[set] = []
    real = pipeline.resolve_headliner_ids

    def spy(waits, *args, **kwargs):
        seen.append({(p, r) for p, r, _, _ in waits})
        return real(waits, *args, **kwargs)

    monkeypatch.setattr(pipeline, "resolve_headliner_ids", spy)
    _run(fake_db, _active_daytime_rows() + _rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    assert seen == [{(16, 1), (16, 2), (16, 3), (16, 4)}]


def test_crowd_calibration_uses_active_rides_only(fake_db, monkeypatch):
    seen: list[set] = []
    real = pipeline.build_crowd_calibration

    def spy(waits, headliner_ids):
        seen.append({(p, r) for p, r, _, _ in waits})
        return real(waits, headliner_ids)

    monkeypatch.setattr(pipeline, "build_crowd_calibration", spy)
    _run(fake_db, _active_daytime_rows() + _rows(9, 10, 12, 180), [1, 2, 3, 4, 9])

    assert seen == [{(16, 1), (16, 2), (16, 3), (16, 4)}]


def test_the_model_run_records_how_many_rides_were_stale(fake_db):
    conn = _run(fake_db, _rows(1, 1, 12) + _rows(2, 10, 12) + _rows(3, 30, 3), [1, 2, 3])

    metrics = _model_metrics(conn)
    assert metrics["staleRideCount"] == 2
    assert metrics["rideModelCount"] == 1


def test_the_model_run_reports_zero_stale_rides_when_all_are_fresh(fake_db):
    conn = _run(fake_db, _rows(1, 1, 12), [1])

    metrics = _model_metrics(conn)
    assert metrics["staleRideCount"] == 0


def test_every_ride_stale_fails_loudly_instead_of_publishing_nothing(fake_db):
    # A week with no open observation anywhere means collection is broken, not
    # that every ride closed; fail the job so the run is logged as a failure.
    fake_db.results[NAMES_KEY] = ride_names([1])
    fake_db.results[HOURLY_KEY] = _rows(1, 10, 12)
    conn = fake_db.connect("x")

    with pytest.raises(RuntimeError, match="no open observation in the last 7 days"):
        pipeline.generate_forecasts(conn, NOW, days=2)
    assert not any('INSERT INTO "DailyForecast"' in sql for sql in conn.sql)
    assert not any('"RideCatalog"' in sql for sql in conn.sql)


def test_a_ride_open_only_today_is_active_but_trains_on_nothing_yet(fake_db):
    # Open hours on the issue date itself make the ride active, but features
    # and training read only earlier days: with no earlier hour it gets no model.
    conn = _run(fake_db, _rows(1, 1, 12) + _rows(2, 0, 1, hours=range(10, 12)), [1, 2])
    assert {row[2] for row in _statement(conn, 'INSERT INTO "DailyForecast"').params} == {1}


def test_a_park_whose_rides_are_all_stale_gets_no_new_crowd_score(fake_db):
    rows = _rows(1, 1, 12, park_id=16) + _rows(5, 10, 12, park_id=17)
    conn = _run(fake_db, rows, [1, 5], park_names=ride_names([1], 16) + ride_names([5], 17))

    assert {row[1] for row in _statement(conn, 'INSERT INTO "ParkDayForecast"').params} == {16}
    # Park 17's rides are still deactivated, so the website hides its stale rows.
    assert _statement(conn, 'UPDATE "RideCatalog" SET "isActive" = false').params == ([16, 17],)
