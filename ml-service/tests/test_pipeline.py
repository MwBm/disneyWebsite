"""Tests for pipeline.py: history loading, context, forecasting and forecast writing."""

import json
import math
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import numpy as np
import pytest

import pipeline
from factories import (
    CONTEXTS_KEY,
    HOURLY_KEY,
    NAMES_KEY,
    OBSERVATIONS_KEY,
    days_before,
    hourly_rows,
    hourly_waits,
    pacific,
    ride_names,
)
from features import FEATURE_LOOKBACK_DAYS, HourlyWait, WaitGrid
from model import FALLBACK_CONFIDENCE, PairedErrors, TrainedModel
from pipeline import (
    PARK_CLOSED_LOCAL_HOURS,
    PARK_TZ,
    as_of_context_for,
    build_forecast_slots,
    fetch_date_contexts,
    forecast_slots,
    history_grid,
    load_hourly_history,
    park_date_key,
    stored_context_for,
)
from schemas import DateContext, RideForecast
from weather import Weather, climatology

_pacific = pacific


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
# History
# ---------------------------------------------------------------------------

def test_hourly_history_reads_names_then_every_open_hour_without_names_per_row(fake_db):
    fake_db.results[NAMES_KEY] = [(17, 1, "Soarin' Around the World", "Grizzly Peak")]
    fake_db.results[HOURLY_KEY] = [(17, 1, date(2026, 9, 1), 12, 45.5, 2)]
    conn = fake_db.connect("x")

    waits, names = load_hourly_history(conn)

    assert waits == {(17, 1, date(2026, 9, 1), 12): HourlyWait(45.5, 2)}
    assert names == {(17, 1): ("Soarin' Around the World", "Grizzly Peak")}
    names_sql, hourly_sql = conn.sql
    assert names_sql.startswith(NAMES_KEY)
    assert HOURLY_KEY in hourly_sql and '"avgWait" IS NOT NULL' in hourly_sql
    assert "rideName" not in hourly_sql and "landName" not in hourly_sql


def test_hourly_history_has_no_date_bound(fake_db):
    conn = fake_db.connect("x")
    load_hourly_history(conn)
    [hourly] = [s for s in conn.statements if HOURLY_KEY in s.sql]
    start, end = hourly.params
    assert start <= date(2000, 1, 1) and end >= date(2100, 1, 1)


def test_hourly_history_drops_excluded_rides_by_id_and_by_name(fake_db, monkeypatch):
    monkeypatch.setattr(pipeline, "EXCLUDED_RIDE_KEYS", frozenset({(16, 2)}))
    monkeypatch.setattr(pipeline, "EXCLUDED_RIDE_NAMES", frozenset({(16, "Ride 3")}))
    fake_db.results[NAMES_KEY] = ride_names([1, 2, 3])
    fake_db.results[HOURLY_KEY] = [row for r in (1, 2, 3) for row in hourly_rows(r, [date(2026, 9, 1)], [12])]
    waits, _ = load_hourly_history(fake_db.connect("x"))
    assert {k[1] for k in waits} == {1}


def test_an_excluded_id_in_one_park_is_kept_in_the_other(fake_db, monkeypatch):
    monkeypatch.setattr(pipeline, "EXCLUDED_RIDE_KEYS", frozenset({(16, 1)}))
    fake_db.results[NAMES_KEY] = ride_names([1], 16) + ride_names([1], 17)
    fake_db.results[HOURLY_KEY] = hourly_rows(1, [date(2026, 9, 1)], [12]) + hourly_rows(1, [date(2026, 9, 1)], [12], park_id=17)
    waits, _ = load_hourly_history(fake_db.connect("x"))
    assert {k[:2] for k in waits} == {(17, 1)}


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

STORED = {(16, "2026-12-10"): DateContext(tier=4, has_special_event=True, temp_high=50, temp_low=40, precip_mm=9.0)}
OBSERVED = {date(2026, 12, 10): Weather(70.0, 55.0, 0.0), date(2027, 1, 30): Weather(99.0, 80.0, 0.0)}


def test_as_of_context_uses_stored_tier_and_observed_weather_near_the_issue_date():
    context = as_of_context_for(STORED, OBSERVED)(16, date(2026, 12, 10), date(2026, 12, 1))
    assert (context.tier, context.has_special_event) == (4, True)
    assert (context.temp_high, context.temp_low, context.precip_mm) == (70.0, 55.0, 0.0)


def test_as_of_context_uses_climatology_beyond_the_forecast_horizon():
    context = as_of_context_for(STORED, OBSERVED)(16, date(2027, 1, 30), date(2026, 12, 1))
    assert context.tier is None
    assert context.temp_high == climatology(date(2027, 1, 30)).temp_high


def test_as_of_context_without_weather_keeps_tier_and_drops_weather():
    context = as_of_context_for(STORED, OBSERVED, use_weather=False)(16, date(2026, 12, 10), date(2026, 12, 1))
    assert context.tier == 4 and context.temp_high is None and context.precip_mm is None


def test_stored_context_is_what_the_sync_wrote_whatever_the_issue_date():
    context_for = stored_context_for(STORED)
    assert context_for(16, date(2026, 12, 10), date(2026, 12, 1)).temp_high == 50
    assert context_for(17, date(2026, 12, 10), date(2026, 12, 1)) is None


def test_fetch_day_contexts_asks_for_every_park_and_day(fake_db):
    conn = fake_db.connect("x")
    pipeline.fetch_day_contexts(conn, {16, 17}, [date(2026, 12, 2), date(2026, 12, 1), date(2026, 12, 1)])
    [statement] = conn.statements
    days, parks = statement.params
    assert sorted(days) == ["2026-12-01", "2026-12-02"] and sorted(parks) == [16, 17]


def test_fetch_day_contexts_of_nothing_reads_nothing(fake_db):
    conn = fake_db.connect("x")
    assert pipeline.fetch_day_contexts(conn, [], [date(2026, 12, 1)]) == {}
    assert conn.statements == []


# ---------------------------------------------------------------------------
# Grid and forecasting
# ---------------------------------------------------------------------------

ISSUE = date(2026, 12, 6)


def test_history_grid_ends_the_day_before_the_issue_date():
    waits = hourly_waits(1, [ISSUE - timedelta(days=1), ISSUE, ISSUE + timedelta(days=1)], [12], 30.0)
    grid = history_grid(waits, [(16, 1)], ISSUE)
    assert grid.day(grid.n_days - 1) == ISSUE - timedelta(days=1)
    assert np.nansum(grid.values) == 30.0


def test_history_grid_always_covers_the_feature_lookback():
    waits = hourly_waits(1, [ISSUE - timedelta(days=2)], [12])
    grid = history_grid(waits, [(16, 1)], ISSUE)
    assert grid.first_day <= ISSUE - timedelta(days=FEATURE_LOOKBACK_DAYS)


def test_history_grid_starts_at_the_oldest_hour():
    waits = hourly_waits(1, [ISSUE - timedelta(days=400)], [12])
    assert history_grid(waits, [(16, 1)], ISSUE).first_day == ISSUE - timedelta(days=400)


def test_history_grid_with_no_waits_is_all_nan():
    grid = history_grid({}, [(16, 1)], ISSUE)
    assert grid.n_days == FEATURE_LOOKBACK_DAYS and np.isnan(grid.values).all()


class _ByHour:
    """A stand-in model whose prediction is the row's hour column."""
    def predict(self, X):
        from features import FEATURE_NAMES
        return X[:, FEATURE_NAMES.index("hour")] * 2


def test_both_half_hour_slots_get_their_hours_prediction_and_the_models_confidence():
    grid = history_grid(hourly_waits(1, days_before(ISSUE, 10)), [(16, 1)], ISSUE)
    slots = [pacific(2026, 12, 7, 14), pacific(2026, 12, 7, 14, 30), pacific(2026, 12, 7, 15)]
    models = {(16, 1): TrainedModel(_ByHour(), 0.7, 1.0, {}, 0)}
    forecasts = forecast_slots(grid, models, slots, ISSUE, lambda *a: None)
    assert [forecasts[(16, 1, s)].predicted_wait for s in slots] == [28, 28, 30]
    assert {f.confidence for f in forecasts.values()} == {0.7}


def test_forecast_slots_skip_rides_without_a_model_and_use_fallbacks():
    grid = history_grid(hourly_waits(1, days_before(ISSUE, 3)) | hourly_waits(2, days_before(ISSUE, 3)), [(16, 1), (16, 2)], ISSUE)
    models = {(16, 2): TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {14: 33}, 12)}
    forecasts = forecast_slots(grid, models, [pacific(2026, 12, 7, 14), pacific(2026, 12, 7, 16)], ISSUE, lambda *a: None)
    assert sorted((k[1], f.predicted_wait) for k, f in forecasts.items()) == [(2, 12), (2, 33)]


def test_a_guarded_ride_publishes_the_baseline_the_evaluation_scores_it_against():
    """Guarded serving reads the seasonal_naive feature; it must equal baseline.py's value, rounded."""
    from baseline import baseline_slot_predictions

    waits = hourly_waits(1, days_before(ISSUE, 70), range(9, 21), lambda d, h: 10 + d.toordinal() * 7 % 13 + h)
    grid = history_grid(waits, [(16, 1)], ISSUE)
    days = [ISSUE + timedelta(days=h) for h in (0, 1, 3, 7, 14, 28)]
    slots = [pacific(d.year, d.month, d.day, hour, minute) for d in days for hour in (9, 14, 20) for minute in (0, 30)]
    models = {(16, 1): TrainedModel(None, 0.6, 2.0, {}, 0, guarded=True)}
    forecasts = forecast_slots(grid, models, slots, ISSUE, lambda *a: None)
    expected = baseline_slot_predictions(waits, [(16, 1)], slots, ISSUE)
    assert len(expected) == len(slots)
    assert {s: forecasts[(16, 1, s)].predicted_wait for s in slots} == {s: int(np.rint(v)) for (_, _, s), v in expected.items()}
    assert {f.confidence for f in forecasts.values()} == {0.6}


def test_forecast_slots_with_no_slots_are_empty():
    grid = history_grid(hourly_waits(1, days_before(ISSUE, 3)), [(16, 1)], ISSUE)
    assert forecast_slots(grid, {(16, 1): TrainedModel(_ByHour(), 0.7, 1.0, {}, 0)}, [], ISSUE, lambda *a: None) == {}


def test_serving_asks_the_stored_context_of_each_slot_day():
    grid = history_grid(hourly_waits(1, days_before(ISSUE, 3)), [(16, 1)], ISSUE)
    asked = []
    forecast_slots(grid, {(16, 1): TrainedModel(_ByHour(), 0.7, 1.0, {}, 0)},
                   [pacific(2026, 12, 7, 14), pacific(2026, 12, 9, 14)], ISSUE, lambda p, t, i: asked.append((p, t, i)))
    assert sorted(asked) == [(16, date(2026, 12, 7), ISSUE), (16, date(2026, 12, 9), ISSUE)]


# ---------------------------------------------------------------------------
# generate_forecasts
# ---------------------------------------------------------------------------

NOW = pacific(2026, 9, 13, 6, 0)  # pre-open run; issue date Sep 13


def _history(rides, n_days=30, hours=range(8, 23), *, issue=date(2026, 9, 13), poison_from_issue=False):
    rows = [row for r in rides for row in hourly_rows(r, days_before(issue, n_days), hours, lambda d, h: 20 + h + d.day % 7, )]
    if poison_from_issue:
        rows += [row for r in rides for row in hourly_rows(r, [issue + timedelta(days=k) for k in range(3)], range(0, 24), 999.0)]
    return rows


def _run(fake_db, rides=(1, 2), now=NOW, days=1, **history):
    fake_db.results[NAMES_KEY] = ride_names(rides)
    fake_db.results[HOURLY_KEY] = _history(rides, **history)
    conn = fake_db.connect("x")
    written = pipeline.generate_forecasts(conn, now, days=days)
    return conn, written


def _one(conn, fragment):
    [statement] = [s for s in conn.statements if fragment in s.sql]
    return statement


def test_generate_forecasts_with_no_slots_reads_nothing(fake_db):
    conn = fake_db.connect("x")
    assert pipeline.generate_forecasts(conn, _pacific(2026, 9, 13, 23, 31), days=1) == 0
    assert conn.statements == []


def test_generate_forecasts_raises_when_no_model_can_be_trained(fake_db):
    conn = fake_db.connect("x")  # every SELECT returns no rows
    with pytest.raises(RuntimeError, match="No ride models trained"):
        pipeline.generate_forecasts(conn, _pacific(2026, 9, 13, 9, 0), days=1)
    assert not any("DailyForecast" in sql for sql in conn.sql)


def test_generate_forecasts_reads_in_one_repeatable_read_snapshot(fake_db):
    conn, _ = _run(fake_db)
    assert conn.sql[0] == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
    assert sum(HOURLY_KEY in sql for sql in conn.sql) == 1  # the baseline reuses the same read


def test_generate_forecasts_upserts_one_row_per_ride_per_slot_without_committing(fake_db):
    conn, written = _run(fake_db)

    slots = build_forecast_slots(NOW, days=1)
    upsert = _one(conn, 'INSERT INTO "DailyForecast"')
    assert upsert.many is True
    assert written == len(upsert.params) == 2 * len(slots)
    assert {row[1] for row in upsert.params} == {16}
    assert {row[2] for row in upsert.params} == {1, 2}
    assert {row[5] for row in upsert.params} == set(slots)
    assert all(row[3] in ("Ride 1", "Ride 2") and row[4] == "Land" for row in upsert.params)
    assert _one(conn, 'INSERT INTO "RideCatalog"').many is True
    assert len(_one(conn, 'INSERT INTO "ParkDayForecast"').params) == 1
    assert len(_one(conn, 'INSERT INTO "RideDayForecast"').params) == 2
    model_eval, baseline_eval = [s for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql]
    assert len(model_eval.params) == 2
    assert "commit" not in conn.events


def test_evaluations_carry_24_hourly_predictions_with_none_before_opening(fake_db):
    conn, _ = _run(fake_db)
    model_eval = [s for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql][0]
    for row in model_eval.params:
        hourly = row[7]
        assert len(hourly) == 24
        assert all(hourly[h] is None for h in PARK_CLOSED_LOCAL_HOURS)
        assert all(hourly[h] is not None for h in range(8, 24))
        assert row[6] == round(sum(hourly[8:]) / 16)  # every hour has two equal half-hour slots


def test_nothing_from_the_issue_date_on_changes_the_forecasts(fake_db):
    """Future poisoning for the nightly path: today's partial hours and later must not be read."""
    clean, _ = _run(fake_db)
    poisoned, _ = _run(fake_db, poison_from_issue=True)
    waits = lambda conn: [row[6] for row in _one(conn, 'INSERT INTO "DailyForecast"').params]
    assert waits(clean) == waits(poisoned)
    evaluations = lambda conn: [row[6:8] for s in conn.statements if 'INSERT INTO "ForecastEvaluation"' in s.sql for row in s.params]
    assert evaluations(clean) == evaluations(poisoned)


def test_the_model_run_records_phase_timings(fake_db):
    conn, _ = _run(fake_db)
    run = [s for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql][0]
    metrics = json.loads(run.params[4])
    assert set(metrics["timings"]) == {"load", "features", "fit"}
    assert all(v >= 0 for v in metrics["timings"].values())
    write = _one(conn, "jsonb_set(metrics, ARRAY['timings'")
    assert write.params[0] == "write" and write.params[1] >= 0 and write.params[2] == run.params[0]


class _AnyModel:
    def predict(self, X):
        return np.zeros(len(X))


def _recorded_metrics(monkeypatch, trained_models, guard=None):
    recorded = []
    monkeypatch.setattr(pipeline, "insert_model_run", lambda conn, now, v, fv, metrics: recorded.append(metrics) or "run")
    pipeline.create_model_run(None, NOW, trained_models, 0, guard=guard)
    [metrics] = recorded
    return metrics


def test_a_tripped_guard_is_recorded_with_its_rides_kept_out_of_the_boosted_metrics(monkeypatch):
    guard = PairedErrors(1000, 6000.0, 5000.0)
    metrics = _recorded_metrics(monkeypatch, {
        (17, 5): TrainedModel(None, 0.9, 1.0, {}, 0, guarded=True),
        (16, 2): TrainedModel(None, 0.95, 0.5, {}, 0, guarded=True),
        (16, 3): TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {}, 0),
    }, guard)
    assert metrics["rideModelCount"] == 3
    assert metrics["boostedRideCount"] == 0
    assert metrics["guardedRideCount"] == 2
    assert metrics["guardedRides"] == [[16, 2], [17, 5]]
    assert metrics["meanCvMae"] is None  # never the baseline's MAE
    assert metrics["guard"] == guard.as_metrics() and metrics["guard"]["tripped"] is True
    json.dumps(metrics)  # stored as jsonb


def test_a_quiet_guard_still_records_its_headroom(monkeypatch):
    guard = PairedErrors(1000, 4600.0, 5000.0)
    metrics = _recorded_metrics(monkeypatch, {(16, 1): TrainedModel(_AnyModel(), 0.8, 4.0, {}, 0)}, guard)
    assert (metrics["guardedRideCount"], metrics["guardedRides"]) == (0, [])
    assert metrics["guard"]["ratio"] == 0.92 and metrics["guard"]["tripped"] is False
    assert metrics["meanCvMae"] == 4.0


def test_no_cv_evidence_records_no_guard(monkeypatch):
    assert _recorded_metrics(monkeypatch, {(16, 1): TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, {}, 0)})["guard"] is None


def test_the_model_run_records_the_guard_end_to_end(fake_db, monkeypatch):
    seen = []
    real = pipeline.train_ride_models
    monkeypatch.setattr(pipeline, "train_ride_models", lambda *a, **k: seen.append(real(*a, **k)) or seen[-1])
    conn, _ = _run(fake_db)
    run = [s for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql][0]
    metrics = json.loads(run.params[4])
    [trained] = seen
    assert trained.guard is not None  # the fixture has enough history for CV
    assert metrics["guard"] == trained.guard.as_metrics()
    assert metrics["guardedRides"] == [list(k) for k in sorted(k for k, m in trained.models.items() if m.guarded)]


def test_the_model_run_is_labelled_with_the_current_versions(fake_db):
    """A feature change must bump both, so recorded runs of the old model stay comparable."""
    conn, _ = _run(fake_db)
    run = [s for s in conn.statements if 'INSERT INTO "ModelRun"' in s.sql][0]
    assert run.params[1:3] == (pipeline.MODEL_VERSION, pipeline.FEATURE_VERSION)
    assert (pipeline.MODEL_VERSION, pipeline.FEATURE_VERSION) == ("lightgbm-global-v5", "issue-date-hourly-v5")


def test_training_weather_is_observed_and_reads_only_up_to_the_issue_date(fake_db):
    conn, _ = _run(fake_db)
    observations = _one(conn, OBSERVATIONS_KEY)
    start, end = observations.params
    assert end == date(2026, 9, 13) and start <= date(2026, 9, 13) - timedelta(days=30)


def test_web_historical_fallback_uses_the_same_first_hour_as_forecast_slots():
    """src/lib/forecast-queries.ts averages history over the hours forecasts cover; the two must agree."""
    import re
    from pathlib import Path

    ts = (Path(__file__).resolve().parents[2] / "src" / "lib" / "forecast-queries.ts").read_text()
    first_hour = int(re.search(r"export const FORECAST_FIRST_LOCAL_HOUR = (\d+);", ts).group(1))
    assert first_hour == min(set(range(24)) - PARK_CLOSED_LOCAL_HOURS)
    assert PARK_CLOSED_LOCAL_HOURS == frozenset(range(first_hour))
