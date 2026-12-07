"""date_context: which weather a context gets, and how much context is known."""

from datetime import date, timedelta

import pytest

from date_context import (
    SERVING_COVERAGE_WARN_BELOW,
    context_as_of,
    context_coverage,
    coverage_shortfalls,
    has_tier,
    has_weather,
    training_context,
    with_weather,
)
from schemas import DateContext
from weather import FORECAST_HORIZON_DAYS, Weather, climatology

ISSUE = date(2026, 12, 6)
STORED = DateContext(tier=4, has_special_event=True, temp_high=99.0, temp_low=98.0, precip_mm=50.0)  # a forecast
OBSERVED = Weather(65.0, 47.0, 1.5)


def _weather(context):
    return context.temp_high, context.temp_low, context.precip_mm


def test_with_weather_keeps_the_stored_tier_and_event():
    context = with_weather(STORED, OBSERVED)
    assert (context.tier, context.has_special_event) == (4, True)
    assert _weather(context) == (65.0, 47.0, 1.5)


def test_with_no_weather_the_stored_forecast_is_not_kept():
    assert _weather(with_weather(STORED, None)) == (None, None, None)


def test_without_a_stored_row_tier_and_event_are_unknown():
    context = with_weather(None, OBSERVED)
    assert (context.tier, context.has_special_event) == (None, None)


def test_with_weather_does_not_mutate_the_stored_context():
    with_weather(STORED, OBSERVED)
    assert STORED.temp_high == 99.0


def test_training_uses_the_observed_day():
    assert _weather(training_context(STORED, OBSERVED)) == (65.0, 47.0, 1.5)
    assert training_context(None, None) == DateContext()


@pytest.mark.parametrize("horizon", [0, 1, FORECAST_HORIZON_DAYS])
def test_as_of_within_the_forecast_horizon_uses_the_observed_day(horizon):
    context = context_as_of(STORED, OBSERVED, ISSUE + timedelta(days=horizon), ISSUE)
    assert _weather(context) == (65.0, 47.0, 1.5)


def test_as_of_within_the_horizon_without_an_observation_is_unknown():
    assert _weather(context_as_of(STORED, None, ISSUE + timedelta(days=3), ISSUE)) == (None, None, None)


@pytest.mark.parametrize("horizon", [FORECAST_HORIZON_DAYS + 1, 28])
def test_as_of_beyond_the_forecast_horizon_uses_climatology_even_when_observed(horizon):
    target = ISSUE + timedelta(days=horizon)
    context = context_as_of(STORED, OBSERVED, target, ISSUE)

    assert _weather(context) == tuple(climatology(target))
    assert context.tier == 4


def test_as_of_climatology_follows_the_target_month():
    # Dec 6 + 26 days is Jan 1: January's normal, not December's.
    target = ISSUE + timedelta(days=26)
    assert target.month == 1
    assert context_as_of(None, None, target, ISSUE).temp_high == climatology(date(2027, 1, 15)).temp_high


def test_as_of_rejects_a_target_before_the_issue_date():
    with pytest.raises(ValueError, match="before issue date"):
        context_as_of(STORED, OBSERVED, date(2026, 12, 5), ISSUE)


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

def test_known_fields():
    assert has_tier(DateContext(tier=0)) and not has_tier(DateContext()) and not has_tier(None)
    assert has_weather(DateContext(temp_high=1.0, temp_low=0.0, precip_mm=0.0))
    assert not has_weather(DateContext(temp_high=1.0, temp_low=0.0))
    assert not has_weather(None)


def test_coverage_shares():
    contexts = [
        DateContext(tier=3, temp_high=70.0, temp_low=50.0, precip_mm=0.0),
        DateContext(tier=2),
        None,
        DateContext(temp_high=70.0, temp_low=50.0, precip_mm=0.0),
    ]
    assert context_coverage(contexts) == {"n": 4, "tier": 0.5, "weather": 0.5}


def test_coverage_of_nothing_has_no_shares():
    assert context_coverage([]) == {"n": 0, "tier": None, "weather": None}


def test_coverage_accepts_a_generator():
    assert context_coverage(c for c in [DateContext(tier=1)])["n"] == 1


@pytest.mark.parametrize("coverage, expected", [
    ({"n": 10, "tier": 1.0, "weather": 1.0}, []),
    ({"n": 10, "tier": SERVING_COVERAGE_WARN_BELOW, "weather": 1.0}, []),
    ({"n": 10, "tier": 0.89, "weather": 1.0}, ["tier"]),
    ({"n": 10, "tier": 0.0, "weather": 0.5}, ["tier", "weather"]),
    ({"n": 0, "tier": None, "weather": None}, ["tier", "weather"]),
])
def test_shortfalls(coverage, expected):
    assert coverage_shortfalls(coverage) == expected
