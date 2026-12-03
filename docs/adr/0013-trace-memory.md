# 0013. Memory of the process stage, and traces too large for it

Date: 2026-12-03
Status: proposed

## Context

The process stage prepares traces in 16 worker processes and loads them one at a time in the main process. The traces held at once share a memory budget by an estimate of each trace's peak. The first production run, on 2026-12-03, used an estimate of 16 bytes per decoded byte, and 8 decoded bytes per byte of a compressed Codex file, against an 8 GiB budget in a container with a 16 GiB limit. A trace whose estimate exceeded the budget failed with `TraceTooLarge` on every run.

Measured on 2026-12-03:

- **Peak.** A worker's resident peak, less its 43 MiB baseline, was at most 11 times the decoded size for 25 Codex traces from 2 KB to 186 MB decoded, and 2 to 10 times for most. Claude Code traces of 55 MB to 389 MB peaked at 10 to 12 times.
- **Compression.** The 4,073 compressed Codex files decoded to 3.1 times their size in total. By stored size: under 1 MiB, at most 20 times, and at most 12.5 times for 99%; 1 to 16 MiB, at most 9.2 times; over 16 MiB (22 files), at most 4.23 times.
- **Throttle.** During the Codex part of the first run, the workers used 45% of one core and 3.4 GiB, at 1 to 2 Codex traces per second, against 30 for Claude Code. The pending Codex traces were estimated at 315 GiB.
- **Rate without loading.** Fetching, scrubbing, and parsing the Codex traces in the 16 workers, with nothing written, ran at 3.29 traces per second with the old estimate (2,058 of 2,297 traces in 625 s) and 3.56 with the new one (all 1,306 traces in 367 s, since copies on several devices are one trace). Both kept 17.5 cores busy, so neither estimate held the workers back.
- **Loading.** Loading 203 Codex traces in the main process took 201 s of a 223 s run, 0.91 traces per second; the largest, 124 MB stored with 16,345 messages, took 24 s. The main process loads one trace at a time, so the loads, not the budget, set the Codex rate.
- **Refused traces.** Three traces exceeded the budget:
  - A Claude Code trace of 4.74 GB in 2 files. Its main file holds 88 lines: 65 `progress` lines of type `agent_progress` hold 4.62 GB, 71 MB each on average and 135 MB at most, and the other 23 lines hold 40 KB. Each progress line repeats a subagent's whole state, so the lines grow with the subagent's history.
  - Two copies, on `mbp` and `mbp25`, of one Codex thread (version 0.153.4), stored compressed at 141 MB and decoding to 389 MB. Its copy on `gpu`, stored plain, loaded.
- The host `gpu` has 251 GB of memory. The container's limit is the Incus root's variable `app_memory_limit`, and the container reads it as its cgroup's `memory.max`.

## Options considered

For the estimate:

- **Keep one factor and tune it.** One compression ratio cannot fit both small files, which compress well, and the large files that decide the memory.
- **Decode first and measure.** The budget is checked before a trace is fetched, so the worker cannot report a size in time.
- **A peak factor, and a compression ratio that depends on the stored size.**

For a trace that cannot fit:

- **A streaming path.** The scrubber runs gitleaks over a whole file, the parsers read whole traces, and the loader writes every line to `raw_events`. Streaming means rewriting all three, and the 4.6 GB trace would still write 4.6 GB of repeated progress lines to `raw_events` for a transcript of 40 KB.
- **A larger container limit.** The 4.6 GB trace needs about 57 GB by the estimate. The host has the memory, but the stage would hold it for one trace whose content is almost all repetition.
- **A recorded refusal.** The trace is not loaded, the run says so once, and it is not tried again until the limit or the estimate changes.

## Decision

- **Estimate.** A trace's cost is 12 times its decoded size (`run.PEAK_FACTOR`). A plain file's decoded size is its size. A compressed file counts as 9.5 times its size, at most 152 MiB, and at least 4.5 times its size (`run.ZSTD_RATIO`, `LARGE_ZSTD_RATIO`, `LARGE_ZSTD`). A file whose copies on several devices differ counts as its largest copy ([0012](0012-copies-across-devices.md)): the worker holds the other copies only while it chooses one.
- **Budget and ceiling.** The run reads the memory it may use from its cgroup, or from the host when there is none. The traces held at once may cost half of it. A trace above that runs alone. A trace above the memory less 3 GiB (`run.MEMORY_RESERVE`) is refused.
- **Refusal.** A refused trace is not fetched. Each of its captures gets a `too_large` ledger row at the version `<estimate version>/<ceiling in bytes>`, and the summary counts it under `refused` for its harness, not under `failures`. Selection treats the row as done. A new capture, a larger container, or a new estimate version makes the trace pending again.

## Consequences

- With the 16 GiB container, the ceiling is 13 GiB, a Claude Code trace of about 1.1 GB, and the budget is 8 GiB.
- The Codex rate is set by the loads in the main process. Loading in parallel connections, or with `COPY`, is the next step if a run must be faster.
- The 4.6 GB Claude Code trace is refused once and recorded. Loading it needs the Claude Code parser and scrubber to drop the repeated state of `agent_progress` lines, which is a change to that parser, not to this stage.
- The 389 MB Codex thread is one trace of 48 files with copies on three devices, estimated at 12.3 GiB: under the ceiling, over the budget, so it runs alone. No other Codex trace exceeds the budget. Of the Claude Code traces, only the 4.6 GB one exceeds it, and it is refused.
- An estimate below a trace's real peak lets the workers use more than the budget for a while. The budget is half of the limit, which leaves room for that.
- A refusal is visible in the summary only in the run that makes it. Afterwards, `SELECT * FROM ledger WHERE stage = 'too_large'` lists what is not loaded.
