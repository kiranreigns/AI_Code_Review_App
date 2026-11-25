"""Review the diffs of a stored commit with the LLM.

Flow: look up the commit -> load its file diffs from the database -> parse each
diff -> skip what can't be reviewed -> split large diffs by hunk -> ask the LLM.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from core.context_generator import ContextGenerator
from core.diff_parser import FileDiff, parse_diff
from core.review_store import compute_input_hash, get_cached_review, save_review
from db.models import Commit, FileCommit
from services.llm_client import REVIEW_PROMPT_TEMPLATE, LLMAuthError, LLMClient, LLMError

logger = logging.getLogger(__name__)


class CommitNotFoundError(ValueError):
    """Raised when a commit hash matches no stored commit, or more than one."""


@dataclass
class FileReview:
    file_path: str
    review: Optional[str] = None
    skipped_reason: Optional[str] = None
    error: Optional[str] = None
    cached: bool = False  # True if the review came from the reviews table


@dataclass
class CommitReview:
    commit_hash: str
    message: str
    files: list[FileReview] = field(default_factory=list)

    @property
    def reviewed(self) -> list[FileReview]:
        return [f for f in self.files if f.review]


def split_into_chunks(file_diff: FileDiff, max_chars: int) -> list[str]:
    """
    Split a file's diff into chunks of at most max_chars, breaking only between hunks.

    Hunks are packed together greedily. A single hunk larger than max_chars can't
    be split further, so it is truncated with a marker.
    """
    chunks: list[str] = []
    current = ""
    for hunk in file_diff.hunks:
        text = hunk.to_text()
        if len(text) > max_chars:
            text = text[:max_chars] + "\n... [hunk truncated]"
        if current and len(current) + len(text) + 1 > max_chars:
            chunks.append(current)
            current = text
        else:
            current = f"{current}\n{text}" if current else text
    if current:
        chunks.append(current)
    return chunks


def skip_reason(file_diff: FileDiff) -> Optional[str]:
    """Return why a diff shouldn't be reviewed, or None if it should."""
    if file_diff.is_binary:
        return "binary file"
    if not file_diff.hunks:
        return "no changes"
    if file_diff.status == "deleted" or all(
        h.new_start == 0 and h.new_count == 0 for h in file_diff.hunks
    ):
        return "deleted file"
    return None


class ReviewPipeline:
    def __init__(
        self,
        session,
        llm: Optional[LLMClient] = None,
        context_generator: Optional[ContextGenerator] = None,
        refresh: bool = False,
    ):
        """
        Args:
            session: SQLAlchemy session.
            llm: LLM client. A default one is created if omitted.
            context_generator: Context builder. A default one is created if omitted.
            refresh: Ignore stored reviews and regenerate them (new results are
                still saved).
        """
        self.session = session
        self.refresh = refresh
        self.llm = llm or LLMClient()
        self.context_generator = context_generator or ContextGenerator(session)

    def find_commit(self, commit_hash: str) -> Commit:
        """Find a stored commit by full hash or unique prefix."""
        if not commit_hash:
            raise CommitNotFoundError("commit hash must not be empty")
        matches = (
            self.session.query(Commit).filter(Commit.hash.startswith(commit_hash)).all()
        )
        if not matches:
            raise CommitNotFoundError(f"No stored commit matches {commit_hash!r}")
        if len(matches) > 1:
            raise CommitNotFoundError(f"{commit_hash!r} matches {len(matches)} commits")
        return matches[0]

    def latest_commit_hashes(self, n: int) -> list[str]:
        """Hashes of the n most recent stored commits, newest first."""
        rows = self.session.query(Commit).order_by(Commit.date.desc()).limit(n).all()
        return [c.hash for c in rows]

    def review_commit(self, commit_hash: str) -> CommitReview:
        """
        Review every changed file of a commit.

        A failure on one file is recorded on that file and the others still run.
        An authentication failure aborts, since every later call would fail too.

        Raises:
            CommitNotFoundError: If the hash matches no stored commit or several.
            LLMAuthError: If the API key is missing or invalid.
        """
        commit = self.find_commit(commit_hash)
        result = CommitReview(commit_hash=commit.hash, message=commit.message or "")

        file_commits = (
            self.session.query(FileCommit)
            .filter(FileCommit.commit_id == commit.id)
            .all()
        )
        for fc in sorted(file_commits, key=lambda x: x.file.file_path):
            result.files.append(self._review_file(fc, commit))
        return result

    def _review_file(self, fc: FileCommit, commit: Commit) -> FileReview:
        path = fc.file.file_path
        parsed = parse_diff(fc.diff_text or "")
        if not parsed:
            return FileReview(path, skipped_reason="no changes")

        # Stored diffs are hunks-only, so there is a single FileDiff per file.
        file_diff = parsed[0]
        reason = skip_reason(file_diff)
        if reason:
            return FileReview(path, skipped_reason=reason)

        context = self.context_generator.generate(fc, file_diff)
        chunks = split_into_chunks(file_diff, self.llm.max_diff_chars)
        model = str(self.llm.model)
        input_hash = compute_input_hash(
            model, REVIEW_PROMPT_TEMPLATE, commit.message, context, chunks
        )
        if not self.refresh:
            stored = get_cached_review(self.session, fc.id, input_hash)
            if stored:
                return FileReview(path, review=stored.review_text, cached=True)

        parts = []
        try:
            for i, chunk in enumerate(chunks, start=1):
                review = self.llm.review_diff(
                    path, chunk, commit_message=commit.message, context=context
                )
                parts.append(f"(Part {i}/{len(chunks)})\n{review}" if len(chunks) > 1 else review)
        except LLMAuthError:
            raise
        except LLMError as e:
            logger.warning("Review failed for %s: %s", path, e)
            return FileReview(path, error=str(e))
        review_text = "\n\n".join(parts)
        save_review(self.session, fc.id, input_hash, model, review_text)
        return FileReview(path, review=review_text)


def format_review(result: CommitReview) -> str:
    """Render a CommitReview as plain text."""
    lines = [f"Review of {result.commit_hash[:10]}: {result.message.splitlines()[0] if result.message else ''}"]
    for f in result.files:
        lines.append(f"\n=== {f.file_path} ===" + (" (stored review)" if f.cached else ""))
        if f.review:
            lines.append(f.review)
        elif f.skipped_reason:
            lines.append(f"Skipped: {f.skipped_reason}")
        else:
            lines.append(f"Error: {f.error}")
    return "\n".join(lines)


def format_review_markdown(result: CommitReview) -> str:
    """Render a CommitReview as Markdown."""
    title = result.message.splitlines()[0] if result.message else ""
    lines = [f"# Review of `{result.commit_hash[:10]}`: {title}"]
    for f in result.files:
        lines.append(f"\n## `{f.file_path}`\n")
        if f.review:
            if f.cached:
                lines.append("_Stored review._\n")
            lines.append(f.review)
        elif f.skipped_reason:
            lines.append(f"_Skipped: {f.skipped_reason}_")
        else:
            lines.append(f"**Error:** {f.error}")
    return "\n".join(lines)
