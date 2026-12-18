"""Backend selection for the test suite.

Without ``JOB_RADAR_TEST_DATABASE_URL`` every test uses SQLite files under
``tmp_path`` exactly as before. With it (e.g.
``postgresql://user:pass@localhost/jobradar_test``) every SQLite path a test opens
is transparently mapped to its own fresh Postgres schema, so the whole suite runs
against a real Postgres server. Tests marked ``sqlite_only`` inspect SQLite
internals and stay on SQLite.

The ``backend_database`` fixture runs a test on both backends in one session; its
Postgres case is skipped when the variable is unset.
"""

import os
import uuid
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest

from job_radar import storage

POSTGRES_URL = os.getenv("JOB_RADAR_TEST_DATABASE_URL", "").strip()
APPLICATION_NAME = "job_radar_tests"
_RUN_PREFIX = f"jrt_{uuid.uuid4().hex[:8]}"
_SCHEMAS: list[str] = []


def _schema_url(schema: str) -> str:
    parts = urlsplit(POSTGRES_URL)
    query = dict(parse_qsl(parts.query))
    query["options"] = f"-csearch_path={schema}"
    query["application_name"] = APPLICATION_NAME
    return urlunsplit(parts._replace(query=urlencode(query)))


def _admin():
    import psycopg

    return psycopg.connect(POSTGRES_URL, autocommit=True)


def new_postgres_database() -> str:
    """Create an isolated schema and return a URL whose search_path points at it."""
    schema = f"{_RUN_PREFIX}_{len(_SCHEMAS)}"
    with _admin() as connection:
        connection.execute(f'CREATE SCHEMA "{schema}"')
    _SCHEMAS.append(schema)
    return _schema_url(schema)


def pytest_sessionfinish(session, exitstatus):
    if not POSTGRES_URL or not _SCHEMAS:
        return
    with _admin() as connection:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE application_name = %s AND pid <> pg_backend_pid()",
            (APPLICATION_NAME,),
        )
        for schema in _SCHEMAS:
            connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


@pytest.fixture(autouse=True)
def _postgres_backend(request, monkeypatch):
    if (
        not POSTGRES_URL
        or request.node.get_closest_marker("sqlite_only")
        or "backend_database" in request.fixturenames
    ):
        yield
        return
    original = storage.resolve_database
    mapping: dict[str, str] = {}

    def resolve(target):
        resolved = original(target)
        if isinstance(resolved, str):
            return resolved
        key = str(Path(resolved).resolve())
        if key not in mapping:
            mapping[key] = new_postgres_database()
        return mapping[key]

    monkeypatch.setattr(storage, "resolve_database", resolve)
    yield


@pytest.fixture(params=["sqlite", "postgres"])
def backend_database(request, tmp_path):
    """A fresh database target on each backend: a SQLite path or a Postgres URL."""
    if request.param == "sqlite":
        return tmp_path / "jobs.db"
    if not POSTGRES_URL:
        pytest.skip("set JOB_RADAR_TEST_DATABASE_URL to run Postgres tests")
    return new_postgres_database()
