"""Shared fixtures. The session starts one throwaway Postgres cluster from the dev shell."""

import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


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
