"""Choose the traces to process from the captures in raw_files, one harness at a time.

Claude Code
-----------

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

Codex
-----

Only Codex session files are parsed: files under the ``codex-sessions`` root
whose relative path is ``YYYY/MM/DD/<rollout file>``, and files under the
``codex-archived_sessions`` root whose path is the rollout file alone
(``codex.SESSION_PATHS``). No other Codex payload, such as a SQLite database,
is ever fetched.

Codex renames a file when it compresses it and moves it when it archives the
thread, so one file can have four source ids. Selection names each file by its
segment key, the thread id and segment id in the file name, and takes the
newest capture of each key across all its source ids, by capture time with the
later inventory position as the tie-break.

A trace is a root thread and every thread that it spawned, directly or not,
on one device. The file names do not say which thread spawned which, so the
run first reads the first line of one file of each thread that has no
``codex_threads`` row (``codex_threads_to_read``). A thread whose parent has
files but no row yet is held back with its parent.

The ledger keeps one ``parse`` row per capture at the parser version of the
capture's harness, so a new version of one parser reruns only its own traces.
"""

from dataclasses import dataclass
from itertools import groupby

import psycopg

from agent_traces import claude_code, codex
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
    harness: str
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
                harness=claude_code.HARNESS,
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


_CODEX_QUERY = """
SELECT
    r.device_id, r.source_id, r.capture_id, r.relative_path, r.sha256, r.byte_length,
    scrubbed.capture_id IS NULL OR parsed.capture_id IS NULL
FROM raw_files AS r
LEFT JOIN ledger AS scrubbed
    ON (scrubbed.device_id, scrubbed.capture_id, scrubbed.stage, scrubbed.stage_version)
    = (r.device_id, r.capture_id, %(scrub_stage)s, %(scrub_version)s)
LEFT JOIN ledger AS parsed
    ON (parsed.device_id, parsed.capture_id, parsed.stage, parsed.stage_version)
    = (r.device_id, r.capture_id, %(parse_stage)s, %(parser_version)s)
WHERE r.harness = %(harness)s AND (
    (r.root_id = %(sessions_root)s AND encode(r.relative_path, 'escape') ~ %(sessions_path)s)
    OR (r.root_id = %(archived_root)s AND encode(r.relative_path, 'escape') ~ %(archived_path)s)
)
ORDER BY r.device_id, r.captured_at DESC, r.inventory_sequence DESC, r.inventory_line DESC
"""


@dataclass(frozen=True, slots=True, kw_only=True)
class _CodexFile:
    device_id: str
    key: str
    pending: bool
    member: Member

    @property
    def thread(self) -> str:
        return codex.thread_of(self.key)


def _codex_files(
    conn: psycopg.Connection, scrub_version: str, parser_version: str
) -> list[_CodexFile]:
    """Return the newest capture of each Codex session file, named by its segment key."""
    rows = conn.execute(
        _CODEX_QUERY,
        {
            "harness": codex.ARCHIVE_HARNESS,
            "sessions_root": codex.SESSIONS_ROOT,
            "sessions_path": codex.SESSION_PATHS[codex.SESSIONS_ROOT],
            "archived_root": codex.ARCHIVED_ROOT,
            "archived_path": codex.SESSION_PATHS[codex.ARCHIVED_ROOT],
            "scrub_stage": SCRUB_STAGE,
            "scrub_version": scrub_version,
            "parse_stage": PARSE_STAGE,
            "parser_version": parser_version,
        },
    ).fetchall()
    newest: dict[tuple[str, str], _CodexFile] = {}
    for device_id, source_id, capture_id, relative_path, sha256, byte_length, pending in rows:
        key = codex.segment_key(relative_path)
        if key is None or (device_id, key) in newest:
            continue
        newest[device_id, key] = _CodexFile(
            device_id=device_id,
            key=key,
            pending=pending,
            member=Member(
                source_id=source_id,
                capture_id=capture_id,
                relative_path=relative_path,
                sha256=sha256,
                byte_length=byte_length,
            ),
        )
    return list(newest.values())


def codex_threads_to_read(conn: psycopg.Connection) -> list[tuple[str, str, Member]]:
    """Return each Codex thread without a codex_threads row, and the capture to read it from.

    The capture is the newest capture of the thread's smallest file. Every file
    of a thread starts with the same session_meta line.
    """
    known = set(conn.execute("SELECT device_id, thread_id FROM codex_threads").fetchall())
    smallest: dict[tuple[str, str], Member] = {}
    for f in _codex_files(conn, "", ""):
        thread = (f.device_id, f.thread)
        if thread in known:
            continue
        if thread not in smallest or f.member.byte_length < smallest[thread].byte_length:
            smallest[thread] = f.member
    return [(device, thread, member) for (device, thread), member in sorted(smallest.items())]


def record_codex_thread(
    conn: psycopg.Connection, device_id: str, capture_id: str, header: codex.ThreadHeader
) -> None:
    conn.execute(
        """
        INSERT INTO codex_threads (device_id, thread_id, parent_thread_id, capture_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        """,
        [device_id, header.thread_id, header.parent_thread_id, capture_id],
    )


def select_codex_traces(
    conn: psycopg.Connection, scrub_version: str, parser_version: str
) -> list[SelectedTrace]:
    """Return every Codex trace whose threads all have a row, and whether it needs work.

    ``session`` names the trace by its root thread id.
    """
    files = _codex_files(conn, scrub_version, parser_version)
    parents = {
        (device, thread): parent
        for device, thread, parent in conn.execute(
            "SELECT device_id, thread_id, parent_thread_id FROM codex_threads"
        ).fetchall()
    }
    present = {(f.device_id, f.thread) for f in files}

    def root(device: str, thread: str) -> str | None:
        """Follow the spawn links up to a thread whose parent has no file.

        Return None if a thread on the way has no codex_threads row yet.
        """
        seen = {thread}
        while True:
            if (device, thread) not in parents:
                return None
            parent = parents[device, thread]
            if parent is None or (device, parent) not in present or parent in seen:
                return thread
            seen.add(parent)
            thread = parent

    # A thread whose row, or an ancestor's row, is missing waits for it, so
    # that no trace is loaded without part of its tree.
    groups: dict[tuple[str, str], list[_CodexFile]] = {}
    for f in files:
        top = root(f.device_id, f.thread)
        if top is not None:
            groups.setdefault((f.device_id, top), []).append(f)
    traces = []
    for (device_id, top), members in sorted(groups.items()):
        members.sort(key=lambda f: f.member.relative_path)
        traces.append(
            SelectedTrace(
                harness=codex.HARNESS,
                device_id=device_id,
                session=top,
                pending=any(f.pending for f in members),
                members=tuple(f.member for f in members),
            )
        )
    return traces
