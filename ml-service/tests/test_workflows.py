"""Checks on .github/workflows that actionlint cannot make, because they are about this repo.

GitHub disables scheduled workflows after 60 days of repository inactivity.
These tests keep the guard against that from quietly drifting.
"""

import os
import re
import subprocess
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from common import PARK_TZ, TRAIN_LOCAL_TIME

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO / ".github" / "workflows"


def _load(path: Path) -> dict:
    workflow = yaml.safe_load(path.read_text())
    # YAML 1.1 reads the bare key `on` as the boolean True.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


WORKFLOWS = {path.name: _load(path) for path in sorted(WORKFLOWS_DIR.glob("*.yml"))}


def _triggers(workflow: dict) -> dict:
    on = workflow["on"]
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {name: None for name in on}
    return on


def _keepalive_job() -> dict:
    return WORKFLOWS["collect.yml"]["jobs"]["keep-schedules-enabled"]


def test_the_workflow_directory_was_found():
    assert {"collect.yml", "train.yml", "archive.yml", "ci.yml"} <= set(WORKFLOWS)


def test_every_scheduled_workflow_is_kept_enabled():
    scheduled = {name for name, wf in WORKFLOWS.items() if "schedule" in _triggers(wf)}
    kept_enabled = set(_keepalive_job()["env"]["SCHEDULED_WORKFLOWS"].split())

    assert scheduled, "expected at least one scheduled workflow"
    assert kept_enabled == scheduled, (
        "collect.yml's SCHEDULED_WORKFLOWS must list exactly the workflows with a schedule: trigger. "
        f"Missing: {sorted(scheduled - kept_enabled)}; not scheduled: {sorted(kept_enabled - scheduled)}"
    )


def test_every_kept_enabled_workflow_file_exists():
    for name in _keepalive_job()["env"]["SCHEDULED_WORKFLOWS"].split():
        assert (WORKFLOWS_DIR / name).is_file(), name


def test_only_the_keepalive_job_can_write_to_actions():
    collect = WORKFLOWS["collect.yml"]
    assert collect["permissions"] == {"contents": "read"}
    assert _keepalive_job()["permissions"] == {"actions": "write"}
    for job_name, job in collect["jobs"].items():
        if job_name != "keep-schedules-enabled":
            assert "actions" not in job.get("permissions", {}), job_name


def test_the_keepalive_step_enables_each_listed_workflow():
    [step] = _keepalive_job()["steps"]
    assert "gh workflow enable" in step["run"]
    assert "SCHEDULED_WORKFLOWS" in step["run"]
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_collect_stays_dispatch_only():
    """A schedule: trigger would make collect itself subject to the 60-day inactivity disable."""
    assert set(_triggers(WORKFLOWS["collect.yml"])) == {"workflow_dispatch"}


def test_freshness_workflow_forces_one_daily_check():
    steps = WORKFLOWS["freshness.yml"]["jobs"]["check-freshness"]["steps"]
    [check] = [s for s in steps if "check_freshness.py" in s.get("run", "")]
    assert check["env"]["DATABASE_URL"] == "${{ secrets.DATABASE_URL }}"
    assert "--force" in check["run"]


@pytest.mark.parametrize("workflow_name", sorted(WORKFLOWS))
def test_every_job_has_a_timeout(workflow_name):
    for job_name, job in WORKFLOWS[workflow_name]["jobs"].items():
        assert "timeout-minutes" in job, f"{workflow_name}:{job_name} has no timeout-minutes"


@pytest.mark.parametrize("workflow_name", sorted(WORKFLOWS))
def test_python_scripts_run_by_workflows_exist(workflow_name):
    for job_name, job in WORKFLOWS[workflow_name]["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run", "")
            workdir = REPO / step.get("working-directory", ".")
            for script in re.findall(r"\bpython\s+([\w./-]+\.py)\b", run):
                assert (workdir / script).is_file(), f"{workflow_name}:{job_name} runs missing {script}"


@pytest.mark.parametrize("workflow_name", ["collect.yml", "freshness.yml", "train.yml", "archive.yml", "import-dca-history.yml"])
def test_production_jobs_install_runtime_requirements_only(workflow_name):
    """requirements-dev.txt adds test tooling the jobs never need."""
    runs = [s.get("run", "") for job in WORKFLOWS[workflow_name]["jobs"].values() for s in job.get("steps", [])]
    installs = [r for r in runs if "pip install" in r]
    assert installs and all("requirements.txt" in r and "requirements-dev" not in r for r in installs)


def _daily_cron_minutes(workflow_name: str) -> int:
    """Minutes past midnight UTC of a workflow's single daily schedule."""
    schedules = _triggers(WORKFLOWS[workflow_name])["schedule"]
    assert len(schedules) == 1, f"{workflow_name}: expected exactly one schedule"
    minute, hour, day_of_month, month, day_of_week = schedules[0]["cron"].split()
    assert (day_of_month, month, day_of_week) == ("*", "*", "*"), (
        f"{workflow_name} must run every day, got {schedules[0]['cron']!r}"
    )
    return int(hour) * 60 + int(minute)


def test_date_context_sync_runs_daily_before_training():
    """train.py reads DateContext tier and weather as features. A sync that
    runs less often than training, or after it, leaves forecasts built on
    stale or climatological weather."""
    sync = _daily_cron_minutes("sync-date-context.yml")
    train = _daily_cron_minutes("train.yml")
    # GitHub often starts scheduled runs late; keep a real gap between them.
    assert train - sync >= 30, f"sync must start at least 30 min before train (sync={sync}, train={train})"


def _sync_step() -> dict:
    [step] = WORKFLOWS["sync-date-context.yml"]["jobs"]["sync"]["steps"]
    return step


def test_sync_passes_secrets_through_env_not_inline():
    """Inline ${{ secrets.* }} is pasted into the script text before bash runs,
    so a guard in the script could not inspect it safely."""
    step = _sync_step()
    assert step["env"] == {
        "APP_URL": "${{ secrets.APP_URL }}",
        "CRON_SECRET": "${{ secrets.CRON_SECRET }}",
    }
    assert "secrets." not in step["run"]


def _run_sync_script(tmp_path: Path, app_url: str) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run the sync step's script with a stub curl that records its arguments."""
    calls = tmp_path / "curl-calls"
    stub = tmp_path / "curl"
    stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "{calls}"\n')
    stub.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "APP_URL": app_url,
        "CRON_SECRET": "test-secret",
    }
    result = subprocess.run(
        ["bash", "-e", "-c", _sync_step()["run"]], env=env, capture_output=True, text=True
    )
    return result, calls.read_text().splitlines() if calls.exists() else []


@pytest.mark.parametrize(
    "app_url",
    [
        "postgresql://user:pass@db.example.supabase.co:5432/postgres",
        "postgres://user:pass@host/db",
        "http://disney.example.app",
        "disney.example.app",
        "",
        " https://disney.example.app",
        "https://disney.example.app\n",
        "https://disney.example.app ",
        "https://disney example.app",
    ],
)
def test_sync_rejects_an_app_url_that_is_not_https(tmp_path, app_url):
    result, curl_args = _run_sync_script(tmp_path, app_url)
    assert result.returncode != 0
    assert curl_args == [], "curl must not run with a bad APP_URL"
    assert "APP_URL" in result.stdout
    # The bad value may be a database URL with a password: never echo it.
    if app_url.strip():
        assert app_url.strip() not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "app_url",
    ["https://disney.example.app", "https://disney.example.app/"],
)
def test_sync_calls_the_endpoint_for_an_https_app_url(tmp_path, app_url):
    result, curl_args = _run_sync_script(tmp_path, app_url)
    assert result.returncode == 0, result.stdout + result.stderr
    assert curl_args[-1] == "https://disney.example.app/api/cron/sync-date-context"
    assert "Authorization: Bearer test-secret" in curl_args
    assert "-fsS" in curl_args


# ---------------------------------------------------------------------------
# train.yml: dispatched before opening, with a guarded fallback schedule
# ---------------------------------------------------------------------------


def _train_step() -> dict:
    [step] = [s for s in WORKFLOWS["train.yml"]["jobs"]["train"]["steps"] if "train.py" in s.get("run", "")]
    return step


def test_train_can_be_dispatched_with_a_force_switch():
    dispatch = _triggers(WORKFLOWS["train.yml"])["workflow_dispatch"]
    force = dispatch["inputs"]["force"]
    assert (force["type"], force["default"]) == ("boolean", False)
    assert _train_step()["env"]["FORCE"] == "${{ inputs.force }}"


# How late GitHub started scheduled runs, late October to early December 2026.
GITHUB_SCHEDULE_DELAY = (timedelta(hours=7), timedelta(hours=12))


@pytest.mark.parametrize("day", [date(2027, 1, 15), date(2027, 7, 15)], ids=["PST", "PDT"])
def test_an_on_time_fallback_starts_after_that_days_dispatch(day):
    """On time, the fallback runs the same Pacific day after cron-job.org's
    dispatch, so --once-per-day finds that day's forecasts and skips."""
    minutes = _daily_cron_minutes("train.yml")
    on_time = datetime.combine(day, time(minutes // 60, minutes % 60), tzinfo=timezone.utc).astimezone(PARK_TZ)
    dispatch = datetime.combine(on_time.date(), TRAIN_LOCAL_TIME, tzinfo=PARK_TZ)
    assert on_time > dispatch


@pytest.mark.parametrize("day", [date(2027, 1, 15), date(2027, 7, 15)], ids=["PST", "PDT"])
@pytest.mark.parametrize("delay", GITHUB_SCHEDULE_DELAY, ids=["7h", "12h"])
def test_a_late_fallback_still_forecasts_most_of_the_next_day(day, delay):
    """GitHub's usual lag lands the fallback the next Pacific morning, after the
    dispatch (it skips) and before noon (a missed dispatch costs a morning, not a day)."""
    minutes = _daily_cron_minutes("train.yml")
    on_time = datetime.combine(day, time(minutes // 60, minutes % 60), tzinfo=timezone.utc)
    late = (on_time + delay).astimezone(PARK_TZ)
    next_day = on_time.astimezone(PARK_TZ).date() + timedelta(days=1)
    assert late.date() == next_day
    assert TRAIN_LOCAL_TIME <= late.time() < time(12, 0), late


def test_overlapping_train_runs_queue_instead_of_running_together():
    assert WORKFLOWS["train.yml"]["concurrency"] == {"group": "train", "cancel-in-progress": False}


def test_train_only_reads_the_repository():
    assert WORKFLOWS["train.yml"]["permissions"] == {"contents": "read"}


def _run_train_script(tmp_path: Path, force: str) -> list[str]:
    """Run the train step's script with a stub python that records its arguments."""
    calls = tmp_path / "python-calls"
    stub = tmp_path / "python"
    stub.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{calls}"\n')
    stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "FORCE": force}
    result = subprocess.run(["bash", "-e", "-c", _train_step()["run"]], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return calls.read_text().splitlines()


@pytest.mark.parametrize("force", ["", "false"], ids=["schedule", "dispatch"])
def test_scheduled_and_plain_dispatched_runs_train_once_per_day(tmp_path, force):
    assert _run_train_script(tmp_path, force) == ["train.py --once-per-day"]


def test_a_forced_dispatch_always_trains(tmp_path):
    assert _run_train_script(tmp_path, "true") == ["train.py"]
