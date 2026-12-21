"""What the dashboard shows: the signed-in user's accounts, repositories and reviews.

Every query starts from ``visible_repositories``. Something the user can't see
answers 404, the same as something that doesn't exist, so ids can't be probed.
"""

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session

from api.auth import require_user
from api.db_errors import transaction
from api.deps import get_db
from api.schemas import (
    AccountOut,
    RepositoryOut,
    RepositoryUpdate,
    RepositoryUsageOut,
    ReviewDetailOut,
    ReviewFileOut,
    ReviewSummaryOut,
    UsageOut,
)
from core.accounts import visible_repositories
from db.models import (
    Changeset,
    ChangesetFile,
    GitHubInstallation,
    Repository,
    RepositoryAccess,
    ReviewFinding,
    User,
    WebhookEvent,
)

router = APIRouter(tags=["dashboard"])

SEVERITIES = ("critical", "major", "minor", "nit")


def not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


def _find_repository(db: Session, user: User, repository_id: int) -> tuple[Repository, bool]:
    row = visible_repositories(db, user).add_columns(RepositoryAccess.admin).filter(
        Repository.id == repository_id
    ).first()
    if row is None:
        raise not_found()
    return row[0], bool(row[1])


def _repository_out(repo: Repository, admin: bool, stats: dict) -> RepositoryOut:
    count, last = stats.get(repo.id, (0, None))
    return RepositoryOut(
        id=repo.id, full_name=repo.full_name, private=repo.private, auto_review=repo.auto_review,
        can_admin=admin, review_count=count, last_review_at=last,
    )


def _review_stats(db: Session, repository_ids: list[int]) -> dict:
    if not repository_ids:
        return {}
    rows = (
        db.query(WebhookEvent.repository_id, func.count(WebhookEvent.id), func.max(WebhookEvent.received_at))
        .filter(WebhookEvent.repository_id.in_(repository_ids))
        .group_by(WebhookEvent.repository_id)
        .all()
    )
    return {repository_id: (count, last) for repository_id, count, last in rows}


@router.get("/accounts", response_model=list[AccountOut])
def list_accounts(db: Session = Depends(get_db), user: User = Depends(require_user)):
    """The GitHub accounts whose repositories the user can see."""
    rows = (
        visible_repositories(db, user)
        .with_entities(
            GitHubInstallation.id, GitHubInstallation.account_login, GitHubInstallation.account_type,
            func.count(Repository.id),
        )
        .group_by(GitHubInstallation.id, GitHubInstallation.account_login, GitHubInstallation.account_type)
        .order_by(func.lower(GitHubInstallation.account_login))
        .all()
    )
    return [AccountOut(id=i, login=login, type=kind, repository_count=n) for i, login, kind, n in rows]


@router.get("/accounts/{account_id}/repositories", response_model=list[RepositoryOut])
def list_repositories(
    account_id: int,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """An account's repositories that the user can see."""
    rows = (
        visible_repositories(db, user)
        .add_columns(RepositoryAccess.admin)
        .filter(Repository.installation_id == account_id)
        .order_by(func.lower(Repository.full_name), Repository.id)
        .limit(limit)
        .offset(offset)
        .all()
    )
    if not rows and offset == 0:
        # An account with nothing visible is indistinguishable from one that doesn't exist.
        raise not_found()
    stats = _review_stats(db, [r.id for r, _ in rows])
    return [_repository_out(repo, bool(admin), stats) for repo, admin in rows]


@router.get("/repositories/{repository_id}", response_model=RepositoryOut)
def get_repository(repository_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    repo, admin = _find_repository(db, user, repository_id)
    return _repository_out(repo, admin, _review_stats(db, [repo.id]))


@router.patch("/repositories/{repository_id}", response_model=RepositoryOut)
def update_repository(
    repository_id: int,
    body: RepositoryUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """Turn automatic reviews on or off. Needs admin access to the repository on GitHub."""
    repo, admin = _find_repository(db, user, repository_id)
    if not admin:
        raise HTTPException(status_code=403, detail="Changing settings needs admin access to the repository")
    with transaction(db):
        repo.auto_review = body.auto_review
    return _repository_out(repo, admin, _review_stats(db, [repo.id]))


def _event_status(event: WebhookEvent, changeset: Optional[Changeset]) -> str:
    if event.status == "failed":
        return "failed"
    return changeset.status if changeset is not None else event.status


def _summaries(db: Session, rows: list, repositories: dict) -> list[ReviewSummaryOut]:
    changeset_ids = [c.id for _, c in rows if c is not None]
    counts: dict[int, dict[str, int]] = {}
    if changeset_ids:
        found = (
            db.query(ChangesetFile.changeset_id, ReviewFinding.severity, func.count(ReviewFinding.id))
            .join(ReviewFinding, ReviewFinding.changeset_file_id == ChangesetFile.id)
            .filter(ChangesetFile.changeset_id.in_(changeset_ids))
            .group_by(ChangesetFile.changeset_id, ReviewFinding.severity)
            .all()
        )
        for changeset_id, severity, n in found:
            counts.setdefault(changeset_id, {})[severity] = n
    out = []
    for event, changeset in rows:
        by_severity = counts.get(changeset.id, {}) if changeset is not None else {}
        out.append(ReviewSummaryOut(
            id=event.id,
            repository_id=event.repository_id,
            repository=repositories[event.repository_id].full_name,
            pr_number=event.pr_number,
            pr_title=event.pr_title,
            head_sha=event.head_sha,
            base_sha=event.base_sha,
            sender=event.sender,
            status=_event_status(event, changeset),
            error=event.error or (changeset.error if changeset is not None else None),
            received_at=event.received_at,
            review_status=event.review_status,
            review_url=event.review_url,
            findings={s: by_severity.get(s, 0) for s in SEVERITIES},
        ))
    return out


@router.get("/repositories/{repository_id}/reviews", response_model=list[ReviewSummaryOut])
def list_reviews(
    repository_id: int,
    pr_number: Optional[int] = Query(None, ge=1),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """A repository's reviews, newest first. A pull request has one per reviewed commit."""
    repo, _ = _find_repository(db, user, repository_id)
    query = (
        db.query(WebhookEvent, Changeset)
        .outerjoin(Changeset, Changeset.id == WebhookEvent.changeset_id)
        .filter(WebhookEvent.repository_id == repo.id)
    )
    if pr_number is not None:
        query = query.filter(WebhookEvent.pr_number == pr_number)
    rows = query.order_by(WebhookEvent.id.desc()).limit(limit).offset(offset).all()
    return _summaries(db, rows, {repo.id: repo})


@router.get("/reviews/{review_id}", response_model=ReviewDetailOut)
def get_review(review_id: int, db: Session = Depends(get_db), user: User = Depends(require_user)):
    """One review with its files and findings."""
    row = (
        db.query(WebhookEvent, Changeset)
        .outerjoin(Changeset, Changeset.id == WebhookEvent.changeset_id)
        .filter(WebhookEvent.id == review_id)
        .first()
    )
    if row is None:
        raise not_found()
    event, changeset = row
    repo, _ = _find_repository(db, user, event.repository_id)  # 404 unless the user can see it
    summary = _summaries(db, [row], {repo.id: repo})[0]
    files = [ReviewFileOut.model_validate(f, from_attributes=True) for f in changeset.files] if changeset else []
    return ReviewDetailOut(**summary.model_dump(), notes=event.notes, files=files)


@router.get("/accounts/{account_id}/usage", response_model=UsageOut)
def account_usage(
    account_id: int,
    days: int = Query(30, ge=1, le=365),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """Reviews, reviewed files and findings over the last `days` days, for the repositories the user can see."""
    repos = (
        visible_repositories(db, user).filter(Repository.installation_id == account_id).all()
    )
    if not repos:
        raise not_found()
    by_id = {r.id: r for r in repos}
    since = datetime.now() - timedelta(days=days)
    events = (
        db.query(WebhookEvent.id, WebhookEvent.repository_id, WebhookEvent.changeset_id)
        .filter(WebhookEvent.repository_id.in_(list(by_id)), WebhookEvent.received_at >= since)
        .all()
    )
    changeset_ids = [c for _, _, c in events if c is not None]
    files_reviewed, severities = 0, {s: 0 for s in SEVERITIES}
    if changeset_ids:
        files_reviewed = (
            db.query(func.count(ChangesetFile.id))
            .filter(ChangesetFile.changeset_id.in_(changeset_ids), ChangesetFile.status == "completed")
            .scalar()
        )
        for severity, n in (
            db.query(ReviewFinding.severity, func.count(ReviewFinding.id))
            .join(ChangesetFile, ChangesetFile.id == ReviewFinding.changeset_file_id)
            .filter(ChangesetFile.changeset_id.in_(changeset_ids))
            .group_by(ReviewFinding.severity)
        ):
            severities[severity] = n
    per_repo: dict[int, int] = {}
    for _, repository_id, _ in events:
        per_repo[repository_id] = per_repo.get(repository_id, 0) + 1
    return UsageOut(
        days=days,
        reviews=len(events),
        files_reviewed=files_reviewed,
        findings=severities,
        repositories=[
            RepositoryUsageOut(repository_id=rid, full_name=by_id[rid].full_name, reviews=n)
            for rid, n in sorted(per_repo.items(), key=lambda kv: (-kv[1], by_id[kv[0]].full_name))
        ],
    )
