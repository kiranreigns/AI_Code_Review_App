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

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from api.routes import auth, changesets, dashboard, installations, scan, webhooks
from core.github_pipeline import build_github_hooks_from_env
from core.worker import Worker
from core.accounts import DEFAULT_SESSION_HOURS
from core.chat import build_chat_handler
from core.chat_intake import valid_slug
from services.github_oauth import build_oauth_from_env
from services.github_webhook import MIN_SECRET_CHARS, parse_allowed_repos
from db.migrate import require_current

logger = logging.getLogger(__name__)

DEFAULT_MAX_ACTIVE_PER_KEY = 10
DEFAULT_MAX_REQUEST_BYTES = 2 * 1024 * 1024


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
    max_request_bytes=None,
    github_webhook_secret=None,
    webhook_key_id=None,
    github_allowed_repos=None,
    github_preparer=None,
    github_publisher=None,
    github_oauth=None,
    session_hours=None,
    github_app_slug=None,
    github_app=None,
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
        max_request_bytes: Requests declaring a larger body are refused with 413 before
            the body is read. Defaults to $MAX_REQUEST_BYTES, then 2 MiB.
        github_webhook_secret: Shared secret for POST /webhooks/github. Defaults to
            $GITHUB_WEBHOOK_SECRET. Without one the webhook refuses every delivery.
        webhook_key_id: Id of the API key that owns webhook-created changesets.
            Defaults to $WEBHOOK_API_KEY_ID.
        github_allowed_repos: Repositories ("owner/repo" or "owner/*") whose pull
            requests are reviewed. Defaults to $GITHUB_ALLOWED_REPOS. Empty means all.
        github_preparer: Downloads a webhook changeset's files for the embedded
            worker. Defaults to one built from the GitHub App settings or $GITHUB_TOKEN.
        github_publisher: Posts finished reviews to their pull requests for the
            embedded worker. Defaults to one built from the GitHub App settings.
        github_oauth: The "Sign in with GitHub" client. Defaults to one built from
            $GITHUB_CLIENT_ID, $GITHUB_CLIENT_SECRET and $GITHUB_OAUTH_REDIRECT_URI.
            Without one, signing in answers 503.
        session_hours: How long a dashboard session lasts. Defaults to
            $SESSION_TTL_HOURS, then 24.
        github_app_slug: The App's URL name, which people mention ("@name") to talk
            to the bot. Defaults to $GITHUB_APP_SLUG. Without it comments are ignored.
        github_app: Asked for the App's URL name when github_app_slug isn't set, to link
            to its install page. Defaults to one built from the GitHub App settings.
    """
    if session_factory is None:
        from db.database import SessionLocal
        session_factory = SessionLocal
    if embedded_worker is None:
        embedded_worker = _env_flag("EMBEDDED_WORKER")
    if max_active_per_key is None:
        max_active_per_key = int(os.getenv("MAX_ACTIVE_PER_KEY", DEFAULT_MAX_ACTIVE_PER_KEY))
    if max_request_bytes is None:
        max_request_bytes = int(os.getenv("MAX_REQUEST_BYTES", DEFAULT_MAX_REQUEST_BYTES))
    if github_webhook_secret is None:
        github_webhook_secret = os.getenv("GITHUB_WEBHOOK_SECRET", "")
    if github_webhook_secret and len(github_webhook_secret) < MIN_SECRET_CHARS:
        raise ValueError(f"GITHUB_WEBHOOK_SECRET must be at least {MIN_SECRET_CHARS} characters")
    if webhook_key_id is None and os.getenv("WEBHOOK_API_KEY_ID", "").strip():
        try:
            webhook_key_id = int(os.getenv("WEBHOOK_API_KEY_ID"))
        except ValueError:
            raise ValueError("WEBHOOK_API_KEY_ID must be the numeric id shown by 'api-key list'")
    if github_allowed_repos is None:
        github_allowed_repos = parse_allowed_repos(os.getenv("GITHUB_ALLOWED_REPOS", ""))
    else:
        github_allowed_repos = parse_allowed_repos(",".join(github_allowed_repos))
    if github_oauth is None:
        github_oauth = build_oauth_from_env()
    if session_hours is None:
        try:
            session_hours = float(os.getenv("SESSION_TTL_HOURS", DEFAULT_SESSION_HOURS))
        except ValueError:
            raise ValueError("SESSION_TTL_HOURS must be a number of hours")
    if not 0 < session_hours <= 24 * 30:
        raise ValueError("SESSION_TTL_HOURS must be between 0 and 720")
    if github_app_slug is None:
        github_app_slug = os.getenv("GITHUB_APP_SLUG", "")
    github_app_slug = github_app_slug.strip().lstrip("@").lower()
    if github_app_slug and not valid_slug(github_app_slug):
        raise ValueError("GITHUB_APP_SLUG must be the App's URL name, for example my-review-bot")
    llm_factory = llm_factory or _default_llm_factory

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if verify_schema:
            require_current(session_factory.kw["bind"])
        worker = thread = None
        if embedded_worker:
            preparer, publisher = github_preparer, github_publisher
            if preparer is None:
                preparer, default_publisher = build_github_hooks_from_env()
                publisher = publisher or default_publisher
            worker = Worker(
                session_factory, llm_factory, poll_interval=worker_poll_interval,
                prepare=preparer, publish=publisher,
                chat=build_chat_handler(getattr(preparer, "app", None), github_app_slug, app.state.max_active_per_key),
            )
            thread = threading.Thread(target=worker.run_forever, name="embedded-worker", daemon=True)
            thread.start()
            logger.info("Embedded worker started")
        yield
        if worker is not None:
            worker.stop()
            thread.join(timeout=10)

    app = FastAPI(title="CodeHorse API", version="0.2.0", lifespan=lifespan)
    app.state.session_factory = session_factory
    app.state.max_active_per_key = max_active_per_key
    app.state.scan_roots = (
        _scan_roots_from_env() if scan_roots is None else [_normalize_root(r) for r in scan_roots]
    )
    app.state.scan_function = scan_function or _default_scan_function
    app.state.github_webhook_secret = github_webhook_secret
    app.state.webhook_key_id = webhook_key_id
    app.state.github_allowed_repos = github_allowed_repos
    app.state.github_oauth = github_oauth
    app.state.session_hours = session_hours
    app.state.github_app_slug = github_app_slug
    app.state.github_app = github_app
    app.include_router(changesets.router)
    app.include_router(scan.router)
    app.include_router(webhooks.router)
    app.include_router(auth.router)
    app.include_router(dashboard.router)
    app.include_router(installations.router)

    @app.middleware("http")
    async def limit_request_size(request: Request, call_next):
        declared = request.headers.get("content-length")
        if declared is not None:
            try:
                too_big = int(declared) > max_request_bytes
            except ValueError:
                return JSONResponse({"detail": "Invalid Content-Length header"}, status_code=400)
            if too_big:
                return JSONResponse(
                    {"detail": f"Request body too large (the limit is {max_request_bytes} bytes)"},
                    status_code=413,
                )
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        # FastAPI's default answer includes the rejected input. For this API that can be
        # a 50 KB diff sent straight back, or text that can't even be encoded in a
        # response. Say where and why, never what was sent.
        errors = [{"type": e["type"], "loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)

    @app.exception_handler(OperationalError)
    async def database_unavailable(request: Request, exc: OperationalError):
        logger.error("Database unavailable: %s", exc)
        return JSONResponse(
            {"detail": "The database is temporarily unavailable. Try again shortly."},
            status_code=503,
            headers={"Retry-After": "5"},
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):
        # Details go to the log. The caller only learns that it was a database problem.
        logger.exception("Database error", exc_info=exc)
        return JSONResponse({"detail": "Database error"}, status_code=500)

    @app.get("/", include_in_schema=False)
    def root():
        return {"name": app.title, "version": app.version, "docs": "/docs", "health": "/health"}

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    return app


app = create_app(verify_schema=True)
