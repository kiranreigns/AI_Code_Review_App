"""Checking and reading GitHub webhook deliveries."""

import hashlib
import hmac
import re
from typing import Optional

from pydantic import BaseModel, Field, field_validator

from services.github_client import is_valid_repo_name

MIN_SECRET_CHARS = 16
REVIEWED_ACTIONS = ("opened", "synchronize", "reopened", "ready_for_review")
INSTALLATION_EVENTS = ("installation", "installation_repositories")
COMMENT_EVENTS = ("issue_comment", "pull_request_review_comment")
MAX_LISTED_REPOSITORIES = 5000  # far above what GitHub sends in one delivery

_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_DELIVERY = re.compile(r"^[A-Za-z0-9-]{8,64}$")


def verify_signature(secret: str, body: bytes, header: Optional[str]) -> bool:
    """
    Check GitHub's ``X-Hub-Signature-256`` header against the raw request body.

    The signature is an HMAC-SHA256 of the exact bytes GitHub sent, so the body
    must not be parsed and re-serialised first. The comparison is constant-time,
    so it can't be used to guess the signature one character at a time.
    """
    if not secret or not header:
        return False
    scheme, _, supplied = header.partition("=")
    if scheme != "sha256" or len(supplied) != 64:
        return False
    try:
        supplied_bytes = supplied.encode("ascii")
    except UnicodeEncodeError:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest().encode("ascii")
    return hmac.compare_digest(expected, supplied_bytes)


def valid_delivery_id(value: Optional[str]) -> bool:
    return bool(value) and bool(_DELIVERY.match(value))


def one_line(text: str, limit: int) -> str:
    """Make untrusted text safe to store and to put in a prompt: one line, no control characters."""
    cleaned = "".join(" " if c.isspace() else c for c in text if c.isprintable() or c.isspace())
    return " ".join(cleaned.split())[:limit]


class _User(BaseModel):
    login: str = Field(max_length=100)


class _Head(BaseModel):
    sha: str

    @field_validator("sha")
    @classmethod
    def sha_looks_right(cls, v: str) -> str:
        if not _SHA.match(v):
            raise ValueError("not a commit id")
        return v


class _PullRequest(BaseModel):
    number: int = Field(gt=0)
    title: str = ""
    draft: bool = False
    head: _Head


class _Repository(BaseModel):
    full_name: str
    id: Optional[int] = Field(default=None, gt=0)
    private: Optional[bool] = None

    @field_validator("full_name")
    @classmethod
    def name_looks_right(cls, v: str) -> str:
        if not is_valid_repo_name(v):
            raise ValueError("not a repository name")
        return v


class PullRequestPayload(BaseModel):
    """The parts of a pull_request delivery this app uses. Everything else is ignored."""
    action: str
    pull_request: _PullRequest
    repository: _Repository
    sender: Optional[_User] = None
    installation: Optional["_InstallationRef"] = None  # present when a GitHub App sent the delivery


class _InstallationRef(BaseModel):
    id: int = Field(gt=0)


class _Account(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    type: Optional[str] = Field(default=None, max_length=30)


class _Installation(BaseModel):
    id: int = Field(gt=0)
    account: _Account


class _ListedRepository(BaseModel):
    """A repository as listed in installation events."""
    id: int = Field(gt=0)
    full_name: str
    private: Optional[bool] = None

    @field_validator("full_name")
    @classmethod
    def name_looks_right(cls, v: str) -> str:
        if not is_valid_repo_name(v):
            raise ValueError("not a repository name")
        return v


class InstallationPayload(BaseModel):
    """An `installation` or `installation_repositories` delivery from a GitHub App."""
    action: str
    installation: _Installation
    repositories: list[_ListedRepository] = Field(default_factory=list, max_length=MAX_LISTED_REPOSITORIES)
    repositories_added: list[_ListedRepository] = Field(default_factory=list, max_length=MAX_LISTED_REPOSITORIES)
    repositories_removed: list[_ListedRepository] = Field(default_factory=list, max_length=MAX_LISTED_REPOSITORIES)


PullRequestPayload.model_rebuild()


class _CommentUser(BaseModel):
    login: str = Field(min_length=1, max_length=100)
    type: Optional[str] = Field(default=None, max_length=30)  # "Bot" for apps


class _Comment(BaseModel):
    id: int = Field(gt=0)
    body: str = ""
    user: _CommentUser
    author_association: Optional[str] = Field(default=None, max_length=40)
    # Line comments only:
    in_reply_to_id: Optional[int] = Field(default=None, gt=0)
    path: Optional[str] = Field(default=None, max_length=1000)
    line: Optional[int] = None
    original_line: Optional[int] = None
    diff_hunk: Optional[str] = None

    @field_validator("body", mode="before")
    @classmethod
    def body_text(cls, v):
        return v if isinstance(v, str) else ""


class _Issue(BaseModel):
    number: int = Field(gt=0)
    user: Optional[_CommentUser] = None
    pull_request: Optional[dict] = None  # present when the "issue" is a pull request


class _CommentedPullRequest(BaseModel):
    number: int = Field(gt=0)
    user: Optional[_CommentUser] = None


class CommentPayload(BaseModel):
    """An `issue_comment` or `pull_request_review_comment` delivery. Everything else is ignored."""
    action: str
    comment: _Comment
    repository: _Repository
    installation: Optional[_InstallationRef] = None
    issue: Optional[_Issue] = None  # issue_comment
    pull_request: Optional[_CommentedPullRequest] = None  # pull_request_review_comment


def repo_allowed(full_name: str, patterns: list[str]) -> bool:
    """Is the repository covered by the allow list? An empty list allows everything."""
    if not patterns:
        return True
    name = full_name.lower()
    owner = name.split("/", 1)[0]
    return any(p == name or p == f"{owner}/*" for p in patterns)


def parse_allowed_repos(raw: str) -> list[str]:
    """Parse 'owner/repo, other/*' into lower-case patterns. Raises ValueError on a bad entry."""
    patterns = []
    for part in raw.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if not re.match(r"^[a-z0-9_.-]+/([a-z0-9_.-]+|\*)$", part):
            raise ValueError(f"invalid GITHUB_ALLOWED_REPOS entry: {part!r} (use owner/repo or owner/*)")
        patterns.append(part)
    return patterns
