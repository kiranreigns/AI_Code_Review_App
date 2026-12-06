"""Keeping track of who installed the GitHub App and which repositories they shared.

Functions here change the session but don't commit, so the caller decides the
transaction.
"""

from datetime import datetime
from typing import Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.models import ApiKey, Changeset, GitHubInstallation, Repository, WebhookEvent


def get_installation(session: Session, github_installation_id: int) -> Optional[GitHubInstallation]:
    return (
        session.query(GitHubInstallation)
        .filter(GitHubInstallation.installation_id == github_installation_id)
        .one_or_none()
    )


def upsert_installation(
    session: Session,
    github_installation_id: int,
    account_login: str,
    account_type: Optional[str] = None,
    status: str = "active",
) -> GitHubInstallation:
    """
    Record an installation, or update the one already stored.

    Two deliveries for a new installation can arrive together. The insert runs
    in a savepoint, so whichever loses the race reads the winner's row instead
    of failing the delivery.
    """
    row = get_installation(session, github_installation_id)
    if row is None:
        try:
            with session.begin_nested():
                row = GitHubInstallation(
                    installation_id=github_installation_id,
                    account_login=account_login,
                    account_type=account_type,
                    status=status,
                    created_at=datetime.now(),
                    updated_at=datetime.now(),
                )
                session.add(row)
        except IntegrityError:
            row = get_installation(session, github_installation_id)
            if row is None:
                raise
    if account_login:
        row.account_login = account_login
    if account_type:
        row.account_type = account_type
    row.status = status
    row.updated_at = datetime.now()
    return row


def set_installation_status(session: Session, github_installation_id: int, status: str) -> Optional[GitHubInstallation]:
    row = get_installation(session, github_installation_id)
    if row is None:
        return None
    row.status, row.updated_at = status, datetime.now()
    if status == "deleted":
        for repo in row.repositories:
            repo.removed_at = repo.removed_at or datetime.now()
    return row


def upsert_repository(
    session: Session, installation: GitHubInstallation, github_id: int, full_name: str, private: Optional[bool] = None
) -> Repository:
    """Record a repository the installation can reach. Follows renames and transfers by GitHub's id."""
    repo = session.query(Repository).filter(Repository.github_id == github_id).one_or_none()
    if repo is None:
        try:
            with session.begin_nested():
                repo = Repository(github_id=github_id, full_name=full_name, installation=installation,
                                  created_at=datetime.now())
                session.add(repo)
        except IntegrityError:
            repo = session.query(Repository).filter(Repository.github_id == github_id).one_or_none()
            if repo is None:
                raise
    repo.installation = installation
    repo.full_name = full_name
    if private is not None:
        repo.private = private
    repo.removed_at = None
    return repo


def remove_repositories(session: Session, installation: GitHubInstallation, github_ids: list[int]) -> int:
    """Mark repositories as no longer shared with the App. Returns how many were marked."""
    if not github_ids:
        return 0
    rows = (
        session.query(Repository)
        .filter(Repository.installation_id == installation.id, Repository.github_id.in_(github_ids))
        .all()
    )
    for repo in rows:
        repo.removed_at = repo.removed_at or datetime.now()
    return len(rows)


def link_installation(session: Session, installation: GitHubInstallation, key: ApiKey) -> int:
    """
    Let an API key read an installation's reviews: future ones, and the ones
    already made that no key owns yet. Returns how many existing reviews were handed over.
    """
    installation.api_key_id, installation.updated_at = key.id, datetime.now()
    events = (
        session.query(WebhookEvent)
        .filter(WebhookEvent.installation_id == installation.id, WebhookEvent.api_key_id.is_(None))
        .all()
    )
    changeset_ids = [e.changeset_id for e in events if e.changeset_id is not None]
    for event in events:
        event.api_key_id = key.id
    if changeset_ids:
        session.query(Changeset).filter(
            Changeset.id.in_(changeset_ids), Changeset.api_key_id.is_(None)
        ).update({Changeset.api_key_id: key.id}, synchronize_session=False)
    return len(events)
