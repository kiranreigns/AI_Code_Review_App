"""Alembic environment.

Works two ways:
  * the ``alembic`` command line (``uv run alembic revision --autogenerate -m ...``),
    which connects using DATABASE_URL, and
  * in-process calls from the app (db/migrate.py), which pass in a connection.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

from db.database import DATABASE_URL  # also loads .env
from db.models import Base

config = context.config
target_metadata = Base.metadata

# Only configure logging for the command line. Doing it when the app runs a
# migration would replace the app's own logging setup.
if config.config_file_name is not None and "connection" not in config.attributes:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _configure(**kwargs):
    context.configure(
        target_metadata=target_metadata,
        render_as_batch=True,  # SQLite can't alter tables in place
        compare_type=True,
        **kwargs,
    )


def run_migrations_offline() -> None:
    """Emit SQL instead of running it (alembic upgrade head --sql)."""
    url = config.get_main_option("sqlalchemy.url") or DATABASE_URL
    _configure(url=url, literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        _configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
        return

    url = config.get_main_option("sqlalchemy.url") or DATABASE_URL
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as conn:
        _configure(connection=conn)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
