# Deploy the Incus target

This OpenTofu root creates the project's storage, its Postgres container, the databases inside it, and the application container on the Incus host `gpu`. It talks to `incusd` over the local unix socket and to Postgres over `incusbr0`, so you run every command on the Incus host itself. The state lives in `infra/targets/incus/terraform.tfstate` in the clone at `~/ws/code/personal/agent-traces` on `gpu`, and nowhere else.

The root creates these resources:

- The ZFS storage pool `agent-traces` on the dataset `storage/private/incus-agent-traces`.
- The storage bucket `raw` with the keys `mirror` (role `admin`) and `etl` (role `read-only`).
- The custom volumes `postgres-data`, `postgres-secrets`, and `app-secrets`.
- The profile `agent-traces`, with the root disk on the pool and a NIC on `incusbr0`.
- The OCI container `agent-traces-postgres`, from `postgres:17` on Docker Hub, at the fixed address `10.77.0.10`.
- In Postgres, the databases `traces_prod`, `traces_dev`, and `prefect`, each owned by a login role of the same name ([ADR 0004](../../../docs/adr/0004-orchestration-and-environments.md)). No other role but the superuser can connect to a database, and `pg_trgm` exists in `prefect`.
- The OCI container `agent-traces-app`, from the application image, at the fixed address `10.77.0.11`, once an image is imported ([Run the application](#run-the-application)).

It manages no existing resource: not the `default` pool, not `incusbr0`, and no other instance.

## Check the host first

The `ws` repository owns the host side ([ADR 0002](../../../docs/adr/0002-storage-portability-seam.md)). Before you apply, confirm these on the Incus host:

1. Load the encryption key of `storage/private`. A pool on a locked dataset still reports as ready, so check it with `zfs get keystatus storage/private`.
2. Confirm that `incus config get core.storage_buckets_address` prints `10.77.0.1:8555`. The `ws` preseed sets it, and its firewall opens the port on `incusbr0` only. The tailnet and the LAN cannot reach it.
3. Confirm that your user is in the `incus-admin` group. The provider needs write access to the unix socket.
4. Confirm that `incusbr0` exists with `incus network show incusbr0`, and that no instance holds `10.77.0.10`.

## Apply

Run these commands from the repository root on the Incus host:

```sh
nix develop -c tofu -chdir=infra/targets/incus init
nix develop -c tofu -chdir=infra/targets/incus plan -out=tfplan
nix develop -c tofu -chdir=infra/targets/incus apply tfplan
rm infra/targets/incus/tfplan
```

Read the plan before you apply it. On a first apply, it creates 23 resources and changes nothing that exists.

The apply pulls `postgres:17`, starts the container, and waits until Postgres accepts TCP connections. It checks that with `pg_isready` through `incus exec`, because the image's first start initializes the data directory with a server that listens on its unix socket only. Then the `postgresql` provider connects as the superuser over `incusbr0` and creates the roles and databases. The image serves no TLS, so that connection is plain text on the host's private bridge.

A run of `plan` or `apply` needs the Postgres container running, because the provider reads the roles and databases back.

## Read the outputs

```sh
nix develop -c tofu -chdir=infra/targets/incus output
nix develop -c tofu -chdir=infra/targets/incus output -raw database_url | some-command
```

`output -raw` and `output -json` print secrets. Pipe them into the command that needs them, and never into a terminal, a file, or a log.

| Output | Value |
|---|---|
| `object_store_url` | `s3://raw`. |
| `database_url` | The `traces_prod` database as the `traces_prod` role. Sensitive. |
| `image` | The application image's Incus alias, such as `agent-traces-app/f40f06e1634c`. `import-image.sh` writes it to `image.auto.tfvars`. |
| `object_store_endpoint` | Where the bucket server listens, `https://10.77.0.1:8555`. |
| `object_store_region` | `us-east-1`. Incus accepts any region. |
| `object_store_ca` | The PEM certificate that the bucket server presents. Not secret. |
| `database_url_dev` | The `traces_dev` database as the `traces_dev` role. Sensitive. |
| `database_url_prefect` | The `prefect` database as the `prefect` role. Sensitive. |
| `database_url_admin` | The `postgres` database as the superuser. For administration only. Sensitive. |
| `bucket_key_mirror` | Access key and secret key with the `admin` role. Sensitive. |
| `bucket_key_etl` | Access key and secret key with the `read-only` role. Sensitive. |

The first three outputs are the contract that every target produces ([ADR 0002](../../../docs/adr/0002-storage-portability-seam.md)). Prefect wants a `postgresql+asyncpg://` URL. Change the scheme of `database_url_prefect` when you hand it to Prefect.

## Reach the bucket with TLS

The bucket server presents the Incus server certificate. It is self-signed and names `gpu`, `127.0.0.1`, and `::1`, but not `10.77.0.1`. A client that verifies TLS, such as `obstore`, therefore refuses `https://10.77.0.1:8555` with `NotValidForName`. A client reaches the endpoint through a forward on `127.0.0.1` and trusts `object_store_ca` as its root. [ADR 0008](../../../docs/adr/0008-object-store-tls.md) records the measurements and the choice.

On `gpu`, start a forward:

```sh
nix shell nixpkgs#socat -c socat TCP-LISTEN:8555,bind=127.0.0.1,reuseaddr,fork TCP:10.77.0.1:8555
```

## Check the deployment

The smoke test reads the outputs on stdin and checks the bucket and every database role ([ADR 0002](../../../docs/adr/0002-storage-portability-seam.md)). With the forward above running, run it on `gpu` from the repository root:

```sh
nix develop -c tofu -chdir=infra/targets/incus output -json \
  | nix develop -c uv run python -m agent_traces.smoke --endpoint https://127.0.0.1:8555
```

It prints each check as JSON and exits with 0 only if all of them pass. It checks that an object written with the `mirror` key reads back identical with the `etl` key, that the `etl` key cannot write, that a create-only write to an existing key fails, that each role connects to its own database, and that the `traces_dev` role cannot connect to `traces_prod`. It deletes its objects under `smoke/` afterwards and reports that as a check too.

An Incus bucket answers a write with a read-only key with `400 InvalidRequest` ("Operation not permitted by credential role"), not `403`. The smoke test counts any `4xx` answer as a refusal.

An Incus bucket also refuses the bulk delete call, `POST ?delete`, with `400` ("Bucket lifecycle is managed by the Incus API"). `obstore.delete` uses that call, so it fails on this bucket. The smoke test deletes each object with a presigned `DELETE` instead. No stage of the flow deletes objects.

## Migrate the databases

The application container migrates `traces_prod` each time it starts. To migrate by hand, each environment migrates its own database as its own role:

```sh
DATABASE_URL="$(nix develop -c tofu -chdir=infra/targets/incus output -raw database_url)" \
  nix develop -c uv run alembic upgrade head
DATABASE_URL="$(nix develop -c tofu -chdir=infra/targets/incus output -raw database_url_dev)" \
  nix develop -c uv run alembic upgrade head
```

## Reach the services from a Mac

Neither the bucket server nor Postgres listens on the tailnet. Open an SSH tunnel through `gpu`:

```sh
ssh -N -L 8555:10.77.0.1:8555 -L 15432:10.77.0.10:5432 gpu
```

- The bucket is then at `https://127.0.0.1:8555`. The certificate names `127.0.0.1`, so TLS verifies with `object_store_ca` as the root. Fetch that certificate with `ssh gpu cat /var/lib/incus/server.crt`.
- Postgres is then at `127.0.0.1:15432`. Port 15432 avoids a local Postgres on 5432.

To run the smoke test from the Mac through the tunnel, give it both addresses:

```sh
ssh gpu 'cd ~/ws/code/personal/agent-traces && nix develop -c tofu -chdir=infra/targets/incus output -json' \
  | nix develop -c uv run python -m agent_traces.smoke \
      --endpoint https://127.0.0.1:8555 --database-address 127.0.0.1:15432
```

The outputs then cross the SSH connection into the smoke process's memory. They are never written to disk on the Mac.

## Measurements

Measured on `gpu` on 2026-12-03 between 14:37 and 15:06 UTC. Incus 7.7 and OpenTofu 1.11.14. The pool `storage` (raidz1 on four hard disks) was `ONLINE`, its last scrub had ended on 2026-12-01, no scrub or backup ran, and the load average was below 1. Five virtual machines were running.

| Operation | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| Create a ZFS pool under `storage/private` (`incus storage create`) | 5.9 s | 6.0 s | 6.1 s |
| Create a bucket on it (`incus storage bucket create`) | 1.6 s | 1.7 s | 1.7 s |
| Create a bucket key | 47 ms | 40 ms | 53 ms |
| First request to `raw` after 125 s without requests | 0.51 s | 0.53 s | 0.53 s |
| The request right after it | 0.45 s | 0.45 s | 0.47 s |

The pool and bucket runs used throwaway pools `at-timing-1` to `at-timing-3`, removed afterwards. The first `apply` reported 6 s for the pool `agent-traces` and 2 s for the bucket `raw`. The requests were `obstore` GETs of a 1 KiB object through the `socat` forward with TLS verified, one at a time.

An idle bucket no longer costs tens of seconds. Every request that has no other request in flight costs about 0.45 s, because Incus runs `zfs set` and mounts the bucket's dataset for it. The first request after the pause costs about 70 ms more, probably a new TLS connection, because the client's idle connection had closed. Requests that overlap share one mount and took 8 to 10 ms on 2026-12-01 ([ADR 0003](../../../docs/adr/0003-raw-collection.md)), so a client that reads many objects should keep several requests in flight.

During the scrub of 2026-12-01, the same pool creation took 376 s, a bucket and its key 106 s, and the first request to an idle bucket 25 to 29 s ([ADR 0003](../../../docs/adr/0003-raw-collection.md)). The scrub, not the bucket, caused those times.

## Run the application

The container `agent-traces-app` runs the Prefect server and serves the daily flow ([ADR 0011](../../../docs/adr/0011-application-container.md)). Its entrypoint migrates `traces_prod` to head, starts the server on `127.0.0.1:4200` inside the container, and then serves `agent-traces/daily`, at 05:00 America/Chicago, one run at a time. SIGTERM, which `incus stop` sends, stops both processes.

- **Bucket.** A `proxy` device with `bind=instance` listens on `127.0.0.1:8555` inside the container and connects to `10.77.0.1:8555` from the host, so TLS verifies against `object_store_ca` ([ADR 0008](../../../docs/adr/0008-object-store-tls.md)).
- **Archive.** The archive is mounted read-only at `/srv/archive` with `shift=true`, an idmapped mount. The entrypoint runs as uid 989 and gid 982, the archive owner's ids, so it reads the 0700 tree without a change to its owner or mode, in an unprivileged container.
- **UI.** A second `proxy` device puts the server on the host's `127.0.0.1:4200`. Nothing on the tailnet, the LAN, or the bridge reaches it.
- **Start.** Neither container starts at boot. The `ws` unit `agent-traces-containers.service` starts Postgres and then the application once the storage key is loaded.

### Rebuild and redeploy the application

After a merge that changes the pipeline, on `gpu`:

```sh
cd ~/ws/code/personal/agent-traces
git pull --ff-only
nix develop -c infra/targets/incus/import-image.sh
nix develop -c tofu -chdir=infra/targets/incus plan -out=tfplan
nix develop -c tofu -chdir=infra/targets/incus apply tfplan
rm infra/targets/incus/tfplan
```

`import-image.sh` builds `.#app-incus-image` from the commit at `HEAD`, imports it unless Incus already holds it, names it `agent-traces-app/<first 12 hex of its fingerprint>`, and writes the name to `image.auto.tfvars`, which `plan` reads. The name changes only when the image's bytes change: a commit that changes only the docs or the infrastructure keeps the name. A new image replaces the container; a run in progress stops and the next scheduled run redoes it. The new container's entrypoint runs the migrations before the flow can start. A build takes about a minute.

To roll back, write an older alias into `image.auto.tfvars` and apply. `incus image list agent-traces-app` lists the imported images; delete old ones with `incus image delete`. A schema change is not rolled back.

### Check the container

```sh
incus exec agent-traces-app --user 989 --group 982 --cwd /tmp -- python -m agent_traces.app check
nix develop -c tofu -chdir=infra/targets/incus output -json \
  | incus exec agent-traces-app --user 989 --group 982 --cwd /tmp -- \
      python -m agent_traces.smoke --endpoint https://127.0.0.1:8555
```

The first reads every setting from its file, opens the bucket with each key, lists the archive, and connects to both databases. The second runs the [smoke test](#check-the-deployment) through the container's proxy device.

### Open the UI

From a Mac:

```sh
ssh -N -L 4200:127.0.0.1:4200 gpu
```

Then open `http://127.0.0.1:4200`. Keep local port 4200: the UI calls the API at the address that the server announces, `http://127.0.0.1:4200/api`.

### Start a run and read it

```sh
prefect() {
  incus exec agent-traces-app --user 989 --group 982 --cwd /tmp \
    --env PREFECT_API_URL=http://127.0.0.1:4200/api -- prefect "$@"
}
prefect deployment run agent-traces/daily        # start a run now
prefect flow-run ls --limit 5                    # recent and scheduled runs
prefect flow-run logs <flow-run-id>              # one run's log
incus console agent-traces-app --show-log        # the entrypoint's own output
incus info agent-traces-app | grep -A3 Memory    # memory now and at peak
```

The logs hold one JSON summary per mirror run and one for the process stage: counts, ids, and error class names.

## Variables

| Variable | Default | Meaning |
|---|---|---|
| `pool_name` | `agent-traces` | Name of the Incus storage pool. |
| `pool_source` | `storage/private/incus-agent-traces` | ZFS dataset behind the pool. Incus creates it. Its parent must exist and must be unlocked. |
| `object_store_endpoint` | `https://10.77.0.1:8555` | HTTPS address of the bucket server. It must match `core.storage_buckets_address`. |
| `object_store_region` | `us-east-1` | Region that S3 clients sign requests for. |
| `incus_server_certificate` | `/var/lib/incus/server.crt` | Path of the certificate that the bucket server presents. |
| `postgres_address` | `10.77.0.10` | Fixed address of the Postgres container on `incusbr0`. |
| `image` | empty | Incus alias of the application image. Empty means no application container. |
| `app_address` | `10.77.0.11` | Fixed address of the application container on `incusbr0`. |
| `app_memory_limit` | `16GiB` | Memory limit of the application container. |
| `archive_source` | `/srv/storage/agent-traces` | Host path of the raw archive, mounted read-only. |
| `archive_uid`, `archive_gid` | `989`, `982` | Ids of the archive's owner, the host user `agent-traces`. The application runs as them. |
| `flow_cron`, `flow_timezone` | `0 5 * * *`, `America/Chicago` | When the daily flow runs. Keep the zone equal to the host's. |
| `prefect_host_port` | `4200` | Port of the Prefect UI and API on the host's loopback. |

To override a default, pass `-var 'name=value'` to `plan`. The `.gitignore` excludes `*.tfvars` files, so a local `terraform.tfvars` file stays out of Git.

## Where secrets end up

The root creates six secrets: the Postgres superuser password, a password for each of the three roles, and the two bucket keys.

- **State.** `infra/targets/incus/terraform.tfstate` holds all six in plain text. The `.gitignore` excludes it. Keep it on the Incus host, and never commit or copy it to another machine.
- **Plan file.** `tfplan` also holds them in plain text. The `.gitignore` excludes it. Delete it after the apply.
- **The `postgres-secrets` volume.** It holds the superuser password in the file `postgres-password`, owned by uid 999 with mode `0400`. The container mounts the volume read-only at `/run/secrets`.
- **Postgres.** It stores each role's password as a SCRAM verifier.
- **The `app-secrets` volume.** It holds the `traces_prod` and `prefect` URLs with their passwords, both bucket keys, and the bucket CA, as files owned by the archive's uid with mode `0400`. The application container mounts it read-only at `/run/secrets` and finds each file through a `*_FILE` setting. No secret is an `environment.*` value, so `incus config show` prints none.
- **Outputs.** `tofu output` masks the sensitive values. `-raw` and `-json` print them.

### Why the superuser password sits on a volume

The image reads its password from the file named in `POSTGRES_PASSWORD_FILE`. The provider's `file` block on `incus_instance` uploads a file only after the container starts, so the entrypoint can run before the file exists. The `file` block on `incus_storage_volume` writes the file when it creates the volume, before the container exists.

The instance config sets `environment.POSTGRES_PASSWORD_FILE` to the file path. The password itself is never an environment value.

A new password does not change a running database. The image reads the file only when it initializes an empty data directory.
