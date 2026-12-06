"""API key authentication."""

from fastapi import Depends, HTTPException
from fastapi.security import APIKeyHeader
from sqlalchemy.orm import Session

from api.deps import get_db
from core.api_keys import authenticate
from db.models import ApiKey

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
