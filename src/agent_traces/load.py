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

Loading the same trace twice leaves every table as it was after the first load.
The loader refuses a file that the scrub stage did not produce. Discovery writes
``raw_files`` from the inventories, and the ledger's foreign key to it fails the
whole transaction for a file that discovery did not record.
"""

from collections.abc import Iterable, Sequence
from dataclasses import fields

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from agent_traces.rows import NormalizedRow
from agent_traces.scrub import SCRUB_STAGE
from agent_traces.trace import ParsedTrace

PARSE_STAGE = "parse"


# Columns of type jsonb. A value in one of them can also be a JSON string or
# number, such as a Codex tool's raw text input.
_JSON_COLUMNS = frozenset({"arguments"})


def _value(column: str, value: object) -> object:
    return Jsonb(value) if column in _JSON_COLUMNS or isinstance(value, dict | list) else value


def _insert(conn: psycopg.Connection, rows: Sequence[NormalizedRow]) -> None:
    """Insert rows of one type, one column per dataclass field."""
    if not rows:
        return
    columns = [f.name for f in fields(rows[0])]
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(rows[0].table),
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() * len(columns)),
    )
    with conn.cursor() as cur:
        cur.executemany(statement, ([_value(c, getattr(row, c)) for c in columns] for row in rows))


def load_trace(conn: psycopg.Connection, parsed: ParsedTrace) -> None:
    """Write ``parsed`` in one transaction, replacing the trace's earlier rows."""
    unscrubbed = [f.path for f in parsed.files if f.scrub_version is None]
    if unscrubbed:
        raise ValueError(f"refusing to load files that are not scrubbed: {unscrubbed}")
    trace = parsed.trace
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, %s, %s)
            ON CONFLICT (source_sha256, line_no) DO UPDATE SET event = excluded.event
            WHERE raw_events.event IS DISTINCT FROM excluded.event
            """,
            [(f.sha256, n, Jsonb(line)) for f in parsed.files for n, line in enumerate(f.lines, 1)],
        )
        cur.execute("DELETE FROM sessions WHERE trace_id = %s", [trace.trace_id])
        # A session that was the root of its own trace can join this one, as a
        # Codex subagent does when its parent's file arrives after its own.
        # Its old trace goes, with every session in it.
        joined = [s.session_id for s in parsed.sessions if s.session_id != trace.trace_id]
        cur.execute("DELETE FROM sessions WHERE trace_id = ANY(%s)", [joined])
        cur.execute("DELETE FROM traces WHERE trace_id = ANY(%s)", [joined])
        rows: Iterable[Sequence[NormalizedRow]] = (
            parsed.sessions,
            parsed.messages,
            parsed.tool_calls,
            parsed.usage,
            parsed.compactions,
        )
        for table_rows in rows:
            _insert(conn, table_rows)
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
        cur.executemany(
            """
            INSERT INTO ledger (device_id, capture_id, stage, stage_version)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            [
                (f.device_id, f.capture_id, stage, version)
                for f in parsed.files
                for stage, version in (
                    (SCRUB_STAGE, f.scrub_version),
                    (PARSE_STAGE, parsed.parser_version),
                )
            ],
        )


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
