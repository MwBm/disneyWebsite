"""Rolling-origin backtest: replay the nightly job at past issue times and score it.

The engine must see exactly what production saw at each origin (nothing at or
after it), and the metrics must compare the model and the seasonal-naive
baseline on the same (ride, hour) cells.
"""

from datetime import date, datetime, time, timedelta, timezone

import pytest

import backtest as bt
from baseline import HourlyWait
from common import PARK_TZ, TRAIN_LOCAL_TIME
from features import WaitGrid, build_training_set
from pipeline import as_of_context_for
from schemas import DateContext
from weather import Weather, climatology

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

def _waits(last_day: date, n_days: int, rides=(1, 2)):
    out = {}
    for d in range(n_days):
        day = last_day - timedelta(days=d)
        for hour in range(9, 23):
            for ride in rides:
                out[(16, ride, day, hour)] = _w(10 + 3 * ride + hour + day.weekday() * 2, 1)
    return out


def _run(waits, origins, horizons, context_for=None, *, first_day=None, cross_validate=False):
    context_for = context_for or as_of_context_for({}, {})
    days = [k[2] for k in waits]
    grid = WaitGrid.from_waits(waits, first_day=first_day or min(days), last_day=max(days) + timedelta(days=40))
    return bt.backtest(grid, build_training_set(grid, context_for), waits, origins, horizons, context_for, cross_validate)


def test_backtest_emits_one_point_per_ride_slot_for_the_requested_horizons():
    points = _run(_waits(ISSUE, 30), [ORIGIN], [1, 3])

    assert {p.horizon_days for p in points} == {1, 3}
    assert {p.slot.astimezone(PARK_TZ).date() for p in points} == {ISSUE + timedelta(days=1), ISSUE + timedelta(days=3)}
    assert {(p.park_id, p.ride_id) for p in points} == {(16, 1), (16, 2)}
    assert len(points) == 2 * 2 * 32  # rides × days × slots 08:00–23:30
    assert all(p.baseline is not None for p in points)


def test_horizon_zero_covers_only_the_slots_left_after_the_issue_time():
    points = _run(_waits(ISSUE, 30), [ORIGIN], [0])

    # 22:17 PST: only 22:30, 23:00 and 23:30 remain in the issue day.
    assert sorted({p.slot for p in points}) == [_local(ISSUE, 22, 30), _local(ISSUE, 23), _local(ISSUE, 23, 30)]


def test_training_uses_rows_before_the_issue_date_without_cv(monkeypatch):
    cuts = []
    real = bt.train_ride_models

    def spy(grid, training, before_day, ride_keys=None, cross_validate=True):
        cuts.append(grid.day(before_day))
        assert cross_validate is False
        return real(grid, training, before_day, ride_keys, cross_validate=cross_validate)

    monkeypatch.setattr(bt, "train_ride_models", spy)
    origins = [ORIGIN, ORIGIN + timedelta(days=3)]
    _run(_waits(ISSUE + timedelta(days=10), 40), origins, [1])

    assert cuts == [ISSUE, ISSUE + timedelta(days=3)]


def test_cross_validation_runs_the_nightly_cv_and_its_guard_at_every_origin(monkeypatch, caplog):
    flags = []
    real = bt.train_ride_models

    def spy(grid, training, before_day, ride_keys=None, cross_validate=True):
        flags.append(cross_validate)
        return real(grid, training, before_day, ride_keys, cross_validate=cross_validate)

    monkeypatch.setattr(bt, "train_ride_models", spy)
    caplog.set_level("INFO", logger=bt.logger.name)

    points = _run(_waits(ISSUE + timedelta(days=10), 40), [ORIGIN, ORIGIN + timedelta(days=3)], [1], cross_validate=True)

    assert flags == [True, True] and points
    assert caplog.text.count("runtime guard {'rows'") == 2 and caplog.text.count("guarded rides") == 2


def test_a_ride_stale_at_the_origin_gets_no_points():
    waits = {**_waits(ISSUE, 30, rides=(1,)), **_waits(ISSUE - timedelta(days=10), 20, rides=(2,))}
    assert {p.ride_id for p in _run(waits, [ORIGIN], [1])} == {1}


def test_an_origin_with_no_active_ride_is_skipped():
    waits = _waits(ISSUE - timedelta(days=30), 20)
    assert _run(waits, [ORIGIN], [1]) == []


def test_no_origins_or_no_horizons_means_no_points():
    waits = _waits(ISSUE, 5)
    assert _run(waits, [], [1]) == []
    assert _run(waits, [ORIGIN], []) == []


def test_origins_are_the_scheduled_pre_open_runs_on_the_given_pacific_issue_dates():
    """cron-job.org dispatches train.yml at 05:00 Pacific, before the parks open."""
    origins = bt.nightly_origins(date(2026, 10, 29), date(2026, 11, 4), every_days=3)

    assert origins == [
        datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc),  # 05:00 PDT
        datetime(2026, 11, 1, 13, 0, tzinfo=timezone.utc),   # 05:00 PST on the fall-back day
        datetime(2026, 11, 4, 13, 0, tzinfo=timezone.utc),
    ]
    assert [o.astimezone(PARK_TZ).date() for o in origins] == [date(2026, 10, 29), date(2026, 11, 1), date(2026, 11, 4)]


def test_local_time_origins_are_that_pacific_time_on_each_issue_date_across_dst():
    origins = bt.nightly_origins(date(2026, 10, 31), date(2026, 11, 2), every_days=1, local_time=time(6, 0))

    assert origins == [
        datetime(2026, 10, 31, 13, 0, tzinfo=timezone.utc),  # PDT
        datetime(2026, 11, 1, 14, 0, tzinfo=timezone.utc),   # PST from the fall-back day
        datetime(2026, 11, 2, 14, 0, tzinfo=timezone.utc),
    ]
    assert [o.astimezone(PARK_TZ).date() for o in origins] == [date(2026, 10, 31), date(2026, 11, 1), date(2026, 11, 2)]


def test_local_time_origins_respect_every():
    origins = bt.nightly_origins(date(2026, 3, 1), date(2026, 3, 10), every_days=4, local_time=time(6, 0))
    assert [o.astimezone(PARK_TZ).strftime("%m-%d %H:%M") for o in origins] == ["03-01 06:00", "03-05 06:00", "03-09 06:00"]


def test_default_origins_are_the_scheduled_train_time():
    assert bt.nightly_origins(date(2026, 7, 4), date(2026, 7, 4), 1) == bt.nightly_origins(
        date(2026, 7, 4), date(2026, 7, 4), 1, TRAIN_LOCAL_TIME,
    )
    assert TRAIN_LOCAL_TIME == time(5, 0)


def test_nightly_origins_reject_an_empty_range_and_a_bad_step():
    assert bt.nightly_origins(date(2026, 11, 7), date(2026, 11, 1), every_days=1) == []
    with pytest.raises(ValueError):
        bt.nightly_origins(date(2026, 11, 1), date(2026, 11, 7), every_days=0)


def test_a_morning_origin_covers_every_slot_of_the_issue_day_at_horizon_zero():
    points = _run(_waits(ISSUE - timedelta(days=1), 30), [_local(ISSUE, 6, 0)], [0])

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
        "model_version": "v", "feature_version": "f", "production_version": "v", "use_weather": True,
        "origin_source": "production", "origins": [RUN.isoformat()],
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

    assert "05:00 Pacific on each issue date" in text
    [row_0] = [line for line in text.splitlines() if line.strip().startswith("0 |")]
    assert set(row_0.replace("|", "").split()) == {"0", "—"}


# ---------------------------------------------------------------------------
# Slot contexts as of the issue date
# ---------------------------------------------------------------------------

def _spy_context(near, far, use_weather=True):
    stored = {(16, near.isoformat()): DateContext(tier=4, has_special_event=False, temp_high=99.0, temp_low=98.0, precip_mm=50.0)}
    observed = {near: Weather(61.0, 44.0, 0.0), far: Weather(55.0, 40.0, 9.0)}
    real = as_of_context_for(stored, observed, use_weather)
    seen = {}

    def context_for(park_id, target, issue):
        seen[(target, issue)] = real(park_id, target, issue)
        return seen[(target, issue)]
    return context_for, seen


def test_slots_get_observed_weather_near_and_climatology_far():
    near, far = ISSUE + timedelta(days=1), ISSUE + timedelta(days=28)
    context_for, seen = _spy_context(near, far)

    _run(_waits(ISSUE, 30), [ORIGIN], [1, 28], context_for)

    assert seen[(near, ISSUE)] == DateContext(tier=4, has_special_event=False, temp_high=61.0, temp_low=44.0, precip_mm=0.0)
    expected_far = climatology(far)
    assert seen[(far, ISSUE)] == DateContext(temp_high=expected_far.temp_high, temp_low=expected_far.temp_low,
                                             precip_mm=expected_far.precip_mm)


def test_without_weather_no_weather_reaches_training_or_slots():
    near, far = ISSUE + timedelta(days=1), ISSUE + timedelta(days=28)
    context_for, seen = _spy_context(near, far, use_weather=False)

    _run(_waits(ISSUE, 30), [ORIGIN], [1, 28], context_for)

    assert seen and all(c.temp_high is None and c.precip_mm is None for c in seen.values())
    assert seen[(near, ISSUE)].tier == 4


def test_cli_accepts_an_origin_local_time():
    args = bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-02", "--origin-local-time", "06:00"])
    assert args.origin_local_time == time(6, 0)
    assert bt.resolve_origins(None, args) == bt.nightly_origins(date(2026, 11, 1), date(2026, 11, 2), 1, time(6, 0))
    assert bt.origin_label(args) == "06:00 Pacific on each issue date"


@pytest.mark.parametrize("value", ["6am", "25:00", "06:00+00:00"])
def test_cli_rejects_a_bad_origin_local_time(value, capsys):
    with pytest.raises(SystemExit):
        bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-02", "--origin-local-time", value])


def test_cli_rejects_an_origin_local_time_with_production_origins(capsys):
    with pytest.raises(SystemExit):
        bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03",
                        "--origins", "production", "--origin-local-time", "06:00"])
    assert "--origin-local-time applies to --origins nightly only" in capsys.readouterr().err


def test_report_names_a_local_time_origin_label():
    text = bt.format_report(_report(origin_source="nightly", origin_label="06:00 Pacific on each issue date"))
    assert "origins: 06:00 Pacific on each issue date" in text


def test_cli_passes_the_model_version_and_the_weather_switch():
    args = bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03",
                           "--model-version", "xgboost-per-ride-v1", "--no-weather"])
    assert (args.model_version, args.no_weather) == ("xgboost-per-ride-v1", True)

    defaults = bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03"])
    assert (defaults.model_version, defaults.no_weather) == (bt.MODEL_VERSION, False)


def test_production_origins_use_the_requested_model_version(fake_db):
    conn = fake_db.connect("x")
    args = bt._parse_args(["--first-issue", "2026-11-01", "--last-issue", "2026-11-03",
                           "--origins", "production", "--model-version", "old-v1"])

    bt.resolve_origins(conn, args)

    [statement] = conn.statements
    assert statement.params == ("old-v1", date(2026, 11, 1), date(2026, 11, 3))


def test_cli_cross_validation_is_off_unless_asked():
    base = ["--first-issue", "2026-11-01", "--last-issue", "2026-11-03"]
    assert bt._parse_args(base).cross_validate is False
    assert bt._parse_args(base + ["--cross-validate"]).cross_validate is True


def test_report_says_when_the_guard_was_on():
    assert "runtime guard on" in bt.format_report(_report(cross_validate=True))
    assert "runtime guard" not in bt.format_report(_report(cross_validate=False))
    assert "runtime guard" not in bt.format_report(_report())  # reports written before P6


def test_report_says_when_weather_was_off():
    text = bt.format_report(_report(use_weather=False))
    assert "weather features off" in text
    assert "weather features off" not in bt.format_report(_report())
