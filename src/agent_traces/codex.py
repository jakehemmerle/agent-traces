"""Parse one Codex trace into canonical rows.

Codex writes each thread to rollout files under ``~/.codex/sessions/YYYY/MM/DD/``
and moves them to ``~/.codex/archived_sessions/`` when a thread is archived:

    rollout-<local time>-<thread id>.jsonl
    rollout-<local time>-<thread id>_<segment id>.jsonl

A finished file is compressed with Zstandard and renamed to ``.jsonl.zst``.
When a thread resumes, Codex writes a new segment file whose name adds a
segment id. ADR 0009 describes what that does to the archive. ``segment_key``
names a file by its thread id and segment id, which no rename or move changes,
and each file's session id derives from that key, not from its source id.

A trace is a root thread, its subagent threads, and all of their segment files.
``parse`` is a pure function. It reads the files together, because a subagent
session's parent link points into another file. How the lines map to rows:

- ``response_item`` lines are the model's history and give the message rows,
  one per content block. Reasoning gives one row with its summary text. A
  tool call gives a ``tool_use`` row and a ``tool_calls`` row, and a tool
  output gives a ``tool_result`` row and fills its call's result. A call and its
  output can be in two segments of one thread.
- ``event_msg`` lines repeat the history for the UI. They give no message rows,
  except ``turn_aborted``. A completed item with a call's id gives that call's
  error state, and a ``SubAgentActivity`` item names the thread that a spawn
  call started. Without such an item, the output's own text gives the error
  state where the tool writes one, and otherwise it stays null.
- ``turn_context`` and ``task_started`` lines start a turn. Every message row
  carries its turn id, and assistant rows carry the turn's model.
- ``token_usage_record`` lines, or ``token_count`` events in a file that has no
  such line, give usage. A record belongs to the model output rows since the
  previous record, and its row is keyed by the first of them. When several
  records share those rows, the last one wins. A record with no output row
  before it gives nothing.
- A ``compacted`` line gives a compaction: a boundary row, and a summary row
  when the line has a summary.
- A subagent forked from its parent's context copies the parent's history
  into its file after a second ``session_meta`` line, the parent's, up to
  ``subagent_history_start_ordinal``. Those rows set ``is_copied_context``,
  and their usage records give nothing.

Sessions: each file is one session row, and ``harness_session_id`` holds its
thread id. A session id derives from the file's segment key only, so a thread
copied to another device is the same session there (ADR 0012). A thread's
later segments continue its first one: each names the previous segment as its
parent, without a tool call. A subagent thread's first
segment names its parent thread's segment that holds the spawn call, and the
call. A thread that a person forked from another is a root of its own trace,
as a forked Claude Code session is.
"""

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent_traces.payload import decode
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
from agent_traces.trace import Line, ParsedTrace, SourceFile

# Version 2 names a session by its segment key alone, on every device (ADR 0012).
PARSER_VERSION = "2"
HARNESS = "codex"

# The raw archive's names for the Codex session trees, from the source catalog
# of the archive's client (agent-traces/catalog.go in the ws repository).
ARCHIVE_HARNESS = "codex"
SESSIONS_ROOT = "codex-sessions"
ARCHIVED_ROOT = "codex-archived_sessions"

_UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_FILE = (
    rf"rollout-[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}}T[0-9]{{2}}-[0-9]{{2}}-[0-9]{{2}}"
    rf"-({_UUID})(_{_UUID})?\.jsonl(\.zst)?"
)
# A session file's relative path under each root, as a POSIX regular
# expression that also runs in Postgres. No other path is ever fetched.
SESSION_PATHS: Mapping[str, str] = {
    SESSIONS_ROOT: rf"^[0-9]{{4}}/[0-9]{{2}}/[0-9]{{2}}/{_FILE}$",
    ARCHIVED_ROOT: rf"^{_FILE}$",
}
_NAME = re.compile(rf"(?:^|/){_FILE}$")

# The Codex versions that this parser reads: every 0.x release from 0.77 on, as
# (major, minor). Every line type and item type below was measured on files
# from 0.77 to 0.172, 63 versions that share one shape. Codex rewrites old files
# into the current shape when it compresses them, and it ships a new minor
# version every few days, so a later minor version is read with the same tables.
# The tables are the guard: an unknown line, item, role, or block type still
# fails the trace and names the version. A new major version fails until
# someone measures it (ADR 0009).
SUPPORTED_MAJOR = 0
MINIMUM_VERSION = (0, 77)

# Tools whose call starts a subagent thread.
SPAWN_TOOLS = frozenset({"spawn_agent"})

BLOCK_KINDS: Mapping[str, Kind] = {
    "input_text": Kind.TEXT,
    "output_text": Kind.TEXT,
    "input_image": Kind.IMAGE,
    # An agent_message carries its text twice, once encrypted. The row keeps
    # the block's position and no content.
    "encrypted_content": Kind.EVENT,
}

ROLES: Mapping[str, Role] = {
    "user": Role.USER,
    "assistant": Role.ASSISTANT,
    "developer": Role.SYSTEM,
    "system": Role.SYSTEM,
}

# Item types of item_completed events. None of them gives a row.
EVENT_ITEMS = frozenset(
    {
        "AgentMessage",
        "CollabAgentToolCall",
        "CommandExecution",
        "ContextCompaction",
        "EnteredReviewMode",
        "ExitedReviewMode",
        "Extension",
        "FileChange",
        "FunctionCallOutput",
        "ImageView",
        "McpToolCall",
        "Plan",
        "Reasoning",
        "SubAgentActivity",
        "UserMessage",
        "WebSearch",
    }
)

REALTIME_ITEMS = frozenset(
    {
        "transcript_segment",
        "bem_item_promoted",
        "realtime_session_started",
        "realtime_session_closed",
    }
)

# How a tool writes its exit status into its output text, for calls that have
# no completed item with their id.
_EXIT_CODE = re.compile(r"^(?:Process exited with code|Exit code:) (-?\d+)$", re.MULTILINE)


class FormatError(Exception):
    """The input does not match a Codex format that this parser knows."""


class UnknownLineType(FormatError):
    def __init__(self, path: str, line_no: int, line_type: object, harness_version: str):
        super().__init__(
            f"{path}:{line_no}: line type {line_type!r} is unknown for Codex {harness_version}"
        )
        self.line_type = line_type
        self.harness_version = harness_version


class UnknownItemType(FormatError):
    """A line's payload, item, or role has a type that this parser does not know."""

    def __init__(
        self, path: str, line_no: int, where: str, item_type: object, harness_version: str
    ):
        super().__init__(
            f"{path}:{line_no}: {where} type {item_type!r} is unknown for Codex {harness_version}"
        )
        self.where = where
        self.item_type = item_type
        self.harness_version = harness_version


class UnknownBlockType(FormatError):
    def __init__(self, path: str, line_no: int, block_type: object, harness_version: str):
        super().__init__(
            f"{path}:{line_no}: content block type {block_type!r} is unknown"
            f" for Codex {harness_version}"
        )
        self.block_type = block_type
        self.harness_version = harness_version


class UnsupportedHarnessVersion(FormatError):
    def __init__(self, path: str, harness_version: object):
        major, minor = MINIMUM_VERSION
        super().__init__(
            f"{path}: Codex version {harness_version!r} is not a {SUPPORTED_MAJOR}.x version"
            f" from {major}.{minor} on"
        )
        self.harness_version = harness_version


class MalformedTrace(FormatError):
    """The files break a rule of the format, such as a missing session_meta line."""


def segment_key(relative_path: bytes | str) -> str | None:
    """Return ``<thread id>`` or ``<thread id>_<segment id>`` from a session file's path."""
    path = (
        relative_path.decode(errors="replace")
        if isinstance(relative_path, bytes)
        else relative_path
    )
    match = _NAME.search(path)
    return None if match is None else match[1] + (match[2] or "")


def thread_of(key: str) -> str:
    return key.split("_", 1)[0]


def segment_session_id(key: str) -> str:
    """Return the session id of a segment file, the same whatever its name, root, or device.

    A thread id names one thread on every device, so the id starts with the
    harness, ``codex``, where a Claude Code session id starts with its device.
    """
    return session_id(HARNESS, hashlib.sha256(f"codex\0{key}".encode()).hexdigest())


@dataclass(frozen=True, slots=True)
class ThreadHeader:
    thread_id: str
    parent_thread_id: str | None


def _spawned_by(meta: Mapping[str, Any]) -> str | None:
    source = meta.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    return parent if isinstance(parent, str) else None


def read_header(data: bytes) -> ThreadHeader:
    """Return the thread id and the spawning thread from a payload's first line.

    The payload may be compressed. Selection calls this once per thread to
    group subagents with their parents before anything is parsed.
    """
    first = decode(data).split(b"\n", 1)[0]
    try:
        line = json.loads(first)
    except ValueError:
        raise MalformedTrace("the first line is not JSON") from None
    meta = line.get("payload") if isinstance(line, dict) else None
    if not (
        isinstance(line, dict) and line.get("type") == "session_meta" and isinstance(meta, dict)
    ):
        raise MalformedTrace("the first line is not a session_meta line")
    if not isinstance(meta.get("id"), str):
        raise MalformedTrace("the session_meta line has no thread id")
    return ThreadHeader(meta["id"], _spawned_by(meta))


def _version(value: object) -> tuple[int, int] | None:
    match = re.match(r"(\d+)\.(\d+)\.", value) if isinstance(value, str) else None
    return (int(match[1]), int(match[2])) if match else None


def _timestamp(line: Line) -> datetime | None:
    value = line.get("timestamp")
    return datetime.fromisoformat(value) if isinstance(value, str) else None


def _json_or_text(value: Any) -> Json:
    """Decode a function call's arguments, which Codex writes as a JSON string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _output_text(output: Any) -> str | None:
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        texts = [
            b["text"]
            for b in output
            if isinstance(b, dict)
            and b.get("type") == "input_text"
            and isinstance(b.get("text"), str)
        ]
        return "\n".join(texts) if texts else None
    return None


def _text_error(name: str | None, text: str | None) -> bool | None:
    """Return the error state that a tool wrote into its output text, if any."""
    if text is None:
        return None
    if name == "exec":
        if text.startswith("Script failed"):
            return True
        if text.startswith("Script completed"):
            return False
        return None
    if name == "apply_patch":
        if text.startswith("apply_patch verification failed"):
            return True
        if text.startswith("{"):
            decoded = _json_or_text(text)
            metadata = decoded.get("metadata") if isinstance(decoded, dict) else None
            code = metadata.get("exit_code") if isinstance(metadata, dict) else None
            return code != 0 if isinstance(code, int) else None
    header = text.split("\nOutput:", 1)[0]
    match = _EXIT_CODE.search(header)
    return int(match[1]) != 0 if match else None


@dataclass(slots=True)
class _Call:
    session_id: str
    sha256: str
    line_no: int
    name: str
    arguments: Json
    result_text: str | None = None
    text_error: bool | None = None
    status_error: bool | None = None


@dataclass(slots=True)
class _Segment:
    """One file of a thread, and what one pass over it collects."""

    source: SourceFile
    key: str
    session_id: str
    meta: Mapping[str, Any]
    version: str
    parser_version: str
    copied_before: int | None
    messages: list[Message] = field(default_factory=list)
    compactions: list[Compaction] = field(default_factory=list)
    # (line_no, block_index) of the first output row of each response, and its usage
    usage: list[tuple[int, Mapping[str, Any]]] = field(default_factory=list)
    pending_output: tuple[int, int] | None = None
    usage_since_output: bool = False

    @property
    def path(self) -> str:
        return self.source.path

    @property
    def thread_id(self) -> str:
        return self.meta["id"]


@dataclass(slots=True)
class _Thread:
    """The state that the segments of one thread share."""

    thread_id: str
    segments: list[_Segment]
    calls: dict[str, _Call] = field(default_factory=dict)
    # Order of the calls, as (call id or None, row) for calls without an id.
    order: list[tuple[str | None, _Call]] = field(default_factory=list)
    # item id -> whether the completed item failed
    item_errors: dict[str, bool] = field(default_factory=dict)
    # child thread id -> spawn call id
    spawned: dict[str, str] = field(default_factory=dict)
    turn_id: str | None = None
    model: str | None = None

    @property
    def parent_thread_id(self) -> str | None:
        return _spawned_by(self.segments[0].meta)


@dataclass(frozen=True, slots=True)
class _Row:
    role: Role
    kind: Kind
    content: str | None = None


class _Reader:
    """Read one segment's lines into its ``_Segment`` and its thread."""

    def __init__(self, thread: _Thread, seg: _Segment):
        self.thread = thread
        self.seg = seg
        self.usage_from_records = any(
            line.get("type") == "token_usage_record" for line in seg.source.lines
        )

    def unknown(self, line_no: int, where: str, value: object) -> UnknownItemType:
        return UnknownItemType(self.seg.path, line_no, where, value, self.seg.version)

    def copied(self, line: Line) -> bool:
        ordinal = line.get("ordinal")
        start = self.seg.copied_before
        return start is not None and isinstance(ordinal, int) and ordinal < start

    def add_rows(
        self, line_no: int, line: Line, rows: Sequence[_Row], turn_id: str | None = None
    ) -> None:
        seg = self.seg
        copied = self.copied(line)
        turn = turn_id or self.thread.turn_id
        for i, row in enumerate(rows):
            seg.messages.append(
                Message(
                    source_sha256=seg.source.sha256,
                    line_no=line_no,
                    block_index=i,
                    parser_version=seg.parser_version,
                    session_id=seg.session_id,
                    ordinal=len(seg.messages),
                    role=row.role,
                    kind=row.kind,
                    model=self.thread.model if row.role is Role.ASSISTANT else None,
                    content=row.content,
                    is_copied_context=copied,
                    occurred_at=_timestamp(line),
                    turn_id=turn,
                )
            )
        starts_response = seg.pending_output is None or seg.usage_since_output
        if not copied and rows and rows[0].role is Role.ASSISTANT and starts_response:
            seg.pending_output = (line_no, 0)
            seg.usage_since_output = False

    def add_usage(self, line: Line, usage: Any) -> None:
        seg = self.seg
        if self.copied(line) or not isinstance(usage, dict) or seg.pending_output is None:
            return
        line_no = seg.pending_output[0]
        if seg.usage and seg.usage[-1][0] == line_no:
            seg.usage[-1] = (line_no, usage)
        else:
            seg.usage.append((line_no, usage))
        seg.usage_since_output = True

    def blocks(self, line_no: int, role: Role, content: Any) -> list[_Row]:
        rows = []
        for block in content if isinstance(content, list) else []:
            block_type = block.get("type") if isinstance(block, dict) else None
            if block_type not in BLOCK_KINDS:
                raise UnknownBlockType(self.seg.path, line_no, block_type, self.seg.version)
            text = block.get("text")
            rows.append(
                _Row(role, BLOCK_KINDS[block_type], text if isinstance(text, str) else None)
            )
        return rows or [_Row(role, Kind.EMPTY)]

    def call(self, line_no: int, line: Line, call_id: Any, name: str, arguments: Json) -> None:
        self.add_rows(line_no, line, [_Row(Role.ASSISTANT, Kind.TOOL_USE)], self.turn_of(line))
        call = _Call(self.seg.session_id, self.seg.source.sha256, line_no, name, arguments)
        if isinstance(call_id, str):
            if call_id in self.thread.calls:
                raise MalformedTrace(f"{self.seg.path}:{line_no}: tool call {call_id!r} repeats")
            self.thread.calls[call_id] = call
            self.thread.order.append((call_id, call))
        else:
            self.thread.order.append((None, call))

    def turn_of(self, line: Line) -> str | None:
        payload = line.get("payload")
        meta = (
            payload.get("internal_chat_message_metadata_passthrough")
            if isinstance(payload, dict)
            else None
        )
        turn = meta.get("turn_id") if isinstance(meta, dict) else None
        return turn if isinstance(turn, str) else None

    # Line types.

    def response_item(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        kind = p.get("type")
        turn = self.turn_of(line)
        if kind == "message":
            role = p.get("role")
            if role not in ROLES:
                raise self.unknown(line_no, "message role", role)
            rows = self.blocks(line_no, ROLES[role], p.get("content"))
            self.add_rows(line_no, line, rows, turn)
        elif kind == "agent_message":
            # A message from another agent of the session, delivered to this thread.
            self.add_rows(line_no, line, self.blocks(line_no, Role.USER, p.get("content")), turn)
        elif kind == "reasoning":
            texts = []
            for block in p.get("summary") or []:
                block_type = block.get("type") if isinstance(block, dict) else None
                if block_type != "summary_text":
                    raise UnknownBlockType(self.seg.path, line_no, block_type, self.seg.version)
                texts.append(block.get("text") or "")
            for block in p.get("content") or []:
                block_type = block.get("type") if isinstance(block, dict) else None
                if block_type not in ("reasoning_text", "text"):
                    raise UnknownBlockType(self.seg.path, line_no, block_type, self.seg.version)
                texts.append(block.get("text") or "")
            content = "\n".join(texts) if texts else None
            self.add_rows(line_no, line, [_Row(Role.ASSISTANT, Kind.THINKING, content)], turn)
        elif kind == "function_call":
            self.call(
                line_no, line, p.get("call_id"), p.get("name"), _json_or_text(p.get("arguments"))
            )
        elif kind == "custom_tool_call":
            self.call(line_no, line, p.get("call_id"), p.get("name"), p.get("input"))
        elif kind == "tool_search_call":
            self.call(line_no, line, p.get("call_id"), "tool_search", p.get("arguments"))
        elif kind == "web_search_call":
            self.call(line_no, line, None, "web_search", p.get("action") or {})
            status = p.get("status")
            if status in ("completed", "failed"):
                self.thread.order[-1][1].status_error = status == "failed"
        elif kind in ("function_call_output", "custom_tool_call_output", "tool_search_output"):
            self.add_rows(line_no, line, [_Row(Role.TOOL, Kind.TOOL_RESULT)], turn)
            call = (
                self.thread.calls.get(p.get("call_id"))
                if isinstance(p.get("call_id"), str)
                else None
            )
            if call is not None:
                output = p.get("tools") if kind == "tool_search_output" else p.get("output")
                call.result_text = _output_text(output)
                call.text_error = _text_error(call.name, call.result_text)
                if call.name in SPAWN_TOOLS and isinstance(call.result_text, str):
                    agent = _json_or_text(call.result_text)
                    if isinstance(agent, dict) and isinstance(agent.get("agent_id"), str):
                        self.thread.spawned.setdefault(agent["agent_id"], p["call_id"])
        elif kind in ("additional_tools", "configuration_update"):
            self.add_rows(line_no, line, [_Row(Role.SYSTEM, Kind.EVENT)], turn)
        else:
            raise self.unknown(line_no, "response_item", kind)

    def event_msg(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        kind = p.get("type")
        if kind == "item_completed":
            item = p.get("item") if isinstance(p.get("item"), dict) else {}
            item_type = item.get("type")
            if item_type not in EVENT_ITEMS:
                raise self.unknown(line_no, "item_completed item", item_type)
            item_id = item.get("id")
            if item.get("status") in ("completed", "failed") and isinstance(item_id, str):
                self.thread.item_errors[item_id] = item["status"] == "failed"
            if item_type == "SubAgentActivity" and isinstance(item.get("agent_thread_id"), str):
                self.thread.spawned.setdefault(item["agent_thread_id"], item_id)
            if item_type == "CollabAgentToolCall":
                for child in item.get("receiver_thread_ids") or []:
                    if isinstance(child, str):
                        self.thread.spawned.setdefault(child, item_id)
        elif kind == "task_started":
            if isinstance(p.get("turn_id"), str):
                self.thread.turn_id = p["turn_id"]
        elif kind == "turn_aborted":
            reason = p.get("reason")
            turn = p.get("turn_id") if isinstance(p.get("turn_id"), str) else None
            row = _Row(Role.SYSTEM, Kind.EVENT, reason if isinstance(reason, str) else None)
            self.add_rows(line_no, line, [row], turn)
        elif kind == "token_count":
            info = p.get("info")
            if not self.usage_from_records and isinstance(info, dict):
                self.add_usage(line, info.get("last_token_usage"))
        elif kind in ("task_complete", "thread_settings_applied", "thread_goal_updated"):
            pass
        else:
            raise self.unknown(line_no, "event_msg", kind)

    def turn_context(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        if isinstance(p.get("turn_id"), str):
            self.thread.turn_id = p["turn_id"]
        if isinstance(p.get("model"), str):
            self.thread.model = p["model"]

    def token_usage_record(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        self.add_usage(line, p.get("usage"))

    def compacted(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        seg = self.seg
        summary = p.get("message")
        rows = [_Row(Role.SYSTEM, Kind.COMPACT_BOUNDARY)]
        if isinstance(summary, str) and summary:
            rows.append(_Row(Role.USER, Kind.COMPACT_SUMMARY, summary))
        self.add_rows(line_no, line, rows)
        seg.compactions.append(
            Compaction(
                source_sha256=seg.source.sha256,
                line_no=line_no,
                block_index=0,
                parser_version=seg.parser_version,
                session_id=seg.session_id,
                boundary_line_no=line_no,
                boundary_block_index=0,
                summary_line_no=line_no if len(rows) > 1 else None,
                summary_block_index=1 if len(rows) > 1 else None,
            )
        )

    def realtime_item(self, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
        kind = p.get("type")
        if kind not in REALTIME_ITEMS:
            raise self.unknown(line_no, "realtime_item", kind)
        if kind == "transcript_segment":
            # A voice transcript. The text also reaches the history as messages,
            # so the row is an event, not a text message.
            role = ROLES.get(p.get("role"), Role.SYSTEM)
            text = p.get("text")
            self.add_rows(
                line_no, line, [_Row(role, Kind.EVENT, text if isinstance(text, str) else None)]
            )


def _ignore(reader: _Reader, line_no: int, line: Line, p: Mapping[str, Any]) -> None:
    return None


# Every line type of the supported versions. _ignore means the line gives no rows.
LINE_TYPES: Mapping[str, Callable[[_Reader, int, Line, Mapping[str, Any]], None]] = {
    "session_meta": _ignore,
    "response_item": _Reader.response_item,
    "event_msg": _Reader.event_msg,
    "turn_context": _Reader.turn_context,
    "token_usage_record": _Reader.token_usage_record,
    "compacted": _Reader.compacted,
    "realtime_item": _Reader.realtime_item,
    "world_state": _ignore,
    "inter_agent_communication_metadata": _ignore,
    "retained_context": _ignore,
}


def _open(source: SourceFile, parser_version: str) -> _Segment:
    if source.harness != HARNESS:
        raise FormatError(f"{source.path}: harness {source.harness!r} is not {HARNESS!r}")
    key = segment_key(source.relative_path)
    if key is None:
        raise MalformedTrace(f"{source.path}: not a Codex session file name")
    first = source.lines[0] if source.lines else {}
    meta = first.get("payload")
    if first.get("type") != "session_meta" or not isinstance(meta, dict):
        raise MalformedTrace(f"{source.path}:1: the first line is not a session_meta line")
    if meta.get("id") != thread_of(key):
        raise MalformedTrace(f"{source.path}:1: the thread id differs from the file name's")
    version = meta.get("cli_version")
    parsed = _version(version)
    if parsed is None or parsed[0] != SUPPORTED_MAJOR or parsed < MINIMUM_VERSION:
        raise UnsupportedHarnessVersion(source.path, version)
    # A forked subagent's file holds its own session_meta line, then its
    # parent's, then the parent's history up to the start ordinal. A subagent
    # that was not forked can carry a start ordinal too, and copies nothing.
    start = meta.get("subagent_history_start_ordinal")
    second = source.lines[1] if len(source.lines) > 1 else {}
    if not (meta.get("forked_from_id") and second.get("type") == "session_meta"):
        start = None
    return _Segment(
        source=source,
        key=key,
        session_id=segment_session_id(key),
        meta=meta,
        version=version,
        parser_version=parser_version,
        copied_before=start if isinstance(start, int) else None,
    )


def _read(thread: _Thread, seg: _Segment) -> None:
    reader = _Reader(thread, seg)
    for line_no, line in enumerate(seg.source.lines, 1):
        line_type = line.get("type")
        if line_type not in LINE_TYPES:
            raise UnknownLineType(seg.path, line_no, line_type, seg.version)
        payload = line.get("payload")
        LINE_TYPES[line_type](reader, line_no, line, payload if isinstance(payload, dict) else {})


def _first_time(seg: _Segment) -> datetime | None:
    return next((t for t in map(_timestamp, seg.source.lines) if t is not None), None)


def _session(
    seg: _Segment, trace_id: str, parent_session_id: str | None, parent_call_id: str | None
) -> Session:
    times = [t for t in map(_timestamp, seg.source.lines) if t is not None]
    git = seg.meta.get("git")
    branch = git.get("branch") if isinstance(git, dict) else None
    cwd = seg.meta.get("cwd")
    return Session(
        source_sha256=seg.source.sha256,
        line_no=1,
        block_index=0,
        parser_version=seg.parser_version,
        session_id=seg.session_id,
        trace_id=trace_id,
        harness=HARNESS,
        harness_version=seg.version,
        parent_session_id=parent_session_id,
        parent_tool_call_id=parent_call_id,
        cwd=cwd if isinstance(cwd, str) else None,
        git_branch=branch if isinstance(branch, str) else None,
        started_at=min(times, default=None),
        ended_at=max(times, default=None),
        harness_session_id=seg.thread_id,
    )


def _tool_calls(thread: _Thread, parser_version: str) -> list[ToolCall]:
    rows = []
    for call_id, call in thread.order:
        is_error = thread.item_errors.get(call_id) if call_id else None
        if is_error is None:
            is_error = call.status_error if call.status_error is not None else call.text_error
        rows.append(
            ToolCall(
                source_sha256=call.sha256,
                line_no=call.line_no,
                block_index=0,
                parser_version=parser_version,
                session_id=call.session_id,
                call_id=call_id,
                name=call.name if isinstance(call.name, str) else "",
                arguments=call.arguments,
                result_text=call.result_text,
                is_error=is_error,
            )
        )
    return rows


def _number(usage: Mapping[str, Any], key: str) -> int | None:
    value = usage.get(key)
    return value if isinstance(value, int) else None


def _usage(seg: _Segment) -> list[Usage]:
    rows = []
    for line_no, usage in seg.usage:
        total_input = _number(usage, "input_tokens")
        cached = _number(usage, "cached_input_tokens")
        rows.append(
            Usage(
                source_sha256=seg.source.sha256,
                line_no=line_no,
                block_index=0,
                parser_version=seg.parser_version,
                # Codex counts cached tokens inside input_tokens. The canonical
                # input count excludes cache reads, as Claude Code's does.
                input_tokens=None if total_input is None else max(total_input - (cached or 0), 0),
                output_tokens=_number(usage, "output_tokens"),
                cache_read_tokens=cached,
                cache_write_tokens=_number(usage, "cache_write_input_tokens"),
                reasoning_tokens=_number(usage, "reasoning_output_tokens"),
            )
        )
    return rows


def parse(sources: Sequence[SourceFile], parser_version: str = PARSER_VERSION) -> ParsedTrace:
    """Parse the segment files of a root thread and of its subagent threads into one trace."""
    segments = [_open(source, parser_version) for source in sources]
    by_thread: dict[str, list[_Segment]] = {}
    for seg in segments:
        by_thread.setdefault(seg.thread_id, []).append(seg)
    threads = {}
    for thread_id, segs in by_thread.items():
        segs.sort(key=lambda s: (s.key != thread_id, _first_time(s) or datetime.max, s.key))
        if len({s.key for s in segs}) != len(segs):
            raise MalformedTrace(f"thread {thread_id!r} has two files with one segment key")
        threads[thread_id] = _Thread(thread_id, segs)

    roots = [t for t in threads.values() if t.parent_thread_id not in threads]
    if len(roots) != 1:
        raise MalformedTrace(f"a trace needs one root thread, found {len(roots)}")
    root = roots[0]

    # Parents before children, so a child's spawn call is known when it is linked.
    ordered: list[_Thread] = []
    pending = [root]
    while pending:
        thread = pending.pop(0)
        ordered.append(thread)
        pending += sorted(
            (t for t in threads.values() if t.parent_thread_id == thread.thread_id),
            key=lambda t: (_first_time(t.segments[0]) or datetime.max, t.thread_id),
        )
    if len(ordered) != len(threads):
        raise MalformedTrace("the threads' parent links form a cycle")

    for thread in ordered:
        for seg in thread.segments:
            _read(thread, seg)

    trace_id = root.segments[0].session_id
    sessions = []
    for thread in ordered:
        first = thread.segments[0]
        if thread is root:
            sessions.append(_session(first, trace_id, None, None))
        else:
            parent = threads[thread.parent_thread_id]
            call_id = parent.spawned.get(thread.thread_id)
            call = parent.calls.get(call_id) if call_id else None
            if call is None or call.name not in SPAWN_TOOLS:
                sessions.append(_session(first, trace_id, parent.segments[0].session_id, None))
            else:
                sessions.append(_session(first, trace_id, call.session_id, call_id))
        for previous, seg in zip(thread.segments, thread.segments[1:], strict=False):
            sessions.append(_session(seg, trace_id, previous.session_id, None))

    files = [seg for thread in ordered for seg in thread.segments]
    messages = [m for seg in files for m in seg.messages]
    tool_calls = [c for thread in ordered for c in _tool_calls(thread, parser_version)]
    compactions = [c for seg in files for c in seg.compactions]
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
        files=tuple(seg.source for seg in files),
        sessions=tuple(sessions),
        messages=tuple(messages),
        tool_calls=tuple(tool_calls),
        usage=tuple(u for seg in files for u in _usage(seg)),
        compactions=tuple(compactions),
    )
