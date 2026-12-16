# Runbook: Tests

| Suite | Command | Needs | In CI |
|---|---|---|---|
| Jest unit, route and component tests | `npm test` | nothing (Prisma is mocked) | yes |
| Web SQL integration (Jest) | `npm run test:integration` | local Postgres | yes |
| pytest unit | `cd ml-service && python -m pytest -q` | nothing | yes |
| pytest integration | `cd ml-service && python -m pytest -m integration` | local Postgres | yes |
| Playwright e2e | `npm run test:e2e` | Chromium download, Groq key | no |

CI (`.github/workflows/ci.yml`) also runs `tsc`, eslint, `next build` with placeholder env (no database), and `actionlint` on the workflow files.

## Everything at once

```bash
npx tsc --noEmit          # types
npm run lint              # eslint (flat config, eslint.config.mjs)
npm test                  # jest
npm run build             # next build: must pass without a database
cd ml-service && python -m pytest -q
```

The integration suites need the database below.

---

## Jest

```bash
npm test
npm test -- --coverage                  # writes coverage/ (gitignored)
npm test -- tests/lib/crowd.test.ts     # one file
```

Prisma is mocked globally in `tests/setup.ts`, so no unit test touches a database.

### Mocking seam: read this before adding a route test

Route tests mock the **lib boundary**, not Prisma:

```ts
jest.mock("@/lib/forecast-queries", () => ({ getRideForecastsForDate: jest.fn(), ... }));
```

Mocking `prisma.$queryRaw` from a route test does not work: every raw query goes through that one mock, so a test cannot give the ML read and the historical read different rows. The SQL lives in `src/lib/forecast-queries.ts` so that routes and `forecast.ts` can mock each query separately. The SQL itself is tested against Postgres (below).

### Coverage map

| Area | File |
| --- | --- |
| Bearer auth, fail-closed + constant-time | `tests/lib/auth.test.ts` |
| Sliding-window rate limiter and 429 helper | `tests/lib/rate-limit.test.ts` |
| CDN cache headers | `tests/lib/http.test.ts` |
| Bounded concurrency, failure isolation | `tests/lib/concurrency.test.ts` |
| Crowd score, scale, bands, legend, wait colors | `tests/lib/crowd.test.ts` |
| Open-Meteo parsing + climatological fallback | `tests/lib/weather.test.ts` |
| queue-times.com parsing, exclusions, failure modes | `tests/lib/queue-times.test.ts` |
| Chat system prompt, missing-key guard, narration prompt | `tests/lib/groq.test.ts` |
| ThemeParks.wiki tiers and raw schedule values, holiday + school-break calendar, `syncDateContext` | `tests/lib/date-context.test.ts` |
| `calendar-dates.json` is current with `calendar.ts`; `buildCalendarDates` | `tests/lib/calendar-dates.test.ts` |
| Park-local date/time conversion | `tests/lib/park-time.test.ts` |
| Monthly crowd aggregation, per-date score, ML → historical resolution; `resolveDayForecast` fallback policy, park scoping and error propagation | `tests/lib/forecast.test.ts` |
| Forecast query parameters + number coercion | `tests/lib/forecast-queries.test.ts` |
| `DATABASE_URL` resolution and normalization | `tests/lib/database-url.test.ts` |
| Accuracy table filter/sort | `tests/lib/accuracy-filters.test.ts` |
| `/api/forecast`: response per source, park scoping and default, staleness, validation, caching | `tests/api/forecast.test.ts` |
| `/api/forecast/narration`: park scoping, null narration without data or on Groq failure, validation | `tests/api/narration.test.ts` |
| `/api/forecast/rides/[rideId]` | `tests/api/forecast-ride.test.ts` |
| `/api/calendar` | `tests/api/calendar.test.ts` |
| `/api/accuracy`: MAE, buckets, per-ride, BigInt coercion, 429 | `tests/api/accuracy.test.ts` |
| `/api/accuracy/rides/[rideId]`: ordering, coercion, park/limit validation, 429 | `tests/api/accuracy-ride.test.ts` |
| `/api/live`: response, 502s, 429 on cache-busting query strings | `tests/api/live.test.ts` |
| Every API route is Bearer-guarded or rate-limited with a unique bucket | `tests/api/route-guards.test.ts` |
| `/api/chat`: selected trip date and park context, park validation, degraded live/forecast lookups | `tests/api/chat.test.ts` |
| Components: `AccuracyChart`, `ChatAssistant`, `ChatMarkdown`, `LoadingScreen`, `WaitTimesView`, and the startup-data warmup | `tests/components/*.test.tsx` |

---

## Local Postgres for the integration suites

Both integration suites run against a disposable Postgres 17 with the Prisma migrations applied:

```bash
docker run -d --rm --name disney-it-pg -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=disney_test -p 55432:5432 postgres:17
DATABASE_URL=postgresql://postgres:postgres@localhost:55432/disney_test npx prisma migrate deploy
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:55432/disney_test

npm run test:integration                                   # web SQL
(cd ml-service && python -m pytest -m integration)         # ML jobs + migrations

docker stop disney-it-pg
```

Every test truncates the app tables, so both suites refuse any host but localhost. Without `TEST_DATABASE_URL` they skip; CI sets `REQUIRE_INTEGRATION_DB=1` so a missing database fails instead.

### Web SQL integration (`tests/integration/`)

`jest.integration.config.ts` runs these without the global Prisma mock. `tests/integration/forecast-queries.test.ts` runs every query in `src/lib/forecast-queries.ts`, checking:
- Pacific-day bounds, including 23:30 slots that fall on the next UTC date and a 25-hour DST day;
- rounding and the newest ride name, including a newest row that is excluded from the averages;
- historical queries return only rides active in `RideCatalog`;
- weekday, hour, lookback and closed-row filters;
- the 2× recent-year weighting;
- the `JobKind` filter.

### ML integration (`ml-service/tests/integration/`)

Marked `integration` and deselected by default (`pytest.ini`). `conftest.py` provides `pg` (a truncated autocommit connection) and `insert_raw` (one raw `WaitTimeRecord`). They cover what mocks can't:
- real SQL, transactions and rollback;
- the `JobKind` enum cast;
- archive bucketing across both DST transitions, merges, renames and the hour-aligned cutoff;
- forecast retention;
- `check_freshness.fetch_latest_guard`: an empty database reads nothing; the newest run that recorded a guard wins over newer baseline and pre-P6 runs without one, with jsonb types intact; a `null` guard reads as `None`;
- the full `train.main()` on seeded data, including a stale ride that a previous run had listed as active (deactivated, no forecast rows, counted in `staleRideCount`), with the runtime guard's state round-tripping through `metrics` (quiet: ratio under 1.05, no guarded ride);
- the nightly seasonal-naive baseline written beside the model through the real `HourlyWait` view;
- the `HourlyWait` view: open-only averages, NULL for closed hours, per-park keys, the repeated fall-back hour, and **archiving never changes it** (`test_hourly_wait_db.py`);
- views run with `security_invoker`, the Data API roles cannot read `HourlyWait`, and a grant on the view alone exposes nothing;
- `issue_evaluations` and `backfill_evaluations` (`test_evaluations_db.py`): park-day horizons around UTC midnight and DST, in-place reissue, open-sample actuals across raw and archived hours with no retention cap, closed-all-day NULLs, per-park actuals, never rewriting a filled row; `predictedHourly` stored with NULLs for hours not predicted; `maeHourlyOpen` and `maeDailyOpen` score only open hours that have a prediction, read archived hours too, and stay NULL for rows without hourly predictions or with predictions only for closed hours;
- features built from the real `HourlyWait` view equal features built from the same hours in memory (`test_evaluations_db.py`);
- `WeatherObservation` (`test_weather_db.py`): round trip by park date, a refetch replacing values and `fetchedAt`, an inclusive range; contexts joined on each day's Pacific date and park through `fetch_day_contexts` and `as_of_context_for`;
- `train.main()` stores observed weather and records `contextCoverage`, and still succeeds when the archive is down;
- `--once-per-day` against real `ModelRun` rows: a second run on the same Pacific date skips while a forced run trains; the check compares Pacific dates across the UTC midnight and in PDT, and ignores other model versions and the baseline;
- `WeatherObservation` is closed to the Data API, stays revoked even if default grants come back, and RLS hides rows if a grant is added; the new `DateContext` schedule columns are nullable;
- the backtest's production replay (`test_backtest_db.py`): runs picked by Pacific issue date and model version, the origin equal to the stored millisecond `trainingCutoff`, evaluation rows read back with park dates, horizons and NULL actuals, the full `--origins production` CLI pairing a prediction while writing nothing, the `--cross-validate` CLI recording the flag and writing nothing, and the snapshot transaction refusing writes;
- migration backfills applied to pre-existing rows;
- the Data API lockdown under Supabase-like grants;
- a check that every table has RLS.

---

## Playwright (e2e)

```bash
npx playwright install chromium   # one-time, per machine
npm run test:e2e
```

**The browser download is required and is not part of `npm ci`.** Without it every spec fails with `browserType.launch: Executable doesn't exist`.

Playwright starts its own dev server on **port 3100** with `reuseExistingServer: false`, so the suite always runs against the current code. Stop any running `npm run dev` first: Next refuses to start a second dev server for the same directory, whatever the port ("Another next dev server is already running").

E2E is not in CI: it needs a browser download and a live Groq key, and a flaky required check is worse than no check. Run it locally before a release.

---

## pytest (ML service)

Use Python 3.11, as CI does (see [runbook-ml-service.md](runbook-ml-service.md#local-setup)).

```bash
cd ml-service
pip install -r requirements-dev.txt    # runtime deps + pytest + PyYAML
python -m pytest -q                    # unit tests; integration tests are deselected
python -m pytest tests/test_model.py -v
```

### Shared fakes (`tests/conftest.py`)

`fake_db` routes every `common.connect()` to a recording `FakeConnection`, including in modules that imported `connect` by name, and makes the real `psycopg.connect` raise. Tests assert on the exact SQL run, commits and rollbacks, and `fake_db.collect_runs()`.

`no_real_http` (autouse, every test including integration) replaces `httpx.get` with one that raises `NetworkBlocked`. That is not an httpx error, so code that tolerates network failures can't swallow an unstubbed fetch. `open_meteo` serves archive responses from `.days` (`{date: (high, low, precip)}`), or fails every request with `.status`, and records each request's query.

### `tests/test_model.py`
- `train_ride_models`: a ride with enough open hours gets a `RideModel` on the shared booster, a small ride falls back while the others share the model, and only fallback rides fit nothing; `MIN_SAMPLES` counts open hours, not expanded rows; hour means and the global mean come only from hours before the cutoff; a ride with no open hour before the cutoff gets no model; the same ride ID in two parks is two rides (separate codes and levels); rides share one fit but keep their own level; `ride_keys` limits which rides train and other rides never reach the fit; training is deterministic
- `with_ride_columns` appends the park ID and the grid index as float32
- CV: `cross_validate=False` fits only the final model; with CV, one fit per fold plus the final one however many rides; each ride's `cv_mae` is its mean across folds over its own validation rows; no validation evidence never reports confidence 1.0 (it falls back to `FALLBACK_CONFIDENCE`); confidence is relative to the mean (a zero mean counts as one minute) and bounded when CV error exceeds it
- Runtime guard (`PairedErrors`): trips only above `GUARD_RATIO` × the baseline (exactly 1.05× is not) on at least `GUARD_MIN_ROWS` paired rows, a perfect baseline beats any error, both perfect is not a trip; sums and MAEs accumulate, the ratio is `None` for a perfect baseline; its metrics show the headroom whether or not it tripped. Through training: a losing model guards every boosted ride, each with its own latest-fold baseline MAE (checked independently) as confidence; the real model trips on exactly weekly waits, with a WARNING; a model that ties the baseline does not trip (ratio 1.000 logged); one ride losing alone does not trip when the model holds overall; only the latest fold decides (bad earlier folds don't trip, a bad latest fold does); too few paired rows, `cross_validate=False`, no boosted ride and no possible fold mean no trip or no guard; fallback rides are never guarded; a guarded ride the latest fold never validated gets `FALLBACK_CONFIDENCE`; the guard pairs only latest-fold rows that have a baseline, while each ride's CV MAE still covers every fold. Tests of training mechanics use the `unguarded` fixture, because the weekly synthetic waits make the baseline nearly perfect
- `predict_waits`: whole minutes within 0–300, **rounded, not truncated**; the fallback predicts the hour mean, then the global mean; a guarded ride publishes its rounded, clipped `seasonal_naive` column, or the hour mean, then the global mean, where that is `NaN`; no rows never calls the model; mismatched rows and hours, and a matrix with the wrong columns (guarded rides too), raise
- Headliners: explicit config wins; otherwise the top quartile by mean wait, at least one, ties broken by ride ID; empty history gives none
- Crowd score: calibration maps P50/P75/P90 anchors to 50/75/90 from daytime hours only, sparse history uses the config fallback, the index weights headliners without a ride-count factor, scores stay within 0–100, and the constants match `ride-config.json`

### `tests/test_features.py`
- `WaitGrid`: each wait at its ride, day and hour and `NaN` elsewhere; bounds default to the data; waits outside the days or rides are dropped; reading outside the grid is `NaN`, not an error; `window_mean` over a day range; wrong-shaped values are rejected
- `issue_rows` rejects a target before its issue date, an impossible hour and ragged columns
- Issue-date lags: the latest same weekday before the issue date at every horizon; a closed same weekday is `NaN`, never skipped or zero; recent stats cover the 7 days before the issue date; the std of one value is `NaN`; no history makes every wait feature `NaN`; an issue date before the grid reads nothing
- Seasonal naive: the median of the 4 weeks before the issue date, never the issue date or later; the 14-day same-hour fallback; the ride-mean fallback reads only its 35-day window; matches a plain-Python reading of the rule on random data
- Context: unknown is `NaN`, never a default; a known "no event" is 0; `temp_range` needs both temperatures; rain at the shared threshold; extreme heat above 95°F; calendar values from the park date; removed `DateContext` fields are rejected; `context_for` is asked with (park, target, issue) and computed once per unique key
- `feature_matrix`: every feature, in order, float32; built in chunks equals one pass; no rows is empty
- Training rows: one row per open hour per training horizon, stopping before the cutoff day, sorted by ride then target day; a negative horizon is rejected; `ride_slice` selects one ride before a day
- `issue_date_folds`: every validation row was issued after all its training targets; training windows expand; long-horizon rows validate in the block of their issue date; too few days gives no fold
- `serving_rows` covers every ride and target and skips unknown rides; `FEATURE_LOOKBACK_DAYS` covers every rule

### `tests/test_parity.py`
Train/serve parity, bit for bit, across DST changes, data gaps, a ride's refurbishment and both parks:
- the nightly grid (`history_grid`), the backtest's full grid and a minimal 35-day grid give identical serving features at horizons on both sides of every same-weekday boundary;
- each training row equals the serving row issued that many days earlier;
- training rows carry the context of their own issue date.

### `tests/test_leakage.py`
Every path is run on clean history and on history where every hour from the issue date on is 999 minutes, and must give identical output: serving features at 8 horizons, the baseline, training rows before a day, each CV fold's training rows (poisoned from its validation block on) and the backtest at a 06:00 and a 22:17 origin. A first test checks that the poison really changes the grid. The nightly job's own poison test is in `test_pipeline.py`.

### `tests/test_synthetic_accuracy.py`
An end-to-end accuracy check on synthetic history with a known level shift (about 40 s): at h14 and h28 the model's bias is under 1 minute and its MAE is at most 1.05× the seasonal-naive baseline at h7, h14 and h28, and every origin, ride and hour is scored. A control emulating P2's target-anchored lags must show the long-horizon bias, so the check cannot pass vacuously.

### `tests/test_collect.py`
- **Egress guard**: `collect.main()` runs only the `WaitTimeRecord` upsert and the `CollectRun` insert, with no SELECT at all
- queue-times down, malformed or empty → failed run logged, nothing written

### `tests/test_pipeline.py`
- `build_forecast_slots` uses Pacific days and skips midnight–8 AM; empty after 23:30; includes a slot exactly at now; 32 slots on both DST days
- `build_serving_projection_rows`: the daily crowd score uses `crowdDailyScorePercentile` from config, one row per park day, ride rows are the day's mean and max
- `load_hourly_history`: names first, then every open hour with no date bound and no names per row; excluded rides dropped by ID and by name, per park
- Contexts: `as_of_context_for` uses the stored tier with observed weather near the issue date and climatology beyond the forecast horizon, and `use_weather=False` drops weather; `stored_context_for` is what the sync wrote whatever the issue date; `fetch_day_contexts` asks for every park and day and reads nothing for nothing; `fetch_date_contexts` keeps a NULL tier or weather unknown
- `history_grid` ends the day before the issue date, always covers the feature lookback, starts at the oldest hour
- `forecast_slots`: both half-hour slots get their hour's prediction and the model's confidence; rides without a model are skipped and fallbacks are used; a guarded ride publishes exactly `baseline_slot_predictions`, rounded, at horizons 0–28; serving asks the stored context of each slot day
- `create_model_run`: a tripped guard's state is recorded with its rides sorted in `guardedRides`, counted in `guardedRideCount` and kept out of `boostedRideCount` and `meanCvMae`; a quiet guard still records its ratio; no CV evidence records `guard: null`; `generate_forecasts` records the guard training returned
- `generate_forecasts` reads nothing when there are no slots, raises when no model trains, sets `REPEATABLE READ` first, upserts one row per ride per slot without committing, writes evaluations with 24 hourly predictions (`None` before opening), records phase timings and the current versions, and reads observed weather only up to the issue date
- **Leakage guard**: nothing from the issue date on changes the nightly job's forecasts
- `PARK_CLOSED_LOCAL_HOURS` matches `FORECAST_FIRST_LOCAL_HOUR` in `src/lib/forecast-queries.ts`

### `tests/test_calendar_dates.py`
- `calendar-dates.json` covers the oldest history and today plus two years, sorted and unique
- Known holidays and school-break edges; a date outside the generated years raises

### `tests/test_weather.py`
- The config matches `weather-config.json`; normals must cover 12 months
- Archive client: Pacific days in °F and mm, unfilled days skipped, ragged columns rejected, one request per calendar year, 400 not retried, 503 retried then raised
- `WeatherObservation` upsert (midnight-UTC keys, conflict update, nothing to write runs nothing) and inclusive reads
- `refresh_recent_observations`: the 10 Pacific days before today; survives network and malformed responses, but not programming errors
- Backfill CLI: complete days only, defaults to yesterday in Pacific time, rejects an end before the start, needs a database URL

### `tests/test_date_context.py`
- `with_weather` keeps the stored tier and event and never the stored forecast; no row means unknown tier and event
- `context_as_of`: observed weather up to 16 days ahead (inclusive), climatology of the target month beyond, unknown without an observation; a target before the issue date raises
- Coverage shares, empty input, and shortfalls at the 90% threshold

### `tests/test_context_coverage.py`
- `generate_forecasts` records `contextCoverage`: the next 7 park days of slots only, both shares; full context is quiet, none or missing weather warns, context beyond the week doesn't count
- Training coverage counts observed weather, not stored forecasts

### `tests/test_stale_rides.py`
- `staleRideDays` comes from `ride-config.json` and must be a positive integer (rejects 0, negatives, floats, strings, `true`, missing)
- `active_ride_keys`: inclusive cutoff, closed-only and never-open rides are stale, a brand-new ride and a ride back from refurbishment are active, the same ride ID is judged per park, naive and Pacific `now` work
- `active_ride_keys` also: only hours that have started count, the current hour counts, the repeated fall-back hour is read as its first occurrence
- `generate_forecasts`: a stale ride gets no slot, daily or evaluation rows, is not trained, stays inactive in the catalogue, is never a headliner, is left out of crowd calibration and does not move the crowd score (fixture has 120 daytime slots so real calibration anchors are used); a park whose rides are all stale is still deactivated; every ride stale raises; `staleRideCount` is recorded; a ride open only today is active but has nothing to train on yet

### `tests/test_baseline.py`
- Seasonal naive:
  - median of the same weekday and hour over the 4 weeks before the issue date;
  - never reads the issue date or later, in any rule;
  - long horizons use the 4 weeks before the issue date;
  - falls back to the same hour over 14 days, then the ride mean over the 35 days before the issue date, then none;
  - keyed per park.
- Slot predictions share their hour's value; daily rows average a day's slots and round like the model's.

### `tests/test_nightly_baseline.py`
- `generate_forecasts` writes a `seasonal-naive-v1` `ModelRun` and baseline evaluations for the same horizons as the model.
- The `HourlyWait` read stops before the issue date.
- Stale rides get no baseline.
- No history, or no evaluation horizon, writes no baseline run.

### `tests/test_backtest.py`
- `score`:
  - the paired hourly metric;
  - open-sample-weighted daily metric;
  - production-compatible daily metric with Python and Postgres rounding;
  - unscored days;
  - per-horizon pooling.
- `backtest`:
  - one point per ride per slot for the requested horizons;
  - horizon 0 is only the slots after the issue time, and a morning origin (a late real run) replays the whole day from 08:00;
  - training uses rows before the issue date, without CV;
  - `cross_validate=True` runs the CV and its guard at every origin and logs each origin's guard state and guarded-ride count;
  - a ride stale at the origin gets no points; an origin with no active ride is skipped; no origins or no horizons means no points.
- Default origins are 05:00 Pacific (`TRAIN_LOCAL_TIME`) on each issue date across DST; `--origin-local-time` origins are that Pacific time on each issue date across DST and respect `--every`; an empty range or a bad step is rejected.
- Production comparison:
  - `stored_daily_mean` rounds like the nightly job;
  - the recorded summary counts only rows with an actual;
  - `prediction_fidelity` pairs the same run, park, ride and park date, takes production's horizon, accepts a naive UTC cutoff, and pairs nothing for scheduled-time origins.
- CLI: defaults to daily nightly origins, refuses `--every` with `--origins production` and unknown sources; accepts `--origin-local-time HH:MM`, rejects a bad value or one combined with production origins; the report names its origin source (including the local time) and shows `—` where a horizon has no numbers.
- Slot contexts as of the issue date: observed weather one day out, climatology at 28 days, stored tier kept; nothing known is an empty context. `use_weather=False` strips weather from training rows and slots. `--model-version` reaches the production-origins query; the report says when weather was off. `--cross-validate` is off unless asked, and the report says when the guard was on (older reports without the field read as off).

### `tests/test_train.py`
- `train.main()` exits non-zero without `DATABASE_URL` / `DIRECT_URL`
- `build_forecast_slots(days=30)` spans exactly 30 Pacific calendar days; the 05:00 Pacific run writes 30 whole days, and a late-evening fallback run still writes 29 full days after tonight
- `--once-per-day`: skips (no training, no `CollectRun` row) when a `ModelRun` of the current version has today's Pacific date, checked on its own autocommit connection with the same instant the run then uses; trains when there is none, when the result is empty, or when the check cannot connect or its query fails (logged); a programming error is not swallowed; without the flag it never checks; no database URL fails without connecting; unknown arguments are rejected
- Observed weather for the 10 Pacific days before today is upserted and committed before `generate_forecasts` opens its snapshot, and counted in the run's rows; an archive outage (400 or 503) is logged and the forecasts still succeed

### `tests/test_archive_main.py`
- Hour-truncated raw cutoff, forecast cutoff, statement shape (two counts, never rows), run logging

### `tests/test_common.py`
- `normalize_db_url` edge cases (param order, bare flags, encoding), connect timeout and no prepared statements, park-time boundaries across DST
- `run_logged_job`: success and failure rows per job, rollback, failure of the failure log, connect failures
- `JOBS` matches the Prisma `JobKind` enum; retention constants match the accuracy routes' window
- `ride_day_summaries` folds slots into 24 hourly values and a daily mean, rounds like Python, and keys late-evening slots to their Pacific day

### `tests/test_check_freshness.py`
- Daily window boundaries; train-age, horizon and archive-backlog thresholds; one aggregate read plus one guard read
- Runtime guard: a quiet guard, no recorded guard and a `null` guard (no CV evidence) alert nothing; a tripped guard is an error naming the run time in UTC (naive or aware) and its numbers, with a readable ratio for a perfect baseline; only `tripped: true` counts; missing fields still alert without crashing; a ratio above 1.0 that has not tripped is a warning only (exactly 1.0 is not); `main` fails with a "Runtime guard tripped" annotation, passes with a "Model no better than baseline" warning, logs a quiet guard's ratio, and reports stale forecasts and a trip together

### `tests/test_workflows.py`
- Every `schedule:` workflow is in collect.yml's keepalive list, and only that job gets `actions: write`
- collect stays dispatch-only
- every job has a timeout
- scripts run by workflows exist
- production jobs install runtime dependencies only
- train.yml: a boolean `force` dispatch input; the fallback cron starts after that day's 05:00 Pacific dispatch when on time, and with GitHub's observed 7–12 h lag lands the next morning between the dispatch and noon, in both PST and PDT; overlapping runs queue (`concurrency: train`); `contents: read` only; the step runs `train.py --once-per-day` for scheduled and plain dispatched runs and plain `train.py` only when forced (run with a stub `python`)
- sync-date-context's fallback starts at least 30 minutes before train's

### `tests/test_import_dca_kaggle_history.py`
- Ride-name aliases, hourly aggregation, and skipping excluded, zero-wait and unmapped rows
- Seasonal overlays (e.g. Luigi's Honkin' Haul-O-Ween) are never imported

### `tests/test_exclusion_triggers.py`
- Each exclusion trigger function's latest definition in `prisma/migrations/` lists the same ride IDs (and, for the named trigger, the same names) as `ride-config.json`; the dropped legacy `Prediction` function is never re-created
- The unnamed trigger never matches on `rideName`
- The quote-aware SQL `IN (...)` parser handles `''`, commas and parentheses inside names
