"""Turn one real Claude Code session into a content-free test fixture.

Usage::

    python -m agent_traces.skeleton SESSION_FILE OUT_DIR

``SESSION_FILE`` is a session's top-level ``<session-uuid>.jsonl``. The tool
also reads ``<session-uuid>/subagents/*.jsonl`` next to it. It writes the same
layout under ``OUT_DIR/projects/project-1/`` with fake names, plus
``OUT_DIR/profile.json``.

Every JSON value goes through one walk that follows the rules in ``LINE``:

- A key survives only where a rule names it. Any other key becomes ``key-NNNN``,
  and its value is opaque.
- A string at an ``ID`` key is an id. Every whole string or key equal to an id,
  anywhere, becomes a fake id of the same shape.
- A string at an enum key survives only if the rule's set or pattern allows it.
- A ``TIMESTAMP`` moves by one constant, so the earliest is 2026-01-01T00:00:00Z.
- A number survives only at a ``NUMBER`` key, and a boolean only at a
  ``BOOLEAN`` key. Elsewhere they become 0 and false.
- Every other non-empty string becomes ``str-NNNNN``.
- An ``OPAQUE`` value keeps its key and its shape, and nothing else.

The tool compares a structural profile of its input and its output, and the
rows that the parser makes of each, and refuses to write anything if either
differs.
"""

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from agent_traces import claude_code
from agent_traces.trace import SourceFile

ID = "id"
TIMESTAMP = "timestamp"
NUMBER = "number"
BOOLEAN = "boolean"
OPAQUE = "opaque"

type Rule = str | frozenset[str] | re.Pattern[str] | dict[str, Rule]

MODEL = re.compile(r"claude-[a-z0-9.-]{1,40}|<synthetic>")
VERSION = re.compile(r"\d{1,3}\.\d{1,3}\.\d{1,4}")

# Built-in Claude Code tools. MCP tools and any other name become placeholders,
# because server and tool names can name private systems.
TOOL_NAMES = frozenset(
    {
        "Agent",
        "AskUserQuestion",
        "Bash",
        "BashOutput",
        "CronCreate",
        "CronDelete",
        "CronList",
        "Edit",
        "EnterPlanMode",
        "EnterWorktree",
        "ExitPlanMode",
        "ExitWorktree",
        "Glob",
        "Grep",
        "KillShell",
        "LS",
        "ListMcpResourcesTool",
        "Monitor",
        "MultiEdit",
        "NotebookEdit",
        "NotebookRead",
        "Read",
        "ReadMcpResourceTool",
        "ScheduleWakeup",
        "SendMessage",
        "Skill",
        "SlashCommand",
        "Task",
        "TaskOutput",
        "TaskStop",
        "TodoWrite",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
        "Write",
    }
)
EFFORT = frozenset({"low", "medium", "high", "xhigh", "max"})

USAGE: dict[str, Rule] = {
    "input_tokens": NUMBER,
    "output_tokens": NUMBER,
    "cache_creation_input_tokens": NUMBER,
    "cache_read_input_tokens": NUMBER,
    "cache_creation": {
        "ephemeral_1h_input_tokens": NUMBER,
        "ephemeral_5m_input_tokens": NUMBER,
    },
    "output_tokens_details": {"thinking_tokens": NUMBER},
    "server_tool_use": {"web_fetch_requests": NUMBER, "web_search_requests": NUMBER},
    "service_tier": frozenset({"standard", "priority", "batch"}),
    "speed": frozenset({"standard", "fast"}),
    "inference_geo": frozenset({"global"}),
    "iterations": OPAQUE,
    "fallback_credit": OPAQUE,
}

BLOCK: dict[str, Rule] = {
    "type": frozenset(
        {
            "text",
            "thinking",
            "redacted_thinking",
            "tool_use",
            "tool_result",
            "image",
            "document",
            "tool_reference",
            "tool_addition",
            "server_tool_use",
            "web_search_tool_result",
            "fallback",
        }
    ),
    "id": ID,
    "tool_use_id": ID,
    "name": TOOL_NAMES,
    "tool_name": TOOL_NAMES,
    "is_error": BOOLEAN,
    "caller": {"type": frozenset({"direct"})},
    # A fallback block names the models that a response switched between.
    "from": MODEL,
    "to": MODEL,
    "text": OPAQUE,
    "thinking": OPAQUE,
    "signature": OPAQUE,
    "data": OPAQUE,
    "input": OPAQUE,
    "source": OPAQUE,
}
BLOCK["content"] = BLOCK  # A tool result holds a string or a list of blocks.

MESSAGE: dict[str, Rule] = {
    "id": ID,
    "type": frozenset({"message"}),
    "role": frozenset({"user", "assistant", "system"}),
    "model": MODEL,
    "content": BLOCK,
    "stop_reason": frozenset(
        {
            "end_turn",
            "tool_use",
            "max_tokens",
            "stop_sequence",
            "pause_turn",
            "refusal",
            "model_context_window_exceeded",
        }
    ),
    "stop_sequence": OPAQUE,
    "stop_details": OPAQUE,
    "usage": USAGE,
    "container": OPAQUE,
    "context_management": OPAQUE,
    "diagnostics": OPAQUE,
    "output_config": {"effort": EFFORT},
}

COMPACT_METADATA: dict[str, Rule] = {
    "trigger": frozenset({"manual", "auto"}),
    "preTokens": NUMBER,
    "postTokens": NUMBER,
    "cumulativeDroppedTokens": NUMBER,
    "durationMs": NUMBER,
    "preCompactDiscoveredTools": TOOL_NAMES,
    "preCompactOrganizationsCoverStart": BOOLEAN,
    "preservedMessages": {"allUuids": ID, "uuids": ID, "anchorUuid": ID},
    "preservedSegment": {"anchorUuid": ID, "headUuid": ID, "tailUuid": ID},
}

LINE_TYPES = frozenset(
    {
        "user",
        "assistant",
        "system",
        "attachment",
        "summary",
        "file-history-snapshot",
        "progress",
        "api-request",
        "api-request-blob",
        "api-request-shape",
        "last-prompt",
        "custom-title",
        "atis-latch",
        "queue-operation",
        "agent-name",
        "mode",
        "tools-used",
        "cost-state",
        "ai-title",
        "permission-mode",
        "pr-link",
        "bridge-session",
        "file-history-delta",
        "frame-link",
        "artifact-comment-monitor",
        "artifact-autoreact-ledger",
    }
)

ATTACHMENT_TYPES = frozenset(
    {
        "agent_listing_delta",
        "auto_mode",
        "auto_mode_exit",
        "bash_output_audience_note",
        "batching_reminder_sent",
        "command_permissions",
        "compact_file_reference",
        "companion_intro",
        "credential_org",
        "date",
        "date_change",
        "deferred_tools_delta",
        "deferred_tools_record",
        "diagnostics",
        "directory",
        "dynamic_skill",
        "edited_text_file",
        "environment",
        "file",
        "goal_status",
        "hook_additional_context",
        "hook_blocking_error",
        "hook_cancelled",
        "hook_non_blocking_error",
        "hook_success",
        "instructions",
        "invoked_skills",
        "mcp_instructions_delta",
        "model",
        "nested_memory",
        "plan_file_reference",
        "plan_mode",
        "plan_mode_exit",
        "plan_mode_reentry",
        "prompt_snapshot",
        "queued_command",
        "read_truncation_notice",
        "remote_session_change",
        "session_context",
        "silent_turn_reminder",
        "skill_listing",
        "task_reminder",
        "task_status",
        "thinking_drop",
        "todo_reminder",
        "total_tokens_reminder",
        "ultra_effort_enter",
        "ultra_effort_exit",
        "ultrathink_effort",
        "workflow_keyword_request",
    }
)

PROGRESS_TYPES = frozenset(
    {
        "agent_progress",
        "bash_progress",
        "hook_progress",
        "mcp_progress",
        "query_update",
        "search_results_received",
        "waiting_for_task",
    }
)

LINE: dict[str, Rule] = {
    "type": LINE_TYPES,
    "subtype": frozenset(
        {
            "agents_killed",
            "api_error",
            "away_summary",
            "bridge_status",
            "compact_boundary",
            "informational",
            "local_command",
            "microcompact_boundary",
            "model_refusal_fallback",
            "scheduled_task_fire",
            "stop_hook_summary",
            "turn_duration",
        }
    ),
    # Ids that link lines within a file and across the files of one session.
    "uuid": ID,
    "parentUuid": ID,
    "logicalParentUuid": ID,
    "leafUuid": ID,
    "sessionId": ID,
    "agentId": ID,
    "requestId": ID,
    "requestRef": ID,
    "promptId": ID,
    "turnPromptId": ID,
    "turnAttributionKey": ID,
    "messageId": ID,
    "sourceToolAssistantUUID": ID,
    "sourceToolUseID": ID,
    "toolUseID": ID,
    "parentToolUseID": ID,
    "snapshotMessageId": ID,
    "interruptedMessageId": ID,
    "refusedUserMessageUuid": ID,
    "retractedMessageUuids": ID,
    "supersedesUuids": ID,
    "commandUuid": ID,
    "deliveryId": ID,
    "mergedSendUuids": ID,
    "id": ID,
    "base": ID,
    "tail": ID,
    "hash": ID,
    "shapeHash": ID,
    "requestDigest": ID,
    "timestamp": TIMESTAMP,
    "version": VERSION,
    "requestedModel": MODEL,
    "userType": frozenset({"external", "internal"}),
    "madeBy": frozenset({"model"}),
    "effort": EFFORT,
    "perTurnEffort": EFFORT,
    "promptCacheRequested": frozenset({"5m", "1h"}),
    "thinkingDisplay": frozenset({"summarized", "omitted"}),
    "attributionAgent": frozenset(
        {"general-purpose", "Explore", "Plan", "statusline-setup", "claude-code-guide"}
    ),
    "level": frozenset({"info", "notice", "suggestion", "warning", "error"}),
    "renderedRole": frozenset({"system", "user"}),
    "operation": frozenset({"enqueue", "dequeue", "remove", "popAll"}),
    "reason": frozenset({"absorbed_mid_turn"}),
    "mode": frozenset({"normal", "plan"}),
    "permissionMode": frozenset(
        {"default", "acceptEdits", "bypassPermissions", "plan", "auto", "dontAsk"}
    ),
    "promptSource": frozenset({"sdk", "system"}),
    "turnOrigin": frozenset({"sdk", "task_notification"}),
    "rowSource": frozenset({"harness", "local", "recorded"}),
    "querySource": frozenset({"sdk", "agent:builtin:general-purpose"}),
    "mcpCallNotReadOnly": frozenset({"declared"}),
    "toolDenialKind": frozenset({"user-rejected"}),
    "tools": TOOL_NAMES,
    "isSidechain": BOOLEAN,
    "isMeta": BOOLEAN,
    "isCompactSummary": BOOLEAN,
    "isVisibleInTranscriptOnly": BOOLEAN,
    "isApiErrorMessage": BOOLEAN,
    "isSnapshotUpdate": BOOLEAN,
    "sandboxed": BOOLEAN,
    "hasOutput": BOOLEAN,
    "preventedContinuation": BOOLEAN,
    "turnCompanion": BOOLEAN,
    "queueSkipAttachments": BOOLEAN,
    "queueSkipSlashCommands": BOOLEAN,
    "queueTranscriptOnly": BOOLEAN,
    "renderedBesideToolResult": BOOLEAN,
    "echoWireToolInputs": BOOLEAN,
    "hasUnknownModelCost": BOOLEAN,
    "holdsPersonsWords": BOOLEAN,
    "apiBlockIndex": NUMBER,
    "thinkingDurationMs": NUMBER,
    "toolInputStreamMs": NUMBER,
    "hookCount": NUMBER,
    "keep": NUMBER,
    "retryAttempt": NUMBER,
    "maxRetries": NUMBER,
    "retryInMs": NUMBER,
    "message": MESSAGE,
    "compactMetadata": COMPACT_METADATA,
    "forkedFrom": {"messageUuid": ID, "sessionId": ID},
    "origin": {
        "kind": frozenset({"coordinator", "task-notification"}),
        "producer": frozenset({"session-task"}),
        "runId": ID,
    },
    "permissionDecision": {
        "decision": frozenset({"accept", "reject"}),
        "grantScope": frozenset({"once", "session"}),
        "reasonCode": frozenset({"unknown"}),
        "reasonType": frozenset({"mode", "rule"}),
        "source": frozenset({"config", "user_temporary"}),
    },
    "turnPosition": {"promptIndex": NUMBER, "turnIndex": NUMBER},
    "attachment": {"type": ATTACHMENT_TYPES},
    # A progress line's payload. Only its type survives.
    "data": {"type": PROGRESS_TYPES},
    # Keys that survive with an opaque value: text, paths, names, tool results,
    # request bodies, and epoch times.
    "agentName": OPAQUE,
    "atis": OPAQUE,
    "attributionMcpServer": OPAQUE,
    "attributionMcpTool": OPAQUE,
    "attributionSkill": OPAQUE,
    "cacheControl": OPAQUE,
    "commandTextBlocks": OPAQUE,
    "content": OPAQUE,
    "cwd": OPAQUE,
    "customTitle": OPAQUE,
    "entrypoint": OPAQUE,
    "error": OPAQUE,
    "failedHookErrorIndexes": OPAQUE,
    "gitBranch": OPAQUE,
    "hookAdditionalContext": OPAQUE,
    "hookErrors": OPAQUE,
    "hookInfos": OPAQUE,
    "lastPrompt": OPAQUE,
    "mcpMeta": OPAQUE,
    "modelUsage": OPAQUE,
    "params": OPAQUE,
    "rendered": OPAQUE,
    "renderedInHumanTurn": OPAQUE,
    "sentAtMs": OPAQUE,
    "shape": OPAQUE,
    "slug": OPAQUE,
    "snapshot": OPAQUE,
    "source": OPAQUE,
    "startTime": OPAQUE,
    "stopReason": OPAQUE,
    "summary": OPAQUE,
    "thread": OPAQUE,
    # The result of a spawn call names its subagent. A parser needs that key.
    "toolUseResult": {"agentId": ID},
    "totalAPIDuration": OPAQUE,
    "totalAPIDurationWithoutRetries": OPAQUE,
    "totalCostUSD": OPAQUE,
    "totalDuration": OPAQUE,
    "totalLinesAdded": OPAQUE,
    "totalLinesRemoved": OPAQUE,
    "totalToolDuration": OPAQUE,
    "wakeupSource": OPAQUE,
    "wireIngestContext": OPAQUE,
    "wireToolInputs": OPAQUE,
}

# The grammar of generated values. tests/test_fixtures.py checks committed
# fixtures against these and the rules above.
KEY_PLACEHOLDER = re.compile(r"key-\d{4,}")
STRING_PLACEHOLDER = re.compile(r"str-\d{5,}")
FAKE_ID = re.compile(
    r"00000000-0000-4000-8000-\d{12}|(toolu|srvtoolu|msg|req)_0{6,}\d{1,6}|0{6,}\d{1,6}|id-\d{6}"
)
TIMESTAMP_FORMAT = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?Z")
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PREFIXED = re.compile(r"(toolu|srvtoolu|msg|req)_([A-Za-z0-9]{12,})")
_HEX = re.compile(r"[0-9a-f]{12,}")


def _parse_timestamp(value: str) -> tuple[datetime, int] | None:
    match = TIMESTAMP_FORMAT.fullmatch(value)
    if match is None:
        return None
    fraction = match[2] or ""
    moment = datetime.fromisoformat(match[1]).replace(tzinfo=UTC)
    return moment + timedelta(microseconds=int(fraction.ljust(6, "0") or 0)), len(fraction)


def _format_timestamp(moment: datetime, digits: int) -> str:
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if digits:
        text += "." + f"{moment.microsecond:06d}"[:digits]
    return text + "Z"


class _Skeleton:
    def __init__(self) -> None:
        self.ids: dict[str, str] = {}
        self.strings: dict[str, str] = {}
        self.keys: dict[str, str] = {}
        self.earliest: datetime | None = None
        self.unknown_keys: Counter[str] = Counter()
        self.opaque_keys = 0
        self.enum_misses: Counter[str] = Counter()

    def fake_id(self, value: str) -> str:
        if value not in self.ids:
            n = len(self.ids) + 1
            if _UUID.fullmatch(value):
                fake = f"00000000-0000-4000-8000-{n:012d}"
            elif match := _PREFIXED.fullmatch(value):
                fake = f"{match[1]}_{n:0{len(match[2])}d}"
            elif _HEX.fullmatch(value):
                fake = f"{n:0{len(value)}d}"
            else:
                fake = f"id-{n:06d}"
            self.ids[value] = fake
        return self.ids[value]

    def collect(self, value: Any, rule: Rule) -> None:
        """Record every id and the earliest timestamp."""
        if isinstance(value, list):
            for item in value:
                self.collect(item, rule)
        elif isinstance(value, dict):
            for key, item in value.items():
                self.collect(item, rule.get(key, OPAQUE) if isinstance(rule, dict) else OPAQUE)
        elif isinstance(value, str) and value:
            if rule == ID:
                self.fake_id(value)
            elif rule == TIMESTAMP and (parsed := _parse_timestamp(value)):
                self.earliest = min(parsed[0], self.earliest or parsed[0])

    def convert(self, value: Any, rule: Rule, key: str = "") -> Any:
        if isinstance(value, list):
            return [self.convert(item, rule, key) for item in value]
        if isinstance(value, dict):
            known = rule if isinstance(rule, dict) else {}
            out = {}
            for k, item in value.items():
                if k in known:
                    out[k] = self.convert(item, known[k], k)
                    continue
                if known:
                    self.unknown_keys[k] += 1
                else:
                    self.opaque_keys += 1
                new_key = self.ids.get(k) or self._placeholder(self.keys, k, "key-{:04d}")
                out[new_key] = self.convert(item, OPAQUE, new_key)
            return out
        if isinstance(value, bool):
            return value if rule == BOOLEAN else False
        if isinstance(value, int | float):
            return value if rule == NUMBER else type(value)(0)
        if isinstance(value, str):
            return self._string(value, rule, key)
        return value

    def _string(self, value: str, rule: Rule, key: str) -> str:
        if not value:
            return value
        if isinstance(rule, frozenset) and value in rule:
            return value
        if isinstance(rule, re.Pattern) and rule.fullmatch(value):
            return value
        if rule == TIMESTAMP and self.earliest and (parsed := _parse_timestamp(value)):
            return _format_timestamp(EPOCH + (parsed[0] - self.earliest), parsed[1])
        if value in self.ids:
            return self.ids[value]
        if isinstance(rule, frozenset | re.Pattern):
            self.enum_misses[key] += 1
        return self._placeholder(self.strings, value, "str-{:05d}")

    @staticmethod
    def _placeholder(table: dict[str, str], value: str, template: str) -> str:
        if value not in table:
            table[value] = template.format(len(table) + 1)
        return table[value]


def _read(path: Path) -> list[dict[str, Any]]:
    lines = []
    for n, raw in enumerate(_split(path.read_text(encoding="utf-8")), 1):
        line = json.loads(raw) if raw.strip() else None
        if not isinstance(line, dict):
            raise SystemExit(f"line {n} of {path.name} is not a JSON object")
        lines.append(line)
    return lines


def _split(text: str) -> list[str]:
    """Split JSON Lines on newlines only. str.splitlines also splits on U+2028."""
    return text.removesuffix("\n").split("\n") if text else []


def _dump(lines: list[Any]) -> str:
    return "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n" for x in lines)


def _strings(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set().union(*map(_strings, value.values()))
    if isinstance(value, list):
        return set().union(*map(_strings, value))
    return {value} if isinstance(value, str) else set()


def _blocks(line: dict[str, Any]) -> list[Any]:
    message = line.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else []


def _file_profile(lines: list[dict[str, Any]]) -> dict[str, Any]:
    first_line: dict[str, int] = {}
    for n, line in enumerate(lines):
        if isinstance(line.get("uuid"), str):
            first_line.setdefault(line["uuid"], n)

    line_types: Counter[str] = Counter()
    block_types: dict[str, Counter[str]] = defaultdict(Counter)
    blocks_per_assistant_line: Counter[str] = Counter()
    parent_links: Counter[str] = Counter()
    message_parents: Counter[str] = Counter()
    responses: dict[str, list[str]] = defaultdict(list)
    tool_use_ids: Counter[str] = Counter()
    tool_result_ids: list[str] = []
    counts: Counter[str] = Counter()

    for n, line in enumerate(lines):
        kind = str(line.get("type"))
        line_types[kind] += 1
        message = line.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            block_types[kind]["<string>"] += 1
        for block in _blocks(line):
            block_type = block.get("type") if isinstance(block, dict) else None
            block_types[kind][str(block_type)] += 1
            if block_type == "tool_use":
                tool_use_ids[block.get("id")] += 1
            elif block_type == "tool_result":
                tool_result_ids.append(block.get("tool_use_id"))
                counts["error_results"] += block.get("is_error") is True
        if kind == "assistant":
            blocks_per_assistant_line[str(len(_blocks(line)))] += 1
            if isinstance(message, dict) and message.get("id"):
                responses[message["id"]].append(json.dumps(message.get("usage"), sort_keys=True))
        if "parentUuid" in line:
            parent = line["parentUuid"]
            if parent is None:
                parent_links["null"] += 1
            elif parent not in first_line:
                parent_links["outside_file"] += 1
            else:
                parent_links["earlier" if first_line[parent] < n else "later_or_same"] += 1
            if kind in ("user", "assistant") and parent is not None:
                where = first_line.get(parent)
                message_parents[
                    "outside_file" if where is None else str(lines[where].get("type"))
                ] += 1
        counts["compact_boundaries"] += line.get("subtype") == "compact_boundary"
        counts["compact_summaries"] += line.get("isCompactSummary") is True
        counts["fork_markers"] += bool(line.get("forkedFrom"))

    split = [usages for usages in responses.values() if len(usages) > 1]
    return {
        "lines": len(lines),
        "line_types": dict(line_types),
        "block_types": {kind: dict(c) for kind, c in block_types.items()},
        "blocks_per_assistant_line": dict(blocks_per_assistant_line),
        "parent_links": dict(parent_links),
        "message_parents": dict(message_parents),
        "api_responses": len(responses),
        "api_responses_split": len(split),
        "api_responses_split_same_usage": sum(len(set(u)) == 1 for u in split),
        "tool_uses": sum(tool_use_ids.values()),
        "tool_use_ids_repeated": sum(c > 1 for c in tool_use_ids.values()),
        "tool_results": len(tool_result_ids),
        "tool_results_paired": sum(r in tool_use_ids for r in tool_result_ids),
        "error_results": counts["error_results"],
        "compact_boundaries": counts["compact_boundaries"],
        "compact_summaries": counts["compact_summaries"],
        "fork_markers": counts["fork_markers"],
        "session_ids": len({x["sessionId"] for x in lines if isinstance(x.get("sessionId"), str)}),
        "agent_ids": len({x["agentId"] for x in lines if isinstance(x.get("agentId"), str)}),
    }


def profile(files: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Return structural counts for one session set, keyed by relative file path.

    The first file is the session's top-level file. The rest are its subagents.
    """
    names = list(files)
    main_strings = _strings(files[names[0]])
    linked = 0
    for name in names[1:]:
        agent_ids = {x.get("agentId") for x in files[name]} - {None}
        linked += bool(agent_ids & main_strings)
    session_ids = {x.get("sessionId") for lines in files.values() for x in lines} - {None}
    return {
        "files": {name: _file_profile(lines) for name, lines in files.items()},
        "session_ids": len(session_ids),
        "subagent_files_named_in_main_file": linked,
    }


def _differences(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted(set(a) | set(b), key=str):
            out += _differences(a.get(key), b.get(key), f"{path}/{key}")
        return out
    return [] if a == b else [path or "/"]


def _parsed_shape(files: list[tuple[str, list[dict[str, Any]]]]) -> Any:
    """Return what the parser makes of the files, without content, ids, hashes, or names.

    A file is named by its position in ``files``. A parse that fails gives the
    error's class name, so the output must fail the same way.
    """
    sources = [
        SourceFile(
            device_id="skeleton",
            capture_id="0" * 64,
            source_id=f"{i:064x}",
            harness=claude_code.HARNESS,
            relative_path=name.encode(),
            sha256=f"{i:064x}",
            byte_length=0,
            lines=tuple(lines),
            scrub_version=None,
        )
        for i, (name, lines) in enumerate(files)
    ]
    try:
        parsed = claude_code.parse(sources)
    except claude_code.FormatError as error:
        return type(error).__name__
    index = {s.sha256: i for i, s in enumerate(sources)}
    by_session = {s.session_id: index[s.source_sha256] for s in parsed.sessions}
    keep = (
        "ordinal",
        "role",
        "kind",
        "is_copied_context",
        "line_no",
        "block_index",
        "parent_line_no",
        "parent_block_index",
    )
    return {
        "messages": [
            [index[m.source_sha256], *(getattr(m, k) for k in keep), m.content is None]
            for m in parsed.messages
        ],
        "tool_calls": [
            [index[c.source_sha256], c.line_no, c.block_index, c.is_error, c.result_text is None]
            for c in parsed.tool_calls
        ],
        "usage": [
            [index[u.source_sha256], u.line_no, u.input_tokens, u.output_tokens]
            for u in parsed.usage
        ],
        "compactions": [
            [index[c.source_sha256], c.line_no, c.trigger, c.summary_line_no]
            for c in parsed.compactions
        ],
        "sessions": [
            [
                index[s.source_sha256],
                s.harness_version,
                by_session.get(s.parent_session_id),
                s.parent_tool_call_id is None,
            ]
            for s in parsed.sessions
        ],
    }


def build_lines(
    session_id: str, sources: list[tuple[str, list[dict[str, Any]]]]
) -> tuple[dict[str, str], dict[str, Any], _Skeleton]:
    """Return the fixture files as {relative path: text}, the profile, and the report.

    ``sources`` holds (file stem, lines) for the session's top-level file, whose
    stem is ``session_id``, and then for each subagent file, such as
    ``agent-a1b2``. The lines never touch a disk, so this also runs where the
    real files are only in memory.
    """
    skeleton = _Skeleton()
    root = f"projects/project-1/{skeleton.fake_id(session_id)}"
    names = [f"{root}.jsonl"]
    for i, (stem, _) in enumerate(sources[1:], 1):
        agent = stem.removeprefix("agent-")
        fake = skeleton.fake_id(agent) if agent != stem else f"{i:04d}"
        names.append(f"{root}/subagents/agent-{fake}.jsonl")
    for _, lines in sources:
        for line in lines:
            skeleton.collect(line, LINE)

    texts = {
        name: _dump([skeleton.convert(x, LINE) for x in lines])
        for name, (_, lines) in zip(names, sources, strict=True)
    }
    after_lines = {name: [json.loads(x) for x in _split(text)] for name, text in texts.items()}
    checks = {
        "structure": (
            profile({name: lines for name, (_, lines) in zip(names, sources, strict=True)}),
            profile(after_lines),
        ),
        "parsed rows": (
            _parsed_shape([(f"{stem}.jsonl", lines) for stem, lines in sources]),
            _parsed_shape(list(after_lines.items())),
        ),
    }
    for what, (before, after) in checks.items():
        if before != after:
            raise SystemExit(
                f"refusing to write: the output's {what} differs from the input's at "
                + ", ".join(_differences(before, after)[:20])
            )
    return texts, checks["structure"][1], skeleton


def build(session: Path) -> tuple[dict[str, str], dict[str, Any], _Skeleton]:
    """Read a session's top-level file and its subagent files, and build their fixture."""
    subagent_dir = session.parent / session.stem / "subagents"
    paths = [session, *sorted(subagent_dir.glob("*.jsonl"))]
    return build_lines(session.stem, [(path.stem, _read(path)) for path in paths])


def write(out: Path, texts: dict[str, str], result: dict[str, Any]) -> None:
    """Write a fixture's files and its profile.json under ``out``."""
    for name, text in texts.items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    profile_text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    (out / "profile.json").write_text(profile_text, encoding="utf-8")


def _report(session: Path, skeleton: _Skeleton) -> None:
    def show(title: str, counts: Counter[str]) -> None:
        print(f"{title}: {sum(counts.values())}", file=sys.stderr)
        for name, n in sorted(counts.items()):
            print(f"  {name} x{n}", file=sys.stderr)

    show("keys replaced where the rules expect known keys", skeleton.unknown_keys)
    print(f"keys replaced inside opaque values: {skeleton.opaque_keys}", file=sys.stderr)
    show("strings replaced at enum keys, by key", skeleton.enum_misses)
    folder = session.parent / session.stem
    if folder.is_dir():
        left_out = Counter(
            path.suffix or "<none>"
            for path in folder.rglob("*")
            if path.is_file() and not (path.parent.name == "subagents" and path.suffix == ".jsonl")
        )
        show("files left out, by extension", left_out)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent_traces.skeleton",
        description="Turn a real Claude Code session into a content-free test fixture.",
    )
    parser.add_argument("session", type=Path, help="the session's top-level .jsonl file")
    parser.add_argument("out", type=Path, help="the fixture directory to create")
    args = parser.parse_args(argv)
    if args.out.exists() and any(args.out.iterdir()):
        parser.error(f"{args.out} is not empty")

    texts, result, skeleton = build(args.session)
    _report(args.session, skeleton)
    write(args.out, texts, result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
