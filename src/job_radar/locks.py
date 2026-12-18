"""Run locks: a host-local file lock for SQLite, a database lease for Postgres.

SQLite databases live on one host, so ``flock`` on a file next to the database is
enough. On Postgres (Neon, Vercel Functions) invocations run on different
instances, often behind a transaction-mode pooler where session advisory locks
are not reliable; a lease row with an owner and an expiry is used instead. A
crashed holder can block the lease for at most its TTL.
"""

import fcntl
import hashlib
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from job_radar.db import is_postgres_url

PIPELINE_LOCK = "pipeline"
# Longer than the 300 s function limit, so a killed invocation frees the lease.
STAGE_LEASE_SECONDS = 330
# Local CLI cycles (daily with Playwright, crew) may run for many minutes.
CLI_LEASE_SECONDS = 3600


class RunAlreadyActiveError(RuntimeError):
    pass


class RunLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.file: Any | None = None

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+")
        try:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            self.file.close()
            raise RunAlreadyActiveError("another job-radar run is active") from error
        return self

    def __exit__(self, *_: object) -> None:
        if self.file is not None:
            fcntl.flock(self.file.fileno(), fcntl.LOCK_UN)
            self.file.close()


def run_lock_path(database: Path | str, name: str = PIPELINE_LOCK) -> Path:
    """Host-local lock file guarding one pipeline run per database."""
    suffix = ".run.lock" if name == PIPELINE_LOCK else f".{name}.lock"
    if isinstance(database, str) and is_postgres_url(database):
        digest = hashlib.sha256(database.encode()).hexdigest()[:16]
        return Path(tempfile.gettempdir()) / f"job-radar-{digest}{suffix}"
    database = Path(database)
    return database.with_suffix(database.suffix + suffix)


@contextmanager
def pipeline_lock(
    repository,
    name: str = PIPELINE_LOCK,
    *,
    ttl_seconds: float = STAGE_LEASE_SECONDS,
    owner: str | None = None,
) -> Iterator[str]:
    """Hold ``name`` for the duration of the block or raise RunAlreadyActiveError."""
    owner = owner or uuid.uuid4().hex
    if repository.is_postgres:
        if not repository.acquire_lease(name, owner, ttl_seconds):
            raise RunAlreadyActiveError(f"another job-radar {name} run is active")
        try:
            yield owner
        finally:
            try:
                repository.release_lease(name, owner)
            except Exception:
                pass  # The lease expires on its own; never mask the block's error.
        return
    with RunLock(run_lock_path(repository.target, name)):
        yield owner
