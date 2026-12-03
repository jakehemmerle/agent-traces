"""The Claude Code parser on the committed fixtures, without a database."""

from dataclasses import replace
from typing import Any

import pytest

from agent_traces.claude_code import (
    UnknownBlockType,
    UnknownLineType,
    UnsupportedHarnessVersion,
    parse,
)
from agent_traces.rows import Message
from agent_traces.trace import ParsedTrace, SourceFile
from support import ALL_FIXTURE_NAMES, read_fixture

MESSAGE_LINES = ("user", "assistant", "system", "attachment")


def _with_line(source: SourceFile, line_no: int, line: dict[str, Any]) -> SourceFile:
    """Return ``source`` with line ``line_no`` (1-based) replaced, or appended past the end."""
    lines = list(source.lines)
    lines[line_no - 1 : line_no] = [line]
    return replace(source, lines=tuple(lines))


def _first(source: SourceFile, line_type: str) -> tuple[int, dict[str, Any]]:
    return next((n, dict(x)) for n, x in enumerate(source.lines, 1) if x["type"] == line_type)


def test_unknown_line_type_names_the_type_and_the_version() -> None:
    main, *subagents = read_fixture("subagent")
    broken = _with_line(main, len(main.lines) + 1, {"type": "made-up", "sessionId": "x"})

    with pytest.raises(UnknownLineType) as raised:
        parse([broken, *subagents])

    assert (raised.value.line_type, raised.value.harness_version) == ("made-up", "2.1.332")
    assert "'made-up'" in str(raised.value)
    assert "2.1.332" in str(raised.value)


@pytest.mark.parametrize("version", ["2.2.0", "3.1.332", "1.0.0"])
def test_unknown_harness_version_names_the_version_and_the_line_type(version: str) -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")

    with pytest.raises(UnsupportedHarnessVersion) as raised:
        parse([_with_line(main, line_no, {**line, "version": version}), *subagents])

    assert (raised.value.line_type, raised.value.harness_version) == ("assistant", version)
    assert version in str(raised.value)


def test_unknown_content_block_type_raises() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    line["message"] = {**line["message"], "content": [{"type": "made-up"}]}

    with pytest.raises(UnknownBlockType, match="'made-up'"):
        parse([_with_line(main, line_no, line), *subagents])


def _row(parsed: ParsedTrace, source: SourceFile, line_no: int) -> Message:
    return next(
        m
        for m in parsed.messages
        if (m.source_sha256, m.line_no, m.block_index) == (source.sha256, line_no, 0)
    )


def test_a_parent_outside_the_file_gives_no_parent_link() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    main = _with_line(main, line_no, {**line, "parentUuid": "in-another-file"})

    assert _row(parse([main, *subagents]), main, line_no).parent_line_no is None


def test_a_parent_later_in_the_file_gives_no_parent_link() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    later = next(x["uuid"] for x in main.lines[line_no:] if isinstance(x.get("uuid"), str))
    main = _with_line(main, line_no, {**line, "parentUuid": later})

    assert _row(parse([main, *subagents]), main, line_no).parent_line_no is None


def test_a_line_that_gives_no_rows_passes_its_parent_through() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    progress = {
        "type": "progress",
        "uuid": "progress-1",
        "parentUuid": line["parentUuid"],
        "version": line["version"],
        "data": {"type": "hook_progress"},
    }
    lines = list(main.lines)
    lines[line_no - 1 : line_no] = [progress, {**line, "parentUuid": "progress-1"}]
    before = _row(parse([main, *subagents]), main, line_no)

    after = _row(parse([replace(main, lines=tuple(lines)), *subagents]), main, line_no + 1)

    assert before.parent_line_no is not None
    assert (after.parent_line_no, after.parent_block_index) == (
        before.parent_line_no,
        before.parent_block_index,
    )


@pytest.mark.parametrize(
    ("version", "line_type"),
    [("2.0.76", "progress"), ("2.0.76", "attachment"), ("2.1.76", "made-up")],
)
def test_each_version_family_has_its_own_line_types(version: str, line_type: str) -> None:
    main, *subagents = read_fixture("subagent")
    line = {"type": line_type, "version": version, "uuid": "x", "parentUuid": None}

    with pytest.raises(UnknownLineType) as raised:
        parse([_with_line(main, len(main.lines) + 1, line), *subagents])

    assert (raised.value.line_type, raised.value.harness_version) == (line_type, version)


def test_a_line_without_a_version_is_read_with_the_last_version_before_it() -> None:
    main, *subagents = read_fixture("subagent")
    lines = [
        *main.lines,
        {"type": "user", "version": "2.0.76", "uuid": "u", "parentUuid": None},
        {"type": "progress", "uuid": "p", "parentUuid": "u"},
    ]

    with pytest.raises(UnknownLineType) as raised:
        parse([replace(main, lines=tuple(lines)), *subagents])

    assert (raised.value.line_type, raised.value.harness_version) == ("progress", "2.0.76")


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [{"type": "summary", "summary": "s", "leafUuid": "x"}],
        [{"type": "file-history-snapshot", "messageId": "m", "snapshot": {}}],
        [{"type": "queue-operation", "operation": "enqueue", "sessionId": "s"}],
        [{"type": "ai-title", "aiTitle": "t", "sessionId": "s"}],
    ],
    ids=["empty", "summary", "file-history-snapshot", "queue-operation", "ai-title"],
)
def test_a_file_without_a_version_and_without_messages_is_an_empty_session(
    lines: list[dict[str, Any]],
) -> None:
    main, *_ = read_fixture("fork")

    parsed = parse([replace(main, lines=tuple(lines))])

    assert [s.harness_version for s in parsed.sessions] == [None]
    assert (parsed.messages, parsed.usage, parsed.tool_calls) == ((), (), ())
    assert parsed.trace.message_count == 0


def test_a_file_without_a_version_must_not_hold_messages() -> None:
    main, *_ = read_fixture("fork")
    lines = ({"type": "summary"}, {"type": "user", "uuid": "u", "message": {"content": "x"}})

    with pytest.raises(UnsupportedHarnessVersion) as raised:
        parse([replace(main, lines=lines)])

    assert (raised.value.line_type, raised.value.harness_version) == ("user", None)


def test_a_fallback_block_is_an_event() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    block = {"type": "fallback", "from": "claude-a", "to": "claude-b"}
    line["message"] = {**line["message"], "content": [block]}

    row = _row(parse([_with_line(main, line_no, line), *subagents]), main, line_no)

    assert (row.role, row.kind) == ("assistant", "event")


def test_a_forked_copy_gives_no_usage() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")
    response = line["message"]["id"]
    lines = tuple(
        {**x, "forkedFrom": {"messageUuid": "m"}}
        if x["type"] == "assistant" and x["message"]["id"] == response
        else x
        for x in main.lines
    )

    def usage_lines(source: SourceFile) -> set[int]:
        return {
            u.line_no for u in parse([source, *subagents]).usage if u.source_sha256 == main.sha256
        }

    assert line_no in usage_lines(main)
    assert line_no not in usage_lines(replace(main, lines=lines))


def _response_with_a_tool_use(source: SourceFile) -> tuple[int, dict[str, Any]]:
    return next(
        (n, dict(x))
        for n, x in enumerate(source.lines, 1)
        if x["type"] == "assistant"
        and any(b["type"] == "tool_use" for b in x["message"]["content"])
    )


def test_a_subagent_line_that_repeats_a_top_level_line_is_a_copy() -> None:
    main, sub = read_fixture("subagent")
    line_no, line = _response_with_a_tool_use(main)
    sub = _with_line(sub, len(sub.lines) + 1, {**line, "agentId": sub.lines[0]["agentId"]})

    parsed = parse([sub, main])
    copy = _row(parsed, sub, len(sub.lines))

    assert copy.is_copied_context
    assert parsed.sessions[0].source_sha256 == main.sha256
    assert all(c.source_sha256 == main.sha256 for c in parsed.tool_calls if c.call_id in str(line))
    assert len(sub.lines) not in {u.line_no for u in parsed.usage if u.source_sha256 == sub.sha256}
    assert not _row(parsed, main, line_no).is_copied_context


def test_a_line_that_names_another_session_is_a_copy() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _response_with_a_tool_use(main)
    main = _with_line(main, line_no, {**line, "sessionId": "another-session"})

    parsed = parse([main, *subagents])

    assert _row(parsed, main, line_no).is_copied_context
    assert line_no not in {c.line_no for c in parsed.tool_calls if c.source_sha256 == main.sha256}
    assert line_no not in {u.line_no for u in parsed.usage if u.source_sha256 == main.sha256}


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_one_message_row_per_block_of_each_message_line(name: str) -> None:
    sources = read_fixture(name)
    expected = set()
    for source in sources:
        for n, line in enumerate(source.lines, 1):
            if line["type"] in MESSAGE_LINES:
                content = (line.get("message") or {}).get("content")
                blocks = len(content) if isinstance(content, list) and content else 1
                expected |= {(source.sha256, n, i) for i in range(blocks)}

    rows = parse(sources).messages

    assert {(m.source_sha256, m.line_no, m.block_index) for m in rows} == expected
    assert len(rows) == len(expected)


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_tool_calls_come_only_from_assistant_tool_use_blocks(name: str) -> None:
    sources = read_fixture(name)
    lines = {s.sha256: s.lines for s in sources}

    for call in parse(sources).tool_calls:
        line = lines[call.source_sha256][call.line_no - 1]
        block = line["message"]["content"][call.block_index]
        assert (line["type"], block["type"], block["id"]) == ("assistant", "tool_use", call.call_id)


@pytest.mark.parametrize("name", ALL_FIXTURE_NAMES)
def test_usage_is_keyed_by_the_first_line_of_each_response(name: str) -> None:
    sources = read_fixture(name)
    expected = set()
    for source in sources:
        seen = set()
        for n, line in enumerate(source.lines, 1):
            if line["type"] != "assistant" or line.get("forkedFrom"):
                continue
            if line["message"]["id"] not in seen:
                seen.add(line["message"]["id"])
                expected.add((source.sha256, n, 0))

    usage = parse(sources).usage

    assert {(u.source_sha256, u.line_no, u.block_index) for u in usage} == expected


def test_a_2_0_session_parses_without_subagent_sessions() -> None:
    sources = read_fixture("v2-0")
    lines = [x for s in sources for x in s.lines]

    parsed = parse(sources)

    assert [s.harness_version for s in parsed.sessions] == ["2.0.76"]
    assert {"summary", "file-history-snapshot", "queue-operation"} <= {x["type"] for x in lines}
    # 2.0 wrote a subagent's lines next to the session, not under it.
    assert any("agentId" in x.get("toolUseResult", {}) for x in lines)
    assert parsed.trace.session_count == 1
    assert parsed.usage
    assert parsed.tool_calls


def test_progress_lines_give_no_rows_but_keep_the_parent_chain() -> None:
    sources = read_fixture("progress")
    progress = {
        (s.sha256, n) for s in sources for n, x in enumerate(s.lines, 1) if x["type"] == "progress"
    }

    parsed = parse(sources)

    assert progress
    assert not progress & {(m.source_sha256, m.line_no) for m in parsed.messages}
    assert len(parsed.sessions) == 3
    assert any(s.parent_tool_call_id for s in parsed.sessions[1:])
