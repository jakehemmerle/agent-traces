"""The container entrypoint: process supervision, the Prefect URL, and the configuration check."""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_traces import app
from agent_traces.app import Child

# A stand-in for the Prefect server: answers 200 on every path until terminated.
SERVER = """
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b"true")
    def log_message(self, *a):
        pass
http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _children(served_code: str = "import time; time.sleep(60)") -> tuple[Child, str, Child]:
    port = _free_port()
    server = Child("server", [sys.executable, "-c", SERVER, str(port)], {})
    served = Child("served", [sys.executable, "-c", served_code], {})
    return server, f"http://127.0.0.1:{port}/api/health", served


class Watch:
    """Run ``supervise`` in a thread and keep its started processes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.processes: list[subprocess.Popen] = []
        popen = subprocess.Popen

        def recording(*args, **kwargs):
            process = popen(*args, **kwargs)
            self.processes.append(process)
            return process

        monkeypatch.setattr(app.subprocess, "Popen", recording)


def test_a_stop_request_stops_both_processes_and_exits_with_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch = Watch(monkeypatch)
    stop = threading.Event()
    server, health, served = _children()

    def request_stop_once_both_run() -> None:
        while len(watch.processes) < 2:
            time.sleep(0.05)
        stop.set()

    threading.Thread(target=request_stop_once_both_run, daemon=True).start()
    code = app.supervise(server, health, served, stop=stop, stop_timeout=10)

    assert code == 0
    assert len(watch.processes) == 2
    assert all(p.poll() is not None for p in watch.processes)


def test_a_process_that_ends_by_itself_stops_the_other_and_exits_with_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch = Watch(monkeypatch)
    server, health, served = _children("raise SystemExit(3)")

    code = app.supervise(server, health, served, stop_timeout=10)

    assert code == 1
    assert [p.poll() is not None for p in watch.processes] == [True, True]


def test_a_server_that_never_answers_exits_with_2_and_starts_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch = Watch(monkeypatch)
    server = Child("server", [sys.executable, "-c", "raise SystemExit(1)"], {})
    served = Child("served", [sys.executable, "-c", "pass"], {})

    code = app.supervise(server, f"http://127.0.0.1:{_free_port()}/", served, health_timeout=10)

    assert code == 2
    assert len(watch.processes) == 1


def test_sigterm_and_sigint_request_a_stop() -> None:
    code = (
        "import sys, threading\n"
        "from agent_traces import app\n"
        "stop = threading.Event()\n"
        "app.install_stop_handlers(stop)\n"
        "print('ready', flush=True)\n"
        "sys.exit(0 if stop.wait(30) else 1)\n"
    )
    for signum in (signal.SIGTERM, signal.SIGINT):
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        assert process.stdout is not None and process.stdout.readline() == "ready\n"
        process.send_signal(signum)
        assert process.wait(30) == 0


def test_start_without_settings_exits_with_2_and_names_only_the_setting(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "agent_traces.app", "start"],
        env={"PATH": "/usr/bin:/bin", "DATABASE_URL_FILE": str(tmp_path / "secret-path")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 2
    assert "ConfigError" in result.stderr
    assert "secret-path" not in result.stderr + result.stdout


def test_the_prefect_url_uses_asyncpg_and_keeps_the_credentials() -> None:
    url = app.prefect_database_url("postgresql://prefect:pw@10.77.0.10:5432/prefect")

    assert url == "postgresql+asyncpg://prefect:pw@10.77.0.10:5432/prefect"


def test_only_the_server_gets_the_prefect_database_url(tmp_path: Path) -> None:
    secret = tmp_path / "prefect-url"
    secret.write_text("postgresql://prefect:pw@h/prefect\n")

    server, health, served = app._children({"PREFECT_DATABASE_URL_FILE": str(secret)})

    assert server.env["PREFECT_SERVER_DATABASE_CONNECTION_URL"].startswith("postgresql+asyncpg")
    assert "pw" not in json.dumps(dict(served.env))
    assert served.env["PREFECT_API_URL"] == "http://127.0.0.1:4200/api"
    assert health == "http://127.0.0.1:4200/api/health"


def test_check_reports_each_part_of_a_local_configuration(
    tmp_path: Path, empty_database_url: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    (tmp_path / "archive" / "raw" / "device").mkdir(parents=True)
    (tmp_path / "bucket").mkdir()
    url_file = tmp_path / "database-url"
    url_file.write_text(empty_database_url)
    for name, value in {
        "OBJECT_STORE_URL": str(tmp_path / "bucket"),
        "ARCHIVE_DIR": str(tmp_path / "archive"),
        "DATABASE_URL_FILE": str(url_file),
        "PREFECT_DATABASE_URL_FILE": str(url_file),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    code = app.check()

    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    assert [c["name"] for c in report["checks"]] == [
        "settings",
        "bucket with the mirror key",
        "bucket with the etl key",
        "archive",
        "traces database",
        "prefect database",
    ]
    assert report["checks"][3]["detail"] == "1 device directories readable"
    assert empty_database_url not in json.dumps(report)
