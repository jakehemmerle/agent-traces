"""The smoke check's logic, without a deployed target.

The bucket checks run against in-memory stores. The database checks run
against the session's throwaway Postgres, with roles and databases set up the
way the Incus root sets them up.
"""

import json
import uuid
from collections.abc import Iterator
from urllib.parse import urlsplit, urlunsplit

import obstore
import psycopg
import pytest
from obstore.exceptions import GenericError, PermissionDeniedError
from obstore.store import LocalStore, MemoryStore, S3Store
from psycopg import sql

from agent_traces import smoke
from agent_traces.run import open_store

# A self-signed certificate made for these tests. Its key was discarded.
CA = """-----BEGIN CERTIFICATE-----
MIIBrTCCAVKgAwIBAgIUBz06sLlvs+IpPOesQyJZ+9M5hX0wCgYIKoZIzj0EAwIw
IjEgMB4GA1UEAwwXYWdlbnQtdHJhY2VzIHNtb2tlIHRlc3QwIBcNMjYxMjAzMTQ0
NDAzWhgPMjEyNjExMDkxNDQ0MDNaMCIxIDAeBgNVBAMMF2FnZW50LXRyYWNlcyBz
bW9rZSB0ZXN0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAECUE+6uyNZoNTV0eQ
WCyQzfX26NQkVHgul4bQnLtN//ixnp/mDogOXQbjB6+4o2kbrahqGD9uUlOn2fhC
v7r2T6NkMGIwHQYDVR0OBBYEFNdSNhKlHhJMpCEn4OYE6n/53oL0MB8GA1UdIwQY
MBaAFNdSNhKlHhJMpCEn4OYE6n/53oL0MA8GA1UdEwEB/wQFMAMBAf8wDwYDVR0R
BAgwBocEfwAAATAKBggqhkjOPQQDAgNJADBGAiEAwSpuatigf+zs+FJQobVJBJHg
lVFvu/Zs9hlWCnkFSuwCIQC8PVM2DRHtLxEyo6VT81vfEzSYdkhlriHazMEqzE5V
9w==
-----END CERTIFICATE-----
"""

SECRET = "s3cr3t-value-that-must-not-leak"


def _outputs(**overrides: object) -> dict[str, dict[str, object]]:
    values: dict[str, object] = {
        "object_store_url": "s3://raw",
        "object_store_endpoint": "https://10.0.0.1:8555",
        "object_store_region": "us-east-1",
        "object_store_ca": CA,
        "bucket_key_mirror": {"access_key": "mirror-access", "secret_key": SECRET},
        "bucket_key_etl": {"access_key": "etl-access", "secret_key": SECRET},
        "database_url": f"postgresql://traces_prod:{SECRET}@10.0.0.2:5432/traces_prod",
        "database_url_dev": f"postgresql://traces_dev:{SECRET}@10.0.0.2:5432/traces_dev",
        "database_url_prefect": f"postgresql://prefect:{SECRET}@10.0.0.2:5432/prefect",
        "database_url_admin": f"postgresql://postgres:{SECRET}@10.0.0.2:5432/postgres",
        "image": "",
        **overrides,
    }
    return {name: {"sensitive": False, "type": "string", "value": v} for name, v in values.items()}


# Contract


def test_read_contract_takes_the_outputs() -> None:
    contract = smoke.read_contract(_outputs())
    assert contract.object_store_url == "s3://raw"
    assert contract.object_store_endpoint == "https://10.0.0.1:8555"
    assert contract.object_store_ca == CA
    assert contract.mirror_key.access_key == "mirror-access"
    assert contract.database_urls["database_url_dev"].endswith("@10.0.0.2:5432/traces_dev")


def test_read_contract_replaces_the_addresses_and_keeps_the_credentials() -> None:
    contract = smoke.read_contract(
        _outputs(), endpoint="https://127.0.0.1:8555", database_address="127.0.0.1:15432"
    )
    assert contract.object_store_endpoint == "https://127.0.0.1:8555"
    for name, (role, dbname) in smoke.DATABASE_OUTPUTS.items():
        assert contract.database_urls[name] == (
            f"postgresql://{role}:{SECRET}@127.0.0.1:15432/{dbname}"
        )


def test_read_contract_defaults_region_and_ca() -> None:
    outputs = _outputs()
    del outputs["object_store_region"], outputs["object_store_ca"]
    contract = smoke.read_contract(outputs)
    assert contract.object_store_region == "us-east-1"
    assert contract.object_store_ca is None


def test_read_contract_names_missing_outputs() -> None:
    outputs = _outputs()
    del outputs["database_url_admin"], outputs["bucket_key_etl"]
    with pytest.raises(ValueError, match="bucket_key_etl, database_url_admin"):
        smoke.read_contract(outputs)


def test_contract_repr_holds_no_secret() -> None:
    assert SECRET not in repr(smoke.read_contract(_outputs()))


# open_store


def test_open_store_opens_a_local_directory(tmp_path) -> None:
    assert isinstance(open_store(str(tmp_path)), LocalStore)


def test_open_store_passes_the_s3_settings_and_ca() -> None:
    store = open_store(
        "s3://raw", root_certificate=CA, endpoint="https://127.0.0.1:8555", region="us-east-1"
    )
    assert isinstance(store, S3Store)
    assert store.config["endpoint"] == "https://127.0.0.1:8555"
    assert store.config["region"] == "us-east-1"
    assert "virtual_hosted_style_request" not in store.config  # path style
    assert bytes(store.client_options["root_certificate"]) == CA.encode()


def test_open_store_reads_the_ca_file_from_the_environment(tmp_path, monkeypatch) -> None:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text(CA)
    monkeypatch.setenv("OBJECT_STORE_CA_FILE", str(ca_file))
    store = open_store("s3://raw", endpoint="https://127.0.0.1:8555")
    assert bytes(store.client_options["root_certificate"]) == CA.encode()


def test_open_store_without_ca_uses_the_system_roots(monkeypatch) -> None:
    monkeypatch.delenv("OBJECT_STORE_CA_FILE", raising=False)
    store = open_store("s3://raw", endpoint="https://127.0.0.1:8555")
    assert not store.client_options


# Bucket checks


def test_round_trip_passes_when_the_reader_sees_the_object() -> None:
    store = MemoryStore()
    assert smoke.check_round_trip(store, store, "smoke/a", b"data").ok


def test_round_trip_fails_when_the_reader_does_not_see_the_object() -> None:
    result = smoke.check_round_trip(MemoryStore(), MemoryStore(), "smoke/a", b"data")
    assert not result.ok
    assert result.detail.startswith("FileNotFoundError")


def test_write_refused_fails_when_the_write_succeeds() -> None:
    store = MemoryStore()
    result = smoke.check_write_refused(store, store, "smoke/b")
    assert not result.ok
    assert result.detail == "the write succeeded"


# What S3 answers, and what an Incus bucket answers to a read-only key.
REFUSALS = [
    PermissionDeniedError("403 Forbidden"),
    GenericError(
        "Generic S3 error: Error performing PUT https://127.0.0.1:8555/raw/x in 9ms - "
        "Server returned non-2xx status code: 400 Bad Request: <Error><Code>InvalidRequest"
        "</Code><Message>Operation not permitted by credential role.</Message></Error>"
    ),
]


@pytest.mark.parametrize("refusal", REFUSALS, ids=["403", "incus-400"])
def test_write_refused_passes_on_a_refusal(monkeypatch, refusal: Exception) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise refusal

    store = MemoryStore()
    monkeypatch.setattr(obstore, "put", refuse)
    assert smoke.check_write_refused(store, store, "smoke/b").ok


def test_write_refused_fails_on_a_server_error(monkeypatch) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise GenericError("Server returned non-2xx status code: 503 Service Unavailable")

    store = MemoryStore()
    monkeypatch.setattr(obstore, "put", fail)
    result = smoke.check_write_refused(store, store, "smoke/b")
    assert not result.ok
    assert result.detail.startswith("GenericError")


def test_write_refused_fails_on_any_other_error(tmp_path) -> None:
    # A write into a read-only directory fails, but not with a refusal.
    tmp_path.chmod(0o555)
    try:
        result = smoke.check_write_refused(LocalStore(tmp_path), MemoryStore(), "x")
    finally:
        tmp_path.chmod(0o755)
    assert not result.ok
    assert result.detail.startswith("GenericError")


def test_create_only_write_to_an_existing_key_fails() -> None:
    store = MemoryStore()
    obstore.put(store, "smoke/c", b"original")
    assert smoke.check_create_only(store, "smoke/c", b"original").ok
    assert bytes(obstore.get(store, "smoke/c").bytes()) == b"original"


def test_check_bucket_leaves_nothing_behind() -> None:
    store = MemoryStore()
    results = smoke.check_bucket(store, store)
    # One store plays both keys, so the etl write is not refused.
    assert [r.ok for r in results] == [True, False, True, True]
    assert obstore.list(store).collect() == []


def test_cleanup_fails_when_a_delete_fails() -> None:
    store = MemoryStore()
    obstore.put(store, "smoke/d", b"x")

    def refuse(path: str) -> None:
        raise GenericError("status code: 400 Bad Request: Bucket lifecycle is managed")

    result = smoke.check_cleanup(store, ["smoke/d"], refuse)
    assert not result.ok
    assert result.detail.startswith("GenericError")


def test_cleanup_fails_when_an_object_remains() -> None:
    store = MemoryStore()
    obstore.put(store, "smoke/d", b"x")
    result = smoke.check_cleanup(store, ["smoke/d"], lambda path: None)
    assert result.detail == "1 objects remain under smoke/"


def test_delete_object_signs_a_single_delete_for_s3(monkeypatch) -> None:
    sent = []

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def urlopen(request, context, timeout):
        sent.append((request.get_method(), urlsplit(request.full_url).path))
        return _Response()

    monkeypatch.setattr(smoke.urllib.request, "urlopen", urlopen)
    store = open_store(
        "s3://raw",
        root_certificate=CA,
        endpoint="https://127.0.0.1:8555",
        region="us-east-1",
        access_key_id="a",
        secret_access_key="b",
    )
    smoke.delete_object(store, "smoke/e", root_certificate=CA)
    assert sent == [("DELETE", "/raw/smoke/e")]


# Database checks


def _url(server_url: str, user: str, dbname: str) -> str:
    parts = urlsplit(server_url)
    return urlunsplit(parts._replace(netloc=f"{user}@", path=f"/{dbname}"))


@pytest.fixture
def roles(postgres_url: str) -> Iterator[dict[str, str]]:
    """Create each role and its database as the Incus root does, and yield their URLs."""
    suffix = uuid.uuid4().hex[:8]
    names = {
        "database_url": "traces_prod",
        "database_url_dev": "traces_dev",
        "database_url_prefect": "prefect",
    }
    databases = {output: f"{name}_{suffix}" for output, name in names.items()}
    with psycopg.connect(postgres_url, autocommit=True) as conn:
        for output, name in names.items():
            database = sql.Identifier(databases[output])
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(name)))
            conn.execute(
                sql.SQL("CREATE DATABASE {} OWNER {}").format(database, sql.Identifier(name))
            )
            conn.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(database))
    try:
        urls = {output: _url(postgres_url, names[output], databases[output]) for output in names}
        urls["database_url_admin"] = postgres_url
        yield urls
    finally:
        with psycopg.connect(postgres_url, autocommit=True) as conn:
            for output, name in names.items():
                conn.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                        sql.Identifier(databases[output])
                    )
                )
                conn.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


def test_connects_reports_who_connected(roles: dict[str, str]) -> None:
    url = roles["database_url_dev"]
    dbname = urlsplit(url).path.lstrip("/")
    assert smoke.check_connects(url, "traces_dev", dbname).ok
    result = smoke.check_connects(url, "traces_prod", dbname)
    assert not result.ok
    assert result.detail == f"connected as traces_dev to {dbname}"


def test_dev_role_is_refused_on_the_prod_database(roles: dict[str, str]) -> None:
    prod = urlsplit(roles["database_url"]).path.lstrip("/")
    dev_on_prod = smoke._with_database(roles["database_url_dev"], prod)
    assert smoke.check_connect_refused(dev_on_prod, "traces_dev", prod).ok


def test_refusal_check_fails_when_the_role_can_connect(roles: dict[str, str]) -> None:
    result = smoke.check_connect_refused(roles["database_url_dev"], "traces_dev", "traces_dev")
    assert not result.ok
    assert result.detail == "the connection succeeded"


def test_main_reports_each_check_without_secrets(monkeypatch, capsys) -> None:
    results = [smoke.Result("a", True), smoke.Result("b", False, "GenericError: boom")]
    monkeypatch.setattr(smoke, "smoke", lambda contract: results)
    monkeypatch.setattr("sys.stdin", _Stdin(json.dumps(_outputs())))
    assert smoke.main([]) == 1
    printed = capsys.readouterr().out
    assert json.loads(printed)["checks"][1] == {
        "name": "b",
        "ok": False,
        "detail": "GenericError: boom",
    }
    assert SECRET not in printed


class _Stdin:
    def __init__(self, text: str) -> None:
        self._text = text

    def isatty(self) -> bool:
        return False

    def read(self, *args: object) -> str:
        return self._text
