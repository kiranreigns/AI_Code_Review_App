"""Signing in to the dashboard with GitHub, and who is signed in.

The browser never talks to this API for sign-in. The web app sends the person to
GitHub (``GET /auth/github/url``), GitHub sends them back to the web app with a
one-time ``code``, and the web app server sends that code here
(``POST /auth/github/exchange``) and keeps the session token it gets back.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from api.auth import require_user, session_token
from api.deps import get_db
from api.schemas import AuthorizeUrlOut, ExchangeIn, SessionOut, UserOut
from core.accounts import end_session, sign_in
from db.models import User
from services.github_client import GitHubAuthError, GitHubError, GitHubTransientError
from services.github_oauth import GitHubOAuth

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

STATE_PATTERN = r"^[A-Za-z0-9._~-]{16,200}$"


def _oauth(request: Request) -> GitHubOAuth:
    oauth = request.app.state.github_oauth
    if oauth is None:
        raise HTTPException(
            status_code=503,
            detail="Sign-in is not set up on this server (GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, "
                   "GITHUB_OAUTH_REDIRECT_URI)",
        )
    return oauth


@router.get("/auth/github/url", response_model=AuthorizeUrlOut)
def github_authorize_url(request: Request, state: str = Query(pattern=STATE_PATTERN)):
    """
    Where to send the browser to sign in. `state` is a random value the web app
    keeps in a cookie and checks when GitHub sends the person back, so a sign-in
    that someone else started can't be completed in this browser.
    """
    return {"url": _oauth(request).authorize_url(state)}


@router.post("/auth/github/exchange", response_model=SessionOut)
def github_exchange(body: ExchangeIn, request: Request, db: Session = Depends(get_db)):
    """Complete a sign-in: trade GitHub's one-time code for a session token."""
    oauth = _oauth(request)
    try:
        user, token, expires_at = sign_in(db, oauth, body.code, request.app.state.session_hours)
    except GitHubAuthError:
        raise HTTPException(status_code=400, detail="GitHub did not accept the sign-in. Start again.")
    except GitHubTransientError as e:
        logger.warning("GitHub sign-in failed: %s", e)
        raise HTTPException(
            status_code=503, detail="GitHub is not answering. Try again shortly.", headers={"Retry-After": "5"}
        )
    except GitHubError as e:
        logger.error("GitHub sign-in failed: %s", e)
        raise HTTPException(status_code=502, detail="GitHub gave an unexpected answer. Try again.")
    return SessionOut(token=token, expires_at=expires_at, user=UserOut.model_validate(user))


@router.post("/auth/logout", status_code=204)
def logout(
    token: str | None = Depends(session_token),
    user: User = Depends(require_user),
    db: Session = Depends(get_db),
):
    """End the current session."""
    end_session(db, token)
    return Response(status_code=204)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(require_user)):
    return user
