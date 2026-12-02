# 0003. Raw collection

Date: 2026-12-01
Status: accepted

## Context

A raw-trace archive already runs on the fleet. The `ws` repository holds its Go client and receiver and documents its contract in `docs/agent-traces.md`.

- Each device syncs once a day at 04:00 local time. A missed run happens at the next wake, boot, or login.
- The client uploads whole file versions over HTTPS. Each version is immutable and keyed by content hash.
- Each device has one revocable bearer key. Devices hold no storage credentials.
- The receiver commits each version with `fsync` and an atomic directory rename on one filesystem.
- The archive excludes redaction, ETL, and a normalized database by design.

The archive is the ZFS dataset `storage/private/agent-traces` on `gpu`, under an encrypted root whose key is entered by hand after boot. On 2026-12-01 the dataset held 47.6 GB in 3.62 million inodes (`zfs list` and `df -i`). The archive contains whole databases that embed login tables, and it contains data from work devices.

The application must read raw data through an object-store URL on every target ([0002](0002-storage-portability-seam.md)). The operator wants the S3 code path exercised on `gpu` from the start, not deferred to the Azure deployment.

`gpu` ran Incus 7.0.2 until 2026-12-01 and now runs Incus 7.7. A read of the 7.0.2 source found that a paged listing of a native storage bucket skips one key per page, and that each request mounts and unmounts the bucket's dataset.

A smoke test on Incus 7.7 measured a throwaway bucket on a ZFS pool on 2026-12-01. Each number is one run, taken while a ZFS scrub was active:

- A paged listing of 2,500 keys returned all 2,500 keys.
- A conditional write to an existing key returned 412.
- A 1 GiB multipart upload took 92 s and matched by SHA-256. The memory of `incusd` stayed at 206 MB.
- A request to a bucket with no other request in flight took 25 to 29 s on the ZFS pool. The same request to a bucket on the NVMe `dir` pool took 8 to 10 ms.
- A request while another request was in flight took 8 to 10 ms. Under that condition, 2,500 objects of 1 KiB uploaded in 6.4 s with 32 parallel transfers.

The 25 s come from the scrub, not from the bucket. On each such request Incus runs `zfs set` on the bucket's dataset and mounts it. That write waits for the pool to commit. During the scrub each commit took about 8 s. The request time on an idle pool is not measured yet.

A pool on an encrypted dataset whose key is not loaded still reports as ready. The smoke test did not cover that case.

## Options considered

- **Build a new collector that writes to a bucket.** This option repeats work that already runs. It also needs a write-only credential on every device.
- **Keep the archive on ZFS and mount it read-only into the application.** No data moves. The S3 code path stays untested on `gpu`.
- **Move the archive into a bucket and make the receiver write objects.** The receiver's commit protocol needs a rewrite, because S3 has no rename and no append. The bucket would hold the only copy.
- **Copy the archive into a bucket and keep the ZFS original.** The receiver does not change. A mirror job copies each new capture. The data is stored twice.

## Decision

We will copy the archive into an S3 bucket on `gpu` and keep the ZFS dataset as the original.

- The receiver keeps writing to `storage/private/agent-traces`. That dataset stays the system of record.
- The bucket lives on a new Incus storage pool that uses the `zfs` driver. The pool's dataset sits under the encrypted root `storage/private`.
- A mirror job in this repository copies `raw/` from the dataset to the bucket. The mirror job is the first stage of the daily flow. Object keys equal the archive's relative paths, so `raw/<device-id>/<source-id>/versions/<capture-id>/payload` keeps its name. The job never deletes and never overwrites.
- The `app` container mounts the dataset read-only for the mirror job. Every later stage reads only the bucket.
- After each run, the mirror job writes one numbered inventory object that names every key the run added, with its size and SHA-256.
- The later stages read inventory objects in sequence to find new captures. They never list the bucket.
- The parse stages take the newest capture of each `source_id`. The scrub stage runs before them. The bucket stays unscrubbed.

The S3 server is the Incus native storage bucket.

The first copy covers the Claude Code and Codex sources. The rest of the archive follows after that copy is verified by SHA-256.

## Consequences

- The S3 code path runs on `gpu` from the first parsed trace.
- A fault in the bucket cannot lose raw data, because the ZFS original remains.
- Raw data uses about twice the space. Incus native buckets also write one metadata file per object.
- The inventory removes the need to list, so the cost of a listing over millions of keys does not matter. The inventory also works unchanged on Azure Blob.
- While the monthly scrub runs, the first request of a batch can take tens of seconds, and creating a pool, a bucket, or a volume takes minutes. Overlapping requests share one mount and stay fast. If the cost becomes a problem, another S3 server can replace the native bucket without a change to application code, because the application sees only a URL and a key.
- A capture reaches the application one mirror run after the receiver commits it.
- The mirror job lives in this repository, so the `app` container can read the unscrubbed dataset. The read-only mount is the guard against changes to the original.
- On Azure no shared filesystem exists. The receiver must write to Blob itself there, or a mirror must run beside the receiver.
- Host changes on `gpu` belong in `ws`: the address of the bucket endpoint, the firewall rule for it, and a unit that starts the containers only after the key is loaded.
- The bucket holds sensitive raw data. The application must select sources by harness and path, and it must skip the databases that embed login tables.
- When scrubbing moves into the client, the wire contract changes. That change needs its own record.
