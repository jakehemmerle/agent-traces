"""Turn one real Codex thread tree into a content-free test fixture.

Usage::

    python -m agent_traces.codex_skeleton ROLLOUT_FILE OUT_DIR

``ROLLOUT_FILE`` is any file of the root thread, under ``CODEX_HOME/sessions``
or ``CODEX_HOME/archived_sessions``, compressed or not. The tool collects every
segment file of that thread and of each thread that it spawned, directly or
not, from both trees. It writes them uncompressed under ``OUT_DIR`` with the
same layout, the date folders set to 2026/01/01, and fake ids in the file
names, plus ``OUT_DIR/profile.json``.

It walks every value with the rules in ``LINE``, as ``agent_traces.skeleton``
does for Claude Code, with two more kinds of rule:

- ``Either`` picks an enum for a string and a rule for an object, for a key
  such as ``source`` that holds either.
- ``TOOL_OUTPUT`` handles a tool's output. A string that holds a JSON object
  is decoded, walked with ``OUTPUT_JSON``, and encoded again. Any other string
  keeps only the lines that say how the tool exited, such as
  ``Process exited with code 1``, and becomes a placeholder after them. The
  parser reads a call's error state from those lines.

The tool compares a structural profile of its input and its output, and the
parsed rows of both, and refuses to write anything if they differ.
"""

import argparse
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_traces import codex
from agent_traces.payload import decode
from agent_traces.skeleton import (
    BOOLEAN,
    ID,
    NUMBER,
    OPAQUE,
    TIMESTAMP,
    _differences,
    _dump,
    _Skeleton,
    _split,
)
from agent_traces.trace import SourceFile


@dataclass(frozen=True, slots=True)
class Either:
    """A string from ``values``, or an object walked with ``mapping``."""

    values: frozenset[str]
    mapping: dict[str, Any]


MARKED = "marked"

# Lines that a tool writes to say how it exited. They hold fixed words and a
# number, never transcript content.
MARKER = re.compile(
    r"^(?:Process exited with code -?\d{1,4}|Exit code: -?\d{1,4}"
    r"|Script (?:completed|failed|running)|apply_patch verification failed)$"
)
_MARKER_SEARCH = re.compile(
    r"^(?:Process exited with code -?\d{1,4}|Exit code: -?\d{1,4})$", re.MULTILINE
)
_PREFIXES = (
    "Script completed",
    "Script failed",
    "Script running",
    "apply_patch verification failed",
)

VERSION = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,4}(?:-alpha(?:\.\d{1,4}){1,3})?")

# Built-in Codex tools. MCP tools and any other name become placeholders,
# because server and tool names can name private systems.
TOOL_NAMES = frozenset(
    {
        "apply_patch",
        "close_agent",
        "exec",
        "exec_command",
        "followup_task",
        "interrupt_agent",
        "list_agents",
        "request_user_input",
        "send_input",
        "send_message",
        "shell",
        "sleep",
        "spawn_agent",
        "update_plan",
        "view_image",
        "wait",
        "wait_agent",
        "write_stdin",
    }
)
STATUS = frozenset({"completed", "failed", "in_progress", "incomplete", "declined"})

USAGE: dict[str, Any] = {
    key: NUMBER
    for key in (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    )
}

CONTENT_BLOCK: dict[str, Any] = {
    "type": frozenset(codex.BLOCK_KINDS),
    "text": OPAQUE,
    "image_url": OPAQUE,
    "encrypted_content": OPAQUE,
    "detail": frozenset({"auto", "low", "high", "original"}),
}


OUTPUT_JSON: dict[str, Any] = {
    # spawn_agent names the thread that it started.
    "agent_id": ID,
    "nickname": OPAQUE,
    "task_name": OPAQUE,
    # apply_patch writes its output and exit code as JSON.
    "output": MARKED,
    "metadata": {"exit_code": NUMBER, "duration_seconds": NUMBER},
}

TOOL_OUTPUT = "tool-output"

# A block of a tool output. Its text is read like an output string.
OUTPUT_BLOCK: dict[str, Any] = {**CONTENT_BLOCK, "text": TOOL_OUTPUT}

SUBAGENT = Either(
    frozenset({"review", "compact"}),
    {
        "thread_spawn": {
            "parent_thread_id": ID,
            "depth": NUMBER,
            "agent_path": OPAQUE,
            "agent_nickname": OPAQUE,
            "agent_role": OPAQUE,
        }
    },
)
SOURCE = Either(frozenset({"vscode", "cli", "exec", "mcp"}), {"subagent": SUBAGENT})

ITEM: dict[str, Any] = {
    "type": frozenset(codex.EVENT_ITEMS),
    "id": ID,
    "status": STATUS,
    "agent_thread_id": ID,
    "receiver_thread_ids": ID,
    "sender_thread_id": ID,
    "kind": frozenset({"started", "completed", "interacted", "interrupted"}),
    "tool": frozenset({"spawn_agent", "wait", "send_input", "close_agent", "wait_agent"}),
    "exit_code": NUMBER,
}

PAYLOAD_TYPES = frozenset(
    {
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
        "custom_tool_call",
        "custom_tool_call_output",
        "agent_message",
        "web_search_call",
        "tool_search_call",
        "tool_search_output",
        "additional_tools",
        "configuration_update",
        "item_completed",
        "token_count",
        "task_started",
        "task_complete",
        "thread_settings_applied",
        "thread_goal_updated",
        "turn_aborted",
        "verified_answer",
    }
    | codex.REALTIME_ITEMS
)

PAYLOAD: dict[str, Any] = {
    "type": PAYLOAD_TYPES,
    # Ids that link lines, files, and threads.
    "id": ID,
    "session_id": ID,
    "thread_id": ID,
    "threadId": ID,
    "turn_id": ID,
    "turnId": ID,
    "root_turn_id": ID,
    "response_id": ID,
    "call_id": ID,
    "forked_from_id": ID,
    "parent_thread_id": ID,
    "window_id": ID,
    "first_window_id": ID,
    "previous_window_id": ID,
    "compaction_response_id": ID,
    "realtime_session_id": ID,
    "item_id": ID,
    "timestamp": TIMESTAMP,
    "cli_version": VERSION,
    "source": SOURCE,
    "role": frozenset(codex.ROLES),
    "status": STATUS,
    "phase": frozenset({"commentary", "final_answer"}),
    "reason": frozenset({"interrupted", "replaced", "review_ended"}),
    "collaboration_mode_kind": frozenset({"default", "plan", "pair_programming", "execute"}),
    "subagent_history_start_ordinal": NUMBER,
    "window_number": NUMBER,
    "model_context_window": NUMBER,
    "context_window": NUMBER,
    "duration_ms": NUMBER,
    "time_to_first_token_ms": NUMBER,
    "content_token_count": NUMBER,
    "trigger_turn": BOOLEAN,
    "full": BOOLEAN,
    "content": CONTENT_BLOCK,
    "summary": {"type": frozenset({"summary_text"}), "text": OPAQUE},
    "name": TOOL_NAMES,
    "output": TOOL_OUTPUT,
    "item": ITEM,
    "usage": USAGE,
    "turn_token_usage": USAGE,
    "thread_token_usage": USAGE,
    "info": {
        "last_token_usage": USAGE,
        "total_token_usage": USAGE,
        "model_context_window": NUMBER,
        "last_usage_includes_reasoning": BOOLEAN,
    },
    "internal_chat_message_metadata_passthrough": {
        "turn_id": ID,
        "create_time": OPAQUE,
        "content_item_kinds": OPAQUE,
        "content_item_metadata": OPAQUE,
    },
    "git": {"branch": OPAQUE, "commit_hash": OPAQUE, "repository_url": OPAQUE},
    # Keys that survive with an opaque value: text, paths, names, tool inputs,
    # settings, and epoch times.
    "action": OPAQUE,
    "agent_nickname": OPAQUE,
    "agent_path": OPAQUE,
    "agent_role": OPAQUE,
    "arguments": OPAQUE,
    "author": OPAQUE,
    "base_instructions": OPAQUE,
    # Model names can name models that are not public.
    "model": OPAQUE,
    "completed_at": OPAQUE,
    "cwd": OPAQUE,
    "encrypted_content": OPAQUE,
    "error": OPAQUE,
    "execution": OPAQUE,
    "goal": OPAQUE,
    "input": OPAQUE,
    "last_agent_message": OPAQUE,
    "message": OPAQUE,
    "namespace": OPAQUE,
    "originator": OPAQUE,
    "rate_limits": OPAQUE,
    "recipient": OPAQUE,
    "replacement_history": OPAQUE,
    "started_at": OPAQUE,
    "state": OPAQUE,
    "text": OPAQUE,
    "thread_settings": OPAQUE,
    "tools": OPAQUE,
}

LINE: dict[str, Any] = {
    "type": frozenset(codex.LINE_TYPES),
    "timestamp": TIMESTAMP,
    "ordinal": NUMBER,
    "payload": PAYLOAD,
    "metadata": OPAQUE,
}


def _markers(text: str) -> list[str]:
    """Return the lines of ``text`` that say how a tool exited."""
    found = [p for p in _PREFIXES if text.startswith(p)]
    found += _MARKER_SEARCH.findall(text.split("\nOutput:", 1)[0])
    return found


def _skeleton_json(value: str) -> dict[str, Any] | None:
    """Return the JSON object that a tool output string holds, if it holds one."""
    if not value.startswith("{"):
        return None
    try:
        decoded = json.loads(value)
    except ValueError:
        return None
    return decoded if isinstance(decoded, dict) else None


class _CodexSkeleton(_Skeleton):
    def collect(self, value: Any, rule: Any) -> None:
        if isinstance(rule, Either):
            rule = rule.mapping if isinstance(value, dict | list) else rule.values
        if rule == TOOL_OUTPUT:
            if isinstance(value, str) and (decoded := _skeleton_json(value)) is not None:
                return super().collect(decoded, OUTPUT_JSON)
            rule = OUTPUT_BLOCK if isinstance(value, list) else OPAQUE
        super().collect(value, rule)

    def convert(self, value: Any, rule: Any, key: str = "") -> Any:
        if isinstance(rule, Either):
            rule = rule.mapping if isinstance(value, dict | list) else rule.values
        if rule == TOOL_OUTPUT:
            if isinstance(value, list):
                return [self.convert(item, OUTPUT_BLOCK, key) for item in value]
            if isinstance(value, str):
                decoded = _skeleton_json(value)
                if decoded is None:
                    return self.convert(value, MARKED, key)
                converted = self.convert(decoded, OUTPUT_JSON, key)
                return json.dumps(converted, ensure_ascii=False, separators=(",", ":"))
            rule = OPAQUE
        if rule == MARKED and isinstance(value, str):
            if not value:
                return value
            placeholder = self._placeholder(self.strings, value, "str-{:05d}")
            return "\n".join([*_markers(value), placeholder])
        return super().convert(value, rule, key)


# Structural profile ---------------------------------------------------------


def _payload(line: dict[str, Any]) -> dict[str, Any]:
    payload = line.get("payload")
    return payload if isinstance(payload, dict) else {}


def _file_profile(lines: list[dict[str, Any]]) -> dict[str, Any]:
    line_types: Counter[str] = Counter()
    payload_types: Counter[str] = Counter()
    item_types: Counter[str] = Counter()
    item_statuses: Counter[str] = Counter()
    blocks: Counter[str] = Counter()
    markers: Counter[str] = Counter()
    counts: Counter[str] = Counter()
    calls: set[str] = set()
    meta = _payload(lines[0]) if lines else {}
    start = meta.get("subagent_history_start_ordinal")
    if not (
        meta.get("forked_from_id") and len(lines) > 1 and lines[1].get("type") == "session_meta"
    ):
        start = None
    turns: set[str] = set()
    for line in lines:
        kind = str(line.get("type"))
        p = _payload(line)
        line_types[kind] += 1
        if kind in ("response_item", "event_msg", "realtime_item"):
            payload_types[f"{kind}:{p.get('type')}"] += 1
        if isinstance(start, int) and isinstance(line.get("ordinal"), int):
            counts["copied_lines"] += line["ordinal"] < start
        for name in ("turn_id",):
            if isinstance(p.get(name), str):
                turns.add(p[name])
        if kind == "response_item":
            for block in p.get("content") or [] if isinstance(p.get("content"), list) else []:
                if isinstance(block, dict):
                    blocks[f"{p.get('type')}:{p.get('role')}:{block.get('type')}"] += 1
            if isinstance(p.get("call_id"), str):
                if p.get("type", "").endswith("_output"):
                    counts["outputs"] += 1
                    counts["outputs_paired"] += p["call_id"] in calls
                else:
                    calls.add(p["call_id"])
            output = p.get("output")
            texts = [output] if isinstance(output, str) else []
            texts += [
                b.get("text")
                for b in output or []
                if isinstance(output, list)
                and isinstance(b, dict)
                and isinstance(b.get("text"), str)
            ]
            for text in texts:
                for marker in _markers(text):
                    markers[re.sub(r"-?\d+", "N", marker)] += 1
                decoded = _skeleton_json(text)
                if decoded is not None and isinstance(decoded.get("agent_id"), str):
                    counts["spawn_outputs_naming_a_thread"] += 1
        if kind == "event_msg" and p.get("type") == "item_completed":
            item = p.get("item") if isinstance(p.get("item"), dict) else {}
            item_types[str(item.get("type"))] += 1
            if "status" in item:
                item_statuses[str(item.get("status"))] += 1
            counts["items_with_a_call_id"] += item.get("id") in calls
        if kind == "event_msg" and p.get("type") == "token_count":
            counts["token_counts_with_usage"] += isinstance(p.get("info"), dict)
        if kind == "compacted":
            counts["compacted_with_summary"] += bool(p.get("message"))
    source = meta.get("source")
    return {
        "lines": len(lines),
        "line_types": dict(line_types),
        "payload_types": dict(payload_types),
        "item_types": dict(item_types),
        "item_statuses": dict(item_statuses),
        "content_blocks": dict(blocks),
        "exit_markers": dict(markers),
        "turns": len(turns),
        "harness_version": meta.get("cli_version"),
        "subagent": isinstance(source, dict),
        "forked": bool(meta.get("forked_from_id")),
        **counts,
    }


def profile(files: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Return structural counts for one thread tree, keyed by relative file path."""
    threads = {name: _payload(lines[0]).get("id") for name, lines in files.items() if lines}
    parents = {
        name: codex._spawned_by(_payload(lines[0])) for name, lines in files.items() if lines
    }
    known = set(threads.values())
    return {
        "files": {name: _file_profile(lines) for name, lines in files.items()},
        "threads": len(known),
        "files_whose_parent_thread_is_here": sum(p in known for p in parents.values()),
    }


def _parsed_shape(files: list[tuple[str, list[dict[str, Any]]]]) -> dict[str, Any]:
    """Return what the parser makes of the files, without content, ids, hashes, or names.

    A file is named by its position in ``files``.
    """
    sources = [
        SourceFile(
            device_id="skeleton",
            capture_id="0" * 64,
            source_id=f"{i:064x}",
            harness=codex.HARNESS,
            relative_path=name.encode(),
            sha256=f"{i:064x}",
            byte_length=0,
            lines=tuple(lines),
            scrub_version=None,
        )
        for i, (name, lines) in enumerate(files)
    ]
    parsed = codex.parse(sources)
    index = {s.sha256: i for i, s in enumerate(sources)}
    by_session = {s.session_id: index[s.source_sha256] for s in parsed.sessions}
    keep = ("ordinal", "role", "kind", "is_copied_context", "line_no", "block_index")
    return {
        "messages": [
            [index[m.source_sha256], *(getattr(m, name) for name in keep), m.turn_id is None]
            for m in parsed.messages
        ],
        "tool_calls": [
            [index[c.source_sha256], c.line_no, c.name, c.is_error, c.result_text is None]
            for c in parsed.tool_calls
        ],
        "usage": [
            [index[u.source_sha256], u.line_no, u.input_tokens, u.output_tokens]
            for u in parsed.usage
        ],
        "compactions": [[index[c.source_sha256], c.line_no] for c in parsed.compactions],
        "sessions": [
            [
                index[s.source_sha256],
                by_session.get(s.parent_session_id),
                s.parent_tool_call_id is None,
            ]
            for s in parsed.sessions
        ],
    }


# Collecting and writing -----------------------------------------------------


def _read(path: Path) -> list[dict[str, Any]]:
    text = decode(path.read_bytes()).decode()
    lines = []
    for n, raw in enumerate(_split(text), 1):
        line = json.loads(raw) if raw.strip() else None
        if not isinstance(line, dict):
            raise SystemExit(f"line {n} of {path.name} is not a JSON object")
        lines.append(line)
    return lines


def _home(path: Path) -> Path:
    for parent in path.resolve().parents:
        if parent.name in ("sessions", "archived_sessions"):
            return parent.parent
    raise SystemExit(f"{path} is not under a Codex sessions or archived_sessions folder")


def _tree(rollout: Path) -> list[tuple[Path, str]]:
    """Return every file of the thread tree, as (path, root folder name), root thread first."""
    home = _home(rollout)
    by_thread: dict[str, list[tuple[Path, str]]] = {}
    parents: dict[str, str | None] = {}
    for folder in ("sessions", "archived_sessions"):
        for path in sorted((home / folder).rglob("rollout-*.jsonl*")):
            key = codex.segment_key(path.name)
            if key is None:
                continue
            header = codex.read_header(path.read_bytes())
            by_thread.setdefault(header.thread_id, []).append((path, folder))
            parents[header.thread_id] = header.parent_thread_id
    key = codex.segment_key(rollout.name)
    if key is None:
        raise SystemExit(f"{rollout.name} is not a Codex rollout file name")
    order, pending = [], [codex.thread_of(key)]
    while pending:
        thread = pending.pop(0)
        order.append(thread)
        pending += sorted(t for t, p in parents.items() if p == thread)
    return [entry for thread in order for entry in sorted(by_thread[thread])]


def build(rollout: Path) -> tuple[dict[str, str], dict[str, Any], _CodexSkeleton]:
    """Return the fixture files as {relative path: text}, the profile, and the report."""
    tree = _tree(rollout)
    sources = {path: _read(path) for path, _ in tree}
    skeleton = _CodexSkeleton()
    names = {}
    for path, folder in tree:
        key = codex.segment_key(path.name)
        assert key is not None
        fake = "_".join(skeleton.fake_id(part) for part in key.split("_"))
        dates = "2026/01/01/" if folder == "sessions" else ""
        names[path] = f"{folder}/{dates}rollout-2026-01-01T00-00-00-{fake}.jsonl"
    for lines in sources.values():
        for line in lines:
            skeleton.collect(line, LINE)
    converted = {names[p]: [skeleton.convert(x, LINE) for x in xs] for p, xs in sources.items()}
    texts = {name: _dump(lines) for name, lines in converted.items()}
    original = {names[path]: lines for path, lines in sources.items()}
    after_lines = {name: [json.loads(x) for x in _split(text)] for name, text in texts.items()}
    real_names = [(path.name, lines) for path, lines in sources.items()]
    checks = {
        "profile": (profile(original), profile(after_lines)),
        "parsed rows": (_parsed_shape(real_names), _parsed_shape(list(after_lines.items()))),
    }
    for what, (before, after) in checks.items():
        if before != after:
            raise SystemExit(
                f"refusing to write: the output's {what} differ from the input's at "
                + ", ".join(_differences(before, after)[:20])
            )
    return texts, checks["profile"][1], skeleton


def _report(skeleton: _CodexSkeleton) -> None:
    def show(title: str, counts: Counter[str]) -> None:
        print(f"{title}: {sum(counts.values())}", file=sys.stderr)
        for name, n in sorted(counts.items()):
            print(f"  {name} x{n}", file=sys.stderr)

    show("keys replaced where the rules expect known keys", skeleton.unknown_keys)
    print(f"keys replaced inside opaque values: {skeleton.opaque_keys}", file=sys.stderr)
    show("strings replaced at enum keys, by key", skeleton.enum_misses)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent_traces.codex_skeleton",
        description="Turn a real Codex thread tree into a content-free test fixture.",
    )
    parser.add_argument("rollout", type=Path, help="any file of the root thread")
    parser.add_argument("out", type=Path, help="the fixture directory to create")
    args = parser.parse_args(argv)
    if args.out.exists() and any(args.out.iterdir()):
        parser.error(f"{args.out} is not empty")

    texts, result, skeleton = build(args.rollout)
    _report(skeleton)
    for name, text in texts.items():
        path = args.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    profile_text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    (args.out / "profile.json").write_text(profile_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
