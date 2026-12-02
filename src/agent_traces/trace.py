"""Types that every harness shares: a scrubbed session file, and a parsed trace.

The scrub stage returns ``SourceFile`` values, a harness parser reads them and
returns a ``ParsedTrace``, and the loader writes that. No shared stage imports
a harness module.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from agent_traces.rows import (
    Compaction,
    Message,
    Session,
    ToolCall,
    Trace,
    Usage,
    session_id,
)

type Line = Mapping[str, Any]


@dataclass(frozen=True, slots=True, kw_only=True)
class SourceFile:
    """One captured session file: the archive's identity for it, and its lines.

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
