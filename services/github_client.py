"""A small client for the part of the GitHub API this app uses."""

import re
from typing import Optional

import httpx

DEFAULT_API_URL = "https://api.github.com"
FILES_PER_PAGE = 100
MAX_PAGES = 30  # GitHub lists at most 3000 files for a pull request

_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")  # GitHub's rules for user and org names
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")


def is_valid_repo_name(full_name) -> bool:
    """'owner/name' as GitHub allows it. Rejects '..' and anything else that could change the URL."""
    if not isinstance(full_name, str) or full_name.count("/") != 1:
        return False
    owner, name = full_name.split("/")
    return bool(_OWNER.match(owner)) and bool(_REPO_NAME.match(name)) and name not in (".", "..")


class GitHubError(Exception):
    """A problem retrying won't fix: a bad token, a missing pull request, an unexpected answer."""


class GitHubAuthError(GitHubError):
    pass


class GitHubNotFound(GitHubError):
    pass


class GitHubTransientError(Exception):
    """A problem that may pass: a timeout, a 5xx, a rate limit. Deliberately not a GitHubError."""


class GitHubRateLimited(GitHubTransientError):
    pass


def api_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "ai-code-review-app",
    }


def send(http: httpx.Client, method: str, path: str, **kwargs) -> httpx.Response:
    """Send a request, turning network failures into GitHubTransientError."""
    try:
        return http.request(method, path, **kwargs)
    except httpx.TimeoutException as e:
        raise GitHubTransientError("GitHub did not answer in time") from e
    except httpx.TransportError as e:
        raise GitHubTransientError(f"could not reach GitHub ({type(e).__name__})") from e


def is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429 or (
        response.status_code == 403
        and (response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers)
    )


class GitHubClient:
    def __init__(
        self,
        token: str,
        base_url: str = DEFAULT_API_URL,
        timeout: float = 15.0,
        transport: Optional[httpx.BaseTransport] = None,
        credential: str = "GITHUB_TOKEN",
    ):
        """
        Args:
            credential: What to name in error messages when GitHub rejects the
                token: GITHUB_TOKEN, or the GitHub App's installation.
        """
        if not token or not token.strip():
            raise ValueError("a GitHub token is required")
        self._credential = credential
        # The token is only ever sent in this header, and never put in a message or a log.
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers=api_headers(token),
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
        )

    def pull_request_files(self, repo: str, number: int) -> list[dict]:
        """
        List the files changed by a pull request, with their patches.

        A file's ``patch`` is missing when GitHub has none to give (a binary file,
        a pure rename, or a diff too large to include).

        Raises:
            GitHubError: for problems that retrying won't fix.
            GitHubTransientError: for timeouts, 5xx answers and rate limits.
        """
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise GitHubError("invalid pull request number")

        files: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            items = self._get_json(
                f"/repos/{repo}/pulls/{number}/files",
                params={"per_page": FILES_PER_PAGE, "page": page},
            )
            if not isinstance(items, list):
                raise GitHubError("GitHub returned an unexpected answer")
            files.extend(i for i in items if isinstance(i, dict))
            if len(items) < FILES_PER_PAGE:
                break
        return files

    def _get_json(self, path: str, params: dict):
        response = send(self._http, "GET", path, params=params)

        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as e:
                raise GitHubError("GitHub returned an unreadable answer") from e
        if status == 401:
            raise GitHubAuthError(f"GitHub rejected the token (401). Check {self._credential}.")
        if is_rate_limited(response):
            raise GitHubRateLimited("GitHub is rate limiting this token")
        if status == 403:
            raise GitHubAuthError("GitHub refused access (403). The token may lack access to this repository.")
        if status == 404:
            raise GitHubNotFound("GitHub says the pull request was not found, or the token cannot see it")
        if status >= 500:
            raise GitHubTransientError(f"GitHub had a problem ({status})")
        raise GitHubError(f"GitHub answered with an unexpected status ({status})")

    def close(self) -> None:
        self._http.close()
