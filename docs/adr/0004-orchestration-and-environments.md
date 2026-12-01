# 0004. Orchestration and environments

Date: 2026-12-01
Status: accepted

## Context

Prefect orchestrates the ETL, Postgres holds the normalized data, and the code is Python managed by uv in a Nix dev shell. One developer builds the prototype.

The raw archive is on `gpu` ([0003](0003-raw-collection.md)), so the ETL must run on `gpu`. Devices sync at 04:00, so one run per day is enough.

Two environments exist. The `prod` environment holds real traces. The `dev` environment holds fixtures. Real traces must stay out of the repository. No hard gate is required.

Measured on 2026-12-01:

- `gpu` has 251 GB of memory and 96 cores. No Postgres runs on the host.
- The development Mac has no container runtime installed. A Colima virtual machine, started from an ephemeral `nix shell`, runs a Postgres 17 container for now.

## Options considered

Prefect control plane:

- **Prefect Cloud, free tier.** It allows five deployments and seven days of run history. Whether it accepts our own workers is unclear.
- **Self-hosted Prefect server.** It needs Postgres 14.9 or later with `pg_trgm`. It can share one Postgres instance with the application under a separate database.

Running flows:

- **Work pools and workers.** They suit several machines or per-run containers.
- **`flow.serve()`.** One long-running process schedules and runs the flows.

Trigger:

- **An event when new objects land.** Open-source Prefect supports event triggers, but our own code would have to emit the events.
- **A daily schedule plus a ledger of processed files.**

Database location:

- **A container on each development machine.** Tests run offline. Each Mac then needs an always-on virtual machine.
- **A Postgres container on `gpu` for `prod` only.**
- **A Postgres container on `gpu` for both environments.** Every development machine reaches it over the tailnet.

## Decision

We will run two Incus containers on `gpu`. Both use the project's ZFS-backed pool ([0002](0002-storage-portability-seam.md)).

- The `postgres` container runs the official Postgres 17 image. Its data directory is a custom volume on the pool.
- The `app` container runs the application image. Its entrypoint starts a self-hosted Prefect 3.9 server and one `flow.serve()` process.
- Incus pulls the application image from a private registry.
- The `app` container mounts the raw archive read-only for the mirror stage ([0003](0003-raw-collection.md)).
- Secrets reach the containers as files, not as environment variables.
- Neither container starts at boot. A host unit starts both after the storage key is loaded.

Inside Postgres:

- Postgres has three databases: `traces_prod`, `traces_dev`, and `prefect`. Each database has its own role. The `traces_dev` role has no rights on `traces_prod`.
- The flow runs once a day after the sync window. The stages are discover, scrub, parse, and load.
- A ledger table records each file, stage, and stage version. A stage runs when the ledger has no row for its current version. A parser change therefore reprocesses the affected files.
- Only scrubbed text reaches Postgres.
- The environments differ only in `DATABASE_URL` and `OBJECT_STORE_URL`. The `dev` environment reads synthetic fixtures from `tests/fixtures/`. The `prod` environment reads the archive.

Tooling defaults, which are cheap to change:

- `gitleaks` finds the secrets, and Python code redacts them. Entropy rules are off at first.
- Alembic manages migrations.
- The dev shell is a plain Nix `devShell` with uv.

## Consequences

- No always-on virtual machine is needed on a development machine. The Colima container is removed once the `gpu` containers exist.
- The `app` container runs two processes from one entrypoint. A target that needs one process per container splits the Prefect server from the flow process.
- After a reboot, nothing runs until someone unlocks the storage. A missed daily run must catch up on the next start.
- Development and tests need tailnet access to `gpu`.
- One wrong `DATABASE_URL` points a process at the other environment. The separate roles limit the damage.
- The normalized tables can be rebuilt from the archive. The `annotations` table cannot. The Postgres volume needs snapshots or dumps before anyone writes annotations.
- A Prefect upgrade migrates the `prefect` database on start. Client and server versions must match.
- A second machine that runs flows needs a move from `flow.serve()` to a work pool.
