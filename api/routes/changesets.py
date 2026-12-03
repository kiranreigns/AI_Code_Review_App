from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session, selectinload

from api.deps import get_db
from api.schemas import ChangesetAccepted, ChangesetCreate, ChangesetOut, ChangesetSummary
from api.tasks import run_changeset_review
from db.models import Changeset, ChangesetFile

router = APIRouter(prefix="/changesets", tags=["changesets"])


@router.post("", status_code=202, response_model=ChangesetAccepted)
def submit_changeset(
    payload: ChangesetCreate,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Store the changeset and queue its review. Poll the returned URL for results."""
    changeset = Changeset(
        commit_message=payload.commit_message,
        status="pending",
        created_at=datetime.now(),
        files=[ChangesetFile(path=f.path, diff_text=f.diff) for f in payload.files],
    )
    db.add(changeset)
    db.commit()

    background.add_task(
        run_changeset_review,
        changeset.id,
        request.app.state.session_factory,
        request.app.state.llm_factory,
    )
    url = str(request.url_for("get_changeset", changeset_id=changeset.id))
    response.headers["Location"] = url
    return ChangesetAccepted(
        id=changeset.id, status=changeset.status, file_count=len(payload.files), status_url=url
    )


@router.get("/{changeset_id}", response_model=ChangesetOut)
def get_changeset(changeset_id: int, db: Session = Depends(get_db)):
    changeset = (
        db.query(Changeset)
        .options(selectinload(Changeset.files))
        .filter(Changeset.id == changeset_id)
        .one_or_none()
    )
    if changeset is None:
        raise HTTPException(status_code=404, detail="Changeset not found")
    return changeset


@router.get("", response_model=list[ChangesetSummary])
def list_changesets(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """Newest first."""
    return db.query(Changeset).order_by(Changeset.id.desc()).limit(limit).offset(offset).all()
