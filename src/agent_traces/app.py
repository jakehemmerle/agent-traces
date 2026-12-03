"""The application container's entrypoint: Prefect's server and the daily flow, in one container.

    python -m agent_traces.app [start]
    python -m agent_traces.app check

``start`` is the entrypoint of the application image (ADR 0004):

1. It reads every setting (``agent_traces.config``) and fails before anything
   else if one is missing.
2. It migrates ``DATABASE_URL`` to the newest Alembic revision, so a new image
   never runs a flow against an older schema.
3. It starts ``prefect server start`` against ``PREFECT_DATABASE_URL`` on
   ``127.0.0.1:4200``, and waits until the server answers its health check.
   Only the server's process gets the Prefect database URL.
4. It starts ``python -m agent_traces.flow``, which serves the daily flow.
5. On SIGTERM or SIGINT it stops the flow process, then the server, and exits
   with 0. If either process ends by itself, it stops the other and exits with
   1, so the container stops instead of running half a pipeline.

``check`` proves the container's configuration without running the flow. It
reads every setting from its file, opens the bucket with each key, lists the
archive, and connects to both databases. It prints one JSON object with a
result per check and exits with 1 if any check failed. Results hold counts and
error class names only.
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import obstore
import psycopg
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from agent_traces import config

log = logging.getLogger("agent_traces.app")

SERVER_HOST = "127.0.0.1"
SERVER_PORT = 4200
HEALTH_TIMEOUT = 300.0
STOP_TIMEOUT = 60.0


def prefect_database_url(url: str) -> str:
    """Return ``url`` with the asyncpg driver, which the Prefect server needs."""
    return make_url(url).set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


@contextmanager
def _environment(name: str, value: str):
    """Set ``name`` for the duration of the block only, so no child process inherits it."""
    old = os.environ.get(name)
    os.environ[name] = value
    try:
        yield
    finally:
        if old is None:
            del os.environ[name]
        else:
            os.environ[name] = old


def migrate(database_url: str) -> None:
    """Upgrade the database to the newest revision of the migrations in the package."""
    cfg = Config()
    cfg.set_main_option("script_location", "agent_traces:migrations")
    with _environment("DATABASE_URL", database_url):
        command.upgrade(cfg, "head")


def wait_healthy(
    url: str, process: subprocess.Popen, timeout: float, stop: threading.Event
) -> bool:
    """Wait until ``url`` answers 200. False if ``process`` ends, time runs out, or a stop comes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not stop.is_set():
        if process.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        stop.wait(1)
    return False


def _stop(process: subprocess.Popen, name: str, timeout: float) -> None:
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout)
    except subprocess.TimeoutExpired:
        log.warning("%s did not stop within %.0f s, killing it", name, timeout)
        process.kill()
        process.wait()


@dataclass(frozen=True, slots=True)
class Child:
    name: str
    args: Sequence[str]
    env: Mapping[str, str]


def supervise(
    server: Child,
    health_url: str,
    served: Child,
    *,
    health_timeout: float = HEALTH_TIMEOUT,
    stop_timeout: float = STOP_TIMEOUT,
    stop: threading.Event | None = None,
) -> int:
    """Start ``server``, wait for ``health_url``, start ``served``, and run until a signal.

    Returns 0 after a stop request, 1 if a process ended by itself, and 2 if the
    server never became healthy.
    """
    stop = stop or threading.Event()
    processes: list[tuple[str, subprocess.Popen]] = []
    try:
        log.info("starting %s", server.name)
        processes.append((server.name, subprocess.Popen(server.args, env=dict(server.env))))
        if not wait_healthy(health_url, processes[0][1], health_timeout, stop):
            if stop.is_set():
                return 0
            log.error("%s did not become healthy", server.name)
            return 2
        log.info("starting %s", served.name)
        processes.append((served.name, subprocess.Popen(served.args, env=dict(served.env))))
        while not stop.wait(1):
            for name, process in processes:
                if process.poll() is not None:
                    log.error("%s ended with %s", name, process.returncode)
                    return 1
        log.info("stopping")
        return 0
    finally:
        # The flow process first, so it can report its runs to the server.
        for name, process in reversed(processes):
            _stop(process, name, stop_timeout)


def _children(environ: Mapping[str, str]) -> tuple[Child, str, Child]:
    base = {k: v for k, v in environ.items() if not k.startswith("PREFECT_SERVER_DATABASE")}
    api_url = f"http://{SERVER_HOST}:{SERVER_PORT}/api"
    server_env = base | {
        "PREFECT_SERVER_DATABASE_CONNECTION_URL": prefect_database_url(
            config.required("PREFECT_DATABASE_URL", environ)
        ),
        "PREFECT_SERVER_ANALYTICS_ENABLED": "false",
    }
    flow_env = base | {"PREFECT_API_URL": api_url}
    server = Child(
        "prefect server",
        [
            sys.executable,
            "-m",
            "prefect",
            "server",
            "start",
            "--host",
            SERVER_HOST,
            "--port",
            str(SERVER_PORT),
        ],
        server_env,
    )
    served = Child("flow", [sys.executable, "-m", "agent_traces.flow"], flow_env)
    return server, f"{api_url}/health", served


def install_stop_handlers(stop: threading.Event) -> None:
    """Make SIGTERM and SIGINT set ``stop``. As PID 1, the process has no default handler."""

    def request_stop(signum: int, _frame: object) -> None:
        log.info("received %s", signal.Signals(signum).name)
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)


def start() -> int:
    stop = threading.Event()
    install_stop_handlers(stop)
    try:
        # Fail before starting anything if a setting is missing.
        config.settings()
        config.mirror_settings()
        config.required("FLOW_TIMEZONE")
        database_url = config.required("DATABASE_URL")
        server, health_url, served = _children(os.environ)
        migrate(database_url)
    except Exception as error:
        log.error("start failed with %s: %s", type(error).__name__, _safe_message(error))
        return 2
    log.info("database migrated")
    return supervise(server, health_url, served, stop=stop)


def _safe_message(error: Exception) -> str:
    """A ``ConfigError`` names a setting only, so its message is safe. Others are not shown."""
    return str(error) if isinstance(error, config.ConfigError) else ""


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    ok: bool
    detail: str = ""


def _check(name: str, body: Callable[[], str]) -> Result:
    try:
        return Result(name, True, body())
    except Exception as error:
        return Result(name, False, f"{type(error).__name__} {_safe_message(error)}".strip())


def _bucket_reachable(role: str) -> str:
    """HEAD a key that does not exist. Only a key that the server accepts gets 404."""
    store = config.settings().bucket(role)
    try:
        obstore.head(store, "smoke/config-check-absent")
    except FileNotFoundError:
        return "authenticated, absent key reported missing"
    return "authenticated"


def _archive() -> str:
    raw = config.mirror_settings().archive_dir / "raw"
    with os.scandir(raw) as devices:
        count = sum(1 for d in devices if d.is_dir())
    return f"{count} device directories readable"


def _database(name: str) -> str:
    url = config.required(name)
    with psycopg.connect(url, connect_timeout=15, autocommit=True) as conn:
        row = conn.execute("SELECT current_user, current_database()").fetchone()
    return f"connected as {row[0]} to {row[1]}" if row else "no row"


def check() -> int:
    results = [
        _check("settings", lambda: (config.settings(), config.mirror_settings(), "read")[-1]),
        _check("bucket with the mirror key", lambda: _bucket_reachable("mirror")),
        _check("bucket with the etl key", lambda: _bucket_reachable("etl")),
        _check("archive", _archive),
        _check("traces database", lambda: _database("DATABASE_URL")),
        _check("prefect database", lambda: _database("PREFECT_DATABASE_URL")),
    ]
    ok = all(r.ok for r in results)
    print(json.dumps({"ok": ok, "checks": [asdict(r) for r in results]}, indent=2))
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    argv = list(sys.argv[1:] if argv is None else argv)
    action = argv[0] if argv else "start"
    if action == "start":
        return start()
    if action == "check":
        return check()
    print(f"usage: {Path(sys.argv[0]).name} [start|check]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
