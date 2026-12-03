# 0008. Object store TLS on the Incus target

Date: 2026-12-03
Status: proposed

## Context

The Incus storage bucket server is the S3 endpoint on `gpu` ([0003](0003-raw-collection.md)). The `ws` repository sets `core.storage_buckets_address` to `10.77.0.1:8555`, the address of `incusbr0`, and opens that port on the bridge only. The application reads the bucket through `obstore` 0.12.1, which verifies TLS with rustls.

The endpoint presents the Incus server certificate. Measured on 2026-12-03 with `openssl s_client`:

- It is self-signed, `CA:FALSE`, and valid until 2036-09-29.
- Its subject alternative names are `DNS:gpu`, `IP:127.0.0.1`, and `IP:::1`. Incus generated it on 2026-10-02, before the bridge address was in use, and does not add addresses later.

rustls accepts an address only if the certificate names it. Measured from `gpu` with the certificate passed as `root_certificate`:

| Endpoint | Root | Result |
|---|---|---|
| `https://10.77.0.1:8555` | the Incus certificate | `InvalidCertificate(NotValidForName)` |
| `https://127.0.0.1:8555`, forwarded to the bridge address | none | `InvalidCertificate(UnknownIssuer)` |
| `https://127.0.0.1:8555`, forwarded to the bridge address | the Incus certificate | verified, every smoke check passes |

Verification at the bridge address is therefore impossible with this certificate.

## Options considered

- **Skip verification** with `allow_invalid_certificates`. Any host on the bridge could then pose as the bucket and read the mirror key.
- **Regenerate the Incus server certificate with the bridge address.** Remote Incus clients pin the current certificate, and the agents in the virtual machines receive it in their configuration. A new one reconfigures the existing guests, which this project must not touch.
- **Move the listener to `127.0.0.1:8555`.** Host clients and SSH tunnels verify directly. Containers still need a forward. The bridge rule in `ws` becomes unnecessary. It needs another host change.
- **Keep the bridge listener, and let verifying clients reach it as `127.0.0.1` through a forward.** The client trusts the Incus certificate as its only extra root. On the host and on a Mac, the forward is a local port forward. In the `app` container, it is an Incus `proxy` device with `bind=instance` that listens on `127.0.0.1:8555` inside the container and connects to `10.77.0.1:8555` from the host.
- **Put a TLS proxy with its own certificate in front of the endpoint.** It adds a service and a certificate to renew.

## Decision

We will keep the bridge listener and reach it as `127.0.0.1` through a forward. Clients trust exactly the Incus server certificate, which the Incus root outputs as `object_store_ca`.

- `object_store_endpoint` stays the listen address, `https://10.77.0.1:8555`. A client sets its endpoint to the address of its forward, `https://127.0.0.1:8555`.
- `open_store` passes the certificate to `obstore` as `root_certificate`. The application finds it in the file that `OBJECT_STORE_CA_FILE` names.
- The `app` container gets the `proxy` device when it is defined in `app.tf`. That device is not tested yet.

## Consequences

- No client skips verification, and no guest changes.
- Every client needs a forward, including scripts on the host. The smoke test takes `--endpoint` for this.
- The Incus certificate acts as a pinned key. If Incus regenerates it, clients fail until they get the new `object_store_ca`, which the next apply reads from `/var/lib/incus/server.crt`.
- Clients on the bridge that connect directly cannot verify. Once the `app` container uses a proxy device, nothing needs the bridge rule, and moving the listener to `127.0.0.1` becomes a cheap follow-up in `ws`.
- On Azure, the endpoint has a public certificate, so `object_store_ca` is absent and the system roots apply.
