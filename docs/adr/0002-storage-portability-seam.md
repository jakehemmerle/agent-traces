# 0002. Storage portability seam

Date: 2026-12-01
Status: accepted

## Context

The pipeline must deploy to two targets. The first target is Incus on the `gpu` server. The second target is Azure, which is not deployed yet. The infrastructure code should be as platform-agnostic as practical.

OpenTofu and Terraform share one language and one workflow across providers. Their resources are specific to each provider. An Azure storage account and an Incus storage bucket share almost no arguments. The largest differences are the ones that matter most: networking, identity, and whether Postgres is managed.

The application's needs are the same on both targets. The application reads objects, connects to Postgres, and runs as a container image.

State of `gpu` on 2026-12-01, measured over SSH:

- Incus 7.7 with one storage pool, `default`, on the `dir` driver. No storage buckets exist.
- Seven NixOS virtual machines, provisioned by Nix and Incus preseed from the `ws` repository. Neither OpenTofu nor Terraform is installed.

## Options considered

- **One generic module that spans both providers.** The module can accept only the inputs that both providers share. The module then either grows one flag per provider difference or hides the features that justify each platform.
- **Kubernetes on both targets.** Kubernetes makes the workload portable. A control plane is too much to run for one daily job, and storage and Postgres still need per-target code.
- **The same NixOS virtual machine on both targets.** This option fits how `gpu` works today. On Azure the option gives up managed Postgres and needs a custom image.
- **An application contract, with one thin root per target.** Each root produces the same output names. No module is shared across targets.

## Decision

We will put the portability seam at the application contract. The contract is three values:

- `OBJECT_STORE_URL`, which is an `s3://` URL on `gpu` and an `az://` URL on Azure. Tests use a local path.
- `DATABASE_URL`.
- `IMAGE`, which is the container image reference.

The application reads objects only through `obstore`, which supports local paths, S3, and Azure Blob behind one API.

We will use OpenTofu. Each target has its own root under `infra/targets/<target>/`. Each root outputs the three contract values under the same names. We will write `infra/targets/incus/` first. We will write `infra/targets/azure/` when the Azure deployment is real.

On `gpu`, all storage for this project sits on one Incus pool that uses the `zfs` driver, not on the `default` pool. Ownership splits in two:

- The `ws` repository owns host configuration: the address of the bucket endpoint, the firewall rule for it, and the unit that starts the containers after the storage key is loaded.
- The Incus root in this repository owns project resources: the pool and its ZFS dataset, the bucket, its keys, the Postgres volume, and the two containers.

One smoke test reads the outputs of a root and checks an object round trip and a database connection. The same test runs against every target.

## Consequences

- The application has no provider-specific code outside its configuration.
- The wiring that both targets share is written twice.
- The URL hides differences in authentication, listing speed, and upload limits. The smoke test is the place where those differences surface.
- OpenTofu becomes a second provisioning path on `gpu`, beside Nix and Incus preseed. The Incus root owns only the resources that it creates. The Incus root must not manage the existing guests.
- The S3 code path runs on `gpu` from the start. [0003](0003-raw-collection.md) describes the bucket.
- The provider writes each bucket key's secret into the OpenTofu state. The state file is private and is never committed.
