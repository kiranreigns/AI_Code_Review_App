"""Pydantic models for request validation and response shapes."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from core.changeset_validation import (  # noqa: F401  (re-exported for callers of api.schemas)
    MAX_AUTHOR_CHARS,
    MAX_COMMIT_MESSAGE_CHARS,
    MAX_DIFF_BYTES,
    MAX_FILES,
    MAX_PATH_CHARS,
    MAX_TITLE_CHARS,
    MAX_TOTAL_DIFF_BYTES,
    FileChangeIn,
    _clean_text,
    _plain_email,
    _strip_if_text,
    validate_file_path,
)

ChangesetStatus = Literal["pending", "running", "completed", "partial", "failed", "cancelled"]


class ChangesetCreate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=MAX_TITLE_CHARS)
    author: Optional[EmailStr] = Field(default=None, max_length=MAX_AUTHOR_CHARS)
    commit_message: Optional[str] = Field(default=None, max_length=MAX_COMMIT_MESSAGE_CHARS)
    files: list[FileChangeIn] = Field(min_length=1, max_length=MAX_FILES)

    @field_validator("title", mode="before")
    @classmethod
    def trim_title(cls, v):
        return _strip_if_text(v)

    @field_validator("author", mode="before")
    @classmethod
    def trim_author(cls, v):
        return _plain_email(v)

    @field_validator("title", "commit_message")
    @classmethod
    def text_is_clean(cls, v, info):
        return v if v is None else _clean_text(v, info.field_name.replace("_", " "))

    @model_validator(mode="after")
    def paths_unique(self):
        paths = [f.path for f in self.files]
        dupes = sorted({p for p in paths if paths.count(p) > 1})
        if dupes:
            raise ValueError(f"duplicate file paths: {', '.join(dupes)}")
        return self

    @model_validator(mode="after")
    def total_size_is_limited(self):
        total = sum(len(f.diff.encode("utf-8")) for f in self.files)
        if total > MAX_TOTAL_DIFF_BYTES:
            raise ValueError(
                f"the diffs together are too large ({total} bytes; the limit is {MAX_TOTAL_DIFF_BYTES})"
            )
        return self


class FindingOut(BaseModel):
    """One issue found in a file. `line` and `end_line` are line numbers in the new version of the file."""
    model_config = ConfigDict(from_attributes=True)

    line: Optional[int] = None  # null: the finding is about the file as a whole
    end_line: Optional[int] = None
    severity: Literal["critical", "major", "minor", "nit"]
    category: str
    title: str
    body: str
    suggestion: Optional[str] = None  # replacement code for line..end_line


class FileReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    status: str
    review: Optional[str] = Field(default=None, validation_alias="review_text")  # the whole review as Markdown
    summary: Optional[str] = None
    findings: list[FindingOut] = []
    error: Optional[str] = None


class ChangesetAccepted(BaseModel):
    """Returned right after submission, before any review has run."""
    id: int
    status: str
    file_count: int
    status_url: str


class ChangesetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str
    title: Optional[str] = None
    author: Optional[str] = None
    commit_message: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    files: list[FileReviewOut]


class ChangesetSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str
    title: Optional[str] = None
    commit_message: Optional[str] = None
    created_at: Optional[datetime] = None


class WebhookEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    delivery_id: str
    event: str
    action: Optional[str] = None
    repo: str
    pr_number: Optional[int] = None
    head_sha: Optional[str] = None
    base_sha: Optional[str] = None  # set when only the changes since this commit were reviewed
    pr_title: Optional[str] = None
    sender: Optional[str] = None
    status: str
    error: Optional[str] = None
    notes: Optional[str] = None
    changeset_id: Optional[int] = None
    received_at: Optional[datetime] = None
    # Posting the review to the pull request: null (not yet), posted, failed or skipped.
    review_status: Optional[str] = None
    review_error: Optional[str] = None
    review_url: Optional[str] = None
    posted_at: Optional[datetime] = None
