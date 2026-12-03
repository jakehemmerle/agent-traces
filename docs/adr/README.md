# Architecture decision records

Each record covers one decision in one or two pages. An accepted record is not edited. A new record replaces it, and the old record's status becomes `superseded by NNNN`.

Files are named `NNNN-kebab-title.md`. Numbers are never reused. Each record has a date, a status (`proposed`, `accepted`, or `superseded by NNNN`), and four sections: Context, Options considered, Decision, Consequences.

| Number | Decision | Status |
|---|---|---|
| [0001](0001-canonical-schema.md) | Canonical schema | accepted |
| [0002](0002-storage-portability-seam.md) | Storage portability seam | accepted |
| [0003](0003-raw-collection.md) | Raw collection | accepted |
| [0004](0004-orchestration-and-environments.md) | Orchestration and environments | accepted |
| [0005](0005-test-database.md) | Test database | proposed |
| [0006](0006-inventory-format.md) | Inventory format and discovery | proposed |
| [0007](0007-mirror-job.md) | Mirror job state and writes | proposed |
| [0008](0008-object-store-tls.md) | Object store TLS on the Incus target | proposed |
| [0009](0009-codex-sessions.md) | Codex sessions | proposed |
| [0010](0010-application-image.md) | Application image build and delivery | proposed |
| [0011](0011-application-container.md) | Application container: archive access, secrets, schedule, and UI | proposed |
| [0012](0012-copies-across-devices.md) | Copies of a session on several devices | proposed |
| [0013](0013-trace-memory.md) | Memory of the process stage, and traces too large for it | proposed |
| [0014](0014-claude-code-formats.md) | Claude Code formats in the archive | proposed |
