"""Choose the traces to process from the captures in raw_files, one harness at a time.

Claude Code
-----------

Only Claude Code session files are parsed: files under the archive's
``claude-projects`` root whose relative path is a main session file or one of
its subagent files (``claude_code.SESSION_PATH``). The payloads of every other
capture are never fetched. ADR 0003 says that the archive holds databases with
login tables, so this rule keeps them out of every later stage.

A trace is one main file plus its subagent files, grouped by device and by the
session id in the path. A file whose newest capture is empty is left out: it
holds no line, so no session row can point at it. Claude Code creates such a
file when a session starts, and 74 sessions in the archive on 2026-12-03 never
wrote to theirs. Each member contributes its newest capture, by capture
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
newest capture of each key on each device across all its source ids, by
capture time with the later inventory position as the tie-break.

A thread id names one thread on every device, and a thread copied from one
device to another can continue on either (ADR 0012). A Codex trace is
therefore a root thread and every thread that it spawned, directly or not, on
all devices together. Each of its files is a ``Member`` with the newest capture
of its key on one device, and ``copies`` holds the newest capture on each other
device. The run chooses which of them to load by their content. The file names
do not say which thread spawned which, so the run first reads the first line
of one file of each thread that has no ``codex_threads`` row on any device
(``codex_threads_to_read``). A thread whose parent has files but no row yet is
held back with its parent.

The ledger keeps one ``parse`` row per capture at the parser version of the
capture's harness, so a new version of one parser reruns only its own traces.
A capture that the run settled without loading it counts as done too: a
``copy`` row at the parser version says that its content is loaded from
another capture, and a ``too_large`` row at the refusal version says that the
run refused its trace for its size (``SETTLED_STAGES``).
"""

from dataclasses import dataclass, replace
from itertools import groupby

import psycopg

from agent_traces import claude_code, codex
from agent_traces.claude_code import ARCHIVE_HARNESS, ARCHIVE_ROOT, SESSION_PATH
from agent_traces.load import COPY_STAGE, PARSE_STAGE, TOO_LARGE_STAGE
from agent_traces.scrub import SCRUB_STAGE


@dataclass(frozen=True, slots=True, kw_only=True)
class Member:
    """The newest capture of one file of a trace on one device.

    ``copies`` holds the newest capture of the same file on each other device
    that has it, in device order. Only Codex files have copies.
    """

    device_id: str
    source_id: str
    capture_id: str
    relative_path: bytes
    sha256: str
    byte_length: int
    copies: tuple["Member", ...] = ()

    @property
    def captures(self) -> tuple["Member", ...]:
        """Return this capture and its copies."""
        return (self, *self.copies)


@dataclass(frozen=True, slots=True, kw_only=True)
class SelectedTrace:
    """One trace to process. ``device_id`` names it in logs, with ``session``.

    A Claude Code trace is on one device. A Codex trace can hold files from
    several devices, and its ``device_id`` is ``codex``, the prefix of its
    session ids.
    """

    harness: str
    device_id: str
    session: str
    pending: bool
    members: tuple[Member, ...]

    @property
    def name(self) -> str:
        """Return a name for logs: the device and the session id from the path."""
        return f"{self.device_id}/{self.session}"


# A capture is done when the ledger holds both rows of the first entry, or one
# row of the others. Each entry is (stage, version parameter).
SETTLED_STAGES = (
    ((SCRUB_STAGE, "scrub_version"), (PARSE_STAGE, "parser_version")),
    ((COPY_STAGE, "parser_version"),),
    ((TOO_LARGE_STAGE, "refusal_version"),),
)


def _settled(alias: str) -> str:
    """Return SQL that is true when the capture ``alias`` needs no work."""

    def row(stage: str, version: str) -> str:
        return (
            f"EXISTS (SELECT FROM ledger AS l WHERE (l.device_id, l.capture_id) ="
            f" ({alias}.device_id, {alias}.capture_id) AND l.stage = '{stage}'"
            f" AND l.stage_version = %({version})s)"
        )

    return " OR ".join(
        "(" + " AND ".join(row(stage, version) for stage, version in entry) + ")"
        for entry in SETTLED_STAGES
    )


def _versions(scrub_version: str, parser_version: str, refusal_version: str) -> dict[str, str]:
    return {
        "scrub_version": scrub_version,
        "parser_version": parser_version,
        "refusal_version": refusal_version,
    }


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
    bool_or(NOT (SETTLED)) OVER (PARTITION BY n.device_id, n.session),
    n.source_id,
    n.capture_id,
    n.relative_path,
    n.sha256,
    n.byte_length
FROM newest AS n
WHERE n.byte_length > 0
ORDER BY n.device_id, n.session, n.relative_path
""".replace("SETTLED", _settled("n"))


def select_traces(
    conn: psycopg.Connection,
    scrub_version: str,
    parser_version: str,
    refusal_version: str = "",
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
            **_versions(scrub_version, parser_version, refusal_version),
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
                        device_id=device_id,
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
    NOT (SETTLED)
FROM raw_files AS r
WHERE r.harness = %(harness)s AND (
    (r.root_id = %(sessions_root)s AND encode(r.relative_path, 'escape') ~ %(sessions_path)s)
    OR (r.root_id = %(archived_root)s AND encode(r.relative_path, 'escape') ~ %(archived_path)s)
)
ORDER BY r.device_id, r.captured_at DESC, r.inventory_sequence DESC, r.inventory_line DESC
""".replace("SETTLED", _settled("r"))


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
    conn: psycopg.Connection, scrub_version: str, parser_version: str, refusal_version: str = ""
) -> list[_CodexFile]:
    """Return the newest capture of each Codex session file on each device.

    Each file is named by its device and its segment key, and the list is in
    device order.
    """
    rows = conn.execute(
        _CODEX_QUERY,
        {
            "harness": codex.ARCHIVE_HARNESS,
            "sessions_root": codex.SESSIONS_ROOT,
            "sessions_path": codex.SESSION_PATHS[codex.SESSIONS_ROOT],
            "archived_root": codex.ARCHIVED_ROOT,
            "archived_path": codex.SESSION_PATHS[codex.ARCHIVED_ROOT],
            **_versions(scrub_version, parser_version, refusal_version),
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
                device_id=device_id,
                source_id=source_id,
                capture_id=capture_id,
                relative_path=relative_path,
                sha256=sha256,
                byte_length=byte_length,
            ),
        )
    return list(newest.values())


def codex_threads_to_read(conn: psycopg.Connection) -> list[tuple[str, str, Member]]:
    """Return each Codex thread that no device has a codex_threads row for.

    Each comes with the device and the capture to read it from: the newest
    capture of the thread's smallest file on any device. Every file of a
    thread starts with the same session_meta line, on every device.
    """
    known = {thread for (thread,) in conn.execute("SELECT thread_id FROM codex_threads")}
    smallest: dict[str, Member] = {}
    for f in _codex_files(conn, "", ""):
        if f.thread in known:
            continue
        if f.thread not in smallest or f.member.byte_length < smallest[f.thread].byte_length:
            smallest[f.thread] = f.member
    return [
        (member.device_id, thread, member)
        for thread, member in sorted(smallest.items(), key=lambda t: (t[1].device_id, t[0]))
    ]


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
    conn: psycopg.Connection, scrub_version: str, parser_version: str, refusal_version: str = ""
) -> list[SelectedTrace]:
    """Return every Codex trace whose threads all have a row, and whether it needs work.

    A trace holds the files of its threads from every device. ``session``
    names it by its root thread id. A file is pending when any of its captures
    is, so a new capture on any device reruns the trace.
    """
    files = _codex_files(conn, scrub_version, parser_version, refusal_version)
    # The rows of one thread on several devices name the same parent, because
    # they come from the same session_meta line.
    parents = dict(
        conn.execute(
            "SELECT DISTINCT ON (thread_id) thread_id, parent_thread_id FROM codex_threads"
            " ORDER BY thread_id, device_id"
        ).fetchall()
    )
    present = {f.thread for f in files}

    def root(thread: str) -> str | None:
        """Follow the spawn links up to a thread whose parent has no file.

        Return None if a thread on the way has no codex_threads row yet.
        """
        seen = {thread}
        while True:
            if thread not in parents:
                return None
            parent = parents[thread]
            if parent is None or parent not in present or parent in seen:
                return thread
            seen.add(parent)
            thread = parent

    # A thread whose row, or an ancestor's row, is missing waits for it, so
    # that no trace is loaded without part of its tree.
    groups: dict[str, dict[str, list[_CodexFile]]] = {}
    for f in files:
        top = root(f.thread)
        if top is not None:
            groups.setdefault(top, {}).setdefault(f.key, []).append(f)
    traces = []
    for top, by_key in sorted(groups.items()):
        members = []
        for copies in by_key.values():
            first, *others = copies
            members.append(replace(first.member, copies=tuple(c.member for c in others)))
        members.sort(key=lambda m: (codex.segment_key(m.relative_path) or "", m.device_id))
        traces.append(
            SelectedTrace(
                harness=codex.HARNESS,
                device_id=codex.HARNESS,
                session=top,
                pending=any(f.pending for copies in by_key.values() for f in copies),
                members=tuple(members),
            )
        )
    return traces
