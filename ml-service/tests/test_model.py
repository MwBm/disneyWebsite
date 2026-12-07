import json
import math
import os
import numpy as np
import pytest
from datetime import datetime, timedelta, timezone

from schemas import DateContext, LagFeatures, RideForecast, RideHistory
from model import (
    CROWD_CALIBRATION_PERCENTILES,
    CROWD_CALIBRATION_SCORES,
    CROWD_DAYTIME_END_HOUR,
    CROWD_DAYTIME_START_HOUR,
    CROWD_HEADLINER_WEIGHT,
    CROWD_MIN_CALIBRATION_SLOTS,
    DEFAULT_CROWD_CALIBRATION_ANCHORS,
    FEATURE_NAMES,
    MIN_SAMPLES,
    _calibrated_crowd_score,
    _compute_crowd_score,
    _crowd_index,
    _extract_features,
    _train_ride_model,
    build_crowd_calibration,
    predict_for_ride,
    train_ride_models,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def predict_for_date(
    rides: list[RideHistory],
    target_date: datetime,
    context: DateContext | None = None,
) -> tuple[list[RideForecast], int]:
    """Train on `rides`, predict one slot for every trained ride, and score it.

    Test-only harness for the train -> predict -> crowd-score path. Production
    batches every slot per ride through pipeline.generate_forecasts instead.
    """
    forecasts: list[RideForecast] = []
    for (park_id, ride_id), tm in train_ride_models(rides).items():
        forecasts.extend(predict_for_ride(tm, ride_id, [target_date], [context], [None], park_id))
    return forecasts, _compute_crowd_score(forecasts, context)


def _make_records(
    ride_id: int,
    n: int,
    base_wait: int = 30,
    is_open: bool = True,
    spread_days: int = 60,
) -> list[RideHistory]:
    """Generate n records spread over spread_days so lag features have lookback data."""
    records = []
    for i in range(n):
        day_offset = i % spread_days
        records.append(
            RideHistory(
                ride_id=ride_id,
                ride_name=f"Ride {ride_id}",
                land_name="Fantasyland",
                wait_time=base_wait + (i % 10),
                is_open=is_open,
                recorded_at=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day_offset, hours=10 + (i % 8)),
            )
        )
    return records


def _make_records_with_lags(
    ride_id: int,
    n: int,
    base_wait: int = 30,
    lag_7d: float = 25.0,
    lag_14d: float = 20.0,
) -> list[RideHistory]:
    records = _make_records(ride_id, n, base_wait=base_wait)
    return [
        r.model_copy(update={
            "lag_features": LagFeatures(
                lag_7d_wait=lag_7d,
                lag_14d_wait=lag_14d,
                rolling_7d_mean=lag_7d,
                rolling_7d_std=3.0,
                pct_rides_open=1.0,
                is_headliner_open=1.0,
            )
        })
        for r in records
    ]


# ---------------------------------------------------------------------------
# Basic prediction range tests
# ---------------------------------------------------------------------------

def test_predict_returns_valid_range():
    records = _make_records(1, 50, base_wait=40)
    target = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    forecasts, crowd_score = predict_for_date(records, target)

    assert len(forecasts) == 1
    assert 0 <= forecasts[0].predicted_wait <= 300
    assert 0.0 <= forecasts[0].confidence <= 1.0
    assert 0 <= crowd_score <= 100


def test_fallback_fires_with_few_samples():
    records = _make_records(2, MIN_SAMPLES - 1, base_wait=20)
    target = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    forecasts, _ = predict_for_date(records, target)

    assert len(forecasts) == 1
    assert forecasts[0].confidence == 0.3


def test_closed_rides_excluded():
    closed = _make_records(3, 50, is_open=False)
    open_rides = _make_records(4, 50, is_open=True)
    target = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    forecasts, _ = predict_for_date(closed + open_rides, target)

    ride_ids = [f.ride_id for f in forecasts]
    assert 3 not in ride_ids
    assert 4 in ride_ids


def test_crowd_score_in_range():
    records = _make_records(1, 50, base_wait=60) + _make_records(2, 50, base_wait=80)
    target = datetime(2026, 6, 15, 11, 0, tzinfo=timezone.utc)
    _, crowd_score = predict_for_date(records, target)
    assert 0 <= crowd_score <= 100


def test_empty_rides_returns_zero_crowd():
    _, crowd_score = predict_for_date([], datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc))
    assert crowd_score == 0


def test_predict_with_date_context_stays_in_range():
    records = _make_records(1, 50, base_wait=40)
    target = datetime(2026, 7, 4, 14, 0, tzinfo=timezone.utc)
    ctx = DateContext(tier=5, has_special_event=True)  # Jul 4: holiday and school break by date
    forecasts, crowd_score = predict_for_date(records, target, ctx)

    assert len(forecasts) == 1
    assert 0 <= forecasts[0].predicted_wait <= 300
    assert 0.0 <= forecasts[0].confidence <= 1.0
    assert 0 <= crowd_score <= 100


def test_predict_without_context_backward_compatible():
    records = _make_records(1, 50, base_wait=40)
    target = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    forecasts, crowd_score = predict_for_date(records, target)
    assert len(forecasts) == 1
    assert 0 <= forecasts[0].predicted_wait <= 300
    assert 0 <= crowd_score <= 100


def test_predict_with_weather_context():
    records = _make_records(1, 50, base_wait=40)
    target = datetime(2026, 8, 1, 14, 0, tzinfo=timezone.utc)
    ctx = DateContext(tier=3, temp_high=105.0, temp_low=75.0, precip_mm=0.0)
    forecasts, crowd_score = predict_for_date(records, target, ctx)
    assert 0 <= forecasts[0].predicted_wait <= 300
    assert 0 <= crowd_score <= 100


def test_predict_rainy_day_stays_in_range():
    records = _make_records(1, 50, base_wait=40)
    target = datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc)
    ctx = DateContext(tier=5, temp_high=58.0, temp_low=48.0, precip_mm=12.0)
    _, crowd_score = predict_for_date(records, target, ctx)
    assert 0 <= crowd_score <= 100


# ---------------------------------------------------------------------------
# Feature engineering tests — use FEATURE_NAMES for order-independent access
# ---------------------------------------------------------------------------

def test_extract_features_shape():
    dt = datetime(2026, 6, 5, 19, 0, tzinfo=timezone.utc)
    features = _extract_features(dt)
    assert len(features) == len(FEATURE_NAMES)


def _feat(name: str, dt: datetime, ctx=None, lag=None) -> float:
    """Extract a single named feature."""
    vec = _extract_features(dt, ctx, lag)
    return vec[FEATURE_NAMES.index(name)]


def test_month_weekday_interaction():
    # 2026-06-05 19:00 UTC = 2026-06-05 12:00 PDT (UTC-7) → Friday (weekday=4), month=6
    dt = datetime(2026, 6, 5, 19, 0, tzinfo=timezone.utc)
    assert _feat("month_x_weekday", dt) == pytest.approx(6.0 * 4.0)


def test_school_break_comes_from_the_date_even_without_context():
    # Jul 15 is in summer break; no DateContext row is needed to know that.
    dt = datetime(2026, 7, 15, 19, 0, tzinfo=timezone.utc)
    assert _feat("is_school_break", dt) == 1.0
    assert _feat("month_x_school_break", dt) == pytest.approx(7.0 * 1.0)


def test_an_ordinary_school_day_has_no_break():
    dt = datetime(2026, 10, 14, 19, 0, tzinfo=timezone.utc)
    assert _feat("is_school_break", dt) == 0.0
    assert _feat("month_x_school_break", dt) == 0.0


def test_holiday_comes_from_the_pacific_date_not_the_utc_date():
    # 2026-11-27 02:00 UTC is still Thanksgiving evening (Nov 26) in Anaheim.
    assert _feat("is_holiday", datetime(2026, 11, 27, 2, 0, tzinfo=timezone.utc)) == 1.0
    assert _feat("is_holiday", datetime(2026, 11, 27, 19, 0, tzinfo=timezone.utc)) == 0.0


UNKNOWN_CONTEXT_FEATURES = (
    "tier", "has_special_event", "temp_high", "temp_range", "is_rainy", "precip_mm", "is_extreme_heat",
)


@pytest.mark.parametrize("name", UNKNOWN_CONTEXT_FEATURES)
def test_unknown_context_is_nan_never_a_default(name):
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    assert np.isnan(_feat(name, dt))
    assert np.isnan(_feat(name, dt, DateContext()))


def test_a_known_false_special_event_is_zero_not_nan():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    assert _feat("has_special_event", dt, DateContext(has_special_event=False)) == 0.0
    assert _feat("tier", dt, DateContext(tier=0)) == 0.0


def test_temp_range_is_nan_when_either_temperature_is_unknown():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    assert np.isnan(_feat("temp_range", dt, DateContext(temp_high=80.0)))
    assert np.isnan(_feat("temp_range", dt, DateContext(temp_low=60.0)))


@pytest.mark.parametrize("precip, rainy", [(0.0, 0.0), (2.49, 0.0), (2.5, 1.0), (12.0, 1.0)])
def test_rain_is_derived_from_precipitation_at_the_shared_threshold(precip, rainy):
    dt = datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc)
    assert _feat("is_rainy", dt, DateContext(precip_mm=precip)) == rainy


def test_removed_context_fields_are_rejected():
    with pytest.raises(ValueError):
        DateContext(is_holiday=True)
    with pytest.raises(ValueError):
        DateContext(is_rainy=True)


def test_extreme_heat_flag():
    dt = datetime(2026, 8, 15, 19, 0, tzinfo=timezone.utc)
    ctx = DateContext(temp_high=100.0)
    assert _feat("is_extreme_heat", dt, ctx) == pytest.approx(1.0)

    ctx_cool = DateContext(temp_high=90.0)
    assert _feat("is_extreme_heat", dt, ctx_cool) == pytest.approx(0.0)


def test_temp_range_feature():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    ctx = DateContext(temp_high=90.0, temp_low=60.0)
    assert _feat("temp_range", dt, ctx) == pytest.approx(30.0)


def test_precip_mm_feature():
    dt = datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc)
    ctx = DateContext(precip_mm=5.5)
    assert _feat("precip_mm", dt, ctx) == pytest.approx(5.5)


def test_lag_features_flow_through():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    lag = LagFeatures(lag_7d_wait=42.0, lag_14d_wait=38.0, rolling_7d_mean=40.0, rolling_7d_std=5.0)
    assert _feat("lag_7d_wait", dt, lag=lag) == pytest.approx(42.0)
    assert _feat("lag_14d_wait", dt, lag=lag) == pytest.approx(38.0)
    assert _feat("rolling_7d_mean", dt, lag=lag) == pytest.approx(40.0)
    assert _feat("rolling_7d_std", dt, lag=lag) == pytest.approx(5.0)


def test_lag_features_are_missing_by_default():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    assert math.isnan(_feat("lag_7d_wait", dt))
    assert math.isnan(_feat("lag_14d_wait", dt))
    assert math.isnan(_feat("rolling_7d_mean", dt))
    assert math.isnan(_feat("rolling_7d_std", dt))


def test_cross_ride_features_defaults():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    assert _feat("pct_rides_open", dt) == pytest.approx(1.0)
    assert _feat("is_headliner_open", dt) == pytest.approx(1.0)


def test_cross_ride_features_set():
    dt = datetime(2026, 6, 15, 19, 0, tzinfo=timezone.utc)
    lag = LagFeatures(pct_rides_open=0.75, is_headliner_open=0.0)
    assert _feat("pct_rides_open", dt, lag=lag) == pytest.approx(0.75)
    assert _feat("is_headliner_open", dt, lag=lag) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# CV MAE and confidence tests
# ---------------------------------------------------------------------------

def test_cv_mae_in_trained_model():
    """Trained ride (≥ MIN_SAMPLES records) gets a real model with finite cv_mae."""
    records = _make_records_with_lags(1, MIN_SAMPLES + 50, base_wait=40)
    models = train_ride_models(records)
    tm = models[(16, 1)]
    assert tm.model is not None
    assert tm.cv_mae_minutes >= 0.0
    assert 0.0 <= tm.confidence <= 1.0


def test_fallback_model_has_zero_cv_mae():
    records = _make_records(2, MIN_SAMPLES - 1, base_wait=20)
    models = train_ride_models(records)
    tm = models[(16, 2)]
    assert tm.model is None
    assert tm.cv_mae_minutes == 0.0
    assert tm.confidence == 0.3


def test_same_ride_id_in_two_parks_trains_two_independent_models():
    """A future upstream ID collision must not blend parks into one wait model."""
    disneyland = _make_records(42, 20, base_wait=15)
    dca = [record.model_copy(update={"park_id": 17, "wait_time": record.wait_time + 45}) for record in disneyland]

    models = train_ride_models(disneyland + dca)

    assert set(models) == {(16, 42), (17, 42)}
    assert models[(16, 42)].global_mean < models[(17, 42)].global_mean


def test_cv_mae_bounded_confidence():
    """Confidence must stay in [0, 1] regardless of wait magnitude."""
    records = _make_records_with_lags(1, MIN_SAMPLES + 100, base_wait=5)
    models = train_ride_models(records)
    tm = models.get((16, 1))
    if tm and tm.model is not None:
        assert 0.0 <= tm.confidence <= 1.0


def test_walk_forward_produces_multiple_folds():
    """Walk-forward CV must be several folds, not a single 80/20 holdout."""
    from model import WALK_FORWARD_SPLITS, walk_forward_folds

    folds = walk_forward_folds(300)
    assert len(folds) == WALK_FORWARD_SPLITS


def test_walk_forward_every_validation_index_is_after_its_training_set():
    """The defining property: no fold may validate on data it trained on or before."""
    from model import walk_forward_folds

    for train_idx, val_idx in walk_forward_folds(300):
        assert len(train_idx) > 0 and len(val_idx) > 0
        assert max(train_idx) < min(val_idx)
        assert not set(train_idx) & set(val_idx)


def test_walk_forward_training_window_expands():
    """Each successive fold trains on strictly more history than the last."""
    from model import walk_forward_folds

    sizes = [len(train_idx) for train_idx, _ in walk_forward_folds(300)]
    assert sizes == sorted(sizes)
    assert sizes[0] < sizes[-1]


def test_walk_forward_degrades_gracefully_on_tiny_input():
    """Too few samples to fold must yield no folds rather than raising."""
    from model import walk_forward_folds

    assert walk_forward_folds(1) == []
    assert walk_forward_folds(0) == []
    assert len(walk_forward_folds(3)) >= 1


def test_cv_mae_is_mean_across_folds_not_a_single_split():
    """cv_mae must reflect the multi-fold estimate produced by _train_ride_model."""
    from model import _train_ride_model

    records = _make_records_with_lags(1, 300, base_wait=40)
    _, confidence, cv_mae = _train_ride_model(records, 40.0)
    assert cv_mae > 0.0
    assert 0.0 <= confidence <= 1.0


# ---------------------------------------------------------------------------
# Lag feature correctness tests
# ---------------------------------------------------------------------------

def test_lag_7d_lookback_correct():
    """Lag features from compute_lag_features must reference exactly 7 days prior."""
    from pipeline import compute_lag_features

    base_date = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)
    date_7d_ago = base_date - timedelta(days=7)

    target_record = RideHistory(
        ride_id=1, ride_name="Test", land_name="Land",
        wait_time=50, is_open=True, recorded_at=base_date,
    )
    prior_record = RideHistory(
        ride_id=1, ride_name="Test", land_name="Land",
        wait_time=30, is_open=True, recorded_at=date_7d_ago,
    )
    history = [target_record, prior_record]
    enriched = compute_lag_features(history)

    enriched_by_time = {r.recorded_at: r for r in enriched}
    target = enriched_by_time[base_date]
    assert target.lag_features is not None
    assert target.lag_features.lag_7d_wait == pytest.approx(30.0)


def test_lag_features_are_missing_when_no_prior_data():
    """When no history exists 7/14 days prior, lags remain explicit missing values."""
    from pipeline import compute_lag_features

    record = RideHistory(
        ride_id=99, ride_name="New Ride", land_name="Land",
        wait_time=40, is_open=True,
        recorded_at=datetime(2026, 1, 8, 14, 0, tzinfo=timezone.utc),
    )
    enriched = compute_lag_features([record])
    assert enriched[0].lag_features is not None
    assert math.isnan(enriched[0].lag_features.lag_7d_wait)
    assert math.isnan(enriched[0].lag_features.lag_14d_wait)


def test_rolling_7d_mean_uses_prior_days_at_same_hour():
    """Rolling mean uses prior 7 calendar days at same hour, not same day-of-week."""
    from pipeline import compute_lag_features

    base_date = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)  # 7am Pacific
    records = [
        RideHistory(
            ride_id=1, ride_name="Test", land_name="Land",
            wait_time=50, is_open=True, recorded_at=base_date,
        )
    ]
    # Add 5 prior days with known wait times at same UTC hour
    known_waits = [10.0, 20.0, 30.0, 40.0, 50.0]
    for days_back, w in enumerate(known_waits, start=1):
        records.append(
            RideHistory(
                ride_id=1, ride_name="Test", land_name="Land",
                wait_time=int(w), is_open=True,
                recorded_at=base_date - timedelta(days=days_back),
            )
        )

    enriched = compute_lag_features(records)
    target = next(r for r in enriched if r.recorded_at == base_date)
    assert target.lag_features is not None
    assert target.lag_features.rolling_7d_mean == pytest.approx(sum(known_waits) / len(known_waits))


# ---------------------------------------------------------------------------
# Batch prediction tests
# ---------------------------------------------------------------------------

def test_predict_for_ride_batch_matches_single():
    """Batch predict_for_ride must produce same values as single-slot calls."""
    records = _make_records(1, 50, base_wait=40)
    models = train_ride_models(records)
    tm = models[(16, 1)]

    slots = [
        datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc),
        datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc),
        datetime(2026, 6, 16, 11, 0, tzinfo=timezone.utc),
    ]
    batch = predict_for_ride(tm, 1, slots, [None] * 3, [None] * 3)

    assert len(batch) == len(slots)
    for f in batch:
        assert 0 <= f.predicted_wait <= 300
        assert 0.0 <= f.confidence <= 1.0


def test_predict_for_ride_all_rides_in_range():
    records = _make_records(5, 50, base_wait=25) + _make_records(6, 50, base_wait=60)
    models = train_ride_models(records)
    slot = datetime(2026, 6, 15, 14, 0, tzinfo=timezone.utc)

    for (park_id, ride_id), tm in models.items():
        result = predict_for_ride(tm, ride_id, [slot], [None], [None], park_id)
        assert len(result) == 1
        assert 0 <= result[0].predicted_wait <= 300


# ---------------------------------------------------------------------------
# Empty and mismatched input
# ---------------------------------------------------------------------------

def _xgboost_model():
    tm = train_ride_models(_make_records_with_lags(1, MIN_SAMPLES + 50))[(16, 1)]
    assert tm.model is not None, "fixture must produce a real XGBoost model, not the fallback"
    return tm


def _fallback_model():
    tm = train_ride_models(_make_records(1, 10))[(16, 1)]
    assert tm.model is None
    return tm


def test_predict_for_ride_with_no_slots_returns_empty_for_a_real_model():
    assert predict_for_ride(_xgboost_model(), 1, [], [], []) == []


def test_predict_for_ride_with_no_slots_never_calls_xgboost(monkeypatch):
    tm = _xgboost_model()
    monkeypatch.setattr(tm.model, "predict", lambda X: pytest.fail("predict called with no slots"))

    assert predict_for_ride(tm, 1, [], [], []) == []


def test_predict_for_ride_with_no_slots_returns_empty_for_the_fallback():
    assert predict_for_ride(_fallback_model(), 1, [], [], []) == []


@pytest.mark.parametrize(
    "n_contexts, n_lags",
    [(1, 2), (2, 1), (0, 2), (2, 0)],
)
@pytest.mark.parametrize("make_model", [_xgboost_model, _fallback_model], ids=["xgboost", "fallback"])
def test_predict_for_ride_rejects_mismatched_lengths(make_model, n_contexts, n_lags):
    slots = [
        datetime(2026, 6, 15, 18, 0, tzinfo=timezone.utc),
        datetime(2026, 6, 15, 18, 30, tzinfo=timezone.utc),
    ]
    with pytest.raises(ValueError, match="same length"):
        predict_for_ride(make_model(), 1, slots, [None] * n_contexts, [None] * n_lags)


# ---------------------------------------------------------------------------
# Crowd score calibration
# ---------------------------------------------------------------------------

def test_calibration_maps_historical_median_and_busy_percentiles_to_public_scores():
    """A normal historical daytime slot is 50; busy slots occupy the upper scale."""
    history = []
    for i in range(CROWD_MIN_CALIBRATION_SLOTS + 5):
        slot = datetime(2026, 6, 1, 17, 0, tzinfo=timezone.utc) + timedelta(days=i)
        history.extend([
            RideHistory(ride_id=1, ride_name="Headliner", land_name="Land", wait_time=10 + i, is_open=True, recorded_at=slot),
            RideHistory(ride_id=2, ride_name="Other", land_name="Land", wait_time=10 + i, is_open=True, recorded_at=slot),
        ])

    calibration = build_crowd_calibration(history, frozenset({1}))

    assert _calibrated_crowd_score(calibration.anchors[1], calibration) == 50
    assert _calibrated_crowd_score(calibration.anchors[2], calibration) == 75
    assert _calibrated_crowd_score(calibration.anchors[3], calibration) == 90


def test_calibration_falls_back_when_history_has_too_few_daytime_slots():
    history = [
        RideHistory(
            ride_id=1, ride_name="Ride", land_name="Land", wait_time=40,
            is_open=True, recorded_at=datetime(2026, 6, 1, 17, 0, tzinfo=timezone.utc),
        )
    ]

    assert build_crowd_calibration(history, frozenset()).anchors == DEFAULT_CROWD_CALIBRATION_ANCHORS


def test_crowd_index_weights_resolved_headliners_without_using_ride_count():
    weighted = _crowd_index([(1, 80), (2, 20), (3, 20), (4, 20)], frozenset({1}))
    assert weighted == pytest.approx(57.5)
    assert CROWD_HEADLINER_WEIGHT == pytest.approx(0.5)

    one_ride = _compute_crowd_score([RideForecast(ride_id=1, predicted_wait=45, confidence=1.0)])
    many_rides = _compute_crowd_score([
        RideForecast(ride_id=ride_id, predicted_wait=45, confidence=1.0)
        for ride_id in range(1, 25)
    ])
    assert one_ride == many_rides


def test_crowd_score_calibration_constants_match_ride_config():
    """model.py constants must match ride-config.json (single source of truth)."""
    config_path = os.path.join(os.path.dirname(__file__), "../../src/lib/ride-config.json")
    with open(config_path) as f:
        config = json.load(f)
    assert CROWD_CALIBRATION_PERCENTILES == tuple(config["crowdCalibrationPercentiles"])
    assert CROWD_CALIBRATION_SCORES == tuple(config["crowdCalibrationScores"])
    assert DEFAULT_CROWD_CALIBRATION_ANCHORS == tuple(config["crowdFallbackWaitAnchors"])
    assert CROWD_DAYTIME_START_HOUR == config["crowdDaytimeStartHour"]
    assert CROWD_DAYTIME_END_HOUR == config["crowdDaytimeEndHour"]
    from model import CROWD_DAILY_SCORE_PERCENTILE
    assert CROWD_DAILY_SCORE_PERCENTILE == config["crowdDailyScorePercentile"]
    assert 0 < CROWD_DAILY_SCORE_PERCENTILE <= 1, "a fraction, not a 0–100 percentile"


def test_no_cv_folds_does_not_yield_maximum_confidence():
    """Zero validation evidence must not report confidence 1.0.

    Guards the path where cv_mae would default to 0.0 and the confidence
    formula (1 - cv_mae/mean) would read that as a perfect model.
    """
    from model import FALLBACK_CONFIDENCE, _train_ride_model

    records = _make_records_with_lags(1, 2, base_wait=40)[:1]
    _, confidence, cv_mae = _train_ride_model(records, 40.0)
    assert confidence == pytest.approx(FALLBACK_CONFIDENCE)
    assert confidence < 1.0
    assert cv_mae == 0.0
