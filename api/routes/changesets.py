from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import update
from sqlalchemy.orm import Session, selectinload

from api.auth import require_api_key
from api.db_errors import transaction
from api.deps import get_db
from api.schemas import (
    ChangesetAccepted,
    ChangesetCreate,
    ChangesetOut,
    ChangesetStatus,
    ChangesetSummary,
)
from core.job_queue import enqueue, utcnow
from db.models import ApiKey, Changeset, ChangesetFile, Job

router = APIRouter(prefix="/changesets", tags=["changesets"])

ACTIVE = ("pending", "running")
RETRYABLE = ("failed", "partial")


def _owned(db: Session, changeset_id: int, key: ApiKey) -> Changeset:
    """The caller's changeset, or 404. Other keys' changesets look like they don't exist."""
    changeset = (
        db.query(Changeset)
        .options(selectinload(Changeset.files))
        .filter(Changeset.id == changeset_id, Changeset.api_key_id == key.id)
        .populate_existing()
        .one_or_none()
    )
    if changeset is None:
        raise HTTPException(status_code=404, detail="Changeset not found")
    return changeset


def _require_capacity(db: Session, request: Request, key: ApiKey) -> None:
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


def _accepted(request: Request, changeset_id: int, status: str, file_count: int) -> ChangesetAccepted:
    url = str(request.url_for("get_changeset", changeset_id=changeset_id))
    return ChangesetAccepted(id=changeset_id, status=status, file_count=file_count, status_url=url)


@router.post("", status_code=202, response_model=ChangesetAccepted)
def submit_changeset(
    payload: ChangesetCreate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """Store the changeset and queue its review. Poll the returned URL for results."""
    _require_capacity(db, request, key)

    with transaction(db):
        changeset = Changeset(
            title=payload.title,
            author=payload.author,
            commit_message=payload.commit_message,
            status="pending",
            api_key_id=key.id,
            created_at=datetime.now(),
            files=[ChangesetFile(path=f.path, diff_text=f.diff) for f in payload.files],
        )
        db.add(changeset)
        db.flush()
        changeset_id = changeset.id
        # Same transaction as the changeset: it is queued if and only if it is stored.
        enqueue(db, changeset_id)

    accepted = _accepted(request, changeset_id, "pending", len(payload.files))
    response.headers["Location"] = accepted.status_url
    return accepted


@router.get("/{changeset_id}", response_model=ChangesetOut)
def get_changeset(
    changeset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    return _owned(db, changeset_id, key)


@router.get("", response_model=list[ChangesetSummary])
def list_changesets(
    response: Response,
    status: Optional[ChangesetStatus] = Query(None, description="Only changesets in this status"),
    limit: int = Query(10, ge=1, le=100, description="How many changesets to return"),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """The caller's changesets, newest first. X-Total-Count gives the number matching the filter."""
    query = db.query(Changeset).filter(Changeset.api_key_id == key.id)
    if status is not None:
        query = query.filter(Changeset.status == status)
    response.headers["X-Total-Count"] = str(query.count())
    # Newest first. The id breaks ties between changesets created in the same instant.
    return (
        query.order_by(Changeset.created_at.desc().nulls_last(), Changeset.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )


@router.post("/{changeset_id}/cancel", response_model=ChangesetOut)
def cancel_changeset(
    changeset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """
    Stop a changeset that hasn't finished.

    Files not yet reviewed are marked skipped. A file the worker is reviewing
    right now still finishes, and its review is kept. Cancelling an already
    cancelled changeset does nothing. A finished one can't be cancelled (409).
    """
    _owned(db, changeset_id, key)

    # Compare-and-set, so a changeset that finishes at this moment isn't overwritten.
    with transaction(db):
        cancelled = db.execute(
            update(Changeset)
            .where(Changeset.id == changeset_id, Changeset.status.in_(ACTIVE))
            .values(status="cancelled", error=None, completed_at=datetime.now())
        ).rowcount
        if cancelled:
            db.execute(
                update(ChangesetFile)
                .where(ChangesetFile.changeset_id == changeset_id, ChangesetFile.status == "pending")
                .values(status="skipped", error="cancelled")
            )
            # A job nobody has started needn't wait in the queue.
            db.execute(
                update(Job)
                .where(Job.changeset_id == changeset_id, Job.status == "queued")
                .values(status="done", finished_at=utcnow())
            )

    changeset = _owned(db, changeset_id, key)
    if cancelled or changeset.status == "cancelled":
        return changeset
    raise HTTPException(status_code=409, detail=f"Changeset already {changeset.status}")


@router.post("/{changeset_id}/retry", status_code=202, response_model=ChangesetAccepted)
def retry_changeset(
    changeset_id: int,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """
    Review the files that failed again. Only for failed or partial changesets.

    Files that were reviewed successfully are kept and not sent to the model again.
    """
    changeset = _owned(db, changeset_id, key)
    if changeset.status not in RETRYABLE:
        raise HTTPException(
            status_code=409,
            detail=f"Only failed or partial changesets can be retried (this one is {changeset.status})",
        )
    job = db.query(Job).filter(Job.changeset_id == changeset.id).one_or_none()
    if job is not None and job.status not in ("done", "failed"):
        raise HTTPException(status_code=409, detail="A worker still holds this changeset")
    _require_capacity(db, request, key)

    file_count = len(changeset.files)
    with transaction(db):
        reset = db.execute(
            update(Changeset)
            .where(Changeset.id == changeset.id, Changeset.status.in_(RETRYABLE))
            .values(status="pending", error=None, completed_at=None)
        ).rowcount
        if not reset:  # someone else retried or deleted it a moment ago
            raise HTTPException(status_code=409, detail="Changeset changed; try again")
        db.execute(
            update(ChangesetFile)
            .where(ChangesetFile.changeset_id == changeset.id, ChangesetFile.status == "failed")
            .values(status="pending", error=None, review_text=None)
        )
        if job is None:
            enqueue(db, changeset.id)
        else:
            db.execute(
                update(Job)
                .where(Job.id == job.id)
                .values(
                    status="queued", attempts=0, locked_by=None, lease_expires_at=None,
                    run_after=None, last_error=None, finished_at=None,
                )
            )

    accepted = _accepted(request, changeset_id, "pending", file_count)
    response.headers["Location"] = accepted.status_url
    return accepted


@router.delete("/{changeset_id}", status_code=204)
def delete_changeset(
    changeset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """Delete a finished changeset with its files and reviews. Cancel unfinished ones first."""
    changeset = _owned(db, changeset_id, key)
    if changeset.status in ACTIVE:
        raise HTTPException(status_code=409, detail="Changeset is still in progress; cancel it first")
    job = db.query(Job).filter(Job.changeset_id == changeset.id).one_or_none()
    if job is not None and job.status == "running":
        raise HTTPException(status_code=409, detail="A worker is still stopping; try again shortly")

    with transaction(db):
        if job is not None:
            db.delete(job)
            db.flush()  # the job row references the changeset, so it goes first
        db.delete(changeset)  # its files go with it
    return Response(status_code=204)
