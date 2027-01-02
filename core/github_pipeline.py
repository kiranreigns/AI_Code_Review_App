"""Turning a stored GitHub event into a changeset that can be reviewed.

The webhook only records the event. The worker then downloads the pull request's
files from GitHub (this module) and reviews them like any other changeset.
"""

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from pydantic import ValidationError
from sqlalchemy.orm import Session

from core.changeset_validation import MAX_FILES, MAX_TOTAL_DIFF_BYTES, FileChangeIn
from core.changeset_review import PrepareFailed
from core.repo_config import CONFIG_PATH, MAX_CONFIG_BYTES, RepoConfig
from core.repo_config import load as load_config
from db.models import Changeset, ChangesetFile, RepositoryPreference, WebhookEvent
from services.github_app import GitHubApp, build_app_from_env
from services.github_client import (
    DEFAULT_API_URL,
    MAX_COMPARE_FILES,
    GitHubAuthError,
    GitHubClient,
    GitHubError,
)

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


@dataclass
class Download:
    items: list[dict]  # the files to review, as GitHub lists them
    base_sha: Optional[str] = None  # set when items only cover the changes since this commit
    # path -> the file's diff in the whole pull request (incremental reviews only)
    pr_patches: dict[str, str] = field(default_factory=dict)
    config: RepoConfig = field(default_factory=RepoConfig)
    config_note: Optional[str] = None  # why the repository's config file was ignored, if it was


def previous_reviewed_commit(session: Session, event: WebhookEvent) -> Optional[str]:
    """
    The last commit of this pull request that was reviewed in full, if any.

    Only a completed review counts. After a partial or failed one some files
    were never looked at, and reviewing just the newer changes would leave them
    unreviewed for good.
    """
    previous = (
        session.query(WebhookEvent)
        .join(Changeset, Changeset.id == WebhookEvent.changeset_id)
        .filter(
            WebhookEvent.repo == event.repo,
            WebhookEvent.pr_number == event.pr_number,
            WebhookEvent.installation_id == event.installation_id,
            WebhookEvent.id < event.id,
            WebhookEvent.status == "fetched",
            Changeset.status == "completed",
        )
        .order_by(WebhookEvent.id.desc())
        .first()
    )
    if previous is None or not previous.head_sha or previous.head_sha == event.head_sha:
        return None
    return previous.head_sha


def fetch_changes(client: GitHubClient, event: WebhookEvent, previous_sha: Optional[str]) -> Download:
    """
    What to review for this event: only the changes since the last reviewed
    commit when that is possible, otherwise the whole pull request.

    Incremental review needs the new commit to simply add to the old one. After a
    force-push or rebase the old commit is no longer part of the pull request, so
    the whole pull request is reviewed again. Changes that arrive by merging the
    base branch are left out: only files that belong to the pull request count.
    """
    pr_files = client.pull_request_files(event.repo, event.pr_number)
    if not previous_sha:
        return Download(pr_files)
    try:
        comparison = client.compare(event.repo, previous_sha, event.head_sha)
    except GitHubError:  # for example the old commit no longer exists. (A transient error is not a GitHubError.)
        return Download(pr_files)
    if comparison["status"] != "ahead" or len(comparison["files"]) >= MAX_COMPARE_FILES:
        return Download(pr_files)

    pr_patches = {
        f["filename"]: f["patch"] if isinstance(f.get("patch"), str) else ""
        for f in pr_files if isinstance(f.get("filename"), str)
    }
    changed = [f for f in comparison["files"] if f.get("filename") in pr_patches]
    return Download(changed, base_sha=previous_sha, pr_patches=pr_patches)


def fetch_config(client: GitHubClient, repo: str) -> tuple[RepoConfig, Optional[str]]:
    """
    The repository's review settings, from its default branch.

    Deliberately not read from the pull request: its author could otherwise
    switch the review off or tell the model what to say. A missing file means
    the defaults. A file that can't be read or understood is ignored with a
    note, so a mistake in it never blocks reviews.
    """
    try:
        text = client.file_text(repo, CONFIG_PATH, max_bytes=MAX_CONFIG_BYTES)
    except GitHubAuthError:
        raise  # the token is the problem, not the file. Handled like any other download failure
    except GitHubError as e:
        return RepoConfig(), f"{CONFIG_PATH} was ignored: {e}"
    return load_config(text)


def fetch_everything(client: GitHubClient, event: WebhookEvent, previous_sha: Optional[str]) -> Download:
    download = fetch_changes(client, event, previous_sha)
    download.config, download.config_note = fetch_config(client, event.repo)
    return download


def team_preferences(session: Session, repository_id: Optional[int]) -> Optional[str]:
    """What the maintainers asked the bot to remember, as a block for the review prompt."""
    if repository_id is None:
        return None
    rows = (
        session.query(RepositoryPreference.text)
        .filter(RepositoryPreference.repository_id == repository_id, RepositoryPreference.removed_at.is_(None))
        .order_by(RepositoryPreference.id)
        .all()
    )
    if not rows:
        return None
    return "Preferences the maintainers asked for in pull request discussions:\n" + "\n".join(f"- {t}" for (t,) in rows)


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
        previous = previous_reviewed_commit(session, event)
        try:
            download = self._with_client(session, event, lambda client: fetch_everything(client, event, previous))
        except GitHubError as e:
            self._fail(session, event, str(e))

        config = download.config
        if not config.enabled:
            chosen, skipped = [], []
            notes = f"Reviews are turned off for this repository in {CONFIG_PATH}."
        else:
            wanted = [i for i in download.items if not isinstance(i.get("filename"), str) or config.reviews(i["filename"])]
            left_out = len(download.items) - len(wanted)
            chosen, skipped = select_reviewable_files(wanted)
            preferences = team_preferences(session, event.repository_id)
            for f in chosen:
                changeset.files.append(ChangesetFile(
                    path=f.path, diff_text=f.diff, pr_diff_text=download.pr_patches.get(f.path),
                    instructions="\n\n".join(filter(None, [config.instructions_for(f.path), preferences])) or None,
                ))
            notes = describe_skips(skipped)
            if not chosen:
                nothing = "Nothing new to review since the last reviewed commit." if download.base_sha \
                    else "The pull request has no changed files."
                notes = "No reviewable files. " + (notes or nothing)
            if left_out:
                notes = " ".join(filter(None, [notes, f"{left_out} file(s) left out by the path rules in {CONFIG_PATH}."]))
        if download.config_note:
            notes = " ".join(filter(None, [notes, download.config_note]))
        event.status, event.error, event.base_sha = "fetched", None, download.base_sha
        event.notes = notes[:MAX_NOTE_CHARS] if notes else None
        event.min_severity = config.min_severity
        session.commit()
        logger.info("Fetched %d file(s) for %s#%s (%d skipped%s)", len(chosen), event.repo, event.pr_number,
                    len(skipped), f", since {download.base_sha[:7]}" if download.base_sha else "")

    def _with_client(self, session: Session, event: WebhookEvent, action):
        installation = event.installation
        if installation is not None and self.app is not None:
            return self.app.call(installation.installation_id, action)
        if self.client is not None:
            return action(self.client)
        if installation is not None:
            self._fail(session, event, "GITHUB_APP_ID and the App's private key are not set where the worker "
                                       "runs, so the pull request's files can't be downloaded")
        self._fail(session, event, "GITHUB_TOKEN is not set where the worker runs, "
                                   "so the pull request's files can't be downloaded")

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
    return build_github_hooks_from_env()[0]


def build_github_hooks_from_env():
    """
    The worker's two GitHub steps, from the environment: (preparer, publisher).
    They share one GitHubApp, and so one cache of installation tokens. The
    publisher is None when there is no App or GITHUB_POST_REVIEWS is off.

    Raises:
        ValueError: if the App's settings are incomplete or its key can't be used.
    """
    from core.github_publisher import GitHubPublisher, post_reviews_enabled

    token = os.getenv("GITHUB_TOKEN", "").strip()
    client = GitHubClient(token, base_url=os.getenv("GITHUB_API_URL") or DEFAULT_API_URL) if token else None
    app = build_app_from_env()
    publisher = GitHubPublisher(app) if app is not None and post_reviews_enabled() else None
    return GitHubPreparer(client, app), publisher
