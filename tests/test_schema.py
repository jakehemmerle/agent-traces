"""Invariants from ADR 0001 and ADR 0004, checked through SQL on the migrated schema."""

from dataclasses import replace

import psycopg
import pytest
from psycopg import errors

from agent_traces.rows import (
    ROW_TYPES,
    Message,
    NormalizedRow,
    Session,
    ToolCall,
    Usage,
    session_id,
)
from support import (
    CHILD,
    CHILD_SHA,
    DEVICE,
    PARENT,
    PARENT_SHA,
    PARENT_SOURCE,
    assert_rejected,
    child_rows,
    insert,
    parent_rows,
    rebuild,
    seed,
    sha,
)

ANNOTATED_TARGET = """
    SELECT a.verdict, a.note, t.trace_id, m.content, m.parser_version, e.event
    FROM annotations AS a
    JOIN traces AS t USING (trace_id)
    JOIN raw_events AS e USING (source_sha256, line_no)
    LEFT JOIN messages AS m USING (source_sha256, line_no, block_index)
    WHERE a.annotation_id = %s
"""


def test_annotation_survives_a_reparse(db: psycopg.Connection) -> None:
    annotation_id = seed(db)

    rebuild(db, parent_rows(parser_version="2"))

    row = db.execute(ANNOTATED_TARGET, [annotation_id]).fetchone()
    assert row is not None
    verdict, note, trace_id, content, parser_version, event = row
    assert (verdict, note, trace_id) == ("fail", "Delegated too early.", PARENT)
    assert event == {"line": 2}
    assert (content, parser_version) == ("I will ask a subagent.", "2")


def test_reparse_keeps_the_child_session_linked(db: psycopg.Connection) -> None:
    seed(db)

    rebuild(db, parent_rows(parser_version="2"))

    row = db.execute(
        """
        SELECT parent.session_id, call.name
        FROM sessions AS child
        JOIN sessions AS parent ON parent.session_id = child.parent_session_id
        JOIN tool_calls AS call
            ON call.session_id = child.parent_session_id
            AND call.call_id = child.parent_tool_call_id
        WHERE child.session_id = %s
        """,
        [CHILD],
    ).fetchone()
    assert row == (PARENT, "Task")


@pytest.mark.parametrize(
    "removal",
    [
        "DELETE FROM traces WHERE trace_id = %(parent)s",
        "DELETE FROM sessions WHERE session_id = %(parent)s",
        "DELETE FROM raw_events WHERE source_sha256 = %(sha)s AND line_no = 2",
    ],
    ids=["trace", "root-session-without-rebuild", "raw-event"],
)
def test_annotation_target_cannot_be_removed(db: psycopg.Connection, removal: str) -> None:
    annotation_id = seed(db)

    assert_rejected(
        db,
        errors.ForeignKeyViolation,
        lambda conn: conn.execute(removal, {"parent": PARENT, "sha": PARENT_SHA}),
    )

    assert db.execute(ANNOTATED_TARGET, [annotation_id]).fetchone() is not None


def _same_event_key_other_values(row: NormalizedRow) -> NormalizedRow:
    """Copy ``row`` with its event key kept and the values of its other columns changed."""
    changes: dict[str, object] = {"parser_version": "other"}
    if isinstance(row, Session):
        other = session_id(DEVICE, sha("other"))
        changes |= {"session_id": other, "trace_id": other, "harness": "codex"}
    elif isinstance(row, Message):
        changes |= {"ordinal": 99, "role": "tool", "kind": "other", "content": "other"}
    elif isinstance(row, ToolCall):
        changes |= {"call_id": "toolu_other", "name": "Other", "arguments": {"other": True}}
    elif isinstance(row, Usage):
        changes |= {"input_tokens": 1, "output_tokens": 1}
    else:
        changes |= {"trigger": "manual"}
    return replace(row, **changes)


@pytest.mark.parametrize("row_type", ROW_TYPES, ids=lambda t: t.__name__)
def test_event_key_identifies_one_row_per_table(
    db: psycopg.Connection, row_type: type[NormalizedRow]
) -> None:
    seed(db)
    existing = next(row for row in parent_rows() if type(row) is row_type)

    assert_rejected(
        db,
        errors.UniqueViolation,
        lambda conn: insert(conn, _same_event_key_other_values(existing)),
    )


def test_one_event_key_can_appear_in_different_tables(db: psycopg.Connection) -> None:
    seed(db)

    shared = db.execute(
        """
        SELECT count(*) FROM messages AS m
        JOIN usage AS u USING (source_sha256, line_no, block_index)
        WHERE m.source_sha256 = %s
        """,
        [PARENT_SHA],
    ).fetchone()
    assert shared == (1,)


def test_raw_events_are_keyed_by_capture_and_line(db: psycopg.Connection) -> None:
    seed(db)

    assert_rejected(
        db,
        errors.UniqueViolation,
        lambda conn: conn.execute(
            "INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, 1, '{}')",
            [PARENT_SHA],
        ),
    )
    db.execute(
        "INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, 1, '{}')",
        [sha("another capture")],
    )
    db.commit()


@pytest.mark.parametrize("row_type", ROW_TYPES, ids=lambda t: t.__name__)
def test_every_normalized_row_resolves_to_a_raw_event(
    db: psycopg.Connection, row_type: type[NormalizedRow]
) -> None:
    seed(db)
    table = row_type.table

    unresolved = db.execute(
        f"""
        SELECT count(*) FROM {table} AS n
        LEFT JOIN raw_events AS e USING (source_sha256, line_no)
        WHERE e.source_sha256 IS NULL
        """
    ).fetchone()
    assert unresolved == (0,)

    existing = next(row for row in parent_rows() if type(row) is row_type)
    if isinstance(existing, Session):
        # One capture holds one session, so a second session needs a new capture.
        other = session_id(DEVICE, sha("x"))
        unknown = replace(
            existing, source_sha256=sha("unarchived"), session_id=other, trace_id=other
        )
    else:
        unknown = _same_event_key_other_values(replace(existing, line_no=99))
    assert_rejected(db, errors.ForeignKeyViolation, lambda conn: insert(conn, unknown))


LEDGER_INSERT = """
    INSERT INTO ledger (device_id, capture_id, stage, stage_version)
    VALUES (%s, %s, 'parse', %s)
"""
LEDGER_LOOKUP = """
    SELECT count(*) FROM ledger
    WHERE device_id = %s AND capture_id = %s AND stage = 'parse' AND stage_version = %s
"""


def test_ledger_holds_one_row_per_file_stage_and_version(db: psycopg.Connection) -> None:
    seed(db)
    capture = sha(PARENT_SOURCE + PARENT_SHA)

    assert db.execute(LEDGER_LOOKUP, [DEVICE, capture, "1"]).fetchone() == (0,)
    db.execute(LEDGER_INSERT, [DEVICE, capture, "1"])
    db.commit()
    assert db.execute(LEDGER_LOOKUP, [DEVICE, capture, "1"]).fetchone() == (1,)

    assert_rejected(
        db,
        errors.UniqueViolation,
        lambda conn: conn.execute(LEDGER_INSERT, [DEVICE, capture, "1"]),
    )

    assert db.execute(LEDGER_LOOKUP, [DEVICE, capture, "2"]).fetchone() == (0,)
    db.execute(LEDGER_INSERT, [DEVICE, capture, "2"])
    db.commit()


def test_ledger_rejects_an_unknown_file(db: psycopg.Connection) -> None:
    seed(db)

    assert_rejected(
        db,
        errors.ForeignKeyViolation,
        lambda conn: conn.execute(LEDGER_INSERT, [DEVICE, sha("no such capture"), "1"]),
    )


def test_messages_form_a_tree(db: psycopg.Connection) -> None:
    seed(db)

    path = db.execute(
        """
        WITH RECURSIVE ancestry AS (
            SELECT line_no, block_index, parent_line_no, parent_block_index
            FROM messages WHERE source_sha256 = %(sha)s AND line_no = 4 AND block_index = 0
            UNION ALL
            SELECT m.line_no, m.block_index, m.parent_line_no, m.parent_block_index
            FROM messages AS m
            JOIN ancestry AS a
                ON m.source_sha256 = %(sha)s
                AND (m.line_no, m.block_index) = (a.parent_line_no, a.parent_block_index)
        )
        SELECT line_no FROM ancestry
        """,
        {"sha": PARENT_SHA},
    ).fetchall()
    assert [line_no for (line_no,) in path] == [4, 3, 2, 1]


def _child_message(**changes: object) -> Message:
    last = child_rows()[-1]
    assert isinstance(last, Message)
    return replace(last, **{"ordinal": 2, "content": "late reply", **changes})


@pytest.mark.parametrize(
    ("message", "error"),
    [
        (
            _child_message(line_no=2, block_index=1, parent_line_no=2, parent_block_index=1),
            errors.CheckViolation,
        ),
        (
            _child_message(line_no=1, block_index=1, parent_line_no=2, parent_block_index=0),
            errors.CheckViolation,
        ),
        (
            _child_message(line_no=2, block_index=1, parent_line_no=1, parent_block_index=7),
            errors.ForeignKeyViolation,
        ),
        (
            _child_message(line_no=2, block_index=1, parent_line_no=1, parent_block_index=None),
            errors.CheckViolation,
        ),
    ],
    ids=["own-parent", "later-parent", "parent-not-in-capture", "half-parent-key"],
)
def test_message_parent_must_precede_it_in_the_same_capture(
    db: psycopg.Connection, message: Message, error: type[psycopg.Error]
) -> None:
    seed(db)

    assert_rejected(db, error, lambda conn: insert(conn, message))


def test_sessions_form_a_tree(db: psycopg.Connection) -> None:
    seed(db)

    grandchild_sha = sha("grandchild capture 1")
    db.execute(
        "INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, 1, '{}')",
        [grandchild_sha],
    )
    grandchild = f"{DEVICE}/{sha('grandchild source')}"
    insert(
        db,
        Session(
            source_sha256=grandchild_sha,
            line_no=1,
            block_index=0,
            parser_version="1",
            session_id=grandchild,
            trace_id=PARENT,
            harness="claude-code",
            parent_session_id=CHILD,
        ),
    )
    db.commit()

    path = db.execute(
        """
        WITH RECURSIVE ancestry AS (
            SELECT session_id, parent_session_id, 0 AS depth FROM sessions
            WHERE session_id = %s
            UNION ALL
            SELECT s.session_id, s.parent_session_id, a.depth + 1
            FROM sessions AS s JOIN ancestry AS a ON s.session_id = a.parent_session_id
        )
        SELECT session_id FROM ancestry ORDER BY depth
        """,
        [grandchild],
    ).fetchall()
    assert [session for (session,) in path] == [grandchild, CHILD, PARENT]


def _parent_session(**changes: object) -> Session:
    session = parent_rows()[0]
    assert isinstance(session, Session)
    return replace(session, **changes)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (
            "UPDATE sessions SET parent_session_id = session_id WHERE session_id = %(parent)s",
            errors.CheckViolation,
        ),
        (
            "UPDATE sessions SET parent_session_id = %(child)s WHERE session_id = %(parent)s",
            errors.IntegrityConstraintViolation,
        ),
        (
            "UPDATE sessions SET parent_session_id = %(missing)s WHERE session_id = %(child)s",
            errors.ForeignKeyViolation,
        ),
        (
            "UPDATE sessions SET parent_tool_call_id = 'toolu_missing'"
            " WHERE session_id = %(child)s",
            errors.ForeignKeyViolation,
        ),
        (
            "UPDATE sessions SET parent_session_id = NULL WHERE session_id = %(child)s",
            errors.CheckViolation,
        ),
    ],
    ids=[
        "own-parent",
        "cycle",
        "unknown-parent",
        "call-not-in-parent-session",
        "call-without-parent",
    ],
)
def test_session_parent_links_are_checked(
    db: psycopg.Connection, change: str, error: type[psycopg.Error]
) -> None:
    seed(db)
    params = {"parent": PARENT, "child": CHILD, "missing": f"{DEVICE}/{sha('missing')}"}

    assert_rejected(db, error, lambda conn: conn.execute(change, params))


def test_sessions_of_a_trace_are_one_lookup(db: psycopg.Connection) -> None:
    seed(db)

    sessions = db.execute(
        "SELECT session_id FROM sessions WHERE trace_id = %s ORDER BY session_id = %s DESC",
        [PARENT, PARENT],
    ).fetchall()
    assert sessions == [(PARENT,), (CHILD,)]


NEW_TRACE = """
    INSERT INTO traces
        (trace_id, session_count, message_count, tool_call_count, tool_error_count,
         compaction_count)
    VALUES (%(child)s, 1, 0, 0, 0, 0)
"""


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        (
            ["UPDATE sessions SET trace_id = %(child)s WHERE session_id = %(parent)s"],
            errors.CheckViolation,
        ),
        (
            [NEW_TRACE, "UPDATE sessions SET trace_id = %(child)s WHERE session_id = %(child)s"],
            errors.ForeignKeyViolation,
        ),
        (
            ["UPDATE sessions SET trace_id = %(missing)s WHERE session_id = %(child)s"],
            errors.ForeignKeyViolation,
        ),
    ],
    ids=["root-in-another-trace", "child-outside-parent-trace", "unknown-trace"],
)
def test_session_trace_links_are_checked(
    db: psycopg.Connection, changes: list[str], error: type[psycopg.Error]
) -> None:
    seed(db)
    params = {"parent": PARENT, "child": CHILD, "missing": f"{DEVICE}/{sha('missing')}"}

    def change(conn: psycopg.Connection) -> None:
        for statement in changes:
            conn.execute(statement, params)

    assert_rejected(db, error, change)


def test_child_session_names_the_tool_call_that_started_it(db: psycopg.Connection) -> None:
    seed(db)

    row = db.execute(
        """
        SELECT call.name, call.arguments
        FROM sessions AS child
        JOIN tool_calls AS call
            ON (call.session_id, call.call_id)
            = (child.parent_session_id, child.parent_tool_call_id)
        WHERE child.session_id = %s
        """,
        [CHILD],
    ).fetchone()
    assert row == ("Task", {"prompt": "Find the failing test."})


OUTCOME_WORDS = ("outcome", "success", "fail", "verdict", "taxonomy", "resolved", "score", "label")


def test_outcome_and_taxonomy_columns_exist_only_on_annotations(db: psycopg.Connection) -> None:
    columns = db.execute(
        """
        SELECT table_name, column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND column_name ~ %s
        """,
        ["|".join(OUTCOME_WORDS)],
    ).fetchall()

    assert {table for table, _ in columns} == {"annotations"}
    assert {column for _, column in columns} == {"verdict", "failure_mode", "taxonomy_version"}


def test_session_id_names_the_device_and_the_source(db: psycopg.Connection) -> None:
    seed(db)

    assert_rejected(
        db,
        errors.CheckViolation,
        lambda conn: insert(
            conn, _parent_session(session_id=PARENT_SOURCE, source_sha256=CHILD_SHA)
        ),
    )


def test_usage_belongs_to_a_message(db: psycopg.Connection) -> None:
    seed(db)
    orphan = Usage(
        source_sha256=PARENT_SHA, line_no=4, block_index=1, parser_version="1", input_tokens=1
    )

    assert_rejected(db, errors.ForeignKeyViolation, lambda conn: insert(conn, orphan))
