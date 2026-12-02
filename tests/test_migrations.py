from dataclasses import fields

import psycopg

from agent_traces.rows import ROW_TYPES
from support import alembic

PROJECT_OBJECTS = """
    SELECT 'table ' || tablename FROM pg_tables
    WHERE schemaname = 'public' AND tablename <> 'alembic_version'
    UNION ALL
    SELECT 'type ' || typname FROM pg_type
    WHERE typnamespace = 'public'::regnamespace AND typtype = 'd'
    UNION ALL
    SELECT 'function ' || proname FROM pg_proc
    WHERE pronamespace = 'public'::regnamespace
"""


def project_objects(url: str) -> set[str]:
    with psycopg.connect(url) as conn:
        return {name for (name,) in conn.execute(PROJECT_OBJECTS)}


def test_upgrade_downgrade_upgrade(empty_database_url: str) -> None:
    alembic(empty_database_url, "upgrade", "head")
    created = project_objects(empty_database_url)
    assert created

    alembic(empty_database_url, "downgrade", "base")
    assert project_objects(empty_database_url) == set()

    alembic(empty_database_url, "upgrade", "head")
    assert project_objects(empty_database_url) == created
    current = alembic(empty_database_url, "current").stdout
    heads = alembic(empty_database_url, "heads").stdout
    assert current.split()[0] == heads.split()[0]


def test_row_types_match_their_tables(db: psycopg.Connection) -> None:
    for row_type in ROW_TYPES:
        columns = {
            name
            for (name,) in db.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                [row_type.table],
            )
        }
        assert columns == {field.name for field in fields(row_type)}, row_type.__name__
