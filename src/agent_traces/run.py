"""Run the whole flow once: discover, then scrub, parse and load each trace that needs it.

    OBJECT_STORE_URL=... DATABASE_URL=... python -m agent_traces.run

``OBJECT_STORE_URL`` is a URL that ``obstore`` opens, such as ``s3://bucket``,
or a local directory path. ``DATABASE_URL`` names a migrated Postgres database.
The command prints the summary as one JSON object and exits with 1 if any
trace failed.

``HARNESSES`` lists the harnesses that the flow parses: Claude Code and Codex.
Each entry names the parser's harness, its version, its parser, and the
selection rule that chooses its traces and the only payloads it may fetch.
Before selection, the run reads the first line of one file of each new Codex
thread to learn which thread spawned it (``selection.codex_threads_to_read``).

Each trace runs in its own transaction. A trace that fails gets no ledger row,
so the next run tries it again, and the other traces still run. The summary
and the log name traces by device and session id and errors by class only.
They hold no transcript text and no secret, because an error message from a
parser can quote a value from the file.
"""

import hashlib
import json
import logging
import os
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

import obstore
import psycopg
from obstore.store import LocalStore, ObjectStore, from_url

from agent_traces import claude_code, codex
from agent_traces.discover import discover
from agent_traces.inventory import payload_key
from agent_traces.load import load_trace
from agent_traces.scrub import Capture, scrub, stage_version
from agent_traces.selection import (
    Member,
    SelectedTrace,
    codex_threads_to_read,
    record_codex_thread,
    select_codex_traces,
    select_traces,
)
from agent_traces.trace import ParsedTrace, SourceFile

log = logging.getLogger("agent_traces.run")


class PayloadMismatch(Exception):
    """A fetched payload's length or SHA-256 differs from its inventory entry."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Harness:
    """One harness that the flow parses."""

    name: str
    parser_version: str
    parse: Callable[[Sequence[SourceFile], str], ParsedTrace]
    select: Callable[[psycopg.Connection, str, str], list[SelectedTrace]]


HARNESSES: tuple[Harness, ...] = (
    Harness(
        name=claude_code.HARNESS,
        parser_version=claude_code.PARSER_VERSION,
        parse=claude_code.parse,
        select=select_traces,
    ),
    Harness(
        name=codex.HARNESS,
        parser_version=codex.PARSER_VERSION,
        parse=codex.parse,
        select=select_codex_traces,
    ),
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Summary:
    inventories_read: int
    captures_discovered: int
    traces_processed: int
    traces_skipped: int
    # Error class name -> number of traces that failed with it.
    failures: dict[str, int] = field(default_factory=dict)


def _payload(store: ObjectStore, device_id: str, m: Member) -> bytes:
    data = bytes(obstore.get(store, payload_key(device_id, m.source_id, m.capture_id)).bytes())
    if len(data) != m.byte_length or hashlib.sha256(data).hexdigest() != m.sha256:
        raise PayloadMismatch(f"{device_id}: payload {m.capture_id} does not match")
    return data


def _fetch(store: ObjectStore, trace: SelectedTrace) -> list[Capture]:
    return [
        Capture(
            device_id=trace.device_id,
            capture_id=m.capture_id,
            source_id=m.source_id,
            harness=trace.harness,
            relative_path=m.relative_path,
            data=_payload(store, trace.device_id, m),
        )
        for m in trace.members
    ]


def _read_codex_threads(
    store: ObjectStore, conn: psycopg.Connection, failures: Counter[str]
) -> None:
    """Record the spawning thread of each Codex thread that has no codex_threads row.

    A thread that fails is counted and tried again by the next run. Its trace
    waits until then.
    """
    with conn.transaction():
        threads = codex_threads_to_read(conn)
    for device_id, thread_id, member in threads:
        try:
            header = codex.read_header(_payload(store, device_id, member))
            if header.thread_id != thread_id:
                raise codex.MalformedTrace("the thread id differs from the file name's")
            with conn.transaction():
                record_codex_thread(conn, device_id, member.capture_id, header)
        except Exception as error:
            failures[type(error).__name__] += 1
            log.warning(
                "codex thread %s/%s failed with %s", device_id, thread_id, type(error).__name__
            )


def run(
    store: ObjectStore,
    conn: psycopg.Connection,
    *,
    parser_version: str | None = None,
    parser_versions: Mapping[str, str] | None = None,
) -> Summary:
    """Discover new captures, then process each trace of each harness that needs it.

    Each harness parses at its own parser version. ``parser_version`` replaces
    every harness's version, and ``parser_versions`` replaces the versions of
    the harnesses that it names. ``conn`` must not be inside a transaction.
    """
    versions = {h.name: parser_version or h.parser_version for h in HARNESSES}
    versions |= parser_versions or {}
    found = discover(store, conn)
    failures: Counter[str] = Counter()
    _read_codex_threads(store, conn, failures)
    scrub_version = stage_version()
    with conn.transaction():
        traces = [
            (h, trace)
            for h in HARNESSES
            for trace in h.select(conn, scrub_version, versions[h.name])
        ]
    processed = skipped = 0
    for harness, trace in traces:
        if not trace.pending:
            skipped += 1
            continue
        try:
            scrubbed = scrub(_fetch(store, trace))
            load_trace(conn, harness.parse(scrubbed.files, versions[harness.name]))
        except Exception as error:
            failures[type(error).__name__] += 1
            log.warning(
                "%s trace %s failed with %s", harness.name, trace.name, type(error).__name__
            )
        else:
            processed += 1
            log.info(
                "%s trace %s loaded from %d files", harness.name, trace.name, len(trace.members)
            )
    return Summary(
        inventories_read=found.inventories,
        captures_discovered=found.captures,
        traces_processed=processed,
        traces_skipped=skipped,
        failures=dict(sorted(failures.items())),
    )


def open_store(url: str, *, root_certificate: str | None = None, **config: str) -> ObjectStore:
    """Open ``url`` with obstore. A value without a scheme is a local directory.

    ``config`` holds store settings such as ``endpoint`` and ``region``. obstore
    also reads them from the environment, for S3 from the ``AWS_*`` variables.
    ``root_certificate`` is a PEM certificate to trust besides the system roots.
    Without it, the file that ``OBJECT_STORE_CA_FILE`` names is used, if set.
    """
    if "://" not in url:
        return LocalStore(url)
    if root_certificate is None and (ca_file := os.environ.get("OBJECT_STORE_CA_FILE")):
        root_certificate = Path(ca_file).read_text()
    client_options = {"root_certificate": root_certificate} if root_certificate else None
    return from_url(url, config=config or None, client_options=client_options)


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name}.")
    return value


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    store = open_store(_environment("OBJECT_STORE_URL"))
    with psycopg.connect(_environment("DATABASE_URL")) as conn:
        summary = run(store, conn)
    print(json.dumps(asdict(summary)))
    return 1 if summary.failures else 0


if __name__ == "__main__":
    sys.exit(main())
