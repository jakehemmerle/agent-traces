# Deploy the Incus target

This OpenTofu root creates the project's storage and Postgres container on the Incus host. It talks to `incusd` over the local unix socket, so you run every command on the Incus host itself.

The root creates these resources:

- The ZFS storage pool `agent-traces`.
- The storage bucket `raw` with the keys `mirror` (role `admin`) and `etl` (role `read-only`).
- The custom volumes `postgres-data` and `postgres-secrets`.
- The profile `agent-traces`, with the root disk on the pool and a NIC on `incusbr0`.
- The OCI container `agent-traces-postgres`, from `postgres:17` on Docker Hub.

The application container is not defined yet. Its place is [`app.tf`](app.tf).

## Check the host first

The `ws` repository owns the host side ([ADR 0002](../../../docs/adr/0002-storage-portability-seam.md)). Before you apply, confirm these on the Incus host:

1. Load the encryption key of `storage/private`. A pool on a locked dataset still reports as ready, so check it with `zfs get keystatus storage/private`.
2. Confirm that `incus config get core.storage_buckets_address` prints an address. Without it, Incus has no S3 endpoint.
3. Confirm that your user is in the `incus-admin` group. The provider needs write access to the unix socket.
4. Confirm that `incusbr0` exists with `incus network show incusbr0`.

## Apply

Run these commands from the repository root on the Incus host:

```sh
nix develop -c tofu -chdir=infra/targets/incus init
nix develop -c tofu -chdir=infra/targets/incus plan -out=tfplan
nix develop -c tofu -chdir=infra/targets/incus apply tfplan
```

Read the plan before you apply it. On a first apply, it creates nine resources and changes nothing that exists.

The apply pulls `postgres:17`, starts the container, and waits for its IPv4 address. Postgres initializes its data directory on the first start.

## Read the outputs

```sh
nix develop -c tofu -chdir=infra/targets/incus output
nix develop -c tofu -chdir=infra/targets/incus output -raw database_url
nix develop -c tofu -chdir=infra/targets/incus output -json bucket_key_mirror
```

| Output | Value |
|---|---|
| `object_store_url` | `s3://raw`. |
| `object_store_endpoint` | The bucket server's HTTPS address. |
| `database_url` | A superuser URL for the `postgres` database. Sensitive. |
| `image` | The application image. Empty for now. |
| `bucket_key_mirror` | Access key and secret key with the `admin` role. Sensitive. |
| `bucket_key_etl` | Access key and secret key with the `read-only` role. Sensitive. |

The first four outputs are the contract that every target produces ([ADR 0002](../../../docs/adr/0002-storage-portability-seam.md)).

`database_url` uses the address that DHCP on `incusbr0` gave the container. If the container gets a new address, run `apply` again to refresh the output.

## Variables

| Variable | Default | Meaning |
|---|---|---|
| `pool_name` | `agent-traces` | Name of the Incus storage pool. |
| `pool_source` | `storage/private/incus-agent-traces` | ZFS dataset behind the pool. Incus creates it. Its parent must exist and must be unlocked. |
| `object_store_endpoint` | `https://10.77.0.1:8555` | HTTPS address of the bucket server. It must match `core.storage_buckets_address`. |
| `image` | empty | Image reference of the application container. |

To override a default, pass `-var 'name=value'` to `plan`. The `.gitignore` excludes `*.tfvars` files, so a local `terraform.tfvars` file stays out of Git.

## Where secrets end up

The root creates three secrets: the Postgres superuser password and the two bucket keys.

- **State.** `infra/targets/incus/terraform.tfstate` holds all three in plain text. The `.gitignore` excludes it. Keep it on the Incus host, and never commit or copy it to another machine.
- **Plan file.** `tfplan` also holds them in plain text. Delete it after the apply.
- **The `postgres-secrets` volume.** It holds the password in the file `postgres-password`, owned by uid 999 with mode `0400`. The container mounts the volume read-only at `/run/secrets`.
- **Outputs.** `tofu output` masks the sensitive values. `-raw` and `-json` print them.

### Why the password sits on a volume

The image reads its password from the file named in `POSTGRES_PASSWORD_FILE`. The provider's `file` block on `incus_instance` uploads a file only after the container starts, so the entrypoint can run before the file exists. The `file` block on `incus_storage_volume` writes the file when it creates the volume, before the container exists.

The instance config sets `environment.POSTGRES_PASSWORD_FILE` to the file path. The password itself is never an environment value.

A new password does not change a running database. The image reads the file only when it initializes an empty data directory.
