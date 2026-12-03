"""Guard the committed Codex fixtures, however they were made.

These tests read the files under tests/fixtures/codex/ and the rules in
agent_traces.codex_skeleton. They never run the tool.
"""

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from agent_traces import codex_skeleton, skeleton
from codex_support import CODEX_FIXTURES, codex_profile

FIXTURE_DIRS = sorted(p for p in CODEX_FIXTURES.iterdir() if p.is_dir())
_FAKE_UUID = r"00000000-0000-4000-8000-\d{12}"
FILE_NAME = re.compile(
    rf"(sessions/2026/01/01/|archived_sessions/)rollout-2026-01-01T00-00-00-"
    rf"{_FAKE_UUID}(_{_FAKE_UUID})?\.jsonl"
)
MARKED = re.compile(rf"(?:(?:{codex_skeleton.MARKER.pattern[1:-1]})\n)*str-\d{{5,}}")


class _Allowlist:
    """Every key name, enum value, and pattern that the rules let survive."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.values: dict[str, set[str]] = defaultdict(set)
        self.patterns: dict[str, list[re.Pattern[str]]] = defaultdict(list)
        self.numbers: set[str] = set()
        self.booleans: set[str] = set()
        self.timestamps: set[str] = set()
        self.outputs: set[str] = set()
        self._add(codex_skeleton.LINE, set())
        self._add(codex_skeleton.OUTPUT_JSON, set())
        self._add(codex_skeleton.OUTPUT_BLOCK, set())

    def _rule(self, key: str, rule: Any, seen: set[int]) -> None:
        if isinstance(rule, codex_skeleton.Either):
            self.values[key] |= rule.values
            self._add(rule.mapping, seen)
        elif isinstance(rule, dict):
            self._add(rule, seen)
        elif isinstance(rule, frozenset):
            self.values[key] |= rule
        elif isinstance(rule, re.Pattern):
            self.patterns[key].append(rule)
        elif rule == skeleton.NUMBER:
            self.numbers.add(key)
        elif rule == skeleton.BOOLEAN:
            self.booleans.add(key)
        elif rule == skeleton.TIMESTAMP:
            self.timestamps.add(key)
        elif rule in (codex_skeleton.TOOL_OUTPUT, codex_skeleton.MARKED):
            self.outputs.add(key)

    def _add(self, rules: dict[str, Any], seen: set[int]) -> None:
        if id(rules) in seen:
            return
        seen.add(id(rules))
        for key, rule in rules.items():
            self.keys.add(key)
            self._rule(key, rule, seen)


ALLOWLIST = _Allowlist()


def _generated(value: str) -> bool:
    return bool(
        value == ""
        or skeleton.STRING_PLACEHOLDER.fullmatch(value)
        or skeleton.FAKE_ID.fullmatch(value)
    )


def _output(value: str, where: str) -> list[str] | None:
    """Check a string at a tool output key. None means it is not an output's shape."""
    if MARKED.fullmatch(value):
        return []
    if value.startswith("{"):
        try:
            decoded = json.loads(value)
        except ValueError:
            return None
        if isinstance(decoded, dict):
            return _violations(decoded, "", f"{where} (embedded JSON)")
    return None


def _violations(value: Any, key: str, where: str) -> list[str]:
    """Return a description of every key and value that the rules do not allow."""
    if isinstance(value, dict):
        out = []
        for k, item in value.items():
            if not (
                k in ALLOWLIST.keys
                or skeleton.KEY_PLACEHOLDER.fullmatch(k)
                or skeleton.FAKE_ID.fullmatch(k)
            ):
                out.append(f"{where}: key {k!r}")
            out += _violations(item, k, where)
        return out
    if isinstance(value, list):
        return [v for item in value for v in _violations(item, key, where)]
    if isinstance(value, bool):
        return [f"{where}: true at {key!r}"] if value and key not in ALLOWLIST.booleans else []
    if isinstance(value, int | float):
        return [f"{where}: {value} at {key!r}"] if value and key not in ALLOWLIST.numbers else []
    if isinstance(value, str):
        if (
            _generated(value)
            or value in ALLOWLIST.values[key]
            or any(p.fullmatch(value) for p in ALLOWLIST.patterns[key])
            or (key in ALLOWLIST.timestamps and skeleton.TIMESTAMP_FORMAT.fullmatch(value))
        ):
            return []
        if key in ALLOWLIST.outputs and (found := _output(value, where)) is not None:
            return found
        return [f"{where}: {value!r} at {key!r}"]
    return []


def _files(fixture: Path) -> dict[str, list[dict[str, Any]]]:
    files = {}
    for path in sorted(fixture.rglob("*.jsonl")):
        text = path.read_text(encoding="utf-8")
        files[path.relative_to(fixture).as_posix()] = [
            json.loads(line) for line in text.removesuffix("\n").split("\n")
        ]
    return files


def _timestamps(value: Any) -> list[str]:
    if isinstance(value, dict):
        own = [value["timestamp"]] if isinstance(value.get("timestamp"), str) else []
        return own + [t for item in value.values() for t in _timestamps(item)]
    if isinstance(value, list):
        return [t for item in value for t in _timestamps(item)]
    return []


def test_fixtures_exist() -> None:
    assert [p.name for p in FIXTURE_DIRS] == ["compaction", "plain", "resumed", "subagent", "tools"]


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_holds_only_allowlisted_or_generated_values(fixture: Path) -> None:
    violations = []
    for name, lines in _files(fixture).items():
        for n, line in enumerate(lines, 1):
            violations += _violations(line, "", f"{name}:{n}")
    assert violations == []


def test_the_guard_rejects_content_at_an_output_key() -> None:
    assert _violations({"output": "Process exited with code 0\nsecret text"}, "", "x") != []
    assert _violations({"output": '{"output":"secret text"}'}, "", "x") != []
    assert _violations({"output": "Process exited with code 1\nstr-00001"}, "", "x") == []


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_file_names_are_generated(fixture: Path) -> None:
    names = [p.relative_to(fixture).as_posix() for p in fixture.rglob("*") if p.is_file()]
    assert "profile.json" in names
    for name in names:
        assert name == "profile.json" or FILE_NAME.fullmatch(name), name


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_timestamps_start_at_the_shifted_epoch(fixture: Path) -> None:
    stamps = [t for lines in _files(fixture).values() for t in _timestamps(lines)]
    assert min(stamps).startswith("2026-01-01T00:00:00")


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_matches_its_committed_profile(fixture: Path) -> None:
    assert codex_skeleton.profile(_files(fixture)) == codex_profile(fixture.name)
