"""Per-ride wait models and the crowd score.

Features come from features.py, the one builder shared by training, serving
and the backtest. Each ride gets an XGBRegressor fitted on its expanded
training rows (every open hour at every TRAINING_HORIZONS entry); a ride with
fewer than MIN_SAMPLES open hours falls back to its hourly means. Everything
per-hour (sample counts, hourly means, headliners, crowd calibration) comes
from the unexpanded hourly waits, so the horizon expansion never multiplies
them.
"""

import json
import logging
import os
from collections import defaultdict
from datetime import date
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

import numpy as np
import xgboost as xgb

from features import FEATURE_NAMES, HourlyWaits, TrainingSet, WaitGrid, issue_date_folds
from schemas import DateContext, RideForecast

logger = logging.getLogger(__name__)

MIN_SAMPLES = 200  # rides with fewer open training hours fall back to hourly means
FALLBACK_CONFIDENCE = 0.3  # used whenever no walk-forward CV estimate exists
WALK_FORWARD_SPLITS = 4  # issue-date CV folds; see features.issue_date_folds
HEADLINER_TOP_FRACTION = 0.25  # top quartile by mean wait when config lists none
MAX_PREDICTED_WAIT = 300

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

class TrainedModel(NamedTuple):
    model: Optional[xgb.XGBRegressor]  # None → use hour_means fallback
    confidence: float                   # 0–1 derived from CV MAE; 0.3 for fallback rides
    cv_mae_minutes: float               # issue-date CV MAE in minutes; 0.0 for fallback
    hour_means: Dict[int, int]          # Pacific hour → mean open wait (fallback lookup)
    global_mean: int                    # fallback when hour has no history


class CrowdCalibration(NamedTuple):
    """Historical wait-index anchors mapped to the public 0–100 score."""

    anchors: tuple[float, ...]


DEFAULT_CROWD_CALIBRATION = CrowdCalibration(DEFAULT_CROWD_CALIBRATION_ANCHORS)


_XGB_PARAMS = dict(
    n_estimators=100,
    max_depth=5,
    learning_rate=0.1,
    subsample=0.8,
    colsample_bytree=0.8,
    random_state=42,
    n_jobs=1,
)


def _fit(X: np.ndarray, y: np.ndarray) -> xgb.XGBRegressor:
    model = xgb.XGBRegressor(**_XGB_PARAMS)
    model.fit(X, y)
    return model


def _hour_stats(hours: np.ndarray) -> tuple[int, Dict[int, int], int]:
    """(open-hour count, Pacific hour -> mean, overall mean) of one ride's (days × 24) waits."""
    known = ~np.isnan(hours)
    count = int(known.sum())
    if count == 0:
        return 0, {}, 0
    hour_means = {
        h: int(np.mean(hours[known[:, h], h]))
        for h in range(hours.shape[1])
        if known[:, h].any()
    }
    return count, hour_means, int(np.mean(hours[known]))


def _train_ride_model(
    training: TrainingSet,
    rows: slice,
    global_mean: float,
    cross_validate: bool = True,
) -> Tuple[xgb.XGBRegressor, float, float]:
    """Issue-date walk-forward CV for an honest MAE, then a final fit on every row.

    Returns (model, confidence, cv_mae_minutes); cv_mae is the mean across
    folds. With cross_validate=False, or when no fold is possible, the result
    reports no CV evidence: FALLBACK_CONFIDENCE and 0.0.
    """
    X, y = training.X[rows], training.y[rows]
    folds = issue_date_folds(training.rows.target_day[rows], training.rows.issue_day[rows], WALK_FORWARD_SPLITS) if cross_validate else []
    fold_maes = [
        float(np.mean(np.abs(_fit(X[train], y[train]).predict(X[val]) - y[val])))
        for train, val in folds
    ]
    final_model = _fit(X, y)
    if not fold_maes:
        # No validation evidence at all. Deriving confidence from cv_mae=0.0
        # would report 1.0, maximum confidence from nothing, into the UI.
        return final_model, FALLBACK_CONFIDENCE, 0.0
    cv_mae = float(np.mean(fold_maes))
    confidence = float(np.clip(1.0 - cv_mae / max(global_mean, 1.0), 0.0, 1.0))
    return final_model, confidence, cv_mae


def train_ride_models(
    grid: WaitGrid,
    training: TrainingSet,
    before_day: int,
    ride_keys: Optional[Iterable[Tuple[int, int]]] = None,
    cross_validate: bool = True,
) -> Dict[Tuple[int, int], TrainedModel]:
    """One model per (park, ride) from training rows with a target day before `before_day`.

    `ride_keys` defaults to every ride in the grid; a ride with no open hour
    before `before_day` gets no model. MIN_SAMPLES counts open hours, not
    expanded rows.
    """
    keys = sorted(ride_keys) if ride_keys is not None else list(grid.ride_keys)
    result: Dict[Tuple[int, int], TrainedModel] = {}
    for key in keys:
        i = grid.ride_index.get(key)
        if i is None:
            continue
        count, hour_means, global_mean = _hour_stats(grid.values[i, :max(0, before_day), :])
        if count == 0:
            continue
        park_id, ride_id = key
        if count < MIN_SAMPLES:
            logger.info("Park %d ride %d: fallback (only %d open hours, need %d)", park_id, ride_id, count, MIN_SAMPLES)
            result[key] = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, hour_means, global_mean)
            continue
        model, confidence, cv_mae = _train_ride_model(training, training.ride_slice(i, before_day), float(global_mean), cross_validate)
        logger.info("Park %d ride %d: trained, CV MAE=%.1f min, confidence=%.2f", park_id, ride_id, cv_mae, confidence)
        result[key] = TrainedModel(model, confidence, cv_mae, hour_means, global_mean)
    return result


def predict_waits(tm: TrainedModel, X: np.ndarray, hours: np.ndarray) -> np.ndarray:
    """Predicted wait (int minutes, 0–MAX_PREDICTED_WAIT) per row of X."""
    if len(X) != len(hours):
        raise ValueError(f"X has {len(X)} rows but hours has {len(hours)}")
    if len(X) == 0:
        return np.empty(0, dtype=int)
    if tm.model is None:
        return np.array([max(0, tm.hour_means.get(int(h), tm.global_mean)) for h in hours], dtype=int)
    if X.shape[1] != len(FEATURE_NAMES):
        raise ValueError(f"X has {X.shape[1]} columns, expected {len(FEATURE_NAMES)}")
    # Round, never truncate: astype(int) alone would bias every forecast about half a minute low.
    return np.rint(np.clip(tm.model.predict(X), 0, MAX_PREDICTED_WAIT)).astype(int)


def resolve_headliner_ids(
    waits: HourlyWaits,
    configured: frozenset = HEADLINER_RIDE_IDS,
) -> frozenset:
    """Headliner ride IDs, from config when set, otherwise the top quartile by mean open hourly wait.

    `headlinerRideIds` in ride-config.json is empty; without the fallback the
    crowd index would have no headliner half.
    """
    if configured:
        return configured
    by_ride: Dict[int, List[float]] = defaultdict(list)
    for (_, ride_id, _, _), wait in waits.items():
        by_ride[ride_id].append(wait.avg_wait)
    if not by_ride:
        return frozenset()
    ranked = sorted(by_ride.items(), key=lambda kv: (-float(np.mean(kv[1])), kv[0]))
    take = max(1, int(len(ranked) * HEADLINER_TOP_FRACTION))
    return frozenset(ride_id for ride_id, _ in ranked[:take])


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
    waits: HourlyWaits,
    headliner_ids: frozenset,
) -> CrowdCalibration:
    """Calibrate scores from observed daytime park demand in the training hours.

    Each (park date, hour) of daytime open waits is one wait index; their
    CROWD_CALIBRATION_PERCENTILES map to CROWD_CALIBRATION_SCORES. Pass one
    park's waits: the score is relative to that park's own demand.
    """
    by_hour: dict[tuple[date, int], list[tuple[int, float]]] = defaultdict(list)
    for (_, ride_id, day, hour), wait in waits.items():
        if CROWD_DAYTIME_START_HOUR <= hour < CROWD_DAYTIME_END_HOUR:
            by_hour[(day, hour)].append((ride_id, wait.avg_wait))
    indices = [_crowd_index(values, headliner_ids) for values in by_hour.values() if values]
    if len(indices) < CROWD_MIN_CALIBRATION_SLOTS:
        logger.warning(
            "Only %d daytime history hours available for crowd calibration; using fallback anchors",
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
