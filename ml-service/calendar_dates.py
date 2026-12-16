"""Holiday and school-break flags for a park date.

The rules live once, in src/lib/calendar.ts. `npm run calendar:dates` writes
every flagged date to src/lib/calendar-dates.json, and this module only looks
dates up there, so Python never re-implements a rule.

A date outside the generated years raises instead of reading as "not a
holiday": a silent False is the kind of made-up value P2 removes.
"""

import json
from datetime import date
from pathlib import Path
from typing import NamedTuple

CALENDAR_DATES_PATH = Path(__file__).resolve().parent / "../src/lib/calendar-dates.json"


class CalendarDates(NamedTuple):
    first_year: int
    last_year: int
    holidays: frozenset[date]
    school_breaks: frozenset[date]


def load_calendar_dates(path: Path = CALENDAR_DATES_PATH) -> CalendarDates:
    with open(path) as f:
        raw = json.load(f)
    return CalendarDates(
        first_year=int(raw["firstYear"]),
        last_year=int(raw["lastYear"]),
        holidays=frozenset(date.fromisoformat(d) for d in raw["holidays"]),
        school_breaks=frozenset(date.fromisoformat(d) for d in raw["schoolBreaks"]),
    )


CALENDAR = load_calendar_dates()


def _covered(day: date, calendar: CalendarDates) -> date:
    if not calendar.first_year <= day.year <= calendar.last_year:
        raise ValueError(
            f"{day} is outside calendar-dates.json ({calendar.first_year}–{calendar.last_year}); "
            "extend CALENDAR_DATES_LAST_YEAR in src/lib/calendar.ts and run `npm run calendar:dates`"
        )
    return day


def is_holiday(day: date, calendar: CalendarDates = CALENDAR) -> bool:
    return _covered(day, calendar) in calendar.holidays


def is_school_break(day: date, calendar: CalendarDates = CALENDAR) -> bool:
    return _covered(day, calendar) in calendar.school_breaks
