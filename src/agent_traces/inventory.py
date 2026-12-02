"""Read and write the inventory objects that the mirror job leaves in the bucket.

ADR 0006 defines the format. After each run the mirror job writes one object,
``inventory/<sequence>.jsonl``, with a ten-digit zero-padded sequence that
starts at 1. Each line names one payload that the run copied, with the fields
of its manifest that discovery needs, so discovery never fetches a manifest:

    {"key":"raw/<device>/<source>/versions/<capture>/payload","length":123,
     "sha256":"<hex>","harness":"claude","root_id":"claude-projects",
     "relative_path_base64":"<base64>","capture_ended":"<RFC 3339>"}

The line is one compact JSON object with exactly these keys. The field names
after ``key`` are the receiver's manifest field names, and the values are
copied from the manifest unchanged. ``entry_from_manifest`` makes an entry from
a manifest, and ``write`` and ``read`` move one inventory in and out of an
object store. Both directions check every field, and the reader rejects a line
with a missing or an extra key.
"""

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import obstore
from obstore.exceptions import NotFoundError
from obstore.store import ObjectStore

PREFIX = "inventory/"
SEQUENCE_DIGITS = 10

# The receiver accepts these device ids and builds storage paths from them.
_DEVICE = re.compile(r"[A-Za-z0-9_-]+")
_HASH = re.compile(r"[0-9a-f]{64}")
_KEY = re.compile(
    r"raw/(?P<device>[A-Za-z0-9_-]+)/(?P<source>[0-9a-f]{64})"
    r"/versions/(?P<capture>[0-9a-f]{64})/payload"
)
FIELDS = (
    "key",
    "length",
    "sha256",
    "harness",
    "root_id",
    "relative_path_base64",
    "capture_ended",
)


class InventoryError(Exception):
    """An inventory or a manifest does not match the format."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def source_id(harness: str, root_id: str, relative_path: bytes) -> str:
    """Return the archive's id for a source, as wire contract v1 defines it."""
    return _sha256(harness.encode() + b"\0" + root_id.encode() + b"\0" + relative_path)


def capture_id(source: str, payload_sha256: str) -> str:
    """Return the archive's id for one version of a source, as wire contract v1 defines it."""
    return _sha256(source.encode() + b"\0" + payload_sha256.encode())


def payload_key(device_id: str, source: str, capture: str) -> str:
    return f"raw/{device_id}/{source}/versions/{capture}/payload"


def manifest_key(device_id: str, source: str, capture: str) -> str:
    return f"raw/{device_id}/{source}/versions/{capture}/manifest.json"


def inventory_key(sequence: int) -> str:
    if not 1 <= sequence < 10**SEQUENCE_DIGITS:
        raise InventoryError(f"inventory sequence {sequence} is out of range")
    return f"{PREFIX}{sequence:0{SEQUENCE_DIGITS}d}.jsonl"


@dataclass(frozen=True, slots=True, kw_only=True)
class Entry:
    """One payload that a mirror run copied, and what discovery needs from its manifest."""

    device_id: str
    source_id: str
    capture_id: str
    length: int
    sha256: str
    harness: str
    root_id: str
    relative_path: bytes
    # The manifest's capture_ended, unchanged. Go writes RFC 3339 with up to
    # nine fractional digits, and Python keeps six of them.
    capture_ended: str

    def __post_init__(self) -> None:
        if not _DEVICE.fullmatch(self.device_id):
            raise InventoryError("device id is not a valid receiver device id")
        for name in ("source_id", "capture_id", "sha256"):
            if not _HASH.fullmatch(getattr(self, name)):
                raise InventoryError(f"{name} is not lowercase SHA-256 hex")
        if type(self.length) is not int or self.length < 0:
            raise InventoryError("length is not a non-negative integer")
        if not self.harness or not self.root_id:
            raise InventoryError("harness and root id must not be empty")
        if source_id(self.harness, self.root_id, self.relative_path) != self.source_id:
            raise InventoryError("source id does not match the harness, root and path")
        if capture_id(self.source_id, self.sha256) != self.capture_id:
            raise InventoryError("capture id does not match the source id and payload hash")
        try:
            captured = datetime.fromisoformat(self.capture_ended)
        except ValueError:
            raise InventoryError("capture_ended is not an RFC 3339 time") from None
        if captured.tzinfo is None:
            raise InventoryError("capture_ended has no time zone")

    @property
    def key(self) -> str:
        return payload_key(self.device_id, self.source_id, self.capture_id)

    @property
    def captured_at(self) -> datetime:
        return datetime.fromisoformat(self.capture_ended)

    def to_line(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "length": self.length,
            "sha256": self.sha256,
            "harness": self.harness,
            "root_id": self.root_id,
            "relative_path_base64": base64.b64encode(self.relative_path).decode(),
            "capture_ended": self.capture_ended,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class Inventory:
    sequence: int
    sha256: str
    entries: tuple[Entry, ...]


def _base64(value: object) -> bytes:
    if not isinstance(value, str):
        raise InventoryError("relative_path_base64 is not a string")
    try:
        path = base64.b64decode(value, validate=True)
    except binascii.Error:
        raise InventoryError("relative_path_base64 is not standard base64") from None
    if not path or path.startswith(b"/") or b"\0" in path:
        raise InventoryError("relative path is empty, absolute or holds NUL")
    return path


def _entry(
    device_id: object, capture: object, declaration: Mapping[str, Any], key: str = ""
) -> Entry:
    values = {
        "device_id": device_id,
        "source_id": declaration.get("source_id"),
        "capture_id": capture,
        "length": declaration.get("length"),
        "sha256": declaration.get("sha256"),
        "harness": declaration.get("harness"),
        "root_id": declaration.get("root_id"),
        "capture_ended": declaration.get("capture_ended"),
    }
    for name, value in values.items():
        if name != "length" and not isinstance(value, str):
            raise InventoryError(f"{name} is not a string")
    entry = Entry(**values, relative_path=_base64(declaration.get("relative_path_base64")))
    if key and key != entry.key:
        raise InventoryError("key does not match the device, source and capture ids")
    return entry


def entry_from_manifest(manifest: bytes) -> Entry:
    """Return the inventory entry for a capture from its ``manifest.json``.

    The receiver writes the manifest as ``{"device", "capture_id",
    "declaration"}``, and the declaration holds the capture's fields.
    """
    try:
        receipt = json.loads(manifest)
    except ValueError:
        raise InventoryError("manifest is not JSON") from None
    declaration = receipt.get("declaration") if isinstance(receipt, dict) else None
    if not isinstance(declaration, dict):
        raise InventoryError("manifest has no declaration object")
    return _entry(receipt.get("device"), receipt.get("capture_id"), declaration)


def encode(entries: Iterable[Entry]) -> bytes:
    lines = (json.dumps(e.to_line(), separators=(",", ":")) + "\n" for e in entries)
    return "".join(lines).encode()


def decode(data: bytes) -> tuple[Entry, ...]:
    """Return the entries of an inventory object, or raise ``InventoryError``."""
    try:
        text = data.decode()
    except UnicodeDecodeError:
        raise InventoryError("inventory is not UTF-8") from None
    if text and not text.endswith("\n"):
        raise InventoryError("inventory does not end with a newline")
    entries = []
    for line_no, raw in enumerate(text.split("\n")[:-1], 1):
        try:
            try:
                line = json.loads(raw)
            except ValueError:
                raise InventoryError("not JSON") from None
            if not isinstance(line, dict) or sorted(line) != sorted(FIELDS):
                raise InventoryError(f"keys are not {list(FIELDS)}")
            match = _KEY.fullmatch(line["key"]) if isinstance(line["key"], str) else None
            if match is None:
                raise InventoryError("key is not a payload key")
            entries.append(
                _entry(match["device"], match["capture"], line | {"source_id": match["source"]})
            )
        except InventoryError as error:
            raise InventoryError(f"line {line_no}: {error}") from None
    return tuple(entries)


def write(store: ObjectStore, sequence: int, entries: Sequence[Entry]) -> None:
    """Write inventory ``sequence``. An inventory that already exists is never replaced."""
    obstore.put(store, inventory_key(sequence), encode(entries), mode="create")


def read(store: ObjectStore, sequence: int) -> Inventory | None:
    """Return inventory ``sequence``, or None if the store has no such object."""
    try:
        data = obstore.get(store, inventory_key(sequence)).bytes().to_bytes()
    except (NotFoundError, FileNotFoundError):
        return None
    try:
        entries = decode(data)
    except InventoryError as error:
        raise InventoryError(f"{inventory_key(sequence)}: {error}") from None
    return Inventory(sequence=sequence, sha256=_sha256(data), entries=entries)
