# 0006. Inventory format and discovery

Date: 2026-12-02
Status: proposed

## Context

[0003](0003-raw-collection.md) says that the mirror job writes one numbered inventory object per run, with the key, size, and SHA-256 of every payload that the run added. Later stages read the inventories in sequence and never list the bucket. The parse stages take the newest capture of each `source_id`. 0003 leaves the object's name, its encoding, and the rules that choose a capture open.

The receiver commits each capture as two objects, `raw/<device-id>/<source-id>/versions/<capture-id>/payload` and a sibling `manifest.json`. `protocol.go` in the `ws` repository writes the manifest as `json.Marshal` of a `Receipt`: `device`, `capture_id`, and a `declaration` with `source_id`, `length`, `sha256`, `harness`, `root_id`, `relative_path_base64`, `absolute_path_base64`, `capture_method`, `capture_started`, `capture_ended`, `campaign_id`, `stat_before`, and `stat_after`. The client writes both times in UTC as Go's `time.RFC3339Nano`.

The archive held 3.62 million inodes on 2026-12-01. Each capture takes a directory and two files, so the archive holds about a million captures. A request per manifest makes discovery slow.

The client's source catalog, `catalog.go` in `ws`, names the Claude Code harness `claude`. That harness has a dozen roots, such as `claude-projects`, `claude-file-history`, and `claude-history`. Session files live only under `claude-projects`, and their relative paths start below `~/.claude/projects`. Other harnesses put whole databases with login tables in the archive.

The wire contract derives `capture_id` from the source and the payload hash only. A file that changes back to earlier bytes reuses its old capture, and the receiver keeps the first manifest.

## Options considered

What an inventory line holds:

- **The key, the size, and the SHA-256 only.** Discovery then fetches each manifest to learn the harness, the path, and the time.
- **The whole manifest.** The line carries the absolute path and two stat records that no stage reads.
- **The key, the size, the SHA-256, and the manifest fields that discovery needs.**

How discovery finds the next inventory:

- **List the `inventory/` prefix.** A listing works on every store, but 0003 rules it out.
- **Ask for the next sequence number.** A missing number stops discovery until the object exists.

Which capture of a file is the newest:

- **The capture in the latest inventory.** A device that was offline uploads old captures late, and those captures would win.
- **The capture with the latest `capture_ended`, with the later inventory position as the tie-break.**

## Decision

The mirror job writes inventory `n` as `inventory/<n>.jsonl`, with `n` zero-padded to ten digits and starting at `0000000001`. The writer never replaces an existing inventory. Each line is one compact JSON object for one payload that the run copied, with exactly these keys:

```json
{"key":"raw/<device-id>/<source-id>/versions/<capture-id>/payload","length":1234,"sha256":"<hex>","harness":"claude","root_id":"claude-projects","relative_path_base64":"<base64>","capture_ended":"2026-12-01T04:00:01.5Z"}
```

The names after `key` are the manifest's names, and the values are copied from the manifest unchanged. The reader checks that the ids in the key match the wire contract's derivation and rejects a line with a missing or an extra key. A change to the format needs a new record. `agent_traces.inventory` holds the reader and the writer.

Discovery asks for the inventory after the highest one that the `inventories` table records. It stops at the first sequence that the store does not have. For each inventory it inserts one `inventories` row and one `raw_files` row per line in one transaction. `raw_files` records every capture, whatever its harness, with its root id, its capture time, and its inventory position.

Selection is a separate step. It takes a capture only when the harness is `claude`, the root is `claude-projects`, and the relative path is `<project>/<session-uuid>.jsonl` or `<project>/<session-uuid>/subagents/agent-<id>.jsonl`. The flow fetches no other payload.

A trace is the selected files of one device that share a session id. Each file contributes its newest capture. A trace needs work when any of those captures lacks a ledger row for `scrub` at the current scrub version or for `parse` at the current parser version. Each trace runs in its own transaction. A trace that fails gets no ledger row, so the next run tries it again.

## Consequences

- Discovery makes one request per inventory and none per capture.
- A missing inventory holds back every later one. The run reads nothing past the gap and reports no error for it.
- A malformed inventory stops discovery with an error, and no later inventory is read until someone fixes it.
- `raw_files` names the root, so a query can tell `claude-projects` from the other `claude` roots without a payload.
- The archive harness `claude` maps to the parser's harness `claude-code`. The sessions keep `claude-code`, and `raw_files` keeps the archive's name.
- A file that changes back to earlier bytes keeps its first capture time, so a newer capture of other bytes stays the newest. The reverted bytes are not parsed until the file changes again.
- A session whose main file is missing, or one session id under two project directories on one device, fails to parse on every run until the archive changes.
- Postgres stores capture times in microseconds. Two captures within the same microsecond fall back to inventory order.
