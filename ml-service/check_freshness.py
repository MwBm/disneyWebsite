"""Fail loudly when forecasts go stale. A monitor, not a job: it writes nothing.

freshness.yml runs this once daily after the scheduled training window. The
time-window guard remains for manual or legacy callers that invoke it without
--force; the workflow always passes --force.

Problems it reports:
- no successful train run for longer than MAX_TRAIN_AGE. cron-job.org
  dispatches train.yml at 05:00 Pacific, with a GitHub schedule as a late
  fallback; the slack allows for that fallback while still reporting a
  missed day.
- a forecast horizon shorter than MIN_HORIZON. Each healthy train run writes
  29 days ahead, so this catches a run that "succeeds" with a short window.
- raw wait times older than RAW_RETENTION_DAYS + ARCHIVE_GRACE_DAYS, meaning
  archive.yml has stopped. Training reads every unarchived raw row, so a
  stalled archive also grows train.py's daily egress until it is noticed.
- the runtime guard tripped on the latest model run (ModelRun.metrics.guard):
  the model lost to the seasonal-naive baseline in CV, so every boosted ride
  is publishing the baseline. A guard ratio above GUARD_WARN_RATIO that has not
  tripped yet is a warning only: the model is no better than the baseline.
"""

import argparse
import sys
from datetime import datetime, time, timedelta, timezone

from common import ARCHIVE_GRACE_DAYS, RAW_RETENTION_DAYS, as_utc, connect, database_url_from_env

MAX_TRAIN_AGE = timedelta(hours=30)
MIN_HORIZON = timedelta(days=27)
CHECK_WINDOW_START_UTC = time(12, 0)
CHECK_WINDOW = timedelta(minutes=30)
MAX_RAW_AGE = timedelta(days=RAW_RETENTION_DAYS + ARCHIVE_GRACE_DAYS)

GUARD_WARN_RATIO = 1.0

STATUS_SQL = """
    SELECT
        (SELECT max("ranAt") FROM "CollectRun" WHERE job = 'train' AND success),
        (SELECT max("forecastFor") FROM "DailyForecast"),
        (SELECT min("windowedAt") FROM "WaitTimeRecord")
"""


# The newest run that recorded a guard (model runs since P6; baseline runs have none).
GUARD_SQL = """
    SELECT "trainingCutoff", metrics -> 'guard'
    FROM "ModelRun"
    WHERE metrics ? 'guard'
    ORDER BY "trainingCutoff" DESC
    LIMIT 1
"""


def in_check_window(now: datetime) -> bool:
    now = as_utc(now)
    start = datetime.combine(now.date(), CHECK_WINDOW_START_UTC, tzinfo=timezone.utc)
    return start <= now < start + CHECK_WINDOW


def fetch_status(conn) -> tuple[datetime | None, datetime | None, datetime | None]:
    """(latest successful train run, furthest forecast slot, oldest raw row) as stored; None when absent.

    One aggregate row, so the check costs a few hundred bytes of egress.
    """
    with conn.cursor() as cur:
        cur.execute(STATUS_SQL)
        return cur.fetchone()


def fetch_latest_guard(conn) -> tuple[datetime | None, dict | None]:
    """(that run's trainingCutoff, its metrics.guard) for the newest run that recorded one; (None, None) if none has."""
    with conn.cursor() as cur:
        cur.execute(GUARD_SQL)
        row = cur.fetchone()
    return (row[0], row[1]) if row else (None, None)


def _ratio_text(guard: dict) -> str:
    ratio = guard.get("ratio")
    return "n/a (perfect baseline)" if ratio is None else f"{ratio:.3f}"


def guard_alerts(ran_at: datetime | None, guard: dict | None) -> tuple[list[str], list[str]]:
    """(errors, warnings) about the latest run's runtime guard. A run without CV evidence (guard None) is neither."""
    if ran_at is None or guard is None:
        return [], []
    ran_at = as_utc(ran_at).astimezone(timezone.utc)  # as_utc leaves an aware time in its own zone
    detail = (
        f"model MAE {guard.get('modelMae')} vs baseline MAE {guard.get('baselineMae')} over "
        f"{guard.get('rows')} latest-fold CV rows, ratio {_ratio_text(guard)} (limit {guard.get('limit')})"
    )
    if guard.get("tripped") is True:
        return [
            f"The runtime guard tripped on the {ran_at:%Y-%m-%d %H:%M} UTC model run: {detail}. "
            "Every boosted ride is publishing the seasonal-naive baseline. Check that run's train.yml log "
            "and recent feature, data or dependency changes."
        ], []
    ratio = guard.get("ratio")
    if ratio is not None and ratio > GUARD_WARN_RATIO:
        return [], [
            f"The {ran_at:%Y-%m-%d %H:%M} UTC model run is no better than the seasonal-naive baseline: {detail}. "
            "The guard has not tripped yet."
        ]
    return [], []


def find_problems(
    last_train: datetime | None,
    horizon: datetime | None,
    oldest_raw: datetime | None,
    now: datetime,
) -> list[str]:
    """Human-readable problems, empty when healthy. Naive datetimes are UTC (Prisma columns)."""
    now = as_utc(now)
    last_train, horizon, oldest_raw = (
        as_utc(dt) if dt is not None else None for dt in (last_train, horizon, oldest_raw)
    )
    problems = []
    if last_train is None:
        problems.append("No successful train run has ever been logged (CollectRun job='train').")
    elif now - last_train > MAX_TRAIN_AGE:
        problems.append(
            f"Last successful train run was {last_train:%Y-%m-%d %H:%M} UTC, "
            f"{(now - last_train) / timedelta(hours=1):.0f} h ago (limit {MAX_TRAIN_AGE / timedelta(hours=1):.0f} h). "
            "Check that train.yml is enabled and its recent runs."
        )
    if horizon is None:
        problems.append("DailyForecast is empty.")
    elif horizon - now < MIN_HORIZON:
        problems.append(
            f"Forecasts end {horizon:%Y-%m-%d %H:%M} UTC, "
            f"{(horizon - now) / timedelta(days=1):.1f} days ahead (minimum {MIN_HORIZON.days})."
        )
    # An empty WaitTimeRecord is not an archive problem: collect's own failures report that.
    if oldest_raw is not None and now - oldest_raw > MAX_RAW_AGE:
        problems.append(
            f"The oldest unarchived wait time is from {oldest_raw:%Y-%m-%d %H:%M} UTC, "
            f"{(now - oldest_raw) / timedelta(days=1):.0f} days ago (limit {MAX_RAW_AGE.days}). "
            "Check that archive.yml is enabled and its recent runs."
        )
    return problems


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fail when forecasts or the archive have gone stale.")
    parser.add_argument("--force", action="store_true", help="check now, outside the daily window")
    args = parser.parse_args(argv)
    now = as_utc(now or datetime.now(timezone.utc))

    if not args.force and not in_check_window(now):
        print(f"Skipping: forecast freshness is checked once a day at {CHECK_WINDOW_START_UTC:%H:%M} UTC.")
        return 0

    db_url = database_url_from_env()
    if not db_url:
        print("ERROR: DATABASE_URL or DIRECT_URL must be set", file=sys.stderr)
        return 1

    # A monitor that cannot reach the database must fail too; an exception
    # here exits 1 with a traceback, which is the loud outcome we want.
    with connect(db_url, autocommit=True) as conn:
        last_train, horizon, oldest_raw = fetch_status(conn)
        guard_ran_at, guard = fetch_latest_guard(conn)

    problems = find_problems(last_train, horizon, oldest_raw, now)
    guard_errors, guard_warnings = guard_alerts(guard_ran_at, guard)
    # ::error:: and ::warning:: surface each message on the GitHub Actions run summary.
    for problem in problems:
        print(f"::error title=Forecasts are stale::{problem}", file=sys.stderr)
    for error in guard_errors:
        print(f"::error title=Runtime guard tripped::{error}", file=sys.stderr)
    for warning in guard_warnings:
        print(f"::warning title=Model no better than baseline::{warning}", file=sys.stderr)
    if not problems:
        print(f"Forecasts are fresh: last train {last_train:%Y-%m-%d %H:%M} UTC, horizon {horizon:%Y-%m-%d} UTC.")
    if guard is not None and not guard_errors:
        print(f"Runtime guard quiet: ratio {_ratio_text(guard)} (limit {guard.get('limit')}).")
    return 1 if problems or guard_errors else 0


if __name__ == "__main__":
    sys.exit(main())
