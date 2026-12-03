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

The command prints a JSON summary: inventories read, captures discovered, traces processed, traces skipped, and failures by error class. It exits with 1 if any trace failed. A failed trace gets no ledger row, so the next run tries it again.

## Codex sessions

The flow parses Codex session files next to Claude Code ones, into the same tables. [ADR 0009](docs/adr/0009-codex-sessions.md) records the mapping and the facts it rests on.

- **Which files.** Only rollout files under the archive roots `codex-sessions` and `codex-archived_sessions` are fetched (`codex.SESSION_PATHS`). The SQLite databases, logs, and every other Codex root are recorded in `raw_files` and never fetched.
- **Renames.** Codex compresses a finished file to `.jsonl.zst` and moves an archived thread's files, so one file can have four source ids. Selection names a file by the thread id and segment id in its name, and takes the newest capture of that name. The scrub stage decompresses Zstandard payloads.
- **Traces.** A trace is a root thread and every subagent thread under it. Before selection, the run reads the first line of one file of each new thread to learn its parent, and keeps it in `codex_threads`.
- **Turns and segments.** `messages.turn_id` holds the Codex turn. Each file is one session, and `sessions.harness_session_id` holds its thread id. A resumed thread's later files continue the first one.
- **Versions.** The parser knows Codex 0.77 to 0.171. Another version, or an unknown line or item type, fails the trace with an error that names it.

Each harness parses at its own parser version, so a new Codex parser version reruns only Codex traces.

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

The tool also reads `SESSION/subagents/*.jsonl` next to that file. It prints the key names that it replaced to stderr. Add a key to the rules in `src/agent_traces/skeleton.py` only if its value can never hold transcript content. The tool refuses to write anything if the structural counts of its output differ from those of its input. Keep the source path out of commits.

`tests/test_fixtures.py` guards the committed fixtures without running the tool. It checks that every key and every string is an allowlisted name or value, a generated placeholder, a fake id, or a shifted timestamp. It also checks that each fixture still matches the structural counts in its `profile.json`.

## Make a Codex fixture

The directories under `tests/fixtures/codex/` hold content-free copies of real Codex thread trees. The module `agent_traces.codex_skeleton` makes them with the same rules as the Claude Code tool. It also keeps the line of a tool's output that says how the tool exited, such as `Process exited with code 1`, and the thread id in a `spawn_agent` call's output, because the parser reads both. Model names become placeholders.

To regenerate a fixture, remove its directory and run the tool on any file of the root thread:

```sh
rm -r tests/fixtures/codex/subagent
nix develop -c uv run python -m agent_traces.codex_skeleton ~/.codex/sessions/YYYY/MM/DD/ROLLOUT.jsonl.zst tests/fixtures/codex/subagent
```

The tool collects every segment file of the thread and of each thread under it from `sessions/` and `archived_sessions/`. It refuses to write anything if the structural profile or the parsed rows of its output differ from those of its input. Keep the source path out of commits. `tests/test_codex_fixtures.py` guards the committed fixtures the way `tests/test_fixtures.py` guards the Claude Code ones.
