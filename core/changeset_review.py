"""The review work for one changeset. Run by a queue worker (see core/worker.py)."""

import logging
from datetime import datetime
from typing import Callable, Optional

from core.diff_parser import parse_diff
from sqlalchemy import update

from core.review_engine import skip_reason, split_into_chunks
from core.structured_review import fingerprint, review_chunks
from db.models import Changeset, ChangesetFile, ReviewFinding
from services.llm_client import MAX_DIFF_CHARS, LLMAuthError

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = ("completed", "partial", "failed", "cancelled")


class PrepareFailed(Exception):
    """Preparing a changeset (for example downloading its files) failed for good."""


class LeaseLost(Exception):
    """The worker no longer owns the job, so another worker is (or will be) running it."""


def run_changeset_review(
    changeset_id: int,
    session_factory: Callable,
    llm_factory: Callable,
    heartbeat: Optional[Callable[[], bool]] = None,
    prepare: Optional[Callable] = None,
    publish: Optional[Callable] = None,
) -> None:
    """
    Review the files of a changeset that haven't been reviewed yet.

    Safe to run again after a crash: finished files are kept and only pending
    ones are reviewed. Problems with a file or the LLM are recorded on the
    changeset. Unexpected errors (for example a database outage) are raised so
    the queue can retry the job.

    Args:
        heartbeat: Called between files to keep the job's lease alive. If it
            returns False, LeaseLost is raised.
        prepare: Called with (session, changeset) before the files are reviewed, to
            fill in files that aren't stored yet (webhook changesets). It raises
            PrepareFailed for a permanent problem, which fails the changeset. Any
            other error is raised so the queue retries the job.
        publish: Called with (session, changeset) once the review has finished, to
            post it somewhere (a pull request). Also called when the job runs again
            for a changeset that is already finished, so a failed post is retried
            without reviewing again. It must tolerate being called more than once.
    """
    session = session_factory()
    try:
        changeset = session.get(Changeset, changeset_id)
        if changeset is None:
            return
        if changeset.status in TERMINAL_STATUSES:
            if publish is not None:
                publish(session, changeset)
            return
        # Conditional, so a cancel that lands between the read above and this
        # write is not undone. "running" is allowed too: that is a rerun after a crash.
        started = session.execute(
            update(Changeset)
            .where(Changeset.id == changeset_id, Changeset.status.in_(("pending", "running")))
            .values(status="running")
        ).rowcount
        session.commit()
        if not started:
            return
        session.refresh(changeset)

        if prepare is not None:
            try:
                prepare(session, changeset)
            except PrepareFailed as e:
                logger.warning("Changeset %s could not be prepared: %s", changeset_id, e)
                _fail_all(session, changeset, str(e))
                return

        try:
            llm = llm_factory()
        except Exception as e:  # e.g. missing API key. Retrying won't help.
            logger.exception("Could not create the LLM client")
            _fail_all(session, changeset, f"LLM client unavailable: {e}")
            return

        auth_error = False
        for f in changeset.files:
            if f.status != "pending":
                # Reviewed before a crash, or skipped because the changeset was
                # cancelled. Each commit below reloads these from the database,
                # so a cancel that arrives mid-run is seen at the next file.
                continue
            if heartbeat is not None and not heartbeat():
                raise LeaseLost(f"lost the lease on changeset {changeset_id}")
            if auth_error:
                f.status, f.error = "failed", "not attempted: authentication failed"
            else:
                auth_error = _review_file(llm, changeset, f)
            session.commit()

        _finish(session, changeset, "authentication failed" if auth_error else None)
        if publish is not None:
            session.refresh(changeset)
            publish(session, changeset)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _review_file(llm, changeset: Changeset, f: ChangesetFile) -> bool:
    """Review one file. Returns True if the run should stop (auth failure)."""
    try:
        parsed = parse_diff(f.diff_text)
        file_diff = parsed[0]
        reason = skip_reason(file_diff)
        if reason:
            f.status, f.error = "skipped", reason
            return False
        chunks = split_into_chunks(file_diff, MAX_DIFF_CHARS)
        result = review_chunks(
            llm, f.path, chunks, commit_message=changeset.commit_message, instructions=f.instructions
        )
        # Stored in the model's order. The ids keep that order.
        f.findings = [
            ReviewFinding(**finding.model_dump(), fingerprint=fingerprint(f.path, finding, f.diff_text))
            for finding in result.findings
        ]
        f.status, f.review_text, f.summary, f.error = "completed", result.text, result.summary or None, None
    except LLMAuthError as e:
        f.status, f.error = "failed", str(e)
        return True
    except Exception as e:  # one bad file must not stop the others
        logger.warning("Review of %s failed: %s", f.path, e)
        f.status, f.error = "failed", str(e)
    return False


def _set_final_status(session, changeset: Changeset, status: str, error: Optional[str]) -> None:
    """
    Record the outcome, but only while the changeset is still running.

    A cancel request can arrive at any moment, including just as the last file
    finishes. The condition keeps a late "completed" from overwriting "cancelled".
    """
    session.execute(
        update(Changeset)
        .where(Changeset.id == changeset.id, Changeset.status == "running")
        .values(status=status, error=error, completed_at=datetime.now())
    )
    session.commit()


def _finish(session, changeset: Changeset, error: Optional[str]) -> None:
    failed = sum(f.status == "failed" for f in changeset.files)
    done = sum(f.status == "completed" for f in changeset.files)
    if failed == 0:
        status = "completed"
    elif done > 0:
        status = "partial"
    else:
        status = "failed"
    _set_final_status(session, changeset, status, error)


def _fail_all(session, changeset: Changeset, error: str) -> None:
    for f in changeset.files:
        if f.status == "pending":
            f.status, f.error = "failed", error
    session.commit()
    _set_final_status(session, changeset, "failed", error)
