"""API key creation and lookup. Keys are random secrets; only their hash is stored."""

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy.orm import Session

from db.models import ApiKey

KEY_PREFIX = "cra_"
MAX_KEY_LENGTH = 200
LAST_USED_RESOLUTION = timedelta(minutes=1)  # avoid a database write on every request


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    # A fast hash is right here: keys carry 256 bits of randomness, so there is
    # nothing to brute-force, unlike human-chosen passwords.
    return hashlib.sha256(key.encode()).hexdigest()


def create_api_key(session: Session, name: str) -> tuple[ApiKey, str]:
    """Create a key. Returns the row and the plaintext key, which is shown only once."""
    name = (name or "").strip()
    if not name:
        raise ValueError("name must not be blank")
    if len(name) > 100:
        raise ValueError("name must be at most 100 characters")
    key = generate_key()
    row = ApiKey(name=name, key_hash=hash_key(key), prefix=key[:8], created_at=datetime.now())
    session.add(row)
    session.commit()
    return row, key


def revoke_api_key(session: Session, key_id: int) -> bool:
    """Revoke a key. Returns False if it doesn't exist or was already revoked."""
    row = session.get(ApiKey, key_id)
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = datetime.now()
    session.commit()
    return True


def authenticate(session: Session, key: Optional[str]) -> Optional[ApiKey]:
    """Return the active ApiKey for a presented key, or None."""
    if not key or len(key) > MAX_KEY_LENGTH:
        return None
    row = session.query(ApiKey).filter(ApiKey.key_hash == hash_key(key)).one_or_none()
    if row is None or row.revoked_at is not None:
        return None
    now = datetime.now()
    if row.last_used_at is None or now - row.last_used_at > LAST_USED_RESOLUTION:
        row.last_used_at = now
        session.commit()
    return row
