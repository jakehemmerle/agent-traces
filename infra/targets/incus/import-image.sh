#!/usr/bin/env bash
# Build the application image from the checked-out commit and import it into
# Incus on this host (ADR 0010). Then point the Incus root at it.
#
#   nix develop -c infra/targets/incus/import-image.sh
#
# Run it on the Incus host, from a clean checkout. It:
#
# 1. builds `.#app-incus-image` from the commit at HEAD, so the image matches
#    a commit;
# 2. imports the two tarballs with `incus image import`, unless Incus already
#    holds an image with the same fingerprint;
# 3. names the image `agent-traces-app/<first 12 hex of its fingerprint>`, so
#    the name changes only when the image does;
# 4. writes that name to `image.auto.tfvars` next to this script, which
#    `tofu plan` reads. The file stays on this host, like the state.
#
# It prints the image name. Plan and apply afterwards to use it.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
cd "$root"
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
  echo "The checkout has uncommitted changes. Build only from a commit." >&2
  exit 1
fi
rev=$(git rev-parse HEAD)

out=$(nix build --no-link --print-out-paths "git+file://$root?rev=$rev#app-incus-image")
fingerprint=$(cat "$out/metadata.tar.gz" "$out/rootfs.tar.gz" | sha256sum | cut -d' ' -f1)
alias="agent-traces-app/${fingerprint:0:12}"

if incus image info "$fingerprint" >/dev/null 2>&1; then
  echo "Incus already holds image $fingerprint." >&2
else
  incus image import "$out/metadata.tar.gz" "$out/rootfs.tar.gz" >&2
fi
if ! incus image info "$alias" >/dev/null 2>&1; then
  incus image alias create "$alias" "$fingerprint" --description "agent-traces ${rev:0:12}"
fi

printf 'image = "%s"\n' "$alias" > infra/targets/incus/image.auto.tfvars
echo "$alias"
