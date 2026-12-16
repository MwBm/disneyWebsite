# Runbook: Python ML Pipeline (`ml-service/`)

Single-shot Python jobs run from GitHub Actions; there is no HTTP server.

- `collect.py` runs every 30 minutes and only records live waits.
- `train.py` runs daily, trains one LightGBM model over every ride and writes every forecast row: `DailyForecast` slots plus the `RideDayForecast` and `ParkDayForecast` projections the website reads.
- `archive.py` runs weekly, rolls old raw rows up into hourly buckets and applies every table's retention.

---

## Local Setup

CI and the workflows use Python 3.11; the pinned `numpy`/`lightgbm` versions may not install on newer Pythons.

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

**Mac note:** LightGBM requires OpenMP. If you get a `lib_lightgbm.dylib` load error, run `brew install libomp`.

---

## Files

| File | Purpose |
|---|---|
| `collect.py` | 30-min job: queue-times.com → `WaitTimeRecord`. Writes only; never reads |
| `train.py` | Daily job: tops up `WeatherObservation`, then `pipeline.generate_forecasts` → 30 days of forecasts (the only writer of forecast, catalog, model-run and evaluation rows) |
| `archive.py` | Weekly job, entirely in SQL. Folds raw rows older than 30 days (hour-aligned) into `HourlyWaitSummary`, merging existing buckets, then deletes rows past each table's retention |
| `check_freshness.py` | Daily monitor run from freshness.yml; writes nothing. See [runbook-cron.md](runbook-cron.md#freshnessyml-forecast-freshness) |
| `pipeline.py` | The nightly job: history reads, the stale-ride rule, date contexts, forecast slots, model and baseline evaluations, and every forecast-side write |
| `features.py` | Issue-date features, one implementation for training, the nightly job and the backtest: the `HourlyWait` read, the dense (ride, park day, hour) wait grid, training rows per horizon, issue-date CV folds and the seasonal-naive values |
| `model.py` | `train_ride_models`, `predict_waits`, headliners and crowd-score calibration: one LightGBM model over every ride |
| `baseline.py` | Seasonal-naive baseline (the same `features.seasonal_naive_values` the model uses as a feature); the nightly job records it beside the model |
| `backtest.py` | Read-only rolling-origin backtest CLI: replays the nightly job at past issue times and scores the model and the baseline per horizon |
| `date_context.py` | What the model may know about a park date: training contexts (observed weather), the backtest's as-of-issue contexts, and context coverage |
| `weather.py` | Open-Meteo archive client, `WeatherObservation` reads and writes, climatology; CLI for the one-off backfill |
| `calendar_dates.py` | Holiday and school-break lookups in `src/lib/calendar-dates.json`, which is generated from `calendar.ts` |
| `common.py` | Shared settings (`PARK_TZ`, `WINDOW_MINUTES`, retention days, `JOBS`), DB URL handling, `connect()`, `run_logged_job()`, `get_json_with_retries()` |
| `schemas.py` | Pydantic models (`RideForecast`, `DateContext`) |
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

0. `train.py` first refetches observed weather for the 10 Pacific days before today from the Open-Meteo archive (which trails real time by a few days) and commits it in its own transaction. A network or response failure is logged as a WARNING and skipped: those days' training rows then have unknown weather, which `contextCoverage` shows. It never costs the night's forecasts
1. Build 30 Pacific days of 30-minute slots, 08:00–23:30. If there are no slots, return 0 before any read
2. `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ`, so every read sees one snapshot even if archive commits mid-run. It must be the transaction's first statement
3. `load_hourly_history`: every open hour from the `HourlyWait` view (open-sample means, raw and archived hours alike, no date bound; about 240k rows in Dec 2026), minus excluded rides, plus each ride's newest name from one `DISTINCT ON` lookup. Archive moves rows between the two underlying tables atomically, so there is no gap or overlap however late it runs
4. Drop stale rides: a (park, ride) with no **open** hour starting in the last `staleRideDays` days (`ride-config.json`, default 7, cutoff inclusive). Closed hours don't count, because queue-times keeps listing a ride through a refurbishment as closed. A stale ride's history is removed before anything else is derived from it, so it is not trained or forecast, stays inactive in `RideCatalog`, cannot be a headliner, and does not shift the crowd-calibration anchors (left in, a closed headliner would make the score read low for the whole refurbishment). A ride returns as soon as it posts one open hour
5. Keep only park days **before the issue date** (the run's Pacific date; that day is only partly observed when the run starts) and pivot them to the wait grid (`history_grid`). Build the training set: every open hour × each of `TRAINING_HORIZONS`, each row with its own issue date and that date's context (see [Features](#features-23-in-feature_names-order)). Resolve headliners; build one crowd calibration per park from the unexpanded hours
6. `train_ride_models(...)`: one global model; each (park, ride) gets its view of it, its hourly means (too little history) or, if the runtime guard trips, the seasonal-naive baseline. If no model trains at all (for example, no open hour anywhere for a week, which means collection is down), raise, so an empty forecast is never reported as a success
7. Fetch `DateContext` for the slots and measure context coverage: the share of training (park, day)s, and of slots in the next 7 park days, with a known tier and known weather. Below 90% for the next 7 days logs a WARNING naming the sync workflow
8. `create_model_run()`: one `ModelRun` row with the model and feature versions, aggregate CV metrics (`meanCvMae` over the boosted rides only), the runtime guard's state (`guard`: rows, model and baseline MAE, ratio, limit, tripped) with `guardedRideCount` and `guardedRides` (`[[park, ride], ...]`, see [Runtime guard](#runtime-guard-p6-dec-2026)), `staleRideCount`, `contextCoverage` (`{"training": {n, tier, weather}, "serving": {n, tier, weather}}`) and `timings` (seconds for `load`, `features` and `fit`; `write` is added at the end)
9. `forecast_slots(...)`: one feature row per ride × (park day, hour) issued today, one model call per ride; both half-hour slots of an hour share its prediction. One crowd score per slot per park
10. Writes, all upserts:
   - `DailyForecast` slots, `ON CONFLICT ("rideId", "forecastFor")`;
   - `RideCatalog`: every ride in every park in the history is marked inactive, then each active (non-stale) ride is upserted as active with its latest name. The website reads forecasts only for active rides, so a stale ride's older forecast rows stop showing without being deleted;
   - `ParkDayForecast` (the 75th percentile of the day's slot crowd scores) and `RideDayForecast` (mean and max slot wait, mean confidence), one row per park/ride per day;
   - `ForecastEvaluation` rows for horizons of 0, 1, 3, 7, 14 and 28 days, with the day's 24 hourly predictions in `predictedHourly`, for the model and, under a second `ModelRun` (`seasonal-naive-v1`), for the baseline on the same rides and slots;
   - then, for every past target still missing one, the actual daily average and the open-hour errors (`maeHourlyOpen`, `maeDailyOpen`, the backtest's primary metrics) from the `HourlyWait` view (no retention cap, because the view includes archived hours).

Run time: on Dec 2026 data (about 240k open hours, 2.1M training rows for 50 rides) loading and building features takes under 10 s, and the five LightGBM fits (four CV folds and the final model) about 35 s on 4 threads, at a peak of about 1.8 GB: well inside train.yml's 20-minute timeout. `ModelRun.metrics.timings` records each run's phases; check it if the timeout ever gets close.

cron-job.org dispatches train.yml at 05:00 Pacific (`common.TRAIN_LOCAL_TIME`), before the parks open, so each run writes all of its issue day plus the next 29 days. train.yml's GitHub schedule is a guarded fallback: GitHub started scheduled runs 7–12 hours late from late October to early December 2026, anywhere from the previous evening to the next afternoon, which made `same_day` cover a different part of the day each run. `--once-per-day` makes the fallback a no-op once today's forecasts exist; see [runbook-cron.md](runbook-cron.md#trainyml-daily-model-training). `ModelRun.trainingCutoff` records when each run really started.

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

### Issue-date features (`features.py`)

A forecast issued on a park date (the **issue date**) may read only park days **before** it: a run starts before the park opens, when the issue date has no complete hour yet. Every wait feature is defined relative to the issue date, not to the target, so a 14-day-ahead row's "last same weekday" is two weeks old, exactly as it is in production.

- **The grid.** `WaitGrid` pivots `HourlyWait` into a dense float array (ride × park day × park hour), `NaN` where a ride was closed or nothing was recorded. Features are array lookups at day offsets, so 2.4M training rows build in seconds. Closed is never 0 minutes.
- **Training rows.** Every observed open hour becomes one row per `TRAINING_HORIZONS` entry (0, 1, 2, 3, 5, 7, 10, 14, 21, 28 days), issued that many days before the target. The model therefore learns from the lags it really has at each horizon (a 28-day row's last same weekday is five weeks old) instead of from target-anchored lags it never gets at serving time (P2's systematic long-horizon bias). The horizon itself is **not** a feature: a model over every ride learned "28 days out means waits will have risen" from rows straddling a level change (see [model decisions](#model-decisions-p5-dec-2026)).
- **Serving rows.** `serving_rows(grid, rides, targets, issue_date)` builds the same row for a future slot. `tests/test_parity.py` checks that a training row equals the serving row issued `h` days earlier, bit for bit, on the nightly grid (`history_grid`), the backtest's full grid and a minimal grid.
- **Leakage.** `tests/test_leakage.py` replaces everything from the issue date on with 999-minute waits and requires identical output on every path: features, baseline, training rows, CV folds, the backtest and the nightly job.

### Training

`train_ride_models(grid, training, before_day, ride_keys, cross_validate=True)`:

- Uses the rows whose target day is before `before_day` (the issue date); `generate_forecasts` has already removed stale rides
- A ride with fewer than `MIN_SAMPLES` (200) **open hours** (not expanded rows) falls back to per-hour mean waits, with confidence `FALLBACK_CONFIDENCE` (0.3)
- Every other ride's rows go into **one** LightGBM model. `with_ride_columns` appends two categorical columns: `park_id` and `ride_code`, the ride's index in the grid, so the same queue-times ride ID in two parks stays two rides. Each ride gets a `RideModel`, the shared booster seen from that ride: its `predict(X)` takes the usual `FEATURE_NAMES` columns
- `lightgbm.train` with `objective="l1"` (the metric everywhere is MAE), 400 rounds, `learning_rate=0.05`, `num_leaves=63`, `min_data_in_leaf=200`, feature and row subsampling 0.8, `lambda_l2=1`, `cat_smooth=10`, `seed=42`, `deterministic=True`, 4 threads: a rerun on the same data gives the same forecasts
- CV: issue-date walk-forward over all rows (`issue_date_folds`, 4 folds). The distinct target days are cut into consecutive blocks; fold *k* trains on rows whose **target** is before block *k* and validates on rows **issued** inside it, so a 28-day-ahead validation row is scored by a model that saw nothing after its issue date. A ride's `cv_mae_minutes` is its mean MAE over the folds that validate it, on its own rows. Then the final model is fitted on every row
- **Runtime guard**: if, on the latest fold, the model's MAE over every boosted ride exceeds `GUARD_RATIO` (1.05) × the seasonal-naive baseline's MAE on the same rows, every boosted ride publishes the baseline instead. See [Runtime guard](#runtime-guard-p6-dec-2026)
- Returns `TrainedRides(models, guard)`: `models` is `Dict[(park_id, ride_id), TrainedModel]` (`model`, `confidence`, `cv_mae_minutes`, `hour_means`, `global_mean`, `guarded`), `guard` the latest fold's `PairedErrors` (`None` without CV). `hour_means` and `global_mean` come from the ride's open hours, not the expanded rows

**Confidence** = `clip(1 − cv_mae / max(global_mean, 1), 0, 1)`. If no CV fold validates the ride, it is 0.3, never 1.0.

#### Model decisions (P5, Dec 2026)

Same 44 origins and paired, origin-resampled comparison as the [feature decisions](#feature-decisions-p4-dec-2026), against the per-ride XGBoost of P4:

| Model | Δ hourly_open MAE (min), mean of 6 horizons | Synthetic test |
|---|---|---|
| One LightGBM over every ride, L1, with `horizon_days` | −0.42 [−0.53, −0.31] | **Fails** at h28: bias +2.3 |
| One LightGBM, Tweedie (power 1.3), with `horizon_days` | −0.36 [−0.47, −0.25] | Fails at h28 |
| **One LightGBM, L1, without `horizon_days`** (shipped) | **−0.42 [−0.53, −0.32]**; h0 5.83, h1 6.07, h3 6.16, h7 6.20, h14 6.52, h28 6.24 against the baseline's 6.67, 6.62, 6.73, 6.99, 7.12, 7.18 (rerun from the committed code) | Passes: h28 bias −0.01 |
| Two-stage: park-day level (LightGBM) × the ride's hourly share of it | −0.01 [−0.23, +0.21]; h28 +0.84 worse | — |

With `horizon_days`, the global model learned from rows straddling the synthetic world's level shift that a 28-day gap means waits rise, and extrapolated it. Without it, real-data accuracy is unchanged (+0.00 [−0.05, +0.05]); the lags' own ages tell the model how stale they are. Regularizing harder (`num_leaves=15`, `min_data_in_leaf=1000`, or `lambda_l2=10`) did not remove the bias. Quantile intervals were not added: nothing stores or shows an interval yet, and confidence stays the per-ride CV score.

#### Runtime guard (P6, Dec 2026)

The model must never publish worse forecasts than the baseline it is scored against. Each night's CV already scores the model on held-out, issue-date rows, so the guard reuses the **latest fold** (trained on the most history, validated on the most recent block):

- The absolute errors of the model and of the `seasonal_naive` feature (the same values `baseline.py` publishes and evaluates) are pooled over every boosted ride's validation rows **that have a baseline**, so both sides cover the same rows (`model.PairedErrors`).
- If there are at least `GUARD_MIN_ROWS` (200) such rows and the model's error sum is **more than** `GUARD_RATIO` (1.05) × the baseline's, the guard trips: every boosted ride becomes `TrainedModel(model=None, guarded=True)` and publishes its `seasonal_naive` column, rounded and clipped like any prediction, or its hour mean (then its overall mean) where the baseline has no value. 1.05 is the acceptance margin; never loosen it to keep a model.
- A guarded ride's `cv_mae_minutes` is its own baseline MAE on that fold, and its confidence comes from that through the usual formula (`FALLBACK_CONFIDENCE` if the fold never validated it). Fallback rides (under `MIN_SAMPLES`) are never guarded; without CV (`cross_validate=False`) there is no guard.
- Every run records the guard's state in `ModelRun.metrics.guard` (`rows`, `modelMae`, `baselineMae`, `ratio`, `limit`, `tripped`), so shrinking headroom shows before it trips, plus `guardedRideCount` and `guardedRides`. A trip logs a WARNING; guarded rides are not counted in `boostedRideCount` or `meanCvMae`.
- **Alerting:** the daily `freshness.yml` check fails (and GitHub emails) when the newest run's guard tripped, and adds a non-failing warning when its ratio is above 1.0. See [runbook-cron.md](runbook-cron.md#freshnessyml-forecast-freshness).

The guard only sees CV. A bug that exists only at serving (train/serve skew) is outside it; `tests/test_parity.py` and `tests/test_leakage.py` cover that.

**Why model-wide and the latest fold only.** A per-ride guard was built first and backtested with `--cross-validate` on 7 weekly origins (Oct 23 – Dec 4, 06:00 Pacific). The variants were then replayed from the recorded CV evidence against P5's cells (the replay of the per-ride, all-folds variant matched its real run exactly):

| Guard | Rides guarded per origin | Δ hourly_open MAE vs no guard (min), mean of 6 horizons | h0 |
|---|---|---|---|
| Per ride, all 4 folds pooled | 7–14 | +0.010 [−0.04, +0.06] | **+0.097 [+0.04, +0.15]** |
| Per ride, latest 2 folds | 6–13 | +0.002 [−0.05, +0.05] | +0.083 [+0.01, +0.15] |
| Per ride, latest fold | 0–4 | **+0.013 [+0.004, +0.023]** | +0.032 |
| Per ride × horizon, latest fold | 2–5 | **+0.015 [+0.007, +0.024]** | +0.036 [+0.00, +0.07] |
| **Model-wide, latest fold** (shipped) | 0 (ratio 0.91–0.925) | 0 | 0 |

Every per-ride variant guarded rides the model then beat in the following weeks, mostly low-wait rides where the two are within noise of each other, so one ride's CV evidence does not predict which of them wins next. Pooled over every ride, the model's latest-fold MAE is 8–9% under the baseline's, far from the 1.05 limit, so the guard stays quiet on a healthy model and costs nothing, and trips when the model breaks everywhere (a bug, a bad feature, a collection gap). Earlier folds are weaker (less training history) and would lower the bar for no reason.

**Headliners:** `headlinerRideIds` in `ride-config.json` when set; otherwise the top quartile of rides by mean open hourly wait (ties broken by ride ID).

### Features (18, in `FEATURE_NAMES` order)

| Feature | Notes |
|---|---|
| `hour` | Park-local hour (0–23) |
| `weekday` | 0 = Monday … 6 = Sunday, of the target day |
| `month` | 1–12 |
| `is_weekend` | 1.0 on Saturday/Sunday |
| `tier` | Disney demand tier 0–5; `NaN` without a `DateContext` row |
| `has_special_event` | 1.0 if a ticketed event, 0.0 if the row has none; `NaN` without a row |
| `is_holiday` | 1.0 if a US/CA holiday, from the date |
| `is_school_break` | 1.0 during a SoCal school break, from the date |
| `temp_high` | High °F as known on the issue date (see [Date context](#date-context)); `NaN` if unknown |
| `temp_range` | `temp_high − temp_low`; `NaN` if either is unknown |
| `is_rainy` | 1.0 if precipitation ≥ 2.5 mm; `NaN` if unknown |
| `precip_mm` | Total precipitation, mm; `NaN` if unknown |
| `is_extreme_heat` | 1.0 if `temp_high` > 95°F; `NaN` if unknown |
| `same_weekday_1`, `same_weekday_2` | Same ride and hour on the last and second-to-last same weekday **before the issue date** (`target − 7·(h//7 + 1)` and one week earlier); `NaN` if closed then, never skipped to an older week |
| `recent_mean_7d`, `recent_std_7d` | Same ride and hour over the 7 days before the issue date; `NaN` for an empty window, and the std is `NaN` with fewer than 2 values |
| `seasonal_naive` | The seasonal-naive baseline's value for the row (see [below](#seasonal-naive-baseline-baselinepy)): the model learns a correction to the yardstick |

Unknown waits are `NaN`, which LightGBM handles as missing rather than as a zero-minute wait. The matrix is float32 and built in chunks of 250k rows to bound memory.

#### Feature decisions (P4, Dec 2026)

Each candidate was backtested against the P3 feature set on the same 44 origins (06:00 Pacific, Oct 23 – Dec 5 2026). Differences are paired `hourly_open` MAE averaged over the six horizons, with a 90% interval from resampling whole origins. A removal was kept if it was no worse, an addition only if its interval excluded zero **and** `tests/test_synthetic_accuracy.py` still passed.

| Change | Δ MAE (min) | Outcome |
|---|---|---|
| Remove `hour_x_weekday`, `hour_x_weekend`, `month_x_weekday`, `month_x_school_break` | −0.01 [−0.07, +0.05] | **Removed**: no worse, and trees find interactions themselves |
| Add `day_of_year` | +0.04 [−0.08, +0.16] | Rejected: worse at h3 and h14 |
| Add `days_to_nearest_holiday` (signed) | −0.15 [−0.23, −0.07] | Rejected for now. About 60% of the gain was within 3 days of a holiday; the rest came from days far from any holiday (Halloween weekend), where the feature acts as a date proxy. It also failed the synthetic test at h28 (2.87–3.03 against a 2.85 limit), even windowed to ±3 days, by absorbing a level shift. The backtest window is around Thanksgiving, so revisit with more seasons of data |
| Add `hours_since_open`, `hours_until_close` | −0.01 [−0.04, +0.01] | Rejected: not significant. Tested on a proxy (the park's observed hours on the reference same weekday), because the stored schedule (`openingTime`/`closingTime`) does not exist before Dec 2026 |
| Add the ticketed-event type | — | Not testable: `DateContext.specialEvent` holds one generic label ("Special Ticketed Event") on 6 days, so it carries no more than `has_special_event` |

### Date context

An unknown value is `NaN`, never a stand-in default; the model learns a missing-value branch. Before `FEATURE_VERSION` `…-v2`, a missing `DateContext` silently became tier 0, 75°F and "not a holiday", which the model could not tell from real values. That mattered: the sync ran only monthly until late November 2026 and failed every day from Nov 23 to Dec 6, so DCA had context for 1 of 554 open days.

| Value | Training rows (days that happened) | Nightly forecast slots |
|---|---|---|
| `is_holiday`, `is_school_break` | Derived from the Pacific date (`calendar_dates.py`); always known | Same |
| `tier`, `has_special_event` | The stored `DateContext` row; unknown without one. A row with no ticketed event is a known 0 | Same |
| Weather | `context_as_of`: as known on the row's issue date. The observed day stands in for the forecast up to 16 days ahead; climatology beyond | `DateContext`: the sync's forecast up to 16 days, climatology beyond |
| `is_rainy`, `is_extreme_heat` | Derived from precipitation (≥ `rainyPrecipMm`) and the high (> 95°F) | Same |

Since P3 each training row has a horizon, so a row issued more than 16 days ahead gets climatology, as the forecast would have (decision 16A). Observed weather inside 16 days is still better than a real forecast, which flatters short-horizon weather gains; check them with the backtest's `--no-weather`.

Tier can't be backfilled: ThemeParks.wiki publishes only forward schedules. From Dec 2026 the sync also stores `openingTime`, `closingTime` and `llmpPriceCents`, for features to be tested in P4.

Holidays and school breaks have one implementation, `src/lib/calendar.ts`. `npm run calendar:dates` writes every flagged date for 2015–2035 to `src/lib/calendar-dates.json`; a Jest test fails while the file is stale, and `tests/test_calendar_dates.py` fails once it no longer covers two years ahead. A date outside the file raises rather than reading as "not a holiday".

Weather constants (coordinates, the 16-day forecast horizon, the rain threshold and the monthly normals) live in `src/lib/weather-config.json`, read by `weather.ts` and `weather.py`.

**Backfilling observed weather** (once, after the migration; the nightly job keeps the last 10 days current):

```bash
cd ml-service
python weather.py --start 2024-07-01      # --end defaults to yesterday (Pacific)
```

It requests one calendar year per call and upserts, so reruns are safe. Days the archive has not filled yet are skipped.

### Prediction

`predict_waits(tm, X, hours)` predicts every row for one ride in one call.
- A fallback ride (no learned model) gets its per-hour mean wait, or its overall mean for an hour it has never seen.
- A guarded ride (the runtime guard tripped) gets its `seasonal_naive` feature, or the fallback where that is `NaN`.
- Predictions are clipped to 0–300 minutes and **rounded** to whole minutes (before P3 they were truncated, about half a minute low on average).
- No rows return an empty array; mismatched rows and hours, or a matrix with the wrong number of columns, raise `ValueError`.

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

## Evaluation and backtest

Every model change is judged against a yardstick, not by eye.

### Seasonal-naive baseline (`baseline.py`)

For a target (park, ride, date, hour), the baseline is the **median open wait at the same weekday and hour over the 4 weeks before the issue date**. If there is none, it uses the median at that hour over the 14 days before the issue date. If that is also empty, it uses the ride's mean over the 35 days before the issue date. It never reads the issue date (the run's Pacific date) itself, because that day is only partly observed when the run starts. Inputs come from `HourlyWait`. There is one vectorized implementation, `features.seasonal_naive_values`, which is also the model's `seasonal_naive` feature.

Each night `issue_baseline_evaluations` writes the baseline's daily means as `ForecastEvaluation` rows under their own `ModelRun`, with the same horizons as the model. It reads `HourlyWait` for the 35 park days before the issue date. To compare the two once actuals are in:

```sql
SELECT run.version, evaluation."horizonBucket",
       round(avg(evaluation."maeHourlyOpen")::numeric, 2) AS hourly_open,
       round(avg(evaluation."maeDailyOpen")::numeric, 2) AS daily_open,
       round(avg(evaluation.mae)::numeric, 2) AS daily_all_slots, count(*)
FROM "ForecastEvaluation" evaluation JOIN "ModelRun" run ON run.id = evaluation."modelRunId"
WHERE evaluation.mae IS NOT NULL
GROUP BY 1, 2 ORDER BY 2, 1;
```

`hourly_open` and `daily_open` are the backtest's metrics of the same name, computed from `predictedHourly`; rows recorded before that column existed have them NULL. `daily_all_slots` (the old `mae`) averages closed and late-evening slots into the prediction and is kept only for continuity.

### Backtest (`backtest.py`)

```bash
cd ml-service
export DATABASE_URL="<Supabase pooler URL>"   # read-only transaction; the transaction pooler (6543) works
python backtest.py --first-issue 2026-10-23 --last-issue 2026-12-05 --every 1 --output /tmp/backtest.json
python backtest.py --first-issue 2026-10-23 --last-issue 2026-12-05 --origins production   # validate the harness
python backtest.py --first-issue 2026-10-23 --last-issue 2026-12-05 --origin-local-time 22:17   # a late fallback run
```

`--origins` picks the origins (the moments the job is replayed at):
- `nightly` (default): the scheduled pre-open run, 05:00 Pacific (`common.TRAIN_LOCAL_TIME`) on each issue date, every `--every` days. Use it to compare models, because every model gets the same origins. **Model changes are accepted on these origins**: the new model must match or beat the current one on `hourly_open` at every horizon, with the baseline reported beside it.
  - `--origin-local-time HH:MM` puts each origin at another Pacific wall-clock time on its issue date (DST-aware), for example `22:17` to see what a late-evening fallback run gets. Not allowed with `--origins production`.
- `production`: each recorded run of the current `MODEL_VERSION` in the date range, at its `trainingCutoff`. Days with no run have no origin. Use it to check the harness: the report's `replay vs prod` column is the backtest's ride-day prediction minus the one production stored for the same run, ride and day, so it doesn't depend on how actuals are defined. `--every` is refused here.

`--model-version` (default: the current `MODEL_VERSION`) picks whose recorded runs are the production comparison and the `production` origins. `--no-weather` makes every weather value unknown, in training and at the slots: the ablation for checking where a weather gain comes from. `--cross-validate` runs the nightly CV at every origin, so the [runtime guard](#runtime-guard-p6-dec-2026) can fire as it does in production; it costs 4 extra fits per origin, so pair it with `--every 7`. The log shows each origin's guard state and guarded-ride count, and the report header says the guard was on.

For each origin, the backtest does what the nightly job would have done then:
1. Keep only park days before the origin's issue date (its Pacific date).
2. Apply the stale-ride rule, headliners and crowd calibration as of that moment.
3. Train without CV (`train_ride_models(..., cross_validate=False)`, which gives the same final model but no guard; `--cross-validate` turns both on) on training rows whose target is before the issue date.
4. Build the slot features through `forecast_slots`, the function the nightly job uses.
5. Predict the slots `h` park days ahead.

The baseline predicts the same slots. The grid, contexts and the full training set (every horizon, every day) are built **once**; each origin slices the rows before its issue date, which is safe because every row only reads days before its own issue date (`tests/test_leakage.py`). Time on Dec 2026 data: about 40 s to load and build, then about 15 s per origin (61 rides); peak memory about 1.3 GB.

Metrics, per horizon, as MAE, bias (predicted − actual) and n:

| Metric | Definition | Use |
|---|---|---|
| `daily_all_slots` | Production's `ForecastEvaluation`: mean over every slot of the day (closed hours included) against the day's open-sample mean | Checks the harness against the recorded production numbers, which the CLI prints alongside |
| replay vs prod | Backtest ride-day prediction minus production's stored `predictedAvgWait`, same run, ride and day; only with `--origins production` | Checks the replay itself, without actuals |
| `hourly_open` | Each open park hour; model and baseline **paired** on the same cells | Primary metric |
| `daily_open` | Each park day over its open hours, weighted by open samples | Daily view of the same |

Known differences from the recorded production numbers:
- raw rows from before the last archive are hourly now, where they were 30-minute then;
- tier and special event come from the latest `DateContext` rows, not the values at issue time;
- target-day weather follows `context_as_of`: the observed day stands in for the forecast up to 16 days ahead, and climatology beyond, as the sync does. Observed weather is better than a real 7–16-day forecast, so check any weather gain with `--no-weather`;
- before the cron-job.org trigger, real runs started at scattered times (see above), so `--origins nightly` and the recorded production numbers cover different parts of `same_day`. The two production runs that started near 22:00 Pacific (Oct 24 and Dec 2) recorded `same_day` errors of 8.6 and 13.5 minutes with a strongly negative bias.

## DCA Kaggle Historical Import

One-time backfill of DCA history into `HourlyWaitSummary`:

```bash
cd ml-service
python import_dca_kaggle_history.py                        # needs DATABASE_URL
python import_dca_kaggle_history.py --dry-run --limit 1000 # parse only
python import_dca_kaggle_history.py --dataset-path ./dca   # use an already-downloaded copy
```

It can also be run from GitHub with the manual `import-dca-history.yml` workflow, which has a `dry_run` input. It does not log to `CollectRun`.

It downloads `tivory27/disney-california-adventure-wait-times`, maps DCA ride names (including seasonal aliases) to queue-times ride IDs, drops zero waits and excluded rides, and inserts hourly buckets with `ON CONFLICT DO NOTHING`, so reruns are safe. Kaggle rows have no `DateContext`, so their tier and special event are unknown (`NaN`); holidays come from the date and weather from `WeatherObservation`.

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

`WeatherObservation` needs more than its migration before the code that reads it merges:
1. apply the migrations (`npx prisma migrate deploy`), including `20261207000000_hourly_wait_view` if it isn't live yet;
2. backfill observed weather: `python weather.py --start 2024-07-01`;
3. merge.

Skip step 2 and the job still runs, but training rows have unknown weather while forecast slots have a forecast: a train/serve mismatch until the backfill runs. Check `ModelRun.metrics.contextCoverage.training.weather` after the first run; it should be close to 1.

The P3 issue-date model (`xgboost-per-ride-v3`) also writes `ForecastEvaluation.predictedHourly`, `maeHourlyOpen` and `maeDailyOpen`: apply `20261209000000_forecast_evaluation_open_hours` before it merges, or the nightly insert fails. After the first run, check `ModelRun.metrics.timings` against the 20-minute timeout.
