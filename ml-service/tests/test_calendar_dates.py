"""calendar_dates: Python reads the dates calendar.ts generated, never re-implements the rules."""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

import calendar_dates as cd
from common import PARK_TZ


def test_the_generated_list_covers_today_through_two_years_ahead():
    """Fails as the generated years run out: extend CALENDAR_DATES_LAST_YEAR and regenerate."""
    today = datetime.now(timezone.utc).astimezone(PARK_TZ).date()
    assert cd.CALENDAR.first_year <= 2024  # the oldest training history (DCA archive, July 2024)
    assert cd.CALENDAR.last_year >= (today + timedelta(days=2 * 366)).year


def test_the_file_is_sorted_and_unique():
    with open(cd.CALENDAR_DATES_PATH) as f:
        raw = json.load(f)
    for key in ("holidays", "schoolBreaks"):
        assert raw[key] == sorted(set(raw[key]))


@pytest.mark.parametrize("day", [
    date(2026, 11, 26),  # Thanksgiving
    date(2026, 7, 4),
    date(2026, 12, 25),
    date(2027, 3, 26),   # Good Friday 2027 (Easter is Mar 28)
    date(2025, 1, 20),   # MLK Day 2025
])
def test_known_holidays(day):
    assert cd.is_holiday(day)


@pytest.mark.parametrize("day", [date(2026, 11, 27), date(2026, 10, 14), date(2027, 4, 6)])
def test_ordinary_days_are_not_holidays(day):
    assert not cd.is_holiday(day)


@pytest.mark.parametrize("day, expected", [
    (date(2026, 11, 25), True),   # Wednesday before Thanksgiving
    (date(2026, 11, 29), True),   # Sunday after
    (date(2026, 11, 24), False),
    (date(2026, 12, 19), True),   # winter break
    (date(2027, 1, 7), True),
    (date(2027, 1, 8), False),
])
def test_school_breaks(day, expected):
    assert cd.is_school_break(day) is expected


@pytest.mark.parametrize("day", [date(2014, 12, 31), date(cd.CALENDAR.last_year + 1, 1, 1)])
def test_a_date_outside_the_generated_years_raises_instead_of_reading_false(day):
    with pytest.raises(ValueError, match="npm run calendar:dates"):
        cd.is_holiday(day)
    with pytest.raises(ValueError, match="calendar-dates.json"):
        cd.is_school_break(day)


def test_the_range_ends_are_inclusive():
    assert cd.is_holiday(date(cd.CALENDAR.first_year, 1, 1))
    assert cd.is_holiday(date(cd.CALENDAR.last_year, 12, 25))


def test_load_reads_a_given_file(tmp_path):
    path = tmp_path / "dates.json"
    path.write_text(json.dumps({"firstYear": 2030, "lastYear": 2030, "holidays": ["2030-03-03"], "schoolBreaks": []}))

    calendar = cd.load_calendar_dates(path)

    assert cd.is_holiday(date(2030, 3, 3), calendar)
    assert not cd.is_school_break(date(2030, 3, 3), calendar)
    with pytest.raises(ValueError):
        cd.is_holiday(date(2031, 1, 1), calendar)
