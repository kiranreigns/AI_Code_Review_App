"""GitHub webhook: verify the delivery, record it, and queue a review of the pull request."""

import json
import logging
import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from api.auth import require_api_key
from api.db_errors import transaction
from api.deps import get_db
from api.limits import require_capacity, require_installation_capacity
from api.schemas import WebhookEventOut
from core.github_installations import (
    remove_repositories,
    set_installation_status,
    upsert_installation,
    upsert_repository,
)
from core.job_queue import enqueue
from db.models import ApiKey, Changeset, WebhookEvent
from services.github_webhook import (
    INSTALLATION_EVENTS,
    REVIEWED_ACTIONS,
    InstallationPayload,
    PullRequestPayload,
    one_line,
    repo_allowed,
    valid_delivery_id,
    verify_signature,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

_EVENT_NAME = re.compile(r"^[a-z_]{1,50}$")


async def _raw_body(request: Request) -> bytes:
    """The exact bytes GitHub sent. The signature covers these, not the parsed JSON."""
    return await request.body()


def _ignored(reason: str) -> JSONResponse:
    return JSONResponse({"status": "ignored", "reason": reason}, status_code=200)


def _json_object(body: bytes) -> dict:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400,
            detail="The payload is not JSON. Set the webhook's content type to application/json.",
        )
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="The payload is not a JSON object")
    return data


def _usable_key(db: Session, key_id: Optional[int]) -> Optional[ApiKey]:
    key = db.get(ApiKey, key_id) if key_id else None
    return key if key is not None and key.revoked_at is None else None


def _handle_installation_event(db: Session, event: str, data: dict) -> JSONResponse:
    """Keep the record of who installed the GitHub App, and which repositories they shared, up to date."""
    try:
        payload = InstallationPayload.model_validate(data)
    except ValidationError:
        raise HTTPException(status_code=400, detail="The installation payload is missing required fields")
    action, inst = payload.action, payload.installation
    status_for = {"created": "active", "unsuspend": "active", "suspend": "suspended", "deleted": "deleted"}

    with transaction(db):
        if event == "installation":
            if action not in status_for:
                return _ignored("this installation action needs no change")
            row = upsert_installation(db, inst.id, inst.account.login, inst.account.type, status_for[action])
            db.flush()
            if action == "created":
                for repo in payload.repositories:
                    upsert_repository(db, row, repo.id, repo.full_name, repo.private)
            elif action == "deleted":
                set_installation_status(db, inst.id, "deleted")  # also marks its repositories removed
        else:
            if action not in ("added", "removed"):
                return _ignored("this installation action needs no change")
            row = upsert_installation(db, inst.id, inst.account.login, inst.account.type)
            db.flush()
            for repo in payload.repositories_added:
                upsert_repository(db, row, repo.id, repo.full_name, repo.private)
            remove_repositories(db, row, [repo.id for repo in payload.repositories_removed])
        status = row.status

    logger.info("GitHub App installation %s (%s): %s %s", inst.id, inst.account.login, event, action)
    return JSONResponse({"status": "ok", "installation": status}, status_code=200)


@router.post("/github", status_code=202)
def github_webhook(
    request: Request,
    body: bytes = Depends(_raw_body),
    db: Session = Depends(get_db),
):
    """
    Receive a GitHub delivery. Reviews pull requests when they are opened, updated,
    reopened or marked ready for review. Everything else is acknowledged and ignored.

    Authenticated by the X-Hub-Signature-256 header, not by an API key.
    """
    state = request.app.state
    secret = state.github_webhook_secret
    if not secret:
        raise HTTPException(status_code=503, detail="GitHub webhooks are not configured on this server")
    if not verify_signature(secret, body, request.headers.get("x-hub-signature-256")):
        # One answer for a missing, malformed or wrong signature.
        raise HTTPException(status_code=401, detail="Invalid signature")

    # From here on the delivery is known to come from GitHub.
    event = request.headers.get("x-github-event", "")
    if event == "ping":
        return JSONResponse({"status": "pong"}, status_code=200)
    if event != "pull_request" and event not in INSTALLATION_EVENTS:
        shown = event if _EVENT_NAME.match(event) else "unknown"
        return _ignored(f"'{shown}' events are not reviewed")

    data = _json_object(body)
    if event in INSTALLATION_EVENTS:
        return _handle_installation_event(db, event, data)

    action = data.get("action")
    if action not in REVIEWED_ACTIONS:
        shown = action if isinstance(action, str) and _EVENT_NAME.match(action) else "unknown"
        return _ignored(f"pull request action '{shown}' is not reviewed")

    delivery_id = request.headers.get("x-github-delivery")
    if not valid_delivery_id(delivery_id):
        raise HTTPException(status_code=400, detail="Missing or invalid X-GitHub-Delivery header")
    try:
        payload = PullRequestPayload.model_validate(data)
    except ValidationError:
        raise HTTPException(status_code=400, detail="The pull request payload is missing required fields")

    pr = payload.pull_request
    repo = payload.repository.full_name
    if pr.draft and action != "ready_for_review":
        return _ignored("draft pull requests are not reviewed")
    if not repo_allowed(repo, state.github_allowed_repos):
        return _ignored("this repository is not in GITHUB_ALLOWED_REPOS")

    existing = db.query(WebhookEvent).filter(WebhookEvent.delivery_id == delivery_id).one_or_none()
    if existing is not None:  # GitHub redelivered it
        return JSONResponse(
            {"status": "duplicate", "event_id": existing.id, "changeset_id": existing.changeset_id},
            status_code=200,
        )
    already = (
        db.query(WebhookEvent)
        .join(Changeset, Changeset.id == WebhookEvent.changeset_id)
        .filter(
            WebhookEvent.repo == repo,
            WebhookEvent.pr_number == pr.number,
            WebhookEvent.head_sha == pr.head.sha,
            WebhookEvent.status != "failed",
            Changeset.status.notin_(("failed", "cancelled")),
        )
        .first()
    )
    if already is not None:  # e.g. reopened without new commits
        return JSONResponse(
            {"status": "duplicate", "reason": "this commit is already reviewed or being reviewed",
             "event_id": already.id, "changeset_id": already.changeset_id},
            status_code=200,
        )

    # A delivery from a GitHub App names its installation. The review belongs to
    # it, and is downloaded with the installation's own token. A pull request
    # event is proof the installation is active, even if its "created" event was missed.
    installation_id = None
    linked_key_id = None
    repository_id = None
    if payload.installation is not None:
        with transaction(db):
            installation = upsert_installation(db, payload.installation.id, repo.split("/")[0])
            db.flush()
            if payload.repository.id is not None:
                repository = upsert_repository(
                    db, installation, payload.repository.id, repo, payload.repository.private
                )
                db.flush()
                repository_id, reviews_on = repository.id, repository.auto_review
            installation_id, linked_key_id = installation.id, installation.api_key_id
        if repository_id is not None and not reviews_on:
            return _ignored("automatic reviews are turned off for this repository")

    # Who can read the review through the API: the key linked to the installation,
    # else the server's default key. An installation's reviews run without either.
    owner = _usable_key(db, linked_key_id) or _usable_key(db, state.webhook_key_id)
    if owner is not None:
        require_capacity(db, request, owner)
    elif installation_id is not None:
        require_installation_capacity(db, request, installation_id)
    else:
        logger.error("WEBHOOK_API_KEY_ID is missing, unknown or revoked; can't accept webhook reviews")
        raise HTTPException(status_code=503, detail="The webhook's API key is not set up on this server")
    owner_id = owner.id if owner is not None else None

    title = one_line(pr.title, 200)
    with transaction(db):
        changeset = Changeset(
            title=f"{repo}#{pr.number}: {title}"[:200],
            commit_message=title or None,
            status="pending",
            api_key_id=owner_id,
            created_at=datetime.now(),
        )  # the files are downloaded by the worker
        db.add(changeset)
        db.flush()
        record = WebhookEvent(
            delivery_id=delivery_id,
            event=event,
            action=action,
            repo=repo,
            pr_number=pr.number,
            head_sha=pr.head.sha,
            pr_title=title,
            sender=payload.sender.login if payload.sender else None,
            status="received",
            changeset_id=changeset.id,
            api_key_id=owner_id,
            installation_id=installation_id,
            repository_id=repository_id,
            received_at=datetime.now(),
        )
        db.add(record)
        db.flush()
        event_id, changeset_id = record.id, changeset.id
        enqueue(db, changeset_id)

    logger.info("Queued review of %s#%s at %s (event %s)", repo, pr.number, pr.head.sha[:7], event_id)
    return {"status": "queued", "event_id": event_id, "changeset_id": changeset_id}


@router.get("/github/events", response_model=list[WebhookEventOut])
def list_webhook_events(
    limit: int = Query(10, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """Webhook deliveries that were recorded for the caller's key, newest first."""
    return (
        db.query(WebhookEvent)
        .filter(WebhookEvent.api_key_id == key.id)
        .order_by(WebhookEvent.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
