# Runbook: GitHub Actions Workflows (`.github/workflows/`)

---

## Workflows Overview

| Workflow | Trigger | Timeout | Purpose |
|---|---|---|---|
| `collect.yml` | Dispatch every 30 min (cron-job.org) | 10 min | Record live waits; keep scheduled workflows enabled |
| `freshness.yml` | Daily 13:47 UTC + dispatch | 10 min | Alert when the forecast window, training, or archive is stale, or the runtime guard tripped |
| `train.yml` | Dispatch daily 05:00 Pacific (cron-job.org) + fallback 06:17 UTC | 20 min | Retrain on all history, write the 30-day forecast window and its daily projections |
| `archive.yml` | Sundays 09:00 UTC + dispatch | 10 min | Raw rows older than 30 days → `HourlyWaitSummary`; apply every table's retention |
| `sync-date-context.yml` | Daily 05:30 UTC + dispatch | 10 min | Tier, holiday and weather via the Vercel endpoint |
| `import-dca-history.yml` | Dispatch only | 15 min | One-time DCA Kaggle backfill |
| `ci.yml` | Every push and pull request | 5–15 min per job | Types, lint, tests, build, integration suites, actionlint ([runbook-tests.md](runbook-tests.md)) |

The Python jobs need the `DATABASE_URL` secret, and sync-date-context needs `CRON_SECRET` and `APP_URL`. `DATABASE_URL` must be a Supabase pooler URL: GitHub-hosted runners have no IPv6, and the direct database host is IPv6-only.

GitHub disables `schedule:` workflows in public repositories after 60 days without repository activity. Dispatches don't count as activity, but dispatch-triggered workflows are never disabled. Hence collect is dispatch-only and re-enables the rest. See [incidents.md](incidents.md).

---

## `collect.yml`: data collection

**Trigger:** `workflow_dispatch` only, fired every 30 minutes by a cron-job.org job (~48 runs/day). Do not add a `schedule:` block; `tests/test_workflows.py` fails if one appears.

Two jobs:

### `collect`

1. Checkout, set up Python 3.11 with pip cache, `pip install -r ml-service/requirements.txt`
2. `python collect.py`:
   1. `GET` queue-times.com for each park in `src/lib/ride-config.json`, retrying transient failures, and drop excluded rides
   2. Upsert `WaitTimeRecord` (`ON CONFLICT ("rideId", "windowedAt")`) and a `CollectRun` success row in one transaction
   3. On any error (queue-times down, zero rides, database failure): roll back, log `CollectRun` with `success = false`, exit 1

It reads nothing from the database and trains nothing.

### Keepalive (`keep-schedules-enabled` job)

Runs `gh workflow enable` for every workflow in `SCHEDULED_WORKFLOWS`, using the job's `GITHUB_TOKEN` with `actions: write`. It is the only job with that permission. A workflow GitHub disables is re-enabled within 30 minutes. `tests/test_workflows.py` fails when a workflow with a `schedule:` trigger is missing from the list.

## `freshness.yml`: forecast freshness

Runs `ml-service/check_freshness.py --force`, which writes nothing and reads a single aggregate row plus the latest model run's `metrics.guard`. Without `--force` the script only checks inside a 12:00–12:30 UTC window, a guard kept for manual callers. It runs separately from collection, so a stale-data alert cannot make a successful collection look failed. It fails only the freshness workflow when any of these hold:

- the latest successful `CollectRun` with `job = 'train'` is older than 30 h (one missed nightly run plus routine GitHub schedule delay);
- `DailyForecast` ends less than 27 days ahead (a healthy run writes 29);
- the oldest `WaitTimeRecord` row is more than 38 days old (archive has stopped);
- the newest `ModelRun` that recorded a runtime guard has `guard.tripped = true`: the model lost to the seasonal-naive baseline in CV, so every boosted ride is publishing the baseline (see [runbook-ml-service.md](runbook-ml-service.md#runtime-guard-p6-dec-2026)). The error annotation, titled "Runtime guard tripped", names the run and its model and baseline MAE. Check that run's train.yml log and recent feature, data or dependency changes.

A guard ratio above 1.0 that has not tripped (the model is no better than the baseline, but not 5% worse) adds a "Model no better than baseline" warning annotation without failing the workflow, so GitHub sends no email for it; check the run summary. A healthy run logs `Runtime guard quiet: ratio …`. A run without CV evidence (`guard: null`) and runs from before P6 are ignored.

It does not check collection. If cron-job.org stops dispatching, no collect run starts, so none fails and GitHub sends no email; the only signal is `dataQualityOk: false` on the site (see Monitoring).

To check immediately: `gh workflow run freshness.yml`.

---

## `train.yml`: daily model training

**Trigger:** a cron-job.org job dispatches it at **05:00 America/Los_Angeles**, before the parks open. The run's issue date is then the first day it forecasts, every earlier day is complete, and `same_day` covers the whole day. That is what the issue-date features (`features.py`) and the backtest's default origins assume.

GitHub's own `schedule:` (06:17 UTC: 22:17 PST, 23:17 PDT) is only a fallback. From late October to early December 2026 GitHub started that slot 7–12 hours late, about 05:00–11:30 Pacific the next morning, while cron-job.org dispatches land within seconds. The slot is chosen for that observed lag: a late start comes after the dispatch, or early enough to forecast the day if the dispatch was missed, and an on-time evening start finds that day's forecasts already issued. Every automatic run calls `train.py --once-per-day`, which exits without training (and without a `CollectRun` row) when a `ModelRun` of the current `MODEL_VERSION` already has today's Pacific date as its `trainingCutoff`. On a normal day the fallback is therefore a no-op. If the check itself fails (database unreachable), the job trains anyway: a duplicate run is cheaper than a missed day. `concurrency: train` queues a run that starts while another is in progress, so the second one sees the first's `ModelRun`.

To retrain on a day that already has forecasts (after a fix, say), dispatch with **force**: `gh workflow run train.yml -f force=true`. A plain dispatch (`gh workflow run train.yml`) is guarded like the scheduled run.

**cron-job.org setup** (the same account as collect's job):
- URL: `https://api.github.com/repos/<owner>/<repo>/actions/workflows/train.yml/dispatches`, method `POST`, body `{"ref":"main"}`
- headers: `Authorization: Bearer <fine-grained token with Actions: read and write on this repository only>`, `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2022-11-28`
- schedule: every day at 05:00, time zone `America/Los_Angeles` (cron-job.org follows DST)
- expected response: `204`. Turn on failure notifications.
- a second job, identical but for `sync-date-context.yml` at **04:30**, refreshes `DateContext` first (see below).

Collect's job already uses such a token; it may be reused if it is scoped to this repository.

Runs `python train.py --once-per-day`, logged as `CollectRun.job = 'train'`:

1. Build 30 Pacific days of forecast slots
2. In one `REPEATABLE READ` snapshot, read every open hour from the `HourlyWait` view (raw and archived hours alike)
3. Build issue-date features from the park days before today: every open hour × 10 horizons, with `DateContext` and weather as known on each row's issue date
4. Train one LightGBM model over every ride with issue-date walk-forward CV and record a `ModelRun` (with phase `timings`)
5. Upsert `DailyForecast`, `RideCatalog`, `RideDayForecast`, `ParkDayForecast` and `ForecastEvaluation`

Details: [runbook-ml-service.md](runbook-ml-service.md#forecasting-trainpy--pipelinegenerate_forecasts).

---

## `archive.yml`: weekly archival

**Trigger:** Sundays 09:00 UTC (01:00–02:00 Pacific), or dispatch.

Runs `python archive.py`, logged as `CollectRun.job = 'archive'`. One transaction, entirely in Postgres; only two counts are read back.

1. `DELETE … RETURNING` raw `WaitTimeRecord` rows older than `now − 30 days` (truncated to the hour). In the same statement they are aggregated into `HourlyWaitSummary` buckets keyed on (ride, park date, park hour), merging into any bucket that already exists
2. Delete expired rows: `DailyForecast` after 35 days, `ParkDayForecast`/`RideDayForecast` after 60 days, `HourlyWaitSummary` after 3 years, `ForecastEvaluation`/`ModelRun` after 2 years, `CollectRun` after 90 days

Training reads every unarchived raw row, so a late archive loses nothing, but each week it is late grows train's daily read.

---

## `sync-date-context.yml`: date-context sync

**Trigger:** a cron-job.org job dispatches it at **04:30 America/Los_Angeles**, half an hour before training (setup as for [train.yml](#trainyml-daily-model-training), with `sync-date-context.yml` in the URL). GitHub's `schedule:` at 05:30 UTC is a fallback; a repeated sync is harmless because it upserts. `ml-service/tests/test_workflows.py` fails if the fallback stops being daily or starts less than 30 minutes before train's fallback.

Calls `GET $APP_URL/api/cron/sync-date-context` with `Authorization: Bearer $CRON_SECRET`. The endpoint:

1. Fetches the park schedule from ThemeParks.wiki (hours and Lightning Lane price → tier 0–5, plus ticketed events)
2. Fetches Open-Meteo weather for the next 16 days, and uses climatological normals beyond that
3. Upserts `DateContext` rows (tier, holiday, school break, weather) for both parks for the next 365 days, skipping dates refreshed in the last 12 h

A failed upsert for one date doesn't stop the others. Each nightly training run therefore reads ticket tiers and a 16-day weather forecast refreshed that morning, with climatological normals beyond 16 days. See [runbook-api.md](runbook-api.md#apicronsync-date-context-date-context-sync).

---

## `import-dca-history.yml`: Kaggle backfill

**Trigger:** dispatch only, with an optional `dry_run` input.

Runs `python import_dca_kaggle_history.py`. It inserts into `HourlyWaitSummary` with `ON CONFLICT DO NOTHING`, so it is safe to re-run. It does not write a `CollectRun` row.

---

## Monitoring

`CollectRun` holds every job run:

```sql
-- Latest outcome per job
SELECT DISTINCT ON (job) job, "ranAt", success, "rowsUpserted", "errorMessage"
FROM "CollectRun" ORDER BY job, "ranAt" DESC;

-- Recent history
SELECT job, "ranAt", success, "rowsUpserted", "errorMessage"
FROM "CollectRun" ORDER BY "ranAt" DESC LIMIT 20;
```

Archive runs are logged from 2026-09-13 onwards; earlier archive runs left no row.

- **Daily:** `freshness.yml` fails and emails when training, the forecast window or the archive is stale, or the runtime guard tripped.
- **Any failed workflow:** GitHub sends a failure email.
- **Workflows GitHub disabled:** `gh workflow list --all` shows any in state `disabled_inactivity`.
- **Forecasts API:** `/api/forecast` reports `dataQualityOk: false` unless a successful collect run finished within the last 90 minutes, and the home and wait-times pages show a stale-data note. This is the only signal for collect runs that never start; nothing alerts on it.

---

## Manual Trigger

**Via GitHub UI:** Actions tab → select the workflow → Run workflow.

**Via CLI:**
```bash
gh workflow run train.yml
gh workflow run archive.yml
gh workflow run freshness.yml
```

**Locally:** see [runbook-ml-service.md](runbook-ml-service.md#local-setup) for the Python jobs. For the date-context sync:
```bash
curl -fsS -H "Authorization: Bearer $CRON_SECRET" "$APP_URL/api/cron/sync-date-context"
```

---

## Pausing

- **Collect:** pause the cron-job.org job. Collect has no schedule of its own.
- **Train and sync-date-context** are also dispatched by cron-job.org: pause those jobs as well.
- **freshness, train, archive, sync-date-context:** `gh workflow disable <file>` alone is undone within 30 minutes by collect's keepalive. Remove the workflow's `schedule:` block and its entry in `SCHEDULED_WORKFLOWS` (`collect.yml`) in the same commit; `tests/test_workflows.py` requires the two to match.
