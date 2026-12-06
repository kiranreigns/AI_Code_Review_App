"""Transaction handling for the API's write endpoints."""

import logging
from contextlib import contextmanager

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)


@contextmanager
def transaction(db: Session):
    """
    Commit when the block succeeds. Roll back when anything in it fails.

    Rolling back leaves the session clean, so nothing half-written is stored and
    the same session can still be used (for example to build an error response).
    A constraint violation becomes a 409. Other database errors are re-raised
    unchanged and answered by the app-wide handlers in api/main.py.
    """
    try:
        yield
        db.commit()
    except IntegrityError as e:
        db.rollback()
        logger.warning("Constraint violation: %s", e.orig)
        raise HTTPException(
            status_code=409,
            detail="The change conflicts with existing data. Reload and try again.",
        ) from e
    except BaseException:
        db.rollback()
        raise
