"""Settings from the environment and secrets from files (ADR 0004)."""

import json
from pathlib import Path

import obstore
import pytest
from obstore.store import LocalStore

from agent_traces import config
from agent_traces.config import ConfigError


def test_value_comes_from_the_environment_or_from_a_file(tmp_path: Path) -> None:
    secret = tmp_path / "database-url"
    secret.write_text("postgresql://u:p@h/db\n")

    assert config.value("DATABASE_URL", {"DATABASE_URL": "postgresql://x"}) == "postgresql://x"
    assert config.value("DATABASE_URL", {"DATABASE_URL_FILE": str(secret)}) == (
        "postgresql://u:p@h/db"
    )
    assert config.value("DATABASE_URL", {}) is None


def test_a_file_keeps_everything_but_one_trailing_newline(tmp_path: Path) -> None:
    pem = tmp_path / "ca.pem"
    pem.write_text("-----BEGIN-----\nabc\n-----END-----\n\n")

    assert config.value("OBJECT_STORE_CA", {"OBJECT_STORE_CA_FILE": str(pem)}) == (
        "-----BEGIN-----\nabc\n-----END-----\n"
    )


def test_both_sources_at_once_are_refused(tmp_path: Path) -> None:
    secret = tmp_path / "s"
    secret.write_text("a")

    with pytest.raises(ConfigError, match="not both"):
        config.value("DATABASE_URL", {"DATABASE_URL": "b", "DATABASE_URL_FILE": str(secret)})


def test_an_unreadable_file_names_the_setting_not_the_path(tmp_path: Path) -> None:
    missing = tmp_path / "secret-name"

    with pytest.raises(ConfigError) as caught:
        config.value("DATABASE_URL", {"DATABASE_URL_FILE": str(missing)})

    assert "DATABASE_URL_FILE" in str(caught.value)
    assert "secret-name" not in str(caught.value)


def test_required_names_both_ways_to_set_it() -> None:
    with pytest.raises(ConfigError, match="set DATABASE_URL or DATABASE_URL_FILE"):
        config.required("DATABASE_URL", {})


def test_a_bucket_key_is_the_root_output_object(tmp_path: Path) -> None:
    key = tmp_path / "etl"
    key.write_text(json.dumps({"access_key": "AK", "secret_key": "SK"}))

    found = config.bucket_key("ETL_BUCKET_KEY", {"ETL_BUCKET_KEY_FILE": str(key)})

    assert found == config.BucketKey("AK", "SK")
    assert "SK" not in repr(found)


@pytest.mark.parametrize("text", ["not json", "[]", '{"access_key": "AK"}'])
def test_a_malformed_bucket_key_is_refused_without_its_text(text: str) -> None:
    with pytest.raises(ConfigError) as caught:
        config.bucket_key("ETL_BUCKET_KEY", {"ETL_BUCKET_KEY": text})

    assert text not in str(caught.value)


def test_mirror_settings_default_to_the_first_copy(tmp_path: Path) -> None:
    found = config.mirror_settings({"ARCHIVE_DIR": str(tmp_path)})

    assert found.archive_dir == tmp_path
    assert found.harnesses == frozenset({"claude", "codex"})
    assert found.max_captures == 100_000


def test_mirror_settings_read_the_filter_and_the_limit(tmp_path: Path) -> None:
    found = config.mirror_settings(
        {"ARCHIVE_DIR": str(tmp_path), "MIRROR_HARNESSES": "*", "MIRROR_MAX_CAPTURES": "7"}
    )

    assert found.harnesses is None
    assert found.max_captures == 7


def test_a_local_store_opens_the_same_directory_for_both_keys(tmp_path: Path) -> None:
    found = config.settings({"OBJECT_STORE_URL": str(tmp_path)})

    writer = found.bucket("mirror")
    obstore.put(writer, "a", b"1")

    assert isinstance(writer, LocalStore)
    assert bytes(obstore.get(found.bucket("etl"), "a").bytes()) == b"1"
    with pytest.raises(ValueError, match="unknown bucket role"):
        found.bucket("admin")


def test_settings_repr_holds_no_key() -> None:
    found = config.settings(
        {
            "OBJECT_STORE_URL": "s3://raw",
            "MIRROR_BUCKET_KEY": json.dumps({"access_key": "AK1", "secret_key": "SK1"}),
        }
    )

    assert "SK1" not in repr(found)
    assert "AK1" not in repr(found)


def test_each_s3_role_gets_its_own_key_and_only_the_mirror_writes_create_only() -> None:
    found = config.settings(
        {
            "OBJECT_STORE_URL": "s3://raw",
            "OBJECT_STORE_ENDPOINT": "https://127.0.0.1:8555",
            "OBJECT_STORE_REGION": "us-east-1",
            "MIRROR_BUCKET_KEY": json.dumps({"access_key": "AK1", "secret_key": "SK1"}),
            "ETL_BUCKET_KEY": json.dumps({"access_key": "AK2", "secret_key": "SK2"}),
        }
    )

    writer = found.bucket("mirror").config
    reader = found.bucket("etl").config

    assert (writer["access_key_id"], writer["conditional_put"]) == ("AK1", "etag")
    assert reader["access_key_id"] == "AK2"
    assert "conditional_put" not in reader
    assert writer["endpoint"] == reader["endpoint"] == "https://127.0.0.1:8555"
