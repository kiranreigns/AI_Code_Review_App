"""API key authentication."""

from fastapi import Depends, HTTPException
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from api.deps import get_db
from core.accounts import authenticate_session
from core.api_keys import authenticate
from db.models import ApiKey, User

api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
    description="API key created with: python main.py api-key create NAME",
)


def require_api_key(
    key: str | None = Depends(api_key_header),
    db: Session = Depends(get_db),
) -> ApiKey:
    """Return the caller's ApiKey, or answer 401. One message for every failure."""
    row = authenticate(db, key)
    if row is None:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "ApiKey"},
        )
    return row


bearer = HTTPBearer(
    auto_error=False,
    description="A dashboard session token from POST /auth/github/exchange",
)


def session_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str | None:
    return credentials.credentials if credentials is not None else None


def require_user(
    token: str | None = Depends(session_token),
    db: Session = Depends(get_db),
) -> User:
    """Return the signed-in user, or answer 401. One message for every failure."""
    user = authenticate_session(db, token)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail="Not signed in, or the session has expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user
