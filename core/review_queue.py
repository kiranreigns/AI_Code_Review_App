"""Recording a request to review a pull request, and queuing it.

Used by the webhook (a push) and by the chat ("@bot review"). Doesn't commit,
so the caller decides the transaction.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from core.job_queue import enqueue
from db.models import Changeset, WebhookEvent
from services.github_webhook import one_line


def create_review_event(
    db: Session,
    *,
    delivery_id: str,
    event: str,
    action: str,
    repo: str,
    pr_number: int,
    head_sha: str,
    title: str,
    sender: Optional[str],
    api_key_id: Optional[int],
    installation_id: Optional[int],
    repository_id: Optional[int],
) -> WebhookEvent:
    """An empty changeset (the worker downloads the files), the event that asked for it, and its job."""
    title = one_line(title, 200)
    changeset = Changeset(
        title=f"{repo}#{pr_number}: {title}"[:200],
        commit_message=title or None,
        status="pending",
        api_key_id=api_key_id,
        created_at=datetime.now(),
    )
    db.add(changeset)
    db.flush()
    record = WebhookEvent(
        delivery_id=delivery_id,
        event=event,
        action=action,
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        pr_title=title,
        sender=sender,
        status="received",
        changeset_id=changeset.id,
        api_key_id=api_key_id,
        installation_id=installation_id,
        repository_id=repository_id,
        received_at=datetime.now(),
    )
    db.add(record)
    db.flush()
    enqueue(db, changeset.id)
    return record


def review_of_commit(db: Session, repo: str, pr_number: int, head_sha: str) -> Optional[WebhookEvent]:
    """A review of this commit that has finished or is still going, if there is one."""
    return (
        db.query(WebhookEvent)
        .join(Changeset, Changeset.id == WebhookEvent.changeset_id)
        .filter(
            WebhookEvent.repo == repo,
            WebhookEvent.pr_number == pr_number,
            WebhookEvent.head_sha == head_sha,
            WebhookEvent.status != "failed",
            Changeset.status.notin_(("failed", "cancelled")),
        )
        .first()
    )
