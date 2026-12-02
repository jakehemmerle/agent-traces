"""Create the canonical schema from ADR 0001 and the ledger from ADR 0004.

Revision ID: 0001
Revises:
Create Date: 2026-12-02

Every normalized row carries parser_version and an event key: source_sha256,
line_no and block_index. Within each normalized table the event key is the
primary key, and (source_sha256, line_no) is a foreign key to raw_events.

A parser rebuilds one session in one transaction:

    DELETE FROM sessions WHERE session_id = ...;  -- cascades to the session's rows
    INSERT ...;                                   -- the same keys come back

The deletion cascades from sessions to messages, tool_calls, usage and
compactions. References that cross a session boundary, and references to rows
that a rebuild deletes and inserts again, are DEFERRABLE INITIALLY DEFERRED, so
Postgres checks them at commit, after the rows are back. Annotations point at
traces and at raw_events, which a rebuild never deletes.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # Hashes and ids from the raw archive contract are lowercase SHA-256 hex.
    """
    CREATE DOMAIN sha256_hex AS text CHECK (VALUE ~ '^[0-9a-f]{64}$')
    """,
    # One row per archived capture. capture_id depends only on source_id and the
    # payload hash, so two devices with the same file share a capture_id.
    """
    CREATE TABLE raw_files (
        device_id text NOT NULL CHECK (device_id <> ''),
        capture_id sha256_hex NOT NULL,
        source_id sha256_hex NOT NULL,
        harness text NOT NULL,
        relative_path bytea NOT NULL,
        sha256 sha256_hex NOT NULL,
        byte_length bigint NOT NULL CHECK (byte_length >= 0),
        PRIMARY KEY (device_id, capture_id)
    )
    """,
    "CREATE INDEX raw_files_source ON raw_files (device_id, source_id)",
    "CREATE INDEX raw_files_sha256 ON raw_files (sha256)",
    # Each scrubbed source line. Keyed by content, so byte-identical captures
    # share their events.
    """
    CREATE TABLE raw_events (
        source_sha256 sha256_hex NOT NULL,
        line_no integer NOT NULL CHECK (line_no >= 1),
        event jsonb NOT NULL,
        PRIMARY KEY (source_sha256, line_no)
    )
    """,
    # One session file. session_id is '<device_id>/<source_id>', which stays the
    # same across captures and rebuilds. Each session comes from exactly one
    # capture, so source_sha256 alone is unique and the event key is too.
    """
    CREATE TABLE sessions (
        session_id text PRIMARY KEY CHECK (session_id ~ '^[^/]+/[0-9a-f]{64}$'),
        source_sha256 sha256_hex NOT NULL UNIQUE,
        line_no integer NOT NULL,
        block_index integer NOT NULL CHECK (block_index >= 0),
        parser_version text NOT NULL,
        harness text NOT NULL,
        harness_version text,
        parent_session_id text,
        parent_tool_call_id text,
        cwd text,
        git_branch text,
        started_at timestamptz,
        ended_at timestamptz,
        UNIQUE (session_id, source_sha256),
        FOREIGN KEY (source_sha256, line_no) REFERENCES raw_events,
        FOREIGN KEY (parent_session_id) REFERENCES sessions
            DEFERRABLE INITIALLY DEFERRED,
        CHECK (parent_session_id <> session_id),
        CHECK (parent_tool_call_id IS NULL OR parent_session_id IS NOT NULL),
        CHECK (ended_at >= started_at)
    )
    """,
    # call_id is the harness's own id, so a child session's link to the tool
    # call that started it survives a new capture of the parent. It is nullable
    # because some formats have no call id.
    """
    CREATE TABLE tool_calls (
        source_sha256 sha256_hex NOT NULL,
        line_no integer NOT NULL,
        block_index integer NOT NULL CHECK (block_index >= 0),
        parser_version text NOT NULL,
        session_id text NOT NULL,
        call_id text,
        name text NOT NULL,
        arguments jsonb NOT NULL,
        result_text text,
        result_ref text,
        is_error boolean,
        PRIMARY KEY (source_sha256, line_no, block_index),
        UNIQUE (session_id, call_id),
        FOREIGN KEY (source_sha256, line_no) REFERENCES raw_events,
        FOREIGN KEY (session_id, source_sha256) REFERENCES sessions (session_id, source_sha256)
            ON DELETE CASCADE,
        CHECK (num_nonnulls(result_text, result_ref) <= 1)
    )
    """,
    """
    ALTER TABLE sessions
        ADD FOREIGN KEY (parent_session_id, parent_tool_call_id)
            REFERENCES tool_calls (session_id, call_id)
            DEFERRABLE INITIALLY DEFERRED
    """,
    # A parent message is in the same capture and comes strictly before its
    # child in event-key order, so the parent links cannot form a cycle.
    """
    CREATE TABLE messages (
        source_sha256 sha256_hex NOT NULL,
        line_no integer NOT NULL,
        block_index integer NOT NULL CHECK (block_index >= 0),
        parser_version text NOT NULL,
        session_id text NOT NULL,
        ordinal integer NOT NULL CHECK (ordinal >= 0),
        parent_line_no integer,
        parent_block_index integer,
        role text NOT NULL,
        kind text NOT NULL,
        model text,
        content text,
        is_copied_context boolean NOT NULL,
        occurred_at timestamptz,
        PRIMARY KEY (source_sha256, line_no, block_index),
        UNIQUE (session_id, ordinal),
        FOREIGN KEY (source_sha256, line_no) REFERENCES raw_events,
        FOREIGN KEY (session_id, source_sha256) REFERENCES sessions (session_id, source_sha256)
            ON DELETE CASCADE,
        FOREIGN KEY (source_sha256, parent_line_no, parent_block_index) REFERENCES messages
            DEFERRABLE INITIALLY DEFERRED,
        CHECK ((parent_line_no IS NULL) = (parent_block_index IS NULL)),
        CHECK ((parent_line_no, parent_block_index) < (line_no, block_index))
    )
    """,
    # Usage belongs to one message and shares that message's event key.
    """
    CREATE TABLE usage (
        source_sha256 sha256_hex NOT NULL,
        line_no integer NOT NULL,
        block_index integer NOT NULL,
        parser_version text NOT NULL,
        input_tokens integer CHECK (input_tokens >= 0),
        output_tokens integer CHECK (output_tokens >= 0),
        cache_read_tokens integer CHECK (cache_read_tokens >= 0),
        cache_write_tokens integer CHECK (cache_write_tokens >= 0),
        reasoning_tokens integer CHECK (reasoning_tokens >= 0),
        PRIMARY KEY (source_sha256, line_no, block_index),
        FOREIGN KEY (source_sha256, line_no, block_index) REFERENCES messages
            ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE compactions (
        source_sha256 sha256_hex NOT NULL,
        line_no integer NOT NULL,
        block_index integer NOT NULL CHECK (block_index >= 0),
        parser_version text NOT NULL,
        session_id text NOT NULL,
        trigger text,
        boundary_line_no integer NOT NULL,
        boundary_block_index integer NOT NULL,
        summary_line_no integer,
        summary_block_index integer,
        PRIMARY KEY (source_sha256, line_no, block_index),
        FOREIGN KEY (source_sha256, line_no) REFERENCES raw_events,
        FOREIGN KEY (session_id, source_sha256) REFERENCES sessions (session_id, source_sha256)
            ON DELETE CASCADE,
        FOREIGN KEY (source_sha256, boundary_line_no, boundary_block_index) REFERENCES messages
            DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY (source_sha256, summary_line_no, summary_block_index) REFERENCES messages
            DEFERRABLE INITIALLY DEFERRED,
        CHECK ((summary_line_no IS NULL) = (summary_block_index IS NULL))
    )
    """,
    # A trace is named after its root session. md5 here only spreads traces
    # evenly for sampling. It is not a security boundary.
    """
    CREATE TABLE traces (
        trace_id text PRIMARY KEY REFERENCES sessions (session_id)
            DEFERRABLE INITIALLY DEFERRED,
        sample_key text NOT NULL GENERATED ALWAYS AS (md5(trace_id)) STORED,
        session_count integer NOT NULL CHECK (session_count >= 1),
        message_count integer NOT NULL CHECK (message_count >= 0),
        tool_call_count integer NOT NULL CHECK (tool_call_count >= 0),
        tool_error_count integer NOT NULL CHECK (tool_error_count >= 0),
        compaction_count integer NOT NULL CHECK (compaction_count >= 0)
    )
    """,
    "CREATE INDEX traces_sample_key ON traces (sample_key)",
    # Annotations are not rebuilt, so a generated id is safe here. The optional
    # event points at raw_events, which a parse never deletes.
    """
    CREATE TABLE annotations (
        annotation_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        trace_id text NOT NULL REFERENCES traces DEFERRABLE INITIALLY DEFERRED,
        source_sha256 sha256_hex,
        line_no integer,
        block_index integer CHECK (block_index >= 0),
        verdict text NOT NULL CHECK (verdict IN ('pass', 'fail', 'defer')),
        note text,
        failure_mode text,
        taxonomy_version text,
        reviewer text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        FOREIGN KEY (source_sha256, line_no) REFERENCES raw_events,
        CHECK (num_nulls(source_sha256, line_no, block_index) IN (0, 3)),
        CHECK (failure_mode IS NULL OR taxonomy_version IS NOT NULL)
    )
    """,
    "CREATE INDEX annotations_trace ON annotations (trace_id)",
    "CREATE INDEX annotations_event ON annotations (source_sha256, line_no, block_index)",
    # One row per capture, stage and stage version. A stage runs for a capture
    # when no row exists for its current version.
    """
    CREATE TABLE ledger (
        device_id text NOT NULL,
        capture_id sha256_hex NOT NULL,
        stage text NOT NULL,
        stage_version text NOT NULL,
        completed_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (device_id, capture_id, stage, stage_version),
        FOREIGN KEY (device_id, capture_id) REFERENCES raw_files
    )
    """,
    # A session's parent links must not lead back to the session. Messages get
    # the same guarantee from their ordering check. The trigger leaves a session
    # that names itself as its parent to the CHECK on sessions.
    """
    CREATE FUNCTION sessions_reject_cycle() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.parent_session_id <> NEW.session_id AND EXISTS (
            WITH RECURSIVE ancestors (session_id) AS (
                SELECT NEW.parent_session_id
                UNION
                SELECT s.parent_session_id
                FROM sessions AS s
                JOIN ancestors AS a ON s.session_id = a.session_id
                WHERE s.parent_session_id IS NOT NULL
            )
            SELECT FROM ancestors WHERE session_id = NEW.session_id
        ) THEN
            RAISE EXCEPTION 'session % would be its own ancestor', NEW.session_id
                USING ERRCODE = 'integrity_constraint_violation';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    """
    CREATE TRIGGER sessions_reject_cycle
        BEFORE INSERT OR UPDATE OF parent_session_id ON sessions
        FOR EACH ROW EXECUTE FUNCTION sessions_reject_cycle()
    """,
]

DOWNGRADE = [
    """
    DROP TABLE ledger, annotations, traces, compactions, usage, messages, tool_calls,
        sessions, raw_events, raw_files
    """,
    "DROP FUNCTION sessions_reject_cycle()",
    "DROP DOMAIN sha256_hex",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
