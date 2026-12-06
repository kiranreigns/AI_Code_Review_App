"""FastAPI application. Run with: uv run uvicorn api.main:app

The API only stores changesets and queues them. Reviews are done by worker
processes (``python main.py worker``). For local development, set
EMBEDDED_WORKER=true to run a worker inside the API process instead.
"""

import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from api.routes import changesets, scan
from core.worker import Worker
from db.migrate import require_current

logger = logging.getLogger(__name__)

DEFAULT_MAX_ACTIVE_PER_KEY = 10


def _default_llm_factory():
    from services.review_generator import get_default_client
    return get_default_client()


def _default_scan_function(path: str) -> int:
    from core.scanner import RepositoryScanner
    return len(RepositoryScanner().scan_repository(path))


def _normalize_root(raw) -> Path:
    """Resolve a scan root. It must be absolute, so a typo can't silently mean "here"."""
    path = Path(str(raw).strip()).expanduser()
    if not path.is_absolute():
        raise ValueError(f"scan root must be an absolute path, got {str(raw)!r}")
    return path.resolve()


def _scan_roots_from_env() -> list[Path]:
    """SCAN_ROOTS is a list of directories separated like PATH (':' on macOS and Linux)."""
    return [_normalize_root(p) for p in os.getenv("SCAN_ROOTS", "").split(os.pathsep) if p.strip()]


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def create_app(
    session_factory=None,
    llm_factory=None,
    embedded_worker=None,
    max_active_per_key=None,
    worker_poll_interval=1.0,
    verify_schema=False,
    scan_roots=None,
    scan_function=None,
) -> FastAPI:
    """
    Build the app.

    Args:
        session_factory: Callable returning a new SQLAlchemy session. Defaults to
            the project's SessionLocal.
        llm_factory: Callable returning an LLMClient, used by the embedded worker.
            Created on first use so the app can start without an API key.
        embedded_worker: Run a queue worker thread inside this process. Defaults to
            the EMBEDDED_WORKER environment variable. Production should run
            separate worker processes instead.
        max_active_per_key: Unfinished changesets one key may have at once.
            Defaults to $MAX_ACTIVE_PER_KEY, then 10.
        verify_schema: Refuse to start unless the database has been migrated to the
            latest revision (python main.py db upgrade). Tables are never created
            implicitly. The module-level ``app`` turns this on.
        scan_roots: Directories POST /scan may scan. Defaults to $SCAN_ROOTS. With none
            the endpoint is disabled.
        scan_function: Callable taking a directory and returning the number of files
            processed. Defaults to the repository scanner.
    """
    if session_factory is None:
        from db.database import SessionLocal
        session_factory = SessionLocal
    if embedded_worker is None:
        embedded_worker = _env_flag("EMBEDDED_WORKER")
    if max_active_per_key is None:
        max_active_per_key = int(os.getenv("MAX_ACTIVE_PER_KEY", DEFAULT_MAX_ACTIVE_PER_KEY))
    llm_factory = llm_factory or _default_llm_factory

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if verify_schema:
            require_current(session_factory.kw["bind"])
        worker = thread = None
        if embedded_worker:
            worker = Worker(session_factory, llm_factory, poll_interval=worker_poll_interval)
            thread = threading.Thread(target=worker.run_forever, name="embedded-worker", daemon=True)
            thread.start()
            logger.info("Embedded worker started")
        yield
        if worker is not None:
            worker.stop()
            thread.join(timeout=10)

    app = FastAPI(title="AI Code Review API", version="0.2.0", lifespan=lifespan)
    app.state.session_factory = session_factory
    app.state.max_active_per_key = max_active_per_key
    app.state.scan_roots = (
        _scan_roots_from_env() if scan_roots is None else [_normalize_root(r) for r in scan_roots]
    )
    app.state.scan_function = scan_function or _default_scan_function
    app.include_router(changesets.router)
    app.include_router(scan.router)

    @app.get("/", include_in_schema=False)
    def root():
        return {"name": app.title, "version": app.version, "docs": "/docs", "health": "/health"}

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    return app


app = create_app(verify_schema=True)
