"""Record each inventory that discovery reads, and where each capture came from.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-02

ADR 0006 describes the inventory objects. Discovery reads them in sequence,
and for each one it inserts one inventories row and one raw_files row per
inventory line, in one transaction. The next run asks for the sequence after
the highest one in inventories.

raw_files gains what discovery needs from the receiver's manifest: the root
id, which together with the harness names the source root, and the capture
time. It also gains the inventory position of the row, which breaks a tie
between two captures of one source with the same capture time.

Discovery now writes every raw_files row, and the loader writes none. The new
columns are NOT NULL with no default, so this upgrade fails on a database that
already holds raw files. No such database exists yet.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UPGRADE = [
    # One row per inventory object that discovery read. sha256 is the hash of
    # the object's bytes, and entry_count is its number of lines.
    """
    CREATE TABLE inventories (
        sequence integer PRIMARY KEY CHECK (sequence >= 1),
        sha256 sha256_hex NOT NULL,
        entry_count integer NOT NULL CHECK (entry_count >= 0),
        read_at timestamptz NOT NULL DEFAULT now()
    )
    """,
    """
    ALTER TABLE raw_files
        ADD COLUMN root_id text NOT NULL CHECK (root_id <> ''),
        ADD COLUMN captured_at timestamptz NOT NULL,
        ADD COLUMN inventory_sequence integer NOT NULL REFERENCES inventories,
        ADD COLUMN inventory_line integer NOT NULL CHECK (inventory_line >= 1),
        ADD UNIQUE (inventory_sequence, inventory_line)
    """,
    # Selection reads one source root at a time.
    "CREATE INDEX raw_files_root ON raw_files (harness, root_id)",
]

DOWNGRADE = [
    "DROP INDEX raw_files_root",
    """
    ALTER TABLE raw_files
        DROP COLUMN inventory_line,
        DROP COLUMN inventory_sequence,
        DROP COLUMN captured_at,
        DROP COLUMN root_id
    """,
    "DROP TABLE inventories",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
