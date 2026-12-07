"""Tests for train.py — the daily job that owns every DailyForecast row."""

from datetime import date, datetime, timezone

import pytest

import train
from common import PARK_TZ
from pipeline import build_forecast_slots


def test_train_main_exits_nonzero_without_db_url(monkeypatch, fake_db):
    monkeypatch.delenv("DATABASE_URL")

    assert train.main() == 1
    assert fake_db.connect_attempts == 0


def test_forecast_slots_cover_30_days():
    """build_forecast_slots with days=30 must span 30 Pacific calendar days."""
    now = datetime(2026, 6, 1, 18, 0, tzinfo=timezone.utc)
    slots = build_forecast_slots(now, days=30)

    park_dates = {s.astimezone(PARK_TZ).strftime("%Y-%m-%d") for s in slots}
    assert len(park_dates) == 30


def test_scheduled_run_time_still_produces_29_full_days():
    """At the scheduled 06:17 UTC (23:17 PDT) 'today' has only two slots left.

    GitHub usually starts the run hours later, the next Pacific morning, and it
    then writes most of that day; either way collect.py never writes forecasts.
    """
    now = datetime(2026, 9, 14, 6, 0, tzinfo=timezone.utc)
    slots = build_forecast_slots(now, days=train.FORECAST_DAYS)

    today = [s for s in slots if s.astimezone(PARK_TZ).date().isoformat() == "2026-09-13"]
    assert [s.astimezone(PARK_TZ).strftime("%H:%M") for s in today] == ["23:00", "23:30"]
    assert len(slots) == 2 + 29 * 32


def test_main_logs_the_rows_generate_forecasts_wrote(monkeypatch, fake_db, open_meteo):
    calls = []

    def fake_generate(conn, now, days):
        calls.append((now, days))
        return 75_120

    monkeypatch.setattr(train, "generate_forecasts", fake_generate)

    assert train.main() == 0

    [(now, days)] = calls
    assert days == 30
    assert now.tzinfo is not None
    [conn] = fake_db.connections
    assert conn.events[-1] == "commit"
    [run] = fake_db.collect_runs()
    assert run["job"] == "train"
    rows, success, error = run["rows"], run["success"], run["error"]
    assert (rows, success, error) == (75_120, True, None)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("No ride models trained from 0 history records; refusing to report success"),
        ValueError("slots, contexts and lag_features_list must be the same length; got 3, 2, 3"),
    ],
)
def test_main_rolls_back_and_logs_when_forecasting_fails(monkeypatch, fake_db, open_meteo, error):
    def fake_generate(conn, now, days):
        raise error

    monkeypatch.setattr(train, "generate_forecasts", fake_generate)

    assert train.main() == 1

    work_conn, log_conn = fake_db.connections
    # The weather top-up commits on its own first (nothing to write here), then
    # the forecast transaction rolls back.
    assert work_conn.events == ["commit", "rollback"]
    assert log_conn.autocommit is True
    [run] = fake_db.collect_runs()
    assert run["job"] == "train"
    rows, success, message = run["rows"], run["success"], run["error"]
    assert (rows, success, message) == (0, False, str(error))


# ---------------------------------------------------------------------------
# Observed-weather top-up
# ---------------------------------------------------------------------------

WEATHER_UPSERT = 'INSERT INTO "WeatherObservation"'


def _stub_generate(monkeypatch, rows=100):
    seen = {}

    def fake_generate(conn, now, days):
        seen["events_before"] = list(conn.events)
        seen["now"] = now
        return rows

    monkeypatch.setattr(train, "generate_forecasts", fake_generate)
    return seen


def test_weather_is_refreshed_and_committed_before_training(monkeypatch, fake_db, open_meteo):
    open_meteo.days = {date(2026, 12, 5): (65.0, 48.0, 0.0), date(2026, 12, 4): (62.0, 47.0, 3.0)}
    monkeypatch.setattr(train, "datetime", _FrozenDatetime)
    seen = _stub_generate(monkeypatch)

    assert train.main() == 0

    [conn, *_] = fake_db.connections
    [upsert] = [st for st in conn.statements if WEATHER_UPSERT in st.sql]
    assert [row[0].date() for row in upsert.params] == [date(2026, 12, 4), date(2026, 12, 5)]
    # The observations are committed before generate_forecasts opens its snapshot.
    assert seen["events_before"][-1] == "commit"
    assert seen["now"] == FROZEN_NOW
    [run] = fake_db.collect_runs()
    assert run["rows"] == 100 + 2


def test_weather_refresh_covers_the_ten_park_days_before_today(monkeypatch, fake_db, open_meteo):
    monkeypatch.setattr(train, "datetime", _FrozenDatetime)
    _stub_generate(monkeypatch)

    train.main()

    # 14:36 UTC on Dec 6 is 06:36 PST on Dec 6: today is Dec 6, so Nov 26 – Dec 5.
    [request] = open_meteo.requests
    assert (request["start_date"], request["end_date"]) == ("2026-11-26", "2026-12-05")


@pytest.mark.parametrize("status", [400, 503])
def test_a_weather_outage_never_costs_the_forecasts(monkeypatch, fake_db, open_meteo, status, caplog):
    open_meteo.status = status
    seen = _stub_generate(monkeypatch, rows=7)

    assert train.main() == 0

    assert "events_before" in seen
    assert "Open-Meteo archive refresh failed" in caplog.text
    [run] = fake_db.collect_runs()
    assert (run["rows"], run["success"]) == (7, True)
    assert not [st for st in fake_db.statements if WEATHER_UPSERT in st.sql]


FROZEN_NOW = datetime(2026, 12, 6, 14, 36, tzinfo=timezone.utc)


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FROZEN_NOW.astimezone(tz) if tz else FROZEN_NOW.replace(tzinfo=None)
