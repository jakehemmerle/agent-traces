# 0005. Test database

Date: 2026-12-02
Status: proposed

## Context

[0004](0004-orchestration-and-environments.md) puts the `traces_dev` database on `gpu` and states that development and tests need tailnet access to `gpu`.

Tests create tables, drop them, and break constraints on purpose. They need a database that each run owns. A shared `traces_dev` gives one run's leftovers to the next run, and two runs at once can collide.

The dev shell already provides PostgreSQL 17. On the development Mac on 2026-12-02, inside `nix develop`, `initdb`, `pg_ctl start` on a unix socket, and one `psql` query took 1.6 s in one run, on PostgreSQL 17.12. macOS limits a unix socket path to 104 bytes.

## Options considered

- **`traces_dev` on `gpu`.** Tests need the tailnet, and runs share state.
- **A Postgres container on each development machine.** Each Mac then needs a container runtime, which [0004](0004-orchestration-and-environments.md) removes.
- **A throwaway cluster from the dev shell's own binaries.** Each test session runs `initdb` in a new directory, starts the server on a unix socket with no TCP listener, and deletes the directory at the end.

## Decision

Tests start a throwaway Postgres cluster from the dev shell's `initdb` and `pg_ctl`. The cluster listens only on a unix socket in a short directory under `/tmp`, and the test session removes it afterwards. Each test that needs a schema gets a new database inside that cluster.

If `initdb` or `pg_ctl` is not on `PATH`, the tests fail with a message that says to run them inside `nix develop`.

`traces_dev` on `gpu` stays as [0004](0004-orchestration-and-environments.md) describes it, for the `dev` flow that reads fixtures.

## Consequences

- Tests need no container, no virtual machine, and no network.
- Tests run on the dev shell's PostgreSQL major version, which must match the `postgres:17` image on `gpu`. A version bump changes both places.
- The tests do not cover the network, authentication, or the roles on `gpu`. The smoke test from [0002](0002-storage-portability-seam.md) covers the connection to a deployed database.
- Development without `gpu` is possible. Running the `dev` flow still needs the tailnet.
