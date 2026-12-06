"""The review work for one changeset. Run by a queue worker (see core/worker.py)."""

import logging
from datetime import datetime
from typing import Callable, Optional

from core.diff_parser import parse_diff
from core.review_engine import skip_reason, split_into_chunks
from db.models import Changeset, ChangesetFile
from services.llm_client import MAX_DIFF_CHARS, LLMAuthError

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = ("completed", "partial", "failed")


class LeaseLost(Exception):
    """The worker no longer owns the job, so another worker is (or will be) running it."""


def run_changeset_review(
    changeset_id: int,
    session_factory: Callable,
    llm_factory: Callable,
    heartbeat: Optional[Callable[[], bool]] = None,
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
    """
    session = session_factory()
    try:
        changeset = session.get(Changeset, changeset_id)
        if changeset is None or changeset.status in TERMINAL_STATUSES:
            return
        changeset.status = "running"
        session.commit()

        try:
            llm = llm_factory()
        except Exception as e:  # e.g. missing API key. Retrying won't help.
            logger.exception("Could not create the LLM client")
            _fail_all(session, changeset, f"LLM client unavailable: {e}")
            return

        auth_error = False
        for f in changeset.files:
            if f.status != "pending":
                continue  # already reviewed before a crash
            if heartbeat is not None and not heartbeat():
                raise LeaseLost(f"lost the lease on changeset {changeset_id}")
            if auth_error:
                f.status, f.error = "failed", "not attempted: authentication failed"
            else:
                auth_error = _review_file(llm, changeset, f)
            session.commit()

        _finish(session, changeset, "authentication failed" if auth_error else None)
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
        parts = []
        for i, chunk in enumerate(chunks, start=1):
            text = llm.review_diff(f.path, chunk, commit_message=changeset.commit_message)
            parts.append(f"(Part {i}/{len(chunks)})\n{text}" if len(chunks) > 1 else text)
        f.status, f.review_text, f.error = "completed", "\n\n".join(parts), None
    except LLMAuthError as e:
        f.status, f.error = "failed", str(e)
        return True
    except Exception as e:  # one bad file must not stop the others
        logger.warning("Review of %s failed: %s", f.path, e)
        f.status, f.error = "failed", str(e)
    return False


def _finish(session, changeset: Changeset, error: Optional[str]) -> None:
    failed = sum(f.status == "failed" for f in changeset.files)
    done = sum(f.status == "completed" for f in changeset.files)
    if failed == 0:
        changeset.status = "completed"
    elif done > 0:
        changeset.status = "partial"
    else:
        changeset.status = "failed"
    changeset.error = error
    changeset.completed_at = datetime.now()
    session.commit()


def _fail_all(session, changeset: Changeset, error: str) -> None:
    for f in changeset.files:
        if f.status == "pending":
            f.status, f.error = "failed", error
    changeset.status, changeset.error = "failed", error
    changeset.completed_at = datetime.now()
    session.commit()
