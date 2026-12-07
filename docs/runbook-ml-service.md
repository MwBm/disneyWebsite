# Runbook: Python ML Pipeline (`ml-service/`)

Single-shot Python jobs run from GitHub Actions; there is no HTTP server.

- `collect.py` runs every 30 minutes and only records live waits.
- `train.py` runs daily, trains per-ride XGBoost models and writes every forecast row: `DailyForecast` slots plus the `RideDayForecast` and `ParkDayForecast` projections the website reads.
- `archive.py` runs weekly, rolls old raw rows up into hourly buckets and applies every table's retention.

---

## Local Setup

CI and the workflows use Python 3.11; the pinned `numpy`/`xgboost` versions may not install on newer Pythons.

```bash
cd ml-service
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
export DATABASE_URL="<Supabase session pooler URL, port 5432>"
python collect.py   # writes one WaitTimeRecord window
python train.py     # writes the 30-day forecast window
```

Jobs use `DATABASE_URL`, falling back to `DIRECT_URL`. `common.normalize_db_url` strips the Prisma-only query parameters (`pgbouncer`, `connection_limit`, `pool_timeout`, `schema`), so one secret works for both Prisma and psycopg. Supabase's direct host is IPv6-only; from a network without IPv6, use the pooler.

**Mac note:** XGBoost requires OpenMP. If you get a `libxgboost.dylib` load error, run `brew install libomp`.

---

## Files

| File | Purpose |
|---|---|
| `collect.py` | 30-min job: queue-times.com → `WaitTimeRecord`. Writes only; never reads |
| `train.py` | Daily job: `pipeline.generate_forecasts` → 30 days of forecasts (the only writer of forecast, catalog, model-run and evaluation rows) |
| `archive.py` | Weekly job, entirely in SQL. Folds raw rows older than 30 days (hour-aligned) into `HourlyWaitSummary`, merging existing buckets, then deletes rows past each table's retention |
| `check_freshness.py` | Daily monitor run from freshness.yml; writes nothing. See [runbook-cron.md](runbook-cron.md#freshnessyml-forecast-freshness) |
| `pipeline.py` | Training-data reads, lag and cross-ride features, forecast slots, and every forecast-side write |
| `model.py` | `train_ride_models`, `predict_for_ride`, crowd-score calibration: XGBoost per ride |
| `common.py` | Shared settings (`PARK_TZ`, `WINDOW_MINUTES`, retention days, `JOBS`), DB URL handling, `connect()`, `run_logged_job()` |
| `schemas.py` | Pydantic models (`RideHistory`, `RideForecast`, `DateContext`, `LagFeatures`) |
| `import_dca_kaggle_history.py` | One-time importer for the DCA Kaggle dataset → `HourlyWaitSummary` |
| `requirements.txt` | Runtime dependencies; what the Actions jobs install |
| `requirements-dev.txt` | `requirements.txt` plus pytest and PyYAML, for CI and local development |

---

## Collection (`collect.py`)

1. Load park configs from `src/lib/ride-config.json` (queue-times URLs, excluded ride IDs and names)
2. `GET` queue-times.com for each park, validated with pydantic and retried up to 3 times (1 s, then 2 s) on timeouts, transport errors, 408, 425, 429 and 5xx. Zero rides across all parks is a failure, because the API lists rides even while the parks are closed
3. Round the time to the nearest 30-minute window, then `INSERT … ON CONFLICT ("rideId", "windowedAt") DO UPDATE` → `WaitTimeRecord`
4. Insert a `CollectRun` success row in the same transaction

It never reads from the database: at 48 runs a day, any read is multiplied against the 5 GB/month egress quota. `tests/test_collect.py::test_main_runs_only_its_two_writes_and_never_reads` fails if a read creeps in.

## Forecasting (`train.py` → `pipeline.generate_forecasts`)

1. Build 30 Pacific days of 30-minute slots, 08:00–23:30. If there are no slots, return 0 before any read
2. `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ`, so every read sees one snapshot even if archive commits mid-run. It must be the transaction's first statement
3. `fetch_training_history`:
   - **every** unarchived `WaitTimeRecord` row, plus 3 years of `HourlyWaitSummary`;
   - rows carry ride IDs only, and names come from one `DISTINCT ON` lookup (newest sighting across both tables);
   - archive moves rows between the two tables atomically, so there is no gap or overlap however late it runs;
   - about 14 MB per run.
4. Drop excluded rides, then drop stale rides: a (park, ride) with no **open** observation in the last `staleRideDays` days (`ride-config.json`, default 7, cutoff inclusive). Closed observations don't count, because queue-times keeps listing a ride through a refurbishment as closed. A stale ride's history is removed before anything else is derived from it, so it is not trained or forecast, stays inactive in `RideCatalog`, cannot be a headliner, and does not shift the crowd-calibration anchors (left in, a closed headliner would make the score read low for the whole refurbishment). A ride returns as soon as it posts one open observation
5. Attach `DateContext`, lag features and cross-ride features to each record; resolve headliners; build one crowd calibration per park
6. `train_ride_models(history)`: one model per (park, ride). If no model trains at all (for example, no open observation anywhere for a week, which means collection is down), raise, so an empty forecast is never reported as a success
7. `create_model_run()`: one `ModelRun` row with the model and feature versions, aggregate CV metrics and `staleRideCount`
8. Fetch `DateContext` and lag features for the slots (active rides only); `predict_for_ride(...)`, one XGBoost call per ride; one crowd score per slot per park
9. Writes, all upserts:
   - `DailyForecast` slots, `ON CONFLICT ("rideId", "forecastFor")`;
   - `RideCatalog`: every ride in every park in the history is marked inactive, then each active (non-stale) ride is upserted as active with its latest name. The website reads forecasts only for active rides, so a stale ride's older forecast rows stop showing without being deleted;
   - `ParkDayForecast` (the 75th percentile of the day's slot crowd scores) and `RideDayForecast` (mean and max slot wait, mean confidence), one row per park/ride per day;
   - `ForecastEvaluation` rows for horizons of 0, 1, 3, 7, 14 and 28 days, then actual daily averages backfilled from the last 31 days of `WaitTimeRecord` for past target dates.

train.yml runs at 06:17 UTC (23:17 Pacific in summer), so each run writes tonight's last slots plus the next 29 days. Today's daytime slots come from the previous night's run.

## Archive (`archive.py`)

One transaction; the archive itself is one statement that reads back two counts:

1. `DELETE FROM "WaitTimeRecord" … RETURNING` feeds an aggregate `INSERT INTO "HourlyWaitSummary"`, bucketed by (park, ride, park date, park hour) with the latest ride name. `avgWait` and `peakWait` count open samples only. The cutoff is `now − 30 days` truncated to the hour, so no hour is ever split
2. On conflict, the existing bucket is merged: `avgWait` weighted by `openSampleCount`, max `peakWait`, summed sample counts, OR'd `isOpen`, latest names
3. Retention deletes (constants in `common.py`):

| Table | Kept for |
|---|---|
| `DailyForecast` | 35 days (`FORECAST_RETENTION_DAYS`) |
| `ParkDayForecast`, `RideDayForecast` | 60 days |
| `HourlyWaitSummary` | 3 years |
| `ForecastEvaluation`, `ModelRun` | 2 years |
| `CollectRun` | 90 days |

## Run logging (`common.run_logged_job`)

`collect`, `train` and `archive` all run inside `run_logged_job(job, work)`:

- **Success:** the work and its `CollectRun` success row (with `job` set) share one transaction, so a run is recorded as successful only when its rows commit.
- **Failure:** any exception rolls back. The failure is logged on a fresh autocommit connection with `rowsUpserted = 0` and the error message, and the job exits 1 so GitHub fails the run.
- **Timeouts:** connections time out after `CONNECT_TIMEOUT_SECONDS` (15) instead of hanging until the workflow timeout.
- **Pooler:** `connect()` disables psycopg prepared statements, which collide behind Supabase's pooler.

---

## Model (`model.py`)

### Training

`train_ride_models(records)`:

- Uses open records only, grouped by `(park_id, ride_id)`; `generate_forecasts` has already removed stale rides
- A ride with fewer than `MIN_SAMPLES` (200) records falls back to per-hour mean waits, with confidence `FALLBACK_CONFIDENCE` (0.3)
- Otherwise it runs expanding-window walk-forward CV (`TimeSeriesSplit`, 4 folds, every validation fold strictly after its training data) to get `cv_mae_minutes`, then fits on all of the ride's data
- `XGBRegressor(n_estimators=100, max_depth=5, learning_rate=0.1, subsample=0.8, colsample_bytree=0.8, random_state=42, n_jobs=1)`
- Returns `Dict[(park_id, ride_id), TrainedModel]` (`model`, `confidence`, `cv_mae_minutes`, `hour_means`, `global_mean`)

**Confidence** = `clip(1 − cv_mae / max(global_mean, 1), 0, 1)`. If no CV fold was possible, it is 0.3, never 1.0.

**Headliners:** `headlinerRideIds` in `ride-config.json` when set; otherwise the top quartile of rides by mean wait.

### Features (23, in `FEATURE_NAMES` order)

| Feature | Notes |
|---|---|
| `hour` | Park-local hour (0–23) |
| `weekday` | 0 = Monday … 6 = Sunday |
| `month` | 1–12 |
| `is_weekend` | 1.0 on Saturday/Sunday |
| `tier` | Disney demand tier 0–5; 0 without context |
| `has_special_event` | 1.0 if a ticketed event |
| `is_holiday` | 1.0 if a US/CA holiday |
| `is_school_break` | 1.0 during a SoCal school break |
| `temp_high` | Forecast high °F; default 75.0 |
| `temp_range` | `temp_high − temp_low`; default 20.0 |
| `is_rainy` | 1.0 if precipMm ≥ 2.5 |
| `precip_mm` | Total precipitation, mm |
| `is_extreme_heat` | 1.0 if temp_high > 95°F |
| `hour_x_weekday`, `hour_x_weekend`, `month_x_weekday`, `month_x_school_break` | Interaction terms |
| `lag_7d_wait`, `lag_14d_wait` | Same ride, same park hour, 7 and 14 days earlier; `NaN` when unavailable, which XGBoost handles as missing rather than as a zero-minute wait |
| `rolling_7d_mean`, `rolling_7d_std` | Same ride and park hour over the previous 7 days; `NaN` for an empty window, **never** the record's own wait (that would leak the label) |
| `pct_rides_open` | Fraction of rides open in that park hour. For future slots: the training mean for that hour |
| `is_headliner_open` | 1.0 if any headliner was open in that hour. For future slots: the training mean for that hour |

Imputing the two cross-ride features from the training profile, instead of a constant 1.0, keeps training and prediction on the same distribution.

### Prediction

`predict_for_ride(tm, ride_id, slots, contexts, lag_features_list, park_id)` predicts every slot for one ride in one call.
- A fallback ride (no XGBoost model) gets its per-hour mean wait, or its overall mean for an hour it has never seen.
- Predictions are clipped to 0–300 minutes.
- Empty `slots` returns `[]`.
- Mismatched list lengths raise `ValueError`.

`tests/test_model.py` has a test-only `predict_for_date` helper that trains and predicts a single slot.

### Crowd score

`_compute_crowd_score(forecasts, context, calibration, headliner_ids)` computes a
headliner-weighted wait index per slot, then maps it onto an empirical scale:

```
wait_index = 0.5 × mean(all predicted waits) + 0.5 × mean(headliner waits)
anchors    = daytime historical wait-index percentiles P5, P50, P75, P90, P98
score      = linear interpolation of anchors to 20, 50, 75, 90, 100
```

The training job builds anchors from open historical rides between 10:00 and
20:00 Pacific. A typical historical daytime slot is therefore 50, a busy slot
is 75, and a peak slot is 90–100. The score is never reduced merely because
fewer rides trained successfully. `ride-config.json` supplies conservative
fallback anchors for small datasets and the shared historical-only API path.

`ParkDayForecast` stores the 75th percentile of a day's slot scores
(`crowdDailyScorePercentile: 0.75` in `ride-config.json`, read as
`CROWD_DAILY_SCORE_PERCENTILE`), rather than a mean that dilutes its busy
period with opening and late-evening waits; that is the score the website
shows. Date context is already a per-ride ML feature, so it is not multiplied
into the score a second time.

---

## DCA Kaggle Historical Import

One-time backfill of DCA history into `HourlyWaitSummary`:

```bash
cd ml-service
python import_dca_kaggle_history.py                        # needs DATABASE_URL
python import_dca_kaggle_history.py --dry-run --limit 1000 # parse only
python import_dca_kaggle_history.py --dataset-path ./dca   # use an already-downloaded copy
```

It can also be run from GitHub with the manual `import-dca-history.yml` workflow, which has a `dry_run` input. It does not log to `CollectRun`.

It downloads `tivory27/disney-california-adventure-wait-times`, maps DCA ride names (including seasonal aliases) to queue-times ride IDs, drops zero waits and excluded rides, and inserts hourly buckets with `ON CONFLICT DO NOTHING`, so reruns are safe. Kaggle rows have no `DateContext`, so their tier, holiday and weather features take the defaults.

---

## Running Tests

```bash
cd ml-service
python -m pytest -q                  # unit tests
python -m pytest -m integration      # needs a local Postgres; see runbook-tests.md
```

See [runbook-tests.md](runbook-tests.md#pytest-ml-service) for what each file covers.

---

## Deploy

There is no deploy step. The jobs run from `main` on `ubuntu-latest` runners, so a merged commit takes effect on the next run. A job that depends on a new column needs its migration applied first; see [runbook-database.md](runbook-database.md#schema-changes).
