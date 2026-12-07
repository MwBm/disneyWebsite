"""Shared test doubles for the database.

MagicMock accepts every call and records it in a shape that is awkward to
assert on — "did this job issue any SELECT, and against which table?" is hard
to answer from mock_calls. FakeConnection records exactly the SQL each cursor
ran, in order, alongside commit/rollback, and can be told to fail on a given
statement. The orchestration tests and the egress guard depend on that.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import common


def normalize_sql(sql: str) -> str:
    return " ".join(sql.split())


@dataclass
class Statement:
    sql: str
    params: object
    many: bool


class FakeCursor:
    def __init__(self, conn: "FakeConnection"):
        self._conn = conn
        self._rows: list[tuple] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, sql, params=None):
        self._rows = self._conn._run(Statement(normalize_sql(sql), params, many=False))
        self.rowcount = len(self._rows)

    def executemany(self, sql, params_seq):
        params = list(params_seq)
        self._conn._run(Statement(normalize_sql(sql), params, many=True))
        self.rowcount = len(params)

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None


@dataclass
class FakeConnection:
    autocommit: bool = False
    results: dict[str, list[tuple]] = field(default_factory=dict)
    fail_on: dict[str, Exception] = field(default_factory=dict)
    statements: list[Statement] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    closed: bool = False

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.events.append("commit")

    def rollback(self):
        self.events.append("rollback")

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True
        return False

    @property
    def sql(self) -> list[str]:
        return [s.sql for s in self.statements]

    def _run(self, statement: Statement) -> list[tuple]:
        """Record the statement, then fail or return rows by substring match."""
        self.statements.append(statement)
        self.events.append("execute")
        for fragment, error in self.fail_on.items():
            if fragment in statement.sql:
                raise error
        for fragment, rows in self.results.items():
            if fragment in statement.sql:
                return rows
        return []


class FakeDatabase:
    """Hands out a new FakeConnection per connect() call and keeps every one.

    run_logged_job opens one connection for the work and, on failure, a second
    autocommit connection for the failure log; tests inspect each separately.
    `results` and `fail_on` apply to every connection. `connect_failures` maps a
    0-based connect() attempt index to the exception that attempt raises.
    """

    def __init__(self):
        self.connections: list[FakeConnection] = []
        self.results: dict[str, list[tuple]] = {}
        self.fail_on: dict[str, Exception] = {}
        self.connect_failures: dict[int, Exception] = {}
        self.connect_attempts = 0

    def connect(self, db_url, *, autocommit=False):
        attempt = self.connect_attempts
        self.connect_attempts += 1
        if attempt in self.connect_failures:
            raise self.connect_failures[attempt]
        conn = FakeConnection(autocommit=autocommit, results=self.results, fail_on=self.fail_on)
        self.connections.append(conn)
        return conn

    @property
    def statements(self) -> list[Statement]:
        return [s for conn in self.connections for s in conn.statements]

    def collect_runs(self) -> list[dict]:
        """Every CollectRun insert, as {"job", "ran_at", "rows", "success", "error"}."""
        columns = ("id", "job", "ran_at", "rows", "success", "error")
        return [
            dict(zip(columns, s.params))
            for s in self.statements
            if 'INSERT INTO "CollectRun"' in s.sql
        ]


@pytest.fixture
def fake_db(monkeypatch) -> FakeDatabase:
    """Route every common.connect() to a FakeDatabase and forbid real connections.

    Scripts may import connect by name (`from common import connect`), which a
    patch on common.connect alone would miss — the test would then silently
    open a real connection. Every loaded module holding that same function is
    patched, and psycopg.connect itself raises, so a missed seam fails loudly.
    """
    import sys

    import psycopg

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost:5432/db")
    monkeypatch.delenv("DIRECT_URL", raising=False)
    monkeypatch.setattr(common, "JOB_RETRY_BASE_SECONDS", 0)
    db = FakeDatabase()
    real_connect = common.connect
    for module in list(sys.modules.values()):
        if getattr(module, "connect", None) is real_connect:
            monkeypatch.setattr(module, "connect", db.connect)

    def refuse(*args, **kwargs):
        raise AssertionError("a test using fake_db tried to open a real database connection")

    monkeypatch.setattr(psycopg, "connect", refuse)
    return db


class NetworkBlocked(RuntimeError):
    """A test reached for the real network; stub the call (see open_meteo) instead."""


@pytest.fixture(autouse=True)
def no_real_http(monkeypatch):
    """No test may call a real HTTP service. Tests that fetch replace httpx.get themselves.

    NetworkBlocked is not an httpx error, so code that tolerates network
    failures (refresh_recent_observations) cannot swallow it: an unstubbed
    fetch fails the test.
    """
    def blocked(url, *args, **kwargs):
        raise NetworkBlocked(f"test tried to fetch {url}")

    monkeypatch.setattr(httpx, "get", blocked)


@pytest.fixture
def open_meteo(monkeypatch):
    """Serve Open-Meteo archive responses: set `.days` to {date: (high, low, precip)} or `.status` to fail."""
    class FakeArchive:
        def __init__(self):
            self.days: dict = {}
            self.status = 200
            self.requests: list[dict] = []

        def get(self, url, timeout):
            query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            self.requests.append(query)
            request = httpx.Request("GET", url)
            if self.status != 200:
                return httpx.Response(self.status, request=request)
            start, end = date.fromisoformat(query["start_date"]), date.fromisoformat(query["end_date"])
            days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
            values = [self.days.get(d, (None, None, None)) for d in days]
            body = {"daily": {
                "time": [d.isoformat() for d in days],
                "temperature_2m_max": [v[0] for v in values],
                "temperature_2m_min": [v[1] for v in values],
                "precipitation_sum": [v[2] for v in values],
            }}
            return httpx.Response(200, json=body, request=request)

    archive = FakeArchive()
    monkeypatch.setattr(common, "FETCH_RETRY_BASE_SECONDS", 0)
    monkeypatch.setattr(httpx, "get", archive.get)
    return archive
