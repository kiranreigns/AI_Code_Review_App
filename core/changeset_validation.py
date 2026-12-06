"""Rules for what a submitted file change may contain. Shared by the API and the GitHub pipeline."""

import re

from pydantic import BaseModel, Field, field_validator

from core.diff_parser import parse_diff

MAX_FILES = 50
MAX_TITLE_CHARS = 200
MAX_AUTHOR_CHARS = 254  # the longest an email address can be
MAX_PATH_CHARS = 500
MAX_COMMIT_MESSAGE_CHARS = 10_000
MAX_DIFF_BYTES = 50 * 1024  # per file
MAX_TOTAL_DIFF_BYTES = 10 * MAX_DIFF_BYTES  # per request

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def _strip_if_text(value):
    """Trim surrounding whitespace before the length checks run, so padding can't hide a blank."""
    return value.strip() if isinstance(value, str) else value


def _clean_text(value: str, name: str) -> str:
    """
    Refuse text the database or the JSON response can't safely carry: NUL bytes
    (Postgres rejects them) and lone surrogates (they can't be encoded as UTF-8).
    """
    if "\x00" in value:
        raise ValueError(f"{name} must not contain null bytes")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError(f"{name} must be valid UTF-8 text") from e
    return value


def _plain_email(value):
    """Trim, and refuse the 'Name <address>' form that email parsers quietly accept."""
    value = _strip_if_text(value)
    if isinstance(value, str) and any(c in value for c in "<>") or (
        isinstance(value, str) and any(c.isspace() for c in value)
    ):
        raise ValueError("author must be a plain email address like dev@example.com")
    return value


def validate_file_path(path: str) -> str:
    """
    Accept only a plain relative path with forward slashes, like ``src/app.py``.

    The path is never used to open a file, so this is defence in depth: it keeps
    ``..``, absolute paths and odd characters out of the database, the review
    prompt and anything that might one day join it to a directory. Control
    characters (newlines especially) are refused so a path can't smuggle extra
    lines into the prompt or the logs.
    """
    path = _clean_text(path.strip(), "path")
    if not path:
        raise ValueError("path must not be blank")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError("path must not contain control characters")
    if "\\" in path:
        raise ValueError("path must use forward slashes")
    if path.startswith("/") or _WINDOWS_DRIVE.match(path):
        raise ValueError("path must be relative, not absolute")
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("path must not contain '.', '..' or empty segments")
    return path


class FileChangeIn(BaseModel):
    path: str = Field(min_length=1, max_length=MAX_PATH_CHARS)
    diff: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def path_is_safe(cls, v: str) -> str:
        return validate_file_path(v)

    @field_validator("diff")
    @classmethod
    def diff_is_valid(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("diff must not be blank")
        size = len(_clean_text(v, "diff").encode("utf-8"))
        if size > MAX_DIFF_BYTES:
            raise ValueError(f"diff is too large ({size} bytes; the limit is {MAX_DIFF_BYTES})")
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
