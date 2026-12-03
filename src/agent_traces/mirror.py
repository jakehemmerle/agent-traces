"""Copy new captures from the raw archive into the object store, then write the run's inventory.

    ARCHIVE_DIR=... OBJECT_STORE_URL=... python -m agent_traces.mirror

The archive is a directory with the receiver's layout,
``raw/<device-id>/<source-id>/versions/<capture-id>/{payload,manifest.json}``.
The job only reads it. Each object key equals the file's path relative to the
archive, so every later stage finds a capture under the same name.

ADR 0007 records the design:

- The store is the job's only state. The inventories name every capture that
  an earlier run copied and the harness of its source. The ``mirror/skipped/``
  objects name each source whose harness the filter left out. A run reads both
  series in sequence, then lists the archive's directories and reads a manifest
  only for a capture that neither series covers. It never lists the bucket.
- Every write is create-only, so the job never replaces an object. A payload
  is read whole, checked against its manifest by length and SHA-256, and only
  then written. An object that already exists is read back and must match.
- A capture enters an inventory only after its payload and its manifest are
  both in the store, so a run that dies at any point leaves nothing that a
  later run cannot finish.

The summary and the log hold counts, ids, and error class names. They never
hold a path or any content, because the archive holds work data.
"""

import hashlib
import json
import logging
import os
import re
import sys
import threading
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import obstore
from obstore.exceptions import AlreadyExistsError, NotFoundError
from obstore.store import ObjectStore

from agent_traces import inventory, run

log = logging.getLogger("agent_traces.mirror")

# The archive harnesses of the first production copy, by their names in the
# client's source catalog (catalog.go in the ws repository).
FIRST_COPY_HARNESSES = ("claude", "codex")
SKIPPED_PREFIX = "mirror/skipped/"
# A run handles at most this many new captures, so one inventory, the work a
# crash can repeat, and the memory of discovery stay bounded.
MAX_CAPTURES = 100_000
WORKERS = 32
# The most payload bytes held in memory at once. A larger payload waits until
# no other payload is held, then runs alone.
MEMORY_BUDGET = 256 * 1024 * 1024
_READ_CHUNK = 8 * 1024 * 1024

_DEVICE = re.compile(r"[A-Za-z0-9_-]+")
_HASH = re.compile(r"[0-9a-f]{64}")


class ManifestMismatch(Exception):
    """A manifest names a device, source or capture other than its directory's."""


class PayloadMismatch(Exception):
    """A payload in the archive differs from its manifest in length or SHA-256."""


class StoredObjectMismatch(Exception):
    """The store already holds different bytes under a capture's key."""


@dataclass(frozen=True, slots=True, kw_only=True)
class MirrorSummary:
    inventories_read: int
    # Captures that the walk listed. It lists none of a source that the filter
    # leaves out.
    captures_seen: int
    manifests_read: int
    payloads_copied: int
    # Payloads that an earlier run copied without listing them in an inventory.
    payloads_recovered: int
    bytes_copied: int
    # New sources whose harness the filter leaves out.
    sources_skipped: int
    # The inventory this run wrote, or None if it listed nothing.
    inventory: int | None
    # False when the run stopped at its capture limit before the end of the walk.
    complete: bool
    # Error class name -> number of captures that failed with it.
    failures: dict[str, int] = field(default_factory=dict)


def skipped_key(sequence: int) -> str:
    return SKIPPED_PREFIX + inventory.inventory_key(sequence).removeprefix(inventory.PREFIX)


def _encode_skipped(sources: Iterable[tuple[str, str]]) -> bytes:
    lines = (
        json.dumps({"source_id": s, "harness": h}, separators=(",", ":")) + "\n" for s, h in sources
    )
    return "".join(lines).encode()


def _read_skipped(store: ObjectStore, sequence: int) -> list[tuple[str, str]] | None:
    """Return the sources that skipped object ``sequence`` names, or None if it is absent."""
    key = skipped_key(sequence)
    try:
        data = obstore.get(store, key).bytes().to_bytes()
    except (NotFoundError, FileNotFoundError):
        return None
    sources = []
    for line_no, raw in enumerate(data.decode().splitlines(), 1):
        line = json.loads(raw)
        if (
            not isinstance(line, dict)
            or sorted(line) != ["harness", "source_id"]
            or not isinstance(line["source_id"], str)
            or not _HASH.fullmatch(line["source_id"])
            or not isinstance(line["harness"], str)
            or not line["harness"]
        ):
            raise inventory.InventoryError(f"{key}: line {line_no} is not a skipped source")
        sources.append((line["source_id"], line["harness"]))
    return sources


@dataclass(slots=True)
class _State:
    """What earlier runs left in the store."""

    inventories: int = 0
    skipped: int = 0
    # device id -> capture ids, as bytes, of every capture in an inventory.
    copied: dict[str, set[bytes]] = field(default_factory=dict)
    # source id -> its archive harness, from inventories and skipped objects.
    harness: dict[str, str] = field(default_factory=dict)


def _read_state(store: ObjectStore) -> _State:
    state = _State()
    names: dict[str, str] = {}
    while (read := inventory.read(store, state.inventories + 1)) is not None:
        state.inventories = read.sequence
        for e in read.entries:
            state.copied.setdefault(e.device_id, set()).add(bytes.fromhex(e.capture_id))
            state.harness[e.source_id] = names.setdefault(e.harness, e.harness)
    while (skipped := _read_skipped(store, state.skipped + 1)) is not None:
        state.skipped += 1
        for source, harness in skipped:
            state.harness[source] = names.setdefault(harness, harness)
    return state


def _list(path: Path) -> list[str]:
    """Return the names in directory ``path``, or none if it does not exist yet."""
    try:
        with os.scandir(path) as entries:
            return [e.name for e in entries]
    except FileNotFoundError:
        return []


def _batched_map[T, R](
    pool: ThreadPoolExecutor, fn: Callable[[T], R], items: Iterable[T], width: int
) -> Iterator[tuple[T, Future[R]]]:
    """Run ``fn`` over ``items`` with at most ``width`` calls queued, yielding each as it ends."""
    pending: dict[Future[R], T] = {}
    for item in items:
        if len(pending) >= width:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for f in done:
                yield pending.pop(f), f
        pending[pool.submit(fn, item)] = item
    while pending:
        done, _ = wait(pending, return_when=FIRST_COMPLETED)
        for f in done:
            yield pending.pop(f), f


def _walk(
    raw: Path,
    pool: ThreadPoolExecutor,
    width: int,
    skip_source: Callable[[str], bool] = lambda _: False,
) -> Iterator[tuple[str, str, str]]:
    """Yield ``(device, source, capture)`` for every committed capture under ``raw``.

    The receiver commits a capture by renaming a complete directory into
    ``versions/``, so a capture that the walk sees has both files. It creates
    the source and ``versions`` directories before that rename, so either may
    be missing or empty. Names that the receiver would never write are ignored,
    and so is every source for which ``skip_source`` is true, without listing
    its captures.
    """
    for device in sorted(_list(raw)):
        if not _DEVICE.fullmatch(device):
            continue
        sources = sorted(
            s for s in _list(raw / device) if _HASH.fullmatch(s) and not skip_source(s)
        )
        listings = _batched_map(
            pool, lambda s, d=device: _list(raw / d / s / "versions"), sources, width
        )
        for source, captures in listings:
            for capture in captures.result():
                if _HASH.fullmatch(capture):
                    yield device, source, capture


class _Budget:
    """Bound the payload bytes held in memory by all workers together."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._used = 0
        self._changed = threading.Condition()

    @contextmanager
    def hold(self, size: int) -> Iterator[None]:
        size = min(size, self._limit)
        with self._changed:
            self._changed.wait_for(lambda: self._used + size <= self._limit)
            self._used += size
        try:
            yield
        finally:
            with self._changed:
                self._used -= size
                self._changed.notify_all()


def _read_payload(path: Path, entry: inventory.Entry) -> bytearray:
    """Return the payload's bytes after checking them against the manifest."""
    with path.open("rb", buffering=0) as f:
        if os.fstat(f.fileno()).st_size != entry.length:
            raise PayloadMismatch(f"{entry.capture_id}: length differs from the manifest")
        data = bytearray(entry.length)
        view = memoryview(data)
        filled = 0
        while filled < entry.length:
            n = f.readinto(view[filled : filled + _READ_CHUNK])
            if not n:
                break
            filled += n
        if filled != entry.length or f.read(1):
            raise PayloadMismatch(f"{entry.capture_id}: length differs from the manifest")
    if hashlib.sha256(data).hexdigest() != entry.sha256:
        raise PayloadMismatch(f"{entry.capture_id}: SHA-256 differs from the manifest")
    return data


def _put_once(store: ObjectStore, key: str, data: bytes | bytearray) -> bool:
    """Write ``data`` under ``key`` unless the key exists. Return True if this call wrote it.

    An existing object is read back in chunks and must hold the same bytes.
    """
    try:
        obstore.put(store, key, memoryview(data), mode="create")
    except AlreadyExistsError:
        stored = hashlib.sha256()
        length = 0
        for chunk in obstore.get(store, key).stream(min_chunk_size=_READ_CHUNK):
            stored.update(chunk)
            length += len(chunk)
        if length != len(data) or stored.digest() != hashlib.sha256(data).digest():
            raise StoredObjectMismatch(key.rsplit("/", 2)[-2]) from None
        return False
    return True


@dataclass(frozen=True, slots=True)
class _Outcome:
    entry: inventory.Entry
    copied: bool = False
    skipped: bool = False


def _mirror_capture(
    raw: Path,
    store: ObjectStore,
    wanted: Callable[[str], bool],
    budget: _Budget,
    capture: tuple[str, str, str],
) -> _Outcome:
    device, source, capture_id = capture
    directory = raw / device / source / "versions" / capture_id
    manifest = (directory / "manifest.json").read_bytes()
    entry = inventory.entry_from_manifest(manifest)
    if (entry.device_id, entry.source_id, entry.capture_id) != capture:
        raise ManifestMismatch(capture_id)
    if not wanted(entry.harness):
        return _Outcome(entry, skipped=True)
    with budget.hold(entry.length):
        data = _read_payload(directory / "payload", entry)
        copied = _put_once(store, entry.key, data)
        del data
    # The manifest goes last, so a manifest in the store means its payload is there.
    _put_once(store, inventory.manifest_key(device, source, capture_id), manifest)
    return _Outcome(entry, copied=copied)


def _write_series[T](
    write: Callable[[int, list[T]], None],
    read: Callable[[int], Collection[str] | None],
    identity: Callable[[T], str],
    sequence: int,
    items: list[T],
) -> int | None:
    """Write ``items`` as object ``sequence`` of a numbered series, create-only.

    If another run took that number, drop the items that its object already
    holds and try the next number. Returns the number written, or None if
    nothing was left to write.
    """
    while items:
        try:
            write(sequence, items)
        except AlreadyExistsError:
            taken = read(sequence) or ()
            items = [i for i in items if identity(i) not in taken]
            log.warning("object %d of the series was taken, trying the next", sequence)
            sequence += 1
        else:
            return sequence
    return None


def _write_inventory(
    store: ObjectStore, sequence: int, entries: list[inventory.Entry]
) -> int | None:
    def read(n: int) -> set[str] | None:
        found = inventory.read(store, n)
        return None if found is None else {e.key for e in found.entries}

    return _write_series(
        lambda n, items: inventory.write(store, n, items), read, lambda e: e.key, sequence, entries
    )


def _write_skipped(store: ObjectStore, sequence: int, sources: list[tuple[str, str]]) -> None:
    def write(n: int, items: list[tuple[str, str]]) -> None:
        obstore.put(store, skipped_key(n), _encode_skipped(items), mode="create")

    def read(n: int) -> set[str] | None:
        found = _read_skipped(store, n)
        return None if found is None else {s for s, _ in found}

    _write_series(write, read, lambda s: s[0], sequence, sources)


def mirror(
    archive: Path,
    store: ObjectStore,
    *,
    harnesses: Collection[str] | None,
    max_captures: int | None = MAX_CAPTURES,
    workers: int = WORKERS,
    memory_budget: int = MEMORY_BUDGET,
) -> MirrorSummary:
    """Copy the archive's new captures into ``store``, then write one inventory for them.

    ``harnesses`` names the archive harnesses to copy, such as
    ``FIRST_COPY_HARNESSES``. None copies every harness. A run stops looking
    for new captures after ``max_captures`` and reports ``complete=False``; the
    next run continues from there.
    """
    wanted = (lambda _: True) if harnesses is None else frozenset(harnesses).__contains__
    raw = archive / "raw"
    if not raw.is_dir():
        raise FileNotFoundError("the archive has no raw directory")
    state = _read_state(store)
    budget = _Budget(memory_budget)
    seen = manifests = copied = recovered = copied_bytes = 0
    complete = True
    failures: Counter[str] = Counter()
    entries: list[inventory.Entry] = []
    skipped: dict[str, str] = {}

    def left_out(source: str) -> bool:
        harness = state.harness.get(source)
        return harness is not None and not wanted(harness)

    def new_captures(pool: ThreadPoolExecutor) -> Iterator[tuple[str, str, str]]:
        nonlocal seen, complete
        found = 0
        # Every capture of a source has the source's harness, so the walk does
        # not list the captures of a source that the filter leaves out.
        for capture in _walk(raw, pool, 4 * workers, left_out):
            device, _, capture_id = capture
            seen += 1
            if bytes.fromhex(capture_id) in state.copied.get(device, ()):
                continue
            if max_captures is not None and found >= max_captures:
                complete = False
                return
            found += 1
            yield capture

    walk_pool = ThreadPoolExecutor(workers, thread_name_prefix="mirror-walk")
    copy_pool = ThreadPoolExecutor(workers, thread_name_prefix="mirror-copy")
    try:
        work = _batched_map(
            copy_pool,
            lambda c: _mirror_capture(raw, store, wanted, budget, c),
            new_captures(walk_pool),
            2 * workers,
        )
        for (device, _, capture_id), future in work:
            manifests += 1
            try:
                outcome = future.result()
            except Exception as error:
                failures[type(error).__name__] += 1
                log.warning(
                    "capture %s/%s failed with %s", device, capture_id, type(error).__name__
                )
                continue
            e = outcome.entry
            if outcome.skipped:
                if e.source_id not in state.harness:
                    skipped[e.source_id] = e.harness
                continue
            entries.append(e)
            if outcome.copied:
                copied += 1
                copied_bytes += e.length
            else:
                recovered += 1
    finally:
        walk_pool.shutdown(cancel_futures=True)
        copy_pool.shutdown(cancel_futures=True)

    entries.sort(key=lambda e: e.key)
    written = _write_inventory(store, state.inventories + 1, entries)
    _write_skipped(store, state.skipped + 1, sorted(skipped.items()))
    summary = MirrorSummary(
        inventories_read=state.inventories,
        captures_seen=seen,
        manifests_read=manifests,
        payloads_copied=copied,
        payloads_recovered=recovered,
        bytes_copied=copied_bytes,
        sources_skipped=len(skipped),
        inventory=written,
        complete=complete,
        failures=dict(sorted(failures.items())),
    )
    log.info(
        "mirrored %d payloads (%d recovered) into inventory %s, %d failures",
        copied,
        recovered,
        written,
        sum(failures.values()),
    )
    return summary


def open_store(url: str) -> ObjectStore:
    """Open ``url`` with obstore. A value without a scheme is a local directory.

    An S3 store sends ``If-None-Match: *`` for create-only writes. The store
    settings and the root certificate come from ``run.open_store``.
    """
    if url.startswith("s3://"):
        return run.open_store(url, conditional_put="etag")
    return run.open_store(url)


def _environment(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"Set {name}.")
    return value


def _harnesses(value: str) -> frozenset[str] | None:
    """Parse ``MIRROR_HARNESSES``: a comma-separated list, or ``*`` for every harness."""
    if value.strip() == "*":
        return None
    names = frozenset(n.strip() for n in value.split(",") if n.strip())
    if not names:
        raise SystemExit("MIRROR_HARNESSES names no harness.")
    return names


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    archive = Path(_environment("ARCHIVE_DIR"))
    store = open_store(_environment("OBJECT_STORE_URL"))
    harnesses = _harnesses(os.environ.get("MIRROR_HARNESSES", ",".join(FIRST_COPY_HARNESSES)))
    max_captures = int(os.environ.get("MIRROR_MAX_CAPTURES", MAX_CAPTURES))
    try:
        summary = mirror(archive, store, harnesses=harnesses, max_captures=max_captures)
    except Exception as error:
        # The message of an OS or store error can name a path, so report the class only.
        log.error("the run failed with %s", type(error).__name__)
        print(json.dumps({"error": type(error).__name__}))
        return 2
    print(json.dumps(asdict(summary)))
    return 1 if summary.failures else 0


if __name__ == "__main__":
    sys.exit(main())
