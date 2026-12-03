"""Guard the committed Claude Code fixtures, however they were made.

These tests read the files under tests/fixtures/claude-code/ and the rules in
agent_traces.skeleton. They never run the tool.
"""

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest

from agent_traces import skeleton

FIXTURES = Path(__file__).parent / "fixtures" / "claude-code"
FIXTURE_DIRS = sorted(p for p in FIXTURES.iterdir() if p.is_dir())
FILE_NAME = re.compile(
    r"projects/project-1/(?P<s>00000000-0000-4000-8000-\d{12})"
    r"(\.jsonl|/subagents/agent-(0{6,}\d{1,6}|id-\d{6})\.jsonl)"
)


class _Allowlist:
    """Every key name, enum value, and pattern that the rules let survive."""

    def __init__(self) -> None:
        self.keys: set[str] = set()
        self.values: dict[str, set[str]] = defaultdict(set)
        self.patterns: dict[str, list[re.Pattern[str]]] = defaultdict(list)
        self.numbers: set[str] = set()
        self.booleans: set[str] = set()
        self._add(skeleton.LINE, set())

    def _add(self, rules: dict[str, Any], seen: set[int]) -> None:
        seen.add(id(rules))
        for key, rule in rules.items():
            self.keys.add(key)
            if isinstance(rule, dict):
                if id(rule) not in seen:
                    self._add(rule, seen)
            elif isinstance(rule, frozenset):
                self.values[key] |= rule
            elif isinstance(rule, re.Pattern):
                self.patterns[key].append(rule)
            elif rule == skeleton.NUMBER:
                self.numbers.add(key)
            elif rule == skeleton.BOOLEAN:
                self.booleans.add(key)


ALLOWLIST = _Allowlist()


def _generated(value: str) -> bool:
    return bool(
        value == ""
        or skeleton.STRING_PLACEHOLDER.fullmatch(value)
        or skeleton.FAKE_ID.fullmatch(value)
    )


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
        allowed = (
            _generated(value)
            or value in ALLOWLIST.values[key]
            or any(p.fullmatch(value) for p in ALLOWLIST.patterns[key])
            or (key == "timestamp" and skeleton.TIMESTAMP_FORMAT.fullmatch(value))
        )
        return [] if allowed else [f"{where}: {value!r} at {key!r}"]
    return []


def _files(fixture: Path) -> dict[str, list[dict[str, Any]]]:
    """Read a fixture's session files, top-level file first."""
    paths = sorted(
        fixture.rglob("*.jsonl"), key=lambda p: (p.parent.name == "subagents", p.as_posix())
    )
    files = {}
    for path in paths:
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
    assert [p.name for p in FIXTURE_DIRS] == [
        "compaction",
        "fork",
        "late-types",
        "progress",
        "subagent",
        "v2-0",
    ]


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_holds_only_allowlisted_or_generated_values(fixture: Path) -> None:
    violations = []
    for name, lines in _files(fixture).items():
        for n, line in enumerate(lines, 1):
            violations += _violations(line, "", f"{name}:{n}")
    assert violations == []


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_file_names_are_generated(fixture: Path) -> None:
    names = [p.relative_to(fixture).as_posix() for p in fixture.rglob("*") if p.is_file()]
    sessions = set()
    for name in names:
        if name == "profile.json":
            continue
        match = FILE_NAME.fullmatch(name)
        assert match, name
        sessions.add(match["s"])
    assert len(sessions) == 1
    assert "profile.json" in names


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_timestamps_start_at_the_shifted_epoch(fixture: Path) -> None:
    stamps = [t for lines in _files(fixture).values() for t in _timestamps(lines)]
    assert min(stamps).startswith("2026-01-01T00:00:00")


@pytest.mark.parametrize("fixture", FIXTURE_DIRS, ids=lambda p: p.name)
def test_fixture_matches_its_committed_profile(fixture: Path) -> None:
    committed = json.loads((fixture / "profile.json").read_text(encoding="utf-8"))
    assert skeleton.profile(_files(fixture)) == committed
