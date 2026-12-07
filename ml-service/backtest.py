"""Rolling-origin backtest: replay the nightly job at past issue times and score it.

For each origin (a past train run, by default at its scheduled 06:17 UTC; real
runs started hours late, see nightly_origins) the engine keeps only history
recorded before it, applies the production rules as of that moment (stale
rides, headliners, cross-ride features, lag lookups), trains without CV, and
predicts the slots `h` park days ahead for each requested horizon. The
seasonal-naive baseline predicts the same slots from HourlyWait days before
the issue date. Both are scored against HourlyWait.

Three metrics, per horizon (see score):
- daily_all_slots: production's ForecastEvaluation definition. Validates this
  harness against the recorded production numbers.
- hourly_open: per open park hour, model and baseline paired. Primary metric.
- daily_open: per park day over its open hours, weighted by open samples.

Read-only against the database:

    python backtest.py --first-issue 2026-10-24 --last-issue 2026-12-04 --every 3 \\
        --output /tmp/backtest.json

Origins are the scheduled 06:17 UTC runs by default (--origins nightly), the
right choice for comparing models. --origins production replays the times the
recorded ModelRuns really started (trainingCutoff), which validates the harness
against what production actually predicted, run by run (prediction_fidelity).
"""

import argparse
import json
import logging
import math
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple

import numpy as np

from baseline import BASELINE_LOOKBACK_DAYS, HourlyWaits, baseline_slot_predictions, fetch_hourly_waits, issue_date_of
from common import PARK_TZ, as_utc, connect, database_url_from_env, park_date_key, park_hour
from date_context import context_as_of, with_weather
from model import predict_for_ride, resolve_headliner_ids, train_ride_models
from pipeline import (
    EVALUATION_HORIZONS,
    FEATURE_VERSION,
    MODEL_VERSION,
    active_ride_keys,
    attach_cross_ride_features,
    attach_training_contexts,
    build_forecast_slots,
    compute_cross_ride_profile,
    compute_lag_features,
    fetch_date_contexts,
    lag_features_for_slots,
    load_eligible_history,
    serving_lag_lookup_from_history,
)
from schemas import DateContext, LagFeatures, RideHistory
from weather import Weather, fetch_weather_observations

logger = logging.getLogger(__name__)

NIGHTLY_RUN_UTC = time(6, 17)  # train.yml's cron
DEFAULT_HORIZONS = tuple(sorted(EVALUATION_HORIZONS))


class ForecastPoint(NamedTuple):
    origin: datetime
    horizon_days: int
    park_id: int
    ride_id: int
    slot: datetime
    model: int
    baseline: float | None


def nightly_origins(first_issue: date, last_issue: date, every_days: int) -> list[datetime]:
    """The 06:17 UTC train runs for Pacific issue dates first_issue..last_issue, every `every_days`.

    06:17 UTC is the previous evening in Pacific time, so issue date D is the
    run on UTC date D + 1. This is the scheduled time; GitHub has started real
    runs hours later (ModelRun.trainingCutoff), so the same-day horizon here
    covers fewer slots than production's same_day bucket did.
    """
    if every_days < 1:
        raise ValueError(f"every_days must be at least 1, got {every_days}")
    origins = []
    day = first_issue
    while day <= last_issue:
        origins.append(datetime.combine(day + timedelta(days=1), NIGHTLY_RUN_UTC, tzinfo=timezone.utc))
        day += timedelta(days=every_days)
    return origins


class TargetContexts(NamedTuple):
    """What the backtest knows about target days, before applying an issue date (context_as_of)."""
    stored: dict[tuple[int, str], DateContext]  # latest DateContext rows, by (park, park date)
    observed: dict[date, Weather]               # WeatherObservation, by park date


NO_TARGET_CONTEXTS = TargetContexts({}, {})


def backtest(
    history: list[RideHistory],
    targets: TargetContexts,
    waits: HourlyWaits,
    origins: list[datetime],
    horizons,
    *,
    use_weather: bool = True,
) -> list[ForecastPoint]:
    """Model and baseline predictions at every origin, for the requested horizons.

    `history` must already carry contexts and compute_lag_features: a record's
    lags read only earlier days, so enriching once and cutting per origin is
    the same as enriching each cut (tests/test_backtest_inputs.py checks it).
    Everything else that pools across records is recomputed per origin.

    Each slot's context is what its origin's issue date could have known
    (context_as_of). use_weather=False makes every weather value unknown, in
    training and at the slots, to measure what the weather features add.
    """
    horizons = sorted(set(horizons))
    if not origins or not horizons:
        return []
    if not use_weather:
        history = [r.model_copy(update={"context": with_weather(r.context, None)}) for r in history]
    points: list[ForecastPoint] = []
    for origin in origins:
        points.extend(_backtest_origin(history, targets, waits, as_utc(origin), horizons, use_weather))
    return points


def _slot_context(targets: TargetContexts, park_id: int, slot: datetime, issue_date: date, use_weather: bool):
    day = as_utc(slot).astimezone(PARK_TZ).date()
    context = context_as_of(targets.stored.get((park_id, day.isoformat())), targets.observed.get(day), day, issue_date)
    return context if use_weather else with_weather(context, None)


def _backtest_origin(history, targets, waits, origin, horizons, use_weather) -> list[ForecastPoint]:
    issue_date = issue_date_of(origin)
    cut = [r for r in history if as_utc(r.recorded_at) < origin]
    active = active_ride_keys(cut, origin)
    cut = [r for r in cut if (r.park_id, r.ride_id) in active]
    if not cut:
        logger.warning("No active ride history before %s; skipping origin", origin.isoformat())
        return []

    headliner_ids = resolve_headliner_ids(cut)
    cut = attach_cross_ride_features(cut, headliner_ids)
    profile = compute_cross_ride_profile(cut)
    models = train_ride_models(cut, cross_validate=False)

    def horizon_of(slot: datetime) -> int:
        return (as_utc(slot).astimezone(PARK_TZ).date() - issue_date).days

    slots = [s for s in build_forecast_slots(origin, days=horizons[-1] + 1) if horizon_of(s) in horizons]
    ride_keys = sorted(models)
    lags = lag_features_for_slots(serving_lag_lookup_from_history(cut, origin), ride_keys, slots, profile)
    baseline = baseline_slot_predictions(waits, ride_keys, slots, issue_date)

    points = []
    for park_id, ride_id in ride_keys:
        lag_list = [lags.get((park_id, ride_id, park_date_key(s), park_hour(s)), LagFeatures()) for s in slots]
        context_list = [_slot_context(targets, park_id, s, issue_date, use_weather) for s in slots]
        forecasts = predict_for_ride(models[(park_id, ride_id)], ride_id, slots, context_list, lag_list, park_id)
        for slot, forecast in zip(slots, forecasts):
            points.append(ForecastPoint(
                origin, horizon_of(slot), park_id, ride_id, slot,
                forecast.predicted_wait, baseline.get((park_id, ride_id, slot)),
            ))
    logger.info("Origin %s: %d rides, %d points", origin.isoformat(), len(ride_keys), len(points))
    return points


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

def pg_round(value: float) -> int:
    """Postgres ROUND on a numeric: half away from zero (waits are never negative)."""
    return int(math.floor(value + 0.5))


def _stats(errors: list[float]) -> dict:
    if not errors:
        return {"mae": None, "bias": None, "n": 0}
    return {"mae": float(np.mean(np.abs(errors))), "bias": float(np.mean(errors)), "n": len(errors)}


def _summarize(cells: dict[int, list[tuple[float, float | None, float]]]) -> dict[int, dict]:
    """cells: horizon -> [(model, baseline, actual)], baseline None when unpaired."""
    out = {}
    for horizon, rows in sorted(cells.items()):
        out[horizon] = {
            "model": _stats([m - a for m, _, a in rows]),
            "baseline": _stats([b - a for _, b, a in rows if b is not None]),
        }
    return out


DayKey = tuple[datetime, int, int, int, date]  # (origin, horizon, park, ride, park date)


def stored_daily_mean(values: list[float]) -> int:
    """A ride-day value as the nightly job stores it: Python's round of the slot mean."""
    return int(round(float(np.mean(values))))


def _group_by_day(points: list[ForecastPoint]) -> dict[DayKey, tuple[list[float], list[float]]]:
    """Every slot's model and baseline value per (origin, horizon, park, ride, park date)."""
    days: dict[DayKey, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for p in points:
        model_values, baseline_values = days[(p.origin, p.horizon_days, p.park_id, p.ride_id, _park_date(p.slot))]
        model_values.append(p.model)
        if p.baseline is not None:
            baseline_values.append(p.baseline)
    return days


def _park_date(slot: datetime) -> date:
    return as_utc(slot).astimezone(PARK_TZ).date()


def score(points: list[ForecastPoint], waits: HourlyWaits) -> dict[str, dict[int, dict]]:
    """MAE, bias and n per horizon, for the model and the baseline, three ways.

    hourly_open and daily_open are paired: a cell counts only when it has an
    actual and both predictions. daily_all_slots mirrors production's
    ForecastEvaluation instead: the model's mean over every slot of the day
    (rounded by Python), the baseline's over the slots it covers, and the
    day's open-sample mean (rounded by Postgres) as the actual.
    """
    # (origin, horizon, park, ride, date, hour) -> model and baseline slot values
    hours: dict[tuple, tuple[list[float], list[float]]] = defaultdict(lambda: ([], []))
    for p in points:
        local = as_utc(p.slot).astimezone(PARK_TZ)
        model_values, baseline_values = hours[(p.origin, p.horizon_days, p.park_id, p.ride_id, local.date(), local.hour)]
        model_values.append(p.model)
        if p.baseline is not None:
            baseline_values.append(p.baseline)

    hourly_cells: dict[int, list] = defaultdict(list)
    open_days: dict[tuple, list[tuple[float, float, float, int]]] = defaultdict(list)
    for (origin, horizon, park_id, ride_id, day, hour), (model_values, baseline_values) in hours.items():
        actual = waits.get((park_id, ride_id, day, hour))
        if actual is None or not baseline_values:
            continue
        model, base = float(np.mean(model_values)), float(np.mean(baseline_values))
        hourly_cells[horizon].append((model, base, actual.avg_wait))
        open_days[(origin, horizon, park_id, ride_id, day)].append((model, base, actual.avg_wait, actual.open_samples))

    daily_open_cells: dict[int, list] = defaultdict(list)
    for (_, horizon, *_), rows in open_days.items():
        weights = np.array([n for *_, n in rows], dtype=float)
        weighted = [float(np.average([row[i] for row in rows], weights=weights)) for i in range(3)]
        daily_open_cells[horizon].append(tuple(weighted))

    day_actuals: dict[tuple[int, int, date], tuple[float, int]] = defaultdict(lambda: (0.0, 0))
    for (park_id, ride_id, day, _), wait in waits.items():
        total, n = day_actuals[(park_id, ride_id, day)]
        day_actuals[(park_id, ride_id, day)] = (total + wait.avg_wait * wait.open_samples, n + wait.open_samples)

    all_slot_cells: dict[int, list] = defaultdict(list)
    for (_, horizon, park_id, ride_id, day), (model_values, baseline_values) in _group_by_day(points).items():
        total, n = day_actuals.get((park_id, ride_id, day), (0.0, 0))
        if n == 0:
            continue
        actual = pg_round(total / n)
        model = stored_daily_mean(model_values)
        base = stored_daily_mean(baseline_values) if baseline_values else None
        all_slot_cells[horizon].append((model, base, actual))

    return {
        "hourly_open": _summarize(hourly_cells),
        "daily_open": _summarize(daily_open_cells),
        "daily_all_slots": _summarize(all_slot_cells),
    }


# ---------------------------------------------------------------------------
# Production comparison
# ---------------------------------------------------------------------------

class ProductionEvaluation(NamedTuple):
    """One recorded ForecastEvaluation row of the production model."""
    origin: datetime  # the run's trainingCutoff, in UTC
    horizon_days: int
    park_id: int
    ride_id: int
    target_date: date  # park date
    predicted: int
    actual: int | None  # NULL until backfilled, and for a ride closed all day


def summarize_production(rows: list[ProductionEvaluation]) -> dict[int, dict]:
    """Recorded MAE, bias and n per horizon, over the rows that have an actual."""
    errors: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        if row.actual is not None:
            errors[row.horizon_days].append(row.predicted - row.actual)
    return {horizon: _stats(values) for horizon, values in sorted(errors.items())}


def prediction_fidelity(points: list[ForecastPoint], rows: list[ProductionEvaluation]) -> dict[int, dict]:
    """How far the replayed ride-day predictions are from what production stored.

    Pairs a backtest ride-day with the production row of the same run (origin
    equal to its trainingCutoff), park, ride and park date; MAE and bias are
    backtest minus production, per horizon. Only `--origins production` can
    pair anything, because only then are the origins real run times. Actuals
    are not involved, so a different actual definition cannot hide a replay
    difference.
    """
    replayed = {
        (as_utc(origin), park_id, ride_id, day): stored_daily_mean(model_values)
        for (origin, _, park_id, ride_id, day), (model_values, _) in _group_by_day(points).items()
    }
    differences: dict[int, list[float]] = defaultdict(list)
    for row in rows:
        value = replayed.get((as_utc(row.origin), row.park_id, row.ride_id, row.target_date))
        if value is not None:
            differences[row.horizon_days].append(value - row.predicted)
    return {horizon: _stats(values) for horizon, values in sorted(differences.items())}


PRODUCTION_ORIGINS_SQL = """
    SELECT "trainingCutoff"
    FROM "ModelRun"
    WHERE version = %s
      AND ("trainingCutoff" AT TIME ZONE 'UTC' AT TIME ZONE 'America/Los_Angeles')::date BETWEEN %s AND %s
    ORDER BY 1
"""

PRODUCTION_EVALUATIONS_SQL = """
    SELECT run."trainingCutoff", evaluation."horizonBucket", evaluation."parkId", evaluation."rideId",
        evaluation."targetDate", evaluation."predictedAvgWait", evaluation."actualAvgWait"
    FROM "ForecastEvaluation" AS evaluation
    JOIN "ModelRun" AS run ON run.id = evaluation."modelRunId"
    WHERE run.version = %s
      AND (run."trainingCutoff" AT TIME ZONE 'UTC' AT TIME ZONE 'America/Los_Angeles')::date = ANY(%s)
"""


def fetch_production_origins(
    conn, first_issue: date, last_issue: date, model_version: str = MODEL_VERSION,
) -> list[datetime]:
    """When each recorded run of `model_version` really started, for these Pacific issue dates."""
    with conn.cursor() as cur:
        cur.execute(PRODUCTION_ORIGINS_SQL, (model_version, first_issue, last_issue))
        return [as_utc(cutoff) for (cutoff,) in cur.fetchall()]


def fetch_production_evaluations(
    conn, issue_dates: list[date], model_version: str = MODEL_VERSION,
) -> list[ProductionEvaluation]:
    """Every recorded evaluation row of `model_version`'s runs issued on these Pacific dates."""
    horizons = {bucket: horizon for horizon, bucket in EVALUATION_HORIZONS.items()}
    with conn.cursor() as cur:
        cur.execute(PRODUCTION_EVALUATIONS_SQL, (model_version, issue_dates))
        return [
            # targetDate is UTC midnight of the park date (forecast_date), so its
            # calendar date is the park date as stored.
            ProductionEvaluation(as_utc(cutoff), horizons[bucket], park_id, ride_id, target.date(), predicted, actual)
            for cutoff, bucket, park_id, ride_id, target, predicted, actual in cur.fetchall()
            if bucket in horizons
        ]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

ORIGIN_SOURCES = ("nightly", "production")


def begin_read_only_snapshot(conn) -> None:
    """Every read of one backtest sees the same snapshot, and nothing can be written."""
    with conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")


def fetch_target_contexts(conn, park_ids: set[int], target_days: set[date]) -> TargetContexts:
    if not park_ids or not target_days:
        return NO_TARGET_CONTEXTS
    stored = fetch_date_contexts(
        conn,
        [(park_id, datetime.combine(d, time(12), tzinfo=PARK_TZ)) for d in sorted(target_days) for park_id in sorted(park_ids)],
    )
    return TargetContexts(stored, fetch_weather_observations(conn, min(target_days), max(target_days)))


def run(
    conn,
    origins: list[datetime],
    horizons,
    origin_source: str = "nightly",
    *,
    production_version: str = MODEL_VERSION,
    use_weather: bool = True,
) -> dict:
    """Backtest these origins and compare them with the recorded runs of `production_version`.

    Call begin_read_only_snapshot first, before any other statement.
    """
    if origin_source not in ORIGIN_SOURCES:
        raise ValueError(f"origin_source must be one of {ORIGIN_SOURCES}, got {origin_source!r}")
    history = compute_lag_features(attach_training_contexts(conn, load_eligible_history(conn)))

    issue_dates = sorted({issue_date_of(o) for o in origins})
    target_days = {d + timedelta(days=h) for d in issue_dates for h in horizons}
    targets = fetch_target_contexts(conn, {r.park_id for r in history}, target_days)
    waits = fetch_hourly_waits(
        conn, min(issue_dates) - timedelta(days=BASELINE_LOOKBACK_DAYS), max(target_days) + timedelta(days=1)
    )
    points = backtest(history, targets, waits, origins, horizons, use_weather=use_weather)
    production_rows = fetch_production_evaluations(conn, issue_dates, production_version)
    return {
        "model_version": MODEL_VERSION,
        "feature_version": FEATURE_VERSION,
        "production_version": production_version,
        "use_weather": use_weather,
        "origin_source": origin_source,
        "origins": [as_utc(o).isoformat() for o in origins],
        "issue_dates": [d.isoformat() for d in issue_dates],
        "horizons": sorted(horizons),
        "points": len(points),
        "production": summarize_production(production_rows),
        "fidelity": prediction_fidelity(points, production_rows),
        "backtest": score(points, waits),
    }


def _fmt(stats: dict | None) -> str:
    if not stats or not stats.get("n"):
        return "—"
    return f"{stats['mae']:5.2f} ({stats['bias']:+5.2f}) n={stats['n']}"


ORIGIN_LABELS = {
    "nightly": "scheduled 06:17 UTC runs",
    "production": "recorded production run times",
}


def format_report(report: dict) -> str:
    lines = [
        f"Backtest of {report['model_version']} ({report['feature_version']}"
        f"{'' if report['use_weather'] else ', weather features off'}) over issue dates "
        f"{report['issue_dates'][0]} … {report['issue_dates'][-1]} "
        f"({len(report['origins'])} origins: {ORIGIN_LABELS[report['origin_source']]})",
        f"MAE (bias) n, minutes; production = recorded runs of {report['production_version']}; "
        "replay vs prod = backtest ride-day prediction minus production's, same run",
        "",
        f"{'horizon':>7} | {'production (recorded)':>24} | {'replay vs prod':>24} | {'backtest daily_all_slots':>24} | "
        f"{'baseline daily_all_slots':>24} | {'model hourly_open':>24} | {'baseline hourly_open':>24}",
    ]
    bt_scores = report["backtest"]
    for h in report["horizons"]:
        lines.append(
            f"{h:>7} | {_fmt(report['production'].get(h)):>24} | {_fmt(report['fidelity'].get(h)):>24} | "
            f"{_fmt(bt_scores['daily_all_slots'].get(h, {}).get('model')):>24} | "
            f"{_fmt(bt_scores['daily_all_slots'].get(h, {}).get('baseline')):>24} | "
            f"{_fmt(bt_scores['hourly_open'].get(h, {}).get('model')):>24} | "
            f"{_fmt(bt_scores['hourly_open'].get(h, {}).get('baseline')):>24}"
        )
    return "\n".join(lines)


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--first-issue", type=date.fromisoformat, required=True, help="first Pacific issue date")
    parser.add_argument("--last-issue", type=date.fromisoformat, required=True, help="last Pacific issue date")
    parser.add_argument("--origins", choices=ORIGIN_SOURCES, default="nightly",
                        help="nightly: scheduled 06:17 UTC runs (default, for comparing models); "
                             "production: the recorded runs' real start times (for validating the harness)")
    parser.add_argument("--every", type=int, help="days between nightly origins (default 1)")
    parser.add_argument("--horizons", default=",".join(map(str, DEFAULT_HORIZONS)),
                        help="comma-separated park-day horizons (default: the evaluation horizons)")
    parser.add_argument("--model-version", default=MODEL_VERSION,
                        help="ModelRun.version whose recorded runs are the production comparison and "
                             f"--origins production (default: the current {MODEL_VERSION})")
    parser.add_argument("--no-weather", action="store_true",
                        help="make every weather feature unknown, in training and at the slots (ablation)")
    parser.add_argument("--output", help="write the full report as JSON here")
    args = parser.parse_args(argv)
    if args.origins == "production" and args.every is not None:
        parser.error("--every applies to --origins nightly only; production origins are the recorded runs")
    if args.every is None:
        args.every = 1
    return args


def resolve_origins(conn, args) -> list[datetime]:
    if args.origins == "production":
        return fetch_production_origins(conn, args.first_issue, args.last_issue, args.model_version)
    return nightly_origins(args.first_issue, args.last_issue, args.every)


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args(argv)
    db_url = database_url_from_env()
    if not db_url:
        print("DATABASE_URL (or DIRECT_URL) is not set", file=sys.stderr)
        return 1
    horizons = sorted({int(h) for h in args.horizons.split(",")})
    with connect(db_url) as conn:
        begin_read_only_snapshot(conn)
        origins = resolve_origins(conn, args)
        if not origins:
            print(f"No {args.origins} origins in that range", file=sys.stderr)
            return 1
        report = run(
            conn, origins, horizons, args.origins,
            production_version=args.model_version, use_weather=not args.no_weather,
        )
    print(format_report(report))
    if args.output:
        with open(args.output, "w") as f:
            json.dump(report, f, indent=2, default=str)
    return 0


if __name__ == "__main__":
    sys.exit(main())
