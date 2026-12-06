from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session, selectinload

from api.auth import require_api_key
from api.deps import get_db
from api.schemas import ChangesetAccepted, ChangesetCreate, ChangesetOut, ChangesetSummary
from core.job_queue import enqueue
from db.models import ApiKey, Changeset, ChangesetFile

router = APIRouter(prefix="/changesets", tags=["changesets"])

ACTIVE = ("pending", "running")


@router.post("", status_code=202, response_model=ChangesetAccepted)
def submit_changeset(
    payload: ChangesetCreate,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """Store the changeset and queue its review. Poll the returned URL for results."""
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

    changeset = Changeset(
        commit_message=payload.commit_message,
        status="pending",
        api_key_id=key.id,
        created_at=datetime.now(),
        files=[ChangesetFile(path=f.path, diff_text=f.diff) for f in payload.files],
    )
    db.add(changeset)
    db.flush()
    # Same transaction as the changeset: it is queued if and only if it is stored.
    enqueue(db, changeset.id)
    db.commit()

    url = str(request.url_for("get_changeset", changeset_id=changeset.id))
    response.headers["Location"] = url
    return ChangesetAccepted(
        id=changeset.id, status=changeset.status, file_count=len(payload.files), status_url=url
    )


@router.get("/{changeset_id}", response_model=ChangesetOut)
def get_changeset(
    changeset_id: int,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    changeset = (
        db.query(Changeset)
        .options(selectinload(Changeset.files))
        .filter(Changeset.id == changeset_id, Changeset.api_key_id == key.id)
        .one_or_none()
    )
    if changeset is None:  # also for other keys' changesets, so ids can't be probed
        raise HTTPException(status_code=404, detail="Changeset not found")
    return changeset


@router.get("", response_model=list[ChangesetSummary])
def list_changesets(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_api_key),
):
    """The caller's changesets, newest first."""
    return (
        db.query(Changeset)
        .filter(Changeset.api_key_id == key.id)
        .order_by(Changeset.id.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
