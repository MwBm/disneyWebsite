"""Tests for train.py — the daily job that owns every DailyForecast row."""

from datetime import date, datetime, timezone

import psycopg
import pytest

import train
from common import PARK_TZ
from pipeline import MODEL_VERSION, build_forecast_slots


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


def test_the_pre_open_run_writes_thirty_whole_days():
    """cron-job.org dispatches at 05:00 Pacific: today is entirely ahead."""
    for now in (datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc), datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc)):
        slots = build_forecast_slots(now, days=train.FORECAST_DAYS)
        assert slots[0].astimezone(PARK_TZ).date() == now.astimezone(PARK_TZ).date()
        assert slots[0].astimezone(PARK_TZ).strftime("%H:%M") == "08:00"
        assert len(slots) == 30 * 32


def test_a_late_evening_run_still_produces_29_full_days():
    """A fallback run GitHub starts at 23:00 PDT has only two slots left today.

    collect.py never writes forecasts, so the rest of the window must still be whole.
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


# ---------------------------------------------------------------------------
# --once-per-day: the fallback schedule is a no-op once today's forecasts exist
# ---------------------------------------------------------------------------

ISSUED_CHECK = 'FROM "ModelRun"'


def test_once_per_day_skips_when_todays_forecasts_were_already_issued(monkeypatch, fake_db, open_meteo):
    monkeypatch.setattr(train, "datetime", _FrozenDatetime)
    seen = _stub_generate(monkeypatch)
    fake_db.results[ISSUED_CHECK] = [(True,)]

    assert train.main(["--once-per-day"]) == 0

    assert seen == {}
    assert fake_db.collect_runs() == []
    [check_conn] = fake_db.connections
    assert check_conn.autocommit is True
    [check] = check_conn.statements
    assert ISSUED_CHECK in check.sql
    # 14:36 UTC on Dec 6 is 06:36 PST: the issue date is Dec 6.
    assert check.params == (MODEL_VERSION, date(2026, 12, 6))
    assert not any(WEATHER_UPSERT in s.sql for s in fake_db.statements)


def test_once_per_day_trains_when_nothing_was_issued_today(monkeypatch, fake_db, open_meteo):
    monkeypatch.setattr(train, "datetime", _FrozenDatetime)
    seen = _stub_generate(monkeypatch)
    fake_db.results[ISSUED_CHECK] = [(False,)]

    assert train.main(["--once-per-day"]) == 0

    # The run trains with the same instant the check used.
    assert seen["now"] == FROZEN_NOW
    check_conn, work_conn = fake_db.connections
    assert [s.params for s in check_conn.statements] == [(MODEL_VERSION, date(2026, 12, 6))]
    [run] = fake_db.collect_runs()
    assert (run["job"], run["success"]) == ("train", True)


def test_the_check_uses_the_pacific_date_not_the_utc_date(monkeypatch, fake_db, open_meteo):
    late_evening = datetime(2026, 12, 7, 7, 30, tzinfo=timezone.utc)  # 23:30 PST on Dec 6

    class _LateEvening(datetime):
        @classmethod
        def now(cls, tz=None):
            return late_evening.astimezone(tz) if tz else late_evening.replace(tzinfo=None)

    monkeypatch.setattr(train, "datetime", _LateEvening)
    _stub_generate(monkeypatch)
    fake_db.results[ISSUED_CHECK] = [(True,)]

    assert train.main(["--once-per-day"]) == 0

    [check] = fake_db.connections[0].statements
    assert check.params == (MODEL_VERSION, date(2026, 12, 6))


def test_without_once_per_day_it_never_checks(monkeypatch, fake_db, open_meteo):
    seen = _stub_generate(monkeypatch)
    fake_db.results[ISSUED_CHECK] = [(True,)]

    assert train.main() == 0

    assert "now" in seen
    assert not any(ISSUED_CHECK in s.sql for s in fake_db.statements)


def test_an_empty_check_result_counts_as_not_issued(monkeypatch, fake_db, open_meteo):
    seen = _stub_generate(monkeypatch)

    assert train.main(["--once-per-day"]) == 0

    assert "now" in seen


@pytest.mark.parametrize("error", [psycopg.OperationalError("pooler down"), psycopg.errors.UndefinedTable("no ModelRun")])
def test_a_failed_check_trains_anyway(monkeypatch, fake_db, open_meteo, error, caplog):
    seen = _stub_generate(monkeypatch)
    fake_db.fail_on[ISSUED_CHECK] = error

    with caplog.at_level("WARNING"):
        assert train.main(["--once-per-day"]) == 0

    assert "now" in seen
    assert "training anyway" in caplog.text
    [run] = fake_db.collect_runs()
    assert run["success"] is True


def test_a_check_that_cannot_connect_trains_anyway(monkeypatch, fake_db, open_meteo):
    seen = _stub_generate(monkeypatch)
    fake_db.connect_failures[0] = psycopg.OperationalError("connection refused")

    assert train.main(["--once-per-day"]) == 0

    assert "now" in seen


def test_a_bug_in_the_check_is_not_swallowed(monkeypatch, fake_db, open_meteo):
    _stub_generate(monkeypatch)
    fake_db.fail_on[ISSUED_CHECK] = TypeError("bad parameter")

    with pytest.raises(TypeError):
        train.main(["--once-per-day"])


def test_once_per_day_without_a_database_url_fails_without_connecting(monkeypatch, fake_db):
    monkeypatch.delenv("DATABASE_URL")

    assert train.main(["--once-per-day"]) == 1
    assert fake_db.connect_attempts == 0


def test_unknown_arguments_are_rejected():
    with pytest.raises(SystemExit):
        train.main(["--once-a-day"])
