"""Rolling-origin backtest: replay the nightly job at past issue times and score it.

The engine must see exactly what production saw at each origin (nothing at or
after it), and the metrics must compare the model and the seasonal-naive
baseline on the same (ride, hour) cells.
"""

from datetime import date, datetime, timedelta, timezone

import pytest

import backtest as bt
from baseline import HourlyWait
from common import PARK_TZ
from pipeline import compute_lag_features
from schemas import RideHistory

ORIGIN = datetime(2026, 11, 20, 6, 17, tzinfo=timezone.utc)  # 22:17 PST on Nov 19
ISSUE = date(2026, 11, 19)


def _local(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PARK_TZ).astimezone(timezone.utc)


def _point(slot, model, baseline, *, horizon=1, ride=1, park=16, origin=ORIGIN):
    return bt.ForecastPoint(origin, horizon, park, ride, slot, model, baseline)


def _w(avg, n=2):
    return HourlyWait(float(avg), n)


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

DAY = date(2026, 11, 20)


def test_hourly_open_pairs_model_and_baseline_on_cells_with_an_actual():
    points = [
        _point(_local(DAY, 14), 20, 28.0), _point(_local(DAY, 14, 30), 30, 28.0),  # cell 14: model 25
        _point(_local(DAY, 15), 50, None), _point(_local(DAY, 15, 30), 50, None),  # no baseline: unpaired
        _point(_local(DAY, 16), 10, 12.0), _point(_local(DAY, 16, 30), 10, 12.0),  # no actual: closed
    ]
    waits = {(16, 1, DAY, 14): _w(30), (16, 1, DAY, 15): _w(40)}

    [stats] = [v for h, v in bt.score(points, waits)["hourly_open"].items() if h == 1]

    assert stats["model"] == {"mae": 5.0, "bias": -5.0, "n": 1}
    assert stats["baseline"] == {"mae": 2.0, "bias": -2.0, "n": 1}


def test_daily_open_weights_hours_by_open_samples():
    points = [
        _point(_local(DAY, 10), 10, 20.0),
        _point(_local(DAY, 11), 40, 20.0),
        _point(_local(DAY, 12), 99, 99.0),  # closed hour: not part of the open-hours day
    ]
    waits = {(16, 1, DAY, 10): _w(20, n=1), (16, 1, DAY, 11): _w(50, n=2)}

    stats = bt.score(points, waits)["daily_open"][1]

    # Weights 1 and 2: model (10 + 80) / 3 = 30, actual (20 + 100) / 3 = 40.
    assert stats["model"] == {"mae": pytest.approx(10.0), "bias": pytest.approx(-10.0), "n": 1}
    assert stats["baseline"] == {"mae": pytest.approx(20.0), "bias": pytest.approx(-20.0), "n": 1}


def test_daily_all_slots_reproduces_the_production_evaluation():
    """Production averages every slot, closed hours included, against the open-sample day mean."""
    points = [
        _point(_local(DAY, 10), 10, 11.0),
        _point(_local(DAY, 11), 21, 11.0),
        _point(_local(DAY, 23), 30, None),  # park closed: still counted for the model
    ]
    # Actual covers every open hour of the day, even ones with no slot (hour 7).
    waits = {(16, 1, DAY, 7): _w(1, n=1), (16, 1, DAY, 10): _w(20, n=1), (16, 1, DAY, 11): _w(30, n=1)}

    stats = bt.score(points, waits)["daily_all_slots"][1]

    # Model: round(61 / 3) = 20. Actual: Postgres ROUND(51 / 3) = 17. Baseline: round(11) = 11.
    assert stats["model"] == {"mae": 3.0, "bias": 3.0, "n": 1}
    assert stats["baseline"] == {"mae": 6.0, "bias": -6.0, "n": 1}


def test_postgres_rounding_is_half_away_from_zero():
    assert bt.pg_round(16.5) == 17
    assert bt.pg_round(17.5) == 18
    assert bt.pg_round(16.49) == 16


def test_a_day_with_no_open_sample_is_not_scored():
    points = [_point(_local(DAY, 10), 10, 11.0)]
    assert bt.score(points, {})["daily_all_slots"] == {}


def test_horizons_are_scored_separately_and_origins_pooled():
    later = ORIGIN + timedelta(days=1)
    points = [
        _point(_local(DAY, 14), 20, 30.0, horizon=1),
        _point(_local(DAY, 14), 40, 30.0, horizon=0, origin=later),
    ]
    waits = {(16, 1, DAY, 14): _w(30)}

    hourly = bt.score(points, waits)["hourly_open"]

    assert hourly[1]["model"]["mae"] == 10.0 and hourly[0]["model"]["mae"] == 10.0
    assert hourly[1]["model"]["bias"] == -10.0 and hourly[0]["model"]["bias"] == 10.0


# ---------------------------------------------------------------------------
# backtest engine
# ---------------------------------------------------------------------------

def _history(last_day: date, n_days: int, rides=(1, 2)):
    records = []
    for d in range(n_days):
        day = last_day - timedelta(days=d)
        for hour in range(9, 23):
            for ride in rides:
                wait = 10 + 3 * ride + hour + (day.weekday() * 2)
                records.append(RideHistory(
                    ride_id=ride, park_id=16, ride_name=f"R{ride}", land_name="L",
                    wait_time=wait, is_open=True, recorded_at=_local(day, hour),
                ))
    return records


def _waits(records):
    out = {}
    for r in records:
        local = r.recorded_at.astimezone(PARK_TZ)
        out[(r.park_id, r.ride_id, local.date(), local.hour)] = _w(r.wait_time, 1)
    return out


def test_backtest_emits_one_point_per_ride_slot_for_the_requested_horizons():
    history = compute_lag_features(_history(ISSUE, 30))

    points = bt.backtest(history, {}, _waits(history), [ORIGIN], [1, 3])

    assert {p.horizon_days for p in points} == {1, 3}
    assert {p.slot.astimezone(PARK_TZ).date() for p in points} == {ISSUE + timedelta(days=1), ISSUE + timedelta(days=3)}
    assert {(p.park_id, p.ride_id) for p in points} == {(16, 1), (16, 2)}
    assert len(points) == 2 * 2 * 32  # rides × days × slots 08:00–23:30
    assert all(p.baseline is not None for p in points)


def test_horizon_zero_covers_only_the_slots_left_after_the_issue_time():
    history = compute_lag_features(_history(ISSUE, 30))

    points = bt.backtest(history, {}, _waits(history), [ORIGIN], [0])

    # 22:17 PST: only 22:30, 23:00 and 23:30 remain in the issue day.
    assert sorted({p.slot for p in points}) == [_local(ISSUE, 22, 30), _local(ISSUE, 23), _local(ISSUE, 23, 30)]


def test_nothing_at_or_after_the_origin_changes_the_points():
    past = _history(ISSUE, 30)
    future = [
        r.model_copy(update={"recorded_at": r.recorded_at + timedelta(days=30), "wait_time": 299})
        for r in past
    ]
    with_future = compute_lag_features(past + future)
    without_future = compute_lag_features(past)
    waits_future = {**_waits(past), **{k: _w(299) for k in _waits(future)}}

    a = bt.backtest(with_future, {}, waits_future, [ORIGIN], [1, 7])
    b = bt.backtest(without_future, {}, _waits(past), [ORIGIN], [1, 7])

    assert a == b


def test_training_sees_only_records_before_the_origin(monkeypatch):
    latest = []
    real = bt.train_ride_models

    def spy(records, cross_validate=True):
        latest.append(max(r.recorded_at for r in records))
        assert cross_validate is False
        return real(records, cross_validate=cross_validate)

    monkeypatch.setattr(bt, "train_ride_models", spy)
    history = compute_lag_features(_history(ISSUE + timedelta(days=10), 40))
    origins = [ORIGIN, ORIGIN + timedelta(days=3)]

    bt.backtest(history, {}, _waits(history), origins, [1])

    assert len(latest) == 2
    assert all(seen < origin for seen, origin in zip(latest, origins))


def test_a_ride_stale_at_the_origin_gets_no_points():
    fresh = _history(ISSUE, 30, rides=(1,))
    stale = _history(ISSUE - timedelta(days=10), 20, rides=(2,))
    history = compute_lag_features(fresh + stale)

    points = bt.backtest(history, {}, _waits(history), [ORIGIN], [1])

    assert {p.ride_id for p in points} == {1}


def test_no_origins_means_no_points():
    assert bt.backtest(compute_lag_features(_history(ISSUE, 5)), {}, {}, [], [1]) == []


def test_origins_are_the_nightly_runs_for_the_given_pacific_issue_dates():
    """train.yml runs at 06:17 UTC, which is the previous evening in Pacific time."""
    origins = bt.nightly_origins(date(2026, 11, 1), date(2026, 11, 7), every_days=3)

    assert origins == [
        datetime(2026, 11, 2, 6, 17, tzinfo=timezone.utc),
        datetime(2026, 11, 5, 6, 17, tzinfo=timezone.utc),
        datetime(2026, 11, 8, 6, 17, tzinfo=timezone.utc),
    ]
    assert [o.astimezone(PARK_TZ).date() for o in origins] == [date(2026, 11, 1), date(2026, 11, 4), date(2026, 11, 7)]


def test_nightly_run_time_matches_the_train_workflow():
    import re
    from pathlib import Path

    workflow = (Path(__file__).resolve().parents[2] / ".github" / "workflows" / "train.yml").read_text()
    minute, hour = re.search(r'cron:\s*"(\d+) (\d+) \* \* \*"', workflow).groups()
    assert (int(hour), int(minute)) == (bt.NIGHTLY_RUN_UTC.hour, bt.NIGHTLY_RUN_UTC.minute)


def test_nightly_origins_reject_an_empty_range_and_a_bad_step():
    assert bt.nightly_origins(date(2026, 11, 7), date(2026, 11, 1), every_days=1) == []
    with pytest.raises(ValueError):
        bt.nightly_origins(date(2026, 11, 1), date(2026, 11, 7), every_days=0)


def test_a_morning_origin_replays_most_of_the_issue_day_at_horizon_zero():
    """Real runs have started hours late, e.g. 06:30 PST, before the 08:00 slot."""
    history = compute_lag_features(_history(ISSUE - timedelta(days=1), 30))
    morning = _local(ISSUE, 6, 30)

    points = bt.backtest(history, {}, _waits(history), [morning], [0])

    slots = sorted({p.slot for p in points})
    assert slots[0] == _local(ISSUE, 8) and slots[-1] == _local(ISSUE, 23, 30)
    assert len(slots) == 32


# ---------------------------------------------------------------------------
# production comparison
# ---------------------------------------------------------------------------

RUN = datetime(2026, 11, 20, 14, 36, 5, 123000, tzinfo=timezone.utc)  # 06:36 PST: a late "nightly" run


def _prod(predicted, actual=None, *, horizon=1, day=DAY, ride=1, park=16, origin=RUN):
    return bt.ProductionEvaluation(origin, horizon, park, ride, day, predicted, actual)


def test_stored_daily_mean_rounds_like_the_nightly_job():
    assert bt.stored_daily_mean([30, 31]) == 30  # Python rounds half to even
    assert bt.stored_daily_mean([31, 32]) == 32
    assert bt.stored_daily_mean([10, 20, 31]) == 20


def test_production_summary_counts_only_rows_with_an_actual():
    rows = [_prod(30, 25), _prod(40, 50), _prod(99, None), _prod(20, 20, horizon=7)]

    summary = bt.summarize_production(rows)

    assert summary == {
        1: {"mae": 7.5, "bias": -2.5, "n": 2},
        7: {"mae": 0.0, "bias": 0.0, "n": 1},
    }


def test_production_summary_of_nothing_is_empty():
    assert bt.summarize_production([_prod(30, None)]) == {}


def test_fidelity_pairs_the_same_run_ride_and_day():
    points = [
        _point(_local(DAY, 10), 20, None, origin=RUN), _point(_local(DAY, 11), 31, None, origin=RUN),  # day 26 (25.5)
        _point(_local(DAY, 10), 50, None, origin=RUN, ride=2),
    ]
    rows = [_prod(24), _prod(50, ride=2)]

    fidelity = bt.prediction_fidelity(points, rows)

    assert fidelity == {1: {"mae": 1.0, "bias": 1.0, "n": 2}}


def test_fidelity_ignores_production_rows_of_other_runs_and_keys():
    points = [_point(_local(DAY, 10), 20, None, origin=RUN)]
    rows = [
        _prod(10, origin=ORIGIN),  # the scheduled time, not the real run: nightly origins pair nothing
        _prod(10, park=17),
        _prod(10, day=DAY + timedelta(days=1)),
        _prod(10, ride=3),
    ]

    assert bt.prediction_fidelity(points, rows) == {}


def test_fidelity_matches_a_naive_utc_cutoff_and_takes_the_production_horizon():
    """psycopg returns trainingCutoff naive; the horizon is the one production recorded."""
    points = [_point(_local(DAY, 10), 20, None, origin=RUN, horizon=1)]
    rows = [_prod(23, origin=RUN.replace(tzinfo=None), horizon=1)]

    assert bt.prediction_fidelity(points, rows) == {1: {"mae": 3.0, "bias": -3.0, "n": 1}}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_defaults_to_daily_nightly_origins():
    args = bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03"])

    assert (args.origins, args.every) == ("nightly", 1)
    assert bt.resolve_origins(None, args) == bt.nightly_origins(date(2026, 11, 1), date(2026, 11, 3), 1)


def test_cli_rejects_every_with_production_origins(capsys):
    with pytest.raises(SystemExit):
        bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03",
                        "--origins", "production", "--every", "2"])
    assert "--every applies to --origins nightly only" in capsys.readouterr().err


def test_cli_rejects_an_unknown_origin_source():
    with pytest.raises(SystemExit):
        bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03", "--origins", "hourly"])


def test_run_rejects_an_unknown_origin_source():
    with pytest.raises(ValueError, match="origin_source"):
        bt.run(None, [ORIGIN], [1], "hourly")


def _report(**overrides):
    stats = {"mae": 5.0, "bias": -1.0, "n": 3}
    report = {
        "model_version": "v", "origin_source": "production", "origins": [RUN.isoformat()],
        "issue_dates": ["2026-11-20"], "horizons": [0, 1], "points": 1,
        "production": {1: stats}, "fidelity": {1: {"mae": 0.5, "bias": 0.25, "n": 3}},
        "backtest": {m: {1: {"model": stats, "baseline": stats}} for m in ("daily_all_slots", "hourly_open")},
    }
    return {**report, **overrides}


def test_report_names_the_origin_source_and_shows_fidelity():
    text = bt.format_report(_report())

    assert "1 origins: recorded production run times" in text
    assert "replay vs prod" in text
    [row_1] = [line for line in text.splitlines() if line.strip().startswith("1 |")]
    assert " 0.50 (+0.25) n=3" in row_1


def test_report_shows_a_dash_where_a_horizon_has_no_numbers():
    text = bt.format_report(_report(origin_source="nightly", fidelity={}))

    assert "scheduled 06:17 UTC runs" in text
    [row_0] = [line for line in text.splitlines() if line.strip().startswith("0 |")]
    assert set(row_0.replace("|", "").split()) == {"0", "—"}
