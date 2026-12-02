"""The Claude Code parser on the committed fixtures, without a database."""

from dataclasses import replace
from typing import Any

import pytest

from agent_traces.claude_code import (
    MalformedTrace,
    UnknownBlockType,
    UnknownLineType,
    UnsupportedHarnessVersion,
    parse,
)
from agent_traces.trace import SourceFile
from support import FIXTURE_NAMES, read_fixture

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


def test_parent_that_is_not_an_earlier_line_raises() -> None:
    main, *subagents = read_fixture("subagent")
    line_no, line = _first(main, "assistant")

    with pytest.raises(MalformedTrace, match="not an earlier line"):
        parse([_with_line(main, line_no, {**line, "parentUuid": "no-such-line"}), *subagents])


@pytest.mark.parametrize("name", FIXTURE_NAMES)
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


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_tool_calls_come_only_from_assistant_tool_use_blocks(name: str) -> None:
    sources = read_fixture(name)
    lines = {s.sha256: s.lines for s in sources}

    for call in parse(sources).tool_calls:
        line = lines[call.source_sha256][call.line_no - 1]
        block = line["message"]["content"][call.block_index]
        assert (line["type"], block["type"], block["id"]) == ("assistant", "tool_use", call.call_id)


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_usage_is_keyed_by_the_first_line_of_each_response(name: str) -> None:
    sources = read_fixture(name)
    expected = set()
    for source in sources:
        seen = set()
        for n, line in enumerate(source.lines, 1):
            if line["type"] == "assistant" and line["message"]["id"] not in seen:
                seen.add(line["message"]["id"])
                expected.add((source.sha256, n, 0))

    usage = parse(sources).usage

    assert {(u.source_sha256, u.line_no, u.block_index) for u in usage} == expected
