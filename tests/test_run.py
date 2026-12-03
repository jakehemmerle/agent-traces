"""The whole flow against an archive in a local directory, read through obstore.

Expected counts come from each fixture's profile.json and its lines, the way
the load tests count them, never from the parser's output.
"""

import json
import logging
import os
import random
import string
import subprocess
import sys
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from agent_traces import claude_code
from agent_traces.run import PEAK_FACTOR, Prepared, Summary, _result, _version_of, run
from support import FIXTURE_NAMES, Archive, fixture_captures, jsonl, own_responses, profile

DEVICES = {name: f"device-{name}" for name in FIXTURE_NAMES}
SESSION = "00000000-0000-4000-8000-000000000001"


def _all(db: psycopg.Connection, query: str, params: Any = None) -> list[tuple]:
    """Run a read query and end its transaction, so ``run`` gets an idle connection."""
    rows = db.execute(query, params).fetchall()
    db.rollback()
    return rows


def _one(db: psycopg.Connection, query: str, params: Any = None) -> Any:
    ((value,),) = _all(db, query, params)
    return value


def _tables(db: psycopg.Connection) -> list[str]:
    return [
        t
        for (t,) in _all(
            db,
            """
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1
            """,
        )
    ]


def _snapshot(
    db: psycopg.Connection, where: str = "true", ignore: tuple[str, ...] = ()
) -> dict[str, list[str]]:
    """Return every row of every table as text, optionally filtered by ``where``.

    ``ignore`` names columns to leave out of every row.
    """
    drop = "".join(f" - '{column}'" for column in ignore)
    return {
        table: sorted(
            t
            for (t,) in _all(
                db, f"SELECT (to_jsonb(t){drop})::text FROM {table} AS t WHERE {where}"
            )
        )
        for table in _tables(db)
    }


def _lines(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(x) for x in data.decode().splitlines()]


def _file_count(names: tuple[str, ...] = FIXTURE_NAMES) -> int:
    return sum(len(profile(n)["files"]) for n in names)


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    """An archive whose first inventory holds the three fixtures, one device each."""
    archive = Archive(tmp_path / "archive")
    for name in FIXTURE_NAMES:
        archive.add_fixture(name, DEVICES[name])
    archive.publish()
    return archive


def test_a_first_run_loads_every_fixture(db: psycopg.Connection, archive: Archive) -> None:
    summary = run(archive.store, db)

    files = _file_count()
    assert summary == Summary(
        inventories_read=1,
        captures_discovered=files,
        traces_processed=3,
        traces_skipped=0,
        failures={},
        harnesses={
            "claude-code": {
                "processed": 3,
                "skipped": 0,
                "failed": 0,
                "duplicate": 0,
                "refused": 0,
            },
            "codex": {"processed": 0, "skipped": 0, "failed": 0, "duplicate": 0, "refused": 0},
        },
    )
    files_by_device = {DEVICES[n]: len(profile(n)["files"]) for n in FIXTURE_NAMES}
    sessions = "SELECT split_part(session_id, '/', 1), count(*) FROM sessions GROUP BY 1"
    assert dict(_all(db, sessions)) == files_by_device
    traces = "SELECT split_part(trace_id, '/', 1), session_count FROM traces"
    assert dict(_all(db, traces)) == files_by_device
    counts = [f for n in FIXTURE_NAMES for f in profile(n)["files"].values()]
    assert _one(db, "SELECT count(*) FROM raw_files") == files
    assert _one(db, "SELECT count(*) FROM raw_events") == sum(f["lines"] for f in counts)
    responses = sum(len(own_responses(n)) for n in FIXTURE_NAMES)
    assert _one(db, "SELECT count(*) FROM usage") == responses
    compactions = sum(f["compact_boundaries"] for f in counts)
    assert _one(db, "SELECT count(*) FROM compactions") == compactions
    assert _one(db, "SELECT count(*) FROM ledger") == 2 * files


def test_a_second_run_reads_nothing_and_changes_no_table(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)
    before = _snapshot(db)

    summary = run(archive.store, db)

    assert summary == Summary(
        inventories_read=0,
        captures_discovered=0,
        traces_processed=0,
        traces_skipped=3,
        failures={},
        harnesses={
            "claude-code": {
                "processed": 0,
                "skipped": 3,
                "failed": 0,
                "duplicate": 0,
                "refused": 0,
            },
            "codex": {"processed": 0, "skipped": 0, "failed": 0, "duplicate": 0, "refused": 0},
        },
    )
    assert _snapshot(db) == before


def _subagent_file() -> tuple[str, bytes]:
    """Return the relative path and bytes of one subagent file of the compaction fixture."""
    c = next(c for c in fixture_captures("compaction") if "/subagents/" in c.path)
    return c.path.removeprefix("projects/"), c.data


# A line type that gives no rows, so a newer capture changes only raw_events
# and the session's capture.
NEW_LINE = {"type": "last-prompt", "lastPrompt": "str-new", "sessionId": SESSION}

# The tables whose rows name their device, through a session id or a device id.
DEVICE_TABLES = (
    "raw_files",
    "ledger",
    "sessions",
    "messages",
    "tool_calls",
    "compactions",
    "traces",
)


def _outside(db: psycopg.Connection, device: str) -> dict[str, list[str]]:
    """Return every row of ``DEVICE_TABLES`` that does not name ``device``."""
    rows = _snapshot(db, f"to_jsonb(t)::text NOT LIKE '%\"{device}%'")
    return {table: rows[table] for table in DEVICE_TABLES}


def test_a_newer_capture_of_a_subagent_file_reruns_only_its_trace(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)
    device = DEVICES["compaction"]
    untouched = _outside(db, device)
    path, data = _subagent_file()
    newer = archive.add(device, path, data + jsonl([NEW_LINE]))
    archive.publish()

    summary = run(archive.store, db)

    assert summary == Summary(
        inventories_read=1,
        captures_discovered=1,
        traces_processed=1,
        traces_skipped=2,
        failures={},
        harnesses={
            "claude-code": {
                "processed": 1,
                "skipped": 2,
                "failed": 0,
                "duplicate": 0,
                "refused": 0,
            },
            "codex": {"processed": 0, "skipped": 0, "failed": 0, "duplicate": 0, "refused": 0},
        },
    )
    # Every member of the trace is loaded from its newest capture.
    newest = _all(
        db,
        """
        SELECT DISTINCT ON (source_id) device_id || '/' || source_id, sha256 FROM raw_files
        WHERE device_id = %s ORDER BY source_id, captured_at DESC
        """,
        [device],
    )
    loaded = _all(
        db, "SELECT session_id, source_sha256 FROM sessions WHERE trace_id LIKE %s", [f"{device}/%"]
    )
    assert sorted(loaded) == sorted(newest)
    assert (f"{device}/{newer.source_id}", newer.sha256) in loaded
    assert _one(db, "SELECT session_count FROM traces WHERE trace_id LIKE %s", [f"{device}/%"]) == 7
    assert _one(db, "SELECT count(*) FROM raw_events WHERE source_sha256 = %s", [newer.sha256]) == (
        len(_lines(data)) + 1
    )
    ledger = "SELECT stage FROM ledger WHERE capture_id = %s ORDER BY 1"
    assert _all(db, ledger, [newer.capture_id]) == [("parse",), ("scrub",)]
    # The other traces keep every row they had, and gain none.
    assert _outside(db, device) == untouched


def test_a_late_capture_with_an_older_capture_time_is_not_parsed(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)
    before = _snapshot(db)
    path, data = _subagent_file()
    older = archive.add(
        DEVICES["compaction"],
        path,
        data + jsonl([NEW_LINE]),
        ended=archive.clock - timedelta(days=1),
    )
    archive.publish()

    summary = run(archive.store, db)

    assert (summary.captures_discovered, summary.traces_processed) == (1, 0)
    after = _snapshot(db)
    assert _one(db, "SELECT count(*) FROM raw_files WHERE capture_id = %s", [older.capture_id]) == 1
    for table in ("sessions", "messages", "raw_events", "ledger", "traces"):
        assert after[table] == before[table], table


def test_the_later_inventory_wins_when_capture_times_are_equal(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)
    device = DEVICES["compaction"]
    path, data = _subagent_file()
    (ended,) = _all(
        db,
        """
        SELECT captured_at FROM raw_files
        WHERE device_id = %s AND convert_from(relative_path, 'UTF8') = %s
        """,
        [device, path],
    )[0]
    same_time = archive.add(device, path, data + jsonl([NEW_LINE]), ended=ended)
    archive.publish()

    assert run(archive.store, db).traces_processed == 1

    session = f"{device}/{same_time.source_id}"
    sha = "SELECT source_sha256 FROM sessions WHERE session_id = %s"
    assert _one(db, sha, [session]) == same_time.sha256


def test_other_sources_are_recorded_but_never_fetched(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    for name in FIXTURE_NAMES:
        archive.add_fixture(name, DEVICES[name])
    session_path = f"project-1/{SESSION}.jsonl"
    # Each payload below is left out of the store, so a fetch would fail a trace.
    others = [
        # Other harnesses, one with a path in the shape of a session file.
        ("device-other", "statev2.sqlite", "t3", "t3-state"),
        ("device-other", session_path, "codex", "codex-sessions"),
        # Another Claude Code root, with a path in the shape of a session file.
        ("device-other", session_path, "claude", "claude-sessions"),
        # Files under the projects root that are not session files, next to a
        # fixture's own session.
        (DEVICES["fork"], f"project-1/{SESSION}/subagents/agent-2.meta.json", "claude", None),
        (DEVICES["fork"], f"project-1/{SESSION}/tool-results/out.txt", "claude", None),
        (DEVICES["fork"], f"{SESSION}.jsonl", "claude", None),
    ]
    entries = [
        archive.add(
            device,
            path,
            b"{}\n",
            harness=harness,
            root_id=root_id or "claude-projects",
            payload=False,
        )
        for device, path, harness, root_id in others
    ]
    archive.publish()

    summary = run(archive.store, db)

    assert summary.failures == {}
    assert summary.traces_processed == 3
    assert summary.captures_discovered == _file_count() + len(others)
    recorded = "SELECT count(*) FROM raw_files WHERE capture_id = ANY(%s)"
    assert _one(db, recorded, [[e.capture_id for e in entries]]) == len(others)
    assert _one(db, "SELECT count(*) FROM sessions") == _file_count()


def test_an_empty_session_file_is_never_fetched_and_never_fails(
    db: psycopg.Connection, archive: Archive
) -> None:
    empty = "00000000-0000-4000-8000-00000000e000"
    # The payload is left out of the store, so a fetch would fail the trace.
    archive.add("device-empty", f"project-1/{empty}.jsonl", b"", payload=False)
    archive.publish()

    summary = run(archive.store, db)

    assert summary.failures == {}
    assert (summary.traces_processed, summary.traces_skipped) == (3, 0)
    assert _one(db, "SELECT count(*) FROM sessions WHERE session_id LIKE 'device-empty/%'") == 0


def test_a_missing_sequence_stops_the_run_until_it_exists(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    for name in ("compaction", "fork"):
        archive.add_fixture(name, DEVICES[name])
    archive.publish(1)
    archive.add_fixture("subagent", DEVICES["subagent"])
    archive.publish(3)

    first = run(archive.store, db)

    assert (first.inventories_read, first.traces_processed) == (1, 2)
    assert _one(db, "SELECT count(*) FROM traces") == 2

    archive.publish(2)
    second = run(archive.store, db)

    assert (second.inventories_read, second.traces_processed, second.traces_skipped) == (2, 1, 2)
    assert _one(db, "SELECT count(*) FROM traces") == 3


def test_a_higher_parser_version_reruns_every_trace(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)

    summary = run(archive.store, db, parser_version="next")

    assert (summary.traces_processed, summary.traces_skipped) == (3, 0)
    assert _all(db, "SELECT DISTINCT parser_version FROM sessions") == [("next",)]
    parsed = "SELECT count(*) FROM ledger WHERE stage = 'parse' AND stage_version = %s"
    assert _one(db, parsed, ["next"]) == _file_count()


def _add_broken_trace(archive: Archive) -> str:
    """Commit a trace whose main file has a line type the parser does not know."""
    (main,) = fixture_captures("fork")
    device = "device-broken"
    archive.add(device, main.path.removeprefix("projects/"), main.data + jsonl([{"type": "bogus"}]))
    return device


def test_a_trace_that_fails_is_counted_and_tried_again(
    db: psycopg.Connection, archive: Archive
) -> None:
    device = _add_broken_trace(archive)
    archive.publish()

    first = run(archive.store, db)

    assert first.failures == {"UnknownLineType": 1}
    assert first.traces_processed == 3
    assert _one(db, "SELECT count(*) FROM traces") == 3
    assert _one(db, "SELECT count(*) FROM ledger WHERE device_id = %s", [device]) == 0
    assert _one(db, "SELECT count(*) FROM raw_files WHERE device_id = %s", [device]) == 1

    second = run(archive.store, db)

    assert second.failures == {"UnknownLineType": 1}
    assert (second.traces_processed, second.traces_skipped) == (0, 3)


def _github_token() -> str:
    rng = random.Random(20261202)
    return (
        "ghp" + "_" + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(36))
    )


def test_a_planted_secret_reaches_no_table_summary_or_log(
    db: psycopg.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = _github_token()
    archive = Archive(tmp_path / "archive")
    for c in fixture_captures("subagent"):
        lines = _lines(c.data)
        for line in lines:
            content = (line.get("message") or {}).get("content")
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
                    block["content"] += f"\ntoken={secret}"
        archive.add(DEVICES["subagent"], c.path.removeprefix("projects/"), jsonl(lines))
    archive.publish()
    caplog.set_level(logging.DEBUG)

    summary = run(archive.store, db)

    assert summary.traces_processed == 1
    dump = json.dumps(_snapshot(db))
    assert "[REDACTED:github-pat]" in dump
    assert secret not in dump
    assert secret not in repr(summary)
    assert secret not in caplog.text


def _command(archive: Archive, db: psycopg.Connection) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "agent_traces.run"],
        env={**os.environ, "OBJECT_STORE_URL": str(archive.root), "DATABASE_URL": db.info.dsn},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_command_exits_nonzero_only_when_a_trace_fails(
    db: psycopg.Connection, archive: Archive
) -> None:
    clean = _command(archive, db)

    assert clean.returncode == 0, clean.stderr
    assert json.loads(clean.stdout) == {
        "inventories_read": 1,
        "captures_discovered": _file_count(),
        "traces_processed": 3,
        "traces_skipped": 0,
        "failures": {},
        "harnesses": {
            "claude-code": {
                "processed": 3,
                "skipped": 0,
                "failed": 0,
                "duplicate": 0,
                "refused": 0,
            },
            "codex": {"processed": 0, "skipped": 0, "failed": 0, "duplicate": 0, "refused": 0},
        },
        "format_errors": {},
    }

    _add_broken_trace(archive)
    archive.publish()
    failed = _command(archive, db)

    assert failed.returncode == 1
    assert json.loads(failed.stdout)["failures"] == {"UnknownLineType": 1}


def test_results_do_not_depend_on_the_number_of_workers(
    db: psycopg.Connection, other_db: psycopg.Connection, archive: Archive
) -> None:
    _add_broken_trace(archive)
    archive.publish()

    inline = run(archive.store, db, workers=0)
    pooled = run(archive.store, other_db, workers=3)

    assert inline == pooled
    assert inline.failures == {"UnknownLineType": 1}
    assert inline.harnesses["claude-code"] == {
        "processed": 3,
        "skipped": 0,
        "failed": 1,
        "duplicate": 0,
        "refused": 0,
    }
    # Only the times at which each database wrote its rows may differ.
    written = ("created_at", "completed_at", "read_at")
    assert _snapshot(db, ignore=written) == _snapshot(other_db, ignore=written)


def test_a_trace_above_the_memory_ceiling_is_refused_once_and_recorded(
    db: psycopg.Connection, archive: Archive, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    summary = run(archive.store, db, memory_ceiling=1)

    assert summary.failures == {}
    assert summary.harnesses["claude-code"] == {
        "processed": 0,
        "skipped": 0,
        "failed": 0,
        "duplicate": 0,
        "refused": 3,
    }
    assert summary.format_errors == {}
    assert _one(db, "SELECT count(*) FROM ledger WHERE stage <> 'too_large'") == 0
    assert _one(db, "SELECT count(*) FROM ledger WHERE stage = 'too_large'") == _file_count()
    assert _one(db, "SELECT count(*) FROM traces") == 0

    again = run(archive.store, db, memory_ceiling=1)

    assert again.harnesses["claude-code"]["skipped"] == 3
    assert run(archive.store, db, memory_ceiling=1 << 40).traces_processed == 3


def test_traces_that_fit_the_budget_only_one_at_a_time_all_load(
    db: psycopg.Connection, archive: Archive
) -> None:
    largest = max(sum(len(c.data) for c in fixture_captures(name)) for name in FIXTURE_NAMES)

    summary = run(archive.store, db, workers=3, memory_budget=PEAK_FACTOR * largest)

    assert (summary.traces_processed, summary.failures) == (3, {})


def test_a_format_error_is_counted_with_its_harness_version(
    db: psycopg.Connection, archive: Archive
) -> None:
    _add_broken_trace(archive)
    archive.publish()
    (main,) = fixture_captures("fork")
    version = next(line["version"] for line in _lines(main.data) if "version" in line)

    summary = run(archive.store, db)

    assert summary.format_errors == {f"claude-code UnknownLineType {version}": 1}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2.1.37", "2.1.37"),
        ("0.171.0-alpha.2", "0.171.0-alpha.2"),
        (None, "none"),
        (2.1, "unrecognized"),
        ("not a version", "unrecognized"),
        ("2.1.37 " + "x" * 100, "unrecognized"),
    ],
)
def test_only_a_version_shaped_value_reaches_the_summary(value: object, expected: str) -> None:
    error = claude_code.UnsupportedHarnessVersion("path", 1, "user", value)

    assert _version_of(error) == expected
    assert _version_of(ValueError("no version")) is None


class _DyingPool:
    """A pool whose calls end with the given outcomes, in turn."""

    def __init__(self, *outcomes: object) -> None:
        self.outcomes = list(outcomes)

    def submit(self, *args: object) -> Future:
        future: Future = Future()
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            future.set_exception(outcome)
        else:
            future.set_result(outcome)
        return future


def test_a_trace_whose_worker_died_is_tried_once_more_on_its_own() -> None:
    done = Prepared(error="UnknownLineType")
    pool = _DyingPool(BrokenProcessPool(), done)

    assert _result(pool, pool.submit(), ("claude-code", "1", None)) is done  # type: ignore[arg-type]

    pool = _DyingPool(BrokenProcessPool(), BrokenProcessPool())
    again = _result(pool, pool.submit(), ("claude-code", "1", None))  # type: ignore[arg-type]
    assert again == Prepared(error="BrokenProcessPool")


def test_a_claude_code_trace_copied_to_another_device_is_a_duplicate(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    files = archive.add_fixture("subagent", "mbp")
    archive.add_fixture("subagent", "mbp25")
    archive.publish()

    summary = run(archive.store, db)

    assert summary.failures == {}
    assert summary.harnesses["claude-code"] == {
        "processed": 1,
        "skipped": 0,
        "failed": 0,
        "duplicate": 1,
        "refused": 0,
    }
    assert _one(db, "SELECT count(*) FROM traces") == 1
    copies = "SELECT count(*) FROM ledger WHERE device_id = 'mbp25' AND stage = 'copy'"
    assert _one(db, copies) == len(files)
    held = """
        SELECT count(*) FROM capture_sessions JOIN sessions USING (session_id)
        WHERE capture_sessions.device_id = 'mbp25' AND sessions.session_id ~ '^mbp/'
    """
    assert _one(db, held) == len(files)
    again = run(archive.store, db)
    assert (again.traces_processed, again.traces_skipped, again.failures) == (0, 2, {})
