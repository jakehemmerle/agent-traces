# 0011. Application container: archive access, secrets, schedule, and UI

Date: 2026-12-03
Status: proposed

## Context

[0004](0004-orchestration-and-environments.md) puts the Prefect server and one `flow.serve()` process in the `app` container, mounts the archive read-only, and gives secrets as files. It leaves open how the process reads the archive, how the application finds its secrets, when the daily run happens, how a missed run catches up, and how anyone reaches the UI.

Measured on `gpu` on 2026-12-03:

- The archive `/srv/storage/agent-traces` is mode 0700, owned by the host user `agent-traces` (uid 989, gid 982), with files 0600. It must not change.
- The containers are unprivileged. Container uid 0 is host uid 1,000,000.
- Incus 7.7, OpenZFS 2.4.4 and kernel 6.18 mount a disk device with `shift=true` as an idmapped mount. In the container, `/srv/archive` is `ro,idmapped`, owned by 989:982 with mode 700, and uid 989 lists it.
- Devices sync at 04:00 local time. The host's time zone is America/Chicago.
- Prefect 3.9.6 creates scheduled runs ahead of time. Redeploying a deployment deletes only future auto-scheduled runs. A served runner picks up every scheduled run whose time has passed. By default, `serve()` pauses the schedule when it stops.

## Options considered

Reading the archive:

- **A privileged container.** Its root is the host's root.
- **`raw.idmap` that maps host uid 989 into the container.** A container process then holds host uid 989, the receiver's identity.
- **Change the archive's group or mode.** That changes the system of record.
- **A shifted, read-only mount, with the process running as uid 989 inside the container.** The process holds host uid 1,000,989. Only the mount translates ownership, and the mount is read-only.

Finding secrets: a secrets directory with fixed names, or the `NAME_FILE` convention that the official Postgres image uses.

Catching up a missed run: a run on every container start, or Prefect's own late runs.

Reaching the UI: listen on the container's bridge address, or on the host's loopback through an Incus proxy device.

## Decision

- **Archive.** `app.tf` mounts the archive at `/srv/archive` with `readonly=true` and `shift=true`. The entrypoint runs as `oci.uid` 989 and `oci.gid` 982, the archive owner's ids, which are variables of the root.
- **Secrets.** A setting `NAME` comes from the environment value `NAME` or from the file that `NAME_FILE` names, never both (`agent_traces.config`). The container sets only `*_FILE` paths for the two database URLs, the two bucket keys, and the CA. The files are 0400 files of uid 989 on the `app-secrets` volume. Only the Prefect server's process receives the Prefect database URL in its environment.
- **Migrations.** The entrypoint migrates `traces_prod` to head before it starts anything, so a new image never runs a flow against an older schema. A failed migration stops the container.
- **Schedule.** The flow runs daily at 05:00 America/Chicago, one hour after the sync. Both are variables.
- **Missed runs.** The served runner never pauses the schedule (`pause_on_shutdown=False`) and runs one flow at a time (`limit=1`). A run whose time passed while the containers were down stays scheduled, and the runner runs it at the next start. No code of ours decides what was missed.
- **UI.** The server listens on `127.0.0.1:4200` inside the container. A proxy device listens on the host's `127.0.0.1:4200`. Anyone reaches the UI with an SSH tunnel to `gpu`.
- **Memory.** The container's limit is 16 GiB.

## Consequences

- The archive keeps its owner and mode, and the container stays unprivileged. A process in the container can read every archived file, including the unscrubbed data and the databases with login tables. The read-only mount is the only guard against writes.
- If the `agent-traces` user's uid or gid changes, the variables must follow, or the mirror stage fails with a permission error.
- A secret never appears in `incus config show`. Anyone who can read the volume or `/proc/<pid>/environ` of the Prefect server inside the container can read the secrets.
- After a stop of more than a day, every scheduled run that passed runs once at the next start, one after another. Prefect keeps about three runs ahead, so at most about three runs queue. Each is safe to repeat.
- A run killed by a container stop stays `Running` in Prefect. The next start does not resume it. The next scheduled run redoes its work.
- The UI is unreachable from the tailnet, the LAN, and the other guests on the bridge. It has no authentication of its own, so anyone with a shell on `gpu` can use it.
- The image carries the mount points `/run/secrets` and `/srv/archive`. On a container's first start, Incus 7.7 did not mount a disk device whose mount point was missing, and the start failed. A different path in `app.tf` needs the same path in the image.
