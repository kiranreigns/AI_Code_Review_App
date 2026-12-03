"""FastAPI application. Run with: uv run uvicorn api.main:app"""

import logging
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI

from api.routes import changesets
from db.models import Base, Changeset

logger = logging.getLogger(__name__)


def _default_llm_factory():
    from services.review_generator import get_default_client
    return get_default_client()


def create_app(session_factory=None, llm_factory=None) -> FastAPI:
    """
    Build the app.

    Args:
        session_factory: Callable returning a new SQLAlchemy session. Defaults to
            the project's SessionLocal.
        llm_factory: Callable returning an LLMClient. Defaults to the shared client,
            created on first use so the app can start without an API key.
    """
    if session_factory is None:
        from db.database import SessionLocal
        session_factory = SessionLocal

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        Base.metadata.create_all(bind=session_factory.kw["bind"])
        _fail_interrupted(session_factory)
        yield

    app = FastAPI(title="AI Code Review API", version="0.1.0", lifespan=lifespan)
    app.state.session_factory = session_factory
    app.state.llm_factory = llm_factory or _default_llm_factory
    app.include_router(changesets.router)

    @app.get("/", include_in_schema=False)
    def root():
        return {"name": app.title, "version": app.version, "docs": "/docs", "health": "/health"}

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    return app


def _fail_interrupted(session_factory) -> None:
    """Background tasks live in memory, so a restart orphans unfinished changesets."""
    session = session_factory()
    try:
        stuck = session.query(Changeset).filter(Changeset.status.in_(["pending", "running"])).all()
        for c in stuck:
            c.status, c.error = "failed", "interrupted by a server restart; resubmit"
            c.completed_at = datetime.now()
        if stuck:
            logger.warning("Marked %d interrupted changeset(s) as failed", len(stuck))
        session.commit()
    finally:
        session.close()


app = create_app()
