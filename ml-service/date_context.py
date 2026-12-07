"""What the model may know about a park date, and how much of it is known.

A DateContext field is None when the value is unknown, and the feature is then
NaN; no default stands in for it. Holiday and school-break flags are not stored
here: model features derive them from the date itself (calendar_dates.py).

Weather depends on who is asking:
- training rows (days that happened) use observed weather (training_context);
- the nightly job's slots use the forecast or climatology the sync stored in
  DateContext;
- the backtest replays what an issue date could have known (context_as_of):
  observed weather stands in for the forecast up to FORECAST_HORIZON_DAYS
  ahead, and climatology beyond, as the sync does.
"""

from datetime import date
from typing import Iterable, Optional

from schemas import DateContext
from weather import FORECAST_HORIZON_DAYS, Weather, climatology

# Below this share of known tier or weather over the next week of slots, the
# nightly job logs a warning: the date-context sync is probably failing.
SERVING_COVERAGE_WARN_BELOW = 0.9
SERVING_COVERAGE_DAYS = 7


def with_weather(stored: Optional[DateContext], weather: Optional[Weather]) -> DateContext:
    """The stored tier and event (unknown without a row) with this weather, or unknown weather."""
    base = stored or DateContext()
    return base.model_copy(update={
        "temp_high": weather.temp_high if weather else None,
        "temp_low": weather.temp_low if weather else None,
        "precip_mm": weather.precip_mm if weather else None,
    })


def training_context(stored: Optional[DateContext], observed: Optional[Weather]) -> DateContext:
    """A past day: its stored tier and event, and the weather that was observed."""
    return with_weather(stored, observed)


def context_as_of(
    stored: Optional[DateContext],
    observed: Optional[Weather],
    target_day: date,
    issue_day: date,
) -> DateContext:
    """What a run issued on `issue_day` could have known about `target_day`.

    Tier and special event come from the stored row (the latest values: past
    ones were not kept). Weather is the observed day as a stand-in for the
    forecast up to FORECAST_HORIZON_DAYS ahead, and the month's climatology
    beyond, which is what the sync stores for those dates.
    """
    horizon = (target_day - issue_day).days
    if horizon < 0:
        raise ValueError(f"target {target_day} is before issue date {issue_day}")
    weather = observed if horizon <= FORECAST_HORIZON_DAYS else climatology(target_day)
    return with_weather(stored, weather)


def has_weather(context: Optional[DateContext]) -> bool:
    return context is not None and None not in (context.temp_high, context.temp_low, context.precip_mm)


def has_tier(context: Optional[DateContext]) -> bool:
    return context is not None and context.tier is not None


def context_coverage(contexts: Iterable[Optional[DateContext]]) -> dict:
    """Share of contexts with a known tier and with known weather; None shares for none at all."""
    contexts = list(contexts)
    n = len(contexts)
    if n == 0:
        return {"n": 0, "tier": None, "weather": None}
    return {
        "n": n,
        "tier": round(sum(has_tier(c) for c in contexts) / n, 4),
        "weather": round(sum(has_weather(c) for c in contexts) / n, 4),
    }


def coverage_shortfalls(coverage: dict, threshold: float = SERVING_COVERAGE_WARN_BELOW) -> list[str]:
    """The fields whose known share is below `threshold`; every field when there is nothing to cover."""
    if coverage["n"] == 0:
        return ["tier", "weather"]
    return [field for field in ("tier", "weather") if coverage[field] < threshold]
