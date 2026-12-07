"""Daily training job: load history, train models, write the 30-day DailyForecast window.

Runs once per day (scheduled 06:17 UTC; GitHub often starts it hours later). This is the only job that writes DailyForecast,
including today's slots — collect.py only collects.
"""

import logging
import sys
from datetime import datetime, timezone

from common import run_logged_job
from pipeline import generate_forecasts
from weather import refresh_recent_observations

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

FORECAST_DAYS = 30


def train(conn) -> int:
    """Top up observed weather, then train and forecast.

    The weather rows are committed first, in their own transaction:
    generate_forecasts must open a fresh REPEATABLE READ snapshot as its first
    statement, and that snapshot should already include the new observations.
    A network failure there is logged and skipped (see
    refresh_recent_observations), never a reason to lose the night's forecasts.
    """
    now = datetime.now(timezone.utc)
    weather_rows = refresh_recent_observations(conn, now)
    conn.commit()
    return weather_rows + generate_forecasts(conn, now, FORECAST_DAYS)


def main() -> int:
    return run_logged_job("train", train)


if __name__ == "__main__":
    sys.exit(main())
