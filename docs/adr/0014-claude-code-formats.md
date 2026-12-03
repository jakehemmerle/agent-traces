# 0014. Claude Code formats in the archive

Date: 2026-12-03
Status: proposed

## Context

[0001](0001-canonical-schema.md) asks each parser to dispatch on the harness version. The Claude Code parser was written against three sessions of one machine, all of version 2.1.332, and knew 15 line types. The first production run, on 2026-12-03, loaded 140 of 8,711 Claude Code traces. The rest failed with `UnknownLineType` (6,059), `UnsupportedHarnessVersion` (2,496), `MalformedTrace` (13), `ScrubError` (2), and `TraceTooLarge` (1).

A survey of every selected trace that day, 12,245 files, printed only names and counts:

- **Versions.** 9,747 files are of the 2.1 family (2.1.1 to 2.1.332), 2,353 of the 2.0 family (2.0.46 to 2.0.76, 2,250 of them 2.0.76), and 143 name no version. One file starts at 2.0.76 and goes on at 2.1.17.
- **2.1 line types.** `user`, `assistant`, `system`, and `attachment` (from 2.1.91) hold the conversation. `progress` (233,448 lines in 5,982 files, 2.1.9 to 2.1.84), `file-history-snapshot`, `file-history-delta`, `summary`, `queue-operation`, `last-prompt`, `ai-title`, `custom-title`, `agent-name`, `mode`, `permission-mode`, `tools-used`, `cost-state`, `atis-latch`, `pr-link`, `bridge-session`, `frame-link`, `artifact-comment-monitor`, `artifact-autoreact-ledger`, `api-request`, `api-request-blob`, and `api-request-shape` do not.
- **2.0 line types.** `user`, `assistant`, `system`, `summary`, `file-history-snapshot`, and `queue-operation`. The content blocks are `text`, `thinking`, `tool_use`, and `tool_result`, as in 2.1. 2.1 adds `image`, `document`, and `fallback`, a block with only `from` and `to` model names.
- **Files without a version.** 74 are empty, and 69 hold only `summary`, `file-history-snapshot`, `queue-operation`, or `ai-title` lines. None holds a message.
- **Parent links.** `progress` lines sit inside the parent chain: 7,809 `system`, 2,580 `user`, and 829 `assistant` lines name one as their parent. 664 first lines of subagent files name a line of another file of the trace, mostly the main file. 53 first lines of a main file name a line in no file of the trace, the session before a resume. About 200 lines name a later line of their own file.
- **Progress of subagents.** 96% of the messages inside `agent_progress` lines are also in a subagent file of the trace. They carry usage (44,076 assistant messages). The other 4% are in traces whose subagent file is missing. `agent_progress` lines are 3.86 GB of the 6.97 GB of the traces that fit in memory, and 4.62 GB of the 4.74 GB trace that does not ([0013](0013-trace-memory.md)).
- **Split responses.** 134,904 of 195,339 API responses span several `assistant` lines. In 72,978 the usage grows from line to line, and the last line's output count is the largest in all but 2.
- **Copies.** A subagent that starts from its parent's context repeats the parent's lines with the same uuid. A resumed session repeats lines of the session before it, also with the same uuid. 4,312 message lines name another session in `sessionId`, 4,127 of them before the file's first line of its own, and the uuid of 4,152 is a line of another trace. 1,285 API responses are repeated across traces with `sessionId` rewritten as well, which no single trace can tell from an original.
- **2.0 subagents.** A 2.0 spawn result names an agent (244 times), but no 2.0 trace has a subagent file under `<session>/subagents/`. The archive holds 4,756 files `<project>/agent-*.jsonl`, which selection does not take.

The schema requires a message's parent to be an earlier event of the same file (`CHECK ((parent_line_no, parent_block_index) < (line_no, block_index))`).

## Options considered

Unknown lines:

- **Skip any line type that the parser does not know.** A new type that holds messages would vanish without notice.
- **A table per version family that names every type, read or ignored, with the reason for each ignored type.** A new type still fails the trace and names itself.

Parent links that leave the file or point forward:

- **Fail the trace.** 2.1 writes such links in normal use.
- **Add the parent's file to `messages`.** A cross-file parent needs a schema change and a rule for parents outside the trace.
- **No parent link.** The line stays in `raw_events`, and the link can be read from there.

Copied lines:

- **Count them like the session's own lines.** Usage and tool calls of one response count once per copy.
- **Leave them out.** The session's own transcript then starts mid-conversation.
- **Keep their messages, marked `is_copied_context`, and give them no tool call, usage, or compaction.** This is what 0001 says of a fork's copies.

## Decision

- `claude_code.FORMATS` maps the families 2.0 and 2.1 to their line types. A type maps to its reader, or to nothing with a one-line reason in `IGNORED_2_0` or `IGNORED_2_1`. Another family, or a type that the family does not list, fails the trace. A line without a version is read as the last version before it in the file, or the first version of the file.
- A line that gives no rows passes its parent to its children.
- A parent that is not an earlier line of the same file gives no parent link.
- A line is a copy if it carries `forkedFrom`, if its uuid is on an earlier line of its own file or of a file read before it, or if its `sessionId` is not the session in the top-level file's name. The top-level file is read first. A copy's messages set `is_copied_context`, and it gives no tool call, usage, or compaction.
- A `progress` line gives no rows. Its subagent messages are left to the subagent's own file. The scrubbed line, with its content, stays in `raw_events`, because where a subagent file is missing it is the only record of the subagent. The 4.74 GB trace of [0013](0013-trace-memory.md) therefore stays refused. Dropping their content in the scrub stage would halve `raw_events` for Claude Code, at the price of that record.
- A file with no version may hold only line types that no family reads. It is a session with no messages and a null `harness_version`.
- Selection leaves out a file whose newest capture is empty. A session row's event key points at its file's first line, which an empty file does not have, and Claude Code creates the file before the session writes anything.
- Claude Code parser version 2 makes these changes.

## Consequences

- On 2026-12-03, a check of this version against production, with every load rolled back, selected 8,637 Claude Code traces: 8,633 loaded, 3 were duplicates, 1 was refused for its size, and none failed.
- Every line type of the archive on 2026-12-03 is read or ignored on purpose. A new type fails with `UnknownLineType` and its name.
- 74 empty session files are neither fetched nor counted. 68 traces, 0.8%, load with no messages, and `traces.message_count` is 0 for them.
- Messages of 2.0 subagents are not loaded until selection takes the `<project>/agent-*.jsonl` files and ties each to its session. Where a subagent file is missing, its messages exist only inside `agent_progress` lines in `raw_events`.
- About 1,285 API responses still count once in each of two traces. Counting each response once across traces needs the API message id on `usage` (a nullable `response_id`), a schema change.
- A copy of the parent's lines in a subagent's file belongs to the subagent session, marked, so the subagent's transcript starts where its context started.
