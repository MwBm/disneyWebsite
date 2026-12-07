"""Issue-date features: what a forecast issued on a park date can know about a target hour.

One implementation serves training, the nightly forecast and the backtest. A
row is (ride, target park date, park hour, issue date). Every wait it reads is
from a park date strictly before the issue date, the cutoff a run issued that
morning, before the park opens, really has. Training expands each observed open
hour into one row per TRAINING_HORIZONS entry, issued that many days earlier,
so the model sees exactly what serving gives it at each horizon: a h14 row's
"last same weekday" is two weeks old, as it is in production.

The data is the HourlyWait view (open-hour means, raw and archived alike),
pivoted to a dense (ride, park date, park hour) grid with NaN for a closed or
missing hour. Features are array lookups at date offsets from the issue date,
so 2.4M training rows take seconds, not Python loops.

The seasonal-naive baseline lives here too (seasonal_naive_values): it is both
the published yardstick and a model feature, and must be the same number in
both places.
"""

import warnings
from datetime import date, timedelta
from typing import Callable, Iterable, NamedTuple, Optional

import numpy as np

import calendar_dates
from schemas import DateContext
from weather import RAINY_PRECIP_MM

# ---------------------------------------------------------------------------
# Hourly waits
# ---------------------------------------------------------------------------


class HourlyWait(NamedTuple):
    avg_wait: float     # mean of open samples in the park hour
    open_samples: int   # how many open samples that mean covers


# (park_id, ride_id, park date, park hour) -> HourlyWait; closed hours are absent.
HourlyWaits = dict[tuple[int, int, date, int], HourlyWait]

HOURLY_WAITS_SQL = """
    SELECT "parkId", "rideId", "parkDate", hour, "avgWait", "openSampleCount"
    FROM "HourlyWait"
    WHERE "parkDate" >= %s AND "parkDate" < %s
      AND "avgWait" IS NOT NULL
"""

# Bounds that mean "every row" for fetch_hourly_waits.
ALL_DAYS = (date(1900, 1, 1), date(9999, 1, 1))


def fetch_hourly_waits(conn, start: date = ALL_DAYS[0], end: date = ALL_DAYS[1]) -> HourlyWaits:
    """Open hourly waits for park dates in [start, end); every open hour by default."""
    with conn.cursor() as cur:
        cur.execute(HOURLY_WAITS_SQL, (start, end))
        return {
            (park_id, ride_id, park_date, hour): HourlyWait(float(avg), int(n))
            for park_id, ride_id, park_date, hour, avg, n in cur.fetchall()
        }


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------

# Every horizon a training row is issued at. Serving covers 0–29; each of those
# is within a few days of one of these.
TRAINING_HORIZONS: tuple[int, ...] = (0, 1, 2, 3, 5, 7, 10, 14, 21, 28)
RECENT_DAYS = 7          # recent_mean_7d / recent_std_7d window, ending the day before the issue date
BASELINE_WEEKS = 4       # seasonal naive: same weekday over this many weeks before the issue date
BASELINE_FALLBACK_DAYS = 14  # ... else the same hour over this many days before the issue date
# ... else the ride's mean open wait over this many days before the issue date.
# Also the furthest back any feature reads, so a serving grid needs only this
# many days (FEATURE_LOOKBACK_DAYS).
BASELINE_LOOKBACK_DAYS = 35
FEATURE_LOOKBACK_DAYS = BASELINE_LOOKBACK_DAYS
EXTREME_HEAT_F = 95.0
HOURS = 24
# Rows per feature batch; bounds the temporary arrays to a few hundred MB.
FEATURE_CHUNK_ROWS = 250_000

FEATURE_NAMES: list[str] = [
    # Time signals
    "hour", "weekday", "month", "is_weekend",
    # Date context
    "tier", "has_special_event", "is_holiday", "is_school_break",
    # Weather
    "temp_high", "temp_range", "is_rainy", "precip_mm", "is_extreme_heat",
    # Interaction terms
    "hour_x_weekday", "hour_x_weekend", "month_x_weekday", "month_x_school_break",
    # Issue-date features
    "horizon_days", "same_weekday_1", "same_weekday_2", "recent_mean_7d", "recent_std_7d", "seasonal_naive",
]

RideKey = tuple[int, int]


def same_weekday_weeks_back(horizon: np.ndarray) -> np.ndarray:
    """How many weeks before the target its most recent same weekday before the issue date is.

    horizon 0–6 → 1 (target − 7 is before the issue date); 7–13 → 2; and so on.
    """
    return np.asarray(horizon) // 7 + 1


# ---------------------------------------------------------------------------
# Grid
# ---------------------------------------------------------------------------


class WaitGrid:
    """Open hourly waits as a dense (ride, park date, park hour) array; NaN = closed or unknown.

    Days are integer offsets from `first_day`. Reading a day outside the grid
    gives NaN, never an error, so callers can ask for any offset.
    """

    def __init__(self, ride_keys: Iterable[RideKey], first_day: date, values: np.ndarray):
        self.ride_keys: tuple[RideKey, ...] = tuple(ride_keys)
        self.first_day = first_day
        self.values = values
        if values.shape[0] != len(self.ride_keys) or values.shape[2] != HOURS:
            raise ValueError(f"grid shape {values.shape} does not match {len(self.ride_keys)} rides × days × {HOURS}")
        self.ride_index = {key: i for i, key in enumerate(self.ride_keys)}
        known = ~np.isnan(values)
        # Prefix sums over days of each ride's open-hour total and count, for window means.
        self._sum = np.zeros((len(self.ride_keys), values.shape[1] + 1))
        self._count = np.zeros((len(self.ride_keys), values.shape[1] + 1))
        np.cumsum(np.where(known, values, 0.0).sum(axis=2), axis=1, out=self._sum[:, 1:])
        np.cumsum(known.sum(axis=2), axis=1, out=self._count[:, 1:])

    @classmethod
    def from_waits(
        cls,
        waits: HourlyWaits,
        ride_keys: Optional[Iterable[RideKey]] = None,
        first_day: Optional[date] = None,
        last_day: Optional[date] = None,
    ) -> "WaitGrid":
        """A grid of `waits` for `ride_keys` (default: every ride in `waits`), first_day..last_day inclusive.

        Hours outside the day range or for other rides are left out. With no
        waits and no bounds the grid has one empty day.
        """
        keys = sorted(set(ride_keys) if ride_keys is not None else {(p, r) for p, r, _, _ in waits})
        days = [d for (_, _, d, _) in waits]
        first = first_day or (min(days) if days else date(2000, 1, 1))
        last = last_day or (max(days) if days else first)
        if last < first:
            last = first - timedelta(days=1)
        n_days = (last - first).days + 1
        values = np.full((len(keys), max(n_days, 0), HOURS), np.nan)
        index = {key: i for i, key in enumerate(keys)}
        for (park_id, ride_id, day, hour), wait in waits.items():
            i = index.get((park_id, ride_id))
            offset = (day - first).days
            if i is not None and 0 <= offset < n_days:
                values[i, offset, hour] = wait.avg_wait
        return cls(keys, first, values)

    @property
    def n_days(self) -> int:
        return self.values.shape[1]

    def offset(self, day: date) -> int:
        return (day - self.first_day).days

    def day(self, offset: int) -> date:
        return self.first_day + timedelta(days=int(offset))

    def gather(self, ride_idx: np.ndarray, day: np.ndarray, hour: np.ndarray) -> np.ndarray:
        """values[ride, day, hour] per row; NaN where the day is outside the grid."""
        day = np.asarray(day)
        out = np.full(day.shape, np.nan)
        inside = (day >= 0) & (day < self.n_days)
        out[inside] = self.values[np.asarray(ride_idx)[inside], day[inside], np.asarray(hour)[inside]]
        return out

    def window_mean(self, ride_idx: np.ndarray, start: np.ndarray, end: np.ndarray) -> np.ndarray:
        """Mean of every open hour of the ride over days [start, end); NaN when there is none."""
        start = np.clip(np.asarray(start), 0, self.n_days)
        end = np.clip(np.asarray(end), 0, self.n_days)
        ride_idx = np.asarray(ride_idx)
        total = self._sum[ride_idx, end] - self._sum[ride_idx, start]
        count = self._count[ride_idx, end] - self._count[ride_idx, start]
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(count > 0, total / np.where(count > 0, count, 1), np.nan)


def _nanmedian_rows(stack: np.ndarray) -> np.ndarray:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN rows → NaN, which is what we want
        return np.nanmedian(stack, axis=1)


def _stack_days(grid: WaitGrid, ride_idx, days: list[np.ndarray], hour) -> np.ndarray:
    return np.stack([grid.gather(ride_idx, d, hour) for d in days], axis=1)


# ---------------------------------------------------------------------------
# Issue-date features
# ---------------------------------------------------------------------------


class IssueRows(NamedTuple):
    """Rows to compute features for; days are offsets from the grid's first_day."""
    ride_idx: np.ndarray    # index into grid.ride_keys
    target_day: np.ndarray
    hour: np.ndarray        # park hour 0–23
    issue_day: np.ndarray   # never after target_day

    def __len__(self) -> int:
        return len(self.ride_idx)

    def take(self, index) -> "IssueRows":
        return IssueRows(*(column[index] for column in self))


def issue_rows(ride_idx, target_day, hour, issue_day) -> IssueRows:
    rows = IssueRows(*(np.asarray(c, dtype=np.int64).reshape(-1) for c in (ride_idx, target_day, hour, issue_day)))
    if len({len(c) for c in rows}) != 1:
        raise ValueError("IssueRows columns must have the same length")
    if len(rows) and (rows.target_day < rows.issue_day).any():
        raise ValueError("a target day is before its issue date")
    if len(rows) and ((rows.hour < 0) | (rows.hour >= HOURS)).any():
        raise ValueError("hour must be 0–23")
    return rows


def seasonal_naive_values(grid: WaitGrid, rows: IssueRows) -> np.ndarray:
    """The seasonal-naive baseline per row; NaN when the ride has no history in the window.

    1. Median at the same weekday and hour over the BASELINE_WEEKS weeks before
       the issue date (target − 7k for every k that lands in that window).
    2. Else the median at that hour over the BASELINE_FALLBACK_DAYS days before
       the issue date.
    3. Else the ride's mean open wait over the BASELINE_LOOKBACK_DAYS days
       before the issue date.
    Only days before the issue date are read.
    """
    n = len(rows)
    if n == 0:
        return np.empty(0)
    window_start = rows.issue_day - 7 * BASELINE_WEEKS
    max_k = int(((rows.target_day - window_start).max()) // 7)
    columns = []
    for k in range(1, max_k + 1):
        day = rows.target_day - 7 * k
        values = grid.gather(rows.ride_idx, day, rows.hour)
        values[(day < window_start) | (day >= rows.issue_day)] = np.nan
        columns.append(values)
    result = _nanmedian_rows(np.stack(columns, axis=1)) if columns else np.full(n, np.nan)

    need = np.isnan(result)
    if need.any():
        sub = rows.take(need)
        same_hour = _stack_days(grid, sub.ride_idx, [sub.issue_day - d for d in range(1, BASELINE_FALLBACK_DAYS + 1)], sub.hour)
        result[need] = _nanmedian_rows(same_hour)
    need = np.isnan(result)
    if need.any():
        sub = rows.take(need)
        result[need] = grid.window_mean(sub.ride_idx, sub.issue_day - BASELINE_LOOKBACK_DAYS, sub.issue_day)
    return result


def issue_lag_features(grid: WaitGrid, rows: IssueRows) -> dict[str, np.ndarray]:
    """The issue-date wait features per row (see FEATURE_NAMES), all NaN-able."""
    horizon = rows.target_day - rows.issue_day
    weeks_back = same_weekday_weeks_back(horizon)
    recent = _stack_days(grid, rows.ride_idx, [rows.issue_day - d for d in range(1, RECENT_DAYS + 1)], rows.hour)
    recent_count = (~np.isnan(recent)).sum(axis=1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        recent_mean = np.nanmean(recent, axis=1)
        recent_std = np.nanstd(recent, axis=1)
    # One value has no spread to measure; 0 would claim a perfectly steady ride.
    recent_std[recent_count < 2] = np.nan
    return {
        "horizon_days": horizon.astype(float),
        "same_weekday_1": grid.gather(rows.ride_idx, rows.target_day - 7 * weeks_back, rows.hour),
        "same_weekday_2": grid.gather(rows.ride_idx, rows.target_day - 7 * (weeks_back + 1), rows.hour),
        "recent_mean_7d": recent_mean,
        "recent_std_7d": recent_std,
        "seasonal_naive": seasonal_naive_values(grid, rows),
    }


# ---------------------------------------------------------------------------
# Date and context features
# ---------------------------------------------------------------------------

# (park_id, target park date, issue park date) -> what is known about the target day.
ContextFor = Callable[[int, date, date], Optional[DateContext]]

NAN = float("nan")


def _known(value) -> float:
    return NAN if value is None else float(value)


def context_values(context: Optional[DateContext]) -> dict[str, float]:
    """The date-context features of one DateContext; NaN for anything unknown."""
    context = context or DateContext()
    temp_high = _known(context.temp_high)
    return {
        "tier": _known(context.tier),
        "has_special_event": _known(context.has_special_event),
        "temp_high": temp_high,
        "temp_range": temp_high - _known(context.temp_low),
        "precip_mm": _known(context.precip_mm),
        "is_rainy": NAN if context.precip_mm is None else float(context.precip_mm >= RAINY_PRECIP_MM),
        "is_extreme_heat": NAN if context.temp_high is None else float(context.temp_high > EXTREME_HEAT_F),
    }


def calendar_values(day: date) -> dict[str, float]:
    weekday = float(day.weekday())
    return {
        "weekday": weekday,
        "month": float(day.month),
        "is_weekend": 1.0 if day.weekday() >= 5 else 0.0,
        "is_holiday": 1.0 if calendar_dates.is_holiday(day) else 0.0,
        "is_school_break": 1.0 if calendar_dates.is_school_break(day) else 0.0,
    }


CONTEXT_NAMES = list(context_values(None))
CALENDAR_NAMES = ["weekday", "month", "is_weekend", "is_holiday", "is_school_break"]


def _per_unique(keys: np.ndarray, compute: Callable[[int], dict[str, float]], names: list[str]) -> dict[str, np.ndarray]:
    """compute(first row index) once per distinct key, broadcast back to every row."""
    unique, first, inverse = np.unique(keys, return_index=True, return_inverse=True)
    computed = [compute(int(i)) for i in first]
    table = np.array([[values[name] for name in names] for values in computed], dtype=float).reshape(len(unique), len(names))
    return {name: table[inverse, j] for j, name in enumerate(names)}


def _chunk_matrix(grid: WaitGrid, rows: IssueRows, context_for: ContextFor) -> np.ndarray:
    n = len(rows)
    columns: dict[str, np.ndarray] = {}
    columns["hour"] = rows.hour.astype(float)
    columns.update(_per_unique(rows.target_day, lambda i: calendar_values(grid.day(rows.target_day[i])), CALENDAR_NAMES))

    park_ids = np.array([grid.ride_keys[i][0] for i in range(len(grid.ride_keys))], dtype=np.int64)
    park = park_ids[rows.ride_idx] if len(grid.ride_keys) else np.zeros(n, dtype=np.int64)
    # One context per (park, target day, issue day): a few thousand distinct keys for millions of rows.
    span = 1 << 20
    context_key = (park * span + (rows.target_day + span // 2)) * span + (rows.issue_day + span // 2)
    columns.update(_per_unique(
        context_key,
        lambda i: context_values(context_for(int(park[i]), grid.day(rows.target_day[i]), grid.day(rows.issue_day[i]))),
        CONTEXT_NAMES,
    ))
    columns["hour_x_weekday"] = columns["hour"] * columns["weekday"]
    columns["hour_x_weekend"] = columns["hour"] * columns["is_weekend"]
    columns["month_x_weekday"] = columns["month"] * columns["weekday"]
    columns["month_x_school_break"] = columns["month"] * columns["is_school_break"]
    columns.update(issue_lag_features(grid, rows))

    matrix = np.empty((n, len(FEATURE_NAMES)), dtype=np.float32)
    for j, name in enumerate(FEATURE_NAMES):
        matrix[:, j] = columns[name]
    return matrix


def feature_matrix(grid: WaitGrid, rows: IssueRows, context_for: ContextFor) -> np.ndarray:
    """float32 (rows × FEATURE_NAMES) matrix; the one feature builder for training, serving and the backtest."""
    if len(rows) == 0:
        return np.empty((0, len(FEATURE_NAMES)), dtype=np.float32)
    parts = [
        _chunk_matrix(grid, rows.take(slice(start, start + FEATURE_CHUNK_ROWS)), context_for)
        for start in range(0, len(rows), FEATURE_CHUNK_ROWS)
    ]
    return np.concatenate(parts, axis=0)


# ---------------------------------------------------------------------------
# Training rows
# ---------------------------------------------------------------------------


class TrainingSet(NamedTuple):
    """Every observed open hour, once per training horizon, ordered by ride then target day."""
    rows: IssueRows
    X: np.ndarray   # float32, FEATURE_NAMES columns
    y: np.ndarray   # float32 observed wait

    def ride_slice(self, ride_idx: int, before_day: int) -> slice:
        """This ride's rows with a target day before `before_day` (rows are sorted that way)."""
        start, end = np.searchsorted(self.rows.ride_idx, [ride_idx, ride_idx + 1])
        stop = start + int(np.searchsorted(self.rows.target_day[start:end], before_day))
        return slice(int(start), stop)


def training_rows(grid: WaitGrid, before_day: Optional[int] = None, horizons=TRAINING_HORIZONS) -> tuple[IssueRows, np.ndarray]:
    """One row per (observed open hour with target day < before_day, horizon); sorted by ride, target day.

    The issue date of each row is target − horizon, so its features read only
    days before that.
    """
    stop = grid.n_days if before_day is None else max(0, min(before_day, grid.n_days))
    values = grid.values[:, :stop, :]
    ride, day, hour = np.nonzero(~np.isnan(values))  # C order: ride, then day, then hour
    y = values[ride, day, hour]
    h = np.asarray(sorted(set(horizons)), dtype=np.int64)
    if (h < 0).any():
        raise ValueError("horizons must be non-negative")
    k = len(h)
    rows = issue_rows(np.repeat(ride, k), np.repeat(day, k), np.repeat(hour, k), np.repeat(day, k) - np.tile(h, len(ride)))
    return rows, np.repeat(y, k)


def build_training_set(grid: WaitGrid, context_for: ContextFor, before_day: Optional[int] = None, horizons=TRAINING_HORIZONS) -> TrainingSet:
    rows, y = training_rows(grid, before_day, horizons)
    return TrainingSet(rows, feature_matrix(grid, rows, context_for), y.astype(np.float32))


def issue_date_folds(target_day: np.ndarray, issue_day: np.ndarray, n_splits: int) -> list[tuple[np.ndarray, np.ndarray]]:
    """Walk-forward folds that respect the issue date.

    The distinct target days are cut into n_splits + 1 consecutive blocks.
    Fold k trains on rows whose target is before block k starts and validates
    on rows *issued* within block k, so a h28 validation row is scored by a
    model that never saw anything after its issue date, as in production.
    Folds with no training or no validation rows are dropped; [] means no CV
    estimate is possible.
    """
    days = np.unique(target_day)
    n_splits = min(n_splits, len(days) - 1)
    if n_splits < 1:
        return []
    blocks = np.array_split(days, n_splits + 1)
    folds = []
    for block in blocks[1:]:
        start, end = int(block[0]), int(block[-1]) + 1
        train = np.nonzero(target_day < start)[0]
        val = np.nonzero((issue_day >= start) & (issue_day < end))[0]
        if len(train) and len(val):
            folds.append((train, val))
    return folds


# ---------------------------------------------------------------------------
# Serving rows
# ---------------------------------------------------------------------------


def serving_rows(grid: WaitGrid, ride_keys: Iterable[RideKey], targets: Iterable[tuple[date, int]], issue_date: date) -> tuple[IssueRows, list[tuple[RideKey, date, int]]]:
    """Rows for every ride × (target park date, park hour), issued on `issue_date`.

    Returns the rows and, aligned with them, the (ride key, date, hour) each
    one stands for. Rides missing from the grid are left out.
    """
    targets = sorted(set(targets))
    labels, ride_idx, target_day, hour = [], [], [], []
    for key in ride_keys:
        i = grid.ride_index.get(key)
        if i is None:
            continue
        for day, h in targets:
            labels.append((key, day, h))
            ride_idx.append(i)
            target_day.append(grid.offset(day))
            hour.append(h)
    issue = grid.offset(issue_date)
    return issue_rows(ride_idx, target_day, hour, [issue] * len(ride_idx)), labels
