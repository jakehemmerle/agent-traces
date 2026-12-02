"""Choose the Claude Code traces to process from the captures in raw_files.

Only Claude Code session files are parsed: files under the archive's
``claude-projects`` root whose relative path is a main session file or one of
its subagent files (``claude_code.SESSION_PATH``). The payloads of every other
capture are never fetched. ADR 0003 says that the archive holds databases with
login tables, so this rule keeps them out of every later stage.

A trace is one main file plus its subagent files, grouped by device and by the
session id in the path. Each member contributes its newest capture, by capture
time, with the later inventory position as the tie-break. A trace needs work
when any member's newest capture lacks a ledger row for ``scrub`` at the
current scrub version or for ``parse`` at the current parser version.
"""

from dataclasses import dataclass
from itertools import groupby

import psycopg

from agent_traces.claude_code import ARCHIVE_HARNESS, ARCHIVE_ROOT, SESSION_PATH
from agent_traces.load import PARSE_STAGE
from agent_traces.scrub import SCRUB_STAGE


@dataclass(frozen=True, slots=True, kw_only=True)
class Member:
    """The newest capture of one file of a trace."""

    source_id: str
    capture_id: str
    relative_path: bytes
    sha256: str
    byte_length: int


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectedTrace:
    device_id: str
    session: str
    pending: bool
    members: tuple[Member, ...]

    @property
    def name(self) -> str:
        """Return a name for logs: the device and the session id from the path."""
        return f"{self.device_id}/{self.session}"


# encode(..., 'escape') turns a bytea path into text without failing on bytes
# that are not UTF-8. Those become octal escapes, which hold no "/", so the
# path shape matches the same way.
_QUERY = """
WITH newest AS (
    SELECT DISTINCT ON (device_id, source_id)
        device_id, source_id, capture_id, relative_path, sha256, byte_length,
        substring(encode(relative_path, 'escape') FROM %(shape)s) AS session
    FROM raw_files
    WHERE harness = %(harness)s AND root_id = %(root)s
        AND encode(relative_path, 'escape') ~ %(shape)s
    ORDER BY device_id, source_id,
        captured_at DESC, inventory_sequence DESC, inventory_line DESC
)
SELECT
    n.device_id,
    n.session,
    bool_or(scrubbed.capture_id IS NULL OR parsed.capture_id IS NULL)
        OVER (PARTITION BY n.device_id, n.session),
    n.source_id,
    n.capture_id,
    n.relative_path,
    n.sha256,
    n.byte_length
FROM newest AS n
LEFT JOIN ledger AS scrubbed
    ON (scrubbed.device_id, scrubbed.capture_id, scrubbed.stage, scrubbed.stage_version)
    = (n.device_id, n.capture_id, %(scrub_stage)s, %(scrub_version)s)
LEFT JOIN ledger AS parsed
    ON (parsed.device_id, parsed.capture_id, parsed.stage, parsed.stage_version)
    = (n.device_id, n.capture_id, %(parse_stage)s, %(parser_version)s)
ORDER BY n.device_id, n.session, n.relative_path
"""


def select_traces(
    conn: psycopg.Connection, scrub_version: str, parser_version: str
) -> list[SelectedTrace]:
    """Return every Claude Code trace in raw_files, and whether it needs work.

    The query returns one row per member, and every row of a trace carries the
    trace's ``pending`` flag.
    """
    rows = conn.execute(
        _QUERY,
        {
            "shape": SESSION_PATH,
            "harness": ARCHIVE_HARNESS,
            "root": ARCHIVE_ROOT,
            "scrub_stage": SCRUB_STAGE,
            "scrub_version": scrub_version,
            "parse_stage": PARSE_STAGE,
            "parser_version": parser_version,
        },
    ).fetchall()
    traces = []
    for (device_id, session, pending), members in groupby(rows, key=lambda r: r[:3]):
        traces.append(
            SelectedTrace(
                device_id=device_id,
                session=session,
                pending=pending,
                members=tuple(
                    Member(
                        source_id=source_id,
                        capture_id=capture_id,
                        relative_path=relative_path,
                        sha256=sha256,
                        byte_length=byte_length,
                    )
                    for *_, source_id, capture_id, relative_path, sha256, byte_length in members
                ),
            )
        )
    return traces
