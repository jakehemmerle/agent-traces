"""Shared fixtures. The session starts one throwaway Postgres cluster from the dev shell."""

import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from support import alembic, database_url


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        pytest.fail(
            f"{name} is not on PATH. Run the tests inside the dev shell: "
            "nix develop -c uv run pytest",
            pytrace=False,
        )
    return path


def _run(args: list[str | Path], log: Path | None = None) -> None:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = result.stdout + result.stderr
        if log is not None and log.exists():
            detail += log.read_text()
        pytest.fail(f"{Path(args[0]).name} failed:\n{detail}", pytrace=False)


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """Start a Postgres cluster that listens on a unix socket only, and yield its URL.

    The cluster lives under /tmp, not under pytest's temporary directory. macOS
    limits a unix socket path to 104 bytes, and the macOS temporary directory is
    long enough to break that limit.
    """
    initdb = _tool("initdb")
    pg_ctl = _tool("pg_ctl")
    root = Path(tempfile.mkdtemp(prefix="at-pg-", dir="/tmp"))
    data = root / "data"
    log = root / "postgres.log"
    try:
        _run(
            [
                initdb,
                "--auth=trust",
                "--username=postgres",
                "--encoding=UTF8",
                "--locale=C",
                "--no-sync",
                "--no-instructions",
                "--pgdata",
                data,
            ]
        )
        server_options = f"-c listen_addresses='' -k {root} -c fsync=off"
        _run([pg_ctl, "--pgdata", data, "--log", log, "-o", server_options, "-w", "start"], log)
        try:
            yield f"postgresql://postgres@/postgres?host={root}"
        finally:
            _run([pg_ctl, "--pgdata", data, "-m", "fast", "-w", "stop"], log)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _create_database(server_url: str, template: str | None = None) -> str:
    name = f"test_{uuid.uuid4().hex[:12]}"
    statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
    if template is not None:
        statement += sql.SQL(" TEMPLATE {}").format(sql.Identifier(template))
    with psycopg.connect(server_url, autocommit=True) as conn:
        conn.execute(statement)
    return name


def _drop_database(server_url: str, name: str) -> None:
    with psycopg.connect(server_url, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_database_url(postgres_url: str) -> Iterator[str]:
    """Yield the URL of a new, empty database that the test owns."""
    name = _create_database(postgres_url)
    try:
        yield database_url(postgres_url, name)
    finally:
        _drop_database(postgres_url, name)


@pytest.fixture(scope="session")
def migrated_template(postgres_url: str) -> str:
    """Create one database at the head migration for tests to copy."""
    name = _create_database(postgres_url)
    alembic(database_url(postgres_url, name), "upgrade", "head")
    return name


def _migrated_database(postgres_url: str, migrated_template: str) -> Iterator[psycopg.Connection]:
    name = _create_database(postgres_url, template=migrated_template)
    try:
        with psycopg.connect(database_url(postgres_url, name)) as conn:
            yield conn
    finally:
        _drop_database(postgres_url, name)


@pytest.fixture
def db(postgres_url: str, migrated_template: str) -> Iterator[psycopg.Connection]:
    """Yield a connection to a new database copied from the migrated template."""
    yield from _migrated_database(postgres_url, migrated_template)


@pytest.fixture
def other_db(postgres_url: str, migrated_template: str) -> Iterator[psycopg.Connection]:
    """Yield a connection to a second new database, for tests that compare two runs."""
    yield from _migrated_database(postgres_url, migrated_template)
