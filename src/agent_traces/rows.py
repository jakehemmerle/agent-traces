"""Rows that a parser returns, one type per normalized table.

These are plain frozen dataclasses with no database dependency. Field names
equal the column names that the migrations in ``agent_traces/migrations/versions/``
create, and a test checks that the two agree.

Every row carries ``parser_version`` and the event key: ``source_sha256`` (the
capture's payload hash), ``line_no`` (1-based line in the capture), and
``block_index`` (0-based content block within that line, 0 for a row that comes
from the whole line).
"""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import ClassVar

type Json = dict[str, Json] | list[Json] | str | int | float | bool | None


def session_id(device_id: str, source_id: str) -> str:
    """Return the stable id of the session file ``source_id`` on ``device_id``."""
    return f"{device_id}/{source_id}"


class Role(StrEnum):
    """Who a message comes from. Every parser maps its format onto these values."""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class Kind(StrEnum):
    """What a message holds. Every parser maps its format onto these values."""

    TEXT = "text"
    THINKING = "thinking"
    IMAGE = "image"
    DOCUMENT = "document"
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    ATTACHMENT = "attachment"
    EVENT = "event"
    COMPACT_BOUNDARY = "compact_boundary"
    COMPACT_SUMMARY = "compact_summary"
    EMPTY = "empty"


@dataclass(frozen=True, slots=True, kw_only=True)
class NormalizedRow:
    table: ClassVar[str]

    source_sha256: str
    line_no: int
    block_index: int
    parser_version: str


@dataclass(frozen=True, slots=True, kw_only=True)
class Session(NormalizedRow):
    table: ClassVar[str] = "sessions"

    session_id: str
    trace_id: str
    harness: str
    harness_version: str | None = None
    parent_session_id: str | None = None
    parent_tool_call_id: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    # The harness's own id for the session, such as a Codex thread id.
    harness_session_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Message(NormalizedRow):
    table: ClassVar[str] = "messages"

    session_id: str
    ordinal: int
    role: str
    kind: str
    is_copied_context: bool
    parent_line_no: int | None = None
    parent_block_index: int | None = None
    model: str | None = None
    content: str | None = None
    occurred_at: datetime | None = None
    # The turn that the message belongs to, for a harness that has turns.
    turn_id: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall(NormalizedRow):
    table: ClassVar[str] = "tool_calls"

    session_id: str
    call_id: str | None
    name: str
    arguments: Json
    result_text: str | None = None
    result_ref: str | None = None
    is_error: bool | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Usage(NormalizedRow):
    """Token counts for the message with the same event key."""

    table: ClassVar[str] = "usage"

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Compaction(NormalizedRow):
    table: ClassVar[str] = "compactions"

    session_id: str
    boundary_line_no: int
    boundary_block_index: int
    trigger: str | None = None
    summary_line_no: int | None = None
    summary_block_index: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Trace:
    """The ``traces`` row for one root session and its descendants.

    It has no event key, and the database generates ``sample_key``.
    """

    trace_id: str
    session_count: int
    message_count: int
    tool_call_count: int
    tool_error_count: int
    compaction_count: int


ROW_TYPES: tuple[type[NormalizedRow], ...] = (Session, Message, ToolCall, Usage, Compaction)
