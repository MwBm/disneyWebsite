"""Observed Anaheim weather for training, and climatology for far-off dates.

Training rows describe days that already happened, so they get the weather
that was observed (Open-Meteo's archive), stored in WeatherObservation. Serving
keeps reading the forecast or climatology that the date-context sync writes to
DateContext. Constants come from src/lib/weather-config.json, which the
website's weather.ts reads too.

One-off backfill (the train job keeps the last RECENT_DAYS current):

    python weather.py --start 2024-07-01
"""

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode

import httpx

from common import PARK_TZ, connect, database_url_from_env, get_json_with_retries

logger = logging.getLogger(__name__)

WEATHER_CONFIG_PATH = Path(__file__).resolve().parent / "../src/lib/weather-config.json"
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
ARCHIVE_SOURCE = "open-meteo-archive"
# The archive trails real time by a few days; refetching this many days each
# night fills them in once they are published, and corrects early values.
RECENT_DAYS = 10


class WeatherConfig(NamedTuple):
    latitude: float
    longitude: float
    forecast_horizon_days: int
    rainy_precip_mm: float
    monthly_normals: dict[int, "Weather"]


class Weather(NamedTuple):
    temp_high: float  # °F
    temp_low: float   # °F
    precip_mm: float


def load_weather_config(path: Path = WEATHER_CONFIG_PATH) -> WeatherConfig:
    with open(path) as f:
        raw = json.load(f)
    normals = {
        int(month): Weather(float(n["tempHigh"]), float(n["tempLow"]), float(n["precipMm"]))
        for month, n in raw["monthlyNormals"].items()
    }
    if sorted(normals) != list(range(1, 13)):
        raise ValueError(f"weather-config.json must have normals for months 1–12, got {sorted(normals)}")
    return WeatherConfig(
        latitude=float(raw["latitude"]),
        longitude=float(raw["longitude"]),
        forecast_horizon_days=int(raw["forecastHorizonDays"]),
        rainy_precip_mm=float(raw["rainyPrecipMm"]),
        monthly_normals=normals,
    )


CONFIG = load_weather_config()
FORECAST_HORIZON_DAYS = CONFIG.forecast_horizon_days
RAINY_PRECIP_MM = CONFIG.rainy_precip_mm


def climatology(day: date) -> Weather:
    """The month's 30-year normal, what the sync writes beyond the forecast horizon."""
    return CONFIG.monthly_normals[day.month]


# ---------------------------------------------------------------------------
# Open-Meteo archive
# ---------------------------------------------------------------------------

def archive_url(start: date, end: date) -> str:
    query = urlencode({
        "latitude": CONFIG.latitude,
        "longitude": CONFIG.longitude,
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
        "temperature_unit": "fahrenheit",
        "precipitation_unit": "mm",
        "timezone": "America/Los_Angeles",
    })
    return f"{ARCHIVE_URL}?{query}"


def parse_archive(body: dict) -> dict[date, Weather]:
    """Days with all three values; a day the archive has not filled yet (nulls) is left out."""
    daily = body.get("daily") or {}
    days = daily.get("time") or []
    columns = [daily.get(k) or [] for k in ("temperature_2m_max", "temperature_2m_min", "precipitation_sum")]
    if any(len(column) != len(days) for column in columns):
        raise ValueError("Open-Meteo archive returned columns of different lengths")
    observed = {}
    for day, high, low, precip in zip(days, *columns):
        if high is None or low is None or precip is None:
            continue
        observed[date.fromisoformat(day)] = Weather(float(high), float(low), float(precip))
    return observed


def year_chunks(start: date, end: date) -> list[tuple[date, date]]:
    """[start, end] split at calendar-year boundaries, so each request stays small."""
    if end < start:
        return []
    chunks = []
    cursor = start
    while cursor <= end:
        chunk_end = min(date(cursor.year, 12, 31), end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def fetch_observed_weather(start: date, end: date) -> dict[date, Weather]:
    observed: dict[date, Weather] = {}
    for chunk_start, chunk_end in year_chunks(start, end):
        observed.update(parse_archive(get_json_with_retries(archive_url(chunk_start, chunk_end), "open-meteo archive")))
    return observed


# ---------------------------------------------------------------------------
# WeatherObservation
# ---------------------------------------------------------------------------

UPSERT_OBSERVATION_SQL = """
    INSERT INTO "WeatherObservation" (date, "tempHigh", "tempLow", "precipMm", source, "fetchedAt")
    VALUES (%s, %s, %s, %s, %s, %s)
    ON CONFLICT (date) DO UPDATE SET
        "tempHigh" = EXCLUDED."tempHigh",
        "tempLow" = EXCLUDED."tempLow",
        "precipMm" = EXCLUDED."precipMm",
        source = EXCLUDED.source,
        "fetchedAt" = EXCLUDED."fetchedAt"
"""

OBSERVATIONS_SQL = """
    SELECT date::date, "tempHigh", "tempLow", "precipMm"
    FROM "WeatherObservation"
    WHERE date::date BETWEEN %s AND %s
"""


def _storage_key(day: date) -> datetime:
    """Midnight UTC of the park date, like every other date column."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def upsert_weather_observations(conn, observed: dict[date, Weather], fetched_at: datetime) -> int:
    rows = [
        (_storage_key(day), w.temp_high, w.temp_low, w.precip_mm, ARCHIVE_SOURCE, fetched_at)
        for day, w in sorted(observed.items())
    ]
    if rows:
        with conn.cursor() as cur:
            cur.executemany(UPSERT_OBSERVATION_SQL, rows)
    return len(rows)


def fetch_weather_observations(conn, start: date, end: date) -> dict[date, Weather]:
    """Stored observations for park dates start..end inclusive."""
    with conn.cursor() as cur:
        cur.execute(OBSERVATIONS_SQL, (start, end))
        return {day: Weather(float(h), float(lo), float(p)) for day, h, lo, p in cur.fetchall()}


def refresh_recent_observations(conn, now: datetime) -> int:
    """Refetch the RECENT_DAYS park dates before today (Pacific); never raises on a network failure.

    The train job calls this before training. A failed fetch only leaves recent
    training rows without weather (NaN), which ModelRun.metrics' context
    coverage reports, so it should not cost a night's forecasts.
    """
    today = now.astimezone(PARK_TZ).date()
    try:
        observed = fetch_observed_weather(today - timedelta(days=RECENT_DAYS), today - timedelta(days=1))
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Open-Meteo archive refresh failed; recent days keep their stored weather: %s", exc)
        return 0
    written = upsert_weather_observations(conn, observed, now)
    logger.info("Refreshed %d observed weather days", written)
    return written


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Backfill WeatherObservation from the Open-Meteo archive.")
    parser.add_argument("--start", type=date.fromisoformat, required=True, help="first park date")
    parser.add_argument("--end", type=date.fromisoformat, help="last park date (default: yesterday, Pacific)")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    end = args.end or now.astimezone(PARK_TZ).date() - timedelta(days=1)
    if end < args.start:
        parser.error(f"--end {end} is before --start {args.start}")
    db_url = database_url_from_env()
    if not db_url:
        print("DATABASE_URL (or DIRECT_URL) is not set", file=sys.stderr)
        return 1
    observed = fetch_observed_weather(args.start, end)
    with connect(db_url) as conn:
        written = upsert_weather_observations(conn, observed, now)
        conn.commit()
    missing = (end - args.start).days + 1 - written
    logger.info("Stored %d observed days from %s to %s; %d days had no complete observation", written, args.start, end, missing)
    return 0


if __name__ == "__main__":
    sys.exit(main())
