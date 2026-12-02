"""Find new captures by reading the mirror job's inventories in sequence.

Discovery never lists the bucket. It asks for the inventory after the highest
one that the ``inventories`` table records, and stops at the first sequence
that the store does not have. A later run continues from there once the
missing inventory exists.

For each inventory it inserts one ``inventories`` row and one ``raw_files`` row
per line in one transaction. A crash therefore repeats no inventory and loses
none. ``raw_files`` receives every capture whatever its harness. Discovery
reads only inventory objects, never a payload or a manifest.
"""

from dataclasses import dataclass

import psycopg
from obstore.store import ObjectStore

from agent_traces import inventory


@dataclass(frozen=True, slots=True, kw_only=True)
class Discovered:
    inventories: int
    captures: int


def _next_sequence(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT coalesce(max(sequence), 0) + 1 FROM inventories").fetchone()
    assert row is not None
    return row[0]


def _record(conn: psycopg.Connection, read: inventory.Inventory) -> None:
    conn.execute(
        "INSERT INTO inventories (sequence, sha256, entry_count) VALUES (%s, %s, %s)",
        [read.sequence, read.sha256, len(read.entries)],
    )
    with conn.cursor() as cur:
        # The archive never stores one capture twice, so a capture that is
        # already recorded keeps its first inventory position.
        cur.executemany(
            """
            INSERT INTO raw_files
                (device_id, capture_id, source_id, harness, root_id, relative_path, sha256,
                 byte_length, captured_at, inventory_sequence, inventory_line)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (device_id, capture_id) DO NOTHING
            """,
            [
                (
                    e.device_id,
                    e.capture_id,
                    e.source_id,
                    e.harness,
                    e.root_id,
                    e.relative_path,
                    e.sha256,
                    e.length,
                    e.captured_at,
                    read.sequence,
                    line,
                )
                for line, e in enumerate(read.entries, 1)
            ],
        )


def discover(store: ObjectStore, conn: psycopg.Connection) -> Discovered:
    """Read every inventory after the last one read, and record its captures.

    ``conn`` must not be inside a transaction, because each inventory commits
    on its own.
    """
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise ValueError("discover needs a connection that is not inside a transaction")
    inventories = captures = 0
    while True:
        with conn.transaction():
            sequence = _next_sequence(conn)
        read = inventory.read(store, sequence)
        if read is None:
            return Discovered(inventories=inventories, captures=captures)
        # A concurrent run that records the same sequence first makes this
        # insert fail on the primary key, and the transaction rolls back.
        with conn.transaction():
            _record(conn, read)
        inventories += 1
        captures += len(read.entries)
