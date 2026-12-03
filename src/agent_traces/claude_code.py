"""Parse one Claude Code trace into canonical rows.

A trace is a session's top-level file plus its subagent files:

    <project>/<sessionId>.jsonl
    <project>/<sessionId>/subagents/agent-<agentId>.jsonl

The parser reads all of them together, because a subagent session's parent
link points into another file. ``parse`` is a pure function. It takes the
lines of each file and returns rows from ``agent_traces.rows``.

How the lines map to rows:

- Every ``user``, ``assistant``, ``system`` and ``attachment`` line gives one
  message row per content block. String content is one block at index 0. A
  line with no content gives one row at index 0. Block i > 0 points at block
  i-1 of the same line. Block 0 points at the last block of the line that
  ``parentUuid`` names.
- A line that gives no rows can still sit in the parent chain, as a
  ``progress`` line does. A line whose parent is such a line points at that
  line's own parent.
- A parent link resolves only to an earlier line of the same file. A
  subagent's first line can point into the file that spawned it, and a resumed
  session's first line into the session before it. A few 2.1 lines point at a
  later line, which the schema's order rule cannot hold. Such a line has no
  parent.
- Each ``tool_use`` block on an ``assistant`` line gives one tool call. The
  ``tool_result`` block with the same id gives its result.
- One API response spans several ``assistant`` lines that share a
  ``message.id``. Their usage grows line by line. The response gives one usage
  row, keyed by its first block, with the usage from its last line.
- Each ``system`` line with subtype ``compact_boundary`` gives one compaction.
  Its summary is the ``isCompactSummary`` line whose parent is the boundary.
- Some lines are copies of lines that another session wrote: a fork's copies
  carry ``forkedFrom``, a subagent that starts from its parent's context
  repeats the parent's lines with their uuids, and a resumed session can repeat
  lines that still name the earlier session in ``sessionId``. A copy's message
  rows set ``is_copied_context``, and it gives no tool call, usage or
  compaction, because the session that wrote it first counts those. Within a
  trace, the top-level file is read first, so it keeps its own lines.

Each version family, "major.minor", has its own table of line types
(``FORMATS``). Every line type is either read or listed as ignored with the
reason, and an unknown type fails the trace. A line without a version is read
with the version of the nearest earlier line that has one, or else the first
version in the file. A file with no version at all holds only lines that no
version reads, such as one with only ``summary`` lines. It gives a session
with no messages. Selection never passes an empty file.
"""

import re
from collections.abc import Callable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import PurePosixPath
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
)
from agent_traces.trace import Line, ParsedTrace, SourceFile

PARSER_VERSION = "2"
HARNESS = "claude-code"

# The raw archive's names for the Claude Code projects tree, from the source
# catalog of the archive's client (agent-traces/catalog.go in the ws
# repository). Relative paths start below ~/.claude/projects.
ARCHIVE_HARNESS = "claude"
ARCHIVE_ROOT = "claude-projects"

# A trace's files under that root, as a POSIX regular expression that also
# runs in Postgres. Group 1 is the session id, which names the trace.
_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
SESSION_PATH = rf"^[^/]+/({_UUID})(\.jsonl|/subagents/agent-[^/]+\.jsonl)$"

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
    # A marker that the response switched models, with "from" and "to". 2.1 only.
    "fallback": Kind.EVENT,
}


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
    # The file's first version, or None for a file without one.
    version: str | None
    # The trace's session id, from the top-level file's name, if it has one.
    session: str | None = None
    # uuids of the lines of the files read before this one
    earlier: Set[str] = frozenset()
    # uuids of the message lines of this file
    read: set[str] = field(default_factory=set)
    messages: list[Message] = field(default_factory=list)
    # uuid of a line -> (line_no, block index) that a child of that line points
    # at, or None for a line with no parent in this file
    last_block: dict[str, tuple[int, int] | None] = field(default_factory=dict)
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

    def parent(self, line: Line) -> tuple[int, int] | None:
        """Return the block that ``line``'s first block points at, if it is earlier in the file."""
        parent_uuid = line.get("parentUuid")
        return self.last_block.get(parent_uuid) if isinstance(parent_uuid, str) else None

    def pass_through(self, line: Line) -> None:
        """Let the children of a line that gives no rows point at that line's parent."""
        if isinstance(line.get("uuid"), str):
            self.last_block[line["uuid"]] = self.parent(line)

    def copied(self, line: Line) -> bool:
        """Return whether ``line`` is a copy of a line that another session wrote.

        A fork marks its copies with ``forkedFrom``. A subagent that starts from
        its parent's context repeats the parent's lines with their uuids. A
        resumed session can repeat lines that still name the earlier session.
        """
        uuid = line.get("uuid")
        session = line.get("sessionId")
        return bool(
            line.get("forkedFrom")
            or (isinstance(uuid, str) and (uuid in self.earlier or uuid in self.read))
            or (self.session and isinstance(session, str) and session != self.session)
        )

    def add_line(
        self, line_no: int, line: Line, blocks: Sequence[_Block], copied: bool = False
    ) -> None:
        parent = self.parent(line)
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
                    is_copied_context=copied,
                    occurred_at=_timestamp(line),
                )
            )
            parent = (line_no, i)
        if isinstance(line.get("uuid"), str):
            self.last_block[line["uuid"]] = (line_no, len(blocks) - 1)
            self.read.add(line["uuid"])

    def block_kind(self, line_no: int, block: Any, version: str) -> Kind:
        block_type = block.get("type") if isinstance(block, dict) else None
        if block_type not in BLOCK_KINDS:
            raise UnknownBlockType(self.source.path, line_no, block_type, version)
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


def _user(f: _File, line_no: int, line: Line, version: str) -> None:
    copied = f.copied(line)
    content = _message(line).get("content")
    summary = line.get("isCompactSummary") is True
    text_kind = Kind.COMPACT_SUMMARY if summary else Kind.TEXT
    if summary and isinstance(line.get("parentUuid"), str):
        f.summaries.setdefault(line["parentUuid"], line_no)
    if isinstance(content, str):
        f.add_line(line_no, line, [_Block(Role.USER, text_kind, content)], copied)
        return
    blocks = []
    result_ids = []
    for block in content if isinstance(content, list) else []:
        kind = f.block_kind(line_no, block, version)
        if kind is Kind.TOOL_RESULT:
            call_id = block.get("tool_use_id")
            result_ids.append(call_id)
            f.results[call_id] = (_result_text(block.get("content")), block.get("is_error") is True)
            blocks.append(_Block(Role.TOOL, kind))
        else:
            blocks.append(
                _Block(Role.USER, text_kind if kind is Kind.TEXT else kind, _block_text(block))
            )
    f.add_line(line_no, line, blocks or [_Block(Role.USER, Kind.EMPTY)], copied)
    result = line.get("toolUseResult")
    agent_id = result.get("agentId") if isinstance(result, dict) else None
    if isinstance(agent_id, str) and len(result_ids) == 1:
        f.named.setdefault(agent_id, result_ids[0])


def _assistant(f: _File, line_no: int, line: Line, version: str) -> None:
    copied = f.copied(line)
    message = _message(line)
    content = message.get("content")
    blocks = []
    if isinstance(content, str):
        blocks.append(_Block(Role.ASSISTANT, Kind.TEXT, content))
    for i, block in enumerate(content if isinstance(content, list) else []):
        kind = f.block_kind(line_no, block, version)
        blocks.append(_Block(Role.ASSISTANT, kind, _block_text(block)))
        if kind is Kind.TOOL_USE and not copied:
            call_id = block.get("id")
            if call_id in f.calls:
                raise MalformedTrace(f"{f.source.path}:{line_no}: tool use {call_id!r} repeats")
            f.calls[call_id] = (line_no, i, block.get("name"), block.get("input", {}))
    f.add_line(line_no, line, blocks or [_Block(Role.ASSISTANT, Kind.EMPTY)], copied)
    usage = message.get("usage")
    if isinstance(usage, dict) and not copied:
        response = message.get("id") or f"line {line_no}"
        first = f.responses[response][0] if response in f.responses else line_no
        f.responses[response] = (first, usage)


def _system(f: _File, line_no: int, line: Line, version: str) -> None:
    copied = f.copied(line)
    content = line.get("content")
    content = content if isinstance(content, str) else None
    if line.get("subtype") == "compact_boundary":
        if not copied:
            metadata = line.get("compactMetadata")
            trigger = metadata.get("trigger") if isinstance(metadata, dict) else None
            f.boundaries.append((line_no, line.get("uuid"), trigger))
        block = _Block(Role.SYSTEM, Kind.COMPACT_BOUNDARY, content)
    else:
        block = _Block(Role.SYSTEM, Kind.EVENT, content)
    f.add_line(line_no, line, [block], copied)


def _attachment(f: _File, line_no: int, line: Line, version: str) -> None:
    f.add_line(line_no, line, [_Block(Role.SYSTEM, Kind.ATTACHMENT)], f.copied(line))


type _Handler = Callable[[_File, int, Line, str], None]

# Lines that give rows.
_MESSAGES: Mapping[str, _Handler] = {
    "user": _user,
    "assistant": _assistant,
    "system": _system,
}

# Lines that give no rows, with the reason. The scrubbed lines stay in
# raw_events, so a later parser version can still read them.
IGNORED_2_0: Mapping[str, str] = {
    "summary": "a title of the conversation that ends at leafUuid, for the resume list",
    "file-history-snapshot": "the state of edited files that an undo restores",
    "queue-operation": "a prompt queued while the agent worked; a sent prompt is a user line",
}
IGNORED_2_1: Mapping[str, str] = {
    **IGNORED_2_0,
    "progress": (
        "live output of a running tool, hook or subagent; a subagent's messages are also in"
        " its own file, so reading them here would count them twice"
    ),
    "file-history-delta": "a change to the state of edited files that an undo restores",
    "agent-name": "the session's display name",
    "ai-title": "the session's generated title",
    "custom-title": "the session's title set by the user",
    "last-prompt": "the last prompt, for the resume list",
    "mode": "the input mode of the prompt box",
    "permission-mode": "the permission mode setting",
    "tools-used": "the names of the tools used so far",
    "cost-state": "running cost and duration totals",
    "atis-latch": "client state with no message",
    "pr-link": "a pull request that the session opened",
    "bridge-session": "the id of a remote session that mirrors this one",
    "frame-link": "a link to a page that the session published",
    "artifact-comment-monitor": "client state of published pages",
    "artifact-autoreact-ledger": "client state of published pages",
    "api-request": "the request sent to the API; its messages are lines of this file",
    "api-request-blob": "a block of an API request; it repeats blocks of message lines",
    "api-request-shape": "the shape of the API request, with no message",
}


def _line_types(
    messages: Mapping[str, _Handler], ignored: Mapping[str, str]
) -> Mapping[str, _Handler | None]:
    """Return a family's line types: each maps to its handler, or to None if ignored."""
    return {**messages, **dict.fromkeys(ignored)}


# Version families, as "major.minor", whose format this parser knows. The
# families and their line types are those of the archive on 2026-12-03:
# 2.0.46 to 2.0.76, and 2.1.1 to 2.1.332.
FORMATS: Mapping[str, Mapping[str, _Handler | None]] = {
    "2.0": _line_types(_MESSAGES, IGNORED_2_0),
    "2.1": _line_types({**_MESSAGES, "attachment": _attachment}, IGNORED_2_1),
}
SUPPORTED_VERSIONS = frozenset(FORMATS)

# Types that some family ignores and none reads. A file with no version may
# hold only these.
_NEVER_READ = (
    frozenset(IGNORED_2_0)
    .union(IGNORED_2_1)
    .difference(
        *(
            {t for t, handler in line_types.items() if handler is not None}
            for line_types in FORMATS.values()
        )
    )
)


def _major_minor(version: str) -> str:
    return ".".join(version.split(".")[:2])


def _read_file(
    source: SourceFile, parser_version: str, session: str | None, earlier: Set[str]
) -> _File:
    if source.harness != HARNESS:
        raise FormatError(f"{source.path}: harness {source.harness!r} is not {HARNESS!r}")
    first = next((x["version"] for x in source.lines if isinstance(x.get("version"), str)), None)
    f = _File(
        source=source,
        parser_version=parser_version,
        version=first,
        session=session,
        earlier=earlier,
    )
    version = first
    for line_no, line in enumerate(source.lines, 1):
        line_type = line.get("type")
        if line.get("version") is not None:
            version = line["version"]
        if version is None:
            # No line of the file names a version, so no line may need one.
            if line_type not in _NEVER_READ:
                raise UnsupportedHarnessVersion(source.path, line_no, line_type, None)
            continue
        family = _major_minor(version) if isinstance(version, str) else None
        if family not in FORMATS:
            raise UnsupportedHarnessVersion(source.path, line_no, line_type, version)
        line_types = FORMATS[family]
        if line_type not in line_types:
            raise UnknownLineType(source.path, line_no, line_type, version)
        if isinstance(line.get("agentId"), str):
            f.agent_ids.add(line["agentId"])
        handler = line_types[line_type]
        if handler is None:
            f.pass_through(line)
        else:
            handler(f, line_no, line, version)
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


def _session_name(source: SourceFile) -> str | None:
    """Return the session id in a top-level file's name, ``<sessionId>.jsonl``."""
    name = PurePosixPath(source.path).name.removesuffix(".jsonl")
    return name if re.fullmatch(_UUID, name) else None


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

    # The top-level file goes first, so that a subagent's copies of its lines
    # are known as copies.
    def is_subagent(source: SourceFile) -> bool:
        return any(isinstance(x.get("agentId"), str) for x in source.lines)

    tops = [s for s in sources if not is_subagent(s)]
    session = _session_name(tops[0]) if len(tops) == 1 else None
    files = []
    earlier: set[str] = set()
    for source in sorted(sources, key=is_subagent):
        files.append(_read_file(source, parser_version, session, frozenset(earlier)))
        earlier |= {x["uuid"] for x in source.lines if isinstance(x.get("uuid"), str)}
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
