"""Compressed payloads: Codex renames a finished session file to .jsonl.zst."""

import hashlib

import pytest
import zstandard

from agent_traces.payload import PayloadError, decode, is_compressed
from agent_traces.scrub import ScrubError, scrub
from support import capture, jsonl

LINES = [{"type": "session_meta", "payload": {"id": "x"}}, {"type": "event_msg", "n": 2}]


def test_a_plain_payload_is_returned_unchanged() -> None:
    data = jsonl(LINES)

    assert not is_compressed(data)
    assert decode(data) is data


def test_a_compressed_payload_is_decompressed_across_frames() -> None:
    first, second = jsonl(LINES[:1]), jsonl(LINES[1:])
    compressor = zstandard.ZstdCompressor()
    data = compressor.compress(first) + compressor.compress(second)

    assert is_compressed(data)
    assert decode(data) == first + second


def test_a_payload_larger_than_the_limit_raises() -> None:
    data = zstandard.ZstdCompressor().compress(b"x" * 1000)

    with pytest.raises(PayloadError, match="exceeds"):
        decode(data, limit=999)


def test_a_truncated_payload_raises() -> None:
    data = zstandard.ZstdCompressor().compress(jsonl(LINES) * 100)

    with pytest.raises(PayloadError, match="ends inside a frame"):
        decode(data[: len(data) // 2])


def test_a_corrupt_compressed_payload_fails_the_scrub() -> None:
    data = zstandard.ZstdCompressor().compress(jsonl(LINES))[:4] + b"\xff" * 40

    with pytest.raises(ScrubError, match="cannot decompress"):
        scrub([capture("rollout.jsonl.zst", data)])


def test_scrub_reads_a_compressed_file_and_keeps_the_captured_hash() -> None:
    data = zstandard.ZstdCompressor().compress(jsonl(LINES))

    (plain,) = scrub([capture("rollout.jsonl", jsonl(LINES))]).files
    (packed,) = scrub([capture("rollout.jsonl.zst", data)]).files

    assert packed.lines == plain.lines
    assert (packed.sha256, packed.byte_length) == (hashlib.sha256(data).hexdigest(), len(data))
