"""Hold what Codex sessions need: turns, a thread id per session, and thread links.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-03

ADR 0009 describes the Codex mapping.

- ``messages.turn_id`` names the Codex turn that a message belongs to. Codex
  is the only harness that groups messages into turns, so a column replaces a
  turn table. It is null for every Claude Code message.
- ``sessions.harness_session_id`` is the harness's own id for the session, the
  Codex thread id. Codex writes one thread to several files when a session
  resumes, and each file is a session row. The rows of one thread share this
  value. A row whose parent has the same value continues its parent. It is null
  for every Claude Code session.
- ``codex_threads`` records each Codex thread's parent thread, read from the
  first line of one of its files. Selection groups a subagent's thread into
  its parent's trace with it, before any file of the trace is parsed.

Every new column is nullable, so this upgrade works on a database that holds
rows.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    "ALTER TABLE messages ADD COLUMN turn_id text",
    "ALTER TABLE sessions ADD COLUMN harness_session_id text",
    # One row per Codex thread on a device. parent_thread_id is the thread that
    # spawned this one as a subagent, and null for any other thread. capture_id
    # names the capture whose first line gave the row.
    """
    CREATE TABLE codex_threads (
        device_id text NOT NULL,
        thread_id text NOT NULL,
        parent_thread_id text,
        capture_id sha256_hex NOT NULL,
        PRIMARY KEY (device_id, thread_id),
        FOREIGN KEY (device_id, capture_id) REFERENCES raw_files,
        CHECK (parent_thread_id <> thread_id)
    )
    """,
]

DOWNGRADE = [
    "DROP TABLE codex_threads",
    "ALTER TABLE sessions DROP COLUMN harness_session_id",
    "ALTER TABLE messages DROP COLUMN turn_id",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
