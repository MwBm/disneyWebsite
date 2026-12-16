"""Daily training job: load history, train models, write the 30-day DailyForecast window.

Runs before the parks open: cron-job.org dispatches train.yml at
common.TRAIN_LOCAL_TIME (05:00 Pacific), and train.yml's own schedule is a
fallback, because GitHub starts scheduled runs hours late. Both pass
--once-per-day, which exits without training when the current model has
already issued today's forecasts, so the fallback is a no-op on a normal day.
This is the only job that writes DailyForecast, including today's slots;
collect.py only collects.
"""

import argparse
import logging
import sys
from datetime import datetime, timezone

import psycopg

from baseline import issue_date_of
from common import connect, database_url_from_env, run_logged_job
from pipeline import MODEL_VERSION, generate_forecasts
from weather import refresh_recent_observations

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger(__name__)

FORECAST_DAYS = 30

# ModelRun is written in the same transaction as the forecasts, so a row means
# a run of this model committed forecasts issued on that Pacific date.
ISSUED_ON_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM "ModelRun"
        WHERE version = %s
          AND ("trainingCutoff" AT TIME ZONE 'UTC' AT TIME ZONE 'America/Los_Angeles')::date = %s
    )
"""


def train(conn, now: datetime) -> int:
    """Top up observed weather, then train and forecast.

    The weather rows are committed first, in their own transaction:
    generate_forecasts must open a fresh REPEATABLE READ snapshot as its first
    statement, and that snapshot should already include the new observations.
    A network failure there is logged and skipped (see
    refresh_recent_observations), never a reason to lose the day's forecasts.
    """
    weather_rows = refresh_recent_observations(conn, now)
    conn.commit()
    return weather_rows + generate_forecasts(conn, now, FORECAST_DAYS)


def issued_on_issue_date(conn, now: datetime) -> bool:
    """Whether a run of MODEL_VERSION already issued forecasts on now's Pacific date."""
    with conn.cursor() as cur:
        cur.execute(ISSUED_ON_SQL, (MODEL_VERSION, issue_date_of(now)))
        row = cur.fetchone()
    return bool(row and row[0])


def already_issued_today(now: datetime) -> bool:
    """The --once-per-day check, on its own read-only connection.

    Fails open: if the check cannot run, train anyway. A second run costs
    runner minutes and a second set of evaluation rows; a skipped one leaves
    the site on yesterday's forecasts. With no database URL it returns False
    and run_logged_job reports the missing URL.
    """
    db_url = database_url_from_env()
    if not db_url:
        return False
    try:
        with connect(db_url, autocommit=True) as conn:
            return issued_on_issue_date(conn, now)
    except psycopg.Error as exc:
        logger.warning("Could not check for an earlier run today (%s); training anyway", exc)
        return False


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Train the models and write the 30-day forecast window.")
    parser.add_argument(
        "--once-per-day", action="store_true",
        help="exit without training if the current model already issued forecasts today (Pacific)",
    )
    return parser.parse_args(argv)


def main(argv: tuple[str, ...] | list[str] = ()) -> int:
    """Run the job; `argv` is the command-line arguments (none by default, never pytest's)."""
    args = _parse_args(list(argv))
    now = datetime.now(timezone.utc)
    if args.once_per_day and already_issued_today(now):
        logger.info(
            "%s already issued forecasts on %s (Pacific); skipping. Dispatch train.yml with force to rerun.",
            MODEL_VERSION, issue_date_of(now),
        )
        return 0
    return run_logged_job("train", lambda conn: train(conn, now))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
