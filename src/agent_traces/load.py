"""Write a parsed trace to Postgres, and record each file in the ledger.

``load_trace`` writes one trace in one transaction:

1. The raw files and their scrubbed lines. These are keyed by content. A line
   that is already loaded gets the new scrubbed text, so a re-scrub with new
   rules replaces what an older scrub loaded.
2. The trace's sessions. It deletes every session of the trace, which cascades
   to their rows, and inserts the parsed rows. The event keys come back the
   same, so annotations and extracted labels still resolve.
3. The ``traces`` row with its counts.
4. Two ledger rows per file: the stage ``scrub`` at the version that scrubbed
   its lines, and the stage ``parse`` at the parser's version.

Loading the same trace twice leaves every table as it was after the first load.
The loader refuses a file that the scrub stage did not produce.
"""

from collections.abc import Iterable, Sequence
from dataclasses import fields

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from agent_traces.claude_code import ParsedTrace
from agent_traces.rows import NormalizedRow
from agent_traces.scrub import SCRUB_STAGE

PARSE_STAGE = "parse"


def _value(value: object) -> object:
    return Jsonb(value) if isinstance(value, dict | list) else value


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
        cur.executemany(statement, ([_value(getattr(row, c)) for c in columns] for row in rows))


def load_trace(conn: psycopg.Connection, parsed: ParsedTrace) -> None:
    """Write ``parsed`` in one transaction, replacing the trace's earlier rows."""
    unscrubbed = [f.path for f in parsed.files if f.scrub_version is None]
    if unscrubbed:
        raise ValueError(f"refusing to load files that are not scrubbed: {unscrubbed}")
    trace = parsed.trace
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO raw_files
                (device_id, capture_id, source_id, harness, relative_path, sha256, byte_length)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            [
                (
                    f.device_id,
                    f.capture_id,
                    f.source_id,
                    f.harness,
                    f.relative_path,
                    f.sha256,
                    f.byte_length,
                )
                for f in parsed.files
            ],
        )
        cur.executemany(
            """
            INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, %s, %s)
            ON CONFLICT (source_sha256, line_no) DO UPDATE SET event = excluded.event
            WHERE raw_events.event IS DISTINCT FROM excluded.event
            """,
            [(f.sha256, n, Jsonb(line)) for f in parsed.files for n, line in enumerate(f.lines, 1)],
        )
        cur.execute("DELETE FROM sessions WHERE trace_id = %s", [trace.trace_id])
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
