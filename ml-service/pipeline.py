"""Training-data loading, forecasting and forecast writing.

Owned by train.py, the only job that writes DailyForecast rows. Every input is
the HourlyWait view (open-hour means, raw and archived alike); features come
from features.py, the one builder shared with the backtest.
"""

import logging
import json
import time as clock
import uuid
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable

import numpy as np

from common import PARK_TZ, WINDOW_MINUTES, RideDaySummary, as_utc, forecast_date, park_date_key, park_hour, ride_day_summaries
from model import (
    CROWD_CALIBRATION_PERCENTILES,
    CROWD_DAILY_SCORE_PERCENTILE,
    PairedErrors,
    _compute_crowd_score,
    build_crowd_calibration,
    predict_waits,
    resolve_headliner_ids,
    train_ride_models,
)
from baseline import (
    BASELINE_FEATURE_VERSION,
    BASELINE_LOOKBACK_DAYS,
    BASELINE_VERSION,
    baseline_ride_day_rows,
    issue_date_of,
)
from date_context import (
    SERVING_COVERAGE_DAYS,
    context_as_of,
    context_coverage,
    coverage_shortfalls,
    with_weather,
)
from features import (
    FEATURE_LOOKBACK_DAYS,
    ContextFor,
    HourlyWaits,
    WaitGrid,
    build_training_set,
    feature_matrix,
    fetch_hourly_waits,
    serving_rows,
)
from schemas import DateContext, RideForecast
from weather import Weather, fetch_weather_observations

logger = logging.getLogger(__name__)

FORECAST_SLOTS_PER_DAY = 24 * 60 // WINDOW_MINUTES
MODEL_VERSION = "lightgbm-global-v5"
# v3: issue-date features (lags read only days before the issue date, horizon
# rows, seasonal-naive feature), hourly open-only training rows from HourlyWait.
# v4: the four interaction terms removed (P4 backtest: no worse, −0.01 min
# hourly_open across horizons; trees find interactions themselves).
# v5: horizon_days removed. With one model over every ride it learned "28 days
# ahead means waits will have risen" from rows straddling a level change, and
# the lags' own ages already tell it how stale they are (P5).
FEATURE_VERSION = "issue-date-hourly-v5"
EVALUATION_HORIZONS = {
    0: "same_day",
    1: "1_day",
    3: "3_days",
    7: "7_days",
    14: "14_days",
    28: "28_days",
}

# Midnight–7:59 AM Pacific has little useful signal; no slot is forecast then.
PARK_CLOSED_LOCAL_HOURS = frozenset(range(0, 8))
_CONFIG_PATH = Path(__file__).resolve().parent / "../src/lib/ride-config.json"


def _load_config(config_path: Path = _CONFIG_PATH) -> dict:
    with config_path.open() as f:
        return json.load(f)


def load_excluded_rides(
    config_path: Path = _CONFIG_PATH,
) -> tuple[frozenset[tuple[int, int]], frozenset[tuple[int, str]]]:
    """Read the shared collection exclusions as park-scoped IDs and names."""
    config = _load_config(config_path)
    return (
        frozenset(
            (int(park["id"]), int(ride_id))
            for park in config["parks"]
            for ride_id in park["excludedRideIds"]
        ),
        frozenset(
            (int(park["id"]), str(ride_name))
            for park in config["parks"]
            for ride_name in park.get("excludedRideNames", [])
        ),
    )


EXCLUDED_RIDE_KEYS, EXCLUDED_RIDE_NAMES = load_excluded_rides()


def parse_stale_ride_days(config: dict) -> int:
    """`staleRideDays` from ride-config.json, which must be a positive whole number of days."""
    value = config.get("staleRideDays")
    # bool is an int subclass, so `true` would otherwise read as one day.
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"ride-config.json staleRideDays must be a positive integer, got {value!r}")
    return value


STALE_RIDE_DAYS = parse_stale_ride_days(_load_config())


def active_ride_keys(
    waits: HourlyWaits,
    now: datetime,
    stale_days: int = STALE_RIDE_DAYS,
) -> frozenset[tuple[int, int]]:
    """(park_id, ride_id) pairs with an open hour starting in the last `stale_days` days.

    The cutoff is inclusive and only hours that started before `now` count.
    Closed hours are not in HourlyWaits at all: queue-times keeps listing a
    ride through a months-long refurbishment, reporting it closed. A ride
    outside this set gets no forecast, stays inactive in RideCatalog and is
    left out of the crowd score.
    """
    now = as_utc(now)
    cutoff = now - timedelta(days=stale_days)
    return frozenset(
        (park_id, ride_id)
        for park_id, ride_id, day, hour in waits
        if cutoff <= datetime.combine(day, time(hour), tzinfo=PARK_TZ) <= now
    )


def build_forecast_slots(now: datetime, days: int = 1) -> list[datetime]:
    """Build future 30-minute slots for `days` Pacific calendar days starting today.

    Returns [] when `days` is 1 and no open slot is left today (after 11:30 PM
    Pacific). Callers must handle that; see generate_forecasts.
    """
    now = as_utc(now)
    park_midnight = now.astimezone(PARK_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    slots: list[datetime] = []
    for day_offset in range(days):
        local_day = park_midnight + timedelta(days=day_offset)
        for i in range(FORECAST_SLOTS_PER_DAY):
            local_slot = local_day + timedelta(minutes=i * WINDOW_MINUTES)
            if local_slot.hour in PARK_CLOSED_LOCAL_HOURS:
                continue
            slot = local_slot.astimezone(timezone.utc)
            if slot >= now:
                slots.append(slot)
    return slots


# Latest name per ride across both tables; five rides have been renamed.
RIDE_NAMES_SQL = """
    SELECT DISTINCT ON ("parkId", "rideId") "parkId", "rideId", "rideName", "landName"
    FROM (
        SELECT "parkId", "rideId", "rideName", "landName", "windowedAt" AS seen_at FROM "WaitTimeRecord"
        UNION ALL
        SELECT "parkId", "rideId", "rideName", "landName", date + make_interval(hours => hour) FROM "HourlyWaitSummary"
    ) AS sightings
    ORDER BY "parkId", "rideId", seen_at DESC
"""


def fetch_ride_names(conn) -> dict[tuple[int, int], tuple[str, str]]:
    """(parkId, rideId) -> (rideName, landName), using the newest sighting."""
    with conn.cursor() as cur:
        cur.execute(RIDE_NAMES_SQL)
        return {
            (park_id, ride_id): (ride_name, land_name)
            for park_id, ride_id, ride_name, land_name in cur.fetchall()
        }


def is_excluded(park_id: int, ride_id: int, names: dict[tuple[int, int], tuple[str, str]]) -> bool:
    """True for a ride ride-config.json excludes from collection, by ID or by its newest name."""
    name = names.get((park_id, ride_id), ("", ""))[0]
    return (park_id, ride_id) in EXCLUDED_RIDE_KEYS or (park_id, name) in EXCLUDED_RIDE_NAMES


def load_hourly_history(conn) -> tuple[HourlyWaits, dict[tuple[int, int], tuple[str, str]]]:
    """Every open hour from HourlyWait, without excluded rides, and the rides' names.

    The caller's transaction must be REPEATABLE READ (generate_forecasts sets
    it), so the names and the waits come from the same snapshot.
    """
    names = fetch_ride_names(conn)
    waits = {
        key: wait for key, wait in fetch_hourly_waits(conn).items()
        if not is_excluded(key[0], key[1], names)
    }
    logger.info("Loaded %d open hours for %d rides", len(waits), len({(p, r) for p, r, _, _ in waits}))
    return waits, names


def fetch_date_contexts(
    conn,
    park_dates: list[tuple[int, datetime]],
) -> dict[tuple[int, str], DateContext]:
    """Stored contexts keyed by the park and Pacific-local date they describe.

    A row means the schedule was read for that date, so a NULL specialEvent is
    a known "no event"; a date without a row is absent here and stays unknown.
    The weather is what the sync stored: a forecast, or climatology beyond 16
    days, or, for rows synced before Dec 2026, whatever the last sync wrote.
    """
    unique_strs = list({park_date_key(d) for _, d in park_dates})
    park_ids = list({park_id for park_id, _ in park_dates})
    if not unique_strs or not park_ids:
        return {}
    sql = """
        SELECT "parkId", date::date, tier, "specialEvent", "tempHigh", "tempLow", "precipMm"
        FROM "DateContext"
        WHERE date::date = ANY(%s)
          AND "parkId" = ANY(%s)
    """
    result: dict[tuple[int, str], DateContext] = {}
    with conn.cursor() as cur:
        cur.execute(sql, (unique_strs, park_ids))
        for park_id, date_value, tier, special_event, temp_high, temp_low, precip_mm in cur.fetchall():
            result[(park_id, date_value.strftime("%Y-%m-%d"))] = DateContext(
                tier=tier,
                has_special_event=special_event is not None,
                temp_high=_optional_float(temp_high),
                temp_low=_optional_float(temp_low),
                precip_mm=_optional_float(precip_mm),
            )
    return result


def _optional_float(value) -> float | None:
    return None if value is None else float(value)


def fetch_day_contexts(conn, park_ids: Iterable[int], days: Iterable[date]) -> dict[tuple[int, str], DateContext]:
    """Stored DateContext rows for every park × park date given (see fetch_date_contexts)."""
    park_ids, days = sorted(set(park_ids)), sorted(set(days))
    if not park_ids or not days:
        return {}
    return fetch_date_contexts(
        conn, [(park_id, datetime.combine(day, time(12), tzinfo=PARK_TZ)) for day in days for park_id in park_ids],
    )


def as_of_context_for(
    stored: dict[tuple[int, str], DateContext],
    observed: dict[date, Weather],
    use_weather: bool = True,
) -> ContextFor:
    """What a run issued on the issue date could know about a target day (context_as_of).

    Training rows and every backtest row use this: the stored tier and event,
    observed weather standing in for the forecast up to 16 days ahead, and
    climatology beyond. use_weather=False makes weather unknown (the ablation).
    """
    def context_for(park_id: int, target: date, issue: date) -> DateContext:
        context = context_as_of(stored.get((park_id, target.isoformat())), observed.get(target), target, issue)
        return context if use_weather else with_weather(context, None)
    return context_for


def stored_context_for(stored: dict[tuple[int, str], DateContext]) -> ContextFor:
    """The nightly forecast's view: the DateContext rows as the sync wrote them (forecast weather)."""
    return lambda park_id, target, issue: stored.get((park_id, target.isoformat()))


def upsert_forecasts(
    conn,
    forecasts_per_slot: list[tuple[datetime, list[RideForecast], dict[int, int]]],
    ride_meta: dict[tuple[int, int], dict],
) -> int:
    """Upsert DailyForecast rows — ON CONFLICT updates existing rows in place."""
    sql = """
        INSERT INTO "DailyForecast"
            (id, "parkId", "rideId", "rideName", "landName", "forecastFor",
             "predictedWait", "crowdScore", "mlConfidence", "createdAt")
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT ("rideId", "forecastFor") DO UPDATE SET
            "parkId"       = EXCLUDED."parkId",
            "predictedWait" = EXCLUDED."predictedWait",
            "crowdScore"    = EXCLUDED."crowdScore",
            "mlConfidence"  = EXCLUDED."mlConfidence",
            "createdAt"     = EXCLUDED."createdAt"
    """
    now = datetime.now(timezone.utc)
    rows = []
    for slot, ride_forecasts, crowd_scores in forecasts_per_slot:
        for f in ride_forecasts:
            meta = ride_meta.get((f.park_id, f.ride_id))
            if not meta:
                continue
            rows.append((
                str(uuid.uuid4()),
                f.park_id, f.ride_id, meta["name"], meta["land_name"],
                slot, f.predicted_wait, crowd_scores[f.park_id], f.confidence, now,
            ))
    if not rows:
        return 0
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    return len(rows)


def upsert_ride_catalog(
    conn,
    ride_meta: dict[tuple[int, int], dict],
    park_ids: set[int],
) -> int:
    """Refresh compact ride metadata once per model run.

    Slot predictions intentionally retain their historical display fields for
    backwards compatibility. The serving projection tables refer to this
    small catalogue instead, avoiding 48 copies of a ride name every day.

    Every ride in `park_ids` is marked inactive first and only the rides in
    `ride_meta` are re-activated. `park_ids` is passed separately because a park
    whose rides are all stale has no entry in `ride_meta`, yet its rides must
    still be deactivated.
    """
    if not park_ids:
        return 0
    rows = [
        (park_id, ride_id, meta["name"], meta["land_name"])
        for (park_id, ride_id), meta in ride_meta.items()
    ]
    sql = """
        INSERT INTO "RideCatalog" ("parkId", "rideId", "rideName", "landName", "isActive", "updatedAt")
        VALUES (%s, %s, %s, %s, true, CURRENT_TIMESTAMP)
        ON CONFLICT ("parkId", "rideId") DO UPDATE SET
            "rideName" = EXCLUDED."rideName",
            "landName" = EXCLUDED."landName",
            "isActive" = true,
            "updatedAt" = CURRENT_TIMESTAMP
    """
    with conn.cursor() as cur:
        # A ride that disappears from a successful complete source response is
        # no longer selectable, but its historical projection remains intact.
        cur.execute('UPDATE "RideCatalog" SET "isActive" = false WHERE "parkId" = ANY(%s)', (sorted(park_ids),))
        if rows:
            cur.executemany(sql, rows)
    return len(rows)


def create_model_run(
    conn,
    now: datetime,
    trained_models: dict,
    stale_ride_count: int,
    context_coverage_metrics: dict | None = None,
    timings: dict | None = None,
    guard: PairedErrors | None = None,
) -> str:
    """Record only aggregate validation metadata for a reproducible scoring run.

    context_coverage_metrics (see serving_context_coverage) is stored as
    contextCoverage, so a failing date-context sync shows up run by run.
    timings holds the seconds each phase took so far; record_timing adds the
    later ones, so the headroom under the job's timeout is visible.
    guard is the runtime guard's state (model.PairedErrors.as_metrics), every
    night, so its headroom under model.GUARD_RATIO is visible before it trips;
    None without CV evidence. guardedRides lists the [park, ride] pairs that
    published the seasonal-naive baseline because it tripped; meanCvMae covers
    the boosted rides only.
    """
    cv_maes = [float(model.cv_mae_minutes) for model in trained_models.values() if model.model is not None]
    guarded = sorted(key for key, model in trained_models.items() if model.guarded)
    metrics = {
        "rideModelCount": len(trained_models),
        "boostedRideCount": len([m for m in trained_models.values() if m.model is not None]),
        "guardedRideCount": len(guarded),
        "guardedRides": [list(key) for key in guarded],
        "guard": guard.as_metrics() if guard is not None else None,
        "meanCvMae": round(float(np.mean(cv_maes)), 3) if cv_maes else None,
        "staleRideCount": stale_ride_count,
        "contextCoverage": context_coverage_metrics,
        "timings": dict(timings or {}),
    }
    return insert_model_run(conn, now, MODEL_VERSION, FEATURE_VERSION, metrics)


def record_timing(conn, model_run_id: str, phase: str, seconds: float) -> None:
    """Add one phase's duration to ModelRun.metrics.timings."""
    with conn.cursor() as cur:
        cur.execute(
            """UPDATE "ModelRun"
               SET metrics = jsonb_set(metrics, ARRAY['timings', %s], to_jsonb(%s::float), true)
               WHERE id = %s""",
            (phase, round(seconds, 2), model_run_id),
        )


def insert_model_run(conn, now: datetime, version: str, feature_version: str, metrics: dict) -> str:
    """One ModelRun row; evaluations of the model or baseline hang off its id."""
    model_run_id = str(uuid.uuid4())
    sql = """
        INSERT INTO "ModelRun" (id, version, "featureVersion", "trainingCutoff", metrics)
        VALUES (%s, %s, %s, %s, %s::jsonb)
    """
    with conn.cursor() as cur:
        cur.execute(sql, (model_run_id, version, feature_version, now, json.dumps(metrics)))
    return model_run_id


def build_serving_projection_rows(
    forecasts_per_slot: list[tuple[datetime, list[RideForecast], dict[int, int]]],
    model_run_id: str,
) -> tuple[list[tuple], list[tuple]]:
    """Collapse slot predictions into one small row per park/day and ride/day."""
    generated_at = datetime.now(timezone.utc)
    scores: dict[tuple[int, datetime], list[int]] = defaultdict(list)
    ride_values: dict[tuple[int, int, datetime], dict[str, list[float]]] = defaultdict(
        lambda: {"waits": [], "confidences": []}
    )
    for slot, ride_forecasts, crowd_scores in forecasts_per_slot:
        day = forecast_date(slot)
        for park_id, score in crowd_scores.items():
            scores[(park_id, day)].append(score)
        for forecast in ride_forecasts:
            values = ride_values[(forecast.park_id, forecast.ride_id, day)]
            values["waits"].append(forecast.predicted_wait)
            values["confidences"].append(forecast.confidence)

    park_rows = [
        (
            str(uuid.uuid4()), park_id, day,
            int(round(float(np.percentile(day_scores, CROWD_DAILY_SCORE_PERCENTILE * 100)))),
            model_run_id, generated_at,
        )
        for (park_id, day), day_scores in scores.items()
        if day_scores
    ]
    ride_rows = [
        (
            str(uuid.uuid4()), park_id, ride_id, day,
            int(round(float(np.mean(values["waits"])))), int(max(values["waits"])),
            float(np.mean(values["confidences"])), model_run_id, generated_at,
        )
        for (park_id, ride_id, day), values in ride_values.items()
        if values["waits"]
    ]
    return park_rows, ride_rows


def upsert_serving_projections(conn, park_rows: list[tuple], ride_rows: list[tuple]) -> int:
    """Write compact calendar and wait-table projections without a delete gap."""
    park_sql = """
        INSERT INTO "ParkDayForecast" (id, "parkId", date, "crowdScore", "modelRunId", "createdAt")
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT ("parkId", date) DO UPDATE SET
            "crowdScore" = EXCLUDED."crowdScore",
            "modelRunId" = EXCLUDED."modelRunId",
            "createdAt" = EXCLUDED."createdAt"
    """
    ride_sql = """
        INSERT INTO "RideDayForecast"
            (id, "parkId", "rideId", date, "avgWait", "peakWait", "mlConfidence", "modelRunId", "createdAt")
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT ("parkId", "rideId", date) DO UPDATE SET
            "avgWait" = EXCLUDED."avgWait",
            "peakWait" = EXCLUDED."peakWait",
            "mlConfidence" = EXCLUDED."mlConfidence",
            "modelRunId" = EXCLUDED."modelRunId",
            "createdAt" = EXCLUDED."createdAt"
    """
    with conn.cursor() as cur:
        if park_rows:
            cur.executemany(park_sql, park_rows)
        if ride_rows:
            cur.executemany(ride_sql, ride_rows)
    return len(park_rows) + len(ride_rows)


def evaluation_bucket(target_date: datetime, now: datetime) -> str | None:
    """The horizon bucket a ride-day row is evaluated under, or None if it is not kept.

    `target_date` is a `forecast_date` key: UTC midnight for a *park-local*
    calendar day, so it is not converted back to Pacific.
    """
    horizon = (as_utc(target_date).date() - issue_date_of(now)).days
    return EVALUATION_HORIZONS.get(horizon)


def issue_evaluations(conn, model_run_id: str, summaries: list[RideDaySummary], now: datetime) -> int:
    """Record the ride-days at EVALUATION_HORIZONS, with their per-hour predictions.

    predictedHourly (24 park hours, NULL where nothing was predicted) lets
    backfill_evaluations score open hours only, as the backtest does.
    """
    rows = []
    for summary in summaries:
        bucket = evaluation_bucket(summary.target_date, now)
        if bucket is None:
            continue
        rows.append((
            str(uuid.uuid4()), model_run_id, summary.park_id, summary.ride_id, summary.target_date, bucket,
            summary.avg_wait, list(summary.hourly),
        ))
    if not rows:
        return 0
    sql = """
        INSERT INTO "ForecastEvaluation"
            (id, "modelRunId", "parkId", "rideId", "targetDate", "horizonBucket", "predictedAvgWait", "predictedHourly")
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT ("modelRunId", "parkId", "rideId", "targetDate") DO UPDATE SET
            "horizonBucket" = EXCLUDED."horizonBucket",
            "predictedAvgWait" = EXCLUDED."predictedAvgWait",
            "predictedHourly" = EXCLUDED."predictedHourly"
    """
    with conn.cursor() as cur:
        cur.executemany(sql, rows)
    return len(rows)


def issue_baseline_evaluations(
    conn,
    now: datetime,
    ride_keys: list[tuple[int, int]],
    slots: list[datetime],
    waits: HourlyWaits,
) -> int:
    """Record the seasonal-naive baseline for the same rides, slots and horizons.

    The baseline gets its own ModelRun, written only when there is at least
    one evaluation row to hang off it. It reads only the
    BASELINE_LOOKBACK_DAYS park days before the issue date of `waits`.
    """
    issue_date = issue_date_of(now)
    summaries = [
        summary for summary in baseline_ride_day_rows(waits, ride_keys, slots, issue_date)
        if evaluation_bucket(summary.target_date, now) is not None
    ]
    if not summaries:
        return 0
    run_id = insert_model_run(
        conn, now, BASELINE_VERSION, BASELINE_FEATURE_VERSION,
        {"rideCount": len({(s.park_id, s.ride_id) for s in summaries}), "lookbackDays": BASELINE_LOOKBACK_DAYS},
    )
    return issue_evaluations(conn, run_id, summaries, now)


def backfill_evaluations(conn) -> int:
    """Fill the actuals and open-hour errors of every past evaluation still missing one.

    Actuals come from the HourlyWait view, raw and archived hours alike, so
    there is no retention cap. Per row:
    - actualAvgWait: the day's open-sample mean (an open-sample-weighted mean
      of its hours), and mae against predictedAvgWait as before;
    - maeHourlyOpen: mean |predicted − actual| over the open hours that have a
      prediction (the backtest's hourly_open);
    - maeDailyOpen: |weighted mean prediction − weighted mean actual| over
      those hours, weighted by open samples (the backtest's daily_open).
    Rows recorded before predictedHourly existed keep NULL open-hour errors.
    A ride closed all day keeps a NULL actual. Today's targets wait until the
    park day is over; filled rows are never rewritten.
    """
    sql = """
        WITH pending AS (
            SELECT id, "parkId", "rideId", "targetDate", "predictedHourly"
            FROM "ForecastEvaluation"
            WHERE "actualAvgWait" IS NULL
              AND "targetDate" < DATE_TRUNC('day', NOW() AT TIME ZONE 'America/Los_Angeles')
        ),
        hours AS (
            SELECT
                pending.id,
                hourly."avgWait" AS actual,
                hourly."openSampleCount" AS n,
                pending."predictedHourly"[hourly.hour + 1] AS predicted
            FROM pending
            JOIN "HourlyWait" AS hourly
              ON hourly."parkId" = pending."parkId"
             AND hourly."rideId" = pending."rideId"
             AND hourly."parkDate" = pending."targetDate"::date
            WHERE hourly."openSampleCount" > 0
        ),
        scored AS (
            SELECT
                id,
                ROUND(SUM(actual * n) / SUM(n))::int AS "actualAvgWait",
                AVG(ABS(predicted - actual)) FILTER (WHERE predicted IS NOT NULL) AS "maeHourlyOpen",
                ABS(SUM((predicted - actual) * n) FILTER (WHERE predicted IS NOT NULL))
                    / NULLIF(SUM(n) FILTER (WHERE predicted IS NOT NULL), 0) AS "maeDailyOpen"
            FROM hours
            GROUP BY id
        )
        UPDATE "ForecastEvaluation" AS evaluation
        SET
            "actualAvgWait" = scored."actualAvgWait",
            mae = ABS(evaluation."predictedAvgWait" - scored."actualAvgWait")::float,
            "maeHourlyOpen" = scored."maeHourlyOpen",
            "maeDailyOpen" = scored."maeDailyOpen"
        FROM scored
        WHERE evaluation.id = scored.id
          AND evaluation."actualAvgWait" IS NULL
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.rowcount


def serving_context_coverage(
    date_contexts: dict[tuple[int, str], DateContext],
    park_ids: set[int],
    slots: list[datetime],
    now: datetime,
) -> dict:
    """Known tier and weather over each park's slots in the next SERVING_COVERAGE_DAYS park days."""
    last_day = issue_date_of(now) + timedelta(days=SERVING_COVERAGE_DAYS - 1)
    near = [s for s in slots if as_utc(s).astimezone(PARK_TZ).date() <= last_day]
    return context_coverage(date_contexts.get((park_id, park_date_key(s))) for park_id in sorted(park_ids) for s in near)


def warn_on_low_serving_coverage(coverage: dict) -> None:
    shortfalls = coverage_shortfalls(coverage)
    if shortfalls:
        logger.warning(
            "Date context is missing for the next %d days (%s known share: %s over %d slots); "
            "is the sync-date-context workflow failing?",
            SERVING_COVERAGE_DAYS, "/".join(shortfalls),
            {field: coverage[field] for field in shortfalls}, coverage["n"],
        )


def training_context_coverage(
    waits: HourlyWaits,
    context_for: ContextFor,
) -> dict:
    """Known tier and weather over the (park, park date)s that have training hours, as of each day itself."""
    days = sorted({(park_id, day) for park_id, _, day, _ in waits})
    return context_coverage(context_for(park_id, day, day) for park_id, day in days)


def forecast_slots(
    grid: WaitGrid,
    trained_models: dict,
    slots: list[datetime],
    issue_date: date,
    context_for: ContextFor,
) -> dict[tuple[int, int, datetime], RideForecast]:
    """Every trained ride's forecast for every slot; both half-hour slots of an hour share one prediction."""
    local = {slot: as_utc(slot).astimezone(PARK_TZ) for slot in slots}
    targets = {(t.date(), t.hour) for t in local.values()}
    rows, labels = serving_rows(grid, sorted(trained_models), targets, issue_date)
    X = feature_matrix(grid, rows, context_for)
    by_ride: dict[tuple[int, int], list[int]] = defaultdict(list)
    for position, (key, _, _) in enumerate(labels):
        by_ride[key].append(position)
    predicted: dict[tuple[tuple[int, int], date, int], int] = {}
    for key, positions in by_ride.items():
        index = np.asarray(positions)
        for position, wait in zip(positions, predict_waits(trained_models[key], X[index], rows.hour[index])):
            predicted[labels[position]] = int(wait)
    forecasts = {}
    for slot, t in local.items():
        for key, model in trained_models.items():
            wait = predicted.get((key, t.date(), t.hour))
            if wait is not None:
                forecasts[(key[0], key[1], slot)] = RideForecast(
                    ride_id=key[1], park_id=key[0], predicted_wait=wait, confidence=model.confidence,
                )
    return forecasts


def history_grid(waits: HourlyWaits, ride_keys: Iterable[tuple[int, int]], issue_date: date) -> WaitGrid:
    """The grid of every day before the issue date (at least FEATURE_LOOKBACK_DAYS of them)."""
    first = min((day for _, _, day, _ in waits), default=issue_date)
    first = min(first, issue_date - timedelta(days=FEATURE_LOOKBACK_DAYS))
    return WaitGrid.from_waits(
        {key: wait for key, wait in waits.items() if key[2] < issue_date},
        ride_keys, first_day=first, last_day=issue_date - timedelta(days=1),
    )


def generate_forecasts(conn, now: datetime, days: int) -> int:
    """Load history, train per-ride models, and upsert `days` of DailyForecast rows.

    Returns the number of rows upserted. Does not commit.

    Returns 0 without touching the database when there is no open slot left in
    the window: training on the full history only to predict nothing wastes
    the whole read. Raises when history yields no models at all, because an
    empty forecast table would otherwise be reported as a successful run.

    The issue date is today's park date; every feature and every training row
    reads only park days before it (features.py).
    """
    slots = build_forecast_slots(now, days=days)
    if not slots:
        logger.info("No open forecast slots between %s and the end of the window", now)
        return 0

    # One snapshot for every read below; see load_hourly_history. This must be
    # the transaction's first statement, which Postgres enforces loudly.
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")

    timings: dict[str, float] = {}
    started = clock.perf_counter()
    issue_date = issue_date_of(now)
    waits, names = load_hourly_history(conn)

    # Stale rides are dropped before anything is derived from history. Kept in,
    # a closed headliner would still occupy a headliner slot and its old waits
    # would raise the crowd-calibration anchors, while tonight's crowd index
    # leaves it out: the score would read low for the whole refurbishment.
    history_park_ids = {park_id for park_id, _, _, _ in waits}
    active_keys = active_ride_keys(waits, now)
    stale_keys = {(p, r) for p, r, _, _ in waits} - active_keys
    if stale_keys:
        logger.info(
            "Skipping %d stale rides with no open observation in the last %d days: %s",
            len(stale_keys), STALE_RIDE_DAYS, sorted(stale_keys),
        )
    known = {key: wait for key, wait in waits.items() if (key[0], key[1]) in active_keys and key[2] < issue_date}
    grid = history_grid(known, active_keys, issue_date)
    stored = fetch_day_contexts(
        conn, history_park_ids | {park_id for park_id, _ in active_keys},
        [grid.day(i) for i in range(grid.n_days)] + [as_utc(s).astimezone(PARK_TZ).date() for s in slots],
    )
    observed = fetch_weather_observations(conn, grid.first_day, issue_date)
    training_context_for = as_of_context_for(stored, observed)
    timings["load"] = clock.perf_counter() - started

    started = clock.perf_counter()
    training = build_training_set(grid, training_context_for, before_day=grid.offset(issue_date))
    timings["features"] = clock.perf_counter() - started
    logger.info("Built %d training rows from %d open hours", len(training.y), len(known))

    headliner_ids = resolve_headliner_ids(known)
    park_calibrations = {
        park_id: build_crowd_calibration({k: w for k, w in known.items() if k[0] == park_id}, headliner_ids)
        for park_id in {park_id for park_id, _ in active_keys}
    }
    logger.info("Resolved %d headliner rides", len(headliner_ids))
    logger.info(
        "Crowd calibration anchors (P%s): %s",
        "/P".join(str(int(p)) for p in CROWD_CALIBRATION_PERCENTILES),
        {park_id: calibration.anchors for park_id, calibration in park_calibrations.items()},
    )

    started = clock.perf_counter()
    trained = train_ride_models(grid, training, grid.offset(issue_date), active_keys)
    trained_models = trained.models
    timings["fit"] = clock.perf_counter() - started
    if not trained_models:
        # Every ride going quiet for a week means collection is broken, not
        # that the parks closed: fail so the run is logged as a failure.
        raise RuntimeError(
            f"No ride models trained: there is no open observation in the last "
            f"{STALE_RIDE_DAYS} days across {len(waits)} open history hours; "
            "collection may be down. Refusing to report success"
        )
    logger.info("Trained %d ride models", len(trained_models))

    ride_meta = {
        key: {"name": names[key][0], "land_name": names[key][1]}
        for key in sorted(trained_models)
    }
    ride_keys = list(ride_meta)
    coverage = {
        "training": training_context_coverage(known, training_context_for),
        "serving": serving_context_coverage(stored, {park_id for park_id, _ in ride_keys}, slots, now),
    }
    warn_on_low_serving_coverage(coverage["serving"])
    model_run_id = create_model_run(conn, now, trained_models, len(stale_keys), coverage, timings, trained.guard)

    started = clock.perf_counter()
    all_ride_forecasts = forecast_slots(grid, trained_models, slots, issue_date, stored_context_for(stored))

    forecasts_per_slot = []
    for slot in slots:
        slot_forecasts = [
            all_ride_forecasts[(park_id, ride_id, slot)]
            for park_id, ride_id in ride_keys
            if (park_id, ride_id, slot) in all_ride_forecasts
        ]
        crowd_scores = {}
        for park_id in {f.park_id for f in slot_forecasts}:
            park_forecasts = [f for f in slot_forecasts if f.park_id == park_id]
            crowd_scores[park_id] = _compute_crowd_score(
                park_forecasts,
                stored.get((park_id, park_date_key(slot))),
                park_calibrations[park_id],
                headliner_ids,
            )
        forecasts_per_slot.append((slot, slot_forecasts, crowd_scores))

    rows_upserted = upsert_forecasts(conn, forecasts_per_slot, ride_meta)
    catalog_rows = upsert_ride_catalog(conn, ride_meta, history_park_ids)
    park_rows, ride_rows = build_serving_projection_rows(forecasts_per_slot, model_run_id)
    projection_rows = upsert_serving_projections(conn, park_rows, ride_rows)
    model_summaries = ride_day_summaries({key: f.predicted_wait for key, f in all_ride_forecasts.items()})
    issued_evaluations = issue_evaluations(conn, model_run_id, model_summaries, now)
    baseline_evaluations = issue_baseline_evaluations(conn, now, ride_keys, slots, known)
    completed_evaluations = backfill_evaluations(conn)
    record_timing(conn, model_run_id, "write", clock.perf_counter() - started)
    logger.info(
        "Upserted %d slot forecasts, %d catalogue rows, and %d serving projections across %d slots (%d days); "
        "issued %d model and %d baseline evaluations and completed %d",
        rows_upserted, catalog_rows, projection_rows, len(forecasts_per_slot), days,
        issued_evaluations, baseline_evaluations, completed_evaluations,
    )
    return rows_upserted
