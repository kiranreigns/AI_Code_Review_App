"""Turning a stored GitHub event into a changeset that can be reviewed.

The webhook only records the event. The worker then downloads the pull request's
files from GitHub (this module) and reviews them like any other changeset.
"""

import logging
import os
from typing import Optional

from pydantic import ValidationError
from sqlalchemy.orm import Session

from core.changeset_validation import MAX_FILES, MAX_TOTAL_DIFF_BYTES, FileChangeIn
from core.changeset_review import PrepareFailed
from db.models import Changeset, ChangesetFile, WebhookEvent
from services.github_app import GitHubApp, build_app_from_env
from services.github_client import DEFAULT_API_URL, GitHubAuthError, GitHubClient, GitHubError

logger = logging.getLogger(__name__)

MAX_NOTE_CHARS = 2000
MAX_LISTED_SKIPS = 10


def select_reviewable_files(
    items: list[dict],
    max_files: int = MAX_FILES,
    max_total_bytes: int = MAX_TOTAL_DIFF_BYTES,
) -> tuple[list[FileChangeIn], list[tuple[str, str]]]:
    """
    Pick the files from GitHub's answer that can be reviewed.

    Each file goes through the same checks as a file submitted to the API (safe
    path, at most 50 KB, a valid single-file diff), and the whole set stays within
    the API's limits. Returns the files to review, and (path, reason) for the rest.
    """
    chosen: list[FileChangeIn] = []
    skipped: list[tuple[str, str]] = []
    total = 0
    for item in items:
        name = item.get("filename")
        patch = item.get("patch")
        label = name if isinstance(name, str) else "(unnamed file)"
        if not isinstance(name, str):
            skipped.append((label, "GitHub gave no file name"))
            continue
        if not isinstance(patch, str) or not patch.strip():
            skipped.append((label, "GitHub gave no diff (binary, renamed without changes, or too large)"))
            continue
        try:
            candidate = FileChangeIn(path=name, diff=patch)
        except ValidationError as e:
            reason = e.errors()[0]["msg"].removeprefix("Value error, ")
            skipped.append((label, reason))
            continue
        size = len(candidate.diff.encode("utf-8"))
        if len(chosen) >= max_files:
            skipped.append((label, f"more than {max_files} files"))
        elif total + size > max_total_bytes:
            skipped.append((label, "the diffs together are too large"))
        else:
            chosen.append(candidate)
            total += size
    return chosen, skipped


def describe_skips(skipped: list[tuple[str, str]]) -> Optional[str]:
    if not skipped:
        return None
    shown = "; ".join(f"{name} ({reason})" for name, reason in skipped[:MAX_LISTED_SKIPS])
    more = f"; and {len(skipped) - MAX_LISTED_SKIPS} more" if len(skipped) > MAX_LISTED_SKIPS else ""
    return f"{len(skipped)} file(s) not reviewed: {shown}{more}"[:MAX_NOTE_CHARS]


class GitHubPreparer:
    """
    Fills in a webhook changeset's files just before it is reviewed.

    Changesets that didn't come from a webhook, and ones that already have files
    (a rerun after a crash), are left alone. Permanent problems fail the changeset.
    Transient ones (GitHub down, rate limited) are raised, so the queue retries.

    A delivery from a GitHub App installation is downloaded with that
    installation's token. Others (a webhook set up on one repository) use the
    personal token, if there is one.
    """

    def __init__(self, client: Optional[GitHubClient] = None, app: Optional[GitHubApp] = None):
        self.client = client  # uses GITHUB_TOKEN
        self.app = app

    def __call__(self, session: Session, changeset: Changeset) -> None:
        event = session.query(WebhookEvent).filter(WebhookEvent.changeset_id == changeset.id).one_or_none()
        if event is None or changeset.files:
            return
        try:
            items = self._download(session, event)
        except GitHubError as e:
            self._fail(session, event, str(e))

        chosen, skipped = select_reviewable_files(items)
        for f in chosen:
            changeset.files.append(ChangesetFile(path=f.path, diff_text=f.diff))
        notes = describe_skips(skipped)
        if not chosen:
            notes = "No reviewable files. " + (notes or "The pull request has no changed files.")
        event.status, event.error, event.notes = "fetched", None, notes
        session.commit()
        logger.info("Fetched %d file(s) for %s#%s (%d skipped)",
                    len(chosen), event.repo, event.pr_number, len(skipped))

    def _download(self, session: Session, event: WebhookEvent) -> list[dict]:
        installation = event.installation
        if installation is not None and self.app is not None:
            return self._download_as_installation(installation.installation_id, event)
        if self.client is not None:
            return self.client.pull_request_files(event.repo, event.pr_number)
        if installation is not None:
            self._fail(session, event, "GITHUB_APP_ID and the App's private key are not set where the worker "
                                       "runs, so the pull request's files can't be downloaded")
        self._fail(session, event, "GITHUB_TOKEN is not set where the worker runs, "
                                   "so the pull request's files can't be downloaded")

    def _download_as_installation(self, github_installation_id: int, event: WebhookEvent) -> list[dict]:
        try:
            return self._fetch_with_installation_token(github_installation_id, event)
        except GitHubAuthError:
            # A cached token can stop working early (the installation's access
            # changed). Try once more with a new one before giving up.
            self.app.forget_token(github_installation_id)
            return self._fetch_with_installation_token(github_installation_id, event)

    def _fetch_with_installation_token(self, github_installation_id: int, event: WebhookEvent) -> list[dict]:
        client = self.app.client_for(github_installation_id)
        try:
            return client.pull_request_files(event.repo, event.pr_number)
        finally:
            client.close()

    @staticmethod
    def _fail(session: Session, event: WebhookEvent, message: str):
        event.status, event.error = "failed", message[:2000]
        session.commit()
        raise PrepareFailed(message)


def build_preparer_from_env() -> GitHubPreparer:
    """
    A preparer using the GitHub App (GITHUB_APP_ID and its private key) and/or
    GITHUB_TOKEN, whichever are set. GITHUB_API_URL is for GitHub Enterprise.

    Raises:
        ValueError: if the App's settings are incomplete or its key can't be used.
    """
    token = os.getenv("GITHUB_TOKEN", "").strip()
    client = GitHubClient(token, base_url=os.getenv("GITHUB_API_URL") or DEFAULT_API_URL) if token else None
    return GitHubPreparer(client, build_app_from_env())
