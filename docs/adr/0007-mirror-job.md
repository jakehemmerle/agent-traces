# 0007. Mirror job state and writes

Date: 2026-12-03
Status: proposed

## Context

[0003](0003-raw-collection.md) says that a mirror job copies `raw/` from the archive to the bucket, never deletes, never overwrites, and writes one numbered inventory per run. [0006](0006-inventory-format.md) fixes the inventory format. Neither record says how the job knows what it already copied, how it applies the harness filter, or how it writes a large payload.

The job must not list the bucket and must not need Postgres. On 2026-12-01 the archive held about 50 GB in 3.6 million inodes on hard disks, so about a million captures. A daily run with nothing new should not read a million manifests. The first copy covers only the archive harnesses `claude` and `codex`.

The harness is in the manifest, not in the path. The path holds the device id, the source id, and the capture id. Wire contract v1 derives the source id from the harness, the root, and the relative path, so every capture of one source has the same harness, and the same source id means the same harness on every device.

obstore 0.12 writes a create-only put as one request, never as a multipart upload. A 1 GiB create-only put held the whole payload in memory: the peak resident size was 1,050 MiB, against 31 MiB for an overwriting multipart put of the same bytes (measured on 2026-12-03 against a local store). The underlying Rust crate has no conditional multipart completion yet; its issue 289 is open.

## Options considered

How the job knows what is already copied:

- **Ask the store for each capture.** A daily run makes one request per capture, about a million.
- **Read Postgres.** The `raw_files` table knows every listed capture, but the job must not need Postgres, and the table lags the bucket by one flow run.
- **Keep a local state file.** It is fast, but it is a second record that can disagree with the bucket, and a new container loses it.
- **Read the earlier inventories, plus a second series for skipped sources.** The bucket stays the only state. A run reads every inventory, which grows with the archive.

How the job writes a payload under create-only rules:

- **One create-only put of the whole payload.** Memory grows with the largest payload.
- **A multipart upload to the final key after a check that the key is absent.** Memory stays small, but two overlapping runs can both upload, and the later one overwrites.
- **A multipart upload to a temporary key, then a create-only copy.** The temporary object stays, because the job never deletes. Server-side copy support in the Incus bucket is unknown.

## Decision

The bucket is the job's only state.

- A run reads `inventory/<n>.jsonl` in sequence until the first missing number. Each line names a copied capture and the harness of its source.
- When a manifest's harness is outside the filter, the run records the source in `mirror/skipped/<n>.jsonl`, a second numbered, create-only series. Each line is `{"source_id":"<hex>","harness":"<name>"}`. Only the mirror job reads it.
- A run lists the archive's directories and reads a manifest only for a capture that no inventory names and whose source no record skips under the current filter. A wider filter therefore reaches the skipped sources again.
- Every write uses `If-None-Match: *` (`mode="create"`). A payload is read whole, checked against its manifest by length and SHA-256, and written only if it matches. If the key exists, the job reads the object back and lists the capture only if the bytes match.
- The payload goes first and the manifest second. The inventory names a capture only after both are in the bucket.
- If an inventory number or a skipped number is taken, the run drops the lines that the existing object already holds and tries the next number.
- The payloads held in memory share one byte budget, 256 MiB by default. A payload larger than the budget waits until no other payload is held.
- A run handles at most 100,000 new captures and then reports `complete: false`. The first copy is a sequence of runs.

## Consequences

- A crash at any point loses no capture. The next run finds the unlisted capture, finds its objects in the bucket, verifies them, and lists it.
- Overlapping runs are safe without a lock. The first create-only write of each key wins, and the second run finds the first run's inventory and writes only what it lacks.
- Peak memory is about the larger of the budget and the largest payload. A 1 GiB payload needs about 1 GiB. When the crate supports conditional multipart completion, and the Incus bucket honours it, large payloads should switch to that.
- A daily run reads every inventory and lists the `versions` directory of every source that the filter does not leave out. Both grow with the archive. A run with nothing new reads no manifest and no payload.
- Every capture of a source has the source's harness, so the walk skips a source whose harness the skipped series names and the filter leaves out. On 2026-12-03, with a host load near 40, a quiet run read its state in 4.4 s, listed the 185,676 source directories in 12.2 s, and listed the `versions` directories of the 63,180 wanted sources in 389 s and of the 122,496 left-out sources in 1,090 s. The skip removes the last part. The remaining walk is one directory read per wanted source, on hard disks; making it cheaper needs a record of what the walk saw, which this record rules out.
- A capture whose payload does not match its manifest is never copied. Every run tries it again and reports it as a failure.
- One single put carries the whole payload. The largest single put that the Incus bucket accepts is not measured.
- The bucket holds a second object series that discovery ignores.
