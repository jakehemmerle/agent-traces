"""Load the committed Claude Code fixtures into Postgres and read them back with SQL.

Expected values come from profile.json or from a direct count over the fixture
lines, never from the parser's output.
"""

from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import psycopg
import pytest

from agent_traces.claude_code import PARSER_VERSION, parse
from agent_traces.load import PARSE_STAGE, SharedContent, load_trace, needs_stage
from agent_traces.scrub import SCRUB_STAGE
from agent_traces.trace import SourceFile
from support import (
    ALL_FIXTURE_NAMES,
    own_responses,
    profile,
    read_fixture,
    record_files,
    scrub_fixture,
    sha,
)

TABLES = (
    "raw_files",
    "raw_events",
    "sessions",
    "messages",
    "tool_calls",
    "usage",
    "compactions",
    "traces",
    "annotations",
    "ledger",
    "inventories",
)


def _load(db: psycopg.Connection, name: str, parser_version: str = PARSER_VERSION) -> list[Any]:
    sources = scrub_fixture(name).files
    record_files(db, sources)
    load_trace(db, parse(sources, parser_version))
    db.commit()
    return sources


def _blocks(
    source: SourceFile, line_type: str, *, copies: bool = True
) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield (line_no, block) of each content block on ``line_type`` lines.

    With ``copies=False``, lines that a fork copied, which carry ``forkedFrom``,
    are left out.
    """
    for n, line in enumerate(source.lines, 1):
        content = (line.get("message") or {}).get("content")
        if line["type"] != line_type or not isinstance(content, list):
            continue
        if copies or not line.get("forkedFrom"):
            yield from ((n, block) for block in content)


def _one(db: psycopg.Connection, query: str, params: Any = None) -> Any:
    row = db.execute(query, params).fetchone()
    assert row is not None
    return row[0] if len(row) == 1 else row


def _snapshot(db: psycopg.Connection) -> dict[str, list[str]]:
    return {
        table: sorted(t for (t,) in db.execute(f"SELECT to_jsonb(t)::text FROM {table} AS t"))
        for table in TABLES
    }


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_fixture_loads_with_every_constraint_enforced(db: psycopg.Connection, name: str) -> None:
    sources = _load(db, name)

    assert _one(db, "SELECT count(*) FROM pg_constraint WHERE NOT convalidated") == 0
    assert _one(db, "SELECT count(*) FROM pg_trigger WHERE tgenabled = 'D'") == 0
    assert _one(db, "SELECT count(*) FROM raw_files") == len(sources)
    assert _one(db, "SELECT count(*) FROM raw_events") == sum(len(s.lines) for s in sources)
    assert _one(db, "SELECT count(*) FROM traces") == 1


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_one_tool_call_per_tool_use_id_on_assistant_lines(
    db: psycopg.Connection, name: str
) -> None:
    sources = _load(db, name)
    ids = {
        (s.sha256, b["id"])
        for s in sources
        for _, b in _blocks(s, "assistant", copies=False)
        if b["type"] == "tool_use"
    }

    assert _one(db, "SELECT count(*) FROM tool_calls") == len(ids)
    from_other_lines = """
        SELECT count(*) FROM tool_calls JOIN raw_events USING (source_sha256, line_no)
        WHERE event->>'type' <> 'assistant'
    """
    assert _one(db, from_other_lines) == 0


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_tool_error_count_matches_the_profile(db: psycopg.Connection, name: str) -> None:
    sources = _load(db, name)
    # The profile counts error results on every line. Blob lines repeat results
    # that are not new tool calls, and a fork's copied calls are not this
    # trace's calls, so their errors are left out.
    in_profile = sum(f["error_results"] for f in profile(name)["files"].values())
    in_blobs = sum(
        b.get("is_error") is True for s in sources for _, b in _blocks(s, "api-request-blob")
    )
    copied_calls = {
        b["id"] for s in sources for _, b in _blocks(s, "assistant") if b["type"] == "tool_use"
    } - {
        b["id"]
        for s in sources
        for _, b in _blocks(s, "assistant", copies=False)
        if b["type"] == "tool_use"
    }
    in_copies = sum(
        b.get("is_error") is True and b["tool_use_id"] in copied_calls
        for s in sources
        for _, b in _blocks(s, "user")
        if b["type"] == "tool_result"
    )
    errors = in_profile - in_blobs - in_copies

    assert _one(db, "SELECT count(*) FROM tool_calls WHERE is_error") == errors
    assert _one(db, "SELECT tool_error_count FROM traces") == errors


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_one_usage_row_per_api_response(db: psycopg.Connection, name: str) -> None:
    sources = _load(db, name)
    last_usage = {}
    per_line = 0
    for s in sources:
        for line in s.lines:
            if line["type"] == "assistant" and not line.get("forkedFrom"):
                message = line["message"]
                last_usage[s.sha256, message["id"]] = message["usage"]
                per_line += message["usage"]["output_tokens"]
    per_response = sum(u["output_tokens"] for u in last_usage.values())

    assert _one(db, "SELECT count(*) FROM usage") == len(own_responses(name)) == len(last_usage)
    assert _one(db, "SELECT sum(output_tokens) FROM usage") == per_response
    assert per_response < per_line


@pytest.mark.parametrize(("name", "sessions"), [("subagent", 2), ("compaction", 7), ("fork", 1)])
def test_each_subagent_session_names_its_root_and_agent_call(
    db: psycopg.Connection, name: str, sessions: int
) -> None:
    _load(db, name)
    assert len(profile(name)["files"]) == sessions

    rows = db.execute(
        """
        SELECT child.parent_session_id = t.trace_id, call.name
        FROM sessions AS child
        JOIN traces AS t USING (trace_id)
        LEFT JOIN tool_calls AS call
            ON (call.session_id, call.call_id)
            = (child.parent_session_id, child.parent_tool_call_id)
        WHERE child.session_id <> t.trace_id
        """
    ).fetchall()
    assert rows == [(True, "Agent")] * (sessions - 1)
    assert _one(db, "SELECT count(*) FROM sessions") == sessions
    assert _one(db, "SELECT session_count FROM traces") == sessions


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_message_parents_resolve_and_ordinals_are_contiguous(
    db: psycopg.Connection, name: str
) -> None:
    _load(db, name)

    unresolved = """
        SELECT count(*) FROM messages AS m
        LEFT JOIN messages AS p
            ON (p.source_sha256, p.line_no, p.block_index)
            = (m.source_sha256, m.parent_line_no, m.parent_block_index)
        WHERE m.parent_line_no IS NOT NULL AND p.line_no IS NULL
    """
    assert _one(db, unresolved) == 0
    gaps = """
        SELECT count(*) FROM (
            SELECT session_id FROM messages GROUP BY session_id
            HAVING min(ordinal) <> 0 OR max(ordinal) <> count(*) - 1
        ) AS s
    """
    assert _one(db, gaps) == 0
    roots = "SELECT count(*) FROM messages WHERE parent_line_no IS NULL"
    assert _one(db, roots) == sum(_root_lines(s) for s in read_fixture(name))


MESSAGE_LINES = frozenset({"user", "assistant", "system", "attachment"})


def _root_lines(source: SourceFile) -> int:
    """Count the message lines whose parent is no earlier message line of the file.

    A parent link passes through lines that give no rows, such as progress lines.
    """
    seen: dict[str, Any] = {}
    roots = 0
    for line in source.lines:
        parent = line.get("parentUuid")
        while parent in seen and seen[parent]["type"] not in MESSAGE_LINES:
            parent = seen[parent].get("parentUuid")
        if line["type"] in MESSAGE_LINES:
            roots += parent not in seen
        if isinstance(line.get("uuid"), str):
            seen[line["uuid"]] = line
    return roots


def test_compaction_links_its_boundary_and_summary(db: psycopg.Connection) -> None:
    _load(db, "compaction")

    rows = db.execute(
        """
        SELECT c.trigger, b.kind, be.event->>'subtype', s.kind, se.event->'isCompactSummary'
        FROM compactions AS c
        JOIN messages AS b
            ON (b.source_sha256, b.line_no, b.block_index)
            = (c.source_sha256, c.boundary_line_no, c.boundary_block_index)
        JOIN raw_events AS be ON (be.source_sha256, be.line_no) = (b.source_sha256, b.line_no)
        JOIN messages AS s
            ON (s.source_sha256, s.line_no, s.block_index)
            = (c.source_sha256, c.summary_line_no, c.summary_block_index)
        JOIN raw_events AS se ON (se.source_sha256, se.line_no) = (s.source_sha256, s.line_no)
        """
    ).fetchall()
    assert len(rows) == sum(
        f["compact_boundaries"] for f in profile("compaction")["files"].values()
    )
    assert rows == [("manual", "compact_boundary", "compact_boundary", "compact_summary", True)]


def test_fork_marks_the_copied_messages(db: psycopg.Connection) -> None:
    (source,) = _load(db, "fork")
    copied_lines = [x for x in source.lines if x.get("forkedFrom")]
    copied_blocks = sum(
        len(c) if isinstance(c := (x.get("message") or {}).get("content"), list) else 1
        for x in copied_lines
    )

    assert len(copied_lines) == profile("fork")["files"][source.path]["fork_markers"]
    assert _one(db, "SELECT count(*) FROM messages WHERE is_copied_context") == copied_blocks
    copied = """
        SELECT count(DISTINCT line_no) FROM messages JOIN raw_events USING (source_sha256, line_no)
        WHERE is_copied_context AND event ? 'forkedFrom'
    """
    assert _one(db, copied) == len(copied_lines)
    assert _one(db, "SELECT count(*) FROM sessions WHERE parent_session_id IS NOT NULL") == 0


def _annotate_first_tool_call(db: psycopg.Connection) -> int:
    annotation_id = _one(
        db,
        """
        INSERT INTO annotations (trace_id, source_sha256, line_no, block_index, verdict, reviewer)
        SELECT s.trace_id, c.source_sha256, c.line_no, c.block_index, 'fail', 'reviewer-1'
        FROM tool_calls AS c JOIN sessions AS s USING (session_id)
        ORDER BY c.name = 'Agent' DESC, c.session_id, c.line_no LIMIT 1
        RETURNING annotation_id
        """,
    )
    db.commit()
    return annotation_id


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_a_second_load_changes_nothing(db: psycopg.Connection, name: str) -> None:
    _load(db, name)
    _annotate_first_tool_call(db)
    before = _snapshot(db)

    _load(db, name)

    assert _snapshot(db) == before


def test_a_higher_parser_version_replaces_the_rows(db: psycopg.Connection) -> None:
    _load(db, "compaction")
    annotation_id = _annotate_first_tool_call(db)
    before = _snapshot(db)

    _load(db, "compaction", parser_version="next")

    after = _snapshot(db)
    for table in ("sessions", "messages", "tool_calls", "usage", "compactions"):
        versions = {v for (v,) in db.execute(f"SELECT DISTINCT parser_version FROM {table}")}
        assert versions == {"next"}, table
        assert len(after[table]) == len(before[table]), table
    for table in ("raw_files", "raw_events", "traces", "annotations"):
        assert after[table] == before[table], table
    target = db.execute(
        """
        SELECT a.verdict, c.name, c.parser_version FROM annotations AS a
        JOIN tool_calls AS c USING (source_sha256, line_no, block_index)
        WHERE a.annotation_id = %s
        """,
        [annotation_id],
    ).fetchone()
    assert target == ("fail", "Agent", "next")


def test_ledger_marks_each_file_scrubbed_and_parsed_at_its_versions(
    db: psycopg.Connection,
) -> None:
    sources = scrub_fixture("compaction").files
    scrubbed = scrub_fixture("compaction").stage_version
    captures = [(s.device_id, s.capture_id) for s in sources]
    assert all(needs_stage(db, *c, PARSE_STAGE, PARSER_VERSION) for c in captures)

    _load(db, "compaction")

    assert not any(needs_stage(db, *c, PARSE_STAGE, PARSER_VERSION) for c in captures)
    assert not any(needs_stage(db, *c, SCRUB_STAGE, scrubbed) for c in captures)
    assert all(needs_stage(db, *c, PARSE_STAGE, "next") for c in captures)
    assert all(needs_stage(db, *c, SCRUB_STAGE, scrubbed + "-changed") for c in captures)
    assert all(needs_stage(db, *c, SCRUB_STAGE, PARSER_VERSION) for c in captures)

    _load(db, "compaction", parser_version="next")

    assert not any(needs_stage(db, *c, PARSE_STAGE, "next") for c in captures)
    assert _one(db, "SELECT count(*) FROM ledger") == 3 * len(sources)
    per_stage = "SELECT count(*) FROM ledger WHERE stage = %s AND stage_version = %s"
    assert _one(db, per_stage, [SCRUB_STAGE, scrubbed]) == len(sources)


def test_loader_refuses_unscrubbed_files(db: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="not scrubbed"):
        load_trace(db, parse(read_fixture("fork")))
    db.rollback()

    assert _snapshot(db) == {table: [] for table in TABLES}


def test_loader_refuses_files_that_discovery_did_not_record(db: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        load_trace(db, parse(scrub_fixture("fork").files))
    db.rollback()

    assert _snapshot(db) == {table: [] for table in TABLES}


def _on_device(sources: list[SourceFile], device: str, changed: str | None) -> list[SourceFile]:
    """Return the files as another device holds them, with the bytes of ``changed`` different."""
    out = []
    for f in sources:
        f = replace(f, device_id=device)
        if changed is not None and changed in f.path:
            other = sha(f.sha256 + device)
            f = replace(f, sha256=other, capture_id=sha(f.source_id + other))
        out.append(f)
    return out


def test_a_session_whose_bytes_another_trace_holds_is_left_out(db: psycopg.Connection) -> None:
    sources = _load(db, "subagent")
    other = _on_device(sources, "other-device", changed=".jsonl")
    # Only the main file differs; the subagent file is a copy.
    other = [
        o if "subagents" not in o.path else replace(o, sha256=s.sha256, capture_id=s.capture_id)
        for o, s in zip(other, sources, strict=True)
    ]
    record_files(db, other)

    assert load_trace(db, parse(other)) is True
    db.commit()

    assert _one(db, "SELECT count(*) FROM traces") == 2
    assert _one(db, "SELECT session_count FROM traces WHERE trace_id ~ '^other-device/'") == 1
    (subagent,) = [o for o in other if "subagents" in o.path]
    held = "SELECT session_id FROM capture_sessions WHERE (device_id, capture_id) = (%s, %s)"
    assert _one(db, held, [subagent.device_id, subagent.capture_id]).startswith("test-device/")
    copy = "SELECT stage FROM ledger WHERE (device_id, capture_id) = (%s, %s)"
    assert _one(db, copy, [subagent.device_id, subagent.capture_id]) == "copy"


def test_a_trace_that_needs_another_traces_session_fails(db: psycopg.Connection) -> None:
    sources = _load(db, "subagent")
    other = _on_device(sources, "other-device", changed="subagents")
    record_files(db, other)
    db.commit()
    before = _snapshot(db)

    with pytest.raises(SharedContent):
        load_trace(db, parse(other))
    db.rollback()

    assert _snapshot(db) == before
