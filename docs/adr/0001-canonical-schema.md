# 0001. Canonical schema

Date: 2026-12-01
Status: accepted

## Context

The pipeline normalizes coding-agent session files into one Postgres schema. An inventory of one Mac found four formats: Claude Code, Codex, omp, and Antigravity. The first version parses Claude Code and Codex.

Every format has a session, ordered messages with timestamps, a model per message or turn, token usage, tool calls with results, subagents with a parent link, and compaction. The formats differ in the details:

- Only Codex groups messages into turns.
- Only Claude Code and omp link each message to a parent message.
- Antigravity tool calls have no call id.

A session is a tree, not a list. Subagents write separate files, sessions fork, and compaction replaces earlier context. The file formats are internal to each agent and change between versions.

Later work adds human review and agentic extraction. Both need to point at one specific event in one specific file.

## Options considered

- **OpenTelemetry GenAI or OpenInference spans.** Both are at Development status. Both describe live telemetry spans, and their flattened attributes fit relational tables badly.
- **The Harbor agent trajectory format (ATIF) v1.8, adopted as is.** ATIF is the closest fit to a coding-agent session. ATIF still changes, and it carries training fields that this project does not need.
- **An existing tool, such as trace-vault or claude-code-recorder.** Each is a few months old with no community. None fits Prefect and a schema that we control.
- **A small schema of our own, shaped after ATIF.** An ATIF exporter can follow when the schema settles.

## Decision

We will define our own schema, shaped after ATIF, with these tables:

| Table | Holds |
|---|---|
| `raw_files` | One row per archived capture: `capture_id`, `source_id`, device, harness, relative path, `sha256`, byte length. |
| `raw_events` | Each scrubbed source line as JSONB, keyed by `source_sha256` and `line_no`. |
| `traces` | One root session plus all of its descendant sessions. Carries a deterministic `sample_key` and feature counts for sampling. |
| `sessions` | One session file: harness, harness version, `parent_session_id`, `parent_tool_call_id`, `cwd`, `git_branch`, start, and end. |
| `messages` | `ordinal`, `parent_message_id`, role, kind, model, content, and `is_copied_context`. |
| `tool_calls` | Call id, name, arguments as JSONB, result text or a reference to it, and `is_error`. |
| `usage` | Input, output, cache read, cache write, and reasoning tokens per message. |
| `compactions` | The boundary message, the trigger, and the summary message. |
| `annotations` | Reserved for review: trace, optional event, verdict (pass, fail, or defer), free-text note, failure mode, taxonomy version, and reviewer. |

Every normalized row carries `parser_version` and an event key: `source_sha256`, `line_no`, and `block_index`. A parser rebuilds one session inside one transaction.

We will not add outcome columns or failure-taxonomy columns until someone has read about 30 random traces by hand.

## Consequences

- A parser fix is a re-run from `raw_events`. The object store is not read again.
- An annotation or an extracted label has a stable target that survives a re-parse.
- We own the mapping for each harness and each harness version. Parsers must dispatch on the harness version.
- `raw_events` roughly doubles the Postgres storage for parsed sources.
- The schema will change after the first manual read. Migrations are expected, not exceptional.
- Claude Code can write one API response as several lines. Usage may be counted twice until the parser handles that case.
- The first version does not parse SQLite sidecar databases, such as Codex `state_5.sqlite`.
