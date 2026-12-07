"""The backtest's production comparison against real Postgres.

`--origins production` replays the times recorded runs really started
(ModelRun.trainingCutoff), so which runs it picks, how their evaluation rows
are read back, and the whole read-only CLI path are tested on real rows.
"""

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import backtest as bt
from baseline import BASELINE_VERSION
from pipeline import EVALUATION_HORIZONS, MODEL_VERSION, insert_model_run

pytestmark = pytest.mark.integration

PT = ZoneInfo("America/Los_Angeles")


def _model_run(pg, started_at, version=MODEL_VERSION):
    return insert_model_run(pg, started_at, version, "f", {})


def _evaluation(pg, run_id, park_id, ride_id, target_day: date, bucket, predicted, actual=None):
    pg.execute(
        'INSERT INTO "ForecastEvaluation" (id, "modelRunId", "parkId", "rideId", "targetDate", "horizonBucket", '
        '"predictedAvgWait", "actualAvgWait", mae) VALUES (gen_random_uuid()::text, %s, %s, %s, %s, %s, %s, %s, %s)',
        (run_id, park_id, ride_id, datetime.combine(target_day, datetime.min.time()), bucket, predicted, actual,
         None if actual is None else abs(predicted - actual)),
    )


def _stored_cutoffs(pg):
    return [row[0].replace(tzinfo=timezone.utc) for row in pg.execute(
        'SELECT "trainingCutoff" FROM "ModelRun" WHERE version = %s ORDER BY 1', (MODEL_VERSION,)
    ).fetchall()]


# ---------------------------------------------------------------------------
# fetch_production_origins
# ---------------------------------------------------------------------------

def test_production_origins_are_the_runs_issued_on_those_pacific_dates(pg):
    before = datetime(2026, 12, 3, 23, 59, tzinfo=PT)
    first = datetime(2026, 12, 4, 0, 0, tzinfo=PT)
    late_evening = datetime(2026, 12, 5, 23, 30, tzinfo=PT)  # already Dec 6 in UTC
    after = datetime(2026, 12, 6, 0, 30, tzinfo=PT)
    for started in (before, first, late_evening, after):
        _model_run(pg, started)
    _model_run(pg, datetime(2026, 12, 5, 9, 0, tzinfo=PT), version=BASELINE_VERSION)

    origins = bt.fetch_production_origins(pg, date(2026, 12, 4), date(2026, 12, 5))

    assert origins == [first.astimezone(timezone.utc), late_evening.astimezone(timezone.utc)]
    assert all(o.tzinfo == timezone.utc for o in origins)


def test_a_production_origin_is_the_stored_cutoff_exactly(pg):
    """Stored to the millisecond; pairing with evaluation rows needs the stored value, not the original."""
    started = datetime(2026, 12, 5, 14, 36, 5, 123456, tzinfo=timezone.utc)
    _model_run(pg, started)

    [origin] = bt.fetch_production_origins(pg, date(2026, 12, 5), date(2026, 12, 5))

    assert origin == _stored_cutoffs(pg)[0]
    assert abs(origin - started) < timedelta(milliseconds=1)


def test_no_runs_in_range_means_no_origins(pg):
    _model_run(pg, datetime(2026, 12, 1, 6, 0, tzinfo=PT))
    assert bt.fetch_production_origins(pg, date(2026, 12, 4), date(2026, 12, 5)) == []


# ---------------------------------------------------------------------------
# fetch_production_evaluations
# ---------------------------------------------------------------------------

def test_production_evaluations_read_back_park_dates_horizons_and_null_actuals(pg):
    started = datetime(2026, 12, 5, 6, 40, tzinfo=PT)
    run_id = _model_run(pg, started)
    _evaluation(pg, run_id, 16, 1, date(2026, 12, 6), EVALUATION_HORIZONS[1], 30, 27)
    _evaluation(pg, run_id, 17, 1, date(2026, 12, 12), EVALUATION_HORIZONS[7], 40)
    other = _model_run(pg, started, version=BASELINE_VERSION)
    _evaluation(pg, other, 16, 1, date(2026, 12, 6), EVALUATION_HORIZONS[1], 99, 27)

    rows = sorted(bt.fetch_production_evaluations(pg, [date(2026, 12, 5)]))

    [cutoff] = _stored_cutoffs(pg)
    assert rows == [
        bt.ProductionEvaluation(cutoff, 1, 16, 1, date(2026, 12, 6), 30, 27),
        bt.ProductionEvaluation(cutoff, 7, 17, 1, date(2026, 12, 12), 40, None),
    ]


def test_production_evaluations_of_other_issue_dates_are_left_out(pg):
    run_id = _model_run(pg, datetime(2026, 12, 4, 6, 40, tzinfo=PT))
    _evaluation(pg, run_id, 16, 1, date(2026, 12, 5), EVALUATION_HORIZONS[1], 30, 27)

    assert bt.fetch_production_evaluations(pg, [date(2026, 12, 5)]) == []


# ---------------------------------------------------------------------------
# CLI, end to end
# ---------------------------------------------------------------------------

def _seed_history(insert_raw, last_day: date, days: int):
    for d in range(days):
        day = last_day - timedelta(days=d)
        for hour in range(9, 23):
            insert_raw(16, 1, datetime(day.year, day.month, day.day, hour, tzinfo=PT), 20 + hour)


def test_cli_replays_production_runs_read_only_and_pairs_their_predictions(pg, insert_raw, tmp_path, capsys):
    issue = date(2026, 12, 5)
    started = datetime(2026, 12, 5, 6, 40, tzinfo=PT)  # a late "nightly" run, before the parks open
    _seed_history(insert_raw, issue - timedelta(days=1), 14)
    run_id = _model_run(pg, started)
    _evaluation(pg, run_id, 16, 1, issue + timedelta(days=1), EVALUATION_HORIZONS[1], 30)
    output = tmp_path / "report.json"

    code = bt.main(["--first-issue", issue.isoformat(), "--last-issue", issue.isoformat(),
                    "--origins", "production", "--horizons", "0,1", "--output", str(output)])

    assert code == 0
    report = json.loads(output.read_text())
    assert report["origin_source"] == "production"
    assert report["origins"] == [_stored_cutoffs(pg)[0].isoformat()]
    assert report["fidelity"]["1"]["n"] == 1
    assert "0" not in report["fidelity"]  # production recorded no same_day row
    assert "recorded production run times" in capsys.readouterr().out
    # Read-only: the backtest wrote nothing.
    assert pg.execute('SELECT COUNT(*) FROM "ModelRun"').fetchone()[0] == 1
    assert pg.execute('SELECT COUNT(*) FROM "ForecastEvaluation"').fetchone()[0] == 1


def test_cli_cross_validation_runs_the_guard_read_only(pg, insert_raw, tmp_path, capsys):
    issue = date(2026, 12, 5)
    _seed_history(insert_raw, issue - timedelta(days=1), 40)  # 560 open hours: a boosted ride with CV evidence
    output = tmp_path / "report.json"

    code = bt.main(["--first-issue", issue.isoformat(), "--last-issue", issue.isoformat(),
                    "--horizons", "1", "--cross-validate", "--output", str(output)])

    assert code == 0
    report = json.loads(output.read_text())
    assert report["cross_validate"] is True and report["points"] > 0
    assert "nightly CV and runtime guard on" in capsys.readouterr().out
    assert pg.execute('SELECT COUNT(*) FROM "ModelRun"').fetchone()[0] == 0


def test_cli_with_no_production_runs_in_range_fails_cleanly(pg, capsys):
    code = bt.main(["--first-issue", "2026-12-04", "--last-issue", "2026-12-05", "--origins", "production"])

    assert code == 1
    assert "No production origins in that range" in capsys.readouterr().err


def test_the_backtest_transaction_refuses_writes(pg, test_database_url):
    from common import connect

    with connect(test_database_url) as conn:
        bt.begin_read_only_snapshot(conn)
        with pytest.raises(Exception, match="read-only transaction"):
            _model_run(conn, datetime(2026, 12, 5, tzinfo=timezone.utc))
