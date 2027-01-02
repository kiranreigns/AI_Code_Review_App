"""Choosing where to install the App: which accounts are offered, and where each one leads."""

import httpx
import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from db.models import GitHubInstallation, User
from services.github_client import GitHubAuthError, GitHubTransientError
from tests.test_accounts import SECRET, FakeGitHub, make_oauth, sf, sign_in  # noqa: F401

ACME = {"id": 900, "login": "acme", "avatar_url": "https://a.test/acme"}
NEWCO = {"id": 901, "login": "newco", "avatar_url": None}


class GitHubWithOrgs(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.private = httpx.Response(200, json=[])
        self.public = httpx.Response(200, json=[])

    def handler(self, request):
        path = request.url.path
        if path == "/user/orgs":
            return self.private
        if path.startswith("/users/") and path.endswith("/orgs"):
            return self.public
        return super().handler(request)


class App:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def describe(self):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def github():
    return GitHubWithOrgs()


def client_for(sf, github, slug="my-app", app=None):  # noqa: F811
    return TestClient(create_app(
        sf, embedded_worker=False, github_oauth=make_oauth(github), github_webhook_secret=SECRET,
        github_app_slug=slug, github_app=app,
    ))


def targets(client, headers):
    r = client.get("/installation-targets", headers=headers)
    assert r.status_code == 200, r.text
    return [(t["github_id"], t["login"], t["type"], t["installed"]) for t in r.json()]


def url(client, headers, target=None):
    return client.get("/installation-targets/url", params={"target": target} if target else {}, headers=headers)


def test_offers_the_person_and_every_organization_github_shows(sf, github):  # noqa: F811
    github.private = httpx.Response(200, json=[NEWCO])
    github.public = httpx.Response(200, json=[ACME, NEWCO])
    with client_for(sf, github) as c:
        assert targets(c, sign_in(c, "alice")) == [
            (1, "alice", "User", False), (900, "acme", "Organization", True), (901, "newco", "Organization", False),
        ]


@pytest.mark.parametrize("answer", [
    httpx.Response(403), httpx.Response(500), httpx.Response(200, text="nope"),
    httpx.Response(200, json={"not": "a list"}), httpx.Response(200, json=[None, {"id": "x"}, {"id": 5}]),
])
def test_signing_in_works_when_organizations_cannot_be_listed(sf, github, answer):  # noqa: F811
    github.private = github.public = answer
    with client_for(sf, github) as c:
        assert targets(c, sign_in(c, "alice")) == [(1, "alice", "User", False)]


def test_an_organization_known_only_from_its_installation_is_offered(sf, github):  # noqa: F811
    original = github.handler

    def handler(request):
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": [
                {"id": 100, "account": {"login": "acme", "type": "Organization", "id": 900}}]})
        return original(request)

    github.handler = handler
    with client_for(sf, github) as c:
        assert targets(c, sign_in(c, "alice"))[1:] == [(900, "acme", "Organization", True)]


def test_leaving_an_organization_removes_it_at_the_next_sign_in(sf, github):  # noqa: F811
    github.private = httpx.Response(200, json=[NEWCO])
    with client_for(sf, github) as c:
        sign_in(c, "alice")
        github.private = httpx.Response(200, json=[])
        assert [t[1] for t in targets(c, sign_in(c, "alice"))] == ["alice"]


def test_someone_who_signed_in_before_organizations_were_kept(sf, github):  # noqa: F811
    with client_for(sf, github) as c:
        headers = sign_in(c, "alice")
        with sf() as db:
            db.query(User).update({User.organizations: None})
            db.commit()
        assert targets(c, headers) == [(1, "alice", "User", False)]


def test_each_account_leads_to_the_right_page(sf, github):  # noqa: F811
    github.private = httpx.Response(200, json=[ACME, NEWCO])
    with client_for(sf, github) as c:
        alice, carol = sign_in(c, "alice"), sign_in(c, "carol")
        bob = sign_in(c, "bob")
        new = "https://github.com/apps/my-app/installations/new"
        assert url(c, alice).json() == {"url": new}
        assert url(c, alice, 901).json() == {"url": f"{new}/permissions?suggested_target_id=901"}
        # Installed already: the page that changes its repositories, for someone who may change them.
        assert url(c, alice, 900).json() == {"url": "https://github.com/organizations/acme/settings/installations/100"}
        assert url(c, carol, 900).json() == {"url": f"{new}/permissions?suggested_target_id=900"}
        assert url(c, bob, 2).json() == {"url": f"{new}/permissions?suggested_target_id=2"}


def test_a_personal_installation_leads_to_its_own_settings(sf, github):  # noqa: F811
    github.grants["bob"] = {200: ("Bob", "User", [(13, "bob/site", True)])}
    with client_for(sf, github) as c:
        bob = sign_in(c, "bob")
        assert targets(c, bob) == [(2, "bob", "User", True)]
        assert url(c, bob, 2).json() == {"url": "https://github.com/settings/installations/200"}


def test_a_removed_installation_can_be_installed_again(sf, github):  # noqa: F811
    github.private = httpx.Response(200, json=[ACME])
    with client_for(sf, github) as c:
        alice = sign_in(c, "alice")
        with sf() as db:
            db.query(GitHubInstallation).update({GitHubInstallation.status: "deleted"})
            db.commit()
        assert targets(c, alice)[1] == (900, "acme", "Organization", False)
        assert "suggested_target_id=900" in url(c, alice, 900).json()["url"]


def test_only_offered_accounts_are_accepted(sf, github):  # noqa: F811
    with client_for(sf, github) as c:
        alice = sign_in(c, "alice")
        assert url(c, alice, 901).status_code == 404
        assert c.get("/installation-targets/url", params={"target": "1;x"}, headers=alice).status_code == 422


def test_both_need_a_session(sf, github):  # noqa: F811
    with client_for(sf, github) as c:
        assert c.get("/installation-targets").status_code == 401
        assert c.get("/installation-targets/url").status_code == 401


def test_the_app_name_is_asked_from_github_once(sf, github):  # noqa: F811
    app = App({"slug": "Found-App"})
    with client_for(sf, github, slug="", app=app) as c:
        alice = sign_in(c, "alice")
        for _ in range(2):
            assert url(c, alice).json() == {"url": "https://github.com/apps/found-app/installations/new"}
        assert app.calls == 1


@pytest.mark.parametrize("answer", [GitHubAuthError("no"), GitHubTransientError("down"), {}, {"slug": "a/../b"}, {"slug": 5}])
def test_an_unknown_app_name_is_a_clear_error(sf, github, answer):  # noqa: F811
    with client_for(sf, github, slug="", app=App(answer)) as c:
        r = url(c, sign_in(c, "alice"))
        assert r.status_code == 503 and "GITHUB_APP_SLUG" in r.json()["detail"]


def test_without_an_app_it_is_a_clear_error(sf, github, monkeypatch):  # noqa: F811
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    with client_for(sf, github, slug="") as c:
        assert url(c, sign_in(c, "alice")).status_code == 503
