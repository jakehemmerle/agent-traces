"""Helpers for the tests that read the Codex fixtures."""

import hashlib
import json

import zstandard

from agent_traces import codex
from agent_traces.trace import SourceFile
from support import FIXTURE_DEVICE, REPO_ROOT, Archive, sha

CODEX_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "codex"
CODEX_FIXTURE_NAMES = ("compaction", "plain", "resumed", "subagent", "tools")

# The fixture folder of each archive root.
ROOTS = {"sessions": codex.SESSIONS_ROOT, "archived_sessions": codex.ARCHIVED_ROOT}


def codex_files(name: str) -> list[tuple[str, str, bytes]]:
    """Return a Codex fixture's files as (root id, path under the root, bytes), sorted by path."""
    root = CODEX_FIXTURES / name
    out = []
    for path in sorted(root.rglob("*.jsonl")):
        folder, relative = path.relative_to(root).as_posix().split("/", 1)
        out.append((ROOTS[folder], relative, path.read_bytes()))
    return out


def codex_lines(name: str) -> dict[str, list[dict]]:
    """Return each file's lines, keyed by its path under its root."""
    return {
        relative: [json.loads(x) for x in data.decode().removesuffix("\n").split("\n")]
        for _, relative, data in codex_files(name)
    }


def read_codex_fixture(name: str) -> list[SourceFile]:
    """Read a Codex fixture as parser input, without the scrub stage."""
    sources = []
    for _, relative, data in codex_files(name):
        source_id = sha(relative)
        sources.append(
            SourceFile(
                device_id=FIXTURE_DEVICE,
                capture_id=sha(source_id + hashlib.sha256(data).hexdigest()),
                source_id=source_id,
                harness=codex.HARNESS,
                relative_path=relative.encode(),
                sha256=hashlib.sha256(data).hexdigest(),
                byte_length=len(data),
                lines=tuple(json.loads(x) for x in data.decode().removesuffix("\n").split("\n")),
                scrub_version=None,
            )
        )
    return sources


def compress(data: bytes) -> bytes:
    return zstandard.ZstdCompressor().compress(data)


# Every fake id in the Codex fixtures starts with this.
FAKE_ID_PREFIX = "00000000-0000-4000-8000-"


def with_ids(text: str, ids: int) -> str:
    """Return ``text`` with the fixtures' fake ids moved to their own range ``ids``.

    A thread id names one thread on every device, so two fixtures in one
    archive need distinct ids unless they are meant to be copies of one thread.
    """
    return text.replace(FAKE_ID_PREFIX, f"{ids:08x}-0000-4000-8000-") if ids else text


def add_codex_fixture(
    archive: Archive, name: str, device_id: str, *, compressed: bool = False, ids: int = 0
):
    """Commit every file of a Codex fixture under ``device_id``, as Codex names it on disk.

    ``ids`` moves the fixture's ids to their own range (``with_ids``).
    """
    return [
        archive.add(
            device_id,
            with_ids(relative, ids) + (".zst" if compressed else ""),
            compress(raw) if compressed else raw,
            harness=codex.ARCHIVE_HARNESS,
            root_id=root_id,
        )
        for root_id, relative, data in codex_files(name)
        for raw in [with_ids(data.decode(), ids).encode()]
    ]


def codex_profile(name: str) -> dict:
    return json.loads((CODEX_FIXTURES / name / "profile.json").read_text())
