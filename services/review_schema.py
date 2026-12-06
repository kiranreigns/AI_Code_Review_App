"""The structured form of a review: a summary plus findings tied to lines.

The model is asked for JSON in this shape. Model output is untrusted, so parsing
is forgiving about details (unknown severity, overlong text, one bad finding)
and strict about the overall shape.
"""

import json
import re
from typing import Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

SEVERITIES = ("critical", "major", "minor", "nit")
CATEGORIES = ("bug", "security", "performance", "maintainability", "style", "testing")

MAX_FINDINGS = 30
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 4000
MAX_SUGGESTION_CHARS = 4000
MAX_SUMMARY_CHARS = 4000


class ReviewFormatError(ValueError):
    """The model's reply was not a review in the expected JSON shape."""


def _clean(text: str) -> str:
    """Drop NUL and other control characters (kept: tab and newline), which databases reject."""
    return "".join(c for c in text if c in "\t\n" or c.isprintable())


class Finding(BaseModel):
    """One issue in the change. `line` is a line number in the new version of the file."""

    line: Optional[int] = None  # None means the finding is about the file as a whole
    end_line: Optional[int] = None  # last line of a multi-line range
    severity: str = "minor"
    category: str = "maintainability"
    title: str
    body: str = ""
    suggestion: Optional[str] = None  # replacement code for line..end_line

    @field_validator("line", "end_line", mode="before")
    @classmethod
    def positive_line(cls, v):
        if isinstance(v, bool) or not isinstance(v, int) or v < 1:
            return None
        return v

    @field_validator("severity", mode="before")
    @classmethod
    def known_severity(cls, v):
        v = str(v).strip().lower() if v is not None else ""
        return v if v in SEVERITIES else "minor"

    @field_validator("category", mode="before")
    @classmethod
    def known_category(cls, v):
        v = str(v).strip().lower() if v is not None else ""
        return v if v in CATEGORIES else "maintainability"

    @field_validator("title", mode="before")
    @classmethod
    def title_text(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("a finding needs a title")
        return " ".join(_clean(v).split())[:MAX_TITLE_CHARS]

    @field_validator("body", mode="before")
    @classmethod
    def body_text(cls, v):
        return _clean(v).strip()[:MAX_BODY_CHARS] if isinstance(v, str) else ""

    @field_validator("suggestion", mode="before")
    @classmethod
    def suggestion_text(cls, v):
        if not isinstance(v, str) or not v.strip():
            return None
        return _clean(v).strip("\n")[:MAX_SUGGESTION_CHARS]


class ReviewResult(BaseModel):
    summary: str = ""
    findings: list[Finding] = Field(default_factory=list)
    # Set when the reply could not be read as JSON: the model's text, kept as is.
    raw: Optional[str] = None


# What the model is asked to return. Every property is required and nullable
# ones use a type list, which is what OpenAI's strict structured outputs need.
REVIEW_JSON_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "findings"],
    "properties": {
        "summary": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["line", "end_line", "severity", "category", "title", "body", "suggestion"],
                "properties": {
                    "line": {"type": ["integer", "null"]},
                    "end_line": {"type": ["integer", "null"]},
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "title": {"type": "string"},
                    "body": {"type": "string"},
                    "suggestion": {"type": ["string", "null"]},
                },
            },
        },
    },
}

_FENCE = re.compile(r"^\s*```[a-zA-Z]*\s*\n(.*)\n\s*```\s*$", re.DOTALL)


def parse_review(text: str) -> ReviewResult:
    """
    Read the model's reply. Raises ReviewFormatError if it isn't a JSON object
    with a summary and a list of findings. A finding that is itself malformed is
    dropped rather than failing the review.
    """
    if not isinstance(text, str) or not text.strip():
        raise ReviewFormatError("empty reply")
    fenced = _FENCE.match(text)
    candidate = fenced.group(1) if fenced else text
    try:
        data = json.loads(candidate)
    except ValueError as e:
        raise ReviewFormatError(f"not JSON: {e}") from e
    if not isinstance(data, dict):
        raise ReviewFormatError("the reply is not a JSON object")
    summary, raw_findings = data.get("summary"), data.get("findings")
    if not isinstance(summary, str) or not isinstance(raw_findings, list):
        raise ReviewFormatError("the reply needs a text summary and a list of findings")

    findings = []
    for item in raw_findings:
        if len(findings) >= MAX_FINDINGS:
            break
        if not isinstance(item, dict):
            continue
        try:
            findings.append(Finding(**{k: item.get(k) for k in Finding.model_fields}))
        except ValidationError:
            continue
    return ReviewResult(summary=_clean(summary).strip()[:MAX_SUMMARY_CHARS], findings=findings)


def _fence_for(code: str) -> str:
    """A code fence longer than any run of backticks inside the code."""
    longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
    return "`" * max(3, longest + 1)


def render_finding(number: int, f: Finding) -> str:
    if f.line is None:
        where = "file"
    elif f.end_line and f.end_line != f.line:
        where = f"lines {f.line}-{f.end_line}"
    else:
        where = f"line {f.line}"
    parts = [f"### {number}. {f.title}", f"**{f.severity}** · {f.category} · {where}"]
    if f.body:
        parts.append(f.body)
    if f.suggestion is not None:
        fence = _fence_for(f.suggestion)
        parts.append(f"Suggested change:\n{fence}\n{f.suggestion}\n{fence}")
    return "\n\n".join(parts)


def render_markdown(result: ReviewResult) -> str:
    """The review as readable Markdown (what the CLI prints and `review` returns)."""
    if result.raw is not None:
        return result.raw
    parts = ["## Summary", result.summary or "_No summary._"]
    if result.findings:
        parts.append(f"## Findings ({len(result.findings)})")
        parts.extend(render_finding(i, f) for i, f in enumerate(result.findings, start=1))
    else:
        parts.append("No issues found.")
    return "\n\n".join(parts)
