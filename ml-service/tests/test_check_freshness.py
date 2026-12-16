"""Tests for check_freshness.py — the daily stale-forecast monitor."""

from datetime import datetime, timedelta, timezone

import psycopg
import pytest

import check_freshness
from check_freshness import MAX_RAW_AGE, MAX_TRAIN_AGE, MIN_HORIZON, find_problems, guard_alerts, in_check_window

NOON = datetime(2026, 9, 14, 12, 5, tzinfo=timezone.utc)
HEALTHY_TRAIN = NOON - timedelta(hours=6)       # this morning's 06:00 UTC run
HEALTHY_HORIZON = HEALTHY_TRAIN + timedelta(days=29)
HEALTHY_OLDEST_RAW = NOON - timedelta(days=33)  # archive ran 3 days ago


# ---------------------------------------------------------------------------
# in_check_window
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "now, expected",
    [
        (datetime(2026, 9, 14, 11, 59, 59, tzinfo=timezone.utc), False),
        (datetime(2026, 9, 14, 12, 0, tzinfo=timezone.utc), True),
        (datetime(2026, 9, 14, 12, 29, 59, tzinfo=timezone.utc), True),
        (datetime(2026, 9, 14, 12, 30, tzinfo=timezone.utc), False),
        (datetime(2026, 9, 14, 0, 5, tzinfo=timezone.utc), False),
        # Naive means UTC.
        (datetime(2026, 9, 14, 12, 10), True),
        # An aware non-UTC time is compared by its UTC instant: 05:10 PDT is 12:10 UTC.
        (datetime(2026, 9, 14, 12, 10, tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=-7))), True),
    ],
)
def test_in_check_window(now, expected):
    assert in_check_window(now) is expected


# ---------------------------------------------------------------------------
# find_problems
# ---------------------------------------------------------------------------

def test_a_healthy_state_has_no_problems():
    assert find_problems(HEALTHY_TRAIN, HEALTHY_HORIZON, HEALTHY_OLDEST_RAW, NOON) == []


def test_one_missed_nightly_run_is_reported():
    yesterday = HEALTHY_TRAIN - timedelta(days=1, seconds=1)
    problems = find_problems(yesterday, yesterday + timedelta(days=29), HEALTHY_OLDEST_RAW, NOON)

    assert len(problems) == 1
    assert "30 h ago" in problems[0] and "train.yml" in problems[0]


def test_train_age_exactly_at_the_limit_is_not_a_problem():
    assert find_problems(NOON - MAX_TRAIN_AGE, HEALTHY_HORIZON, HEALTHY_OLDEST_RAW, NOON) == []
    assert len(find_problems(NOON - MAX_TRAIN_AGE - timedelta(seconds=1), HEALTHY_HORIZON, HEALTHY_OLDEST_RAW, NOON)) == 1


def test_horizon_exactly_at_the_minimum_is_not_a_problem():
    assert find_problems(HEALTHY_TRAIN, NOON + MIN_HORIZON, HEALTHY_OLDEST_RAW, NOON) == []
    [problem] = find_problems(HEALTHY_TRAIN, NOON + MIN_HORIZON - timedelta(seconds=1), HEALTHY_OLDEST_RAW, NOON)
    assert "days ahead (minimum 27)" in problem


def test_a_train_run_that_succeeds_with_a_short_window_is_reported():
    [problem] = find_problems(HEALTHY_TRAIN, NOON + timedelta(days=3), HEALTHY_OLDEST_RAW, NOON)
    assert "3.0 days ahead" in problem


def test_never_trained_and_empty_forecasts_reports_both():
    problems = find_problems(None, None, None, NOON)
    assert problems == [
        "No successful train run has ever been logged (CollectRun job='train').",
        "DailyForecast is empty.",
    ]


def test_forecasts_already_in_the_past_are_reported():
    [problem] = find_problems(HEALTHY_TRAIN, NOON - timedelta(days=2), HEALTHY_OLDEST_RAW, NOON)
    assert "-2.0 days ahead" in problem


def test_naive_database_timestamps_are_treated_as_utc():
    naive_train = HEALTHY_TRAIN.replace(tzinfo=None)
    naive_horizon = HEALTHY_HORIZON.replace(tzinfo=None)
    assert find_problems(naive_train, naive_horizon, HEALTHY_OLDEST_RAW, NOON) == []


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def _seed(fake_db, last_train, horizon, oldest_raw=None, guard=None, guard_ran_at=None):
    fake_db.results["SELECT max(\"ranAt\")"] = [(last_train, horizon, oldest_raw)]
    if guard is not None:
        fake_db.results["metrics -> 'guard'"] = [(guard_ran_at or HEALTHY_TRAIN.replace(tzinfo=None), guard)]


def test_outside_the_window_it_skips_without_connecting(fake_db, capsys):
    assert check_freshness.main([], now=datetime(2026, 9, 14, 3, 0, tzinfo=timezone.utc)) == 0
    assert fake_db.connect_attempts == 0
    assert "Skipping" in capsys.readouterr().out


def test_force_checks_outside_the_window(fake_db):
    _seed(fake_db, HEALTHY_TRAIN.replace(tzinfo=None), HEALTHY_HORIZON.replace(tzinfo=None))

    assert check_freshness.main(["--force"], now=datetime(2026, 9, 14, 12, 45, tzinfo=timezone.utc)) == 0
    assert fake_db.connect_attempts == 1


def test_fresh_forecasts_exit_zero_with_one_aggregate_read_and_one_guard_read(fake_db, capsys):
    _seed(fake_db, HEALTHY_TRAIN.replace(tzinfo=None), HEALTHY_HORIZON.replace(tzinfo=None))

    assert check_freshness.main([], now=NOON) == 0

    [conn] = fake_db.connections
    assert conn.autocommit is True
    status, guard = conn.statements
    assert status.sql.startswith("""SELECT (SELECT max("ranAt") FROM "CollectRun" WHERE job = 'train' AND success)""")
    assert guard.sql == " ".join(check_freshness.GUARD_SQL.split()) and guard.params is None
    out = capsys.readouterr().out
    assert "Forecasts are fresh" in out and "Runtime guard" not in out  # no run has recorded a guard


def test_stale_forecasts_exit_one_with_a_github_error_annotation(fake_db, capsys):
    _seed(fake_db, None, None)

    assert check_freshness.main([], now=NOON) == 1

    err = capsys.readouterr().err
    assert err.count("::error title=Forecasts are stale::") == 2


def test_a_database_failure_is_loud(fake_db):
    fake_db.connect_failures[0] = psycopg.OperationalError("connection timeout expired")

    with pytest.raises(psycopg.OperationalError):
        check_freshness.main([], now=NOON)


def test_missing_database_url_exits_one(monkeypatch, fake_db):
    monkeypatch.delenv("DATABASE_URL")

    assert check_freshness.main([], now=NOON) == 1
    assert fake_db.connect_attempts == 0


# ---------------------------------------------------------------------------
# Archive backlog
# ---------------------------------------------------------------------------

def test_raw_rows_just_inside_the_archive_grace_period_are_fine():
    assert find_problems(HEALTHY_TRAIN, HEALTHY_HORIZON, NOON - MAX_RAW_AGE, NOON) == []


def test_raw_rows_past_the_archive_grace_period_are_reported():
    oldest = NOON - MAX_RAW_AGE - timedelta(seconds=1)
    [problem] = find_problems(HEALTHY_TRAIN, HEALTHY_HORIZON, oldest, NOON)
    assert "archive.yml" in problem and "limit 38" in problem


def test_the_production_backlog_on_sep_14_2026_would_have_been_reported():
    """Archive last ran Aug 23; the oldest raw row was from Jul 24."""
    [problem] = find_problems(HEALTHY_TRAIN, HEALTHY_HORIZON, datetime(2026, 7, 24, 9, 30), NOON)
    assert "52 days ago" in problem


def test_an_empty_wait_time_table_is_not_an_archive_problem():
    assert find_problems(HEALTHY_TRAIN, HEALTHY_HORIZON, None, NOON) == []


def test_status_query_reads_the_oldest_raw_row():
    assert 'SELECT min("windowedAt") FROM "WaitTimeRecord"' in check_freshness.STATUS_SQL


# ---------------------------------------------------------------------------
# Runtime guard
# ---------------------------------------------------------------------------

RAN_AT = datetime(2026, 9, 14, 13, 2)  # naive UTC, as Prisma stores it


def _guard(ratio=0.92, tripped=False, model_mae=6.4, baseline_mae=6.96, rows=650_000):
    return {"rows": rows, "modelMae": model_mae, "baselineMae": baseline_mae, "ratio": ratio, "limit": 1.05, "tripped": tripped}


def test_a_quiet_guard_is_neither_an_error_nor_a_warning():
    assert guard_alerts(RAN_AT, _guard()) == ([], [])


def test_no_guard_recorded_is_not_an_alert():
    assert guard_alerts(None, None) == ([], [])
    assert guard_alerts(RAN_AT, None) == ([], [])  # a run without CV evidence


def test_a_tripped_guard_is_an_error_naming_the_run_and_its_numbers():
    [error], warnings = guard_alerts(RAN_AT, _guard(ratio=1.12, tripped=True, model_mae=7.8, baseline_mae=6.96))
    assert warnings == []
    assert "2026-09-14 13:02 UTC" in error
    assert "model MAE 7.8 vs baseline MAE 6.96" in error and "ratio 1.120 (limit 1.05)" in error
    assert "650000 latest-fold CV rows" in error and "seasonal-naive baseline" in error


def test_a_tripped_guard_against_a_perfect_baseline_still_reads():
    [error], _ = guard_alerts(RAN_AT, _guard(ratio=None, tripped=True, baseline_mae=0.0))
    assert "ratio n/a (perfect baseline)" in error


@pytest.mark.parametrize("ratio, warned", [(1.0, False), (1.0001, True), (1.049, True), (0.999, False), (None, False)])
def test_a_ratio_above_one_that_has_not_tripped_is_only_a_warning(ratio, warned):
    errors, warnings = guard_alerts(RAN_AT, _guard(ratio=ratio))
    assert errors == []
    assert bool(warnings) is warned
    if warned:
        assert "no better than the seasonal-naive baseline" in warnings[0] and "not tripped yet" in warnings[0]


def test_only_a_true_tripped_flag_counts():
    assert guard_alerts(RAN_AT, {**_guard(), "tripped": "true"}) == ([], [])
    assert guard_alerts(RAN_AT, {**_guard(), "tripped": None}) == ([], [])


def test_a_guard_missing_fields_still_alerts_without_crashing():
    [error], _ = guard_alerts(RAN_AT, {"tripped": True})
    assert "ratio n/a" in error and "limit None" in error


def test_an_aware_run_time_is_reported_in_utc():
    pdt = timezone(timedelta(hours=-7))
    [error], _ = guard_alerts(datetime(2026, 9, 14, 6, 2, tzinfo=pdt), _guard(tripped=True, ratio=1.2))
    assert "2026-09-14 13:02 UTC" in error


def test_a_tripped_guard_fails_the_check_with_its_own_annotation(fake_db, capsys):
    _seed(fake_db, HEALTHY_TRAIN.replace(tzinfo=None), HEALTHY_HORIZON.replace(tzinfo=None),
          guard=_guard(ratio=1.2, tripped=True))

    assert check_freshness.main([], now=NOON) == 1

    captured = capsys.readouterr()
    assert captured.err.count("::error title=Runtime guard tripped::") == 1
    assert "Forecasts are stale" not in captured.err
    assert "Forecasts are fresh" in captured.out and "Runtime guard quiet" not in captured.out


def test_a_warning_guard_passes_the_check_with_a_warning_annotation(fake_db, capsys):
    _seed(fake_db, HEALTHY_TRAIN.replace(tzinfo=None), HEALTHY_HORIZON.replace(tzinfo=None), guard=_guard(ratio=1.03))

    assert check_freshness.main([], now=NOON) == 0

    captured = capsys.readouterr()
    assert captured.err.count("::warning title=Model no better than baseline::") == 1
    assert "::error" not in captured.err
    assert "Runtime guard quiet: ratio 1.030 (limit 1.05)" in captured.out


def test_a_quiet_guard_is_reported_in_the_log(fake_db, capsys):
    _seed(fake_db, HEALTHY_TRAIN.replace(tzinfo=None), HEALTHY_HORIZON.replace(tzinfo=None), guard=_guard())

    assert check_freshness.main([], now=NOON) == 0

    captured = capsys.readouterr()
    assert captured.err == "" and "Runtime guard quiet: ratio 0.920 (limit 1.05)" in captured.out


def test_stale_forecasts_and_a_tripped_guard_are_both_reported(fake_db, capsys):
    _seed(fake_db, None, None, guard=_guard(ratio=1.2, tripped=True))

    assert check_freshness.main([], now=NOON) == 1

    err = capsys.readouterr().err
    assert err.count("::error title=Forecasts are stale::") == 2 and err.count("::error title=Runtime guard tripped::") == 1


def test_the_guard_query_reads_the_newest_run_that_recorded_one():
    sql = " ".join(check_freshness.GUARD_SQL.split())
    assert sql == (
        "SELECT \"trainingCutoff\", metrics -> 'guard' FROM \"ModelRun\" "
        "WHERE metrics ? 'guard' ORDER BY \"trainingCutoff\" DESC LIMIT 1"
    )
