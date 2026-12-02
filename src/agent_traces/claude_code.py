"""Parse one Claude Code trace into canonical rows.

A trace is a session's top-level file plus its subagent files:

    <project>/<sessionId>.jsonl
    <project>/<sessionId>/subagents/agent-<agentId>.jsonl

The parser reads all of them together, because a subagent session's parent
link points into another file. ``parse`` is a pure function. It takes the
lines of each file and returns rows from ``agent_traces.rows``.

How the lines map to rows:

- Every ``user``, ``assistant``, ``system`` and ``attachment`` line can be the
  parent of another line, so each of them gives one message row per content
  block. String content is one block at index 0. A line with no content gives
  one row at index 0. Block 0 of a line points at the last block of the parent
  line, and block i points at block i-1 of the same line.
- Each ``tool_use`` block on an ``assistant`` line gives one tool call. The
  ``tool_result`` block with the same id gives its result. ``api-request-blob``
  lines repeat those blocks and give nothing.
- One API response spans several ``assistant`` lines that share a
  ``message.id``, and each of those lines repeats the response's usage. The
  response gives one usage row, keyed by its first block, with the usage from
  its last line.
- Each ``system`` line with subtype ``compact_boundary`` gives one compaction.
  Its summary is the ``isCompactSummary`` line whose parent is the boundary.
- Lines copied by a fork carry ``forkedFrom``. Their message rows set
  ``is_copied_context``.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_traces.rows import (
    Compaction,
    Json,
    Kind,
    Message,
    Role,
    Session,
    ToolCall,
    Trace,
    Usage,
    session_id,
)

PARSER_VERSION = "1"
HARNESS = "claude-code"

# Harness versions, as "major.minor", whose format this parser knows.
SUPPORTED_VERSIONS = frozenset({"2.1"})

# Tool names whose result names the subagent that the call started.
SPAWN_TOOLS = frozenset({"Agent", "Task"})

BLOCK_KINDS: Mapping[str, Kind] = {
    "text": Kind.TEXT,
    "thinking": Kind.THINKING,
    "redacted_thinking": Kind.THINKING,
    "image": Kind.IMAGE,
    "document": Kind.DOCUMENT,
    "tool_use": Kind.TOOL_USE,
    "tool_result": Kind.TOOL_RESULT,
}

type Line = Mapping[str, Any]


class FormatError(Exception):
    """The input does not match a Claude Code format that this parser knows."""


class UnknownLineType(FormatError):
    def __init__(self, path: str, line_no: int, line_type: object, harness_version: str):
        super().__init__(
            f"{path}:{line_no}: line type {line_type!r} is unknown"
            f" for Claude Code {harness_version}"
        )
        self.line_type = line_type
        self.harness_version = harness_version


class UnknownBlockType(FormatError):
    def __init__(self, path: str, line_no: int, block_type: object, harness_version: str):
        super().__init__(
            f"{path}:{line_no}: content block type {block_type!r} is unknown"
            f" for Claude Code {harness_version}"
        )
        self.block_type = block_type
        self.harness_version = harness_version


class UnsupportedHarnessVersion(FormatError):
    def __init__(self, path: str, line_no: int, line_type: object, harness_version: object):
        super().__init__(
            f"{path}:{line_no}: Claude Code version {harness_version!r} on a {line_type!r} line"
            f" is not one of {sorted(SUPPORTED_VERSIONS)}"
        )
        self.line_type = line_type
        self.harness_version = harness_version


class MalformedTrace(FormatError):
    """The files break a rule of the format, such as a parent that is not earlier."""


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceFile:
    """One captured session file: the values ``raw_files`` needs, and its lines.

    ``sha256`` and ``byte_length`` describe the captured bytes. ``lines`` are
    those bytes after the scrub stage at ``scrub_version``. Only
    ``agent_traces.scrub.scrub`` sets ``scrub_version``. A test that builds a
    file from unscrubbed lines sets it to None, and the loader refuses such a
    file.
    """

    device_id: str
    capture_id: str
    source_id: str
    harness: str
    relative_path: bytes
    sha256: str
    byte_length: int
    lines: tuple[Line, ...]
    scrub_version: str | None

    @property
    def session_id(self) -> str:
        return session_id(self.device_id, self.source_id)

    @property
    def path(self) -> str:
        return self.relative_path.decode(errors="replace")


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedTrace:
    """Everything a loader writes for one trace. Rows are in insertion order."""

    parser_version: str
    trace: Trace
    files: tuple[SourceFile, ...]
    sessions: tuple[Session, ...]
    messages: tuple[Message, ...]
    tool_calls: tuple[ToolCall, ...]
    usage: tuple[Usage, ...]
    compactions: tuple[Compaction, ...]


@dataclass(frozen=True, slots=True)
class _Block:
    role: Role
    kind: Kind
    content: str | None = None


@dataclass(slots=True)
class _File:
    """What one pass over a file collects. Rows that need the whole file come later."""

    source: SourceFile
    parser_version: str
    version: str
    messages: list[Message] = field(default_factory=list)
    # uuid of a line -> (line_no, index of its last block)
    last_block: dict[str, tuple[int, int]] = field(default_factory=dict)
    # call id -> (line_no, block_index, name, arguments)
    calls: dict[str, tuple[int, int, str, Json]] = field(default_factory=dict)
    # call id -> (result text, is_error)
    results: dict[str, tuple[str | None, bool]] = field(default_factory=dict)
    # API response id -> (first line_no, usage of the last line)
    responses: dict[str, tuple[int, Mapping[str, Any]]] = field(default_factory=dict)
    # (line_no, uuid, trigger) of each compact boundary
    boundaries: list[tuple[int, str | None, str | None]] = field(default_factory=list)
    # parent uuid -> line_no of each compact summary
    summaries: dict[str, int] = field(default_factory=dict)
    # agentId in a tool result's toolUseResult -> that result's call id
    named: dict[str, str] = field(default_factory=dict)
    agent_ids: set[str] = field(default_factory=set)

    @property
    def session_id(self) -> str:
        return self.source.session_id

    def add_line(self, line_no: int, line: Line, blocks: Sequence[_Block]) -> None:
        parent_uuid = line.get("parentUuid")
        if parent_uuid is None:
            parent = None
        elif parent_uuid in self.last_block:
            parent = self.last_block[parent_uuid]
        else:
            raise MalformedTrace(
                f"{self.source.path}:{line_no}: parent {parent_uuid!r} is not an earlier line"
            )
        model = _message(line).get("model") if line.get("type") == "assistant" else None
        for i, block in enumerate(blocks):
            self.messages.append(
                Message(
                    source_sha256=self.source.sha256,
                    line_no=line_no,
                    block_index=i,
                    parser_version=self.parser_version,
                    session_id=self.session_id,
                    ordinal=len(self.messages),
                    parent_line_no=parent[0] if parent else None,
                    parent_block_index=parent[1] if parent else None,
                    role=block.role,
                    kind=block.kind,
                    model=model,
                    content=block.content,
                    is_copied_context=bool(line.get("forkedFrom")),
                    occurred_at=_timestamp(line),
                )
            )
            parent = (line_no, i)
        if isinstance(line.get("uuid"), str):
            self.last_block[line["uuid"]] = (line_no, len(blocks) - 1)

    def block_kind(self, line_no: int, block: Any) -> Kind:
        block_type = block.get("type") if isinstance(block, dict) else None
        if block_type not in BLOCK_KINDS:
            raise UnknownBlockType(self.source.path, line_no, block_type, self.version)
        return BLOCK_KINDS[block_type]


def _message(line: Line) -> Mapping[str, Any]:
    message = line.get("message")
    return message if isinstance(message, dict) else {}


def _timestamp(line: Line) -> datetime | None:
    value = line.get("timestamp")
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _block_text(block: Mapping[str, Any]) -> str | None:
    text = block.get("text", block.get("thinking"))
    return text if isinstance(text, str) else None


def _result_text(content: Any) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text"]
        return "\n".join(texts) if texts else None
    return None


def _user(f: _File, line_no: int, line: Line) -> None:
    content = _message(line).get("content")
    summary = line.get("isCompactSummary") is True
    text_kind = Kind.COMPACT_SUMMARY if summary else Kind.TEXT
    if summary and isinstance(line.get("parentUuid"), str):
        f.summaries.setdefault(line["parentUuid"], line_no)
    if isinstance(content, str):
        f.add_line(line_no, line, [_Block(Role.USER, text_kind, content)])
        return
    blocks = []
    result_ids = []
    for block in content if isinstance(content, list) else []:
        kind = f.block_kind(line_no, block)
        if kind is Kind.TOOL_RESULT:
            call_id = block.get("tool_use_id")
            result_ids.append(call_id)
            f.results[call_id] = (_result_text(block.get("content")), block.get("is_error") is True)
            blocks.append(_Block(Role.TOOL, kind))
        else:
            blocks.append(
                _Block(Role.USER, text_kind if kind is Kind.TEXT else kind, _block_text(block))
            )
    f.add_line(line_no, line, blocks or [_Block(Role.USER, Kind.EMPTY)])
    result = line.get("toolUseResult")
    agent_id = result.get("agentId") if isinstance(result, dict) else None
    if isinstance(agent_id, str) and len(result_ids) == 1:
        f.named.setdefault(agent_id, result_ids[0])


def _assistant(f: _File, line_no: int, line: Line) -> None:
    message = _message(line)
    content = message.get("content")
    blocks = []
    if isinstance(content, str):
        blocks.append(_Block(Role.ASSISTANT, Kind.TEXT, content))
    for i, block in enumerate(content if isinstance(content, list) else []):
        kind = f.block_kind(line_no, block)
        blocks.append(_Block(Role.ASSISTANT, kind, _block_text(block)))
        if kind is Kind.TOOL_USE:
            call_id = block.get("id")
            if call_id in f.calls:
                raise MalformedTrace(f"{f.source.path}:{line_no}: tool use {call_id!r} repeats")
            f.calls[call_id] = (line_no, i, block.get("name"), block.get("input", {}))
    f.add_line(line_no, line, blocks or [_Block(Role.ASSISTANT, Kind.EMPTY)])
    usage = message.get("usage")
    if isinstance(usage, dict):
        response = message.get("id") or f"line {line_no}"
        first = f.responses[response][0] if response in f.responses else line_no
        f.responses[response] = (first, usage)


def _system(f: _File, line_no: int, line: Line) -> None:
    content = line.get("content")
    content = content if isinstance(content, str) else None
    if line.get("subtype") == "compact_boundary":
        metadata = line.get("compactMetadata")
        trigger = metadata.get("trigger") if isinstance(metadata, dict) else None
        f.boundaries.append((line_no, line.get("uuid"), trigger))
        f.add_line(line_no, line, [_Block(Role.SYSTEM, Kind.COMPACT_BOUNDARY, content)])
    else:
        f.add_line(line_no, line, [_Block(Role.SYSTEM, Kind.EVENT, content)])


def _attachment(f: _File, line_no: int, line: Line) -> None:
    f.add_line(line_no, line, [_Block(Role.SYSTEM, Kind.ATTACHMENT)])


# Every line type of the supported versions. None means the line gives no rows.
LINE_TYPES: Mapping[str, Callable[[_File, int, Line], None] | None] = {
    "user": _user,
    "assistant": _assistant,
    "system": _system,
    "attachment": _attachment,
    "agent-name": None,
    "api-request": None,
    "api-request-blob": None,
    "api-request-shape": None,
    "atis-latch": None,
    "cost-state": None,
    "custom-title": None,
    "last-prompt": None,
    "mode": None,
    "queue-operation": None,
    "tools-used": None,
}


def _major_minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


def _read_file(source: SourceFile, parser_version: str) -> _File:
    if source.harness != HARNESS:
        raise FormatError(f"{source.path}: harness {source.harness!r} is not {HARNESS!r}")
    versions = [x.get("version") for x in source.lines if isinstance(x.get("version"), str)]
    if not versions:
        raise UnsupportedHarnessVersion(source.path, 1, None, None)
    f = _File(source=source, parser_version=parser_version, version=versions[0])
    for line_no, line in enumerate(source.lines, 1):
        line_type = line.get("type")
        version = line.get("version") or f.version
        if not isinstance(version, str) or _major_minor(version) not in SUPPORTED_VERSIONS:
            raise UnsupportedHarnessVersion(source.path, line_no, line_type, version)
        if line_type not in LINE_TYPES:
            raise UnknownLineType(source.path, line_no, line_type, version)
        if isinstance(line.get("agentId"), str):
            f.agent_ids.add(line["agentId"])
        handler = LINE_TYPES[line_type]
        if handler is not None:
            handler(f, line_no, line)
    return f


def _tool_calls(f: _File) -> list[ToolCall]:
    rows = []
    for call_id, (line_no, block_index, name, arguments) in f.calls.items():
        result_text, is_error = f.results.get(call_id, (None, None))
        rows.append(
            ToolCall(
                source_sha256=f.source.sha256,
                line_no=line_no,
                block_index=block_index,
                parser_version=f.parser_version,
                session_id=f.session_id,
                call_id=call_id,
                name=name,
                arguments=arguments,
                result_text=result_text,
                is_error=is_error,
            )
        )
    return rows


def _usage(f: _File) -> list[Usage]:
    return [
        Usage(
            source_sha256=f.source.sha256,
            line_no=line_no,
            block_index=0,
            parser_version=f.parser_version,
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            cache_read_tokens=usage.get("cache_read_input_tokens"),
            cache_write_tokens=usage.get("cache_creation_input_tokens"),
            reasoning_tokens=(usage.get("output_tokens_details") or {}).get("thinking_tokens"),
        )
        for line_no, usage in f.responses.values()
    ]


def _compactions(f: _File) -> list[Compaction]:
    rows = []
    for line_no, uuid, trigger in f.boundaries:
        summary = f.summaries.get(uuid) if uuid else None
        rows.append(
            Compaction(
                source_sha256=f.source.sha256,
                line_no=line_no,
                block_index=0,
                parser_version=f.parser_version,
                session_id=f.session_id,
                trigger=trigger,
                boundary_line_no=line_no,
                boundary_block_index=0,
                summary_line_no=summary,
                summary_block_index=None if summary is None else 0,
            )
        )
    return rows


def _session(
    f: _File, trace_id: str, parent_session_id: str | None, parent_tool_call_id: str | None
) -> Session:
    lines = f.source.lines
    times = [t for t in map(_timestamp, lines) if t is not None]
    return Session(
        source_sha256=f.source.sha256,
        line_no=1,
        block_index=0,
        parser_version=f.parser_version,
        session_id=f.session_id,
        trace_id=trace_id,
        harness=HARNESS,
        harness_version=f.version,
        parent_session_id=parent_session_id,
        parent_tool_call_id=parent_tool_call_id,
        cwd=next((x["cwd"] for x in lines if isinstance(x.get("cwd"), str)), None),
        git_branch=next(
            (x["gitBranch"] for x in lines if isinstance(x.get("gitBranch"), str)), None
        ),
        started_at=min(times, default=None),
        ended_at=max(times, default=None),
    )


def _spawning_call(files: Sequence[_File], child: _File, agent_id: str) -> tuple[str, str] | None:
    """Return the session and call id of the spawn call whose result names ``agent_id``."""
    for f in files:
        if f is child or agent_id not in f.named:
            continue
        call_id = f.named[agent_id]
        if call_id in f.calls and f.calls[call_id][2] in SPAWN_TOOLS:
            return f.session_id, call_id
    return None


def parse(sources: Sequence[SourceFile], parser_version: str = PARSER_VERSION) -> ParsedTrace:
    """Parse a session's top-level file and its subagent files into one trace."""
    files = [_read_file(source, parser_version) for source in sources]
    roots = [f for f in files if not f.agent_ids]
    if len(roots) != 1:
        raise MalformedTrace(f"a trace needs one file without an agentId, found {len(roots)}")
    root = roots[0]
    trace_id = root.session_id

    sessions = [_session(root, trace_id, None, None)]
    for f in files:
        if f is root:
            continue
        if len(f.agent_ids) != 1:
            raise MalformedTrace(f"{f.source.path}: expected one agentId, found {f.agent_ids}")
        spawn = _spawning_call(files, f, next(iter(f.agent_ids)))
        parent_session, call_id = spawn if spawn else (trace_id, None)
        sessions.append(_session(f, trace_id, parent_session, call_id))

    ordered = [root, *(f for f in files if f is not root)]
    messages = [m for f in ordered for m in f.messages]
    tool_calls = [c for f in ordered for c in _tool_calls(f)]
    compactions = [c for f in ordered for c in _compactions(f)]
    return ParsedTrace(
        parser_version=parser_version,
        trace=Trace(
            trace_id=trace_id,
            session_count=len(sessions),
            message_count=len(messages),
            tool_call_count=len(tool_calls),
            tool_error_count=sum(c.is_error is True for c in tool_calls),
            compaction_count=len(compactions),
        ),
        files=tuple(f.source for f in ordered),
        sessions=tuple(sessions),
        messages=tuple(messages),
        tool_calls=tuple(tool_calls),
        usage=tuple(u for f in ordered for u in _usage(f)),
        compactions=tuple(compactions),
    )
