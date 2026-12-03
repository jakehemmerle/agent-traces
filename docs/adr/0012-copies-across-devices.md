# 0012. Copies of a session on several devices

Date: 2026-12-03
Status: proposed

## Context

[0001](0001-canonical-schema.md) keys every normalized row by the event key `source_sha256`, `line_no`, `block_index`, and `sessions.source_sha256` is unique. One file's bytes can therefore belong to one session only. [0006](0006-inventory-format.md) and [0009](0009-codex-sessions.md) name a session by its device: `<device>/<source id>` for Claude Code, `<device>/<hash of the segment key>` for Codex. A trace is the files of one device.

The first production run, on 2026-12-03, failed 941 Codex traces with `UniqueViolation`: the second device's copy of a file whose bytes the first device's copy had loaded. Measured that day on the newest capture of each Codex session file on each device:

- 4,402 files of 2,449 threads. 559 threads are on one device, 1,870 on `mbp` and `mbp25`, and 20 on `gpu`, `mbp` and `mbp25`.
- 1,827 of the 1,890 threads on several devices are identical on every device, file for file.
- 62 threads have the same files on every device, but 63 files differ in their bytes. Decoded, 58 hold the same content, one copy compressed and one not, and 5 are a prefix of the other copy: the thread went on after the copy, on `mbp25` three times and on `gpu` twice.
- 1 thread has two more segment files on one device.
- No copy diverges from another: of any two copies, one holds the other.
- The capture time does not tell which copy is newer. In both cases where `gpu` holds the longer copy, `mbp25` captured its shorter copy weeks later.

For Claude Code, no file's bytes and no session id appear on two devices. On one device, 7 hashes are shared by files of different traces: 74 empty main files, 3 main files of 573 bytes and 2 of 124 bytes on `mbp`, and 4 subagent files on `work`, each in two traces. Most Claude Code traces fail in the parser today, so these do not show yet.

Traces are sampled for human review by `traces.sample_key`, and an annotation points at an event key.

## Options considered

- **Load one copy and record the other device's capture as a duplicate.** It ends the retries for the 1,827 identical threads. A thread that went on after the copy has different bytes on each device: both copies load, the sample counts the session twice, and the files that the two traces share still collide. A compressed copy of the same content loads twice too.
- **Put the device into the session's identity and load both.** The event key would need the device in every normalized table, and an annotation's event key would name one device's copy of an event. 1,890 of 2,449 Codex threads would appear two or three times in the sample.
- **One logical session across devices, loaded from its newest content.** A thread id names one thread wherever it is, so a Codex session id needs no device. The copies of one file are compared by content, since the capture time cannot order them.

## Decision

- **Codex.** A session id is `codex/<SHA-256 of "codex", NUL, segment key>`, the same on every device. A trace is a root thread and its subagent threads on all devices together. For each file, selection names the newest capture on each device. If the copies' bytes differ, the worker fetches every distinct copy and loads the one whose decoded content is longest, with the smallest hash as the tie-break. Every other copy must be a prefix of it; otherwise the trace fails with `DivergedCopies`. Codex parser version 2 makes this change.
- **Both harnesses.** A file's bytes belong to one session. When the loader finds a file's bytes in another trace's session, the file is a copy: its session is left out of this trace. If every file of the trace is a copy, the trace is a duplicate and nothing of it loads. If the trace needs the copy, because it is the root or a parent of a session that is not a copy, the trace fails with `SharedContent`.
- **Ledger.** A capture whose content another capture's session holds gets a `copy` row at the parser version, instead of `scrub` and `parse` rows. Selection counts it as done, so a copy neither fails nor retries. A new capture of the file on any device makes the trace pending again.
- **Which devices held a session.** The table `capture_sessions` maps every capture that the loader saw to the session that holds its content, loaded or copied. `SELECT device_id FROM capture_sessions WHERE session_id = ...` answers the question. It has no foreign key to `sessions`, because a reload deletes and inserts sessions.
- **Migration 0005** creates the table, fills it for the Claude Code sessions that exist, and deletes the Codex sessions that version 1 loaded under `<device>/...` ids, with their traces and rows. It stops if an annotation points at one of them.

## Consequences

- The 1,890 Codex threads on several devices load once each, and the sample counts each once.
- An annotation on a Codex event survives a copy on a new device. When a longer copy arrives, the session's `source_sha256` changes, as it does when one device's file grows.
- A file whose copies differ costs one fetch per distinct copy, 63 files on 2026-12-03.
- Claude Code keeps device-scoped session ids, so a Claude Code session that went on after a copy loads on both devices, and its shared subagent files are left out of the second trace. No such session exists today. Folding Claude Code sessions across devices needs a device-free session id in the Claude Code parser.
- Which trace holds shared bytes depends on load order: the first trace loaded keeps them, and later ones record copies. A reload of the first trace keeps them.
- A `copy` row stays valid while the session that holds the content keeps those bytes. If that session's file later changes on its own device, a copy elsewhere is not loaded again until its trace is pending for another reason.
- The upgrade deletes every Codex row that version 1 loaded, about 2,500 sessions. The next run loads Codex again.
