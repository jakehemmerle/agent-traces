"""The whole flow with Codex sessions next to Claude Code sessions, in a local archive.

Expected counts come from the fixtures' files and profiles, never from the parser.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from agent_traces import codex
from agent_traces.run import Summary, run
from codex_support import (
    CODEX_FIXTURE_NAMES,
    add_codex_fixture,
    codex_files,
    compress,
)
from support import FIXTURE_NAMES, Archive, jsonl

CODEX_DEVICES = {name: f"codex-{name}" for name in CODEX_FIXTURE_NAMES}
CLAUDE_DEVICE = "claude-device"


def _all(db: psycopg.Connection, query: str, params: Any = None) -> list[tuple]:
    rows = db.execute(query, params).fetchall()
    db.rollback()
    return rows


def _one(db: psycopg.Connection, query: str, params: Any = None) -> Any:
    ((value,),) = _all(db, query, params)
    return value


def _threads(name: str) -> set[str]:
    return {codex.thread_of(codex.segment_key(path)) for _, path, _ in codex_files(name)}


@pytest.fixture
def archive(tmp_path: Path) -> Archive:
    """An archive with every Codex fixture on its own device, and one Claude Code fixture."""
    archive = Archive(tmp_path / "archive")
    for name in CODEX_FIXTURE_NAMES:
        add_codex_fixture(archive, name, CODEX_DEVICES[name])
    archive.add_fixture(FIXTURE_NAMES[0], CLAUDE_DEVICE)
    archive.publish()
    return archive


def test_a_run_loads_codex_traces_next_to_claude_code_traces(
    db: psycopg.Connection, archive: Archive
) -> None:
    summary = run(archive.store, db)

    files = sum(len(codex_files(n)) for n in CODEX_FIXTURE_NAMES)
    assert summary.failures == {}
    assert summary.traces_processed == len(CODEX_FIXTURE_NAMES) + 1
    harnesses = dict(_all(db, "SELECT harness, count(*) FROM sessions GROUP BY 1"))
    assert harnesses["codex"] == files
    assert "claude-code" in harnesses
    threads = "SELECT count(*) FROM codex_threads"
    assert _one(db, threads) == sum(len(_threads(n)) for n in CODEX_FIXTURE_NAMES)
    per_device = dict(_all(db, "SELECT split_part(trace_id, '/', 1), session_count FROM traces"))
    for name in CODEX_FIXTURE_NAMES:
        assert per_device[CODEX_DEVICES[name]] == len(codex_files(name))
    codex_ledger = """
        SELECT count(*) FROM ledger JOIN raw_files USING (device_id, capture_id)
        WHERE raw_files.harness = 'codex' AND stage = 'parse' AND stage_version = %s
    """
    assert _one(db, codex_ledger, [codex.PARSER_VERSION]) == files


def test_a_second_run_reads_nothing(db: psycopg.Connection, archive: Archive) -> None:
    run(archive.store, db)

    summary = run(archive.store, db)

    assert summary == Summary(
        inventories_read=0,
        captures_discovered=0,
        traces_processed=0,
        traces_skipped=len(CODEX_FIXTURE_NAMES) + 1,
        failures={},
        harnesses={
            "claude-code": {"processed": 0, "skipped": 1, "failed": 0},
            "codex": {"processed": 0, "skipped": len(CODEX_FIXTURE_NAMES), "failed": 0},
        },
    )


def test_a_new_codex_parser_version_reruns_only_codex_traces(
    db: psycopg.Connection, archive: Archive
) -> None:
    run(archive.store, db)

    summary = run(archive.store, db, parser_versions={"codex": "2"})

    assert (summary.traces_processed, summary.traces_skipped) == (len(CODEX_FIXTURE_NAMES), 1)
    versions = "SELECT harness, array_agg(DISTINCT parser_version) FROM sessions GROUP BY 1"
    assert dict(_all(db, versions)) == {"codex": ["2"], "claude-code": ["1"]}


def test_a_compressed_renamed_and_moved_file_is_one_session_from_its_newest_capture(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    device = "codex-device"
    ((root_id, path, data),) = codex_files("tools")
    archive.add(device, path, data, harness="codex", root_id=root_id)
    archive.publish()
    assert run(archive.store, db).traces_processed == 1
    (session,) = _all(db, "SELECT session_id FROM sessions")

    # Codex compresses the file and renames it, then archives the thread.
    newer = jsonl([*map(json.loads, data.decode().splitlines()), _TURN_ABORTED])
    archive.add(device, path + ".zst", compress(data), harness="codex", root_id=root_id)
    moved = archive.add(
        device,
        path.rsplit("/", 1)[-1] + ".zst",
        compress(newer),
        harness="codex",
        root_id=codex.ARCHIVED_ROOT,
    )
    archive.publish()

    summary = run(archive.store, db)

    assert (summary.traces_processed, summary.failures) == (1, {})
    assert _all(db, "SELECT session_id, source_sha256 FROM sessions") == [
        (session[0], moved.sha256)
    ]
    assert _one(db, "SELECT count(*) FROM traces") == 1
    assert _one(db, "SELECT count(*) FROM codex_threads") == 1


_TURN_ABORTED = {
    "timestamp": "2026-01-01T09:00:00.000Z",
    "ordinal": 999,
    "type": "event_msg",
    "payload": {"type": "turn_aborted", "reason": "interrupted"},
}


def test_an_older_capture_of_a_renamed_file_is_not_used(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    device = "codex-device"
    ((root_id, path, data),) = codex_files("tools")
    newest = archive.add(device, path, data, harness="codex", root_id=root_id)
    archive.add(
        device,
        path + ".zst",
        compress(jsonl([*map(json.loads, data.decode().splitlines()), _TURN_ABORTED])),
        harness="codex",
        root_id=root_id,
        ended=archive.clock - timedelta(days=1),
    )
    archive.publish()

    assert run(archive.store, db).traces_processed == 1
    assert _one(db, "SELECT source_sha256 FROM sessions") == newest.sha256


def test_other_codex_payloads_are_recorded_but_never_fetched(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    add_codex_fixture(archive, "plain", "codex-device")
    rollout = "rollout-2026-01-01T00-00-00-00000000-0000-4000-8000-000000000077.jsonl"
    others = [
        ("state_5.sqlite", "codex-state_5"),
        ("sqlite/state_5.sqlite", "codex-sqlite-state_5"),
        ("history.jsonl", "codex-history"),
        ("session_index.jsonl", "codex-session_index"),
        (rollout, "codex-sessions"),
        (f"2026/01/01/{rollout}", "codex-archived_sessions"),
        (f"2026/01/01/{rollout}", "codex-artifacts"),
        (f"2026/01/01/{rollout}.json", "codex-sessions"),
        (f"2026/01/01/{rollout}", "codex-sessions-other"),
    ]
    entries = [
        archive.add("codex-device", path, b"{}\n", harness="codex", root_id=root, payload=False)
        for path, root in others
    ]
    # A session path under another harness's name is not a Codex file either.
    entries.append(
        archive.add(
            "codex-device",
            f"2026/01/01/{rollout}",
            b"{}\n",
            root_id="codex-sessions",
            payload=False,
        )
    )
    archive.publish()

    summary = run(archive.store, db)

    assert (summary.failures, summary.traces_processed) == ({}, 1)
    recorded = "SELECT count(*) FROM raw_files WHERE capture_id = ANY(%s)"
    assert _one(db, recorded, [[e.capture_id for e in entries]]) == len(entries)


def test_a_subagent_that_arrives_before_its_parent_joins_the_parent_trace(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    device = "codex-device"
    files = codex_files("subagent")
    is_child = [b'"subagent"' in data.split(b"\n", 1)[0] for _, _, data in files]
    ((child_root, child_path, child_data),) = [f for f, c in zip(files, is_child, strict=True) if c]
    ((root_id, path, data),) = [f for f, c in zip(files, is_child, strict=True) if not c]
    archive.add(device, child_path, child_data, harness="codex", root_id=child_root)
    archive.publish()

    first = run(archive.store, db)

    assert (first.traces_processed, first.failures) == (1, {})
    assert _one(db, "SELECT parent_session_id IS NULL FROM sessions") is True

    archive.add(device, path, data, harness="codex", root_id=root_id)
    archive.publish()
    second = run(archive.store, db)

    assert (second.traces_processed, second.failures) == (1, {})
    assert _one(db, "SELECT count(*) FROM traces") == 1
    assert _one(db, "SELECT session_count FROM traces") == 2
    linked = """
        SELECT count(*) FROM sessions AS child
        JOIN tool_calls AS call
            ON call.session_id = child.parent_session_id
            AND call.call_id = child.parent_tool_call_id
        WHERE call.name = 'spawn_agent'
    """
    assert _one(db, linked) == 1


def test_a_thread_whose_first_line_cannot_be_read_fails_and_waits(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path / "archive")
    # The fixtures share fake thread ids, so the healthy one gets its own device.
    add_codex_fixture(archive, "plain", "other-device")
    ((root_id, path, data),) = codex_files("tools")
    lines = data.decode().splitlines()
    broken = "\n".join([lines[1], lines[0], *lines[2:]]) + "\n"
    archive.add("codex-device", path, broken.encode(), harness="codex", root_id=root_id)
    archive.publish()

    summary = run(archive.store, db)

    assert summary.failures == {"MalformedTrace": 1}
    assert summary.traces_processed == 1
    assert _one(db, "SELECT count(*) FROM codex_threads") == 1

    again = run(archive.store, db)

    assert again.failures == {"MalformedTrace": 1}
    assert (again.traces_processed, again.traces_skipped) == (0, 1)


def test_a_compressed_trace_loads_like_a_plain_one(db: psycopg.Connection, tmp_path: Path) -> None:
    archive = Archive(tmp_path / "archive")
    add_codex_fixture(archive, "subagent", "plain-device")
    add_codex_fixture(archive, "subagent", "packed-device", compressed=True)
    archive.publish()

    assert run(archive.store, db).failures == {}

    counts = """
        SELECT split_part(t.trace_id, '/', 1), t.message_count, t.tool_call_count,
            t.session_count, (SELECT count(*) FROM usage)
        FROM traces AS t ORDER BY 1
    """
    packed, plain = _all(db, counts)
    assert packed[1:] == plain[1:]
