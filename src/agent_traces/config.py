"""Read the application's settings from the environment, and its secrets from files.

ADR 0004 says that secrets reach a container as files, never as environment
values. Every setting therefore follows one rule:

    A setting ``NAME`` comes from the environment value ``NAME``, or from the
    file that ``NAME_FILE`` names. Setting both is an error. A file's value is
    its content without one trailing newline.

The container sets the ``*_FILE`` names for the secrets and plain values for
everything else. A developer may set any of them directly. The settings are:

=========================  ======================================================
``DATABASE_URL``           The traces database. Secret.
``PREFECT_DATABASE_URL``   The Prefect server's database. Secret.
``MIRROR_BUCKET_KEY``      The bucket key of the mirror stage. Secret.
``ETL_BUCKET_KEY``         The read-only bucket key of every later stage. Secret.
``OBJECT_STORE_URL``       The bucket, such as ``s3://raw``, or a directory.
``OBJECT_STORE_ENDPOINT``  The S3 endpoint, such as ``https://127.0.0.1:8555``.
``OBJECT_STORE_REGION``    The region that requests are signed for.
``OBJECT_STORE_CA``        A PEM certificate to trust besides the system roots.
``ARCHIVE_DIR``            The raw archive that the mirror stage reads.
``MIRROR_HARNESSES``       Archive harnesses to copy, comma-separated; ``*`` is all.
``MIRROR_MAX_CAPTURES``    New captures per mirror run.
``FLOW_CRON``              When the daily flow runs, as a cron line.
``FLOW_TIMEZONE``          The time zone of ``FLOW_CRON``, such as ``America/Chicago``.
=========================  ======================================================

A bucket key is the JSON object that the Incus root outputs,
``{"access_key": "...", "secret_key": "..."}``. Nothing here prints a value.
"""

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from obstore.store import ObjectStore

from agent_traces import mirror, run

DEFAULT_CRON = "0 5 * * *"


class ConfigError(Exception):
    """A setting is missing or malformed. The message names the setting, never its value."""


def value(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Return setting ``name`` from ``environ`` or from the file that ``NAME_FILE`` names."""
    environ = os.environ if environ is None else environ
    direct = environ.get(name) or None
    path = environ.get(f"{name}_FILE") or None
    if direct is not None and path is not None:
        raise ConfigError(f"set {name} or {name}_FILE, not both")
    if path is None:
        return direct
    try:
        text = Path(path).read_text()
    except OSError as error:
        raise ConfigError(f"cannot read {name}_FILE: {type(error).__name__}") from None
    return text.removesuffix("\n")


def required(name: str, environ: Mapping[str, str] | None = None) -> str:
    found = value(name, environ)
    if not found:
        raise ConfigError(f"set {name} or {name}_FILE")
    return found


@dataclass(frozen=True, slots=True)
class BucketKey:
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)


def bucket_key(name: str, environ: Mapping[str, str] | None = None) -> BucketKey | None:
    """Return the bucket key in setting ``name``, or None if it is not set."""
    text = value(name, environ)
    if text is None:
        return None
    try:
        data = json.loads(text)
        return BucketKey(access_key=data["access_key"], secret_key=data["secret_key"])
    except (ValueError, TypeError, KeyError):
        raise ConfigError(f"{name} is not an object with access_key and secret_key") from None


def harnesses(text: str) -> frozenset[str] | None:
    """Parse ``MIRROR_HARNESSES``: a comma-separated list, or ``*`` for every harness."""
    if text.strip() == "*":
        return None
    names = frozenset(n.strip() for n in text.split(",") if n.strip())
    if not names:
        raise ConfigError("MIRROR_HARNESSES names no harness")
    return names


@dataclass(frozen=True, slots=True, kw_only=True)
class Settings:
    object_store_url: str
    object_store_endpoint: str | None = None
    object_store_region: str | None = None
    object_store_ca: str | None = None
    mirror_key: BucketKey | None = field(default=None, repr=False)
    etl_key: BucketKey | None = field(default=None, repr=False)

    def bucket(self, role: str) -> ObjectStore:
        """Open the object store with the key of ``role``, ``mirror`` or ``etl``.

        The mirror store sends ``If-None-Match: *`` for create-only writes, as
        ``mirror.open_store`` does. Without a key, obstore falls back to its own
        environment variables.
        """
        if role not in ("mirror", "etl"):
            raise ValueError(f"unknown bucket role {role!r}")
        if "://" not in self.object_store_url:
            return run.open_store(self.object_store_url)
        options: dict[str, str] = {}
        if self.object_store_endpoint:
            options["endpoint"] = self.object_store_endpoint
        if self.object_store_region:
            options["region"] = self.object_store_region
        key = self.mirror_key if role == "mirror" else self.etl_key
        if key is not None:
            options["access_key_id"] = key.access_key
            options["secret_access_key"] = key.secret_key
        if role == "mirror" and self.object_store_url.startswith("s3://"):
            options["conditional_put"] = "etag"
        return run.open_store(
            self.object_store_url, root_certificate=self.object_store_ca or "", **options
        )


def settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read the object store settings that every stage shares."""
    return Settings(
        object_store_url=required("OBJECT_STORE_URL", environ),
        object_store_endpoint=value("OBJECT_STORE_ENDPOINT", environ),
        object_store_region=value("OBJECT_STORE_REGION", environ),
        object_store_ca=value("OBJECT_STORE_CA", environ),
        mirror_key=bucket_key("MIRROR_BUCKET_KEY", environ),
        etl_key=bucket_key("ETL_BUCKET_KEY", environ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class MirrorSettings:
    archive_dir: Path
    harnesses: frozenset[str] | None
    max_captures: int


def mirror_settings(environ: Mapping[str, str] | None = None) -> MirrorSettings:
    text = value("MIRROR_MAX_CAPTURES", environ)
    try:
        max_captures = int(text) if text else mirror.MAX_CAPTURES
    except ValueError:
        raise ConfigError("MIRROR_MAX_CAPTURES is not a number") from None
    return MirrorSettings(
        archive_dir=Path(required("ARCHIVE_DIR", environ)),
        harnesses=harnesses(
            value("MIRROR_HARNESSES", environ) or ",".join(mirror.FIRST_COPY_HARNESSES)
        ),
        max_captures=max_captures,
    )
