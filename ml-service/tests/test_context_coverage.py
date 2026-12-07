"""The nightly job records how much date context it had, and warns when the next week lacks it.

For two weeks in Nov–Dec 2026 the date-context sync failed and every slot was
forecast with made-up defaults, with no signal anywhere. ModelRun.metrics'
contextCoverage and the warning make that visible.
"""

import json
import logging
from datetime import date, datetime, timedelta, timezone

import pipeline
from factories import HOURLY_KEY, hourly_rows

NOW = datetime(2026, 12, 7, 6, 17, tzinfo=timezone.utc)  # 22:17 PST, Dec 6
ISSUE = date(2026, 12, 6)
NAMES_KEY = 'SELECT DISTINCT ON ("parkId", "rideId")'
CONTEXTS_KEY = 'FROM "DateContext"'
OBSERVATIONS_KEY = 'FROM "WeatherObservation"'


def _hourly_rows(ride_id, n_days, park_id=16):
    """Open hours on the n_days park days before the issue date."""
    return hourly_rows(ride_id, [ISSUE - timedelta(days=1 + i) for i in range(n_days)], range(9, 21), 20.0, park_id=park_id)


def _context_rows(days, park_id=16, *, weather=True):
    return [
        (park_id, day, 3, None, *((70.0, 50.0, 0.0) if weather else (None, None, None)))
        for day in days
    ]


def _run(fake_db, contexts, observations=()):
    fake_db.results[NAMES_KEY] = [(16, 1, "Ride 1", "Land")]
    fake_db.results[HOURLY_KEY] = _hourly_rows(1, 12)
    fake_db.results[CONTEXTS_KEY] = contexts
    fake_db.results[OBSERVATIONS_KEY] = list(observations)
    conn = fake_db.connect("x")
    pipeline.generate_forecasts(conn, NOW, days=30)
    return conn


def _coverage(conn):
    [run] = [s.params for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql and s.params[1] == pipeline.MODEL_VERSION]
    return json.loads(run[4])["contextCoverage"]


def _week():
    return [ISSUE + timedelta(days=d) for d in range(7)]


def test_full_context_for_the_next_week_is_recorded_and_quiet(fake_db, caplog):
    caplog.set_level(logging.WARNING)
    conn = _run(fake_db, _context_rows(_week()))

    serving = _coverage(conn)["serving"]
    assert serving == {"n": 3 + 6 * 32, "tier": 1.0, "weather": 1.0}  # 22:30–23:30 tonight, then 6 full days
    assert "Date context is missing" not in caplog.text


def test_context_beyond_the_next_week_does_not_count(fake_db, caplog):
    caplog.set_level(logging.WARNING)
    later = [ISSUE + timedelta(days=d) for d in range(7, 30)]
    conn = _run(fake_db, _context_rows(later))

    assert _coverage(conn)["serving"]["tier"] == 0.0
    assert "Date context is missing" in caplog.text


def test_no_context_at_all_warns_and_records_zero(fake_db, caplog):
    caplog.set_level(logging.WARNING)
    conn = _run(fake_db, [])

    assert _coverage(conn)["serving"] == {"n": 3 + 6 * 32, "tier": 0.0, "weather": 0.0}
    assert "Date context is missing for the next 7 days (tier/weather" in caplog.text


def test_missing_weather_alone_warns_about_weather(fake_db, caplog):
    caplog.set_level(logging.WARNING)
    _run(fake_db, _context_rows(_week(), weather=False))

    assert "(weather known share" in caplog.text


def test_training_coverage_counts_observed_weather_not_stored_forecasts(fake_db):
    trained_days = [ISSUE - timedelta(days=1 + i) for i in range(12)]
    observed = [(d, 60.0, 45.0, 0.0) for d in trained_days[:6]]
    conn = _run(fake_db, _context_rows(trained_days + _week()), observed)

    training = _coverage(conn)["training"]
    assert training["n"] == 12  # one per (park, day) with training hours
    assert training["tier"] == 1.0
    assert training["weather"] == 0.5
