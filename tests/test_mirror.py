"""The mirror job against synthetic archives on disk and a local object store."""

import hashlib
import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import obstore
import psycopg
import pytest
from obstore.store import LocalStore

from agent_traces import inventory, mirror
from agent_traces.mirror import FIRST_COPY_HARNESSES, MirrorSummary
from agent_traces.run import Summary, run
from support import (
    CA,
    CLAUDE_HARNESS,
    CLAUDE_ROOT,
    FIXTURE_NAMES,
    fixture_captures,
    profile,
    receiver_manifest,
)


class Crash(BaseException):
    """Stands in for the process dying: no handler in the job catches it."""


class DiskArchive:
    """A raw archive on disk, committed the way the receiver commits.

    The receiver builds a capture's directory in ``staging/``, then renames it
    into ``raw/<device>/<source>/versions/``.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "raw").mkdir(parents=True)
        self.clock = datetime(2026, 12, 1, 4, 0, tzinfo=UTC)

    def stage(
        self,
        device: str,
        relative_path: str,
        data: bytes,
        harness: str = CLAUDE_HARNESS,
        root_id: str = CLAUDE_ROOT,
    ) -> tuple[inventory.Entry, Path]:
        self.clock += timedelta(seconds=1)
        manifest = receiver_manifest(
            device, harness, root_id, relative_path.encode(), data, self.clock
        )
        entry = inventory.entry_from_manifest(manifest)
        staging = self.root / "staging" / device / entry.capture_id / "capture"
        staging.mkdir(parents=True)
        (staging / "payload").write_bytes(data)
        (staging / "manifest.json").write_bytes(manifest)
        return entry, staging

    def commit(self, entry: inventory.Entry, staging: Path) -> None:
        final = self.directory(entry)
        final.parent.mkdir(parents=True, exist_ok=True)
        staging.rename(final)

    def add(self, device: str, relative_path: str, data: bytes, **kw: str) -> inventory.Entry:
        entry, staging = self.stage(device, relative_path, data, **kw)
        self.commit(entry, staging)
        return entry

    def directory(self, entry: inventory.Entry) -> Path:
        return self.root / "raw" / entry.device_id / entry.source_id / "versions" / entry.capture_id


@pytest.fixture
def archive(tmp_path: Path) -> DiskArchive:
    return DiskArchive(tmp_path / "archive")


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "bucket", mkdir=True)


def _mixed(archive: DiskArchive) -> tuple[list[inventory.Entry], list[inventory.Entry]]:
    """Add captures of four harnesses. Return the ones the first copy takes, and the others."""
    wanted = [
        archive.add("mbp", "p/a.jsonl", b'{"a":1}\n'),
        archive.add("mbp", "p/a.jsonl", b'{"a":1}\n{"a":2}\n'),
        archive.add("fw13", "p/a.jsonl", b'{"a":1}\n'),
        archive.add("mbp", "s/r.jsonl", b"codex\n", harness="codex", root_id="codex-sessions"),
    ]
    other = [
        archive.add("mbp", "x.jsonl", b"omp\n", harness="omp", root_id="omp-sessions"),
        archive.add("mbp", "y.jsonl", b"omp 2\n", harness="omp", root_id="omp-sessions"),
        archive.add("gpu", "opencode.db", b"db", harness="opencode", root_id="opencode-database"),
    ]
    return wanted, other


def _mirror(archive: DiskArchive, store: LocalStore, **kw: object) -> MirrorSummary:
    kw.setdefault("harnesses", FIRST_COPY_HARNESSES)
    kw.setdefault("workers", 4)
    return mirror.mirror(archive.root, store, **kw)  # type: ignore[arg-type]


def _get(store: LocalStore, key: str) -> bytes | None:
    try:
        return obstore.get(store, key).bytes().to_bytes()
    except FileNotFoundError:
        return None


def _inventory_keys(store: LocalStore) -> list[list[str]]:
    """Return the payload keys of every inventory, in sequence."""
    result = []
    while (read := inventory.read(store, len(result) + 1)) is not None:
        result.append([e.key for e in read.entries])
    return result


def _assert_mirrored(archive: DiskArchive, store: LocalStore, entry: inventory.Entry) -> None:
    directory = archive.directory(entry)
    ids = (entry.device_id, entry.source_id, entry.capture_id)
    assert _get(store, entry.key) == (directory / "payload").read_bytes()
    assert _get(store, inventory.manifest_key(*ids)) == (directory / "manifest.json").read_bytes()


def _summary(**kw: object) -> MirrorSummary:
    values: dict[str, object] = {
        "inventories_read": 0,
        "captures_seen": 0,
        "manifests_read": 0,
        "payloads_copied": 0,
        "payloads_recovered": 0,
        "bytes_copied": 0,
        "sources_skipped": 0,
        "inventory": None,
        "complete": True,
        "failures": {},
    }
    return MirrorSummary(**(values | kw))  # type: ignore[arg-type]


def test_a_first_run_copies_the_chosen_harnesses_and_writes_one_inventory(
    archive: DiskArchive, store: LocalStore
) -> None:
    wanted, other = _mixed(archive)

    summary = _mirror(archive, store)

    assert summary == _summary(
        captures_seen=7,
        manifests_read=7,
        payloads_copied=4,
        bytes_copied=sum(e.length for e in wanted),
        sources_skipped=3,
        inventory=1,
    )
    for e in wanted:
        _assert_mirrored(archive, store, e)
    for e in other:
        assert _get(store, e.key) is None
    read = inventory.read(store, 1)
    assert read is not None
    assert read.entries == tuple(sorted(wanted, key=lambda e: e.key))
    skipped = mirror._read_skipped(store, 1)
    assert skipped == sorted({(e.source_id, e.harness) for e in other})


def test_a_run_with_nothing_new_reads_no_manifest_and_writes_nothing(
    archive: DiskArchive, store: LocalStore
) -> None:
    _mixed(archive)
    _mirror(archive, store)

    summary = _mirror(archive, store)

    # The walk lists the captures of the four copied sources only.
    assert summary == _summary(inventories_read=1, captures_seen=4)
    assert len(_inventory_keys(store)) == 1
    assert mirror._read_skipped(store, 2) is None


def test_the_walk_does_not_list_the_captures_of_a_skipped_source(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, other = _mixed(archive)
    _mirror(archive, store)
    listed: list[Path] = []
    list_directory = mirror._list

    def recording(path: Path) -> list[str]:
        listed.append(path)
        return list_directory(path)

    monkeypatch.setattr(mirror, "_list", recording)
    _mirror(archive, store)

    skipped_sources = {e.source_id for e in other}
    assert skipped_sources
    assert not [p for p in listed if p.parent.name in skipped_sources]


def test_a_new_capture_of_a_skipped_source_is_not_read(
    archive: DiskArchive, store: LocalStore
) -> None:
    _mixed(archive)
    _mirror(archive, store)
    archive.add("mbp", "x.jsonl", b"omp\nomp\n", harness="omp", root_id="omp-sessions")
    newer = archive.add("mbp", "p/a.jsonl", b"three\n")

    summary = _mirror(archive, store)

    assert summary == _summary(
        inventories_read=1,
        captures_seen=5,
        manifests_read=1,
        payloads_copied=1,
        bytes_copied=newer.length,
        inventory=2,
    )
    assert _inventory_keys(store)[1] == [newer.key]


def test_a_wider_filter_copies_the_sources_an_earlier_run_skipped(
    archive: DiskArchive, store: LocalStore
) -> None:
    _, other = _mixed(archive)
    _mirror(archive, store)

    summary = _mirror(archive, store, harnesses=None)

    assert (summary.manifests_read, summary.payloads_copied, summary.inventory) == (3, 3, 2)
    for e in other:
        _assert_mirrored(archive, store, e)
    assert _mirror(archive, store, harnesses=None).manifests_read == 0


def test_a_crash_before_the_inventory_is_recovered_by_the_next_run(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)

    def crash(*args: object) -> None:
        raise Crash

    with monkeypatch.context() as m:
        m.setattr(inventory, "write", crash)
        with pytest.raises(Crash):
            _mirror(archive, store)
    for e in wanted:
        _assert_mirrored(archive, store, e)
    assert _inventory_keys(store) == []

    summary = _mirror(archive, store)

    assert (summary.payloads_copied, summary.payloads_recovered, summary.inventory) == (0, 4, 1)
    assert sorted(_inventory_keys(store)[0]) == sorted(e.key for e in wanted)


def test_a_crash_between_a_payload_and_its_manifest_is_recovered_by_the_next_run(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)
    put_once = mirror._put_once

    def crash_on_manifest(store: LocalStore, key: str, data: bytes) -> bool:
        if key.endswith("/manifest.json"):
            raise Crash
        return put_once(store, key, data)

    with monkeypatch.context() as m:
        m.setattr(mirror, "_put_once", crash_on_manifest)
        with pytest.raises(Crash):
            _mirror(archive, store, workers=1)
    copied = [e for e in wanted if _get(store, e.key) is not None]
    assert copied
    for e in copied:
        ids = (e.device_id, e.source_id, e.capture_id)
        assert _get(store, inventory.manifest_key(*ids)) is None
    assert _inventory_keys(store) == []

    summary = _mirror(archive, store)

    assert summary.payloads_recovered == len(copied)
    assert summary.payloads_copied + summary.payloads_recovered == 4
    for e in wanted:
        _assert_mirrored(archive, store, e)
    assert sorted(_inventory_keys(store)[0]) == sorted(e.key for e in wanted)


def test_overlapping_runs_copy_each_object_once_and_list_each_capture_once(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)
    for i in range(30):
        wanted.append(archive.add(f"d{i % 3}", f"p/{i}.jsonl", f"{i}\n".encode() * 100))
    read_state = mirror._read_state
    both_read = threading.Barrier(2, timeout=10)

    def read_then_wait(store: LocalStore) -> mirror._State:
        state = read_state(store)
        both_read.wait()
        return state

    monkeypatch.setattr(mirror, "_read_state", read_then_wait)
    summaries: list[MirrorSummary] = []

    def one_run() -> None:
        summaries.append(_mirror(archive, store))

    threads = [threading.Thread(target=one_run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(summaries) == 2
    for s in summaries:
        assert s.failures == {}
        assert s.payloads_copied + s.payloads_recovered == len(wanted)
    assert sum(s.payloads_copied for s in summaries) == len(wanted)
    inventories = _inventory_keys(store)
    assert sorted(k for keys in inventories for k in keys) == sorted(e.key for e in wanted)
    for e in wanted:
        _assert_mirrored(archive, store, e)


def test_a_taken_inventory_number_moves_the_run_to_the_next_one(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)
    elsewhere, _ = DiskArchive(archive.root.parent / "other").stage("w", "q.jsonl", b"w\n")
    read_state = mirror._read_state

    def read_then_take(store: LocalStore) -> mirror._State:
        state = read_state(store)
        inventory.write(store, 1, [elsewhere, wanted[0]])
        return state

    monkeypatch.setattr(mirror, "_read_state", read_then_take)

    summary = _mirror(archive, store)

    assert summary.inventory == 2
    assert sorted(_inventory_keys(store)[1]) == sorted(e.key for e in wanted[1:])


def test_a_run_whose_captures_another_run_listed_writes_no_inventory(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)
    read_state = mirror._read_state

    def read_then_take(store: LocalStore) -> mirror._State:
        state = read_state(store)
        inventory.write(store, 1, wanted)
        return state

    monkeypatch.setattr(mirror, "_read_state", read_then_take)

    assert _mirror(archive, store).inventory is None
    assert len(_inventory_keys(store)) == 1


@pytest.mark.parametrize("change", ["bytes", "longer", "shorter"])
def test_a_payload_that_does_not_match_its_manifest_is_never_copied(
    archive: DiskArchive, store: LocalStore, change: str
) -> None:
    wanted, _ = _mixed(archive)
    bad = wanted[0]
    path = archive.directory(bad) / "payload"
    data = path.read_bytes()
    path.write_bytes(
        {"bytes": data[:-1] + b"!", "longer": data + b"!", "shorter": data[:-1]}[change]
    )

    summary = _mirror(archive, store)

    assert summary.failures == {"PayloadMismatch": 1}
    assert summary.inventory == 1
    assert _get(store, bad.key) is None
    assert sorted(_inventory_keys(store)[0]) == sorted(e.key for e in wanted[1:])
    again = _mirror(archive, store)
    assert (again.manifests_read, again.failures, again.inventory) == (
        1,
        {"PayloadMismatch": 1},
        None,
    )


def test_different_bytes_already_in_the_store_are_not_listed(
    archive: DiskArchive, store: LocalStore
) -> None:
    wanted, _ = _mixed(archive)
    obstore.put(store, wanted[0].key, b"something else")

    summary = _mirror(archive, store)

    assert summary.failures == {"StoredObjectMismatch": 1}
    assert _get(store, wanted[0].key) == b"something else"
    assert wanted[0].key not in _inventory_keys(store)[0]


def test_a_manifest_in_the_wrong_directory_is_refused(
    archive: DiskArchive, store: LocalStore
) -> None:
    entry = archive.add("mbp", "p/a.jsonl", b"a\n")
    moved = archive.directory(entry).parent / ("0" * 64)
    archive.directory(entry).rename(moved)

    summary = _mirror(archive, store)

    assert summary.failures == {"ManifestMismatch": 1}
    assert summary.inventory is None


def test_a_capture_committed_during_the_walk_is_copied_once(
    archive: DiskArchive, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    wanted, _ = _mixed(archive)
    # The receiver creates the source and versions directories before the rename.
    (archive.root / "raw" / "mbp" / ("a" * 64)).mkdir()
    (archive.root / "raw" / "mbp" / ("b" * 64) / "versions").mkdir(parents=True)
    # One capture lands in a device the walk already passed, one in a device it has yet to list.
    late = [archive.stage(d, "late.jsonl", d.encode()) for d in ("fw13", "mbp")]
    real_list = mirror._list

    def list_and_commit(path: Path) -> list[str]:
        if path.name == "mbp":
            for entry, staging in late:
                archive.commit(entry, staging)
        return real_list(path)

    monkeypatch.setattr(mirror, "_list", list_and_commit)
    first = _mirror(archive, store, workers=1)
    monkeypatch.setattr(mirror, "_list", real_list)
    second = _mirror(archive, store)

    assert first.failures == second.failures == {}
    assert (first.payloads_copied, second.payloads_copied) == (len(wanted) + 1, 1)
    assert _inventory_keys(store)[1] == [late[0][0].key]
    everything = wanted + [e for e, _ in late]
    listed = [k for keys in _inventory_keys(store) for k in keys]
    assert sorted(listed) == sorted(e.key for e in everything)
    for e in everything:
        _assert_mirrored(archive, store, e)


def test_unexpected_names_in_the_archive_are_ignored(
    archive: DiskArchive, store: LocalStore
) -> None:
    entry = archive.add("mbp", "p/a.jsonl", b"a\n")
    raw = archive.root / "raw"
    (raw / ".DS_Store").write_bytes(b"")
    (raw / "bad device").mkdir()
    (raw / "mbp" / "not-a-source").mkdir()
    (archive.directory(entry).parent / ".pending-1").write_bytes(b"")

    summary = _mirror(archive, store)

    assert (summary.captures_seen, summary.payloads_copied, summary.failures) == (1, 1, {})


def test_a_capture_limit_splits_the_copy_into_complete_runs(
    archive: DiskArchive, store: LocalStore
) -> None:
    wanted, _ = _mixed(archive)

    runs = []
    while not (runs and runs[-1].complete):
        runs.append(_mirror(archive, store, max_captures=2))

    assert [(r.manifests_read, r.complete) for r in runs] == [
        (2, False),
        (2, False),
        (2, False),
        (1, True),
    ]
    listed = [k for keys in _inventory_keys(store) for k in keys]
    assert sorted(listed) == sorted(e.key for e in wanted)


def test_payloads_larger_than_the_memory_budget_are_copied(
    archive: DiskArchive, store: LocalStore
) -> None:
    big = [archive.add("mbp", f"big/{i}.jsonl", os.urandom(64 * 1024)) for i in range(6)]

    summary = _mirror(archive, store, memory_budget=1024)

    assert (summary.payloads_copied, summary.failures) == (6, {})
    for e in big:
        _assert_mirrored(archive, store, e)


def test_the_budget_never_holds_more_than_its_limit() -> None:
    budget = mirror._Budget(100)
    held = peak = 0
    lock = threading.Lock()

    def take(size: int) -> None:
        nonlocal held, peak
        with budget.hold(size):
            with lock:
                held += min(size, 100)
                peak = max(peak, held)
            threading.Event().wait(0.001)
            with lock:
                held -= min(size, 100)

    threads = [threading.Thread(target=take, args=(s,)) for s in [30, 60, 500, 40] * 10]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert peak <= 100


def test_the_command_prints_counts_and_no_path(archive: DiskArchive, tmp_path: Path) -> None:
    wanted, _ = _mixed(archive)
    bucket = tmp_path / "bucket"
    bucket.mkdir()

    def command() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "agent_traces.mirror"],
            env={**os.environ, "ARCHIVE_DIR": str(archive.root), "OBJECT_STORE_URL": str(bucket)},
            capture_output=True,
            text=True,
            check=False,
        )

    result = command()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["payloads_copied"] == len(wanted)

    bad = archive.add("mbp", "p/bad.jsonl", b"bad\n")
    (archive.directory(bad) / "payload").write_bytes(b"changed")
    result = command()
    assert result.returncode == 1
    assert json.loads(result.stdout)["failures"] == {"PayloadMismatch": 1}
    assert bad.capture_id in result.stderr
    for text in (result.stdout, result.stderr):
        assert str(tmp_path) not in text
        assert "p/bad.jsonl" not in text


def test_the_command_reports_a_missing_archive_by_class_only(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "agent_traces.mirror"],
        env={
            **os.environ,
            "ARCHIVE_DIR": str(tmp_path / "nowhere"),
            "OBJECT_STORE_URL": str(tmp_path),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert json.loads(result.stdout) == {"error": "FileNotFoundError"}
    assert str(tmp_path) not in result.stdout + result.stderr


def test_a_mirrored_archive_is_discovered_and_loaded(
    archive: DiskArchive, store: LocalStore, db: psycopg.Connection
) -> None:
    for name in FIXTURE_NAMES:
        for c in fixture_captures(name):
            archive.add(f"device-{name}", c.path.removeprefix("projects/"), c.data)
    archive.add("mbp", "x.jsonl", b"omp\n", harness="omp", root_id="omp-sessions")

    mirrored = _mirror(archive, store)
    summary = run(store, db)

    files = sum(len(profile(n)["files"]) for n in FIXTURE_NAMES)
    assert (mirrored.payloads_copied, mirrored.inventory, mirrored.failures) == (files, 1, {})
    assert summary == Summary(
        inventories_read=1,
        captures_discovered=files,
        traces_processed=3,
        traces_skipped=0,
        failures={},
        harnesses={
            "claude-code": {
                "processed": 3,
                "skipped": 0,
                "failed": 0,
                "duplicate": 0,
                "refused": 0,
            },
            "codex": {"processed": 0, "skipped": 0, "failed": 0, "duplicate": 0, "refused": 0},
        },
    )
    stored = db.execute("SELECT sha256, byte_length FROM raw_files ORDER BY 1").fetchall()
    db.rollback()
    expected = sorted(
        (hashlib.sha256(c.data).hexdigest(), len(c.data))
        for n in FIXTURE_NAMES
        for c in fixture_captures(n)
    )
    assert stored == expected


def test_open_store_trusts_the_ca_file_and_writes_conditionally(tmp_path, monkeypatch) -> None:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(CA)
    monkeypatch.setenv("OBJECT_STORE_CA_FILE", str(ca_file))
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://127.0.0.1:8555")
    store = mirror.open_store("s3://raw")
    assert store.config["conditional_put"] == "etag"
    assert bytes(store.client_options["root_certificate"]) == ca_file.read_bytes()


def test_open_store_opens_a_local_directory(tmp_path) -> None:
    assert isinstance(mirror.open_store(str(tmp_path)), LocalStore)
