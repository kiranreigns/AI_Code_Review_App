"""A small durable job queue on top of the database.

Jobs survive restarts. A worker *claims* a job under a lease that it keeps
extending while it works. If the worker dies, the lease runs out and another
worker picks the job up, up to ``max_attempts`` times. Claims use
compare-and-set updates, so two workers never run the same job, on SQLite or
Postgres, with no extra infrastructure.

All times are naive UTC.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from db.models import Changeset, ChangesetFile, ChatRequest, Job

logger = logging.getLogger(__name__)

DEFAULT_LEASE_SECONDS = 600
MAX_CLAIM_RETRIES = 5
RETRY_BASE_SECONDS = 30
RETRY_MAX_SECONDS = 600
ACTIVE_STATUSES = ("queued", "running")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def enqueue(session: Session, changeset_id: int, max_attempts: int = 3) -> Job:
    """Add a job. Doesn't commit, so it can share a transaction with the changeset."""
    job = Job(
        changeset_id=changeset_id,
        status="queued",
        attempts=0,
        max_attempts=max_attempts,
        created_at=utcnow(),
    )
    session.add(job)
    return job


def enqueue_chat(session: Session, chat_request_id: int, max_attempts: int = 3) -> Job:
    """Add a job that answers a pull request comment. Doesn't commit."""
    job = Job(
        kind="chat",
        chat_request_id=chat_request_id,
        status="queued",
        attempts=0,
        max_attempts=max_attempts,
        created_at=utcnow(),
    )
    session.add(job)
    return job


def claim_next(
    session: Session,
    worker_id: str,
    lease_seconds: float = DEFAULT_LEASE_SECONDS,
    now: Optional[datetime] = None,
) -> Optional[Job]:
    """
    Claim the oldest runnable job, or return None if there isn't one.

    Runnable means queued and due, or running with an expired lease (its worker
    died). A job that has already used all its attempts is failed instead.
    """
    now = now or utcnow()
    for _ in range(MAX_CLAIM_RETRIES):
        job = session.execute(
            select(Job)
            .where(
                or_(
                    and_(Job.status == "queued", or_(Job.run_after.is_(None), Job.run_after <= now)),
                    and_(Job.status == "running", Job.lease_expires_at < now),
                )
            )
            .order_by(Job.id)
            .limit(1)
        ).scalar_one_or_none()
        if job is None:
            return None

        if job.status == "running" and job.attempts >= job.max_attempts:
            _give_up(session, job, "worker stopped responding too many times", now)
            continue

        # Compare-and-set: succeeds for exactly one worker, because the winner
        # changes attempts (and status), so everyone else's condition fails.
        claimed = session.execute(
            update(Job)
            .where(Job.id == job.id, Job.status == job.status, Job.attempts == job.attempts)
            .values(
                status="running",
                locked_by=worker_id,
                lease_expires_at=now + timedelta(seconds=lease_seconds),
                attempts=job.attempts + 1,
            )
        ).rowcount
        session.commit()
        if claimed == 1:
            session.refresh(job)
            return job
    return None


def extend_lease(
    session: Session, job_id: int, worker_id: str, lease_seconds: float = DEFAULT_LEASE_SECONDS
) -> bool:
    """Keep a claim alive. Returns False if the worker no longer owns the job."""
    updated = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.locked_by == worker_id, Job.status == "running")
        .values(lease_expires_at=utcnow() + timedelta(seconds=lease_seconds))
    ).rowcount
    session.commit()
    return updated == 1


def complete(session: Session, job_id: int, worker_id: str) -> bool:
    """Mark a job done. Returns False if the worker no longer owns it."""
    updated = session.execute(
        update(Job)
        .where(Job.id == job_id, Job.locked_by == worker_id, Job.status == "running")
        .values(status="done", finished_at=utcnow(), lease_expires_at=None)
    ).rowcount
    session.commit()
    return updated == 1


def retry_or_fail(session: Session, job: Job, worker_id: str, error: str) -> str:
    """
    Handle a job whose run raised. Requeue with backoff, or fail it for good once
    its attempts are used up. Returns the job's new status ("queued", "failed"
    or "running" if another worker has taken the job over).
    """
    session.refresh(job)
    if job.locked_by != worker_id or job.status != "running":
        return job.status
    now = utcnow()
    if job.attempts >= job.max_attempts:
        _give_up(session, job, error, now)
        return "failed"
    delay = min(RETRY_BASE_SECONDS * 2 ** (job.attempts - 1), RETRY_MAX_SECONDS)
    session.execute(
        update(Job)
        .where(Job.id == job.id, Job.locked_by == worker_id)
        .values(
            status="queued",
            locked_by=None,
            lease_expires_at=None,
            run_after=now + timedelta(seconds=delay),
            last_error=error[:2000],
        )
    )
    session.commit()
    logger.warning("Job %s failed (attempt %d/%d), retrying in %ds: %s",
                   job.id, job.attempts, job.max_attempts, delay, error)
    return "queued"


def _give_up(session: Session, job: Job, error: str, now: datetime) -> None:
    """Fail the job and make sure what it was working on doesn't stay unfinished forever."""
    message = f"review could not be completed: {error}"
    session.execute(
        update(Job)
        .where(Job.id == job.id)
        .values(status="failed", finished_at=now, lease_expires_at=None, last_error=error[:2000])
    )
    if job.kind == "chat":
        session.execute(
            update(ChatRequest)
            .where(ChatRequest.id == job.chat_request_id, ChatRequest.status == "queued")
            .values(status="failed", outcome=error[:2000], finished_at=now)
        )
        session.commit()
        logger.error("Job %s failed permanently: %s", job.id, error)
        return
    session.execute(
        update(ChangesetFile)
        .where(ChangesetFile.changeset_id == job.changeset_id, ChangesetFile.status == "pending")
        .values(status="failed", error="not reviewed")
    )
    session.execute(
        update(Changeset)
        .where(Changeset.id == job.changeset_id, Changeset.status.in_(["pending", "running"]))
        .values(status="failed", error=message[:2000], completed_at=datetime.now())
    )
    session.commit()
    logger.error("Job %s failed permanently: %s", job.id, error)
