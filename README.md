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
