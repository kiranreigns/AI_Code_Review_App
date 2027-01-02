"""Users, dashboard sessions, and which repositories each user may see.

Functions here change the session but don't commit unless they say so, so the
caller decides the transaction.
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Query, Session

from core.github_installations import get_installation, upsert_installation, upsert_repository
from core.job_queue import utcnow
from db.models import GitHubInstallation, Repository, RepositoryAccess, User, UserSession
from services.github_oauth import GitHubOAuth, GitHubProfile, GrantedInstallation

TOKEN_PREFIX = "crs_"
MAX_TOKEN_LENGTH = 200
LAST_USED_RESOLUTION = timedelta(minutes=1)  # avoid a database write on every request
DEFAULT_SESSION_HOURS = 24
KEEP_EXPIRED_SESSIONS = timedelta(days=7)


def hash_token(token: str) -> str:
    # A fast hash is right: the token is 256 random bits, so there is nothing to brute-force.
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(db: Session, user: User, hours: float = DEFAULT_SESSION_HOURS) -> tuple[UserSession, str]:
    """Start a session. Returns the row and the token, which can't be recovered later."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = utcnow()
    row = UserSession(
        user_id=user.id, token_hash=hash_token(token), created_at=now, expires_at=now + timedelta(hours=hours),
        last_used_at=now,
    )
    db.add(row)
    db.flush()
    return row, token


def authenticate_session(db: Session, token: Optional[str]) -> Optional[User]:
    """The signed-in user for a presented token, or None if it is unknown, expired or ended."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return None
    row = db.query(UserSession).filter(UserSession.token_hash == hash_token(token)).one_or_none()
    now = utcnow()
    if row is None or row.revoked_at is not None or row.expires_at <= now:
        return None
    if row.last_used_at is None or now - row.last_used_at > LAST_USED_RESOLUTION:
        row.last_used_at = now
        db.commit()
    return db.get(User, row.user_id)


def end_session(db: Session, token: Optional[str]) -> bool:
    """Sign out. Returns False if the token was unknown or already ended."""
    if not token or len(token) > MAX_TOKEN_LENGTH:
        return False
    row = db.query(UserSession).filter(UserSession.token_hash == hash_token(token)).one_or_none()
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = utcnow()
    db.commit()
    return True


def upsert_user(db: Session, profile: GitHubProfile) -> User:
    user = db.query(User).filter(User.github_id == profile.github_id).one_or_none()
    if user is None:
        user = User(github_id=profile.github_id, created_at=datetime.now())
        db.add(user)
    user.login, user.name, user.avatar_url = profile.login, profile.name, profile.avatar_url
    user.last_login_at = datetime.now()
    db.flush()
    return user


def sync_access(db: Session, user: User, granted: list[GrantedInstallation]) -> int:
    """
    Make the user's access match what GitHub says they can open. Returns how many
    repositories they can see afterwards.

    Repositories GitHub no longer lists for the user lose access. An installation
    that was suspended or deleted gives no access, whatever GitHub lists.
    """
    wanted: dict[int, bool] = {}  # repository row id -> admin
    for grant in granted:
        installation = get_installation(db, grant.installation_id)
        if installation is None:  # the "installation created" delivery was missed
            installation = upsert_installation(db, grant.installation_id, grant.account_login, grant.account_type)
        elif installation.status == "active":
            installation.account_login = grant.account_login
            installation.account_type = grant.account_type or installation.account_type
        if installation.status != "active":
            continue
        db.flush()
        for repo in grant.repositories:
            row = upsert_repository(db, installation, repo.github_id, repo.full_name, repo.private)
            db.flush()
            wanted[row.id] = repo.admin

    existing = {a.repository_id: a for a in db.query(RepositoryAccess).filter(RepositoryAccess.user_id == user.id)}
    for repository_id, access in existing.items():
        if repository_id not in wanted:
            db.delete(access)
    for repository_id, admin in wanted.items():
        access = existing.get(repository_id)
        if access is None:
            db.add(RepositoryAccess(user_id=user.id, repository_id=repository_id, admin=admin))
        else:
            access.admin = admin
    return len(wanted)


def sign_in(db: Session, oauth: GitHubOAuth, code: str, hours: float = DEFAULT_SESSION_HOURS) -> tuple[User, str, datetime]:
    """
    Finish a GitHub sign-in: exchange the code, record the user and what they can
    access, and start a session. Commits. Returns the user, the session token and
    when it expires. GitHub errors propagate (see services.github_client).
    """
    github_token = oauth.exchange_code(code)
    profile = oauth.profile(github_token)
    # The GitHub token is not kept after these two.
    granted = oauth.granted_installations(github_token)

    organizations = {o["id"]: o for o in oauth.organizations(github_token, profile.login)}
    for grant in granted:  # where it is installed already, which the lists above can leave out
        if grant.account_type == "Organization" and grant.account_id is not None:
            organizations.setdefault(
                grant.account_id,
                {"id": grant.account_id, "login": grant.account_login, "avatar_url": grant.account_avatar},
            )

    user = upsert_user(db, profile)
    user.organizations = list(organizations.values())
    sync_access(db, user, granted)
    session, token = create_session(db, user, hours)
    db.query(UserSession).filter(UserSession.expires_at < utcnow() - KEEP_EXPIRED_SESSIONS).delete(
        synchronize_session=False
    )
    expires_at = session.expires_at
    db.commit()
    return user, token, expires_at


def visible_repositories(db: Session, user: User) -> Query:
    """
    The repositories a user may see. Every dashboard query starts here, which is
    what keeps one customer's reviews away from another's.
    """
    return (
        db.query(Repository)
        .join(RepositoryAccess, RepositoryAccess.repository_id == Repository.id)
        .join(GitHubInstallation, GitHubInstallation.id == Repository.installation_id)
        .filter(
            RepositoryAccess.user_id == user.id,
            Repository.removed_at.is_(None),
            GitHubInstallation.status == "active",
        )
    )
