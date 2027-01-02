"""Queue worker: claims review jobs and runs them.

Run one or more of these as separate processes (``python main.py worker``).
Several workers can share one database; each job runs on exactly one.
"""

import logging
import os
import random
import socket
import threading
import uuid
from typing import Callable, Optional

from core.changeset_review import LeaseLost, run_changeset_review
from core.chat import run_chat_request
from core import job_queue

logger = logging.getLogger(__name__)


def default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


class Worker:
    def __init__(
        self,
        session_factory: Callable,
        llm_factory: Callable,
        worker_id: Optional[str] = None,
        poll_interval: float = 2.0,
        lease_seconds: float = job_queue.DEFAULT_LEASE_SECONDS,
        prepare: Optional[Callable] = None,
        publish: Optional[Callable] = None,
        chat: Optional[Callable] = None,
    ):
        if poll_interval <= 0 or lease_seconds <= 0:
            raise ValueError("poll_interval and lease_seconds must be > 0")
        self.session_factory = session_factory
        self.llm_factory = llm_factory
        self.worker_id = worker_id or default_worker_id()
        self.poll_interval = poll_interval
        self.lease_seconds = lease_seconds
        self.prepare = prepare  # fills in a changeset's files before review (see core/github_pipeline.py)
        self.publish = publish  # posts a finished review somewhere (see core/github_publisher.py)
        self.chat = chat  # answers pull request comments (see core/chat.py)
        self._stop = threading.Event()

    def process_one(self) -> bool:
        """Claim and run one job. Returns False if there was nothing to do."""
        session = self.session_factory()
        try:
            job = job_queue.claim_next(session, self.worker_id, self.lease_seconds)
            if job is None:
                return False
            job_id, changeset_id, chat_request_id = job.id, job.changeset_id, job.chat_request_id
            is_chat = job.kind == "chat"
            logger.info("Worker %s took job %s (%s %s, attempt %d)", self.worker_id, job_id,
                        "chat request" if is_chat else "changeset",
                        chat_request_id if is_chat else changeset_id, job.attempts)
            try:
                if is_chat:
                    run_chat_request(chat_request_id, self.session_factory, self.llm_factory, self.chat)
                else:
                    run_changeset_review(
                        changeset_id,
                        self.session_factory,
                        self.llm_factory,
                        heartbeat=lambda: self._heartbeat(job_id),
                        prepare=self.prepare,
                        publish=self.publish,
                    )
            except LeaseLost:
                logger.warning("Worker %s lost the lease on job %s", self.worker_id, job_id)
            except Exception as e:
                logger.exception("Job %s raised", job_id)
                job_queue.retry_or_fail(session, job, self.worker_id, f"{type(e).__name__}: {e}")
            else:
                job_queue.complete(session, job_id, self.worker_id)
            return True
        finally:
            session.close()

    def drain(self) -> int:
        """Run jobs until none are runnable. Returns how many ran."""
        n = 0
        while not self._stop.is_set() and self.process_one():
            n += 1
        return n

    def run_forever(self) -> None:
        logger.info("Worker %s started", self.worker_id)
        while not self._stop.is_set():
            try:
                busy = self.process_one()
            except Exception:  # e.g. the database is briefly unreachable
                logger.exception("Worker loop error")
                busy = False
            if not busy:
                self._stop.wait(self.poll_interval * random.uniform(0.8, 1.2))
        logger.info("Worker %s stopped", self.worker_id)

    def stop(self) -> None:
        """Ask the worker to stop after its current job."""
        self._stop.set()

    def _heartbeat(self, job_id: int) -> bool:
        session = self.session_factory()
        try:
            return job_queue.extend_lease(session, job_id, self.worker_id, self.lease_seconds)
        finally:
            session.close()
