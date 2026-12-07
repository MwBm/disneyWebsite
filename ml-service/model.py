"""The wait model and the crowd score.

Features come from features.py, the one builder shared by training, serving
and the backtest. One LightGBM model is fitted on every ride's expanded
training rows (every open hour at every TRAINING_HORIZONS entry), with the
ride and its park as categorical columns; a ride with fewer than MIN_SAMPLES
open hours falls back to its hourly means. When the latest issue-date CV
fold shows the model losing to the seasonal-naive baseline by more than
GUARD_RATIO over every boosted ride, the runtime guard trips and those rides
publish the baseline instead (P6). Everything
per-hour (sample counts, hourly means, headliners, crowd calibration) comes
from the unexpanded hourly waits, so the horizon expansion never multiplies
them.
"""

import json
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

import numpy as np
import lightgbm as lgb

from features import FEATURE_NAMES, HourlyWaits, TrainingSet, WaitGrid, issue_date_folds
from schemas import DateContext, RideForecast

logger = logging.getLogger(__name__)

MIN_SAMPLES = 200  # rides with fewer open training hours fall back to hourly means
FALLBACK_CONFIDENCE = 0.3  # used whenever no walk-forward CV estimate exists
WALK_FORWARD_SPLITS = 4  # issue-date CV folds; see features.issue_date_folds
HEADLINER_TOP_FRACTION = 0.25  # top quartile by mean wait when config lists none
MAX_PREDICTED_WAIT = 300
# The runtime guard (P6): if, on the latest CV fold, the model's MAE over every
# boosted ride exceeds GUARD_RATIO × the seasonal-naive baseline's MAE on the
# same rows (at least GUARD_MIN_ROWS of them), every boosted ride publishes the
# baseline. 1.05 is the "no worse than the baseline" acceptance margin; never
# loosen it to keep a model. Model-wide, not per ride: see runbook-ml-service.
GUARD_RATIO = 1.05
GUARD_MIN_ROWS = 200
SEASONAL_NAIVE_COLUMN = FEATURE_NAMES.index("seasonal_naive")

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
    model: Optional["RideModel"]       # None → guarded, or the hour_means fallback
    confidence: float                   # 0–1 derived from CV MAE; 0.3 for fallback rides
    cv_mae_minutes: float               # issue-date CV MAE in minutes (the baseline's when guarded); 0.0 for fallback
    hour_means: Dict[int, int]          # Pacific hour → mean open wait (fallback lookup)
    global_mean: int                    # fallback when hour has no history
    guarded: bool = False               # True → the guard tripped: publish the seasonal_naive column


class CrowdCalibration(NamedTuple):
    """Historical wait-index anchors mapped to the public 0–100 score."""

    anchors: tuple[float, ...]


DEFAULT_CROWD_CALIBRATION = CrowdCalibration(DEFAULT_CROWD_CALIBRATION_ANCHORS)


# One model over every ride (P5): the ride and its park are categorical
# columns, so sparse rides borrow strength from the rest. L1 because the error
# reported everywhere is MAE. deterministic + a fixed thread count make a rerun
# on the same data give the same forecasts.
LGB_THREADS = 4  # GitHub's ubuntu-latest runners have 4 vCPUs
LGB_ROUNDS = 400
_LGB_PARAMS = dict(
    objective="l1",
    learning_rate=0.05,
    num_leaves=63,
    min_data_in_leaf=200,
    feature_fraction=0.8,
    bagging_fraction=0.8,
    bagging_freq=1,
    lambda_l2=1.0,
    cat_smooth=10,
    seed=42,
    deterministic=True,
    force_row_wise=True,
    num_threads=LGB_THREADS,
    verbose=-1,
)
RIDE_COLUMNS = ["park_id", "ride_code"]
MODEL_COLUMNS = FEATURE_NAMES + RIDE_COLUMNS


def with_ride_columns(X: np.ndarray, grid: WaitGrid, ride_idx: np.ndarray) -> np.ndarray:
    """X with each row's park id and ride code (its index in grid.ride_keys) appended.

    The code, not the queue-times ride id, keeps the same ride id in two parks
    apart. It is only meaningful within one grid, which is all a model lives in.
    """
    park_ids = np.array([park_id for park_id, _ in grid.ride_keys], dtype=np.float32)
    ride_idx = np.asarray(ride_idx)
    return np.hstack([X, park_ids[ride_idx][:, None], ride_idx.astype(np.float32)[:, None]]).astype(np.float32, copy=False)


def _fit(X: np.ndarray, y: np.ndarray) -> lgb.Booster:
    data = lgb.Dataset(X, y, feature_name=MODEL_COLUMNS, categorical_feature=RIDE_COLUMNS, free_raw_data=True)
    return lgb.train(_LGB_PARAMS, data, num_boost_round=LGB_ROUNDS)


class RideModel:
    """The global model as one ride sees it: predict() takes FEATURE_NAMES columns."""

    def __init__(self, booster: lgb.Booster, grid: WaitGrid, ride_idx: int):
        self.booster = booster
        self.grid = grid
        self.ride_idx = ride_idx

    def predict(self, X: np.ndarray) -> np.ndarray:
        return self.booster.predict(with_ride_columns(X, self.grid, np.full(len(X), self.ride_idx)))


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


@dataclass
class PairedErrors:
    """Absolute-error sums of the model and the seasonal-naive baseline over the same rows."""

    rows: int = 0
    model_error: float = 0.0
    baseline_error: float = 0.0

    def add(self, model_errors: np.ndarray, baseline_errors: np.ndarray) -> None:
        self.rows += len(model_errors)
        self.model_error += float(model_errors.sum())
        self.baseline_error += float(baseline_errors.sum())

    @property
    def model_mae(self) -> float:
        return self.model_error / self.rows if self.rows else 0.0

    @property
    def baseline_mae(self) -> float:
        return self.baseline_error / self.rows if self.rows else 0.0

    @property
    def ratio(self) -> Optional[float]:
        """Model MAE / baseline MAE; None when the baseline is perfect (or there are no rows)."""
        return self.model_error / self.baseline_error if self.baseline_error > 0 else None

    def tripped(self) -> bool:
        """The model loses to the baseline by more than GUARD_RATIO, on enough rows to judge."""
        return self.rows >= GUARD_MIN_ROWS and self.model_error > GUARD_RATIO * self.baseline_error

    def as_metrics(self) -> dict:
        """The guard's state for ModelRun.metrics, recorded every night, tripped or not."""
        return {
            "rows": self.rows,
            "modelMae": round(self.model_mae, 3),
            "baselineMae": round(self.baseline_mae, 3),
            "ratio": None if self.ratio is None else round(self.ratio, 4),
            "limit": GUARD_RATIO,
            "tripped": self.tripped(),
        }


class CvEvidence(NamedTuple):
    fold_maes: Dict[int, List[float]]          # ride code -> the model's MAE in each fold that validates it
    last_fold: PairedErrors                    # every boosted ride's paired rows in the latest fold: the guard
    last_fold_by_ride: Dict[int, PairedErrors]  # the same rows per ride code: a guarded ride's confidence


def _cross_validate(
    X: np.ndarray, y: np.ndarray, ride_code: np.ndarray, target_day: np.ndarray, issue_day: np.ndarray,
) -> Optional[CvEvidence]:
    """Issue-date walk-forward CV of the global model; None when no fold is possible.

    Each ride's fold MAEs cover all its validation rows. The guard's paired
    errors come from the latest fold only, over the rows with a baseline: it
    is trained on the most history and validated on the most recent regime.
    Pooling earlier folds, or judging each ride on its own, tripped on healthy
    models and cost accuracy (runbook-ml-service, Runtime guard).
    """
    folds = issue_date_folds(target_day, issue_day, WALK_FORWARD_SPLITS)
    if not folds:
        return None
    fold_maes: Dict[int, List[float]] = defaultdict(list)
    last_fold = PairedErrors()
    last_fold_by_ride: Dict[int, PairedErrors] = defaultdict(PairedErrors)
    for k, (train, val) in enumerate(folds):
        errors = np.abs(_fit(X[train], y[train]).predict(X[val]) - y[val])
        codes = ride_code[val]
        for code in np.unique(codes):
            fold_maes[int(code)].append(float(errors[codes == code].mean()))
        if k == len(folds) - 1:
            baseline_errors = np.abs(X[val, SEASONAL_NAIVE_COLUMN] - y[val])
            paired = ~np.isnan(baseline_errors)
            last_fold.add(errors[paired], baseline_errors[paired])
            for code in np.unique(codes[paired]):
                mine = paired & (codes == code)
                last_fold_by_ride[int(code)].add(errors[mine], baseline_errors[mine])
    return CvEvidence(dict(fold_maes), last_fold, dict(last_fold_by_ride))


class TrainedRides(NamedTuple):
    models: Dict[Tuple[int, int], TrainedModel]
    guard: Optional[PairedErrors]  # the latest fold's model vs baseline over every boosted ride; None without CV evidence


def _confidence(fold_maes: List[float], global_mean: float) -> Tuple[float, float]:
    """(confidence, cv_mae_minutes); no validation evidence gives FALLBACK_CONFIDENCE, never 1.0."""
    if not fold_maes:
        # Deriving confidence from cv_mae=0.0 would report 1.0, maximum
        # confidence from nothing, into the UI.
        return FALLBACK_CONFIDENCE, 0.0
    cv_mae = float(np.mean(fold_maes))
    return float(np.clip(1.0 - cv_mae / max(global_mean, 1.0), 0.0, 1.0)), cv_mae


def train_ride_models(
    grid: WaitGrid,
    training: TrainingSet,
    before_day: int,
    ride_keys: Optional[Iterable[Tuple[int, int]]] = None,
    cross_validate: bool = True,
) -> TrainedRides:
    """One global model over every ride, from training rows with a target day before `before_day`.

    `ride_keys` defaults to every ride in the grid; a ride with no open hour
    before `before_day` gets no model, and a ride with fewer than MIN_SAMPLES
    open hours (not expanded rows) gets its hourly means. The others share one
    LightGBM model, each seen through a RideModel. cv_mae_minutes is the
    ride's mean MAE across the issue-date folds that validate it.

    With cross_validate, TrainedRides.guard is the latest fold's paired model
    and baseline errors over every boosted ride. If it trips, every boosted
    ride is guarded instead: no RideModel, and its confidence and cv_mae come
    from its own baseline MAE on that fold. Fallback rides are never guarded,
    and without cross_validate there is no guard.
    """
    keys = sorted(ride_keys) if ride_keys is not None else list(grid.ride_keys)
    result: Dict[Tuple[int, int], TrainedModel] = {}
    modeled: List[Tuple[Tuple[int, int], int, Dict[int, int], int]] = []
    for key in keys:
        i = grid.ride_index.get(key)
        if i is None:
            continue
        count, hour_means, global_mean = _hour_stats(grid.values[i, :max(0, before_day), :])
        if count == 0:
            continue
        if count < MIN_SAMPLES:
            logger.info("Park %d ride %d: fallback (only %d open hours, need %d)", *key, count, MIN_SAMPLES)
            result[key] = TrainedModel(None, FALLBACK_CONFIDENCE, 0.0, hour_means, global_mean)
            continue
        modeled.append((key, i, hour_means, global_mean))
    if not modeled:
        return TrainedRides(result, None)

    index = np.concatenate([np.arange(s.start, s.stop) for s in (training.ride_slice(i, before_day) for _, i, _, _ in modeled)])
    ride_code = training.rows.ride_idx[index]
    X = with_ride_columns(training.X[index], grid, ride_code)
    y = training.y[index]
    evidence = (
        _cross_validate(X, y, ride_code, training.rows.target_day[index], training.rows.issue_day[index])
        if cross_validate else None
    )
    guard = evidence.last_fold if evidence is not None else None
    tripped = guard is not None and guard.tripped()
    if tripped:
        logger.warning(
            "Runtime guard tripped: model MAE %.2f > %.2f × baseline MAE %.2f over %d latest-fold CV rows; "
            "all %d boosted rides publish the seasonal-naive baseline",
            guard.model_mae, GUARD_RATIO, guard.baseline_mae, guard.rows, len(modeled),
        )
    elif guard is not None:
        logger.info("Runtime guard: model/baseline MAE ratio %s over %d latest-fold CV rows (limit %.2f)",
                    "n/a" if guard.ratio is None else f"{guard.ratio:.3f}", guard.rows, GUARD_RATIO)
    booster = _fit(X, y)
    for key, i, hour_means, global_mean in modeled:
        if tripped:
            own = evidence.last_fold_by_ride.get(i)
            confidence, cv_mae = _confidence([own.baseline_mae] if own is not None else [], float(global_mean))
            result[key] = TrainedModel(None, confidence, cv_mae, hour_means, global_mean, guarded=True)
            continue
        confidence, cv_mae = _confidence(evidence.fold_maes.get(i, []) if evidence is not None else [], float(global_mean))
        logger.info("Park %d ride %d: trained, CV MAE=%.1f min, confidence=%.2f", *key, cv_mae, confidence)
        result[key] = TrainedModel(RideModel(booster, grid, i), confidence, cv_mae, hour_means, global_mean)
    return TrainedRides(result, guard)


def predict_waits(tm: TrainedModel, X: np.ndarray, hours: np.ndarray) -> np.ndarray:
    """Predicted wait (int minutes, 0–MAX_PREDICTED_WAIT) per row of X."""
    if len(X) != len(hours):
        raise ValueError(f"X has {len(X)} rows but hours has {len(hours)}")
    if len(X) == 0:
        return np.empty(0, dtype=int)
    fallback = np.array([max(0, tm.hour_means.get(int(h), tm.global_mean)) for h in hours], dtype=int)
    if tm.model is None and not tm.guarded:
        return fallback
    if X.shape[1] != len(FEATURE_NAMES):
        raise ValueError(f"X has {X.shape[1]} columns, expected {len(FEATURE_NAMES)}")
    if tm.guarded:
        # The baseline, or the hour mean where the ride has no history in its window.
        baseline = X[:, SEASONAL_NAIVE_COLUMN]
        raw = np.where(np.isnan(baseline), fallback, baseline)
    else:
        raw = tm.model.predict(X)
    # Round, never truncate: astype(int) alone would bias every forecast about half a minute low.
    return np.rint(np.clip(raw, 0, MAX_PREDICTED_WAIT)).astype(int)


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
