import os

from db.models import Base
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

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
