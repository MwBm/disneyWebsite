"""Tests for pipeline.py — training-data loading, feature engineering, forecast writing."""

import math
import pytest
from datetime import datetime, date, timedelta, timezone
from unittest.mock import MagicMock

from pipeline import (
    PARK_CLOSED_LOCAL_HOURS,
    PARK_TZ,
    attach_cross_ride_features,
    attach_training_contexts,
    build_forecast_slots,
    compute_lag_features,
    fetch_date_contexts,
    park_date_key,
)
from schemas import DateContext, RideForecast, RideHistory
from model import train_ride_models, MIN_SAMPLES


def _slot_forecasts(day: int, park_scores: list[int]) -> list:
    """One forecasts_per_slot entry per score, every slot on 2026-06-<day> Pacific."""
    entries = []
    for i, score in enumerate(park_scores):
        slot = datetime(2026, 6, day, 16 + i, 0, tzinfo=timezone.utc)  # 09:00+ Pacific
        rides = [RideForecast(ride_id=1, park_id=16, predicted_wait=10 * (i + 1), confidence=0.5)]
        entries.append((slot, rides, {16: score}))
    return entries


def test_serving_projection_daily_score_uses_the_configured_percentile(monkeypatch):
    import pipeline

    slots = _slot_forecasts(1, [10, 20, 30, 40, 50])

    monkeypatch.setattr(pipeline, "CROWD_DAILY_SCORE_PERCENTILE", 0.75)
    [park_row], _ = pipeline.build_serving_projection_rows(slots, "run-1")
    assert park_row[3] == 40

    monkeypatch.setattr(pipeline, "CROWD_DAILY_SCORE_PERCENTILE", 0.5)
    [park_row], _ = pipeline.build_serving_projection_rows(slots, "run-1")
    assert park_row[3] == 30


def test_serving_projection_rolls_up_each_park_day_separately():
    import pipeline

    slots = _slot_forecasts(1, [10, 10]) + _slot_forecasts(2, [90, 90])
    park_rows, ride_rows = pipeline.build_serving_projection_rows(slots, "run-1")

    assert sorted((row[2].day, row[3]) for row in park_rows) == [(1, 10), (2, 90)]
    # Ride rows: mean and max of that day's slot predictions (10 and 20 minutes).
    assert sorted((row[3].day, row[4], row[5]) for row in ride_rows) == [(1, 15, 20), (2, 15, 20)]


def test_build_forecast_slots_uses_pacific_days_and_skips_closed_hours():
    now = datetime(2026, 6, 1, 18, 15, tzinfo=timezone.utc)  # 11:15 AM Pacific
    slots = build_forecast_slots(now, days=2)

    assert slots[0] == datetime(2026, 6, 1, 18, 30, tzinfo=timezone.utc)
    assert {s.astimezone(PARK_TZ).strftime("%Y-%m-%d") for s in slots} == {
        "2026-06-01",
        "2026-06-02",
    }
    assert all(s.astimezone(PARK_TZ).hour not in PARK_CLOSED_LOCAL_HOURS for s in slots)


# ---------------------------------------------------------------------------
# DateContext fetch tests
# ---------------------------------------------------------------------------

def _make_mock_conn(fetchall_rows):
    cursor = MagicMock()
    cursor.__enter__ = lambda s: s
    cursor.__exit__ = MagicMock(return_value=False)
    cursor.fetchall.return_value = fetchall_rows
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn


def test_fetch_date_contexts_returns_keyed_dict():
    rows = [
        (16, date(2026, 6, 1), 3, None, 82.0, 60.0, 0.0),
        (17, date(2026, 6, 2), None, "Oogie Boogie", None, None, 3.2),
    ]
    conn = _make_mock_conn(rows)
    dates = [
        (16, datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc)),
        (17, datetime(2026, 6, 2, 19, 0, tzinfo=timezone.utc)),
    ]
    result = fetch_date_contexts(conn, dates)

    assert result[(16, "2026-06-01")] == DateContext(
        tier=3, has_special_event=False, temp_high=82.0, temp_low=60.0, precip_mm=0.0,
    )
    # A NULL tier or weather stays unknown; the row itself makes "no event" known.
    assert result[(17, "2026-06-02")] == DateContext(
        tier=None, has_special_event=True, temp_high=None, temp_low=None, precip_mm=3.2,
    )


def test_fetch_date_contexts_empty_dates_returns_empty():
    conn = _make_mock_conn([])
    assert fetch_date_contexts(conn, []) == {}


# ---------------------------------------------------------------------------
# Lag feature computation tests
# ---------------------------------------------------------------------------

def _make_history(ride_id: int, base_date: datetime, n_days: int, base_wait: int = 30):
    return [
        RideHistory(
            ride_id=ride_id, ride_name=f"Ride {ride_id}", land_name="Land",
            wait_time=base_wait + i, is_open=True,
            recorded_at=base_date - timedelta(days=i),
        )
        for i in range(n_days)
    ]


def test_lag_7d_populated_from_prior_record():
    base = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    records = [
        RideHistory(
            ride_id=1, ride_name="Test", land_name="Land",
            wait_time=50, is_open=True, recorded_at=base,
        ),
        RideHistory(
            ride_id=1, ride_name="Test", land_name="Land",
            wait_time=28, is_open=True, recorded_at=base - timedelta(days=7),
        ),
    ]
    enriched = compute_lag_features(records)
    target = next(r for r in enriched if r.recorded_at == base)
    assert target.lag_features is not None
    assert target.lag_features.lag_7d_wait == pytest.approx(28.0)


def test_lag_is_missing_when_no_prior_data():
    record = RideHistory(
        ride_id=99, ride_name="New", land_name="Land",
        wait_time=40, is_open=True,
        recorded_at=datetime(2026, 1, 8, 14, 0, tzinfo=timezone.utc),
    )
    enriched = compute_lag_features([record])
    assert math.isnan(enriched[0].lag_features.lag_7d_wait)
    assert math.isnan(enriched[0].lag_features.lag_14d_wait)


def test_cross_ride_pct_open():
    slot_time = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    # rides 1-3 open, ride 4 closed → 3 of 4 = 0.75
    records = [
        RideHistory(
            ride_id=i, ride_name=f"R{i}", land_name="Land",
            wait_time=30, is_open=(i < 4), recorded_at=slot_time,
        )
        for i in range(1, 5)
    ]
    enriched = attach_cross_ride_features(records, frozenset())
    pcts = {r.ride_id: r.lag_features.pct_rides_open for r in enriched}
    assert all(v == pytest.approx(0.75) for v in pcts.values())


def test_cross_ride_headliner_open():
    slot_time = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    records = [
        RideHistory(
            ride_id=1, ride_name="Headliner", land_name="Land",
            wait_time=60, is_open=True, recorded_at=slot_time,
        ),
        RideHistory(
            ride_id=2, ride_name="Other", land_name="Land",
            wait_time=20, is_open=True, recorded_at=slot_time,
        ),
    ]
    enriched = attach_cross_ride_features(records, frozenset({1}))
    assert all(r.lag_features.is_headliner_open == pytest.approx(1.0) for r in enriched)


def test_cross_ride_headliner_closed():
    slot_time = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    records = [
        RideHistory(
            ride_id=1, ride_name="Headliner", land_name="Land",
            wait_time=0, is_open=False, recorded_at=slot_time,
        ),
        RideHistory(
            ride_id=2, ride_name="Other", land_name="Land",
            wait_time=30, is_open=True, recorded_at=slot_time,
        ),
    ]
    enriched = attach_cross_ride_features(records, frozenset({1}))
    assert all(r.lag_features.is_headliner_open == pytest.approx(0.0) for r in enriched)


# ---------------------------------------------------------------------------
# Context pipeline tests
# ---------------------------------------------------------------------------

def test_training_context_tier_flows_through():
    """DateContext tier=3 must appear as feature value 3.0 after context attachment."""
    from model import _extract_features
    records = [
        RideHistory(
            ride_id=1, ride_name="Test Ride", land_name="Test Land",
            wait_time=40 + (i % 10), is_open=True,
            recorded_at=datetime(2026, 6, 1, 12, tzinfo=timezone.utc) + timedelta(days=i % 60),
            context=DateContext(tier=3),
        )
        for i in range(MIN_SAMPLES + 10)  # must exceed MIN_SAMPLES to train a model
    ]
    trained = train_ride_models(records)
    assert (16, 1) in trained
    assert trained[(16, 1)].model is not None

    sample = records[0]
    features = _extract_features(sample.recorded_at, sample.context)
    from model import FEATURE_NAMES
    tier_idx = FEATURE_NAMES.index("tier")
    assert features[tier_idx] == pytest.approx(3.0)


CONTEXTS_KEY = 'FROM "DateContext"'
OBSERVATIONS_KEY = 'FROM "WeatherObservation"'


def test_training_contexts_use_stored_tier_and_observed_weather(fake_db):
    day_1 = datetime(2026, 6, 1, 19, 0, tzinfo=timezone.utc)   # Jun 1 noon PDT
    late = datetime(2026, 6, 2, 5, 30, tzinfo=timezone.utc)    # still Jun 1, 22:30 PDT
    day_15 = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    history = [
        RideHistory(ride_id=1, ride_name="T", land_name="L", wait_time=30, is_open=True, recorded_at=t)
        for t in (day_1, late, day_15)
    ]
    fake_db.results[CONTEXTS_KEY] = [(16, date(2026, 6, 1), 4, None, 99.0, 98.0, 50.0)]
    fake_db.results[OBSERVATIONS_KEY] = [(date(2026, 6, 1), 81.0, 62.0, 0.0)]
    conn = fake_db.connect("x")

    first, evening, unknown = attach_training_contexts(conn, history)

    # The stored forecast weather (99°F) is ignored; the observed day is used.
    assert first.context == DateContext(tier=4, has_special_event=False, temp_high=81.0, temp_low=62.0, precip_mm=0.0)
    assert evening.context == first.context
    assert unknown.context == DateContext()
    [observations] = [st for st in conn.statements if OBSERVATIONS_KEY in st.sql]
    assert observations.params == (date(2026, 6, 1), date(2026, 6, 15))


def test_training_contexts_of_no_history_read_nothing(fake_db):
    conn = fake_db.connect("x")
    assert attach_training_contexts(conn, []) == []
    assert conn.statements == []


# ---------------------------------------------------------------------------
# Transaction / partial-failure tests
# ---------------------------------------------------------------------------

def test_upsert_forecasts_no_delete_step():
    """upsert_forecasts must never issue a DELETE: deleting first would leave a window with no forecasts."""
    from pipeline import upsert_forecasts
    from schemas import RideForecast

    cursor = MagicMock()
    cursor.__enter__ = lambda s: s
    cursor.__exit__ = MagicMock(return_value=False)
    cursor.executemany.side_effect = Exception("simulated DB failure")

    conn = MagicMock()
    conn.cursor.return_value = cursor

    slot = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    fake_forecast = RideForecast(park_id=16, ride_id=1, predicted_wait=30, confidence=0.8)
    ride_meta = {(16, 1): {"name": "Test Ride", "land_name": "Land"}}

    with pytest.raises(Exception, match="simulated DB failure"):
        upsert_forecasts(conn, [(slot, [fake_forecast], {16: 50})], ride_meta)

    # Critical: cursor.execute (single SQL call) was never called — no DELETE issued.
    # Only executemany (the INSERT ... ON CONFLICT) was attempted, and it failed.
    cursor.execute.assert_not_called()




# ---------------------------------------------------------------------------
# Train/serve skew tests
#
# Training observes pct_rides_open / is_headliner_open directly; a future slot
# cannot. These cover the imputation that keeps both sides on one distribution.
# ---------------------------------------------------------------------------

def _slot_records(hour_utc: int, open_flags: list[bool], day: int = 15):
    slot = datetime(2026, 6, day, hour_utc, 0, tzinfo=timezone.utc)
    return [
        RideHistory(
            ride_id=i + 1, ride_name=f"R{i + 1}", land_name="Land",
            wait_time=30, is_open=flag, recorded_at=slot,
        )
        for i, flag in enumerate(open_flags)
    ]


def test_cross_ride_profile_averages_by_park_hour():
    from pipeline import compute_cross_ride_profile

    # 14:00 UTC = 07:00 Pacific, 22:00 UTC = 15:00 Pacific
    morning = attach_cross_ride_features(
        _slot_records(14, [True, False, False, False]), frozenset({1})
    )
    afternoon = attach_cross_ride_features(
        _slot_records(22, [True, True, True, True]), frozenset({1})
    )
    profile = compute_cross_ride_profile(morning + afternoon)

    assert profile[(16, 7)][0] == pytest.approx(0.25)
    assert profile[(16, 15)][0] == pytest.approx(1.0)


def test_cross_ride_profile_ignores_records_without_lag_features():
    from pipeline import compute_cross_ride_profile

    raw = _slot_records(22, [True, True])  # never passed through attach_*
    assert compute_cross_ride_profile(raw) == {}


def test_impute_uses_training_mean_not_a_constant_one():
    """Training saw 0.25 open at 7am, so prediction must not send 1.0."""
    from pipeline import _impute_cross_ride

    profile = {(16, 7): (0.25, 0.0), (16, 15): (1.0, 1.0)}
    assert _impute_cross_ride(profile, 16, 7) == (0.25, 0.0)
    assert _impute_cross_ride(profile, 16, 15) == (1.0, 1.0)


def test_impute_falls_back_to_overall_mean_for_an_unseen_hour():
    from pipeline import _impute_cross_ride

    profile = {(16, 10): (0.5, 0.0), (16, 14): (1.0, 1.0)}
    pct, headliner = _impute_cross_ride(profile, 16, 23)
    assert pct == pytest.approx(0.75)
    assert headliner == pytest.approx(0.5)


def test_impute_without_a_profile_returns_neutral_constants():
    from pipeline import _impute_cross_ride

    pct, _ = _impute_cross_ride(None, 16, 12)
    assert pct == pytest.approx(1.0)
    assert _impute_cross_ride({}, 16, 12)[0] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Label-leakage guard
# ---------------------------------------------------------------------------

def test_rolling_mean_does_not_leak_the_label_when_no_prior_week_exists():
    """rolling_7d_mean must never be imputed with the record's own wait_time.

    Doing so hands the model the answer for every row lacking 7-day history,
    which on a young dataset is most of them.
    """
    lone = RideHistory(
        ride_id=1, ride_name="R1", land_name="Land",
        wait_time=77, is_open=True,
        recorded_at=datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc),
    )
    enriched = compute_lag_features([lone])
    assert enriched[0].lag_features.rolling_7d_mean != 77.0
    assert math.isnan(enriched[0].lag_features.rolling_7d_mean)


def test_prediction_lags_keep_unavailable_future_history_missing():
    """A 15-day forecast cannot know waits from one or eight days in the future."""
    from pipeline import build_prediction_lag_features

    conn = _make_mock_conn([])
    # 19:00 UTC is noon Pacific in June, so this has a stable park-local hour.
    slot = datetime(2026, 6, 16, 19, 0, tzinfo=timezone.utc)
    lag = build_prediction_lag_features(conn, [(16, 1)], [slot])[(16, 1, "2026-06-16", 12)]

    assert math.isnan(lag.lag_7d_wait)
    assert math.isnan(lag.lag_14d_wait)
    assert math.isnan(lag.rolling_7d_mean)
    assert math.isnan(lag.rolling_7d_std)


def test_prediction_lags_read_recent_raw_history():
    """Unarchived waits are usable lags and must not be treated as missing."""
    from pipeline import build_prediction_lag_features

    cursor = MagicMock()
    cursor.__enter__ = lambda s: s
    cursor.__exit__ = MagicMock(return_value=False)
    cursor.fetchall.side_effect = [[], [(16, 1, date(2026, 6, 1), 12, 37.0)]]
    conn = MagicMock()
    conn.cursor.return_value = cursor

    slot = datetime(2026, 6, 8, 19, 0, tzinfo=timezone.utc)
    lag = build_prediction_lag_features(conn, [(16, 1)], [slot])[(16, 1, "2026-06-08", 12)]

    assert lag.lag_7d_wait == pytest.approx(37.0)
    assert "WaitTimeRecord" in cursor.execute.call_args_list[1].args[0]


def test_rolling_mean_still_uses_real_history_when_present():
    base = datetime(2026, 6, 15, 20, 0, tzinfo=timezone.utc)
    records = [
        RideHistory(
            ride_id=1, ride_name="R1", land_name="Land",
            wait_time=w, is_open=True, recorded_at=base - timedelta(days=d),
        )
        for d, w in [(3, 20), (5, 40), (0, 99)]
    ]
    enriched = compute_lag_features(records)
    target = next(r for r in enriched if r.recorded_at == base)
    assert target.lag_features.rolling_7d_mean == pytest.approx(30.0)


# ---------------------------------------------------------------------------
# Headliner resolution
# ---------------------------------------------------------------------------

def test_resolve_headliner_ids_prefers_explicit_config():
    from model import resolve_headliner_ids

    history = _slot_records(22, [True, True, True, True])
    assert resolve_headliner_ids(history, frozenset({99})) == frozenset({99})


def test_resolve_headliner_ids_derives_top_quartile_by_mean_wait():
    from model import resolve_headliner_ids

    slot = datetime(2026, 6, 15, 22, 0, tzinfo=timezone.utc)
    waits = {1: 90, 2: 70, 3: 20, 4: 10, 5: 5, 6: 3, 7: 2, 8: 1}
    history = [
        RideHistory(
            ride_id=rid, ride_name=f"R{rid}", land_name="Land",
            wait_time=w, is_open=True, recorded_at=slot,
        )
        for rid, w in waits.items()
    ]
    assert resolve_headliner_ids(history, frozenset()) == frozenset({1, 2})


def test_resolve_headliner_ids_ignores_closed_records():
    from model import resolve_headliner_ids

    slot = datetime(2026, 6, 15, 22, 0, tzinfo=timezone.utc)
    history = [
        RideHistory(ride_id=1, ride_name="Closed", land_name="L",
                    wait_time=999, is_open=False, recorded_at=slot),
        RideHistory(ride_id=2, ride_name="Open", land_name="L",
                    wait_time=50, is_open=True, recorded_at=slot),
    ]
    assert resolve_headliner_ids(history, frozenset()) == frozenset({2})


def test_resolve_headliner_ids_on_empty_history():
    from model import resolve_headliner_ids

    assert resolve_headliner_ids([], frozenset()) == frozenset()


# ---------------------------------------------------------------------------
# build_forecast_slots edge cases
#
# The last slot of the Pacific day is 23:30, so a call just after it has no
# slots left today.
# ---------------------------------------------------------------------------

def _pacific(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=PARK_TZ).astimezone(timezone.utc)


def test_build_forecast_slots_is_empty_after_the_last_slot_of_the_day():
    assert build_forecast_slots(_pacific(2026, 9, 13, 23, 31), days=1) == []


def test_build_forecast_slots_includes_a_slot_exactly_at_now():
    now = _pacific(2026, 9, 13, 23, 30)
    assert build_forecast_slots(now, days=1) == [now]


def test_build_forecast_slots_after_the_last_slot_starts_at_tomorrows_opening():
    slots = build_forecast_slots(_pacific(2026, 9, 13, 23, 31), days=2)
    assert slots[0] == _pacific(2026, 9, 14, 8, 0)
    assert len(slots) == 32  # 08:00 through 23:30


def test_build_forecast_slots_with_zero_days_is_empty():
    assert build_forecast_slots(_pacific(2026, 9, 13, 9, 0), days=0) == []


def test_build_forecast_slots_accepts_naive_utc():
    aware = datetime(2026, 9, 13, 16, 0, tzinfo=timezone.utc)
    assert build_forecast_slots(aware.replace(tzinfo=None), days=1) == build_forecast_slots(aware, days=1)


@pytest.mark.parametrize(
    "day, first_slot_utc",
    [
        # Fall back (Nov 1 2026): 08:00 local is already PST, UTC-8.
        ((2026, 11, 1), datetime(2026, 11, 1, 16, 0, tzinfo=timezone.utc)),
        # Spring forward (Mar 8 2026): 08:00 local is already PDT, UTC-7.
        ((2026, 3, 8), datetime(2026, 3, 8, 15, 0, tzinfo=timezone.utc)),
    ],
)
def test_build_forecast_slots_on_dst_days_has_32_unique_open_slots(day, first_slot_utc):
    y, m, d = day
    slots = build_forecast_slots(_pacific(y, m, d, 0, 0), days=1)

    assert slots[0] == first_slot_utc
    assert len(slots) == 32
    assert len(set(slots)) == 32
    assert slots == sorted(slots)
    assert all(park_date_key(s) == f"{y}-{m:02d}-{d:02d}" for s in slots)
    assert all(s.astimezone(PARK_TZ).hour not in PARK_CLOSED_LOCAL_HOURS for s in slots)


# ---------------------------------------------------------------------------
# generate_forecasts
# ---------------------------------------------------------------------------

RAW_KEY = 'SELECT "parkId", "rideId", "waitTime", "isOpen", "windowedAt" FROM "WaitTimeRecord"'
ARCHIVE_KEY = 'SELECT "parkId", "rideId", "avgWait", "isOpen", date::date, hour FROM "HourlyWaitSummary"'
NAMES_KEY = 'SELECT DISTINCT ON ("parkId", "rideId")'


def _raw_history_rows(ride_ids, now, n_per_ride=12):
    """Rows shaped like RAW_HISTORY_SQL: parkId, rideId, waitTime, isOpen, windowedAt (naive UTC)."""
    return [
        (16, rid, 20 + i, True, (now - timedelta(days=i + 1)).replace(tzinfo=None))
        for rid in ride_ids
        for i in range(n_per_ride)
    ]


def _names(ride_ids):
    return [(16, rid, f"Ride {rid}", "Land") for rid in ride_ids]


# ---------------------------------------------------------------------------
# Training history reads
# ---------------------------------------------------------------------------

def test_training_history_joins_names_onto_id_only_rows(fake_db):
    from pipeline import fetch_training_history

    raw_at = datetime(2026, 9, 1, 19, 0)
    fake_db.results[NAMES_KEY] = [(17, 1, "Soarin' Around the World", "Grizzly Peak"), (16, 2, "Matterhorn", "Fantasyland")]
    fake_db.results[RAW_KEY] = [(17, 1, 45, True, raw_at)]
    fake_db.results[ARCHIVE_KEY] = [(16, 2, 32.6, False, date(2026, 7, 4), 14)]
    conn = fake_db.connect("x")

    raw, archived = fetch_training_history(conn)

    assert (raw.ride_id, raw.ride_name, raw.land_name, raw.wait_time, raw.is_open) == (
        1, "Soarin' Around the World", "Grizzly Peak", 45, True,
    )
    assert raw.recorded_at == raw_at.replace(tzinfo=timezone.utc)
    assert (archived.ride_id, archived.ride_name, archived.wait_time, archived.is_open) == (2, "Matterhorn", 33, False)
    # 14:00 Pacific daylight time on Jul 4 is 21:00 UTC.
    assert archived.recorded_at == datetime(2026, 7, 4, 21, 0, tzinfo=timezone.utc)


def test_training_history_reads_all_raw_rows_and_no_names_per_row(fake_db):
    """No time filter on raw rows (no gap behind a late archive) and IDs only (egress)."""
    from pipeline import fetch_training_history

    conn = fake_db.connect("x")
    fetch_training_history(conn)

    names_sql, raw_sql, archive_sql = conn.sql
    assert names_sql.startswith(NAMES_KEY)
    assert raw_sql == RAW_KEY
    assert "WHERE" not in raw_sql
    assert archive_sql.startswith(ARCHIVE_KEY)
    for bulk in (raw_sql, archive_sql):
        assert "rideName" not in bulk and "landName" not in bulk


def test_hourly_archive_hour_in_the_repeated_fall_back_hour_resolves_to_daylight_time(fake_db):
    from pipeline import fetch_hourly_archive

    fake_db.results[ARCHIVE_KEY] = [(16, 1, 10.0, True, date(2026, 11, 1), 1)]
    conn = fake_db.connect("x")

    [record] = fetch_hourly_archive(conn, {(16, 1): ("R", "L")})
    # fold=0: the first 01:00, still PDT (UTC-7).
    assert record.recorded_at == datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# generate_forecasts
# ---------------------------------------------------------------------------

def test_generate_forecasts_with_no_slots_reads_nothing(fake_db):
    from pipeline import generate_forecasts

    conn = fake_db.connect("x")

    assert generate_forecasts(conn, _pacific(2026, 9, 13, 23, 31), days=1) == 0
    assert conn.statements == []


def test_generate_forecasts_raises_when_no_model_can_be_trained(fake_db):
    from pipeline import generate_forecasts

    conn = fake_db.connect("x")  # every SELECT returns no rows

    with pytest.raises(RuntimeError, match="No ride models trained"):
        generate_forecasts(conn, _pacific(2026, 9, 13, 9, 0), days=1)
    assert not any("DailyForecast" in sql for sql in conn.sql)


def test_generate_forecasts_reads_in_one_repeatable_read_snapshot(fake_db):
    from pipeline import generate_forecasts

    now = _pacific(2026, 9, 13, 9, 0)
    fake_db.results[NAMES_KEY] = _names([1])
    fake_db.results[RAW_KEY] = _raw_history_rows([1], now)
    conn = fake_db.connect("x")

    generate_forecasts(conn, now, days=1)

    assert conn.sql[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"


def test_generate_forecasts_upserts_one_row_per_ride_per_slot_without_committing(fake_db):
    from pipeline import generate_forecasts

    now = _pacific(2026, 9, 13, 9, 0)
    fake_db.results[NAMES_KEY] = _names([1, 2])
    fake_db.results[RAW_KEY] = _raw_history_rows([1, 2], now)
    conn = fake_db.connect("x")

    written = generate_forecasts(conn, now, days=1)

    slots = build_forecast_slots(now, days=1)
    [upsert] = [s for s in conn.statements if 'INSERT INTO "DailyForecast"' in s.sql]
    assert upsert.many is True
    assert written == len(upsert.params) == 2 * len(slots)
    assert {row[1] for row in upsert.params} == {16}
    assert {row[2] for row in upsert.params} == {1, 2}
    assert {row[5] for row in upsert.params} == set(slots)
    assert all(row[3] in ("Ride 1", "Ride 2") and row[4] == "Land" for row in upsert.params)
    [model_run] = [s for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql]
    [catalog] = [s for s in conn.statements if 'INSERT INTO "RideCatalog"' in s.sql]
    [park_days] = [s for s in conn.statements if 'INSERT INTO "ParkDayForecast"' in s.sql]
    [ride_days] = [s for s in conn.statements if 'INSERT INTO "RideDayForecast"' in s.sql]
    [evaluations] = [s for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql]
    assert model_run.many is False
    assert catalog.many is True and len(catalog.params) == 2
    assert park_days.many is True and len(park_days.params) == 1
    assert ride_days.many is True and len(ride_days.params) == 2
    # One model run records selected horizons only, not every forecast slot.
    assert evaluations.many is True and len(evaluations.params) == 2
    # Committing remains the caller's job.
    assert "commit" not in conn.events


def test_web_historical_fallback_uses_the_same_first_hour_as_forecast_slots():
    """src/lib/forecast-queries.ts averages history over the hours forecasts cover; the two must agree."""
    import re
    from pathlib import Path

    ts = (Path(__file__).resolve().parents[2] / "src" / "lib" / "forecast-queries.ts").read_text()
    first_hour = int(re.search(r"export const FORECAST_FIRST_LOCAL_HOUR = (\d+);", ts).group(1))
    assert first_hour == min(set(range(24)) - PARK_CLOSED_LOCAL_HOURS)
    assert PARK_CLOSED_LOCAL_HOURS == frozenset(range(first_hour))
