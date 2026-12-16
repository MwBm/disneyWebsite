"""weather.py: the shared config, the Open-Meteo archive client and WeatherObservation SQL."""

import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

import weather as w

NOW = datetime(2026, 12, 6, 14, 36, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Shared config
# ---------------------------------------------------------------------------

def test_config_matches_the_file_weather_ts_reads():
    with open(w.WEATHER_CONFIG_PATH) as f:
        raw = json.load(f)
    assert (w.CONFIG.latitude, w.CONFIG.longitude) == (raw["latitude"], raw["longitude"])
    assert w.FORECAST_HORIZON_DAYS == raw["forecastHorizonDays"] == 16
    assert w.RAINY_PRECIP_MM == raw["rainyPrecipMm"] == 2.5
    assert w.climatology(date(2026, 7, 4)) == w.Weather(93.0, 69.0, 0.0)
    assert w.climatology(date(2026, 12, 31)) == w.Weather(67.0, 47.0, 2.0)


def test_config_without_twelve_months_of_normals_is_rejected(tmp_path):
    with open(w.WEATHER_CONFIG_PATH) as f:
        raw = json.load(f)
    del raw["monthlyNormals"]["7"]
    path = tmp_path / "weather.json"
    path.write_text(json.dumps(raw))

    with pytest.raises(ValueError, match="months 1–12"):
        w.load_weather_config(path)


# ---------------------------------------------------------------------------
# Archive client
# ---------------------------------------------------------------------------

def test_archive_url_asks_for_pacific_days_in_fahrenheit_and_mm():
    url = w.archive_url(date(2026, 11, 1), date(2026, 11, 30))

    assert url.startswith(w.ARCHIVE_URL + "?")
    for part in ("start_date=2026-11-01", "end_date=2026-11-30", "temperature_unit=fahrenheit",
                 "precipitation_unit=mm", "timezone=America%2FLos_Angeles", "latitude=33.8366"):
        assert part in url


def test_parse_archive_skips_days_the_archive_has_not_filled():
    body = {"daily": {
        "time": ["2026-12-01", "2026-12-02", "2026-12-03"],
        "temperature_2m_max": [61.7, 65.4, None],
        "temperature_2m_min": [44.0, None, 50.0],
        "precipitation_sum": [0.0, 1.0, 2.0],
    }}
    assert w.parse_archive(body) == {date(2026, 12, 1): w.Weather(61.7, 44.0, 0.0)}


def test_parse_archive_of_an_empty_body_is_empty():
    assert w.parse_archive({}) == {}


def test_parse_archive_rejects_ragged_columns():
    body = {"daily": {"time": ["2026-12-01"], "temperature_2m_max": [], "temperature_2m_min": [1.0],
                      "precipitation_sum": [0.0]}}
    with pytest.raises(ValueError, match="different lengths"):
        w.parse_archive(body)


@pytest.mark.parametrize("start, end, expected", [
    (date(2026, 3, 1), date(2026, 3, 1), [(date(2026, 3, 1), date(2026, 3, 1))]),
    (date(2024, 7, 8), date(2026, 2, 1), [
        (date(2024, 7, 8), date(2024, 12, 31)),
        (date(2025, 1, 1), date(2025, 12, 31)),
        (date(2026, 1, 1), date(2026, 2, 1)),
    ]),
    (date(2026, 12, 31), date(2027, 1, 1), [(date(2026, 12, 31), date(2026, 12, 31)), (date(2027, 1, 1), date(2027, 1, 1))]),
    (date(2026, 3, 2), date(2026, 3, 1), []),
])
def test_year_chunks(start, end, expected):
    assert w.year_chunks(start, end) == expected


def test_fetch_observed_weather_requests_each_year_once(open_meteo):
    open_meteo.days = {date(2025, 12, 31): (60.0, 45.0, 0.5), date(2026, 1, 1): (62.0, 44.0, 0.0)}

    observed = w.fetch_observed_weather(date(2025, 12, 30), date(2026, 1, 2))

    assert observed == {date(2025, 12, 31): w.Weather(60.0, 45.0, 0.5), date(2026, 1, 1): w.Weather(62.0, 44.0, 0.0)}
    assert [(r["start_date"], r["end_date"]) for r in open_meteo.requests] == [
        ("2025-12-30", "2025-12-31"), ("2026-01-01", "2026-01-02"),
    ]


def test_fetch_observed_weather_raises_on_a_client_error(open_meteo):
    open_meteo.status = 400
    with pytest.raises(httpx.HTTPStatusError):
        w.fetch_observed_weather(date(2026, 12, 1), date(2026, 12, 2))
    assert len(open_meteo.requests) == 1  # a 400 is not retried


def test_fetch_observed_weather_retries_a_server_error_then_raises(open_meteo):
    open_meteo.status = 503
    with pytest.raises(httpx.HTTPStatusError):
        w.fetch_observed_weather(date(2026, 12, 1), date(2026, 12, 2))
    assert len(open_meteo.requests) == 3


# ---------------------------------------------------------------------------
# WeatherObservation
# ---------------------------------------------------------------------------

UPSERT = 'INSERT INTO "WeatherObservation"'


def test_upsert_stores_park_dates_as_utc_midnight_in_date_order(fake_db):
    conn = fake_db.connect("x")
    observed = {date(2026, 12, 2): w.Weather(65.4, 47.0, 1.0), date(2026, 12, 1): w.Weather(61.7, 44.0, 0.0)}

    assert w.upsert_weather_observations(conn, observed, NOW) == 2

    [statement] = conn.statements
    assert statement.many and UPSERT in statement.sql and "ON CONFLICT (date) DO UPDATE" in statement.sql
    assert statement.params == [
        (datetime(2026, 12, 1, tzinfo=timezone.utc), 61.7, 44.0, 0.0, w.ARCHIVE_SOURCE, NOW),
        (datetime(2026, 12, 2, tzinfo=timezone.utc), 65.4, 47.0, 1.0, w.ARCHIVE_SOURCE, NOW),
    ]


def test_upsert_of_nothing_runs_no_statement(fake_db):
    conn = fake_db.connect("x")
    assert w.upsert_weather_observations(conn, {}, NOW) == 0
    assert conn.statements == []


def test_fetch_weather_observations_reads_an_inclusive_range(fake_db):
    fake_db.results['FROM "WeatherObservation"'] = [(date(2026, 12, 1), 61.7, 44.0, 0.0)]
    conn = fake_db.connect("x")

    assert w.fetch_weather_observations(conn, date(2026, 11, 1), date(2026, 12, 1)) == {
        date(2026, 12, 1): w.Weather(61.7, 44.0, 0.0),
    }
    [statement] = conn.statements
    assert "BETWEEN %s AND %s" in statement.sql
    assert statement.params == (date(2026, 11, 1), date(2026, 12, 1))


def test_refresh_reads_the_days_before_the_pacific_today(fake_db, open_meteo):
    # 06:00 UTC Dec 6 is still Dec 5 in Anaheim, so the window ends Dec 4.
    open_meteo.days = {date(2026, 12, 4): (60.0, 45.0, 0.0)}
    conn = fake_db.connect("x")

    assert w.refresh_recent_observations(conn, datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)) == 1

    [request] = open_meteo.requests
    assert (request["start_date"], request["end_date"]) == ("2026-11-25", "2026-12-04")


def test_refresh_survives_a_malformed_response(fake_db, monkeypatch, caplog):
    monkeypatch.setattr(w, "fetch_observed_weather", lambda start, end: (_ for _ in ()).throw(ValueError("ragged")))
    conn = fake_db.connect("x")

    assert w.refresh_recent_observations(conn, NOW) == 0
    assert "refresh failed" in caplog.text
    assert conn.statements == []


def test_refresh_does_not_swallow_programming_errors(fake_db, monkeypatch):
    monkeypatch.setattr(w, "fetch_observed_weather", lambda start, end: (_ for _ in ()).throw(KeyError("daily")))
    with pytest.raises(KeyError):
        w.refresh_recent_observations(fake_db.connect("x"), NOW)


# ---------------------------------------------------------------------------
# Backfill CLI
# ---------------------------------------------------------------------------

def test_backfill_writes_every_complete_day_and_commits(fake_db, open_meteo):
    open_meteo.days = {date(2026, 11, 1): (70.0, 50.0, 0.0), date(2026, 11, 3): (71.0, 51.0, 0.2)}

    assert w.main(["--start", "2026-11-01", "--end", "2026-11-03"]) == 0

    [conn] = fake_db.connections
    [upsert] = [st for st in conn.statements if UPSERT in st.sql]
    assert [row[0].date() for row in upsert.params] == [date(2026, 11, 1), date(2026, 11, 3)]
    assert conn.events[-1] == "commit"


def test_backfill_defaults_to_yesterday_in_pacific_time(fake_db, open_meteo, monkeypatch):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 6, 6, 0, tzinfo=timezone.utc)  # Dec 5, 22:00 PST

    monkeypatch.setattr(w, "datetime", Frozen)

    assert w.main(["--start", "2026-12-01"]) == 0
    [request] = open_meteo.requests
    assert request["end_date"] == "2026-12-04"


def test_backfill_rejects_an_end_before_the_start(fake_db):
    with pytest.raises(SystemExit):
        w.main(["--start", "2026-12-05", "--end", "2026-12-01"])
    assert fake_db.connect_attempts == 0


def test_backfill_without_a_database_url_fails(fake_db, open_meteo, monkeypatch):
    monkeypatch.delenv("DATABASE_URL")
    assert w.main(["--start", "2026-12-01", "--end", "2026-12-02"]) == 1
    assert open_meteo.requests == []
