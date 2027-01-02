"""A small client for the part of the GitHub API this app uses."""

import base64
import binascii
import re
from typing import Optional

import httpx

DEFAULT_API_URL = "https://api.github.com"
FILES_PER_PAGE = 100
MAX_PAGES = 30  # GitHub lists at most 3000 files for a pull request

_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")  # GitHub's rules for user and org names
_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_COMMIT = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_FILE_PATH = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
MAX_COMPARE_FILES = 300  # GitHub lists no more than this for a comparison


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


class GitHubForbidden(GitHubAuthError):
    """The token is valid but isn't allowed to do this (403), for example a permission the App wasn't given."""


class GitHubNotFound(GitHubError):
    pass


class GitHubInvalidRequest(GitHubError):
    """GitHub understood the request but refused its content (422), for example a comment on a line outside the diff."""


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
        self._check_target(repo, number)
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

    def compare(self, repo: str, base: str, head: str) -> dict:
        """
        What changed between two commits: {"status": ..., "files": [...]}.

        status is "ahead" when head simply adds commits on top of base. After a
        force-push or rebase it is "diverged" (or "behind"), and the files then
        describe something other than "what was pushed since base".

        GitHub lists at most MAX_COMPARE_FILES files. A full list may be cut short.
        """
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        if not (_COMMIT.match(base or "") and _COMMIT.match(head or "")):
            raise GitHubError("invalid commit id")
        data = self._get_json(f"/repos/{repo}/compare/{base}...{head}", params={"per_page": 1, "page": 1})
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        files = data.get("files")
        return {
            "status": data.get("status") if isinstance(data.get("status"), str) else "",
            "files": [f for f in files if isinstance(f, dict)] if isinstance(files, list) else [],
        }

    def file_text(self, repo: str, path: str, max_bytes: int = 64 * 1024) -> Optional[str]:
        """
        A text file from the repository's default branch, or None if it doesn't exist.

        Raises:
            GitHubError: the path is a directory, the file is too large, or it isn't UTF-8 text.
        """
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        if not _FILE_PATH.match(path) or ".." in path.split("/"):
            raise GitHubError("invalid file path")
        try:
            data = self._get_json(f"/repos/{repo}/contents/{path}", params={})
        except GitHubNotFound:
            return None
        if not isinstance(data, dict) or data.get("type") != "file":
            raise GitHubError(f"{path} is not a file")
        size = data.get("size")
        if isinstance(size, int) and size > max_bytes:
            raise GitHubError(f"{path} is too large")
        if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
            raise GitHubError(f"GitHub did not return the contents of {path}")
        try:
            raw = base64.b64decode(data["content"], validate=False)
            if len(raw) > max_bytes:
                raise GitHubError(f"{path} is too large")
            return raw.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as e:
            raise GitHubError(f"{path} is not a text file") from e

    def list_reviews(self, repo: str, number: int, max_pages: int = 3) -> list[dict]:
        """The pull request's reviews, oldest first (up to max_pages pages of 100)."""
        self._check_target(repo, number)
        reviews: list[dict] = []
        for page in range(1, max_pages + 1):
            items = self._get_json(
                f"/repos/{repo}/pulls/{number}/reviews", params={"per_page": FILES_PER_PAGE, "page": page}
            )
            if not isinstance(items, list):
                raise GitHubError("GitHub returned an unexpected answer")
            reviews.extend(i for i in items if isinstance(i, dict))
            if len(items) < FILES_PER_PAGE:
                break
        return reviews

    def create_review(self, repo: str, number: int, commit_id: str, body: str, comments: list[dict]) -> dict:
        """
        Post a review on a pull request: a body plus comments on lines of the diff.

        It is submitted as a plain comment, never as an approval or a request for
        changes. All of it is created in one request, or none of it.

        Raises:
            GitHubInvalidRequest: GitHub refused the content, usually because a
                comment points at a line that isn't part of the diff.
            GitHubForbidden: the token may not write to pull requests.
        """
        self._check_target(repo, number)
        payload = {"commit_id": commit_id, "event": "COMMENT", "body": body}
        if comments:
            payload["comments"] = comments
        return self._send_json("POST", f"/repos/{repo}/pulls/{number}/reviews", payload)

    # --- conversations on a pull request ---------------------------------------

    def pull_request(self, repo: str, number: int) -> dict:
        self._check_target(repo, number)
        data = self._get_json(f"/repos/{repo}/pulls/{number}", params={})
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        return data

    def review_comment(self, repo: str, comment_id: int) -> dict:
        """One comment on a line of a pull request's diff."""
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        self._check_id(comment_id)
        data = self._get_json(f"/repos/{repo}/pulls/comments/{comment_id}", params={})
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        return data

    def list_review_comments(self, repo: str, number: int, max_pages: int = 3) -> list[dict]:
        """Comments on lines of the pull request's diff, newest first."""
        self._check_target(repo, number)
        return self._list(f"/repos/{repo}/pulls/{number}/comments", max_pages,
                          {"sort": "created", "direction": "desc"})

    def list_issue_comments(self, repo: str, number: int, since: Optional[str] = None,
                            max_pages: int = 3) -> list[dict]:
        """Comments in the pull request's conversation, oldest first, optionally only those updated since a time."""
        self._check_target(repo, number)
        return self._list(f"/repos/{repo}/issues/{number}/comments", max_pages, {"since": since} if since else {})

    def create_issue_comment(self, repo: str, number: int, body: str) -> dict:
        self._check_target(repo, number)
        return self._send_json("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})

    def reply_to_review_comment(self, repo: str, number: int, comment_id: int, body: str) -> dict:
        """Reply in a line thread. comment_id is the thread's first comment."""
        self._check_target(repo, number)
        self._check_id(comment_id)
        return self._send_json("POST", f"/repos/{repo}/pulls/{number}/comments/{comment_id}/replies", {"body": body})

    def resolve_review_thread(self, repo: str, number: int, root_comment_id: int, max_pages: int = 5) -> bool:
        """
        Mark the thread that starts with this comment as resolved. Only GitHub's
        GraphQL API can. Returns False if no such thread was found.
        """
        self._check_target(repo, number)
        self._check_id(root_comment_id)
        owner, name = repo.split("/")
        query = (
            "query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor}"
            "nodes{id isResolved comments(first:1){nodes{databaseId}}}}}}}"
        )
        after = None
        for _ in range(max_pages):
            data = self._graphql(query, {"owner": owner, "name": name, "number": number, "after": after})
            try:
                threads = data["repository"]["pullRequest"]["reviewThreads"]
                for thread in threads["nodes"]:
                    first = thread["comments"]["nodes"]
                    if first and first[0]["databaseId"] == root_comment_id:
                        if not thread["isResolved"]:
                            self._graphql(
                                "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}",
                                {"id": thread["id"]},
                            )
                        return True
                if not threads["pageInfo"]["hasNextPage"]:
                    return False
                after = threads["pageInfo"]["endCursor"]
            except (KeyError, TypeError) as e:
                raise GitHubError("GitHub returned an unexpected answer") from e
        return False

    def _graphql(self, query: str, variables: dict) -> dict:
        answer = self._read(
            send(self._http, "POST", "/graphql", json={"query": query, "variables": variables}), ok=(200,)
        )
        if not isinstance(answer, dict) or answer.get("errors") or not isinstance(answer.get("data"), dict):
            errors = answer.get("errors") if isinstance(answer, dict) else None
            first = errors[0].get("message") if isinstance(errors, list) and errors and isinstance(errors[0], dict) else None
            raise GitHubError(f"GitHub refused the request: {first}" if first else "GitHub returned an unexpected answer")
        return answer["data"]

    def _list(self, path: str, max_pages: int, params: dict) -> list[dict]:
        found: list[dict] = []
        for page in range(1, max_pages + 1):
            items = self._get_json(path, params={**params, "per_page": FILES_PER_PAGE, "page": page})
            if not isinstance(items, list):
                raise GitHubError("GitHub returned an unexpected answer")
            found.extend(i for i in items if isinstance(i, dict))
            if len(items) < FILES_PER_PAGE:
                break
        return found

    @staticmethod
    def _check_id(comment_id: int) -> None:
        if not isinstance(comment_id, int) or isinstance(comment_id, bool) or comment_id < 1:
            raise GitHubError("invalid comment id")

    def create_check_run(self, repo: str, head_sha: str, name: str, conclusion: str, title: str, summary: str) -> dict:
        """Report a finished check on a commit. Needs the App's "Checks" write permission."""
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        payload = {
            "name": name,
            "head_sha": head_sha,
            "status": "completed",
            "conclusion": conclusion,
            "output": {"title": title, "summary": summary},
        }
        return self._send_json("POST", f"/repos/{repo}/check-runs", payload)

    @staticmethod
    def _check_target(repo: str, number: int) -> None:
        if not is_valid_repo_name(repo):
            raise GitHubError("invalid repository name")
        if not isinstance(number, int) or isinstance(number, bool) or number < 1:
            raise GitHubError("invalid pull request number")

    def _get_json(self, path: str, params: dict):
        return self._read(send(self._http, "GET", path, params=params), ok=(200,))

    def _send_json(self, method: str, path: str, payload: dict) -> dict:
        data = self._read(send(self._http, method, path, json=payload), ok=(200, 201))
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        return data

    def _read(self, response: httpx.Response, ok: tuple):
        status = response.status_code
        if status in ok:
            try:
                return response.json()
            except ValueError as e:
                raise GitHubError("GitHub returned an unreadable answer") from e
        if status == 401:
            raise GitHubAuthError(f"GitHub rejected the token (401). Check {self._credential}.")
        if is_rate_limited(response):
            raise GitHubRateLimited("GitHub is rate limiting this token")
        if status == 403:
            raise GitHubForbidden(
                "GitHub refused access (403). The token may lack access to this repository, "
                "or a permission this needs."
            )
        if status == 404:
            raise GitHubNotFound("GitHub says the pull request was not found, or the token cannot see it")
        if status == 422:
            raise GitHubInvalidRequest("GitHub refused the request's content (422)")
        if status >= 500:
            raise GitHubTransientError(f"GitHub had a problem ({status})")
        raise GitHubError(f"GitHub answered with an unexpected status ({status})")

    def close(self) -> None:
        self._http.close()
