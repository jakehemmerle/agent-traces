"""Helpers and seed data for the tests that run against a migrated database."""

import base64
import functools
import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import obstore
import psycopg
import pytest
from obstore.store import LocalStore
from psycopg import sql
from psycopg.types.json import Jsonb

from agent_traces import inventory
from agent_traces.claude_code import HARNESS
from agent_traces.rows import (
    Compaction,
    Message,
    NormalizedRow,
    Session,
    ToolCall,
    Usage,
    session_id,
)
from agent_traces.scrub import Capture, ScrubbedTrace, scrub
from agent_traces.trace import SourceFile

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "claude-code"
# Every Claude Code fixture. The tests of the parser and the loader read them all.
ALL_FIXTURE_NAMES = ("compaction", "fork", "late-types", "progress", "subagent", "v2-0")
# The fixtures that the tests of the whole flow load, whose counts they spell out.
FIXTURE_NAMES = ("compaction", "fork", "subagent")
FIXTURE_DEVICE = "test-device"


def database_url(server_url: str, dbname: str) -> str:
    """Return ``server_url`` with its database name replaced by ``dbname``."""
    return urlunsplit(urlsplit(server_url)._replace(path=f"/{dbname}"))


def alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run the Alembic command line against ``url`` the way a deployment does."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"alembic {' '.join(args)} failed:\n{result.stderr}", pytrace=False)
    return result


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def insert(conn: psycopg.Connection, row: NormalizedRow) -> None:
    """Insert ``row`` into its table, one column per dataclass field."""
    values = {}
    for field in fields(row):
        value = getattr(row, field.name)
        values[field.name] = Jsonb(value) if isinstance(value, dict | list) else value
    conn.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(row.table),
            sql.SQL(", ").join(map(sql.Identifier, values)),
            sql.SQL(", ").join(sql.Placeholder() * len(values)),
        ),
        list(values.values()),
    )


def assert_rejected(
    conn: psycopg.Connection,
    error: type[psycopg.Error],
    change: Callable[[psycopg.Connection], object],
) -> None:
    """Assert that Postgres rejects ``change`` by the time it commits.

    Deferred constraints fail at commit, immediate ones at the statement, so the
    check commits inside the ``raises`` block.
    """
    with pytest.raises(error):
        change(conn)
        conn.commit()
    conn.rollback()


DEVICE = "mbp"
PARENT_SOURCE = sha("claude-code/projects/demo/parent.jsonl")
CHILD_SOURCE = sha("claude-code/projects/demo/parent/subagents/agent-1.jsonl")
PARENT_SHA = sha("parent capture 1")
CHILD_SHA = sha("child capture 1")
PARENT = session_id(DEVICE, PARENT_SOURCE)
CHILD = session_id(DEVICE, CHILD_SOURCE)
RAW_LINES = {PARENT_SHA: 4, CHILD_SHA: 2}
SPAWN_CALL = "toolu_spawn"
CAPTURED_AT = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)


def parent_rows(parser_version: str = "1") -> list[NormalizedRow]:
    """Rows a parser returns for the parent session, in insertion order."""
    key = {"source_sha256": PARENT_SHA, "parser_version": parser_version}
    return [
        Session(
            **key,
            line_no=1,
            block_index=0,
            session_id=PARENT,
            trace_id=PARENT,
            harness="claude-code",
        ),
        Message(
            **key,
            line_no=1,
            block_index=0,
            session_id=PARENT,
            ordinal=0,
            role="user",
            kind="text",
            is_copied_context=False,
            content="Fix the failing test.",
        ),
        Message(
            **key,
            line_no=2,
            block_index=0,
            session_id=PARENT,
            ordinal=1,
            parent_line_no=1,
            parent_block_index=0,
            role="assistant",
            kind="text",
            is_copied_context=False,
            model="model-a",
            content="I will ask a subagent.",
        ),
        ToolCall(
            **key,
            line_no=2,
            block_index=1,
            session_id=PARENT,
            call_id=SPAWN_CALL,
            name="Task",
            arguments={"prompt": "Find the failing test."},
            result_text="Found it.",
            is_error=False,
        ),
        Usage(**key, line_no=2, block_index=0, input_tokens=120, output_tokens=30),
        Message(
            **key,
            line_no=3,
            block_index=0,
            session_id=PARENT,
            ordinal=2,
            parent_line_no=2,
            parent_block_index=0,
            role="system",
            kind="compact_boundary",
            is_copied_context=False,
        ),
        Message(
            **key,
            line_no=4,
            block_index=0,
            session_id=PARENT,
            ordinal=3,
            parent_line_no=3,
            parent_block_index=0,
            role="user",
            kind="summary",
            is_copied_context=False,
            content="Summary of the work so far.",
        ),
        Compaction(
            **key,
            line_no=3,
            block_index=0,
            session_id=PARENT,
            trigger="auto",
            boundary_line_no=3,
            boundary_block_index=0,
            summary_line_no=4,
            summary_block_index=0,
        ),
    ]


def child_rows(parser_version: str = "1") -> list[NormalizedRow]:
    """Rows a parser returns for the subagent session that the parent's Task call started."""
    key = {"source_sha256": CHILD_SHA, "parser_version": parser_version}
    return [
        Session(
            **key,
            line_no=1,
            block_index=0,
            session_id=CHILD,
            trace_id=PARENT,
            harness="claude-code",
            parent_session_id=PARENT,
            parent_tool_call_id=SPAWN_CALL,
        ),
        Message(
            **key,
            line_no=1,
            block_index=0,
            session_id=CHILD,
            ordinal=0,
            role="user",
            kind="text",
            is_copied_context=False,
        ),
        Message(
            **key,
            line_no=2,
            block_index=0,
            session_id=CHILD,
            ordinal=1,
            parent_line_no=1,
            parent_block_index=0,
            role="assistant",
            kind="text",
            is_copied_context=False,
        ),
    ]


def insert_all(conn: psycopg.Connection, rows: Iterable[NormalizedRow]) -> None:
    for row in rows:
        insert(conn, row)


def rebuild(conn: psycopg.Connection, rows: list[NormalizedRow]) -> None:
    """Replace one session's rows in one transaction, as ADR 0001 describes a parse."""
    session = rows[0]
    assert isinstance(session, Session)
    with conn.transaction():
        conn.execute("DELETE FROM sessions WHERE session_id = %s", [session.session_id])
        insert_all(conn, rows)


def seed(conn: psycopg.Connection) -> int:
    """Load two captures, the parent and child sessions, their trace, and one annotation.

    Returns the annotation id. The annotation targets the parent's assistant
    message at line 2, block 0.
    """
    conn.execute(
        "INSERT INTO inventories (sequence, sha256, entry_count) VALUES (1, %s, 2)", ["0" * 64]
    )
    for line, (sha256, count) in enumerate(RAW_LINES.items(), 1):
        source = PARENT_SOURCE if sha256 == PARENT_SHA else CHILD_SOURCE
        conn.execute(
            """
            INSERT INTO raw_files
                (device_id, capture_id, source_id, harness, root_id, relative_path, sha256,
                 byte_length, captured_at, inventory_sequence, inventory_line)
            VALUES (%s, %s, %s, 'claude', 'claude-projects', %s, %s, 100, %s, 1, %s)
            """,
            [
                DEVICE,
                sha(source + sha256),
                source,
                b"demo/session.jsonl",
                sha256,
                CAPTURED_AT,
                line,
            ],
        )
        for line_no in range(1, count + 1):
            conn.execute(
                "INSERT INTO raw_events (source_sha256, line_no, event) VALUES (%s, %s, %s)",
                [sha256, line_no, Jsonb({"line": line_no})],
            )
    insert_all(conn, parent_rows())
    insert_all(conn, child_rows())
    conn.execute(
        """
        INSERT INTO traces
            (trace_id, session_count, message_count, tool_call_count, tool_error_count,
             compaction_count)
        VALUES (%s, 2, 6, 1, 0, 1)
        """,
        [PARENT],
    )
    row = conn.execute(
        """
        INSERT INTO annotations
            (trace_id, source_sha256, line_no, block_index, verdict, note, failure_mode,
             taxonomy_version, reviewer)
        VALUES (%s, %s, 2, 0, 'fail', 'Delegated too early.', 'premature-delegation', 'v0',
                'reviewer-1')
        RETURNING annotation_id
        """,
        [PARENT, PARENT_SHA],
    ).fetchone()
    conn.commit()
    assert row is not None
    return row[0]


def record_files(conn: psycopg.Connection, files: Iterable[SourceFile]) -> None:
    """Give each file a raw_files row, as discovery does from an inventory.

    The loader refuses a file without one. The rows come from one inventory,
    and a file that already has a row keeps it.
    """
    conn.execute(
        "INSERT INTO inventories (sequence, sha256, entry_count) VALUES (1, %s, 0)"
        " ON CONFLICT DO NOTHING",
        ["0" * 64],
    )
    for f in files:
        conn.execute(
            """
            INSERT INTO raw_files
                (device_id, capture_id, source_id, harness, root_id, relative_path, sha256,
                 byte_length, captured_at, inventory_sequence, inventory_line)
            SELECT %s, %s, %s, %s, 'test-root', %s, %s, %s, %s, 1,
                coalesce(max(inventory_line), 0) + 1
            FROM raw_files WHERE inventory_sequence = 1
            ON CONFLICT (device_id, capture_id) DO NOTHING
            """,
            [
                f.device_id,
                f.capture_id,
                f.source_id,
                f.harness,
                f.relative_path,
                f.sha256,
                f.byte_length,
                CAPTURED_AT,
            ],
        )


def fixture_captures(name: str) -> list[Capture]:
    """Return a Claude Code fixture's files as captures, top-level file first.

    The archive will supply device_id, source_id and capture_id. Here device_id
    is a constant, source_id is the SHA-256 of the relative path, and capture_id
    is the SHA-256 of source_id and the payload hash.
    """
    root = FIXTURES / name
    paths = sorted(root.rglob("*.jsonl"), key=lambda p: (p.parent.name == "subagents", p))
    return [capture(path.relative_to(root).as_posix(), path.read_bytes()) for path in paths]


def capture(relative_path: str, data: bytes) -> Capture:
    """Return a capture of ``data`` with ids derived the way ``fixture_captures`` derives them."""
    source_id = sha(relative_path)
    return Capture(
        device_id=FIXTURE_DEVICE,
        capture_id=sha(source_id + hashlib.sha256(data).hexdigest()),
        source_id=source_id,
        harness=HARNESS,
        relative_path=relative_path.encode(),
        data=data,
    )


def jsonl(lines: Iterable[Any]) -> bytes:
    """Encode lines the way Claude Code writes them: compact JSON, one object per line."""
    text = "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in lines)
    return text.encode()


def read_fixture(name: str) -> list[SourceFile]:
    """Read a Claude Code fixture as parser input, without the scrub stage.

    The lines are unscrubbed and ``scrub_version`` is None, so the loader
    refuses these files. Tests that load use ``scrub_fixture``.
    """
    sources = []
    for c in fixture_captures(name):
        text = c.data.decode().removesuffix("\n")
        sources.append(
            SourceFile(
                device_id=c.device_id,
                capture_id=c.capture_id,
                source_id=c.source_id,
                harness=c.harness,
                relative_path=c.relative_path,
                sha256=hashlib.sha256(c.data).hexdigest(),
                byte_length=len(c.data),
                lines=tuple(json.loads(line) for line in text.split("\n")),
                scrub_version=None,
            )
        )
    return sources


@functools.cache
def scrub_fixture(name: str) -> ScrubbedTrace:
    """Return a fixture after the scrub stage. One gitleaks run per fixture per test session."""
    return scrub(fixture_captures(name))


def own_responses(name: str) -> set[tuple[str, str]]:
    """Return (file hash, message id) of each API response that a fixture's own session made.

    A line that a fork copied carries ``forkedFrom`` and gives no usage.
    """
    return {
        (s.sha256, line["message"]["id"])
        for s in read_fixture(name)
        for line in s.lines
        if line["type"] == "assistant" and not line.get("forkedFrom")
    }


def profile(name: str) -> dict:
    """Return a fixture's committed profile.json."""
    return json.loads((FIXTURES / name / "profile.json").read_text())


# The archive's names for the Claude Code projects tree, from the source
# catalog in the ws repository (agent-traces/catalog.go).
CLAUDE_HARNESS = "claude"
CLAUDE_ROOT = "claude-projects"


def go_time(moment: datetime) -> str:
    """Format ``moment`` the way Go's time.RFC3339Nano does in UTC, trailing zeros trimmed."""
    moment = moment.astimezone(UTC)
    fraction = f"{moment.microsecond:06d}".rstrip("0")
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + (f".{fraction}" if fraction else "") + "Z"


def receiver_manifest(
    device_id: str, harness: str, root_id: str, relative_path: bytes, data: bytes, ended: datetime
) -> bytes:
    """Return the manifest.json that the receiver commits for one capture.

    The receiver writes ``json.Marshal(Receipt{...})``: compact JSON with the
    fields in struct order (``protocol.go`` in the ws repository). stat_before
    and stat_after hold the client's stat record as a JSON string.
    """
    payload_sha256 = hashlib.sha256(data).hexdigest()
    source = inventory.source_id(harness, root_id, relative_path)
    stat = json.dumps(
        {
            "device": 16777230,
            "inode": 4242,
            "mode": 420,
            "size": len(data),
            "mtime": go_time(ended),
            "ctime": go_time(ended),
        },
        separators=(",", ":"),
    )
    receipt = {
        "device": device_id,
        "capture_id": inventory.capture_id(source, payload_sha256),
        "declaration": {
            "source_id": source,
            "length": len(data),
            "sha256": payload_sha256,
            "harness": harness,
            "root_id": root_id,
            "relative_path_base64": base64.b64encode(relative_path).decode(),
            "absolute_path_base64": base64.b64encode(b"/home/user/root/" + relative_path).decode(),
            "capture_method": "best-effort-regular-file",
            "capture_started": go_time(ended - timedelta(milliseconds=3)),
            "capture_ended": go_time(ended),
            "campaign_id": "00000000-0000-4000-8000-00000000c0de",
            "stat_before": stat,
            "stat_after": stat,
        },
    }
    return json.dumps(receipt, separators=(",", ":")).encode()


class Archive:
    """A raw archive in a local directory, read through obstore like the bucket.

    ``add`` commits one capture the way the receiver does: a payload and a
    manifest under ``raw/``. ``publish`` writes the next inventory with the
    package's own writer, naming every capture added since the last one.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        self.store = LocalStore(root, mkdir=True)
        self.sequence = 0
        self.pending: list[inventory.Entry] = []
        self.clock = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)

    def add(
        self,
        device_id: str,
        relative_path: str,
        data: bytes,
        *,
        harness: str = CLAUDE_HARNESS,
        root_id: str = CLAUDE_ROOT,
        ended: datetime | None = None,
        payload: bool = True,
    ) -> inventory.Entry:
        """Commit one capture. With ``payload=False`` the payload object is left out."""
        if ended is None:
            self.clock += timedelta(seconds=1)
            ended = self.clock
        manifest = receiver_manifest(
            device_id, harness, root_id, relative_path.encode(), data, ended
        )
        entry = inventory.entry_from_manifest(manifest)
        ids = (entry.device_id, entry.source_id, entry.capture_id)
        obstore.put(self.store, inventory.manifest_key(*ids), manifest)
        if payload:
            obstore.put(self.store, entry.key, data)
        self.pending.append(entry)
        return entry

    def add_fixture(self, name: str, device_id: str) -> list[inventory.Entry]:
        """Commit every file of a Claude Code fixture under ``device_id``.

        A fixture holds ``projects/<project>/...``. The archive's root is the
        projects directory, so the relative path drops ``projects/``.
        """
        return [
            self.add(device_id, c.path.removeprefix("projects/"), c.data)
            for c in fixture_captures(name)
        ]

    def publish(self, sequence: int | None = None) -> int:
        """Write the pending captures as inventory ``sequence``, by default the next one."""
        self.sequence = self.sequence + 1 if sequence is None else sequence
        inventory.write(self.store, self.sequence, self.pending)
        self.pending = []
        return self.sequence


# A self-signed certificate made for these tests. Its key was discarded.
CA = """-----BEGIN CERTIFICATE-----
MIIBrTCCAVKgAwIBAgIUBz06sLlvs+IpPOesQyJZ+9M5hX0wCgYIKoZIzj0EAwIw
IjEgMB4GA1UEAwwXYWdlbnQtdHJhY2VzIHNtb2tlIHRlc3QwIBcNMjYxMjAzMTQ0
NDAzWhgPMjEyNjExMDkxNDQ0MDNaMCIxIDAeBgNVBAMMF2FnZW50LXRyYWNlcyBz
bW9rZSB0ZXN0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAECUE+6uyNZoNTV0eQ
WCyQzfX26NQkVHgul4bQnLtN//ixnp/mDogOXQbjB6+4o2kbrahqGD9uUlOn2fhC
v7r2T6NkMGIwHQYDVR0OBBYEFNdSNhKlHhJMpCEn4OYE6n/53oL0MB8GA1UdIwQY
MBaAFNdSNhKlHhJMpCEn4OYE6n/53oL0MA8GA1UdEwEB/wQFMAMBAf8wDwYDVR0R
BAgwBocEfwAAATAKBggqhkjOPQQDAgNJADBGAiEAwSpuatigf+zs+FJQobVJBJHg
lVFvu/Zs9hlWCnkFSuwCIQC8PVM2DRHtLxEyo6VT81vfEzSYdkhlriHazMEqzE5V
9w==
-----END CERTIFICATE-----
"""
