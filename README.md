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

The command `agent_traces.run` processes an archive once. It reads the new inventories from the object store, then scrubs, parses, and loads each Claude Code trace that needs it. [ADR 0006](docs/adr/0006-inventory-format.md) describes the inventories and the rules that choose a trace.

```sh
export OBJECT_STORE_URL='s3://BUCKET'   # or a local directory path
export DATABASE_URL='postgresql://USER@HOST/DATABASE'
nix develop -c uv run python -m agent_traces.run
```

The command prints a JSON summary: inventories read, captures discovered, traces processed, traces skipped, and failures by error class. It exits with 1 if any trace failed. A failed trace gets no ledger row, so the next run tries it again.

## Make a Claude Code fixture

The directories under `tests/fixtures/claude-code/` hold content-free copies of real Claude Code sessions. The module `agent_traces.skeleton` makes them. It keeps the line types, the content block types, the links between lines and files, the token counts, and the time between lines. It replaces text, paths, names, and tool inputs with placeholders such as `str-00042`, and it replaces each id with a fake id of the same shape.

To regenerate a fixture, remove its directory and run the tool on the session's top-level file:

```sh
rm -r tests/fixtures/claude-code/fork
nix develop -c uv run python -m agent_traces.skeleton ~/.claude/projects/PROJECT/SESSION.jsonl tests/fixtures/claude-code/fork
```

The tool also reads `SESSION/subagents/*.jsonl` next to that file. It prints the key names that it replaced to stderr. Add a key to the rules in `src/agent_traces/skeleton.py` only if its value can never hold transcript content. The tool refuses to write anything if the structural counts of its output differ from those of its input. Keep the source path out of commits.

`tests/test_fixtures.py` guards the committed fixtures without running the tool. It checks that every key and every string is an allowlisted name or value, a generated placeholder, a fake id, or a shifted timestamp. It also checks that each fixture still matches the structural counts in its `profile.json`.
