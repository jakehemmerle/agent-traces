"""Discovery reads inventories in sequence and records every capture in raw_files."""

from pathlib import Path

import psycopg
import pytest

from agent_traces.discover import Discovered, discover
from agent_traces.inventory import InventoryError
from support import Archive

SESSION = "project-1/00000000-0000-4000-8000-000000000001.jsonl"


def _rows(db: psycopg.Connection) -> list[tuple]:
    rows = db.execute(
        """
        SELECT device_id, capture_id, harness, root_id, convert_from(relative_path, 'UTF8'),
            byte_length, captured_at, inventory_sequence, inventory_line
        FROM raw_files ORDER BY inventory_sequence, inventory_line
        """
    ).fetchall()
    db.rollback()
    return rows


def _inventories(db: psycopg.Connection) -> list[tuple[int, int]]:
    rows = db.execute("SELECT sequence, entry_count FROM inventories ORDER BY 1").fetchall()
    db.rollback()
    return rows


def test_every_capture_in_an_inventory_gets_a_raw_files_row(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path)
    entries = [
        archive.add("mbp", SESSION, b"{}\n"),
        archive.add("mbp", "sessions.db", b"SQLite format 3", harness="t3", root_id="t3-state"),
        archive.add("work", "history.jsonl", b"", root_id="claude-history"),
    ]
    archive.publish()

    assert discover(archive.store, db) == Discovered(inventories=1, captures=3)

    assert _rows(db) == [
        (
            e.device_id,
            e.capture_id,
            e.harness,
            e.root_id,
            e.relative_path.decode(),
            e.length,
            e.captured_at,
            1,
            line,
        )
        for line, e in enumerate(entries, 1)
    ]
    assert _inventories(db) == [(1, 3)]


def test_a_second_discovery_reads_nothing(db: psycopg.Connection, tmp_path: Path) -> None:
    archive = Archive(tmp_path)
    archive.add("mbp", SESSION, b"{}\n")
    archive.publish()
    discover(archive.store, db)
    before = _rows(db), _inventories(db)

    assert discover(archive.store, db) == Discovered(inventories=0, captures=0)
    assert (_rows(db), _inventories(db)) == before


def test_a_missing_sequence_stops_discovery_until_it_exists(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path)
    archive.add("mbp", SESSION, b"1\n")
    archive.publish(1)
    archive.add("mbp", SESSION, b"3\n")
    archive.publish(3)

    assert discover(archive.store, db) == Discovered(inventories=1, captures=1)
    assert _inventories(db) == [(1, 1)]

    archive.add("mbp", SESSION, b"2\n")
    archive.publish(2)

    assert discover(archive.store, db) == Discovered(inventories=2, captures=2)
    assert _inventories(db) == [(1, 1), (2, 1), (3, 1)]
    assert [(r[7], r[5]) for r in _rows(db)] == [(1, 2), (2, 2), (3, 2)]


def test_an_inventory_that_fails_midway_records_nothing_and_is_read_again(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path)
    archive.add("mbp", SESSION, b"1\n")
    archive.publish()
    archive.add("mbp", SESSION, b"2\n")
    archive.add("mbp", "fails.jsonl", b"2\n")
    archive.publish()
    db.execute(
        """
        CREATE FUNCTION fail_once() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF convert_from(NEW.relative_path, 'UTF8') = 'fails.jsonl' THEN
                RAISE EXCEPTION 'injected failure';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER fail_once BEFORE INSERT ON raw_files
            FOR EACH ROW EXECUTE FUNCTION fail_once();
        """
    )
    db.commit()

    with pytest.raises(psycopg.errors.RaiseException):
        discover(archive.store, db)

    assert _inventories(db) == [(1, 1)]
    assert len(_rows(db)) == 1

    db.execute("DROP TRIGGER fail_once ON raw_files")
    db.commit()

    assert discover(archive.store, db) == Discovered(inventories=1, captures=2)
    assert _inventories(db) == [(1, 1), (2, 2)]
    assert len(_rows(db)) == 3


def test_a_malformed_inventory_stops_discovery_with_an_error(
    db: psycopg.Connection, tmp_path: Path
) -> None:
    archive = Archive(tmp_path)
    (tmp_path / "inventory").mkdir()
    (tmp_path / "inventory" / "0000000001.jsonl").write_text('{"key": "raw/x"}\n')

    with pytest.raises(InventoryError, match=r"0000000001\.jsonl: line 1"):
        discover(archive.store, db)

    assert _inventories(db) == []
