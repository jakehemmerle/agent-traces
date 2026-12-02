"""The inventory format from ADR 0006: entries from receiver manifests, written and read back."""

import base64
import json
from pathlib import Path

import pytest
from obstore.exceptions import AlreadyExistsError

from agent_traces import inventory
from support import (
    CAPTURED_AT,
    CLAUDE_HARNESS,
    CLAUDE_ROOT,
    Archive,
    fixture_captures,
    receiver_manifest,
)

SESSION = "project-1/00000000-0000-4000-8000-000000000001.jsonl"


def test_an_entry_from_a_manifest_names_the_payload_and_keeps_its_fields(
    tmp_path: Path,
) -> None:
    archive = Archive(tmp_path)
    data = fixture_captures("fork")[0].data
    entry = archive.add("mbp", SESSION, data)

    manifest = json.loads((tmp_path / entry.key).with_name("manifest.json").read_bytes())
    declaration = manifest["declaration"]
    assert entry.key == "/".join(
        ["raw", "mbp", declaration["source_id"], "versions", manifest["capture_id"], "payload"]
    )
    assert (tmp_path / entry.key).read_bytes() == data
    assert (entry.harness, entry.root_id) == (CLAUDE_HARNESS, CLAUDE_ROOT)
    assert entry.relative_path == SESSION.encode()
    assert (entry.length, entry.sha256) == (declaration["length"], declaration["sha256"])
    assert entry.capture_ended == declaration["capture_ended"]


def test_an_inventory_reads_back_as_written(tmp_path: Path) -> None:
    archive = Archive(tmp_path)
    entries = [archive.add("mbp", SESSION, b"{}\n"), archive.add("work", "x/y.jsonl", b"")]
    archive.publish()

    read = inventory.read(archive.store, 1)

    assert read is not None
    assert read.entries == tuple(entries)
    data = (tmp_path / "inventory" / "0000000001.jsonl").read_bytes()
    assert [json.loads(x)["key"] for x in data.splitlines()] == [e.key for e in entries]


def test_a_missing_inventory_reads_as_none(tmp_path: Path) -> None:
    assert inventory.read(Archive(tmp_path).store, 1) is None


def test_an_inventory_is_never_replaced(tmp_path: Path) -> None:
    archive = Archive(tmp_path)
    archive.add("mbp", SESSION, b"{}\n")
    archive.publish()

    with pytest.raises(AlreadyExistsError):
        inventory.write(archive.store, 1, [])


def _line(**changes: object) -> bytes:
    manifest = receiver_manifest(
        "mbp", CLAUDE_HARNESS, CLAUDE_ROOT, SESSION.encode(), b"{}\n", CAPTURED_AT
    )
    line = inventory.entry_from_manifest(manifest).to_line() | changes
    return (json.dumps({k: v for k, v in line.items() if v is not None}) + "\n").encode()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"extra": 1}, "keys are not"),
        ({"capture_ended": None}, "keys are not"),
        ({"length": "3"}, "length"),
        ({"sha256": "0" * 64}, "capture id does not match"),
        ({"root_id": "claude-sessions"}, "source id does not match"),
        ({"relative_path_base64": base64.b64encode(b"/abs").decode()}, "absolute"),
        ({"key": "raw/mbp/x/versions/y/manifest.json"}, "not a payload key"),
        ({"capture_ended": "2026-12-01T04:00:00"}, "time zone"),
    ],
)
def test_the_reader_rejects_a_line_that_breaks_the_format(
    changes: dict[str, object], message: str
) -> None:
    assert inventory.decode(_line())

    with pytest.raises(inventory.InventoryError, match=f"line 1: .*{message}"):
        inventory.decode(_line(**changes))


def test_the_reader_rejects_an_inventory_without_a_final_newline() -> None:
    with pytest.raises(inventory.InventoryError, match="newline"):
        inventory.decode(_line().removesuffix(b"\n"))
