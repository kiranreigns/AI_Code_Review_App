"""GitHub webhook: verify the delivery, record it, and queue a review of the pull request."""

import json
import logging
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.orm import Session

from api.auth import require_api_key
from api.db_errors import transaction
from api.deps import get_db
from api.limits import require_capacity
from api.schemas import WebhookEventOut
from core.job_queue import enqueue
from db.models import ApiKey, Changeset, WebhookEvent
from services.github_webhook import (
    REVIEWED_ACTIONS,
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
    if event != "pull_request":
        shown = event if _EVENT_NAME.match(event) else "unknown"
        return _ignored(f"'{shown}' events are not reviewed")

    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=400,
            detail="The payload is not JSON. Set the webhook's content type to application/json.",
        )
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="The payload is not a JSON object")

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

    owner = db.get(ApiKey, state.webhook_key_id) if state.webhook_key_id else None
    if owner is None or owner.revoked_at is not None:
        logger.error("WEBHOOK_API_KEY_ID is missing, unknown or revoked; can't accept webhook reviews")
        raise HTTPException(status_code=503, detail="The webhook's API key is not set up on this server")
    require_capacity(db, request, owner)

    title = one_line(pr.title, 200)
    with transaction(db):
        changeset = Changeset(
            title=f"{repo}#{pr.number}: {title}"[:200],
            commit_message=title or None,
            status="pending",
            api_key_id=owner.id,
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
            api_key_id=owner.id,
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
