import os

from dotenv import load_dotenv

from db.models import Base
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Load .env before reading DATABASE_URL. Otherwise the result depends on whether
# something else happened to import python-dotenv's loader first, and the CLI and
# the API could end up using different databases.
load_dotenv()

DATABASE_URL = os.getenv('DATABASE_URL',  'sqlite:///codebase.db')
engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def init_db():
    """Create any missing tables. Existing data is left untouched."""
    Base.metadata.create_all(bind=engine)

def reset_db():
    """Drop every table and recreate it. This deletes all stored data."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

def get_session():
    return SessionLocal()
