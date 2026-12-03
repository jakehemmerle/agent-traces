"""Turn a captured payload into the bytes of the file that the harness wrote.

The archive keeps a compressed source compressed. Codex compresses a finished
session file with Zstandard and renames it from ``.jsonl`` to ``.jsonl.zst``,
so a payload can be either. ``decode`` recognizes Zstandard by its magic
number, not by the path, and returns every other payload unchanged.
"""

import zstandard

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# A cap on the decompressed size, so a corrupt or hostile frame cannot exhaust
# memory. The largest local Codex session measured on 2026-12-03 was far below.
MAX_DECOMPRESSED = 4 << 30
# Compressed bytes per step. A step's output is bounded by the format's ratio.
_CHUNK = 1 << 16


class PayloadError(Exception):
    """A payload claims to be compressed but cannot be decompressed."""


def is_compressed(data: bytes) -> bool:
    return data.startswith(ZSTD_MAGIC)


def decode(data: bytes, limit: int = MAX_DECOMPRESSED) -> bytes:
    """Return ``data`` decompressed if it is Zstandard, else ``data`` itself.

    It reads every frame, and it raises ``PayloadError`` for a frame that is
    cut short, so a truncated file never parses as a shorter one.
    """
    if not is_compressed(data):
        return data
    out = bytearray()
    view = memoryview(data)
    pos = 0
    decompressor = zstandard.ZstdDecompressor()
    try:
        while pos < len(data):
            frame = decompressor.decompressobj()
            while not frame.eof:
                if pos >= len(data):
                    raise PayloadError("the compressed payload ends inside a frame")
                chunk = view[pos : pos + _CHUNK]
                pos += len(chunk)
                out += frame.decompress(chunk)
                if len(out) > limit:
                    raise PayloadError(f"decompressed payload exceeds {limit} bytes")
            pos -= len(frame.unused_data)
    except zstandard.ZstdError as error:
        raise PayloadError(f"cannot decompress the payload: {error}") from None
    return bytes(out)
