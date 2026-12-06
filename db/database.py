import os

from dotenv import load_dotenv

from db import migrate
from db.models import Base
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# Load .env before reading DATABASE_URL. Otherwise the result depends on whether
# something else happened to import python-dotenv's loader first, and the CLI and
# the API could end up using different databases.
load_dotenv()

DATABASE_URL = os.getenv('DATABASE_URL',  'sqlite:///codebase.db')
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def init_db(bind=None):
    """Bring the schema up to date by running migrations. Existing data is kept."""
    migrate.upgrade(bind or engine)

def reset_db(bind=None):
    """Drop every table and recreate it from the migrations. This deletes all stored data."""
    bind = bind or engine
    Base.metadata.drop_all(bind=bind)
    with bind.begin() as conn:
        # Forget the migration history too, or the migrations would think the
        # (now missing) tables still exist and skip creating them.
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
    migrate.upgrade(bind)

def get_session():
    return SessionLocal()
