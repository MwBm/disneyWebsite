"""The HourlyWait view: one definition of "the wait in a park hour".

Raw 30-minute rows and archived hourly buckets are combined into one row per
(park, ride, park-local date, park-local hour). The average counts open samples
only and is NULL for an hour with no open sample, never a zero-minute wait.
"""

import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import archive

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")
VIEW_SQL = (
    'SELECT "parkId", "rideId", "parkDate", hour, "avgWait", "openSampleCount", "sampleCount", "isOpen" '
    'FROM "HourlyWait" ORDER BY 1, 2, 3, 4'
)


def _raw(pg, park_id, ride_id, at, wait, is_open=True):
    naive = at.astimezone(timezone.utc).replace(tzinfo=None)
    pg.execute(
        'INSERT INTO "WaitTimeRecord" (id, "parkId", "rideId", "rideName", "landName", "waitTime", "isOpen", "windowedAt", "recordedAt") '
        "VALUES (%s, %s, %s, %s, 'Land', %s, %s, %s, %s)",
        (str(uuid.uuid4()), park_id, ride_id, f"Ride {ride_id}", wait, is_open, naive, naive),
    )


def _bucket(pg, park_id, ride_id, day, hour, avg, open_count, sample_count, is_open):
    pg.execute(
        'INSERT INTO "HourlyWaitSummary" (id, "parkId", "rideId", "rideName", "landName", date, hour, "avgWait", '
        '"peakWait", "sampleCount", "observedSampleCount", "openSampleCount", "isOpen") '
        "VALUES (%s, %s, %s, %s, 'Land', %s, %s, %s, %s, %s, %s, %s, %s)",
        (str(uuid.uuid4()), park_id, ride_id, f"Ride {ride_id}", datetime.combine(day, datetime.min.time()), hour,
         avg, int(avg), sample_count, sample_count, open_count, is_open),
    )


def _view(pg):
    return pg.execute(VIEW_SQL).fetchall()


def _local(y, m, d, hh, mm=0, fold=0):
    return datetime(y, m, d, hh, mm, tzinfo=PT, fold=fold)


def test_raw_rows_become_one_open_only_row_per_park_hour(pg):
    _raw(pg, 16, 1, _local(2026, 12, 1, 14, 0), 30)
    _raw(pg, 16, 1, _local(2026, 12, 1, 14, 30), 0, is_open=False)

    assert _view(pg) == [(16, 1, date(2026, 12, 1), 14, 30.0, 1, 2, True)]


def test_an_hour_with_no_open_sample_has_no_average(pg):
    _raw(pg, 16, 1, _local(2026, 12, 1, 15, 0), 0, is_open=False)
    _raw(pg, 16, 1, _local(2026, 12, 1, 15, 30), 0, is_open=False)

    assert _view(pg) == [(16, 1, date(2026, 12, 1), 15, None, 0, 2, False)]


def test_archived_buckets_pass_through_and_a_closed_bucket_has_no_average(pg):
    _bucket(pg, 17, 2, date(2026, 6, 1), 10, 32.5, 2, 2, True)
    _bucket(pg, 17, 2, date(2026, 6, 1), 11, 0.0, 0, 2, False)

    assert _view(pg) == [
        (17, 2, date(2026, 6, 1), 10, 32.5, 2, 2, True),
        (17, 2, date(2026, 6, 1), 11, None, 0, 2, False),
    ]


def test_the_same_ride_id_in_two_parks_stays_two_rows(pg):
    _raw(pg, 16, 5, _local(2026, 12, 1, 10, 0), 20)
    _raw(pg, 17, 5, _local(2026, 12, 1, 10, 30), 40)

    assert _view(pg) == [
        (16, 5, date(2026, 12, 1), 10, 20.0, 1, 1, True),
        (17, 5, date(2026, 12, 1), 10, 40.0, 1, 1, True),
    ]


def test_the_repeated_fall_back_hour_is_one_park_hour(pg):
    _raw(pg, 16, 1, _local(2026, 11, 1, 1, 0, fold=0), 10)  # 01:00 PDT
    _raw(pg, 16, 1, _local(2026, 11, 1, 1, 0, fold=1), 30)  # 01:00 PST, an hour later

    assert _view(pg) == [(16, 1, date(2026, 11, 1), 1, 20.0, 2, 2, True)]


def test_raw_and_archived_rows_are_combined(pg):
    _bucket(pg, 16, 1, date(2026, 6, 1), 10, 25.0, 2, 2, True)
    _raw(pg, 16, 1, _local(2026, 12, 1, 10, 0), 45)

    assert [row[2] for row in _view(pg)] == [date(2026, 6, 1), date(2026, 12, 1)]


def test_archiving_never_changes_hourly_wait(pg):
    """archive.py moves rows between the view's two sources; the view must not notice."""
    old_days = [
        (2026, 6, 1),   # ordinary summer day
        (2025, 3, 9),   # spring forward: 02:00 local does not exist
        (2025, 11, 2),  # fall back: 01:00 local happens twice
    ]
    for y, m, d in old_days:
        # WaitTimeRecord is unique on (rideId, windowedAt) without parkId, so one
        # ride ID cannot be in both parks in the same window; use distinct IDs.
        for park_id, ride_id in ((16, 1), (17, 4), (16, 2)):
            for hour in (0, 1, 3, 10, 14, 22):
                start = _local(y, m, d, hour)
                _raw(pg, park_id, ride_id, start, 10 + hour + ride_id)
                # The second half-hour is closed in some hours, so averages are open-only.
                _raw(pg, park_id, ride_id, start + timedelta(minutes=30), 7 * hour, is_open=hour % 2 == 0)
    # Fall-back's second 01:00 (PST) lands in the same park hour as the first.
    _raw(pg, 16, 1, _local(2025, 11, 2, 1, 0, fold=1), 90)
    _raw(pg, 16, 1, _local(2025, 11, 2, 1, 30, fold=1), 0, is_open=False)
    # A closed-only hour.
    _raw(pg, 16, 3, _local(2026, 6, 1, 9, 0), 0, is_open=False)
    _raw(pg, 16, 3, _local(2026, 6, 1, 9, 30), 0, is_open=False)
    # Recent rows stay raw.
    _raw(pg, 16, 1, datetime.now(timezone.utc) - timedelta(days=2), 55)

    before = _view(pg)
    assert archive.main() == 0
    assert pg.execute('SELECT count(*) FROM "HourlyWaitSummary"').fetchone()[0] > 0
    after = _view(pg)

    assert len(after) == len(before)
    for b, a in zip(before, after):
        assert a[:4] == b[:4]
        if b[4] is None:
            assert a[4] is None
        else:
            assert a[4] == pytest.approx(b[4])
        assert a[5:] == b[5:]
