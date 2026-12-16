"""Seasonal-naive baseline: the yardstick every model change must beat.

For a target (park, ride, date, hour) the baseline is the median open wait at
the same weekday and hour over the BASELINE_WEEKS weeks before the issue date.
When a ride has no such history it falls back to the median at that hour over
the last BASELINE_FALLBACK_DAYS days, then to the ride's mean open wait over
the last BASELINE_LOOKBACK_DAYS days. It reads only days strictly before the
issue date, which is no more than the nightly model knows.

The rule itself is features.seasonal_naive_values, shared with the model's
seasonal_naive feature so the two can never drift apart. Inputs come from the
HourlyWait view, the same definition of an hourly wait that forecast
evaluation scores against.
"""

from datetime import date, datetime, timedelta

import numpy as np

from common import PARK_TZ, RideDaySummary, as_utc, ride_day_summaries
from features import (
    BASELINE_FALLBACK_DAYS,
    BASELINE_LOOKBACK_DAYS,
    BASELINE_WEEKS,
    HourlyWait,
    HourlyWaits,
    WaitGrid,
    fetch_hourly_waits,
    issue_rows,
    seasonal_naive_values,
)

__all__ = [
    "BASELINE_FALLBACK_DAYS", "BASELINE_FEATURE_VERSION", "BASELINE_LOOKBACK_DAYS", "BASELINE_VERSION",
    "BASELINE_WEEKS", "HourlyWait", "HourlyWaits", "baseline_ride_day_rows", "baseline_slot_predictions",
    "fetch_hourly_waits", "issue_date_of", "seasonal_naive",
]

BASELINE_VERSION = "seasonal-naive-v1"
BASELINE_FEATURE_VERSION = "hourly-wait-v1"


def issue_date_of(issued_at: datetime) -> date:
    """The park date a forecast issued at `issued_at` belongs to."""
    return as_utc(issued_at).astimezone(PARK_TZ).date()


def _baseline_grid(waits: HourlyWaits, ride_keys, issue_date: date) -> WaitGrid:
    """Only the days the rule may read: the BASELINE_LOOKBACK_DAYS before the issue date."""
    return WaitGrid.from_waits(
        waits, ride_keys,
        first_day=issue_date - timedelta(days=BASELINE_LOOKBACK_DAYS),
        last_day=issue_date - timedelta(days=1),
    )


def seasonal_naive(
    waits: HourlyWaits,
    park_id: int,
    ride_id: int,
    target_date: date,
    hour: int,
    issue_date: date,
) -> float | None:
    """Baseline wait for one park hour, or None when the ride has no usable history."""
    grid = _baseline_grid(waits, [(park_id, ride_id)], issue_date)
    rows = issue_rows([0], [grid.offset(target_date)], [hour], [grid.offset(issue_date)])
    value = float(seasonal_naive_values(grid, rows)[0])
    return None if np.isnan(value) else value


def baseline_slot_predictions(
    waits: HourlyWaits,
    ride_keys: list[tuple[int, int]],
    slots: list[datetime],
    issue_date: date,
) -> dict[tuple[int, int, datetime], float]:
    """Baseline wait per (park, ride, slot); slots with no baseline are omitted.

    Both half-hour slots of an hour get that hour's value.
    """
    if not ride_keys or not slots:
        return {}
    grid = _baseline_grid(waits, ride_keys, issue_date)
    local = [as_utc(slot).astimezone(PARK_TZ) for slot in slots]
    hours = sorted({(t.date(), t.hour) for t in local})
    keys = [key for key in ride_keys if key in grid.ride_index]
    ride_idx = [grid.ride_index[key] for key in keys for _ in hours]
    rows = issue_rows(
        ride_idx,
        [grid.offset(day) for _ in keys for day, _ in hours],
        [hour for _ in keys for _, hour in hours],
        [grid.offset(issue_date)] * len(ride_idx),
    )
    values = seasonal_naive_values(grid, rows)
    by_hour = {
        (key, day_hour): float(value)
        for (key, day_hour), value in zip(((k, dh) for k in keys for dh in hours), values)
        if not np.isnan(value)
    }
    predictions: dict[tuple[int, int, datetime], float] = {}
    for slot, t in zip(slots, local):
        for key in keys:
            value = by_hour.get((key, (t.date(), t.hour)))
            if value is not None:
                predictions[(key[0], key[1], slot)] = value
    return predictions


def baseline_ride_day_rows(
    waits: HourlyWaits,
    ride_keys: list[tuple[int, int]],
    slots: list[datetime],
    issue_date: date,
) -> list[RideDaySummary]:
    """One summary per ride and park day, on the same terms as the model's (ride_day_summaries)."""
    return ride_day_summaries(baseline_slot_predictions(waits, ride_keys, slots, issue_date))
