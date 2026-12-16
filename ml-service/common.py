"""Settings and database access shared by every ml-service job.

Each setting has exactly one definition: training silently loses data if two
jobs disagree about, say, RAW_RETENTION_DAYS.
"""

import logging
import os
import sys
import time
import uuid
from collections.abc import Callable
from datetime import datetime, time as clock_time, timezone
from typing import NamedTuple, Optional
from zoneinfo import ZoneInfo

import httpx
import psycopg

logger = logging.getLogger(__name__)

PARK_TZ = ZoneInfo("America/Los_Angeles")

# cron-job.org dispatches train.yml at this Pacific wall-clock time, before the
# parks open, so a run's issue date is the first park day it forecasts and
# every earlier day is complete (features.py reads only days before the issue
# date). train.yml's own schedule is a fallback; tests/test_workflows.py checks
# it lands after this time even when GitHub starts it hours late. The
# backtest's default origins use it.
TRAIN_LOCAL_TIME = clock_time(5, 0)

# WaitTimeRecord.windowedAt and DailyForecast.forecastFor are aligned to this.
WINDOW_MINUTES = 30

# Raw WaitTimeRecord rows older than this are rolled up into HourlyWaitSummary.
RAW_RETENTION_DAYS = 30

# DailyForecast rows for slots older than this are deleted by archive.py. The
# accuracy pages compare the last 30 days of forecasts against raw
# WaitTimeRecord rows, which only exist for RAW_RETENTION_DAYS, so older
# forecasts can never be read; 5 extra days keep the whole window safe while an
# archive run is late. tests/test_common.py pins both relationships.
FORECAST_RETENTION_DAYS = 35

# Summaries are small enough to retain longer than the slot-level source rows,
# but not indefinitely. The model reads the same three-year history window.
HOURLY_RETENTION_DAYS = 3 * 365
SERVING_FORECAST_RETENTION_DAYS = 60
EVALUATION_RETENTION_DAYS = 2 * 365
# ModelRun contains only aggregate metadata, so retain it for the same period
# as the evaluations that reference it. This keeps horizon comparisons useful
# without retaining model binaries or slot-level predictions.
MODEL_RUN_RETENTION_DAYS = EVALUATION_RETENTION_DAYS
COLLECT_RUN_RETENTION_DAYS = 90

# How long raw rows may outlive RAW_RETENTION_DAYS before check_freshness.py
# reports that archive.yml has stopped. Archive runs weekly, so a healthy
# backlog peaks just under 7 days.
ARCHIVE_GRACE_DAYS = 8

# Without a timeout an unreachable database hangs the job until GitHub Actions
# kills it at timeout-minutes, and the failure is never logged to CollectRun.
CONNECT_TIMEOUT_SECONDS = 15

# One dropped pooler connection should not turn a healthy, idempotent job into
# a red workflow. Three attempts stay comfortably inside every job timeout.
JOB_ATTEMPTS = 3
JOB_RETRY_BASE_SECONDS = 1.0

# Connection-string parameters that Prisma understands and libpq rejects with
# "invalid URI query parameter". The same DATABASE_URL secret serves both.
PRISMA_ONLY_URL_PARAMS = frozenset({"pgbouncer", "connection_limit", "pool_timeout", "schema"})

# Values of the JobKind enum on CollectRun.job (prisma/schema.prisma).
JOBS = ("collect", "train", "archive")


def normalize_db_url(url: str) -> str:
    """Strip Prisma-only query parameters so psycopg accepts the URL.

    Works on the raw query string rather than parse/urlencode round-tripping, so
    every parameter that survives keeps its original percent-encoding.
    """
    base, sep, query = url.partition("?")
    if not sep:
        return url
    kept = [
        param for param in query.split("&")
        if param and param.split("=", 1)[0] not in PRISMA_ONLY_URL_PARAMS
    ]
    return f"{base}?{'&'.join(kept)}" if kept else base


def database_url_from_env() -> str | None:
    """DATABASE_URL, else DIRECT_URL, normalized for psycopg. None when neither is set."""
    raw = os.environ.get("DATABASE_URL") or os.environ.get("DIRECT_URL")
    return normalize_db_url(raw) if raw else None


def connect(db_url: str, *, autocommit: bool = False) -> psycopg.Connection:
    """Open a connection that is safe behind Supabase's connection pooler.

    psycopg prepares a statement server-side after `prepare_threshold` runs on a
    connection. Behind a pooler another client may already hold that name on
    the server session (`prepared statement "_pg3_0" already exists`), so
    preparation is disabled, as psycopg's docs advise for pooling middleware.
    """
    return psycopg.connect(
        db_url,
        autocommit=autocommit,
        prepare_threshold=None,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
    )


def as_utc(dt: datetime) -> datetime:
    """Treat a naive datetime as UTC; Prisma DateTime columns come back naive."""
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def forecast_date(slot: datetime) -> datetime:
    """The UTC-midnight key representing a park-local forecast date."""
    return datetime.combine(as_utc(slot).astimezone(PARK_TZ).date(), datetime.min.time(), tzinfo=timezone.utc)


def park_date_key(dt: datetime) -> str:
    return as_utc(dt).astimezone(PARK_TZ).strftime("%Y-%m-%d")


def park_hour(dt: datetime) -> int:
    return as_utc(dt).astimezone(PARK_TZ).hour


class RideDaySummary(NamedTuple):
    """One ride's forecast for one park day, as ForecastEvaluation records it."""
    park_id: int
    ride_id: int
    target_date: datetime                 # forecast_date key: UTC midnight of the park date
    avg_wait: int                         # Python's round of the mean over every predicted slot
    hourly: tuple[Optional[float], ...]   # 24 park hours: mean of that hour's slots, None if none predicted


def ride_day_summaries(slot_values: dict[tuple[int, int, datetime], float]) -> list[RideDaySummary]:
    """(park, ride, slot) -> value, folded into one summary per ride and park day, sorted.

    The model's and the baseline's evaluations both come from here, so they are
    recorded on exactly the same terms.
    """
    days: dict[tuple[int, int, datetime], dict[int, list[float]]] = {}
    for (park_id, ride_id, slot), value in slot_values.items():
        hours = days.setdefault((park_id, ride_id, forecast_date(slot)), {})
        hours.setdefault(park_hour(slot), []).append(float(value))
    summaries = []
    for (park_id, ride_id, day), hours in sorted(days.items()):
        every_slot = [v for values in hours.values() for v in values]
        hourly = tuple(sum(hours[h]) / len(hours[h]) if h in hours else None for h in range(24))
        summaries.append(RideDaySummary(park_id, ride_id, day, int(round(sum(every_slot) / len(every_slot))), hourly))
    return summaries


def require_known_job(job: str) -> None:
    """Reject a job name the CollectRun.job enum doesn't have.

    The database would reject it too, but only after the work's transaction
    had been spent — and run_logged_job would then try to log that failure under
    the same bad name.
    """
    if job not in JOBS:
        raise ValueError(f"unknown job {job!r}; expected one of {JOBS}")


def log_collect_run(
    conn, job: str, rows_upserted: int, success: bool, error_message: str | None = None
) -> None:
    require_known_job(job)
    sql = """
        INSERT INTO "CollectRun" (id, job, "ranAt", "rowsUpserted", success, "errorMessage")
        VALUES (%s, %s, %s, %s, %s, %s)
    """
    with conn.cursor() as cur:
        cur.execute(
            sql,
            (str(uuid.uuid4()), job, datetime.now(timezone.utc), rows_upserted, success, error_message),
        )


def run_logged_job(job: str, work: Callable[[psycopg.Connection], int]) -> int:
    """Run `work` in one transaction, record the outcome in CollectRun as `job`, return an exit code.

    `work` receives an open connection and returns the number of rows it wrote.
    Success is logged in the same transaction as the work, so a run is never
    recorded as successful unless its rows committed. Any exception rolls the
    transaction back and is logged on a fresh autocommit connection with 0 rows,
    because nothing was written. If even that fails, the job still exits 1 —
    GitHub's failure email is then the only signal, which beats a crash that
    hides the original error.
    """
    require_known_job(job)
    db_url = database_url_from_env()
    if not db_url:
        print("ERROR: DATABASE_URL or DIRECT_URL must be set", file=sys.stderr)
        return 1

    last_error: Exception | None = None
    for attempt in range(1, JOB_ATTEMPTS + 1):
        try:
            with connect(db_url) as conn:
                try:
                    rows = work(conn)
                    log_collect_run(conn, job, rows, success=True)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            logger.info("%s run successful: %d rows written", job, rows)
            return 0
        except Exception as exc:
            last_error = exc
            retryable = isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))
            if not retryable or attempt == JOB_ATTEMPTS:
                break
            delay = JOB_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
            logger.warning(
                "%s attempt %d/%d failed with a transient database error: %s; retrying in %.1fs",
                job,
                attempt,
                JOB_ATTEMPTS,
                exc,
                delay,
            )
            time.sleep(delay)

    assert last_error is not None
    logger.error("%s run failed: %s", job, last_error)
    try:
        with connect(db_url, autocommit=True) as conn:
            log_collect_run(conn, job, 0, success=False, error_message=str(last_error))
    except Exception as log_exc:
        logger.error("Failed to log the failure to CollectRun: %s", log_exc)
    return 1


# Outbound HTTP (Queue-Times, Open-Meteo): bounded retries for transient failures.
FETCH_ATTEMPTS = 3
FETCH_RETRY_BASE_SECONDS = 1.0
FETCH_TIMEOUT_SECONDS = 20.0
RETRYABLE_HTTP_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})


def get_json_with_retries(url: str, label: str):
    """GET `url` and return its JSON, retrying transport errors and retryable statuses.

    Other HTTP errors raise at once; the last error raises after FETCH_ATTEMPTS.
    `label` names the service in the retry warnings.
    """
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            res = httpx.get(url, timeout=FETCH_TIMEOUT_SECONDS)
            res.raise_for_status()
            return res.json()
        except httpx.HTTPStatusError as exc:
            retryable = exc.response.status_code in RETRYABLE_HTTP_STATUS_CODES
            error: Exception = exc
        except httpx.TransportError as exc:
            retryable = True
            error = exc

        if not retryable or attempt == FETCH_ATTEMPTS:
            raise error
        delay = FETCH_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
        logger.warning(
            "%s request %s attempt %d/%d failed: %s; retrying in %.1fs",
            label, url, attempt, FETCH_ATTEMPTS, error, delay,
        )
        time.sleep(delay)

    raise AssertionError("unreachable")
