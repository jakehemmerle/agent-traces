"""Run migrations against the database that DATABASE_URL names."""

import os

from alembic import context
from sqlalchemy import create_engine, pool
from sqlalchemy.engine import URL, make_url


def database_url() -> URL:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("Set DATABASE_URL to the Postgres database to migrate.")
    return make_url(url).set(drivername="postgresql+psycopg")


def run_offline() -> None:
    context.configure(url=database_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    engine = create_engine(database_url(), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            context.configure(connection=connection, transaction_per_migration=True)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()
