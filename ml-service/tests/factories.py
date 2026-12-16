"""Builders for hourly-wait test data, shared by the unit tests.

HourlyWait rows are what every job reads now (features.fetch_hourly_waits), so
tests describe history as open park hours: (park, ride, park date, hour, mean
wait, open samples).
"""

from datetime import date, datetime, timedelta, timezone
from typing import Callable, Iterable

from common import PARK_TZ
from features import HourlyWait, HourlyWaits

HOURLY_KEY = 'FROM "HourlyWait"'
NAMES_KEY = 'SELECT DISTINCT ON ("parkId", "rideId")'
CONTEXTS_KEY = 'FROM "DateContext"'
OBSERVATIONS_KEY = 'FROM "WeatherObservation"'

DAY_HOURS = range(9, 21)


def pacific(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    """A Pacific wall-clock time as an aware UTC datetime."""
    return datetime(year, month, day, hour, minute, tzinfo=PARK_TZ).astimezone(timezone.utc)


def days_before(day: date, count: int, *, start: int = 1) -> list[date]:
    """The `count` park dates ending `start` days before `day` (most recent first)."""
    return [day - timedelta(days=start + i) for i in range(count)]


def hourly_rows(
    ride_id: int,
    days: Iterable[date],
    hours: Iterable[int] = DAY_HOURS,
    wait: float | Callable[[date, int], float] = 20.0,
    *,
    park_id: int = 16,
    samples: int = 2,
) -> list[tuple]:
    """HourlyWait result rows: (parkId, rideId, parkDate, hour, avgWait, openSampleCount)."""
    hours = list(hours)
    return [
        (park_id, ride_id, day, hour, float(wait(day, hour) if callable(wait) else wait), samples)
        for day in days
        for hour in hours
    ]


def waits_from_rows(rows: Iterable[tuple]) -> HourlyWaits:
    return {(p, r, d, h): HourlyWait(float(avg), int(n)) for p, r, d, h, avg, n in rows}


def hourly_waits(*args, **kwargs) -> HourlyWaits:
    """hourly_rows(...) as HourlyWaits."""
    return waits_from_rows(hourly_rows(*args, **kwargs))


def ride_names(rides: Iterable[int], park_id: int = 16) -> list[tuple]:
    return [(park_id, ride, f"Ride {ride}", "Land") for ride in rides]
