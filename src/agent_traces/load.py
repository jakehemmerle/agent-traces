"""Write a parsed trace to Postgres, and record each file in the ledger.

``load_trace`` writes one trace in one transaction:

1. The scrubbed lines of each file. These are keyed by content. A line that is
   already loaded gets the new scrubbed text, so a re-scrub with new rules
   replaces what an older scrub loaded.
2. The trace's sessions. It deletes every session of the trace, which cascades
   to their rows, and inserts the parsed rows. A trace rooted at one of the
   parsed sessions that is not the root is deleted too, because that session
   now belongs to this trace. The event keys come back the
   same, so annotations and extracted labels still resolve.
3. The ``traces`` row with its counts.
4. Two ledger rows per file: the stage ``scrub`` at the version that scrubbed
   its lines, and the stage ``parse`` at the parser's version.
5. One ``capture_sessions`` row per file and per copy, naming the session that
   holds the capture's content.

A file's bytes belong to one session at most, because the event key starts
with their hash (ADR 0012). If another trace's session already holds a file's
bytes, the file is a copy: its session is left out, and its capture gets a
``copy`` ledger row and a ``capture_sessions`` row for the other session. A
trace whose every file is a copy is a duplicate, and nothing of it is loaded.
A copy that the trace needs, because it is the root or another session's
parent while the rest of the trace is not a copy, fails the trace with
``SharedContent``. The caller can also name copies on other devices of each
file (``copies``), which get the same rows.

Loading the same trace twice leaves every table as it was after the first load.
The loader refuses a file that the scrub stage did not produce. Discovery writes
``raw_files`` from the inventories, and the ledger's foreign key to it fails the
whole transaction for a file that discovery did not record.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields, replace

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from agent_traces.rows import NormalizedRow, Trace
from agent_traces.scrub import SCRUB_STAGE
from agent_traces.trace import ParsedTrace

PARSE_STAGE = "parse"
# A capture whose content another capture's session holds, at the parser version.
COPY_STAGE = "copy"
# A capture whose trace the run refused for its size, at the refusal version.
TOO_LARGE_STAGE = "too_large"

# (device id, capture id)
type CaptureKey = tuple[str, str]


class SharedContent(Exception):
    """A session that a trace needs holds the same bytes as a session of another trace."""


# Columns of type jsonb. A value in one of them can also be a JSON string or
# number, such as a Codex tool's raw text input.
_JSON_COLUMNS = frozenset({"arguments"})


def _value(column: str, value: object) -> object:
    return Jsonb(value) if column in _JSON_COLUMNS or isinstance(value, dict | list) else value


def _insert(cur: psycopg.Cursor, rows: Sequence[NormalizedRow]) -> None:
    """Insert rows of one type, one column per dataclass field."""
    if not rows:
        return
    columns = [f.name for f in fields(rows[0])]
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(rows[0].table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    cur.executemany(statement, ([_value(c, getattr(row, c)) for c in columns] for row in rows))


def _without_copies(parsed: ParsedTrace, owned: Mapping[str, str]) -> ParsedTrace | None:
    """Return ``parsed`` without the sessions whose bytes ``owned`` names.

    Return None if every session is left out. Raise ``SharedContent`` if a
    session that stays needs one that is left out.
    """
    dropped = {s.session_id for s in parsed.sessions if s.source_sha256 in owned}
    if not dropped:
        return parsed
    if len(dropped) == len(parsed.sessions):
        return None
    trace_id = parsed.trace.trace_id
    needed = {s.parent_session_id for s in parsed.sessions if s.session_id not in dropped}
    if trace_id in dropped or needed & dropped:
        raise SharedContent(f"trace {trace_id} needs a session that another trace holds")
    shas = {f.sha256 for f in parsed.files if f.sha256 in owned}
    sessions = tuple(s for s in parsed.sessions if s.session_id not in dropped)
    messages = tuple(m for m in parsed.messages if m.session_id not in dropped)
    tool_calls = tuple(c for c in parsed.tool_calls if c.session_id not in dropped)
    compactions = tuple(c for c in parsed.compactions if c.session_id not in dropped)
    return replace(
        parsed,
        trace=Trace(
            trace_id=trace_id,
            session_count=len(sessions),
            message_count=len(messages),
            tool_call_count=len(tool_calls),
            tool_error_count=sum(c.is_error is True for c in tool_calls),
            compaction_count=len(compactions),
        ),
        files=tuple(f for f in parsed.files if f.sha256 not in shas),
        sessions=sessions,
        messages=messages,
        tool_calls=tool_calls,
        usage=tuple(u for u in parsed.usage if u.source_sha256 not in shas),
        compactions=compactions,
    )


def load_trace(
    conn: psycopg.Connection,
    parsed: ParsedTrace,
    copies: Mapping[str, Sequence[CaptureKey]] | None = None,
) -> bool:
    """Write ``parsed`` in one transaction, replacing the trace's earlier rows.

    ``copies`` maps a file's SHA-256 to other captures whose content the file
    holds, such as the same Codex file on other devices. Return False if every
    file was a copy of another trace's, so that nothing was loaded.
    """
    unscrubbed = [f.path for f in parsed.files if f.scrub_version is None]
    if unscrubbed:
        raise ValueError(f"refusing to load files that are not scrubbed: {unscrubbed}")
    copies = copies or {}
    trace_id = parsed.trace.trace_id
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("DELETE FROM sessions WHERE trace_id = %s", [trace_id])
        # A session that was the root of its own trace can join this one, as a
        # Codex subagent does when its parent's file arrives after its own.
        # Its old trace goes, with every session in it.
        joined = [s.session_id for s in parsed.sessions if s.session_id != trace_id]
        cur.execute("DELETE FROM sessions WHERE trace_id = ANY(%s)", [joined])
        cur.execute("DELETE FROM traces WHERE trace_id = ANY(%s)", [joined])
        # Any session that still holds one of the files' bytes is another trace's.
        owned: dict[str, str] = dict(
            cur.execute(
                "SELECT source_sha256, session_id FROM sessions WHERE source_sha256 = ANY(%s)",
                [[f.sha256 for f in parsed.files]],
            ).fetchall()
        )
        kept = _without_copies(parsed, owned)
        if kept is None:
            cur.execute("DELETE FROM traces WHERE trace_id = %s", [trace_id])
        else:
            _write_rows(cur, kept)
        session_of = {s.source_sha256: s.session_id for s in parsed.sessions} | owned
        holders = [
            (*capture, session_of[f.sha256])
            for f in parsed.files
            if f.sha256 in session_of
            for capture in ((f.device_id, f.capture_id), *copies.get(f.sha256, ()))
        ]
        cur.executemany(
            """
            INSERT INTO capture_sessions (device_id, capture_id, session_id) VALUES (%s, %s, %s)
            ON CONFLICT (device_id, capture_id) DO UPDATE SET session_id = excluded.session_id
            WHERE capture_sessions.session_id <> excluded.session_id
            """,
            holders,
        )
        loaded = kept.files if kept is not None else ()
        loaded_shas = {f.sha256 for f in loaded}
        settled = [
            (f.device_id, f.capture_id, stage, version)
            for f in loaded
            for stage, version in (
                (SCRUB_STAGE, f.scrub_version),
                (PARSE_STAGE, parsed.parser_version),
            )
        ]
        settled += [
            (*capture, COPY_STAGE, parsed.parser_version)
            for f in parsed.files
            for capture in (
                *(() if f.sha256 in loaded_shas else ((f.device_id, f.capture_id),)),
                *copies.get(f.sha256, ()),
            )
        ]
        _record(cur, settled)
    return kept is not None


def _write_rows(cur: psycopg.Cursor, parsed: ParsedTrace) -> None:
    """Insert the trace's lines, sessions, rows, and ``traces`` row."""
    trace = parsed.trace
    cur.executemany(
        """
        INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, %s, %s)
        ON CONFLICT (source_sha256, line_no) DO UPDATE SET event = excluded.event
        WHERE raw_events.event IS DISTINCT FROM excluded.event
        """,
        [(f.sha256, n, Jsonb(line)) for f in parsed.files for n, line in enumerate(f.lines, 1)],
    )
    rows: Iterable[Sequence[NormalizedRow]] = (
        parsed.sessions,
        parsed.messages,
        parsed.tool_calls,
        parsed.usage,
        parsed.compactions,
    )
    for table_rows in rows:
        _insert(cur, table_rows)
    cur.execute(
        """
        INSERT INTO traces
            (trace_id, session_count, message_count, tool_call_count, tool_error_count,
             compaction_count)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (trace_id) DO UPDATE SET
            session_count = excluded.session_count,
            message_count = excluded.message_count,
            tool_call_count = excluded.tool_call_count,
            tool_error_count = excluded.tool_error_count,
            compaction_count = excluded.compaction_count
        """,
        [
            trace.trace_id,
            trace.session_count,
            trace.message_count,
            trace.tool_call_count,
            trace.tool_error_count,
            trace.compaction_count,
        ],
    )


def _record(cur: psycopg.Cursor, rows: Sequence[tuple[str, str, str, str | None]]) -> None:
    cur.executemany(
        """
        INSERT INTO ledger (device_id, capture_id, stage, stage_version)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        rows,
    )


def record_too_large(
    conn: psycopg.Connection, captures: Iterable[CaptureKey], version: str
) -> None:
    """Record that the run refused the trace of ``captures`` for its size, at ``version``."""
    with conn.transaction(), conn.cursor() as cur:
        _record(cur, [(*capture, TOO_LARGE_STAGE, version) for capture in captures])


def needs_stage(
    conn: psycopg.Connection, device_id: str, capture_id: str, stage: str, stage_version: str
) -> bool:
    """Return whether the capture has no ledger row for ``stage`` at ``stage_version``."""
    row = conn.execute(
        """
        SELECT NOT EXISTS (
            SELECT FROM ledger
            WHERE device_id = %s AND capture_id = %s AND stage = %s AND stage_version = %s
        )
        """,
        [device_id, capture_id, stage, stage_version],
    ).fetchone()
    assert row is not None
    return row[0]
