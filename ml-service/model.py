import json
import logging
import os
from collections import defaultdict
from typing import Dict, List, Optional, Tuple, NamedTuple

import numpy as np
import xgboost as xgb
from datetime import datetime
from sklearn.model_selection import TimeSeriesSplit

import calendar_dates
from common import PARK_TZ, as_utc
from schemas import DateContext, LagFeatures, RideForecast, RideHistory
from weather import RAINY_PRECIP_MM

logger = logging.getLogger(__name__)

MIN_SAMPLES = 200  # rides with fewer training records fall back to hourly means
FALLBACK_CONFIDENCE = 0.3  # used whenever no walk-forward CV estimate exists
WALK_FORWARD_SPLITS = 4  # expanding-window CV folds; see _train_ride_model
HEADLINER_TOP_FRACTION = 0.25  # top quartile by mean wait when config lists none

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "../src/lib/ride-config.json")

def _load_config() -> dict:
    with open(_CONFIG_PATH) as f:
        return json.load(f)

_config = _load_config()
CROWD_CALIBRATION_PERCENTILES: tuple[float, ...] = tuple(_config["crowdCalibrationPercentiles"])
CROWD_CALIBRATION_SCORES: tuple[float, ...] = tuple(_config["crowdCalibrationScores"])
DEFAULT_CROWD_CALIBRATION_ANCHORS: tuple[float, ...] = tuple(_config["crowdFallbackWaitAnchors"])
CROWD_HEADLINER_WEIGHT: float = _config["crowdHeadlinerWeight"]
CROWD_DAYTIME_START_HOUR: int = _config["crowdDaytimeStartHour"]
CROWD_DAYTIME_END_HOUR: int = _config["crowdDaytimeEndHour"]
CROWD_MIN_CALIBRATION_SLOTS: int = _config["crowdMinCalibrationSlots"]
# Fraction (0–1] of a day's slot crowd scores at or below its published daily score.
CROWD_DAILY_SCORE_PERCENTILE: float = _config["crowdDailyScorePercentile"]
HEADLINER_RIDE_IDS: frozenset = frozenset(_config.get("headlinerRideIds", []))

# Canonical feature order — tests reference these names, not positional indices.
FEATURE_NAMES: List[str] = [
    # Time signals
    "hour", "weekday", "month", "is_weekend",
    # Date context
    "tier", "has_special_event", "is_holiday", "is_school_break",
    # Weather
    "temp_high", "temp_range", "is_rainy", "precip_mm", "is_extreme_heat",
    # Interaction terms
    "hour_x_weekday", "hour_x_weekend", "month_x_weekday", "month_x_school_break",
    # Lag features
    "lag_7d_wait", "lag_14d_wait", "rolling_7d_mean", "rolling_7d_std",
    # Cross-ride features
    "pct_rides_open", "is_headliner_open",
]


class TrainedModel(NamedTuple):
    model: Optional[xgb.XGBRegressor]  # None → use hour_means fallback
    confidence: float                   # 0–1 derived from CV MAE; 0.3 for fallback rides
    cv_mae_minutes: float               # walk-forward CV MAE in minutes; 0.0 for fallback
    hour_means: Dict[int, int]          # Pacific hour → mean wait (fallback lookup)
    global_mean: int                    # fallback when hour has no history


class CrowdCalibration(NamedTuple):
    """Historical wait-index anchors mapped to the public 0–100 score."""

    anchors: tuple[float, ...]


DEFAULT_CROWD_CALIBRATION = CrowdCalibration(DEFAULT_CROWD_CALIBRATION_ANCHORS)


def _park_time(dt: datetime) -> datetime:
    return as_utc(dt).astimezone(PARK_TZ)


NAN = float("nan")
EXTREME_HEAT_F = 95.0


def _known(value) -> float:
    """A context value as a feature: NaN when unknown, never a stand-in default."""
    return NAN if value is None else float(value)


def _extract_features(
    dt: datetime,
    context: Optional[DateContext] = None,
    lag: Optional[LagFeatures] = None,
) -> np.ndarray:
    """Build the canonical 23-feature vector for one (ride, slot) pair."""
    park_dt = _park_time(dt)
    hour = float(park_dt.hour)
    weekday = float(park_dt.weekday())
    month = float(park_dt.month)
    is_weekend = 1.0 if park_dt.weekday() >= 5 else 0.0

    context = context or DateContext()
    park_date = park_dt.date()
    tier = _known(context.tier)
    has_special_event = _known(context.has_special_event)
    is_holiday = 1.0 if calendar_dates.is_holiday(park_date) else 0.0
    is_school_break = 1.0 if calendar_dates.is_school_break(park_date) else 0.0

    temp_high = _known(context.temp_high)
    temp_range = temp_high - _known(context.temp_low)  # NaN when either is unknown
    precip_mm = _known(context.precip_mm)
    is_rainy = NAN if context.precip_mm is None else float(context.precip_mm >= RAINY_PRECIP_MM)
    is_extreme_heat = NAN if context.temp_high is None else float(context.temp_high > EXTREME_HEAT_F)

    lag = lag or LagFeatures()
    values = {
        "hour": hour,
        "weekday": weekday,
        "month": month,
        "is_weekend": is_weekend,
        "tier": tier,
        "has_special_event": has_special_event,
        "is_holiday": is_holiday,
        "is_school_break": is_school_break,
        "temp_high": temp_high,
        "temp_range": temp_range,
        "is_rainy": is_rainy,
        "precip_mm": precip_mm,
        "is_extreme_heat": is_extreme_heat,
        "hour_x_weekday": hour * weekday,
        "hour_x_weekend": hour * is_weekend,
        "month_x_weekday": month * weekday,
        "month_x_school_break": month * is_school_break,
        "lag_7d_wait": lag.lag_7d_wait,
        "lag_14d_wait": lag.lag_14d_wait,
        "rolling_7d_mean": lag.rolling_7d_mean,
        "rolling_7d_std": lag.rolling_7d_std,
        "pct_rides_open": lag.pct_rides_open,
        "is_headliner_open": lag.is_headliner_open,
    }
    return np.array([values[name] for name in FEATURE_NAMES], dtype=float)


_XGB_PARAMS = dict(
    n_estimators=100,
    max_depth=5,
    learning_rate=0.1,
    subsample=0.8,
    colsample_bytree=0.8,
    random_state=42,
    n_jobs=1,
)


def _build_matrix(recs: List[RideHistory]) -> Tuple[np.ndarray, np.ndarray]:
    X = np.array(
        [_extract_features(r.recorded_at, r.context, r.lag_features) for r in recs],
        dtype=float,
    )
    y = np.array([r.wait_time for r in recs], dtype=float)
    return X, y


def walk_forward_folds(n_samples: int, n_splits: int = WALK_FORWARD_SPLITS):
    """Yield (train_idx, val_idx) for an expanding-window walk-forward split.

    Fold k trains on everything before validation block k and validates on that
    block, so every validation set lies strictly in the future of its training
    set — and there are several of them. A single chronological 80/20 holdout
    gives that property exactly once, at one point in time, which makes its MAE
    hostage to whatever happened to be in the last 20% of the data.

    Returns [] when there are too few samples to form even one fold; callers
    must treat that as "no CV estimate available", not "zero error".
    """
    n_splits = min(n_splits, n_samples - 1)
    if n_splits < 1:
        return []
    return list(TimeSeriesSplit(n_splits=n_splits).split(np.arange(n_samples)))


def _train_ride_model(
    records: List[RideHistory],
    global_mean: float,
    cross_validate: bool = True,
) -> Tuple[xgb.XGBRegressor, float, float]:
    """Expanding-window walk-forward CV for honest MAE, then final fit on all data.

    Returns (model, confidence, cv_mae_minutes). cv_mae is the mean across folds.
    With cross_validate=False the folds are skipped (the backtest scores the
    model itself) and the result reports no CV evidence, exactly as when no
    fold is possible.
    """
    sorted_recs = sorted(records, key=lambda r: r.recorded_at)
    X_all, y_all = _build_matrix(sorted_recs)

    folds = walk_forward_folds(len(sorted_recs)) if cross_validate else []
    fold_maes: List[float] = []
    for train_idx, val_idx in folds:
        cv_model = xgb.XGBRegressor(**_XGB_PARAMS)
        cv_model.fit(X_all[train_idx], y_all[train_idx])
        fold_maes.append(
            float(np.mean(np.abs(cv_model.predict(X_all[val_idx]) - y_all[val_idx])))
        )
    final_model = xgb.XGBRegressor(**_XGB_PARAMS)
    final_model.fit(X_all, y_all)

    if not fold_maes:
        # No fold was possible, so there is no validation evidence at all.
        # Deriving confidence from cv_mae=0.0 would report 1.0 — maximum
        # confidence from zero validation — straight into the UI.
        return final_model, FALLBACK_CONFIDENCE, 0.0

    cv_mae = float(np.mean(fold_maes))
    denom = max(global_mean, 1.0)
    confidence = float(np.clip(1.0 - cv_mae / denom, 0.0, 1.0))
    return final_model, confidence, cv_mae


def resolve_headliner_ids(
    history: List[RideHistory],
    configured: frozenset = HEADLINER_RIDE_IDS,
) -> frozenset:
    """Headliner ride IDs, from config when set, otherwise the top quartile by mean wait.

    `headlinerRideIds` in ride-config.json is empty; without the fallback
    is_headliner_open would be a constant 0.0 for every training row.
    """
    if configured:
        return configured

    waits: Dict[int, List[float]] = {}
    for r in history:
        if r.is_open:
            waits.setdefault(r.ride_id, []).append(float(r.wait_time))
    if not waits:
        return frozenset()

    ranked = sorted(waits.items(), key=lambda kv: -float(np.mean(kv[1])))
    take = max(1, int(len(ranked) * HEADLINER_TOP_FRACTION))
    return frozenset(ride_id for ride_id, _ in ranked[:take])


def train_ride_models(
    rides: List[RideHistory],
    cross_validate: bool = True,
) -> Dict[Tuple[int, int], TrainedModel]:
    """Train one XGBRegressor per (park, ride). Low-sample rides use hourly means.

    cross_validate=False skips walk-forward CV (4 extra fits per ride); the
    final model is identical, but confidence falls back to FALLBACK_CONFIDENCE.
    """
    ride_groups: Dict[Tuple[int, int], List[RideHistory]] = {}
    for r in rides:
        if r.is_open:
            ride_groups.setdefault((r.park_id, r.ride_id), []).append(r)

    result: Dict[Tuple[int, int], TrainedModel] = {}
    for (park_id, ride_id), records in ride_groups.items():
        waits = [r.wait_time for r in records]
        global_mean = int(np.mean(waits)) if waits else 0
        by_hour: Dict[int, List[float]] = {}
        for r in records:
            by_hour.setdefault(_park_time(r.recorded_at).hour, []).append(r.wait_time)
        hour_means = {h: int(np.mean(v)) for h, v in by_hour.items()}

        if len(records) < MIN_SAMPLES:
            logger.info("Park %d ride %d: fallback (only %d samples, need %d)", park_id, ride_id, len(records), MIN_SAMPLES)
            result[(park_id, ride_id)] = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, hour_means, global_mean)
        else:
            model, confidence, cv_mae = _train_ride_model(records, float(global_mean), cross_validate)
            logger.info("Park %d ride %d: trained, CV MAE=%.1f min, confidence=%.2f", park_id, ride_id, cv_mae, confidence)
            result[(park_id, ride_id)] = TrainedModel(model, confidence, cv_mae, hour_means, global_mean)

    return result


def _crowd_index(
    waits_by_ride: list[tuple[int, float]],
    headliner_ids: frozenset = frozenset(),
) -> float:
    """A slot's wait index, with half the weight on the busiest rides.

    An arithmetic mean over every attraction makes a full park look quiet:
    capacity rides with naturally short lines swamp the headliners visitors use
    to judge crowding. The index therefore blends the all-ride mean with the
    mean of the dynamically resolved top-quartile headliners. It deliberately
    has no ride-count factor: partial model coverage is not evidence of a
    quieter park.
    """
    if not waits_by_ride:
        return 0.0

    all_waits = [max(0.0, wait) for _, wait in waits_by_ride]
    overall_mean = float(np.mean(all_waits))
    headliner_waits = [
        max(0.0, wait) for ride_id, wait in waits_by_ride if ride_id in headliner_ids
    ]
    if not headliner_waits:
        return overall_mean

    headliner_mean = float(np.mean(headliner_waits))
    return (1.0 - CROWD_HEADLINER_WEIGHT) * overall_mean + CROWD_HEADLINER_WEIGHT * headliner_mean


def build_crowd_calibration(
    history: List[RideHistory],
    headliner_ids: frozenset,
) -> CrowdCalibration:
    """Calibrate scores from observed daytime park demand in the training set.

    The 50th, 75th and 90th percentiles of historic daytime wait indices map to
    scores 50, 75 and 90. This makes the scale interpretable as relative park
    demand instead of requiring every ride to average an arbitrary 120 minutes
    before a day can score 100.
    """
    by_slot: dict[datetime, list[tuple[int, float]]] = defaultdict(list)
    for record in history:
        local_hour = _park_time(record.recorded_at).hour
        if (
            record.is_open
            and CROWD_DAYTIME_START_HOUR <= local_hour < CROWD_DAYTIME_END_HOUR
        ):
            by_slot[record.recorded_at].append((record.ride_id, float(record.wait_time)))

    indices = [
        _crowd_index(waits, headliner_ids)
        for waits in by_slot.values()
        if waits
    ]
    if len(indices) < CROWD_MIN_CALIBRATION_SLOTS:
        logger.warning(
            "Only %d daytime history slots available for crowd calibration; using fallback anchors",
            len(indices),
        )
        return DEFAULT_CROWD_CALIBRATION

    anchors = tuple(float(value) for value in np.percentile(indices, CROWD_CALIBRATION_PERCENTILES))
    return CrowdCalibration(anchors)


def _calibrated_crowd_score(index: float, calibration: CrowdCalibration) -> int:
    """Linearly interpolate a wait index through the calibrated score anchors."""
    if index <= 0:
        return 0

    # An all-zero low-percentile anchor is possible on very quiet days. Keep
    # the x-axis strictly increasing so interpolation remains well-defined.
    wait_anchors = [0.0]
    for anchor in calibration.anchors:
        wait_anchors.append(max(float(anchor), wait_anchors[-1] + 0.001))
    score_anchors = [0.0, *CROWD_CALIBRATION_SCORES]
    return int(np.clip(round(float(np.interp(index, wait_anchors, score_anchors))), 0, 100))


def _compute_crowd_score(
    forecasts: List[RideForecast],
    context: Optional[DateContext] = None,
    calibration: CrowdCalibration = DEFAULT_CROWD_CALIBRATION,
    headliner_ids: frozenset = HEADLINER_RIDE_IDS,
) -> int:
    """Map a weighted forecast wait index to an empirically calibrated score.

    Date context is already a per-ride model feature. Applying another ticket
    tier multiplier here double-counts it, so the parameter remains only for
    backward-compatible callers.
    """
    del context
    index = _crowd_index(
        [(forecast.ride_id, float(forecast.predicted_wait)) for forecast in forecasts],
        headliner_ids,
    )
    return _calibrated_crowd_score(index, calibration)


def predict_for_ride(
    tm: TrainedModel,
    ride_id: int,
    slots: List[datetime],
    contexts: List[Optional[DateContext]],
    lag_features_list: List[Optional[LagFeatures]],
    park_id: int = 16,
) -> List[RideForecast]:
    """Batch-predict all slots for one ride with a single XGBoost call.

    An empty `slots` returns []: XGBoost reads a (0,)-shaped array as one column
    and rejects it ("1 vs. 23").
    """
    if not (len(slots) == len(contexts) == len(lag_features_list)):
        # zip() would silently truncate to the shortest list and return fewer
        # forecasts than slots, misaligning every caller that zips them back.
        raise ValueError(
            f"slots, contexts and lag_features_list must be the same length; "
            f"got {len(slots)}, {len(contexts)}, {len(lag_features_list)}"
        )
    if not slots:
        return []
    if tm.model is None:
        return [
            RideForecast(
                ride_id=ride_id, park_id=park_id,
                predicted_wait=max(0, tm.hour_means.get(_park_time(slot).hour, tm.global_mean)),
                confidence=tm.confidence,
            )
            for slot in slots
        ]

    X = np.array(
        [
            _extract_features(slot, ctx, lag)
            for slot, ctx, lag in zip(slots, contexts, lag_features_list)
        ],
        dtype=float,
    )
    preds = np.clip(tm.model.predict(X), 0, 300).astype(int)
    return [
        RideForecast(ride_id=ride_id, park_id=park_id, predicted_wait=int(p), confidence=tm.confidence)
        for p in preds
    ]
