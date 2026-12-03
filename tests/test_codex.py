"""The Codex parser on the committed fixtures, without a database.

Expected rows come from the fixtures' lines, never from the parser's output.
"""

import re
from dataclasses import replace
from typing import Any

import pytest

from agent_traces import codex
from agent_traces.codex import (
    MalformedTrace,
    UnknownBlockType,
    UnknownItemType,
    UnknownLineType,
    UnsupportedHarnessVersion,
    parse,
    read_header,
    segment_key,
)
from agent_traces.rows import Kind, Role
from agent_traces.trace import SourceFile
from codex_support import CODEX_FIXTURE_NAMES, codex_files, compress, read_codex_fixture
from support import jsonl

CALLS = ("function_call", "custom_tool_call", "web_search_call", "tool_search_call")
OUTPUTS = ("function_call_output", "custom_tool_call_output", "tool_search_output")


def _with_line(source: SourceFile, line_no: int, line: dict[str, Any]) -> SourceFile:
    """Return ``source`` with line ``line_no`` (1-based) replaced, or appended past the end."""
    lines = list(source.lines)
    lines[line_no - 1 : line_no] = [line]
    return replace(source, lines=tuple(lines))


def _first(source: SourceFile, line_type: str, payload_type: str | None = None):
    return next(
        (n, dict(x))
        for n, x in enumerate(source.lines, 1)
        if x["type"] == line_type
        and (payload_type is None or x["payload"].get("type") == payload_type)
    )


def _version(source: SourceFile) -> str:
    return source.lines[0]["payload"]["cli_version"]


def _copied(source: SourceFile) -> set[int]:
    """Return the line numbers that a forked subagent copied from its parent."""
    meta = source.lines[0]["payload"]
    start = meta.get("subagent_history_start_ordinal")
    if not (meta.get("forked_from_id") and source.lines[1]["type"] == "session_meta"):
        return set()
    return {n for n, x in enumerate(source.lines, 1) if x["ordinal"] < start}


def test_unknown_line_type_names_the_type_and_the_version() -> None:
    (main,) = read_codex_fixture("tools")
    broken = _with_line(main, len(main.lines) + 1, {"type": "made-up", "payload": {}})

    with pytest.raises(UnknownLineType) as raised:
        parse([broken])

    assert (raised.value.line_type, raised.value.harness_version) == ("made-up", _version(main))
    assert "'made-up'" in str(raised.value)


@pytest.mark.parametrize(
    ("line_type", "payload"),
    [
        ("response_item", {"type": "made-up"}),
        ("event_msg", {"type": "made-up"}),
        ("event_msg", {"type": "item_completed", "item": {"type": "MadeUp"}}),
        ("realtime_item", {"type": "made-up"}),
        ("response_item", {"type": "message", "role": "made-up", "content": []}),
    ],
)
def test_unknown_item_type_raises(line_type: str, payload: dict[str, Any]) -> None:
    (main,) = read_codex_fixture("tools")
    line = {
        "type": line_type,
        "timestamp": "2026-01-01T00:00:00Z",
        "ordinal": 0,
        "payload": payload,
    }

    with pytest.raises(UnknownItemType, match=r"made-up|MadeUp"):
        parse([_with_line(main, len(main.lines) + 1, line)])


def test_unknown_content_block_type_raises() -> None:
    (main,) = read_codex_fixture("tools")
    line_no, line = _first(main, "response_item", "message")
    line["payload"] = {**line["payload"], "content": [{"type": "made-up"}]}

    with pytest.raises(UnknownBlockType, match="'made-up'"):
        parse([_with_line(main, line_no, line)])


@pytest.mark.parametrize("version", ["0.76.0", "1.0.0", "garbage"])
def test_unsupported_harness_version_names_the_version(version: str) -> None:
    (main,) = read_codex_fixture("tools")
    meta = dict(main.lines[0])
    meta["payload"] = {**meta["payload"], "cli_version": version}

    with pytest.raises(UnsupportedHarnessVersion) as raised:
        parse([_with_line(main, 1, meta)])

    assert raised.value.harness_version == version


@pytest.mark.parametrize("version", ["0.172.0", "0.200.1-alpha.3"])
def test_a_later_minor_version_parses_with_the_same_tables(version: str) -> None:
    (main,) = read_codex_fixture("tools")
    meta = dict(main.lines[0])
    meta["payload"] = {**meta["payload"], "cli_version": version}

    parsed = parse([_with_line(main, 1, meta)])

    assert [s.harness_version for s in parsed.sessions] == [version]


def test_a_file_whose_thread_id_differs_from_its_name_raises() -> None:
    (main,) = read_codex_fixture("tools")
    meta = dict(main.lines[0])
    meta["payload"] = {**meta["payload"], "id": "00000000-0000-4000-8000-999999999999"}

    with pytest.raises(MalformedTrace, match="file name"):
        parse([_with_line(main, 1, meta)])


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_message_rows_come_from_the_history_one_per_block(name: str) -> None:
    sources = read_codex_fixture(name)
    expected = set()
    for source in sources:
        for n, line in enumerate(source.lines, 1):
            p = line["payload"]
            kind = (line["type"], p.get("type"))
            if kind in {("response_item", "message"), ("response_item", "agent_message")}:
                blocks = len(p["content"]) or 1
            elif kind == ("compacted", None):
                blocks = 2 if p.get("message") else 1
            elif line["type"] == "response_item" or kind in {
                ("event_msg", "turn_aborted"),
                ("realtime_item", "transcript_segment"),
            }:
                blocks = 1
            else:
                continue
            expected |= {(source.sha256, n, i) for i in range(blocks)}

    rows = parse(sources).messages

    assert {(m.source_sha256, m.line_no, m.block_index) for m in rows} == expected
    assert len(rows) == len(expected)


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_each_call_gives_one_tool_call_with_its_output(name: str) -> None:
    sources = read_codex_fixture(name)
    calls, outputs = {}, {}
    for source in sources:
        for n, line in enumerate(source.lines, 1):
            p = line["payload"]
            if line["type"] == "response_item" and p["type"] in CALLS:
                calls[(source.sha256, n)] = p.get("call_id")
            if line["type"] == "response_item" and p["type"] in OUTPUTS:
                outputs[p.get("call_id")] = p

    rows = parse(sources).tool_calls

    assert {(c.source_sha256, c.line_no): c.call_id for c in rows} == calls
    for call in rows:
        assert (call.result_text is None) == (call.call_id not in outputs)


def _expected_error(name: str, output: Any) -> bool | None:
    text = output if isinstance(output, str) else "\n".join(b.get("text", "") for b in output)
    if text.startswith("Script failed"):
        return True
    if text.startswith("Script completed"):
        return False
    match = re.search(r"^Process exited with code (-?\d+)$", text, re.MULTILINE)
    return int(match[1]) != 0 if match else None


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_error_state_comes_from_a_completed_item_or_the_output(name: str) -> None:
    sources = read_codex_fixture(name)
    item_status, outputs = {}, {}
    for source in sources:
        for line in source.lines:
            p = line["payload"]
            completed = line["type"] == "event_msg" and p.get("type") == "item_completed"
            if completed and p["item"].get("status") in ("completed", "failed"):
                item_status[p["item"]["id"]] = p["item"]["status"] == "failed"
            if line["type"] == "response_item" and p["type"] in OUTPUTS:
                outputs[p.get("call_id")] = p.get("output", "")

    for call in parse(sources).tool_calls:
        if call.call_id in item_status:
            assert call.is_error is item_status[call.call_id]
        elif call.call_id in outputs and call.name in ("exec", "exec_command"):
            assert call.is_error is _expected_error(call.name, outputs[call.call_id])


@pytest.mark.parametrize("name", ["plain", "compaction"])
def test_a_fixture_with_a_failed_call_counts_it(name: str) -> None:
    parsed = parse(read_codex_fixture(name))

    assert parsed.trace.tool_error_count >= 1
    assert parsed.trace.tool_error_count == sum(c.is_error is True for c in parsed.tool_calls)


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_usage_rows_are_keyed_by_an_assistant_row(name: str) -> None:
    parsed = parse(read_codex_fixture(name))
    rows = {(m.source_sha256, m.line_no, m.block_index): m for m in parsed.messages}

    assert parsed.usage
    for usage in parsed.usage:
        message = rows[(usage.source_sha256, usage.line_no, usage.block_index)]
        assert message.role == Role.ASSISTANT
        assert not message.is_copied_context


def test_usage_comes_from_token_count_events_in_an_older_file() -> None:
    (main,) = read_codex_fixture("plain")
    assert not any(x["type"] == "token_usage_record" for x in main.lines)

    usage = parse([main]).usage

    assert usage
    assert all(u.output_tokens is not None for u in usage)


def test_every_message_of_a_turn_carries_the_turn_id() -> None:
    parsed = parse(read_codex_fixture("tools"))

    assert parsed.messages
    assert all(m.turn_id is not None for m in parsed.messages)


def test_a_spawned_subagent_names_its_parent_and_the_spawn_call() -> None:
    sources = read_codex_fixture("subagent")
    parsed = parse(sources)
    root, child = parsed.sessions

    assert root.parent_session_id is None
    assert root.trace_id == root.session_id == parsed.trace.trace_id
    assert (child.parent_session_id, child.trace_id) == (root.session_id, root.session_id)
    spawn = next(c for c in parsed.tool_calls if c.call_id == child.parent_tool_call_id)
    assert (spawn.name, spawn.session_id) == ("spawn_agent", root.session_id)
    assert child.harness_session_id != root.harness_session_id


def test_a_forked_subagent_marks_the_copied_history() -> None:
    sources = read_codex_fixture("subagent")
    copied = {(s.sha256, n) for s in sources for n in _copied(s)}
    assert copied

    for message in parse(sources).messages:
        assert message.is_copied_context == ((message.source_sha256, message.line_no) in copied)


def test_a_subagent_that_was_not_forked_copies_nothing() -> None:
    parsed = parse(read_codex_fixture("compaction"))

    assert len(parsed.sessions) == 2
    assert parsed.sessions[1].parent_session_id == parsed.sessions[0].session_id
    assert not any(m.is_copied_context for m in parsed.messages)


def test_a_resumed_thread_continues_its_first_segment() -> None:
    sources = read_codex_fixture("resumed")
    parsed = parse(sources)
    first, second = parsed.sessions

    assert first.parent_session_id is None
    assert (second.parent_session_id, second.parent_tool_call_id) == (first.session_id, None)
    assert first.harness_session_id == second.harness_session_id
    keys = [segment_key(f.relative_path) for f in parsed.files]
    assert keys == [first.harness_session_id, keys[1]]
    assert keys[1].startswith(f"{first.harness_session_id}_")


def test_segments_parse_the_same_in_any_input_order() -> None:
    sources = read_codex_fixture("resumed")

    assert parse(sources) == parse(sources[::-1])


def test_a_compacted_line_gives_a_compaction_and_its_boundary() -> None:
    sources = read_codex_fixture("compaction")
    compacted = [
        (s.sha256, n) for s in sources for n, x in enumerate(s.lines, 1) if x["type"] == "compacted"
    ]
    parsed = parse(sources)
    rows = {(m.source_sha256, m.line_no, m.block_index): m for m in parsed.messages}

    assert compacted
    assert [(c.source_sha256, c.boundary_line_no) for c in parsed.compactions] == compacted
    for c in parsed.compactions:
        assert rows[(c.source_sha256, c.line_no, 0)].kind == Kind.COMPACT_BOUNDARY


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_sessions_carry_the_metadata(name: str) -> None:
    sources = read_codex_fixture(name)
    parsed = parse(sources)

    assert len(parsed.sessions) == len(sources)
    for session in parsed.sessions:
        assert session.harness == codex.HARNESS
        assert session.harness_version and session.cwd and session.started_at
        assert session.started_at <= session.ended_at
    assert {s.source_sha256 for s in parsed.sessions} == {s.sha256 for s in sources}


@pytest.mark.parametrize("name", CODEX_FIXTURE_NAMES)
def test_every_row_carries_the_parser_version(name: str) -> None:
    parsed = parse(read_codex_fixture(name), "7")
    rows = [*parsed.sessions, *parsed.messages, *parsed.tool_calls, *parsed.usage]

    assert {r.parser_version for r in rows} == {"7"}


def test_a_trace_without_one_root_thread_raises() -> None:
    sources = read_codex_fixture("subagent")
    (child,) = [s for s in sources if isinstance(s.lines[0]["payload"]["source"], dict)]
    (root,) = [s for s in sources if s is not child]
    meta = dict(child.lines[0])
    meta["payload"] = {**meta["payload"], "source": "vscode"}

    with pytest.raises(MalformedTrace, match="one root thread"):
        parse([root, _with_line(child, 1, meta)])


def test_the_session_id_survives_a_rename_and_a_move() -> None:
    (main,) = read_codex_fixture("tools")
    key = segment_key(main.relative_path)
    moved = replace(
        main,
        relative_path=f"2026/01/01/{main.relative_path.decode()}.zst".encode(),
        source_id="0" * 64,
    )

    assert segment_key(moved.relative_path) == key
    assert parse([moved]).sessions[0].session_id == parse([main]).sessions[0].session_id


@pytest.mark.parametrize(
    ("root", "path", "matches"),
    [
        (codex.SESSIONS_ROOT, "2026/01/01/rollout-2026-01-01T00-00-00-{u}.jsonl", True),
        (codex.SESSIONS_ROOT, "2026/01/01/rollout-2026-01-01T00-00-00-{u}_{u}.jsonl.zst", True),
        (codex.ARCHIVED_ROOT, "rollout-2026-01-01T00-00-00-{u}.jsonl.zst", True),
        (codex.SESSIONS_ROOT, "rollout-2026-01-01T00-00-00-{u}.jsonl", False),
        (codex.ARCHIVED_ROOT, "2026/01/01/rollout-2026-01-01T00-00-00-{u}.jsonl", False),
        (codex.SESSIONS_ROOT, "2026/01/01/rollout-2026-01-01T00-00-00-{u}.json", False),
        (codex.SESSIONS_ROOT, "2026/01/01/state_5.sqlite", False),
        (codex.ARCHIVED_ROOT, "x/../rollout-2026-01-01T00-00-00-{u}.jsonl", False),
    ],
)
def test_only_session_file_paths_match(root: str, path: str, matches: bool) -> None:
    u = "00000000-0000-4000-8000-000000000001"

    assert bool(re.search(codex.SESSION_PATHS[root], path.format(u=u))) is matches


def test_read_header_names_the_spawning_thread_of_a_compressed_file() -> None:
    files = codex_files("subagent")
    headers = [read_header(compress(data)) for _, _, data in files]
    threads = {segment_key(path) for _, path, _ in files}

    assert {h.thread_id for h in headers} == threads
    assert sorted(h.parent_thread_id is None for h in headers) == [False, True]
    child = next(h for h in headers if h.parent_thread_id)
    assert child.parent_thread_id in threads


def test_read_header_rejects_a_file_that_does_not_start_with_session_meta() -> None:
    with pytest.raises(MalformedTrace):
        read_header(jsonl([{"type": "event_msg", "payload": {}}]))
