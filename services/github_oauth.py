"""Signing in with GitHub: the OAuth code exchange and the lookups made with the user's token.

The GitHub App acts for a user here (a "user access token"). The token is used
while the person signs in, to learn who they are and which repositories they can
open, and is then dropped. It is never stored or logged.
"""

import logging
import os
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote, urlencode, urlsplit

import httpx

from services.github_client import (
    DEFAULT_API_URL,
    GitHubAuthError,
    GitHubError,
    GitHubTransientError,
    api_headers,
    is_rate_limited,
    is_valid_repo_name,
    send,
    GitHubRateLimited,
)

logger = logging.getLogger(__name__)

DEFAULT_WEB_URL = "https://github.com"
PER_PAGE = 100
MAX_PAGES = 30  # at most 3000 repositories per installation
MAX_INSTALLATIONS = 200


@dataclass
class GrantedRepository:
    github_id: int
    full_name: str
    private: Optional[bool]
    admin: bool


@dataclass
class GrantedInstallation:
    installation_id: int
    account_login: str
    account_type: Optional[str]
    account_id: Optional[int] = None
    account_avatar: Optional[str] = None
    repositories: list[GrantedRepository] = field(default_factory=list)


@dataclass
class GitHubProfile:
    github_id: int
    login: str
    name: Optional[str]
    avatar_url: Optional[str]


class GitHubOAuth:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        api_url: str = DEFAULT_API_URL,
        web_url: str = DEFAULT_WEB_URL,
        timeout: float = 15.0,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        if not client_id or not client_secret:
            raise ValueError("a GitHub client id and secret are required")
        if urlsplit(redirect_uri).scheme not in ("http", "https"):
            raise ValueError("the OAuth redirect URI must be an http(s) URL")
        self._client_id = client_id.strip()
        self._client_secret = client_secret.strip()
        self.redirect_uri = redirect_uri
        self._web_url = web_url.rstrip("/")
        self._http = httpx.Client(
            base_url=api_url.rstrip("/"), timeout=timeout, transport=transport, follow_redirects=False
        )

    def authorize_url(self, state: str) -> str:
        """Where to send the browser so the person can approve the sign-in."""
        query = urlencode({"client_id": self._client_id, "redirect_uri": self.redirect_uri, "state": state})
        return f"{self._web_url}/login/oauth/authorize?{query}"

    def exchange_code(self, code: str) -> str:
        """Trade the one-time code GitHub gave the browser for a user token."""
        response = send(
            self._http, "POST", f"{self._web_url}/login/oauth/access_token",
            json={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "code": code,
                "redirect_uri": self.redirect_uri,
            },
            headers={"Accept": "application/json", "User-Agent": "ai-code-review-app"},
        )
        if response.status_code >= 500:
            raise GitHubTransientError(f"GitHub had a problem ({response.status_code})")
        try:
            data = response.json()
        except ValueError as e:
            raise GitHubError("GitHub returned an unreadable answer") from e
        token = data.get("access_token") if isinstance(data, dict) else None
        if response.status_code != 200 or not isinstance(token, str) or not token:
            # GitHub answers 200 with {"error": "bad_verification_code"} for a wrong or used code.
            # Say nothing more specific: the cause is the code, and the caller should start over.
            raise GitHubAuthError("GitHub did not accept the sign-in code")
        return token

    def profile(self, token: str) -> GitHubProfile:
        data = self._get(token, "/user")
        github_id, login = data.get("id"), data.get("login")
        if not _is_id(github_id) or not isinstance(login, str) or not login:
            raise GitHubError("GitHub returned an unexpected profile")
        return GitHubProfile(
            github_id=github_id,
            login=login[:100],
            name=_text(data.get("name"), 200),
            avatar_url=_text(data.get("avatar_url"), 500),
        )

    def organizations(self, token: str, login: str) -> list[dict]:
        """
        The person's organizations, as far as GitHub shows them: what their token reveals, plus
        their public memberships. It only makes a list more helpful, so a failure gives fewer
        entries rather than stopping the sign-in.
        """
        found: dict[int, dict] = {}
        for path in ("/user/orgs", f"/users/{quote(login, safe='')}/orgs"):
            try:
                items = self._get_json(token, path, {"per_page": PER_PAGE})
            except (GitHubError, GitHubTransientError) as e:
                logger.info("Could not list organizations from %s: %s", path.split("/")[1], type(e).__name__)
                continue
            for item in items if isinstance(items, list) else []:
                if isinstance(item, dict) and _is_id(item.get("id")) and _text(item.get("login"), 100):
                    found[item["id"]] = {
                        "id": item["id"], "login": item["login"][:100], "avatar_url": _text(item.get("avatar_url"), 500),
                    }
        return list(found.values())

    def granted_installations(self, token: str) -> list[GrantedInstallation]:
        """The installations of this App the person can use, with the repositories they can open in each."""
        granted = []
        for item in self._pages(token, "/user/installations", "installations")[:MAX_INSTALLATIONS]:
            account = item.get("account") if isinstance(item, dict) else None
            installation_id = item.get("id") if isinstance(item, dict) else None
            if not _is_id(installation_id) or not isinstance(account, dict) or not account.get("login"):
                continue
            repos = []
            for r in self._pages(token, f"/user/installations/{installation_id}/repositories", "repositories"):
                if not isinstance(r, dict) or not _is_id(r.get("id")) or not is_valid_repo_name(r.get("full_name")):
                    continue
                permissions = r.get("permissions")
                repos.append(GrantedRepository(
                    github_id=r["id"],
                    full_name=r["full_name"],
                    private=r.get("private") if isinstance(r.get("private"), bool) else None,
                    admin=isinstance(permissions, dict) and permissions.get("admin") is True,
                ))
            granted.append(GrantedInstallation(
                installation_id=installation_id,
                account_login=str(account["login"])[:100],
                account_type=_text(account.get("type"), 30),
                account_id=account["id"] if _is_id(account.get("id")) else None,
                account_avatar=_text(account.get("avatar_url"), 500),
                repositories=repos,
            ))
        return granted

    def _pages(self, token: str, path: str, key: str) -> list:
        items = []
        for page in range(1, MAX_PAGES + 1):
            data = self._get(token, path, {"per_page": PER_PAGE, "page": page})
            batch = data.get(key)
            if not isinstance(batch, list):
                raise GitHubError("GitHub returned an unexpected answer")
            items.extend(batch)
            if len(batch) < PER_PAGE:
                break
        return items

    def _get(self, token: str, path: str, params: Optional[dict] = None) -> dict:
        data = self._get_json(token, path, params)
        if not isinstance(data, dict):
            raise GitHubError("GitHub returned an unexpected answer")
        return data

    def _get_json(self, token: str, path: str, params: Optional[dict] = None):
        response = send(self._http, "GET", path, params=params, headers=api_headers(token))
        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as e:
                raise GitHubError("GitHub returned an unreadable answer") from e
        if status in (401, 403) and not is_rate_limited(response):
            raise GitHubAuthError("GitHub rejected the user's token")
        if is_rate_limited(response):
            raise GitHubRateLimited("GitHub is rate limiting this request")
        if status >= 500:
            raise GitHubTransientError(f"GitHub had a problem ({status})")
        raise GitHubError(f"GitHub answered with an unexpected status ({status})")

    def close(self) -> None:
        self._http.close()


def _is_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _text(value, limit: int) -> Optional[str]:
    return value[:limit] if isinstance(value, str) and value else None


def build_oauth_from_env() -> Optional[GitHubOAuth]:
    """A sign-in client from GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET and GITHUB_OAUTH_REDIRECT_URI, or None if they aren't all set."""
    client_id = os.getenv("GITHUB_CLIENT_ID", "").strip()
    secret = os.getenv("GITHUB_CLIENT_SECRET", "").strip()
    redirect = os.getenv("GITHUB_OAUTH_REDIRECT_URI", "").strip()
    if not (client_id or secret or redirect):
        return None
    if not (client_id and secret and redirect):
        raise ValueError(
            "Sign-in needs all of GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET and GITHUB_OAUTH_REDIRECT_URI"
        )
    return GitHubOAuth(client_id, secret, redirect, api_url=os.getenv("GITHUB_API_URL", DEFAULT_API_URL))
