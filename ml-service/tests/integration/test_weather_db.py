"""WeatherObservation and the training contexts built from it, against real Postgres."""

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from pipeline import attach_training_contexts
from schemas import DateContext, RideHistory
from weather import ARCHIVE_SOURCE, Weather, fetch_weather_observations, upsert_weather_observations

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 6, 14, 36, tzinfo=timezone.utc)


def test_observations_round_trip_by_park_date(pg):
    observed = {date(2026, 12, 1): Weather(61.7, 44.0, 0.0), date(2026, 12, 2): Weather(65.4, 47.1, 1.2)}

    assert upsert_weather_observations(pg, observed, NOW) == 2

    assert pg.execute('SELECT date, source FROM "WeatherObservation" ORDER BY date').fetchall() == [
        (datetime(2026, 12, 1), ARCHIVE_SOURCE), (datetime(2026, 12, 2), ARCHIVE_SOURCE),
    ]
    assert fetch_weather_observations(pg, date(2026, 12, 1), date(2026, 12, 2)) == observed


def test_a_refetched_day_replaces_the_stored_values(pg):
    upsert_weather_observations(pg, {date(2026, 12, 1): Weather(61.7, 44.0, 0.0)}, NOW)
    later = NOW + timedelta(days=1)
    upsert_weather_observations(pg, {date(2026, 12, 1): Weather(62.0, 43.5, 0.4)}, later)

    assert fetch_weather_observations(pg, date(2026, 12, 1), date(2026, 12, 1)) == {
        date(2026, 12, 1): Weather(62.0, 43.5, 0.4),
    }
    [(fetched_at,)] = pg.execute('SELECT "fetchedAt" FROM "WeatherObservation"').fetchall()
    assert fetched_at == later.replace(tzinfo=None)


def test_the_range_is_inclusive_at_both_ends(pg):
    days = [date(2026, 11, 30) + timedelta(days=i) for i in range(4)]
    upsert_weather_observations(pg, {d: Weather(60.0, 40.0, 0.0) for d in days}, NOW)

    assert sorted(fetch_weather_observations(pg, days[1], days[2])) == days[1:3]


def _record(at: datetime, park_id=16):
    return RideHistory(ride_id=1, park_id=park_id, ride_name="R", land_name="L", wait_time=30, is_open=True, recorded_at=at)


def test_training_contexts_join_the_pacific_date_of_each_record(pg):
    upsert_weather_observations(pg, {date(2026, 12, 1): Weather(61.7, 44.0, 0.0)}, NOW)
    pg.execute(
        'INSERT INTO "DateContext" (id, date, "parkId", tier, "specialEvent", "tempHigh", "tempLow", "precipMm") '
        "VALUES ('c1', '2026-12-01', 17, 4, 'Jollywood Nights', 99, 98, 50)"
    )
    evening = datetime(2026, 12, 1, 22, 30, tzinfo=PT)  # 06:30 UTC on Dec 2
    history = [_record(evening, park_id=17), _record(evening, park_id=16), _record(datetime(2026, 12, 2, 12, tzinfo=PT))]

    dca, disneyland, next_day = (r.context for r in attach_training_contexts(pg, history))

    assert dca == DateContext(tier=4, has_special_event=True, temp_high=61.7, temp_low=44.0, precip_mm=0.0)
    # Same date, other park: no stored row, so tier and event are unknown, the shared weather is not.
    assert disneyland == DateContext(temp_high=61.7, temp_low=44.0, precip_mm=0.0)
    assert next_day == DateContext()
