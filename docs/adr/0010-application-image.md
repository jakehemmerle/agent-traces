# 0010. Application image build and delivery

Date: 2026-12-03
Status: proposed

## Context

[0004](0004-orchestration-and-environments.md) says that Incus pulls the application image from a private registry. [0002](0002-storage-portability-seam.md) makes the image reference one of the three contract values, the `image` output.

Measured on 2026-12-03:

- Neither GitHub token, on the Mac or on `gpu`, has the `write:packages` scope, so neither can push to GitHub's registry.
- `gpu` runs no registry. Incus 7.7 reaches an OCI registry through `skopeo`, and a private package needs a pull credential as well.
- Per its source, `client/oci_images.go`, Incus converts a registry image into two tarballs, one with umoci's runtime `config.json` and a `metadata.yaml`, the other with the root filesystem. The image gets the property `type=oci`. `incus image import` accepts the same pair from local files, and an instance created from it is an application container with `oci.entrypoint`, `oci.cwd`, and the image's environment.
- The application image is rebuilt after every merge that changes the pipeline. Only `gpu` runs it.

## Options considered

- **GitHub's registry, with a token that has `write:packages`.** The owner must widen a token, `gpu` must hold a credential that can push, and Incus needs a pull credential for a private package. Every rebuild also goes to GitHub and back.
- **A registry on `gpu` that listens on loopback.** No new credential, but a new long-running service in `ws`, a TLS or insecure-registry decision for `skopeo`, and an Incus remote.
- **Build on `gpu` and import the image into Incus from local files.** No registry, no credential, and no service. The image lives in Incus's image store on `gpu` only.

How to build the image:

- **A Dockerfile.** No container builder runs on `gpu` or on the Mac.
- **Nix, from `uv.lock` with uv2nix.** The dev shell's nixpkgs provides Python 3.13 and gitleaks, so the scrub stage version matches between development and production. The build is reproducible.

## Decision

We will build the image with Nix on `gpu` and import it into Incus from local files. This replaces "Incus pulls the application image from a private registry" in 0004. The rest of 0004 stands.

- `nix/image.nix` builds the Python environment from `uv.lock` with uv2nix, wheels only, without the dev group. `dockerTools.streamLayeredImage` adds gitleaks, CA roots, `/tmp`, and the mount points of the secrets and the archive. Its entrypoint is `python -m agent_traces.app start`.
- The flake output `app-incus-image` converts that image with `skopeo` and `umoci` the way Incus converts a registry image, and packs both tarballs deterministically. Two builds are bit-identical (`nix build --rebuild`).
- `infra/targets/incus/import-image.sh` builds the image from the checked-out commit, imports it, and names it `agent-traces-app/<first 12 hex of the fingerprint>`. It writes that name to `image.auto.tfvars` on `gpu`. The `image` output carries the name, so it stays the contract value.

## Consequences

- No credential and no service is added. A rebuild is one script and one apply.
- The name changes only when the image's bytes change. The package builds from `pyproject.toml` and `src/` only, with an empty long description, so a commit that changes only the docs or the infrastructure does not replace the container (measured: the same output path before and after such a change).
- The image exists only on `gpu`. The Azure target needs a registry: the same flake output can be pushed there with `skopeo` from the stream script, `app-oci-image`.
- `image.auto.tfvars` is state on `gpu`, like the OpenTofu state. Without it, a plan would remove the application container.
- Old images stay in Incus until someone deletes them, which keeps a rollback one apply away.
- uv2nix and its two companion flake inputs are new inputs of this repository's flake.
- A wheel that needs a system library at run time must find it through Nix. The current lock has no such package. A source-only package would need a build override.
