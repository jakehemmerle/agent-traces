"""Check a deployed target against the application contract (ADR 0002).

    tofu -chdir=infra/targets/incus output -json | python -m agent_traces.smoke

The command reads a target root's outputs, as ``tofu output -json`` prints them,
from stdin. Secrets therefore never appear in an argument, in the environment,
or in the output. It opens the bucket and the databases the way the
application does, through ``agent_traces.run.open_store`` and ``psycopg``, and
checks that:

- an object written with the mirror key reads back identical with the etl key;
- a write with the etl key is refused;
- a create-only write to an existing key fails;
- each database role connects to its own database;
- the dev role is refused on the prod database.

It prints one JSON object with each check's result and exits with 1 if any
check failed. Each detail names the error class and its first line, which
hold no key and no password. The objects it writes live under ``smoke/``. It
deletes them at the end and reports that as a check too.

``--endpoint`` replaces ``object_store_endpoint``, for a client that reaches
the bucket through a forward. ``--database-address HOST:PORT`` replaces the
host and port of every database URL, for an SSH tunnel.
"""

import argparse
import json
import os
import re
import ssl
import sys
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import obstore
import psycopg
from obstore.exceptions import AlreadyExistsError, GenericError, PermissionDeniedError
from obstore.store import ObjectStore, S3Store

from agent_traces.run import open_store

PREFIX = "smoke"

# Output name -> the role and database that its URL must connect as.
DATABASE_OUTPUTS = {
    "database_url": ("traces_prod", "traces_prod"),
    "database_url_dev": ("traces_dev", "traces_dev"),
    "database_url_prefect": ("prefect", "prefect"),
    "database_url_admin": ("postgres", "postgres"),
}


@dataclass(frozen=True, slots=True)
class BucketKey:
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Contract:
    object_store_url: str
    object_store_endpoint: str
    object_store_region: str
    # PEM certificate that clients trust for the endpoint. None means the system roots.
    object_store_ca: str | None
    mirror_key: BucketKey
    etl_key: BucketKey
    # Output name -> connection URL.
    database_urls: dict[str, str] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    ok: bool
    detail: str = ""


def _with_address(url: str, address: str) -> str:
    """Replace the host and port of ``url`` and keep its credentials."""
    parts = urlsplit(url)
    credentials, _, _ = parts.netloc.rpartition("@")
    netloc = f"{credentials}@{address}" if credentials else address
    return urlunsplit(parts._replace(netloc=netloc))


def _with_database(url: str, dbname: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{dbname}"))


def read_contract(
    outputs: Mapping[str, Any],
    *,
    endpoint: str | None = None,
    database_address: str | None = None,
) -> Contract:
    """Build the contract from ``tofu output -json``, with optional address overrides."""
    values = {name: output["value"] for name, output in outputs.items()}
    missing = sorted(
        {
            "object_store_url",
            "object_store_endpoint",
            "bucket_key_mirror",
            "bucket_key_etl",
            *DATABASE_OUTPUTS,
        }
        - values.keys()
    )
    if missing:
        raise ValueError(f"the outputs lack {', '.join(missing)}")
    urls = {name: values[name] for name in DATABASE_OUTPUTS}
    if database_address is not None:
        urls = {name: _with_address(url, database_address) for name, url in urls.items()}
    return Contract(
        object_store_url=values["object_store_url"],
        object_store_endpoint=endpoint or values["object_store_endpoint"],
        object_store_region=values.get("object_store_region", "us-east-1"),
        object_store_ca=values.get("object_store_ca") or None,
        mirror_key=BucketKey(**values["bucket_key_mirror"]),
        etl_key=BucketKey(**values["bucket_key_etl"]),
        database_urls=urls,
    )


def open_bucket(contract: Contract, key: BucketKey) -> ObjectStore:
    return open_store(
        contract.object_store_url,
        root_certificate=contract.object_store_ca,
        endpoint=contract.object_store_endpoint,
        region=contract.object_store_region,
        access_key_id=key.access_key,
        secret_access_key=key.secret_key,
    )


def _failure(error: BaseException) -> str:
    lines = str(error).strip().splitlines()
    return f"{type(error).__name__}: {lines[0] if lines else ''}"


def _check(name: str, body: Callable[[], str | None]) -> Result:
    """Run ``body``. It returns None on success or a reason for failure."""
    try:
        reason = body()
    except Exception as error:
        return Result(name, False, _failure(error))
    return Result(name, reason is None, reason or "")


def _absent(store: ObjectStore, path: str) -> bool:
    try:
        obstore.head(store, path)
    except FileNotFoundError:  # obstore raises it for a missing object
        return True
    return False


def check_round_trip(writer: ObjectStore, reader: ObjectStore, path: str, data: bytes) -> Result:
    def body() -> str | None:
        obstore.put(writer, path, data, mode="create")
        if bytes(obstore.get(reader, path).bytes()) != data:
            return "the object read back differs from the object written"
        return None

    return _check("object round trip, mirror key to etl key", body)


def _is_refusal(error: Exception) -> bool:
    """Whether the server refused the request, as opposed to failing to answer it.

    S3 answers a write without permission with 403, which obstore raises as
    PermissionDeniedError. An Incus bucket answers a write with a read-only
    key with 400 InvalidRequest instead, which obstore raises as GenericError.
    """
    if isinstance(error, PermissionDeniedError):
        return True
    return isinstance(error, GenericError) and bool(_CLIENT_ERROR.search(str(error)))


_CLIENT_ERROR = re.compile(r"status code: 4\d\d\b")


def check_write_refused(store: ObjectStore, verifier: ObjectStore, path: str) -> Result:
    """Expect ``store`` to refuse a write, and ``verifier`` to find no object afterwards."""

    def body() -> str | None:
        try:
            obstore.put(store, path, b"must not be stored")
        except Exception as error:
            if not _is_refusal(error):
                raise
            return None if _absent(verifier, path) else "refused, yet the object exists"
        return "the write succeeded"

    return _check("write with etl key refused", body)


def check_create_only(store: ObjectStore, path: str, original: bytes) -> Result:
    """Expect a create-only write to the existing ``path`` to fail and change nothing."""

    def body() -> str | None:
        try:
            obstore.put(store, path, b"replacement", mode="create")
        except AlreadyExistsError:
            if bytes(obstore.get(store, path).bytes()) != original:
                return "refused, yet the object changed"
            return None
        return "the create-only write replaced the object"

    return _check("create-only write to an existing key fails", body)


def delete_object(store: ObjectStore, path: str, *, root_certificate: str | None = None) -> None:
    """Delete one object.

    For S3, obstore deletes through the bulk DeleteObjects call, ``POST
    ?delete``. An Incus bucket refuses that call with 400 ("Bucket lifecycle
    is managed by the Incus API"), so an S3 store sends a presigned ``DELETE``
    of the single object instead. The presigned URL carries a signature, so
    nothing here prints it.
    """
    if not isinstance(store, S3Store):
        obstore.delete(store, path)
        return
    url = obstore.sign(store, "DELETE", path, timedelta(minutes=1))
    context = ssl.create_default_context(cadata=root_certificate or None)
    request = urllib.request.Request(url, method="DELETE")
    with urllib.request.urlopen(request, context=context, timeout=60):
        pass


def check_cleanup(store: ObjectStore, paths: list[str], delete: Callable[[str], None]) -> Result:
    def body() -> str | None:
        for path in paths:
            delete(path)
        left = [path for path in paths if not _absent(store, path)]
        return f"{len(left)} objects remain under {PREFIX}/" if left else None

    return _check(f"objects under {PREFIX}/ deleted", body)


def check_bucket(
    writer: ObjectStore,
    reader: ObjectStore,
    delete: Callable[[str], None] | None = None,
) -> list[Result]:
    """Run the bucket checks, then delete their objects with ``delete``, by default obstore's."""
    path = f"{PREFIX}/{uuid.uuid4().hex}"
    refused = f"{path}-etl"
    data = os.urandom(4096)
    results = [
        check_round_trip(writer, reader, path, data),
        check_write_refused(reader, writer, refused),
        check_create_only(writer, path, data),
    ]
    results.append(
        check_cleanup(writer, [path, refused], delete or (lambda p: obstore.delete(writer, p)))
    )
    return results


@contextmanager
def _connect(url: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(url, connect_timeout=15, autocommit=True) as conn:
        yield conn


def check_connects(url: str, role: str, dbname: str) -> Result:
    def body() -> str | None:
        with _connect(url) as conn:
            row = conn.execute("SELECT current_user, current_database()").fetchone()
        if row != (role, dbname):
            return f"connected as {row[0]} to {row[1]}" if row else "no row"
        return None

    return _check(f"{role} connects to {dbname}", body)


def check_connect_refused(url: str, role: str, dbname: str) -> Result:
    def body() -> str | None:
        try:
            with _connect(url):
                pass
        except psycopg.OperationalError as error:
            if "permission denied for database" in str(error):
                return None
            raise
        return "the connection succeeded"

    return _check(f"{role} refused on {dbname}", body)


def check_databases(urls: Mapping[str, str]) -> list[Result]:
    results = [
        check_connects(urls[name], role, dbname)
        for name, (role, dbname) in DATABASE_OUTPUTS.items()
    ]
    _, prod_db = DATABASE_OUTPUTS["database_url"]
    dev_role, _ = DATABASE_OUTPUTS["database_url_dev"]
    dev_on_prod = _with_database(urls["database_url_dev"], prod_db)
    results.append(check_connect_refused(dev_on_prod, dev_role, prod_db))
    return results


def smoke(contract: Contract) -> list[Result]:
    writer = open_bucket(contract, contract.mirror_key)
    reader = open_bucket(contract, contract.etl_key)

    def delete(path: str) -> None:
        delete_object(writer, path, root_certificate=contract.object_store_ca)

    return check_bucket(writer, reader, delete) + check_databases(contract.database_urls)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--endpoint", help="replaces object_store_endpoint")
    parser.add_argument("--database-address", metavar="HOST:PORT")
    args = parser.parse_args(argv)
    if sys.stdin.isatty():
        parser.error("pipe `tofu output -json` into stdin")
    contract = read_contract(
        json.load(sys.stdin), endpoint=args.endpoint, database_address=args.database_address
    )
    results = smoke(contract)
    ok = all(result.ok for result in results)
    print(json.dumps({"ok": ok, "checks": [asdict(result) for result in results]}, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
