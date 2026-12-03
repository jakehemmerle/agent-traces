"""Run the whole flow once: discover, then scrub, parse and load each trace that needs it.

    OBJECT_STORE_URL=... DATABASE_URL=... python -m agent_traces.run

``OBJECT_STORE_URL`` is a URL that ``obstore`` opens, such as ``s3://bucket``,
or a local directory path. ``DATABASE_URL`` names a migrated Postgres database.
The command prints the summary as one JSON object and exits with 1 if any
trace failed.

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
from dataclasses import asdict, dataclass, field
from pathlib import Path

import obstore
import psycopg
from obstore.store import LocalStore, ObjectStore, from_url

from agent_traces import claude_code
from agent_traces.discover import discover
from agent_traces.inventory import payload_key
from agent_traces.load import load_trace
from agent_traces.scrub import Capture, scrub, stage_version
from agent_traces.selection import SelectedTrace, select_traces

log = logging.getLogger("agent_traces.run")


class PayloadMismatch(Exception):
    """A fetched payload's length or SHA-256 differs from its inventory entry."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Summary:
    inventories_read: int
    captures_discovered: int
    traces_processed: int
    traces_skipped: int
    # Error class name -> number of traces that failed with it.
    failures: dict[str, int] = field(default_factory=dict)


def _fetch(store: ObjectStore, trace: SelectedTrace) -> list[Capture]:
    captures = []
    for m in trace.members:
        data = bytes(
            obstore.get(store, payload_key(trace.device_id, m.source_id, m.capture_id)).bytes()
        )
        if len(data) != m.byte_length or hashlib.sha256(data).hexdigest() != m.sha256:
            raise PayloadMismatch(f"{trace.name}: payload {m.capture_id} does not match")
        captures.append(
            Capture(
                device_id=trace.device_id,
                capture_id=m.capture_id,
                source_id=m.source_id,
                harness=claude_code.HARNESS,
                relative_path=m.relative_path,
                data=data,
            )
        )
    return captures


def run(
    store: ObjectStore,
    conn: psycopg.Connection,
    *,
    parser_version: str = claude_code.PARSER_VERSION,
) -> Summary:
    """Discover new captures, then process each Claude Code trace that needs it.

    ``conn`` must not be inside a transaction.
    """
    found = discover(store, conn)
    scrub_version = stage_version()
    with conn.transaction():
        traces = select_traces(conn, scrub_version, parser_version)
    processed = skipped = 0
    failures: Counter[str] = Counter()
    for trace in traces:
        if not trace.pending:
            skipped += 1
            continue
        try:
            scrubbed = scrub(_fetch(store, trace))
            load_trace(conn, claude_code.parse(scrubbed.files, parser_version))
        except Exception as error:
            failures[type(error).__name__] += 1
            log.warning("trace %s failed with %s", trace.name, type(error).__name__)
        else:
            processed += 1
            log.info("trace %s loaded from %d files", trace.name, len(trace.members))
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
