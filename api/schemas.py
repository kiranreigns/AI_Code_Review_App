"""Pydantic models for request validation and response shapes."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.diff_parser import parse_diff

ChangesetStatus = Literal["pending", "running", "completed", "partial", "failed", "cancelled"]

MAX_FILES = 50
MAX_DIFF_CHARS = 200_000


class FileChangeIn(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    diff: str = Field(min_length=1, max_length=MAX_DIFF_CHARS)

    @field_validator("path")
    @classmethod
    def path_not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("path must not be blank")
        return v

    @field_validator("diff")
    @classmethod
    def diff_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("diff must not be blank")
        # Reject malformed input now rather than failing later in the background.
        try:
            parsed = parse_diff(v)
        except ValueError as e:
            raise ValueError(f"malformed diff: {e}") from e
        if len(parsed) != 1:
            raise ValueError(
                "diff must contain changes for exactly one file "
                f"(found {len(parsed)}); submit one entry per file"
            )
        return v


class ChangesetCreate(BaseModel):
    commit_message: Optional[str] = Field(default=None, max_length=10_000)
    files: list[FileChangeIn] = Field(min_length=1, max_length=MAX_FILES)

    @model_validator(mode="after")
    def paths_unique(self):
        paths = [f.path for f in self.files]
        dupes = sorted({p for p in paths if paths.count(p) > 1})
        if dupes:
            raise ValueError(f"duplicate file paths: {', '.join(dupes)}")
        return self


class FileReviewOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    path: str
    status: str
    review: Optional[str] = Field(default=None, validation_alias="review_text")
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
    commit_message: Optional[str] = None
    error: Optional[str] = None
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    files: list[FileReviewOut]


class ChangesetSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    status: str
    commit_message: Optional[str] = None
    created_at: Optional[datetime] = None
