"""Authenticating as a GitHub App.

A GitHub App proves who it is with a short-lived JWT signed by its private key.
With that it asks GitHub for an *installation token*: a token that works only
for the repositories of one account that installed the App, and expires after
an hour. Those tokens are what the rest of the app uses to call the API.
"""

import os
import threading
import time
from datetime import datetime
from typing import Callable, Optional, TypeVar

import httpx
import jwt

from services.github_client import (
    DEFAULT_API_URL,
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbidden,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubTransientError,
    api_headers,
    is_rate_limited,
    send,
)

T = TypeVar("T")

JWT_LIFETIME_SECONDS = 9 * 60  # GitHub allows at most 10 minutes
CLOCK_DRIFT_SECONDS = 60  # issue the JWT slightly in the past, in case our clock runs fast
# Ask for a new installation token when the cached one has less than this left,
# so a token is never handed out just before it stops working.
TOKEN_REFRESH_MARGIN_SECONDS = 5 * 60


class GitHubApp:
    def __init__(
        self,
        app_id: str,
        private_key: str,
        base_url: str = DEFAULT_API_URL,
        timeout: float = 15.0,
        transport: Optional[httpx.BaseTransport] = None,
        clock: Callable[[], float] = time.time,
    ):
        """
        Raises:
            ValueError: if the app id or the private key can't be used.
        """
        app_id = str(app_id or "").strip()
        if not app_id:
            raise ValueError("GITHUB_APP_ID is required")
        if not private_key or not private_key.strip():
            raise ValueError("the GitHub App's private key is required")
        self.app_id = app_id
        self._private_key = private_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._transport = transport
        self._clock = clock
        self._tokens: dict[int, tuple[str, float]] = {}  # installation id -> (token, expiry)
        self._lock = threading.Lock()
        try:
            self.jwt()  # fail now, not on the first review
        except Exception as e:
            # The library's message can quote parts of the key, so it is not repeated.
            raise ValueError(
                "the GitHub App's private key could not be used. It must be the RSA key "
                "in PEM format that GitHub let you download (-----BEGIN RSA PRIVATE KEY-----)"
            ) from e

    def jwt(self) -> str:
        """A JWT that identifies the App itself. Only used to get installation tokens."""
        now = int(self._clock())
        claims = {"iat": now - CLOCK_DRIFT_SECONDS, "exp": now + JWT_LIFETIME_SECONDS, "iss": self.app_id}
        return jwt.encode(claims, self._private_key, algorithm="RS256")

    def installation_token(self, installation_id: int) -> str:
        """
        A token for one installation, reused until shortly before it expires.

        Raises:
            GitHubError: the App's credentials are wrong, or the installation is
                gone or suspended. Retrying won't help.
            GitHubTransientError: GitHub could not be reached or is rate limiting.
        """
        if not isinstance(installation_id, int) or isinstance(installation_id, bool) or installation_id < 1:
            raise GitHubError("invalid installation id")
        with self._lock:  # one request at a time, so parallel reviews share one token
            cached = self._tokens.get(installation_id)
            if cached and cached[1] - self._clock() > TOKEN_REFRESH_MARGIN_SECONDS:
                return cached[0]
            token, expires_at = self._request_token(installation_id)
            self._tokens[installation_id] = (token, expires_at)
            return token

    def forget_token(self, installation_id: int) -> None:
        """Drop a cached token, for example after GitHub rejected it."""
        with self._lock:
            self._tokens.pop(installation_id, None)

    def client_for(self, installation_id: int) -> GitHubClient:
        """An API client acting as one installation."""
        return GitHubClient(
            self.installation_token(installation_id),
            base_url=self._base_url,
            timeout=self._timeout,
            transport=self._transport,
            credential="the GitHub App's installation",
        )

    def call(self, installation_id: int, action: Callable[[GitHubClient], T]) -> T:
        """
        Run `action` with a client for the installation.

        A cached token can stop working before it expires (the installation's
        access changed). If GitHub rejects it, the action runs once more with a
        new token. A refusal for lack of permission (403) is not retried, since a
        new token would have the same permissions.
        """
        for attempt in (1, 2):
            client = self.client_for(installation_id)
            try:
                return action(client)
            except GitHubForbidden:
                raise
            except GitHubAuthError:
                self.forget_token(installation_id)
                if attempt == 2:
                    raise
            finally:
                client.close()

    def describe(self) -> dict:
        """Ask GitHub who this App is. Used to check that the credentials work."""
        response = self._call("GET", "/app")
        if response.status_code != 200:
            self._raise_for(response, "the App")
        return self._json_object(response)

    # --- internals -------------------------------------------------------------

    def _call(self, method: str, path: str) -> httpx.Response:
        with httpx.Client(
            base_url=self._base_url,
            headers=api_headers(self.jwt()),
            timeout=self._timeout,
            transport=self._transport,
            follow_redirects=False,
        ) as http:
            return send(http, method, path)

    def _request_token(self, installation_id: int) -> tuple[str, float]:
        response = self._call("POST", f"/app/installations/{installation_id}/access_tokens")
        if response.status_code != 201:
            self._raise_for(response, "the installation")
        data = self._json_object(response)
        token, expires = data.get("token"), data.get("expires_at")
        if not isinstance(token, str) or not token:
            raise GitHubError("GitHub returned no installation token")
        try:
            expires_at = datetime.fromisoformat(str(expires).replace("Z", "+00:00")).timestamp()
        except ValueError:
            expires_at = self._clock() + 10 * 60  # unknown, so assume a short life
        return token, expires_at

    @staticmethod
    def _json_object(response: httpx.Response) -> dict:
        try:
            data = response.json()
        except ValueError as e:
            raise GitHubError("GitHub returned an unreadable answer") from e
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        return data

    @staticmethod
    def _raise_for(response: httpx.Response, what: str):
        status = response.status_code
        if status == 401:
            raise GitHubAuthError(
                "GitHub rejected the App's credentials (401). Check GITHUB_APP_ID and the private key, "
                "and that this machine's clock is right."
            )
        if is_rate_limited(response):
            raise GitHubRateLimited("GitHub is rate limiting the App")
        if status == 403:
            raise GitHubAuthError(f"GitHub refused access to {what} (403). The installation may be suspended.")
        if status == 404:
            raise GitHubNotFound(f"GitHub says {what} was not found. The App may have been uninstalled.")
        if status >= 500:
            raise GitHubTransientError(f"GitHub had a problem ({status})")
        raise GitHubError(f"GitHub answered with an unexpected status ({status})")


def load_private_key() -> str:
    """
    The App's private key from GITHUB_APP_PRIVATE_KEY (the PEM text; "\\n" may be
    written literally, for .env files) or GITHUB_APP_PRIVATE_KEY_PATH (a file).

    Raises:
        ValueError: if neither is set or the file can't be read.
    """
    inline = os.getenv("GITHUB_APP_PRIVATE_KEY", "").strip()
    if inline:
        return inline.replace("\\n", "\n")
    path = os.getenv("GITHUB_APP_PRIVATE_KEY_PATH", "").strip()
    if not path:
        raise ValueError("GITHUB_APP_ID is set, so GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_PATH is needed too")
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError as e:
        raise ValueError(f"could not read GITHUB_APP_PRIVATE_KEY_PATH ({type(e).__name__})") from e


def build_app_from_env() -> Optional[GitHubApp]:
    """The App described by the environment, or None if GITHUB_APP_ID isn't set."""
    app_id = os.getenv("GITHUB_APP_ID", "").strip()
    if not app_id:
        return None
    return GitHubApp(app_id, load_private_key(), base_url=os.getenv("GITHUB_API_URL") or DEFAULT_API_URL)
