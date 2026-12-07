"""Seasonal-naive baseline: the yardstick every model change must beat.

For a target (park, ride, date, hour) the baseline is the median open wait at
the same weekday and hour over the BASELINE_WEEKS weeks before the issue date. When a ride has no such history it falls back
to the median at that hour over the last BASELINE_FALLBACK_DAYS days, then to
the ride's mean open wait. It reads only days strictly before the issue date,
which is no more than the nightly model knows.

Inputs come from the HourlyWait view, the same definition of an hourly wait
that forecast evaluation scores against.
"""

from datetime import date, datetime, timedelta
from statistics import median
from typing import NamedTuple

import numpy as np

from common import PARK_TZ, as_utc, forecast_date

BASELINE_VERSION = "seasonal-naive-v1"
BASELINE_FEATURE_VERSION = "hourly-wait-v1"
BASELINE_WEEKS = 4
BASELINE_FALLBACK_DAYS = 14
# Furthest back any rule reads for a 28-day horizon: 4 same-weekday weeks
# beyond the target's own week, plus slack for the ride-mean fallback.
BASELINE_LOOKBACK_DAYS = 35


class HourlyWait(NamedTuple):
    avg_wait: float     # mean of open samples in the park hour
    open_samples: int   # how many open samples that mean covers


# (park_id, ride_id, park date, park hour) -> HourlyWait; closed hours are absent.
HourlyWaits = dict[tuple[int, int, date, int], HourlyWait]

HOURLY_WAITS_SQL = """
    SELECT "parkId", "rideId", "parkDate", hour, "avgWait", "openSampleCount"
    FROM "HourlyWait"
    WHERE "parkDate" >= %s AND "parkDate" < %s
      AND "avgWait" IS NOT NULL
"""


def fetch_hourly_waits(conn, start: date, end: date) -> HourlyWaits:
    """Open hourly waits for park dates in [start, end)."""
    with conn.cursor() as cur:
        cur.execute(HOURLY_WAITS_SQL, (start, end))
        return {
            (park_id, ride_id, park_date, hour): HourlyWait(float(avg), int(n))
            for park_id, ride_id, park_date, hour, avg, n in cur.fetchall()
        }


def issue_date_of(issued_at: datetime) -> date:
    """The park date a forecast issued at `issued_at` belongs to."""
    return as_utc(issued_at).astimezone(PARK_TZ).date()


def seasonal_naive(
    waits: HourlyWaits,
    park_id: int,
    ride_id: int,
    target_date: date,
    hour: int,
    issue_date: date,
) -> float | None:
    """Baseline wait for one park hour, or None when the ride has no usable history."""

    def known(key) -> HourlyWait | None:
        return waits.get(key) if key[2] < issue_date else None

    # Same weekday, within the BASELINE_WEEKS weeks before the issue date: at
    # most BASELINE_WEEKS days, fewer when the horizon or missing data leaves
    # fewer completed ones.
    window_start = issue_date - timedelta(days=7 * BASELINE_WEEKS)
    same_weekday: list[float] = []
    day = target_date - timedelta(days=7)
    while day >= window_start:
        hit = known((park_id, ride_id, day, hour))
        if hit is not None:
            same_weekday.append(hit.avg_wait)
        day -= timedelta(days=7)
    if same_weekday:
        return float(median(same_weekday))

    same_hour = [
        hit.avg_wait
        for days_back in range(1, BASELINE_FALLBACK_DAYS + 1)
        if (hit := known((park_id, ride_id, issue_date - timedelta(days=days_back), hour))) is not None
    ]
    if same_hour:
        return float(median(same_hour))

    ride_waits = [
        wait.avg_wait
        for (p, r, day, _), wait in waits.items()
        if p == park_id and r == ride_id and day < issue_date
    ]
    return float(np.mean(ride_waits)) if ride_waits else None


def baseline_slot_predictions(
    waits: HourlyWaits,
    ride_keys: list[tuple[int, int]],
    slots: list[datetime],
    issue_date: date,
) -> dict[tuple[int, int, datetime], float]:
    """Baseline wait per (park, ride, slot); slots with no baseline are omitted."""
    predictions: dict[tuple[int, int, datetime], float] = {}
    cache: dict[tuple[int, int, date, int], float | None] = {}
    for slot in slots:
        local = as_utc(slot).astimezone(PARK_TZ)
        for park_id, ride_id in ride_keys:
            key = (park_id, ride_id, local.date(), local.hour)
            if key not in cache:
                cache[key] = seasonal_naive(waits, park_id, ride_id, local.date(), local.hour, issue_date)
            if cache[key] is not None:
                predictions[(park_id, ride_id, slot)] = cache[key]
    return predictions


def baseline_ride_day_rows(
    waits: HourlyWaits,
    ride_keys: list[tuple[int, int]],
    slots: list[datetime],
    issue_date: date,
) -> list[tuple]:
    """One (id, park, ride, target date, avg wait) row per ride and park day.

    The daily figure is the mean over that day's slots, rounded as
    build_serving_projection_rows rounds the model's, so issue_evaluations can
    record both on the same terms.
    """
    by_day: dict[tuple[int, int, datetime], list[float]] = {}
    for (park_id, ride_id, slot), value in baseline_slot_predictions(waits, ride_keys, slots, issue_date).items():
        by_day.setdefault((park_id, ride_id, forecast_date(slot)), []).append(value)
    return [
        (None, park_id, ride_id, day, int(round(float(np.mean(values)))))
        for (park_id, ride_id, day), values in sorted(by_day.items())
    ]
