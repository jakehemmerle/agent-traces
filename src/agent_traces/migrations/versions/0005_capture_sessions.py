"""Record which captures each session stands for, and name Codex sessions without a device.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-03

ADR 0012 describes the change.

- ``capture_sessions`` maps a capture to the session that holds its content:
  the session loaded from it, or the session that a copy of it on another
  device, or in another trace, was loaded as. "Which devices held this
  session" is then one lookup. It has no foreign key to ``sessions``, because
  the loader deletes and inserts sessions, and a row must survive that. The
  upgrade fills it for the Claude Code sessions that exist.
- Codex parser version 2 names a session ``codex/<hash of its segment key>``,
  the same on every device. The sessions that version 1 loaded under
  ``<device>/<hash>`` are deleted with their traces and rows, so that version 2
  can load the same content. Their ledger rows stay, at version 1. The upgrade
  stops if an annotation points at one of those traces.
- Five foreign keys get an index on their referencing columns. Without one,
  Postgres scans for every row that a delete removes: every tool call scanned
  ``sessions``, and every message scanned ``compactions`` and the messages of
  its file. The loader deletes a trace's rows before it loads the trace again,
  so this made each reload, and this upgrade's delete, slow.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = {
    "sessions_parent_call": "sessions (parent_session_id, parent_tool_call_id)",
    "messages_parent": "messages (source_sha256, parent_line_no, parent_block_index)",
    "compactions_session": "compactions (session_id, source_sha256)",
    "compactions_boundary": "compactions (source_sha256, boundary_line_no, boundary_block_index)",
    "compactions_summary": "compactions (source_sha256, summary_line_no, summary_block_index)",
}

UPGRADE = [
    *(f"CREATE INDEX {name} ON {target}" for name, target in INDEXES.items()),
    """
    CREATE TABLE capture_sessions (
        device_id text NOT NULL,
        capture_id sha256_hex NOT NULL,
        session_id text NOT NULL,
        PRIMARY KEY (device_id, capture_id),
        FOREIGN KEY (device_id, capture_id) REFERENCES raw_files
    )
    """,
    "CREATE INDEX capture_sessions_session ON capture_sessions (session_id)",
    # A Claude Code session id is '<device>/<source id>', and the session holds
    # one capture of that source: the one with its hash.
    """
    INSERT INTO capture_sessions (device_id, capture_id, session_id)
    SELECT r.device_id, r.capture_id, s.session_id
    FROM sessions AS s
    JOIN raw_files AS r
        ON (r.device_id, r.source_id, r.sha256)
        = (split_part(s.session_id, '/', 1), split_part(s.session_id, '/', 2), s.source_sha256)
    WHERE s.harness = 'claude-code'
    ON CONFLICT DO NOTHING
    """,
    """
    DO $$
    BEGIN
        IF EXISTS (
            SELECT FROM annotations AS a
            JOIN sessions AS s ON s.session_id = a.trace_id
            WHERE s.harness = 'codex' AND s.session_id !~ '^codex/'
        ) THEN
            RAISE EXCEPTION 'an annotation points at a Codex trace that version 1 loaded';
        END IF;
    END
    $$
    """,
    """
    DELETE FROM traces
    WHERE trace_id IN (
        SELECT session_id FROM sessions WHERE harness = 'codex' AND session_id !~ '^codex/'
    )
    """,
    "DELETE FROM sessions WHERE harness = 'codex' AND session_id !~ '^codex/'",
]

DOWNGRADE = [
    # Version 1 names Codex sessions by device. Remove what version 2 loaded and
    # every Codex parse row, so that version 1 loads its traces again.
    "DELETE FROM traces WHERE trace_id ~ '^codex/'",
    "DELETE FROM sessions WHERE session_id ~ '^codex/'",
    """
    DELETE FROM ledger AS l
    USING raw_files AS r
    WHERE (l.device_id, l.capture_id) = (r.device_id, r.capture_id)
        AND r.harness = 'codex' AND l.stage = 'parse'
    """,
    "DELETE FROM ledger WHERE stage IN ('copy', 'too_large')",
    "DROP TABLE capture_sessions",
    *(f"DROP INDEX {name}" for name in INDEXES),
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
