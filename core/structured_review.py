"""Review a file's diff chunks and tie the findings to lines that exist.

Used by both review paths (API changesets and the command line), so they share
one output shape.
"""

import hashlib
import logging
from dataclasses import dataclass, field
from typing import Optional

from core.diff_parser import commentable_lines, parse_diff
from services.review_schema import Finding, ReviewResult, render_markdown

logger = logging.getLogger(__name__)

# A line number that is off by this much or less is moved to the nearest line
# of the diff. Further off, the finding is kept but no longer tied to a line.
SNAP_DISTANCE = 3


@dataclass
class FileReviewResult:
    summary: str = ""
    findings: list[Finding] = field(default_factory=list)
    text: str = ""  # the whole review as Markdown


def anchor_findings(findings: list[Finding], hunks: list[list[int]]) -> list[Finding]:
    """
    Make every finding point at lines that are really in the diff.

    `hunks` holds the commentable new-file line numbers of each hunk. A comment
    on a pull request can only attach to those lines, and a range has to stay
    inside one hunk. Findings are never dropped: one that can't be placed
    becomes a file-level finding (line None) and loses its suggestion, since a
    suggestion replaces specific lines.
    """
    valid = sorted({n for hunk in hunks for n in hunk})
    anchored = []
    for f in findings:
        line = _snap(f.line, valid)
        if line is None:
            anchored.append(f.model_copy(update={"line": None, "end_line": None, "suggestion": None}))
            continue
        end = f.end_line
        hunk = next(h for h in hunks if line in h)
        if end is None or end <= line or end not in hunk:
            # A suggestion written for a range can't be trusted on a different one.
            keep_suggestion = f.suggestion if end is None or end == line else None
            anchored.append(f.model_copy(update={"line": line, "end_line": None, "suggestion": keep_suggestion}))
        else:
            anchored.append(f.model_copy(update={"line": line}))
    return anchored


def _snap(line: Optional[int], valid: list[int]) -> Optional[int]:
    if line is None or not valid:
        return None
    if line in valid:
        return line
    nearest = min(valid, key=lambda n: (abs(n - line), n))
    return nearest if abs(nearest - line) <= SNAP_DISTANCE else None


def review_chunk(llm, path: str, chunk: str, commit_message=None, context=None, instructions=None) -> ReviewResult:
    """
    Review one chunk. Reviewers that only return text are supported too.

    `instructions` is the repository's own guidance. It is only passed on when
    there is some, so reviewers that don't know about it keep working.
    """
    extra = {"instructions": instructions} if instructions else {}
    structured = getattr(llm, "review_structured", None)
    if structured is None:
        return ReviewResult(raw=llm.review_diff(path, chunk, commit_message=commit_message, context=context, **extra))
    result = structured(path, chunk, commit_message=commit_message, context=context, **extra)
    try:
        hunks = commentable_lines(chunk)
    except ValueError:
        hunks = []
    return result.model_copy(update={"findings": anchor_findings(result.findings, hunks)})


def review_chunks(
    llm, path: str, chunks: list[str], commit_message=None, context=None, instructions=None
) -> FileReviewResult:
    """Review a file that was split into chunks and merge the results."""
    results = [review_chunk(llm, path, chunk, commit_message, context, instructions) for chunk in chunks]
    many = len(results) > 1

    findings = [f for r in results for f in r.findings]
    summaries = [r.summary for r in results if r.raw is None and r.summary]
    if any(r.raw is not None for r in results):
        # At least one part is plain text, so the parts can't be merged into one
        # structured review. Show each part as it is.
        texts = [render_markdown(r) for r in results]
        text = "\n\n".join(f"(Part {i}/{len(texts)})\n{t}" if many else t for i, t in enumerate(texts, start=1))
    else:
        text = render_markdown(ReviewResult(summary="\n\n".join(summaries), findings=findings))
    return FileReviewResult(summary="\n\n".join(summaries), findings=findings, text=text)


def fingerprint(path: str, finding: Finding, diff_text: str) -> str:
    """
    A stable id for "this problem at this place", used to avoid posting a
    finding again when a later review of the same pull request finds it too.

    A model words the same problem differently each time, so the title can't be
    relied on. A finding on a line is identified by the file, the category and
    the code on that line (ignoring whitespace), which also survives the line
    moving up or down. A finding about the whole file falls back to its title.
    """
    anchor = None
    if finding.line is not None:
        try:
            for file_diff in parse_diff(diff_text or ""):
                for hunk in file_diff.hunks:
                    for line in hunk.lines:
                        if line.new_lineno == finding.line:
                            anchor = "code:" + "".join(line.content.split())
        except ValueError:
            anchor = None
    if not anchor or anchor == "code:":  # no line, not found, or a blank line
        anchor = "title:" + " ".join(finding.title.lower().split())
    digest = hashlib.sha256()
    for part in (path, finding.category, anchor):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.hexdigest()[:32]
