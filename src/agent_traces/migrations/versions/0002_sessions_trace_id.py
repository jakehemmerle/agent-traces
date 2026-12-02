"""Name each session's trace, so the sessions of a trace are one lookup.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-02

A loader rebuilds a whole trace in one transaction:

    DELETE FROM sessions WHERE trace_id = ...;  -- cascades to every session's rows
    INSERT ...;

sessions.trace_id and traces.trace_id point at each other, so both foreign keys
are DEFERRABLE INITIALLY DEFERRED. A root session is its own trace, and a child
session is in its parent's trace.

The new column is NOT NULL with no default, so this upgrade fails on a database
that already holds sessions. No such database exists yet.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    """
    ALTER TABLE sessions
        ADD COLUMN trace_id text NOT NULL
            REFERENCES traces DEFERRABLE INITIALLY DEFERRED,
        ADD CONSTRAINT sessions_root_is_its_own_trace
            CHECK (parent_session_id IS NOT NULL OR trace_id = session_id),
        ADD UNIQUE (session_id, trace_id)
    """,
    """
    ALTER TABLE sessions
        ADD CONSTRAINT sessions_child_in_parent_trace
            FOREIGN KEY (parent_session_id, trace_id) REFERENCES sessions (session_id, trace_id)
            DEFERRABLE INITIALLY DEFERRED
    """,
    "CREATE INDEX sessions_trace ON sessions (trace_id)",
]

DOWNGRADE = [
    "ALTER TABLE sessions DROP COLUMN trace_id CASCADE",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
