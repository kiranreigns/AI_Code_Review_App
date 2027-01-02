"""Choosing where to install the GitHub App: the user's own account and their organizations."""

import logging
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from api.auth import require_user
from api.deps import get_db
from api.schemas import AuthorizeUrlOut, InstallationTargetOut
from core.accounts import visible_repositories
from core.chat_intake import valid_slug
from db.models import GitHubInstallation, RepositoryAccess, User
from services.github_app import build_app_from_env
from services.github_client import GitHubError, GitHubTransientError
from services.github_oauth import DEFAULT_WEB_URL

logger = logging.getLogger(__name__)
router = APIRouter(tags=["dashboard"])


def _installations(db: Session, user: User) -> dict[str, tuple[int, str, bool]]:
    """What the user can already see, by account login: GitHub's installation id, account type, any admin access."""
    rows = (
        visible_repositories(db, user)
        .with_entities(
            func.lower(GitHubInstallation.account_login), GitHubInstallation.installation_id,
            GitHubInstallation.account_type, RepositoryAccess.admin,
        )
        .all()
    )
    found: dict[str, tuple[int, str, bool]] = {}
    for login, installation_id, kind, admin in rows:
        found[login] = (installation_id, kind, bool(admin) or found.get(login, (0, "", False))[2])
    return found


def _targets(db: Session, user: User) -> list[InstallationTargetOut]:
    installed = _installations(db, user)
    targets = [InstallationTargetOut(
        github_id=user.github_id, login=user.login, type="User", avatar_url=user.avatar_url,
        installed=user.login.lower() in installed,
    )]
    for org in sorted(user.organizations or [], key=lambda o: o["login"].lower()):
        targets.append(InstallationTargetOut(
            github_id=org["id"], login=org["login"], type="Organization", avatar_url=org.get("avatar_url"),
            installed=org["login"].lower() in installed,
        ))
    return targets


def _app_slug(request: Request) -> str:
    """The App's URL name: from the settings, or asked from GitHub once."""
    state = request.app.state
    slug: Optional[str] = state.github_app_slug or getattr(state, "install_slug", None)
    if slug:
        return slug
    try:
        app = state.github_app or build_app_from_env()
        slug = app.describe().get("slug") if app is not None else None
    except (GitHubError, GitHubTransientError, ValueError, OSError) as e:
        logger.warning("Could not find out the GitHub App's name: %s", type(e).__name__)
        slug = None
    if not isinstance(slug, str) or not valid_slug(slug.lower()):
        raise HTTPException(status_code=503, detail="The GitHub App is not set up on this server (GITHUB_APP_SLUG)")
    state.install_slug = slug.lower()
    return state.install_slug


@router.get("/installation-targets", response_model=list[InstallationTargetOut])
def list_installation_targets(db: Session = Depends(get_db), user: User = Depends(require_user)):
    """
    Where the user could install the App: their account, then their organizations as of the last
    sign-in. GitHub may not reveal every private membership, so the list can be incomplete.
    """
    return _targets(db, user)


@router.get("/installation-targets/url", response_model=AuthorizeUrlOut)
def installation_url(
    request: Request,
    target: Optional[int] = Query(None, ge=1, description="A github_id from /installation-targets"),
    db: Session = Depends(get_db),
    user: User = Depends(require_user),
):
    """GitHub's page for choosing repositories. Without a target, GitHub asks for the account first."""
    page = f"{DEFAULT_WEB_URL}/apps/{_app_slug(request)}/installations/new"
    if target is None:
        return {"url": page}
    chosen = next((t for t in _targets(db, user) if t.github_id == target), None)
    if chosen is None:
        raise HTTPException(status_code=404, detail="Not found")
    installation_id, kind, admin = _installations(db, user).get(chosen.login.lower(), (None, None, False))
    if installation_id is not None and admin:
        # Already installed: the page that changes its repositories.
        owner = f"/organizations/{quote(chosen.login, safe='')}" if kind == "Organization" else ""
        return {"url": f"{DEFAULT_WEB_URL}{owner}/settings/installations/{installation_id}"}
    return {"url": f"{page}/permissions?suggested_target_id={target}"}
