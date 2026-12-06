"""Limits shared by the endpoints that create work."""

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from db.models import ApiKey, Changeset, WebhookEvent

ACTIVE = ("pending", "running")


def require_capacity(db: Session, request: Request, key: ApiKey) -> None:
    """429 if the key already has too many unfinished changesets."""
    limit = request.app.state.max_active_per_key
    active = (
        db.query(Changeset)
        .filter(Changeset.api_key_id == key.id, Changeset.status.in_(ACTIVE))
        .count()
    )
    if active >= limit:
        raise HTTPException(
            status_code=429,
            detail=f"Too many unfinished changesets ({active}). Wait for some to finish.",
            headers={"Retry-After": "30"},
        )


def require_installation_capacity(db: Session, request: Request, installation_id: int) -> None:
    """429 if a GitHub App installation already has too many unfinished reviews."""
    limit = request.app.state.max_active_per_key
    active = (
        db.query(Changeset)
        .join(WebhookEvent, WebhookEvent.changeset_id == Changeset.id)
        .filter(WebhookEvent.installation_id == installation_id, Changeset.status.in_(ACTIVE))
        .count()
    )
    if active >= limit:
        raise HTTPException(
            status_code=429,
            detail=f"Too many unfinished reviews for this installation ({active}). Wait for some to finish.",
            headers={"Retry-After": "30"},
        )
