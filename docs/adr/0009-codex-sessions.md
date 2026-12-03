# 0009. Codex sessions

Date: 2026-12-03
Status: proposed

## Context

[0001](0001-canonical-schema.md) names Codex as the second harness and leaves its mapping open. The facts below were measured on the 2,104 session files of one Mac on 2026-12-03. Codex's format is internal, so they hold for those files only.

- The archive's client calls the harness `codex`. Session files live under two roots: `codex-sessions` (`YYYY/MM/DD/rollout-<time>-<thread id>.jsonl`) and `codex-archived_sessions` (the file name alone). Other `codex` roots hold SQLite databases, logs, and artifacts.
- Codex compresses a finished file with Zstandard and renames it to `.jsonl.zst` (1,926 of 2,104 files). It moves the file to `archived_sessions` when the thread is archived. The archive derives a source id from the root and the path, so one file can appear under four source ids. The archive keeps compressed payloads compressed.
- Files written by versions 0.77 to 0.171 share one shape: every line has `ordinal`, and the old event types are gone. Codex appears to rewrite old files when it compresses them. The archive may still hold earlier captures in the older shape.
- A resumed thread gets a new file, `rollout-<time>-<thread id>_<segment id>.jsonl`. 15 threads have two to four such segments. Each segment starts with the thread's `session_meta` line.
- A subagent is its own thread and its own file. Its `session_meta.source.subagent.thread_spawn.parent_thread_id` names the parent thread. The file names say nothing about it. 1,007 of 1,015 subagent threads can be tied to a `spawn_agent` call in the parent, through the call's output or a `SubAgentActivity` item with the call's id.
- A forked subagent copies its parent's history into its file, after a second `session_meta` line, up to `subagent_history_start_ordinal` (619 files).
- `response_item` lines hold the model's history. `event_msg` lines repeat much of it for the UI, and carry turn starts, aborts, and the state of completed items.
- Messages belong to turns. A turn id is on `task_started`, on `turn_context`, and on most newer `response_item` lines.

## Options considered

Session identity:

- **The source id, as for Claude Code.** A renamed or moved file becomes a second session, and its old rows stay.
- **The segment key, the thread id and segment id from the file name.** No rename or move changes it.

Grouping a subagent with its parent:

- **One trace per thread.** A child's parent link would cross traces, which migration 0002 forbids.
- **Read every Codex payload during selection.** Every run fetches the whole Codex archive.
- **Read the first line of one file per thread once, and keep the link in a table.**

Turns:

- **A turn table.** It adds a table that only one harness fills.
- **A nullable `turn_id` on each message.**

Resumed segments:

- **One session row for all segments.** A session row names one capture, so the segments cannot share it.
- **One session row per segment, each continuing the previous one.**

## Decision

- Selection takes a Codex capture only when the harness is `codex`, the root is `codex-sessions` or `codex-archived_sessions`, and the path matches that root's rollout path (`codex.SESSION_PATHS`). The flow fetches no other Codex payload.
- A Codex file is named by its segment key. Selection takes the newest capture of each key on a device, across all of its source ids. The session id is `<device>/<SHA-256 of "codex", NUL, segment key>`.
- The run reads the first line of the smallest file of each thread that has no `codex_threads` row, and records the thread's parent thread. A trace is a root thread and every thread that it spawned, directly or not. A thread whose ancestor has a file but no row waits for that row. When a child was loaded alone before its parent's file arrived, the parent's load deletes the child's old trace.
- The scrub stage decompresses a Zstandard payload. `source_sha256` stays the hash of the captured bytes.
- `messages.turn_id` holds the turn. `sessions.harness_session_id` holds the thread id. A thread's second and later segments name the previous segment as parent, with no tool call. A subagent thread's first segment names the spawn call and the parent segment that holds it.
- Messages come from `response_item` lines, one row per content block. `event_msg` lines give rows only for aborted turns. A completed item with a call's id gives the call's error state. Without one, the output text gives it where the tool writes an exit code. Otherwise it is null.
- A person's fork of a thread is the root of its own trace, as a forked Claude Code session is.
- The parser reads every 0.x version from 0.77 on with one set of line and item tables. An unknown line, item, role, or block type fails the trace, and so does an earlier version or another major version. On 2026-12-03, 63 versions from 0.77 to 0.172 shared one shape, and the two files of 0.172.0 used only known types. Codex ships a minor version every few days, and a version bound that someone raises after checking the type names guards nothing that the tables do not.
- [0012](0012-copies-across-devices.md) makes a Codex session id independent of the device.

## Consequences

- One Codex session loads once, from its newest bytes, whatever Codex renamed.
- Each new thread costs one more payload fetch, for its first line.
- An annotation on a trace that a later load folds into another trace blocks that load, with an error.
- 17% of local tool calls have a null `is_error`, mostly code-mode `exec` calls whose output says only that the script finished.
- `input_tokens` excludes cached tokens, as for Claude Code. A usage record with no model output before it in its file gives no row.
- Older captures in the pre-rewrite shape, if the archive holds any as a file's newest capture, fail to parse until the parser learns that shape.
- A later minor version that changes what a known type means, without a new type, parses without an error. Codex 0.172 forks a thread with a `history_base` in its `session_meta` line instead of copying the history. That changes nothing here, because a person's fork is the root of its own trace, but the next change of this kind can go unnoticed.
- The compaction trigger is null, because the file does not record it.
- A user fork keeps its `forked_from_id` only in `raw_events`.
