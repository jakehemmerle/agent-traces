# agent-traces

agent-traces normalizes the session files that coding agents write, such as Claude Code and Codex sessions, into one Postgres schema for review and analysis. The [architecture decision records](docs/adr/README.md) explain the design.

## Run the tests

Run every command from the repository root, inside the dev shell:

```sh
nix develop -c uv run pytest
nix develop -c uv run ruff check
nix develop -c uv run ruff format --check
```

The tests start a throwaway Postgres from the dev shell's own binaries and remove it afterwards. They need no container and no network. [ADR 0005](docs/adr/0005-test-database.md) records that choice.

## Run the migrations

Alembic migrates the database that `DATABASE_URL` names. The migrations live in `src/agent_traces/migrations/`.

```sh
export DATABASE_URL='postgresql://USER@HOST/DATABASE'
nix develop -c uv run alembic upgrade head
```

To undo every migration, run `alembic downgrade base` the same way.

## Mirror the archive

The command `agent_traces.mirror` is the first stage of the daily flow. It copies new captures from the raw archive directory into the object store, then writes one numbered inventory that lists them. It only reads the archive, never lists the bucket, and never replaces an object. [ADR 0007](docs/adr/0007-mirror-job.md) explains how it knows what it already copied and why every crash leaves the bucket in a state that the next run finishes.

```sh
export ARCHIVE_DIR=/path/to/archive        # holds raw/<device>/<source>/versions/<capture>/
export OBJECT_STORE_URL='s3://BUCKET'      # or a local directory path
nix develop -c uv run python -m agent_traces.mirror
```

`MIRROR_HARNESSES` names the archive harnesses to copy, separated by commas. It defaults to `claude,codex`, the first production copy, and `*` copies every harness. A run handles at most `MIRROR_MAX_CAPTURES` new captures, 100,000 by default, and then reports `"complete": false`. Repeat the command until a run reports `"complete": true`.

The command prints a JSON summary with counts, the inventory it wrote, and failures by error class. It exits with 1 if any capture failed, for example a payload that does not match its manifest, and with 2 if the run itself failed. A failed capture is not listed, so the next run tries it again.

## Run the flow

The command `agent_traces.run` processes an archive once. It reads the new inventories from the object store, then scrubs, parses, and loads each Claude Code and Codex trace that needs it. [ADR 0006](docs/adr/0006-inventory-format.md) describes the inventories and the rules that choose a trace.

```sh
export OBJECT_STORE_URL='s3://BUCKET'   # or a local directory path
export DATABASE_URL='postgresql://USER@HOST/DATABASE'
nix develop -c uv run python -m agent_traces.run
```

The command prints a JSON summary: inventories read, captures discovered, traces processed, traces skipped, failures by error class, the processed, skipped, failed, duplicate, and refused traces of each harness, and the parsers' format errors by harness, error class, and harness version. It exits with 1 if any trace failed. A failed trace gets no ledger row, so the next run tries it again. A duplicate or a refused trace is not a failure: it gets a ledger row that says why it was not loaded, and the next run skips it.

The run keeps many bucket requests in flight, because a request to the Incus bucket that overlaps no other one waits about 0.45 s for Incus to mount the bucket's dataset ([measurements](infra/targets/incus/README.md#measurements)). Threads read the Codex thread headers. Worker processes (`run.WORKERS`, 16) fetch, scrub, and parse the traces, and the main process loads each one in its own transaction, in the order that selection returns them, whatever order the workers finish in. The traces held at once share a memory budget, half of the container's memory limit, by an estimate of 12 bytes per decoded byte (`run.trace_cost`). A trace above the budget runs alone. A trace whose estimate exceeds the limit less 3 GiB is refused before it is fetched: the run records a `too_large` ledger row for each of its files and counts it as refused. The row's version names the limit, so a container with more memory tries the trace again. [ADR 0013](docs/adr/0013-trace-memory.md) records the measurements.

## Copies on several devices

A session file can be on several devices, when one device's directory was copied to another ([ADR 0012](docs/adr/0012-copies-across-devices.md)). A file's bytes belong to one session.

- **Codex.** A thread is one thread on every device, so a Codex session id has no device: `codex/<hash of the segment key>`. A trace holds the files of its threads from all devices, and each file loads from its copy with the longest decoded content. Every other copy must be a prefix of it, or the trace fails with `DivergedCopies`.
- **Claude Code.** A session id keeps its device. A trace whose files another trace already holds is a duplicate, and a file that another trace holds is left out of the trace, unless the trace needs it, which fails the trace with `SharedContent`.
- **Records.** A capture that is not loaded because another capture holds its content gets a `copy` ledger row. `capture_sessions` maps every capture to the session that holds its content, so `SELECT device_id FROM capture_sessions WHERE session_id = ...` lists the devices that held a session.

## Claude Code sessions

[ADR 0014](docs/adr/0014-claude-code-formats.md) records how the parser reads the Claude Code files in the archive, measured on every selected trace on 2026-12-03.

- **Versions.** The parser knows the families 2.0 and 2.1, each with its own table of line types (`claude_code.FORMATS`). Every type is read or listed as ignored with the reason. Another family, or a type that the line's family does not list, fails the trace with an error that names it.
- **Ignored lines.** Lines such as `progress`, `summary`, and `file-history-snapshot` give no rows. They stay in `raw_events`, and a message whose parent is one of them points at that line's parent.
- **Parents.** A parent link resolves only to an earlier line of the same file. Otherwise the message has no parent.
- **Copies.** A line copied from another session gives message rows with `is_copied_context`, and no tool call, usage, or compaction.
- **Files without a version.** A file with only lines that no version reads, such as `summary` lines, is a session with no messages. Selection leaves out a file whose newest capture is empty, because no session row can point into it.

## Codex sessions

The flow parses Codex session files next to Claude Code ones, into the same tables. [ADR 0009](docs/adr/0009-codex-sessions.md) records the mapping and the facts it rests on.

- **Which files.** Only rollout files under the archive roots `codex-sessions` and `codex-archived_sessions` are fetched (`codex.SESSION_PATHS`). The SQLite databases, logs, and every other Codex root are recorded in `raw_files` and never fetched.
- **Renames.** Codex compresses a finished file to `.jsonl.zst` and moves an archived thread's files, so one file can have four source ids. Selection names a file by the thread id and segment id in its name, and takes the newest capture of that name. The scrub stage decompresses Zstandard payloads.
- **Traces.** A trace is a root thread and every subagent thread under it. Before selection, the run reads the first line of one file of each new thread to learn its parent, and keeps it in `codex_threads`.
- **Turns and segments.** `messages.turn_id` holds the Codex turn. Each file is one session, and `sessions.harness_session_id` holds its thread id. A resumed thread's later files continue the first one.
- **Devices.** A thread copied to another device is one trace, loaded from the copy with the most content ([below](#copies-on-several-devices)).
- **Versions.** The parser reads every Codex 0.x version from 0.77 on. An unknown line, item, role, or block type fails the trace with an error that names it and its version, and so does a version before 0.77 or a new major version.

Each harness parses at its own parser version, so a new Codex parser version reruns only Codex traces.

## Run the daily flow

On `gpu`, the `agent-traces-app` container runs the self-hosted Prefect server and serves the flow `agent-traces/daily` (`agent_traces.flow`). The flow has two stages:

1. **Mirror**, with the `mirror` bucket key: `agent_traces.mirror`, repeated until a run reports `complete`, or until a run reads no manifest that it did not fail on.
2. **Process**, with the read-only `etl` bucket key: `agent_traces.run` against `DATABASE_URL`.

The process stage runs even if the mirror stage failed. The flow fails if either stage failed or reported a failure, and its logs show each summary as JSON: counts, ids, and error class names, never a path or file content. Each stage is safe to repeat.

The flow runs daily at 05:00 in the host's time zone, one hour after the devices sync, and one run at a time. A run missed while the containers were down stays scheduled in Prefect and runs at the next start. The entrypoint `agent_traces.app` migrates `DATABASE_URL` to head before it starts the server and the flow. [ADR 0011](docs/adr/0011-application-container.md) records these choices, and the [Incus README](infra/targets/incus/README.md#run-the-application) shows how to start a run, read its logs, and open the UI.

## Configure from files

Secrets reach the container as files ([ADR 0004](docs/adr/0004-orchestration-and-environments.md)). Every setting therefore follows one rule (`agent_traces.config`): a setting `NAME` comes from the environment value `NAME`, or from the file that `NAME_FILE` names, never both. A file's value is its content without one trailing newline.

| Setting | Holds |
|---|---|
| `DATABASE_URL` | The traces database. Secret. |
| `PREFECT_DATABASE_URL` | The Prefect server's database, as a `postgresql://` URL. Secret. |
| `MIRROR_BUCKET_KEY`, `ETL_BUCKET_KEY` | A bucket key as the root outputs it, `{"access_key": "...", "secret_key": "..."}`. Secret. |
| `OBJECT_STORE_URL`, `OBJECT_STORE_ENDPOINT`, `OBJECT_STORE_REGION` | The bucket and where it listens. |
| `OBJECT_STORE_CA` | A PEM certificate to trust besides the system roots. |
| `ARCHIVE_DIR`, `MIRROR_HARNESSES`, `MIRROR_MAX_CAPTURES` | The mirror stage, as [above](#mirror-the-archive). |
| `FLOW_CRON`, `FLOW_TIMEZONE` | When the daily flow runs. The time zone is required. |

The container sets only the `*_FILE` names for the secrets. The commands `agent_traces.mirror` and `agent_traces.run` still read `DATABASE_URL`, `OBJECT_STORE_CA_FILE`, and obstore's own `AWS_*` variables, as described below.

To check a configuration without running the flow, run `python -m agent_traces.app check`. It opens the bucket with each key, lists the archive, and connects to both databases, and prints one result per check.

## Build the application image

The flake builds the application image for `linux/amd64`: Python 3.13, this package with its locked dependencies, Prefect, and gitleaks. Build it on `gpu`, which is `x86_64-linux`:

```sh
nix build .#app-incus-image   # the two tarballs that `incus image import` takes
nix build .#app-oci-image     # a script that streams the same image as a Docker archive
```

[ADR 0010](docs/adr/0010-application-image.md) explains why Incus imports the image from local files instead of pulling it from a registry. The [Incus README](infra/targets/incus/README.md#rebuild-and-redeploy-the-application) has the rebuild sequence.

## Configure the object store

`OBJECT_STORE_URL` alone opens a local directory. An S3 bucket needs five more values, which `obstore` reads from the environment. On `gpu`, the Incus root's outputs supply them ([its README](infra/targets/incus/README.md)):

```sh
export OBJECT_STORE_URL='s3://raw'
export AWS_ENDPOINT='https://127.0.0.1:8555'           # a forward to the bucket server
export AWS_REGION='us-east-1'
export AWS_ACCESS_KEY_ID='...'                         # the etl key; the mirror stage uses the mirror key
export AWS_SECRET_ACCESS_KEY='...'
export OBJECT_STORE_CA_FILE=/path/to/incus-server.pem  # object_store_ca, a PEM file
```

- **Path style.** `obstore` addresses the bucket as `ENDPOINT/BUCKET/KEY` unless `AWS_VIRTUAL_HOSTED_STYLE_REQUEST` is true. Incus needs path style, so leave it unset.
- **Signing.** `obstore` signs with SigV4 for the region. Incus accepts any region.
- **Create-only writes.** `obstore` sends `If-None-Match: *`, and Incus answers `412` for an existing key.
- **CA.** `open_store` adds the certificate in `OBJECT_STORE_CA_FILE` to the system roots. The Incus server certificate names `127.0.0.1` but not the bridge address `10.77.0.1`, so a client must reach the endpoint through a forward on `127.0.0.1` for TLS to verify ([ADR 0008](docs/adr/0008-object-store-tls.md)). A store with a public certificate needs no CA.

The keys are secrets. Keep them out of the Incus `environment.*` config, which `incus config show` prints. Give them to the container as files, and export them only in the process that needs them ([ADR 0004](docs/adr/0004-orchestration-and-environments.md)).

## Check a deployment

The command `agent_traces.smoke` checks a deployed target against the application contract. It reads the target root's outputs from `tofu output -json` on stdin, so no secret appears in an argument or in its output. It checks an object round trip from the `mirror` key to the `etl` key, that the `etl` key cannot write, that a create-only write to an existing key fails, that each database role connects, and that the dev role cannot connect to the prod database. The [Incus README](infra/targets/incus/README.md#check-the-deployment) shows how to run it.

## Make a Claude Code fixture

The directories under `tests/fixtures/claude-code/` hold content-free copies of real Claude Code sessions. The module `agent_traces.skeleton` makes them. It keeps the line types, the content block types, the links between lines and files, the token counts, and the time between lines. It replaces text, paths, names, and tool inputs with placeholders such as `str-00042`, and it replaces each id with a fake id of the same shape.

To regenerate a fixture, remove its directory and run the tool on the session's top-level file:

```sh
rm -r tests/fixtures/claude-code/fork
nix develop -c uv run python -m agent_traces.skeleton ~/.claude/projects/PROJECT/SESSION.jsonl tests/fixtures/claude-code/fork
```

The tool also reads `SESSION/subagents/*.jsonl` next to that file. It prints the key names that it replaced to stderr. Add a key to the rules in `src/agent_traces/skeleton.py` only if its value can never hold transcript content. The tool refuses to write anything if the structural counts or the parsed rows of its output differ from those of its input. Keep the source path out of commits.

The fixtures `v2-0`, `progress`, and `late-types` come from sessions in the production archive. `skeleton.build_lines` takes a session's lines in memory and `skeleton.write` writes the fixture, so they were made inside the application container from the bucket's objects, and only the tool's output left the server.

`tests/test_fixtures.py` guards the committed fixtures without running the tool. It checks that every key and every string is an allowlisted name or value, a generated placeholder, a fake id, or a shifted timestamp. It also checks that each fixture still matches the structural counts in its `profile.json`.

## Make a Codex fixture

The directories under `tests/fixtures/codex/` hold content-free copies of real Codex thread trees. The module `agent_traces.codex_skeleton` makes them with the same rules as the Claude Code tool. It also keeps the line of a tool's output that says how the tool exited, such as `Process exited with code 1`, and the thread id in a `spawn_agent` call's output, because the parser reads both. Model names become placeholders.

To regenerate a fixture, remove its directory and run the tool on any file of the root thread:

```sh
rm -r tests/fixtures/codex/subagent
nix develop -c uv run python -m agent_traces.codex_skeleton ~/.codex/sessions/YYYY/MM/DD/ROLLOUT.jsonl.zst tests/fixtures/codex/subagent
```

The tool collects every segment file of the thread and of each thread under it from `sessions/` and `archived_sessions/`. It refuses to write anything if the structural profile or the parsed rows of its output differ from those of its input. Keep the source path out of commits. `tests/test_codex_fixtures.py` guards the committed fixtures the way `tests/test_fixtures.py` guards the Claude Code ones.
