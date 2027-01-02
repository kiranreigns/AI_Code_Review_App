"""Posting a finished review back to its pull request.

One pull request review carries everything: a summary in its body and one
comment per finding on the line it is about. A check run on the commit shows the
outcome next to the other checks. Only reviews that came from a GitHub App
installation are posted.
"""

import logging
import os
import re
from collections import Counter
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import Session

from core.diff_parser import commentable_lines
from db.models import Changeset, ChangesetFile, ReviewFinding, WebhookEvent
from services.github_app import GitHubApp
from services.github_client import GitHubClient, GitHubError, GitHubInvalidRequest, GitHubTransientError
from services.review_schema import SEVERITIES

logger = logging.getLogger(__name__)

CHECK_NAME = "AI Code Review"
MAX_INLINE_COMMENTS = 50  # the rest are listed in the review body
MAX_BODY_CHARS = 60000  # GitHub's limit is 65536
MAX_COMMENT_CHARS = 60000
MAX_LISTED_FILES = 100
BLOCKING_SEVERITIES = ("critical", "major")  # these make the check "neutral" instead of "success"
FINAL_STATUSES = ("posted", "failed", "skipped")

_CODE = re.compile(r"(```.*?```|`[^`\n]*`)", re.DOTALL)
_MENTION = re.compile(r"@(?=[A-Za-z0-9])")
ZERO_WIDTH_BREAK = "@\u200b"  # "@" plus a zero-width space: reads the same, notifies nobody


def marker(event: WebhookEvent) -> str:
    """A hidden tag in the review body, used to recognise a review this app already posted."""
    return f"<!-- ai-code-review event:{event.id} commit:{event.head_sha} -->"


def plain(text: str) -> str:
    """
    Make model-written text safe to post. The diff under review is untrusted and
    can steer the model, so nothing it writes may notify people: "@name" outside
    code gets an invisible break after the "@". Text inside code is left as is
    (it never notifies, and a decorator like @cache must stay copyable).
    """
    parts = _CODE.split(text)
    return "".join(part if i % 2 else _MENTION.sub(ZERO_WIDTH_BREAK, part) for i, part in enumerate(parts))


def code(text: str) -> str:
    """Text as inline code. Backticks in it would end the code span early."""
    return "`" + text.replace("`", "'") + "`"


def _fence(text: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


def finding_marker(finding_id: int) -> str:
    """A hidden tag in a line comment, so a reply in its thread can be matched to the finding."""
    return f"<!-- ai-code-review finding:{finding_id} -->"


def comment_body(finding: ReviewFinding) -> str:
    """One finding as a comment on its line, with a suggestion GitHub can apply in one click."""
    parts = [f"**{plain(finding.title)}**", f"_{finding.severity} · {finding.category}_"]
    if finding.id is not None:
        parts.insert(0, finding_marker(finding.id))
    if finding.body:
        parts.append(plain(finding.body))
    if finding.suggestion is not None:
        fence = _fence(finding.suggestion)
        parts.append(f"{fence}suggestion\n{finding.suggestion}\n{fence}")
    return "\n\n".join(parts)[:MAX_COMMENT_CHARS]


def inline_comment(path: str, finding: ReviewFinding) -> dict:
    """The finding as GitHub's review comment: on one line, or on a range of the new file."""
    comment = {"path": path, "side": "RIGHT", "body": comment_body(finding)}
    if finding.end_line is not None and finding.end_line > finding.line:
        comment.update(start_line=finding.line, start_side="RIGHT", line=finding.end_line)
    else:
        comment["line"] = finding.line
    return comment


def _listed(path: str, finding: ReviewFinding) -> str:
    """A finding as a list item in the review body."""
    where = code(path if finding.line is None else f"{path}:{finding.line}")
    text = f"- **{plain(finding.title)}** ({finding.severity} · {finding.category}) {where}"
    return f"{text}\n  {plain(finding.body)}" if finding.body else text


def count_text(counts: Counter) -> str:
    total = sum(counts.values())
    if total == 0:
        return "No issues found."
    detail = ", ".join(f"{counts[s]} {s}" for s in SEVERITIES if counts[s])
    return f"{total} finding{'s' if total != 1 else ''}: {detail}."


def already_posted(session: Session, event: WebhookEvent) -> set[str]:
    """
    Fingerprints of the findings other reviews of this pull request already posted.

    Usually those are earlier reviews. If an older review is posted late (GitHub
    was down and a newer push got through first), the newer one counts too.
    """
    rows = (
        session.query(ReviewFinding.fingerprint)
        .join(ChangesetFile, ChangesetFile.id == ReviewFinding.changeset_file_id)
        .join(WebhookEvent, WebhookEvent.changeset_id == ChangesetFile.changeset_id)
        .filter(
            WebhookEvent.repo == event.repo,
            WebhookEvent.pr_number == event.pr_number,
            WebhookEvent.installation_id == event.installation_id,
            WebhookEvent.review_status == "posted",  # never this event: it isn't posted yet
            ReviewFinding.fingerprint.isnot(None),
        )
        .distinct()
        .all()
    )
    return {fp for (fp,) in rows}


def posts_severity(minimum: Optional[str], severity: str) -> bool:
    """Is a finding of this severity at or above the repository's minimum? No minimum posts everything."""
    if minimum not in SEVERITIES or severity not in SEVERITIES:
        return True
    return SEVERITIES.index(severity) <= SEVERITIES.index(minimum)


def can_comment_on(file: ChangesetFile, finding: ReviewFinding) -> bool:
    """
    Can GitHub attach a comment to this finding's line?

    Comments go on lines of the pull request's whole diff. A full review was
    made from that diff, so its lines are fine. An incremental review was made
    from a smaller diff whose context lines may lie outside it, so each line
    (and a range as a whole) is checked against the pull request's own diff.
    """
    if finding.line is None:
        return False
    if file.pr_diff_text is None:
        return True
    try:
        hunks = commentable_lines(file.pr_diff_text)
    except ValueError:
        return False
    last = finding.end_line if finding.end_line is not None else finding.line
    return any(finding.line in hunk and last in hunk for hunk in hunks)


class ReviewPost:
    """What will be sent to GitHub for one changeset."""

    def __init__(self, event: WebhookEvent, changeset: Changeset, inline: bool = True,
                 already: frozenset = frozenset()):
        """
        Args:
            inline: False lists every finding in the body instead of on its line.
            already: Fingerprints of findings posted by earlier reviews of this
                pull request. Those are counted but not posted again.
        """
        self.event = event
        reviewed = [f for f in changeset.files if f.status == "completed"]
        self.not_reviewed = [f for f in changeset.files if f.status != "completed"]
        self.reviewed_count = len(reviewed)

        found = [(f, finding) for f in reviewed for finding in f.findings]
        # The repository can set the lowest severity it wants to hear about.
        # Findings below it stay in this app but are left out of everything posted.
        every = [(f, finding) for f, finding in found if posts_severity(event.min_severity, finding.severity)]
        self.below_minimum = len(found) - len(every)
        fresh = [(f, finding) for f, finding in every if finding.fingerprint not in already]
        self.repeated = len(every) - len(fresh)
        self.all_counts = Counter(finding.severity for _, finding in every)  # for the check run
        self.counts = Counter(finding.severity for _, finding in fresh)
        commentable = {id(finding) for f, finding in fresh if inline and can_comment_on(f, finding)}
        pairs = [(f.path, finding) for f, finding in fresh]
        # Most serious first, so those keep their place on the line if there are too many.
        ranked = sorted(pairs, key=lambda p: SEVERITIES.index(p[1].severity) if p[1].severity in SEVERITIES else 99)
        on_a_line = [p for p in ranked if id(p[1]) in commentable]
        self.comments = [inline_comment(path, f) for path, f in on_a_line[:MAX_INLINE_COMMENTS]]
        shown = {id(f) for _, f in on_a_line[:MAX_INLINE_COMMENTS]}
        self.in_body = [p for p in ranked if id(p[1]) not in shown]
        self.summaries = [(f.path, f.summary) for f in reviewed if f.summary]

    def body(self) -> str:
        sha = (self.event.head_sha or "")[:7]
        files = f"{self.reviewed_count} file{'s' if self.reviewed_count != 1 else ''}"
        # The marker comes first so a long body can be cut without losing it.
        scope = f"the changes since {code(self.event.base_sha[:7])} in {files}" if self.event.base_sha else files
        headline = f"{count_text(self.counts)} Reviewed {scope} at {code(sha)}."
        if self.repeated:
            headline += (f" {self.repeated} finding{'s' if self.repeated != 1 else ''} already reported "
                         "in an earlier review of this pull request "
                         f"{'are' if self.repeated != 1 else 'is'} not repeated.")
        if self.below_minimum:
            headline += (f" {self.below_minimum} finding{'s' if self.below_minimum != 1 else ''} below this "
                         f"repository's minimum severity ({self.event.min_severity}) "
                         f"{'are' if self.below_minimum != 1 else 'is'} not shown.")
        parts = [f"## AI Code Review\n{marker(self.event)}", headline]
        if self.summaries:
            lines = [f"- {code(path)}: {plain(summary)}" for path, summary in self.summaries[:MAX_LISTED_FILES]]
            parts.append("### Summary\n" + "\n".join(lines))
        if self.in_body:
            title = "### Other findings" if self.comments else "### Findings"
            parts.append(title + "\n" + "\n".join(_listed(path, f) for path, f in self.in_body))
        if self.not_reviewed:
            lines = [f"- {code(f.path)}: {plain(f.error or f.status)}" for f in self.not_reviewed[:MAX_LISTED_FILES]]
            more = len(self.not_reviewed) - MAX_LISTED_FILES
            if more > 0:
                lines.append(f"- and {more} more")
            parts.append(
                f"<details><summary>Files not reviewed ({len(self.not_reviewed)})</summary>\n\n"
                + "\n".join(lines) + "\n\n</details>"
            )
        if self.event.notes:
            parts.append(f"_{plain(self.event.notes)}_")
        text = "\n\n".join(parts)
        return text if len(text) <= MAX_BODY_CHARS else text[:MAX_BODY_CHARS] + "\n\n… (shortened)"

    def check(self) -> tuple[str, str, str]:
        """(conclusion, title, summary) for the check run. Findings never fail the check."""
        # Counts everything this review found, including what an earlier review
        # already reported: the check describes the commit, not what is new.
        serious = sum(self.all_counts[s] for s in BLOCKING_SEVERITIES)
        conclusion = "neutral" if serious else "success"
        title = count_text(self.all_counts)
        rows = "\n".join(f"| {s} | {self.all_counts[s]} |" for s in SEVERITIES)
        summary = f"{title}\n\n| Severity | Findings |\n| --- | --- |\n{rows}"
        if self.not_reviewed:
            summary += f"\n\n{len(self.not_reviewed)} file(s) were not reviewed."
        return conclusion, title, summary


class GitHubPublisher:
    """
    Posts a finished review to GitHub. Called by the worker after the review, and
    again if the job is retried, so every step checks what was already done.

    A problem that retrying won't fix (the App may not write to pull requests,
    the pull request is gone) is recorded on the event and does not fail the
    review. A transient one is raised, so the queue retries the job. The review
    itself is not repeated.
    """

    def __init__(self, app: Optional[GitHubApp], check_runs: bool = True):
        self.app = app
        self.check_runs = check_runs

    def __call__(self, session: Session, changeset: Changeset) -> None:
        event = session.query(WebhookEvent).filter(WebhookEvent.changeset_id == changeset.id).one_or_none()
        if event is None or event.installation is None or event.review_status in FINAL_STATUSES:
            return
        if changeset.status not in ("completed", "partial"):
            return  # failed or cancelled: there is nothing worth posting
        if not any(f.status == "completed" for f in changeset.files):
            self._finish(session, event, "skipped", "no files were reviewed")
            return
        if self.app is None:
            self._finish(session, event, "skipped", "the GitHub App is not configured where the worker runs")
            return

        try:
            note = self.app.call(
                event.installation.installation_id,
                lambda client: self._publish(session, event, changeset, client),
            )
        except GitHubTransientError as e:
            event.review_error = f"not posted yet: {e}"[:2000]
            session.commit()
            raise
        except GitHubError as e:
            logger.warning("Could not post the review of %s#%s: %s", event.repo, event.pr_number, e)
            self._finish(session, event, "failed", str(e))
            return
        self._finish(session, event, "posted", note)
        logger.info("Posted the review of %s#%s", event.repo, event.pr_number)

    def _publish(self, session: Session, event: WebhookEvent, changeset: Changeset, client: GitHubClient) -> Optional[str]:
        already = frozenset(already_posted(session, event))
        post = ReviewPost(event, changeset, already=already)
        if event.github_review_id is None:
            review = self._existing_review(client, event) or self._create_review(client, event, changeset, post, already)
            review_id = review.get("id")
            if not isinstance(review_id, int) or isinstance(review_id, bool):
                raise GitHubError("GitHub returned no review id")
            url = review.get("html_url")
            event.github_review_id = review_id
            event.review_url = url if isinstance(url, str) and url.startswith("https://") else None
            session.commit()  # remembered before the next call, so a retry can't post it twice

        note = None
        if self.check_runs and event.check_run_id is None:
            conclusion, title, summary = post.check()
            try:
                check = client.create_check_run(event.repo, event.head_sha, CHECK_NAME, conclusion, title, summary)
            except GitHubError as e:  # a transient error is not a GitHubError, so it propagates and is retried
                # The review is what matters. Typically the App lacks the Checks permission.
                note = f"the check run was not created: {e}"
            else:
                check_id = check.get("id")
                event.check_run_id = check_id if isinstance(check_id, int) and not isinstance(check_id, bool) else None
                session.commit()
        return note

    @staticmethod
    def _existing_review(client: GitHubClient, event: WebhookEvent) -> Optional[dict]:
        """A review posted by an earlier attempt that crashed before it could be recorded."""
        tag = marker(event)
        for review in client.list_reviews(event.repo, event.pr_number):
            if isinstance(review.get("body"), str) and tag in review["body"]:
                return review
        return None

    @staticmethod
    def _create_review(client: GitHubClient, event: WebhookEvent, changeset: Changeset, post: ReviewPost,
                       already: frozenset = frozenset()) -> dict:
        try:
            return client.create_review(event.repo, event.pr_number, event.head_sha, post.body(), post.comments)
        except GitHubInvalidRequest:
            if not post.comments:
                raise
            # GitHub refuses the whole review if one comment's line isn't in its
            # diff. Keep every finding by listing them in the body instead.
            logger.warning("GitHub refused the line comments for %s#%s. Posting them in the body.",
                           event.repo, event.pr_number)
            fallback = ReviewPost(event, changeset, inline=False, already=already)
            return client.create_review(event.repo, event.pr_number, event.head_sha, fallback.body(), [])

    @staticmethod
    def _finish(session: Session, event: WebhookEvent, status: str, note: Optional[str]) -> None:
        event.review_status = status
        event.review_error = note[:2000] if note else None
        if status == "posted":
            event.posted_at = datetime.now()
        session.commit()


def post_reviews_enabled() -> bool:
    """GITHUB_POST_REVIEWS=false keeps reviews in this app only. The default is to post."""
    return os.getenv("GITHUB_POST_REVIEWS", "true").strip().lower() not in ("0", "false", "no", "off")
