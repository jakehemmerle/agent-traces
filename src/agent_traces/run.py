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
parser can quote a value from the file. For a parser's format error, the
summary also names the harness version, when it has the shape of a version.

Concurrency
-----------

A request to the Incus bucket that overlaps no other request waits for Incus to
mount the bucket's dataset, about 0.45 s, while overlapping requests take about
10 ms each. The stage therefore keeps many requests in flight:

- The thread headers are read by ``THREAD_WORKERS`` threads.
- Each trace is fetched, scrubbed, and parsed in one of ``WORKERS`` processes,
  because the scrubber and the parsers are CPU-bound Python. The main process
  loads each parsed trace, one transaction per trace, in the order that
  selection returns them, whatever order the workers finish in. The database
  therefore ends in the same state as a serial run would leave it.

The traces held at once, from their submission until their load ends, share a
memory budget. A trace's cost is its decoded size times ``MEMORY_FACTOR``, and
a compressed file counts as ``ZSTD_RATIO`` times its size. A trace that costs
more than the whole budget fails with ``TraceTooLarge`` before it is fetched.
"""

import ctypes
import ctypes.util
import hashlib
import json
import logging
import multiprocessing
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Executor, Future, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from functools import cache
from pathlib import Path

import obstore
import psycopg
from obstore.store import LocalStore, ObjectStore, from_url

from agent_traces import claude_code, codex
from agent_traces.discover import discover
from agent_traces.inventory import payload_key
from agent_traces.load import load_trace
from agent_traces.parallel import Inline, in_order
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

# Processes that fetch, scrub, and parse traces. Zero runs them in the calling process.
WORKERS = 16
# Threads that read Codex thread headers.
THREAD_WORKERS = 32
# The memory that the traces held at once may cost, by the estimate below. The
# application container's limit is 16 GiB, and the workers, the Prefect server
# and the main process need about 2 GiB besides.
MEMORY_BUDGET = 8 << 30
# Peak bytes per decoded byte of a trace. A worker peaked at 10 to 12 times the
# decoded size for traces of 55 MB to 389 MB (measured on 2026-12-03); the
# parsed trace that the main process loads needs a share besides.
MEMORY_FACTOR = 16
# Decoded bytes per byte of a Zstandard payload. 43 Codex payloads measured on
# 2026-12-03 decoded to 1.5 to 6.4 times their size.
ZSTD_RATIO = 8
# The main process gives freed memory back after a trace that cost at least this.
_TRIM_COST = 256 << 20
# How often the run logs its progress, in seconds.
PROGRESS_INTERVAL = 60.0


class PayloadMismatch(Exception):
    """A fetched payload's length or SHA-256 differs from its inventory entry."""


class TraceTooLarge(Exception):
    """A trace's estimated memory exceeds the run's budget, so the run does not fetch it."""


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


_BY_NAME = {h.name: h for h in HARNESSES}


@dataclass(frozen=True, slots=True, kw_only=True)
class Summary:
    inventories_read: int
    captures_discovered: int
    traces_processed: int
    traces_skipped: int
    # Error class name -> number of traces that failed with it.
    failures: dict[str, int] = field(default_factory=dict)
    # Harness -> the number of its traces "processed", "skipped", and "failed".
    harnesses: dict[str, dict[str, int]] = field(default_factory=dict)
    # "<harness> <error class> <harness version>" -> number of traces that a
    # parser's format error failed. The version is "none" when the file names
    # none, and "unrecognized" when it does not have the shape of a version.
    format_errors: dict[str, int] = field(default_factory=dict)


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


def _decoded_size(m: Member) -> int:
    """Estimate the decoded size of a member's payload from its path and length."""
    return m.byte_length * (ZSTD_RATIO if m.relative_path.endswith(b".zst") else 1)


def trace_cost(trace: SelectedTrace) -> int:
    """Estimate the memory that processing ``trace`` needs at its peak."""
    return MEMORY_FACTOR * sum(_decoded_size(m) for m in trace.members)


def _read_codex_threads(
    store: ObjectStore,
    conn: psycopg.Connection,
    failures: Counter[str],
    workers: int = THREAD_WORKERS,
    memory_budget: int = MEMORY_BUDGET,
) -> None:
    """Record the spawning thread of each Codex thread that has no codex_threads row.

    Threads read the headers, and the calling thread records them in the order
    that ``codex_threads_to_read`` returns. A thread that fails is counted and
    tried again by the next run. Its trace waits until then.
    """
    with conn.transaction():
        threads = codex_threads_to_read(conn)

    def read(thread: tuple[str, str, Member]) -> codex.ThreadHeader:
        device_id, _, member = thread
        return codex.read_header(_payload(store, device_id, member))

    with ThreadPoolExecutor(workers, thread_name_prefix="codex-threads") as pool:
        results = in_order(
            lambda t: pool.submit(read, t),
            threads,
            cost=lambda t: t[2].byte_length + _decoded_size(t[2]),
            budget=memory_budget,
            window=4 * workers,
        )
        for (device_id, thread_id, member), future in results:
            try:
                header = future.result()
                if header.thread_id != thread_id:
                    raise codex.MalformedTrace("the thread id differs from the file name's")
                with conn.transaction():
                    record_codex_thread(conn, device_id, member.capture_id, header)
            except Exception as error:
                failures[type(error).__name__] += 1
                log.warning(
                    "codex thread %s/%s failed with %s",
                    device_id,
                    thread_id,
                    type(error).__name__,
                )


# The worker processes' store, set once by ``_start_worker``.
_store: ObjectStore | None = None

_VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,9}){0,3}(?:[-+][0-9A-Za-z.]{1,32})?")


@dataclass(frozen=True, slots=True, kw_only=True)
class Prepared:
    """What a worker returns for one trace: the parsed trace, or why it failed.

    An error is named by its class only, because its message can quote the file.
    """

    parsed: ParsedTrace | None = None
    error: str | None = None
    harness_version: str | None = None


def _start_worker(store: ObjectStore) -> None:
    global _store
    _store = store


def _version_of(error: Exception) -> str | None:
    """Return the harness version that a parser's format error names, if it has one."""
    if not hasattr(error, "harness_version"):
        return None
    version = error.harness_version
    if version is None:
        return "none"
    return version if isinstance(version, str) and _VERSION.fullmatch(version) else "unrecognized"


@cache
def _malloc_trim() -> Callable[[int], int] | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6").malloc_trim
    except (OSError, AttributeError):
        return None


def _release_memory() -> None:
    """Give freed heap memory back to the system, so a large trace leaves no resident peak."""
    trim = _malloc_trim()
    if trim is not None:
        trim(0)


def _prepare(harness_name: str, parser_version: str, trace: SelectedTrace) -> Prepared:
    """Fetch, scrub, and parse one trace. Runs in a worker."""
    assert _store is not None, "the worker has no store"
    try:
        scrubbed = scrub(_fetch(_store, trace))
        return Prepared(parsed=_BY_NAME[harness_name].parse(scrubbed.files, parser_version))
    except Exception as error:
        return Prepared(error=type(error).__name__, harness_version=_version_of(error))
    finally:
        _release_memory()


class _Workers:
    """The pool that prepares traces. It starts a new pool when a worker dies."""

    def __init__(self, store: ObjectStore, workers: int) -> None:
        self._store = store
        self._workers = workers
        self._pool = self._start()

    def _start(self) -> Executor:
        if self._workers == 0:
            _start_worker(self._store)
            return Inline()
        # Spawned, not forked: the parent has threads and the store's runtime.
        return ProcessPoolExecutor(
            self._workers,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_start_worker,
            initargs=(self._store,),
        )

    def submit(self, harness: str, parser_version: str, trace: SelectedTrace) -> Future[Prepared]:
        try:
            return self._pool.submit(_prepare, harness, parser_version, trace)
        except BrokenProcessPool:
            log.warning("a worker died, so the pool starts again")
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = self._start()
            return self._pool.submit(_prepare, harness, parser_version, trace)

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)


@contextmanager
def _workers(store: ObjectStore, workers: int) -> Iterator[_Workers]:
    pool = _Workers(store, workers)
    try:
        yield pool
    finally:
        pool.close()


def _result(
    pool: _Workers, future: Future[Prepared], args: tuple[str, str, SelectedTrace]
) -> Prepared:
    """Return a worker's result. If its worker died, try the trace once more on its own."""
    try:
        return future.result()
    except BrokenProcessPool:
        pass
    try:
        return pool.submit(*args).result()
    except BrokenProcessPool as error:
        return Prepared(error=type(error).__name__)


def run(
    store: ObjectStore,
    conn: psycopg.Connection,
    *,
    parser_version: str | None = None,
    parser_versions: Mapping[str, str] | None = None,
    workers: int = WORKERS,
    memory_budget: int = MEMORY_BUDGET,
) -> Summary:
    """Discover new captures, then process each trace of each harness that needs it.

    Each harness parses at its own parser version. ``parser_version`` replaces
    every harness's version, and ``parser_versions`` replaces the versions of
    the harnesses that it names. ``conn`` must not be inside a transaction.
    ``workers`` processes prepare the traces, and zero prepares them in this
    process. ``memory_budget`` bounds the estimated memory of the traces held
    at once.
    """
    versions = {h.name: parser_version or h.parser_version for h in HARNESSES}
    versions |= parser_versions or {}
    found = discover(store, conn)
    failures: Counter[str] = Counter()
    _read_codex_threads(store, conn, failures, memory_budget=memory_budget)
    scrub_version = stage_version()
    with conn.transaction():
        traces = [
            (h, trace)
            for h in HARNESSES
            for trace in h.select(conn, scrub_version, versions[h.name])
        ]
    counts = {h.name: Counter({"processed": 0, "skipped": 0, "failed": 0}) for h in HARNESSES}
    format_errors: Counter[str] = Counter()

    def fail(harness: Harness, trace: SelectedTrace, error: str, version: str | None) -> None:
        failures[error] += 1
        counts[harness.name]["failed"] += 1
        if version is not None:
            format_errors[f"{harness.name} {error} {version}"] += 1
        log.warning("%s trace %s failed with %s", harness.name, trace.name, error)

    work = []
    for harness, trace in traces:
        if not trace.pending:
            counts[harness.name]["skipped"] += 1
        elif trace_cost(trace) > memory_budget:
            fail(harness, trace, TraceTooLarge.__name__, None)
        else:
            work.append((harness, trace))

    def args(item: tuple[Harness, SelectedTrace]) -> tuple[str, str, SelectedTrace]:
        harness, trace = item
        return harness.name, versions[harness.name], trace

    done = 0
    last_report = time.monotonic()
    with _workers(store, workers) as pool:
        results = in_order(
            lambda item: pool.submit(*args(item)),
            work,
            cost=lambda item: trace_cost(item[1]),
            budget=memory_budget,
            window=64 * max(workers, 1),
        )
        for item, future in results:
            harness, trace = item
            prepared = _result(pool, future, args(item))
            if prepared.parsed is None:
                fail(harness, trace, prepared.error or "UnknownError", prepared.harness_version)
            else:
                try:
                    load_trace(conn, prepared.parsed)
                except Exception as error:
                    fail(harness, trace, type(error).__name__, None)
                else:
                    counts[harness.name]["processed"] += 1
                    log.info(
                        "%s trace %s loaded from %d files",
                        harness.name,
                        trace.name,
                        len(trace.members),
                    )
            # Free the parsed trace before the next one, since its budget is released.
            del prepared, future
            if trace_cost(trace) >= _TRIM_COST:
                _release_memory()
            done += 1
            if time.monotonic() - last_report >= PROGRESS_INTERVAL:
                last_report = time.monotonic()
                log.info(
                    "attempted %d of %d traces, %d loaded",
                    done,
                    len(work),
                    sum(c["processed"] for c in counts.values()),
                )
    return Summary(
        inventories_read=found.inventories,
        captures_discovered=found.captures,
        traces_processed=sum(c["processed"] for c in counts.values()),
        traces_skipped=sum(c["skipped"] for c in counts.values()),
        failures=dict(sorted(failures.items())),
        harnesses={name: dict(c) for name, c in counts.items()},
        format_errors=dict(sorted(format_errors.items())),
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
