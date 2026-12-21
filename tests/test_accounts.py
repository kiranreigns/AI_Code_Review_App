"""Signing in with GitHub, sessions, and the dashboard API, above all who can see what."""

import copy
import json
from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.accounts import authenticate_session, create_session, hash_token
from core.job_queue import utcnow
from db.models import (
    Base,
    Changeset,
    ChangesetFile,
    GitHubInstallation,
    Repository,
    RepositoryAccess,
    ReviewFinding,
    User,
    UserSession,
    WebhookEvent,
)
from services.github_oauth import GitHubOAuth
from tests.test_github_webhook import SECRET, SHA, sign

REDIRECT = "https://app.example.com/auth/callback"
STATE = "a" * 24

# Who can open what on GitHub. Alice and Carol are in the same organization (acme),
# but Carol can only open one of its repositories. Bob is somewhere else entirely.
ACME_WEB, ACME_API, BOB_SITE = 11, 12, 13
GRANTS = {
    "alice": {
        100: ("acme", "Organization", [(ACME_WEB, "acme/web", True), (ACME_API, "acme/api", False)]),
    },
    "bob": {200: ("bobco", "User", [(BOB_SITE, "bobco/site", True)])},
    "carol": {100: ("acme", "Organization", [(ACME_WEB, "acme/web", False)])},
}
IDS = {"alice": 1, "bob": 2, "carol": 3}


class FakeGitHub:
    """GitHub's OAuth and user endpoints. The code "code-alice" signs in alice, and so on."""

    def __init__(self):
        self.grants = copy.deepcopy(GRANTS)
        self.requests = []
        self.fail_with = None  # an httpx.Response to answer everything with

    def handler(self, request):
        self.requests.append(request)
        if self.fail_with is not None:
            return self.fail_with
        path = request.url.path
        if path == "/login/oauth/access_token":
            body = json.loads(request.content)
            assert body["client_secret"] == "the-secret" and body["redirect_uri"] == REDIRECT
            code = body["code"]
            if not code.startswith("code-"):
                return httpx.Response(200, json={"error": "bad_verification_code"})
            return httpx.Response(200, json={"access_token": "ghu_" + code[5:], "token_type": "bearer"})
        login = request.headers["authorization"].removeprefix("Bearer ghu_")
        if path == "/user":
            return httpx.Response(200, json={
                "id": IDS[login], "login": login, "name": login.title(), "avatar_url": f"https://a.test/{login}"
            })
        if path == "/user/installations":
            return httpx.Response(200, json={"installations": [
                {"id": i, "account": {"login": account, "type": kind}}
                for i, (account, kind, _) in self.grants[login].items()
            ]})
        if path.startswith("/user/installations/") and path.endswith("/repositories"):
            installation = int(path.split("/")[3])
            repos = self.grants[login][installation][2]
            page, size = int(request.url.params["page"]), int(request.url.params["per_page"])
            return httpx.Response(200, json={"repositories": [
                {"id": rid, "full_name": name, "private": True, "permissions": {"admin": admin, "push": True}}
                for rid, name, admin in repos[(page - 1) * size: page * size]
            ]})
        return httpx.Response(404)


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def make_oauth(github):
    return GitHubOAuth("client-id", "the-secret", REDIRECT, transport=httpx.MockTransport(github.handler))


@pytest.fixture
def client(sf, github):
    app = create_app(sf, embedded_worker=False, github_oauth=make_oauth(github), github_webhook_secret=SECRET)
    with TestClient(app) as c:
        yield c


def sign_in(client, who):
    r = client.post("/auth/github/exchange", json={"code": f"code-{who}"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


@pytest.fixture
def people(client):
    return {who: sign_in(client, who) for who in ("alice", "bob", "carol")}


def seed_review(sf, repo_name, pr=1, severities=(), status="completed", sha=SHA, received=None, **event_fields):
    """A finished review of a pull request in a repository. Returns the event id."""
    s = sf()
    repo = s.query(Repository).filter_by(full_name=repo_name).one()
    changeset = Changeset(title=f"{repo_name}#{pr}", status=status, created_at=datetime.now())
    s.add(changeset)
    s.flush()
    f = ChangesetFile(changeset_id=changeset.id, path="app.py", diff_text="@@ -1 +1 @@\n+x", status="completed",
                      summary="Looks mostly fine")
    s.add(f)
    s.flush()
    for i, severity in enumerate(severities, start=1):
        s.add(ReviewFinding(changeset_file_id=f.id, line=i, severity=severity, category="bug",
                            title=f"Problem {i}", body="Details", suggestion=None))
    event = WebhookEvent(
        delivery_id=f"d-{repo_name}-{pr}-{sha[:3]}-{len(severities)}-{status}", event="pull_request",
        action="opened", repo=repo_name, pr_number=pr, head_sha=sha, pr_title=f"PR {pr}", sender="octocat",
        status="fetched", changeset_id=changeset.id, installation_id=repo.installation_id,
        repository_id=repo.id, received_at=received or datetime.now(), review_status="posted",
        review_url=f"https://github.com/{repo_name}/pull/{pr}#r1", **event_fields,
    )
    s.add(event)
    s.commit()
    event_id = event.id
    s.close()
    return event_id


@pytest.fixture
def world(client, people, sf):
    """Everyone has signed in, so the installations and repositories exist. Each repository has a review."""
    ids = {}
    s = sf()
    for repo in s.query(Repository):
        ids[repo.full_name] = repo.id
    s.close()
    reviews = {
        "acme/web": seed_review(sf, "acme/web", severities=("critical", "minor", "minor")),
        "acme/api": seed_review(sf, "acme/api", severities=("major",)),
        "bobco/site": seed_review(sf, "bobco/site", severities=("nit",)),
    }
    return ids, reviews


# ---- signing in ----

def test_authorize_url_points_at_github_with_the_state(client, github):
    r = client.get("/auth/github/url", params={"state": STATE})
    assert r.status_code == 200
    url = httpx.URL(r.json()["url"])
    assert (url.host, url.path) == ("github.com", "/login/oauth/authorize")
    assert dict(url.params) == {"client_id": "client-id", "redirect_uri": REDIRECT, "state": STATE}


@pytest.mark.parametrize("state", ["short", "x" * 201, "has spaces in it......", "semi;colon;;;;;;;;;;"])
def test_authorize_url_rejects_a_weak_or_odd_state(client, state):
    assert client.get("/auth/github/url", params={"state": state}).status_code == 422


def test_sign_in_is_unavailable_when_not_configured(sf, monkeypatch):
    for name in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "GITHUB_OAUTH_REDIRECT_URI"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_app(sf, embedded_worker=False)) as c:
        assert c.get("/auth/github/url", params={"state": STATE}).status_code == 503
        assert c.post("/auth/github/exchange", json={"code": "x"}).status_code == 503


def test_partly_configured_sign_in_fails_at_startup(sf, monkeypatch):
    monkeypatch.setenv("GITHUB_CLIENT_ID", "abc")
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_OAUTH_REDIRECT_URI", raising=False)
    with pytest.raises(ValueError, match="GITHUB_CLIENT_SECRET"):
        create_app(sf, embedded_worker=False)


def test_exchange_creates_the_user_and_returns_a_session(client, sf):
    r = client.post("/auth/github/exchange", json={"code": "code-alice"})
    assert r.status_code == 200
    body = r.json()
    assert body["token"].startswith("crs_") and body["token_type"] == "bearer"
    assert body["user"] == {"id": 1, "login": "alice", "name": "Alice", "avatar_url": "https://a.test/alice"}
    expires = datetime.fromisoformat(body["expires_at"])
    assert timedelta(hours=23) < expires - utcnow() <= timedelta(hours=24)

    s = sf()
    user = s.query(User).one()
    assert (user.github_id, user.login) == (1, "alice")
    # Only a hash of the token is stored, and nothing of the GitHub token.
    session = s.query(UserSession).one()
    assert session.token_hash == hash_token(body["token"]) and body["token"] not in session.token_hash
    stored = " ".join(str(v) for row in (*s.query(User), *s.query(UserSession)) for v in vars(row).values())
    assert body["token"] not in stored and "ghu_" not in stored


def test_exchange_records_what_the_user_can_open(client, sf):
    sign_in(client, "alice")
    s = sf()
    access = {(a.repository_id, a.admin) for a in s.query(RepositoryAccess)}
    repos = {r.full_name: r for r in s.query(Repository)}
    assert access == {(repos["acme/web"].id, True), (repos["acme/api"].id, False)}
    installation = s.query(GitHubInstallation).one()
    assert (installation.installation_id, installation.account_login, installation.account_type,
            installation.status) == (100, "acme", "Organization", "active")


def test_signing_in_again_reuses_the_user(client, sf):
    sign_in(client, "alice")
    sign_in(client, "alice")
    s = sf()
    assert s.query(User).count() == 1
    assert s.query(UserSession).count() == 2
    assert s.query(RepositoryAccess).count() == 2


def test_a_wrong_code_is_refused(client):
    r = client.post("/auth/github/exchange", json={"code": "not-a-real-code"})
    assert r.status_code == 400
    assert "ghu_" not in r.text


@pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": "x" * 201}, {"code": 5}])
def test_an_invalid_exchange_body_is_refused(client, github, body):
    assert client.post("/auth/github/exchange", json=body).status_code == 422
    assert github.requests == []


def test_github_being_down_is_reported_as_unavailable(client, github):
    github.fail_with = httpx.Response(502)
    r = client.post("/auth/github/exchange", json={"code": "code-alice"})
    assert r.status_code == 503 and r.headers["retry-after"]


def test_github_rejecting_the_user_token_is_a_failed_sign_in(client, github):
    original = github.handler

    def handler(request):
        if request.url.path == "/user":
            return httpx.Response(401)
        return original(request)

    github.handler = handler
    oauth_client = client.app.state.github_oauth
    oauth_client._http = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    r = client.post("/auth/github/exchange", json={"code": "code-alice"})
    assert r.status_code == 400


def test_a_failed_sign_in_leaves_no_user_behind(client, github, sf):
    github.fail_with = httpx.Response(200, json={"error": "bad_verification_code"})
    client.post("/auth/github/exchange", json={"code": "code-alice"})
    s = sf()
    assert (s.query(User).count(), s.query(UserSession).count()) == (0, 0)


# ---- sessions ----

def test_me_returns_the_signed_in_user(client, people):
    r = client.get("/me", headers=people["alice"])
    assert r.status_code == 200 and r.json()["login"] == "alice"
    assert client.get("/me", headers=people["bob"]).json()["login"] == "bob"


@pytest.mark.parametrize("path", ["/me", "/accounts", "/accounts/1/repositories", "/repositories/1",
                                  "/repositories/1/reviews", "/reviews/1", "/accounts/1/usage"])
def test_every_dashboard_route_needs_a_session(client, people, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer crs_nonsense"}).status_code == 401
    assert client.get(path, headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.patch("/repositories/1", json={"auto_review": False}).status_code == 401


def test_an_api_key_is_not_a_session(client, sf):
    from core.api_keys import create_api_key
    s = sf()
    _, key = create_api_key(s, "ci")
    assert client.get("/me", headers={"X-API-Key": key}).status_code == 401
    assert client.get("/me", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_a_session_token_is_not_an_api_key(client, people):
    token = people["alice"]["Authorization"].removeprefix("Bearer ")
    assert client.get("/changesets", headers={"X-API-Key": token}).status_code == 401


def test_an_expired_session_is_refused(client, people, sf):
    s = sf()
    s.query(UserSession).update({UserSession.expires_at: utcnow() - timedelta(seconds=1)})
    s.commit()
    assert client.get("/me", headers=people["alice"]).status_code == 401


def test_a_session_works_until_it_expires(client, people, sf):
    s = sf()
    s.query(UserSession).update({UserSession.expires_at: utcnow() + timedelta(minutes=5)})
    s.commit()
    assert client.get("/me", headers=people["alice"]).status_code == 200


def test_logout_ends_only_that_session(client, github, sf):
    first = sign_in(client, "alice")
    second = sign_in(client, "alice")
    assert client.post("/auth/logout", headers=first).status_code == 204
    assert client.get("/me", headers=first).status_code == 401
    assert client.get("/me", headers=second).status_code == 200
    assert client.post("/auth/logout", headers=first).status_code == 401


def test_session_lifetime_is_configurable(sf, github):
    app = create_app(sf, embedded_worker=False, github_oauth=make_oauth(github), session_hours=2)
    with TestClient(app) as c:
        expires = datetime.fromisoformat(c.post("/auth/github/exchange", json={"code": "code-alice"}).json()["expires_at"])
    assert timedelta(hours=1) < expires - utcnow() <= timedelta(hours=2)


@pytest.mark.parametrize("hours", [0, -1, 721])
def test_a_silly_session_lifetime_is_refused(sf, hours):
    with pytest.raises(ValueError):
        create_app(sf, embedded_worker=False, session_hours=hours)


def test_last_used_is_not_written_on_every_request(sf):
    s = sf()
    user = User(github_id=9, login="x")
    s.add(user)
    s.flush()
    _, token = create_session(s, user)
    s.commit()
    before = s.query(UserSession).one().last_used_at
    assert authenticate_session(s, token) is not None
    assert s.query(UserSession).one().last_used_at == before
    s.query(UserSession).update({UserSession.last_used_at: before - timedelta(minutes=5)})
    s.commit()
    authenticate_session(s, token)
    assert s.query(UserSession).one().last_used_at > before - timedelta(minutes=1)


def test_overlong_tokens_are_refused_without_a_lookup(sf):
    assert authenticate_session(sf(), "crs_" + "x" * 500) is None
    assert authenticate_session(sf(), None) is None
    assert authenticate_session(sf(), "") is None


# ---- who sees what ----

def names(items, key="full_name"):
    return sorted(i[key] for i in items)


def test_accounts_lists_only_the_users_own(client, people, world):
    assert [(a["login"], a["repository_count"]) for a in client.get("/accounts", headers=people["alice"]).json()] \
        == [("acme", 2)]
    assert [(a["login"], a["repository_count"]) for a in client.get("/accounts", headers=people["bob"]).json()] \
        == [("bobco", 1)]
    # Carol is in the same organization but can open only one of its repositories.
    assert [(a["login"], a["repository_count"]) for a in client.get("/accounts", headers=people["carol"]).json()] \
        == [("acme", 1)]


def account_id(client, headers):
    return client.get("/accounts", headers=headers).json()[0]["id"]


def test_repositories_are_limited_to_what_the_user_can_open(client, people, world):
    acme = account_id(client, people["alice"])
    assert names(client.get(f"/accounts/{acme}/repositories", headers=people["alice"]).json()) \
        == ["acme/api", "acme/web"]
    assert names(client.get(f"/accounts/{acme}/repositories", headers=people["carol"]).json()) == ["acme/web"]


def test_repository_listing_reports_admin_rights_and_review_counts(client, people, world):
    acme = account_id(client, people["alice"])
    alice = {r["full_name"]: r for r in client.get(f"/accounts/{acme}/repositories", headers=people["alice"]).json()}
    assert (alice["acme/web"]["can_admin"], alice["acme/api"]["can_admin"]) == (True, False)
    assert (alice["acme/web"]["review_count"], alice["acme/web"]["auto_review"]) == (1, True)
    assert alice["acme/web"]["last_review_at"] is not None
    carol = client.get(f"/accounts/{acme}/repositories", headers=people["carol"]).json()
    assert carol[0]["can_admin"] is False


def test_someone_elses_account_looks_like_it_does_not_exist(client, people, world):
    bobco = account_id(client, people["bob"])
    for path in (f"/accounts/{bobco}/repositories", f"/accounts/{bobco}/usage"):
        assert client.get(path, headers=people["alice"]).status_code == 404
    assert client.get("/accounts/9999/repositories", headers=people["alice"]).status_code == 404


def test_someone_elses_repository_looks_like_it_does_not_exist(client, people, world):
    ids, reviews = world
    site = ids["bobco/site"]
    assert client.get(f"/repositories/{site}", headers=people["bob"]).status_code == 200
    for who in ("alice", "carol"):
        assert client.get(f"/repositories/{site}", headers=people[who]).status_code == 404
        assert client.get(f"/repositories/{site}/reviews", headers=people[who]).status_code == 404
        assert client.patch(f"/repositories/{site}", json={"auto_review": False}, headers=people[who]).status_code == 404
    assert client.get("/repositories/9999", headers=people["alice"]).status_code == 404


def test_someone_elses_review_looks_like_it_does_not_exist(client, people, world):
    _, reviews = world
    assert client.get(f"/reviews/{reviews['bobco/site']}", headers=people["bob"]).status_code == 200
    for who in ("alice", "carol"):
        r = client.get(f"/reviews/{reviews['bobco/site']}", headers=people[who])
        assert r.status_code == 404
        assert r.json() == client.get("/reviews/99999", headers=people[who]).json()


def test_a_repository_the_user_cannot_open_is_hidden_inside_a_shared_account(client, people, world):
    ids, reviews = world
    assert client.get(f"/repositories/{ids['acme/api']}", headers=people["alice"]).status_code == 200
    assert client.get(f"/repositories/{ids['acme/api']}", headers=people["carol"]).status_code == 404
    assert client.get(f"/repositories/{ids['acme/api']}/reviews", headers=people["carol"]).status_code == 404
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=people["carol"]).status_code == 404
    assert client.get(f"/reviews/{reviews['acme/web']}", headers=people["carol"]).status_code == 200


def test_usage_counts_only_what_the_user_can_see(client, people, world):
    acme = account_id(client, people["alice"])
    alice = client.get(f"/accounts/{acme}/usage", headers=people["alice"]).json()
    assert (alice["reviews"], alice["files_reviewed"]) == (2, 2)
    assert alice["findings"] == {"critical": 1, "major": 1, "minor": 2, "nit": 0}
    carol = client.get(f"/accounts/{acme}/usage", headers=people["carol"]).json()
    assert (carol["reviews"], carol["files_reviewed"]) == (1, 1)
    assert carol["findings"] == {"critical": 1, "major": 0, "minor": 2, "nit": 0}
    assert [r["full_name"] for r in carol["repositories"]] == ["acme/web"]


def test_usage_window(client, people, sf, world):
    seed_review(sf, "acme/web", pr=2, sha="b" * 40, received=datetime.now() - timedelta(days=40))
    acme = account_id(client, people["alice"])
    assert client.get(f"/accounts/{acme}/usage", headers=people["alice"]).json()["reviews"] == 2
    assert client.get(f"/accounts/{acme}/usage", params={"days": 60}, headers=people["alice"]).json()["reviews"] == 3
    assert client.get(f"/accounts/{acme}/usage", params={"days": 0}, headers=people["alice"]).status_code == 422


def test_reviews_without_a_repository_are_never_shown(client, people, world, sf):
    """Reviews from a webhook on a single repository have no installation, so nobody can see them."""
    s = sf()
    changeset = Changeset(title="x", status="completed", created_at=datetime.now())
    s.add(changeset)
    s.flush()
    event = WebhookEvent(delivery_id="orphan-delivery", event="pull_request", repo="acme/web", pr_number=5,
                         status="fetched", changeset_id=changeset.id, received_at=datetime.now())
    s.add(event)
    s.commit()
    assert client.get(f"/reviews/{event.id}", headers=people["alice"]).status_code == 404


def test_access_lost_on_github_is_lost_here_at_the_next_sign_in(client, people, world, github):
    ids, reviews = world
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=people["alice"]).status_code == 200
    github.grants["alice"] = {100: ("acme", "Organization", [(ACME_WEB, "acme/web", True)])}
    # Not yet: access is checked when someone signs in.
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=people["alice"]).status_code == 200
    fresh = sign_in(client, "alice")
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=fresh).status_code == 404
    assert client.get(f"/reviews/{reviews['acme/web']}", headers=fresh).status_code == 200
    # Another person's access is not touched.
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=people["bob"]).status_code == 404


def test_admin_rights_follow_github_at_the_next_sign_in(client, people, world, github):
    ids, _ = world
    github.grants["alice"][100][2][1] = (ACME_API, "acme/api", True)
    fresh = sign_in(client, "alice")
    assert client.patch(f"/repositories/{ids['acme/api']}", json={"auto_review": False}, headers=fresh).status_code == 200


def test_suspended_and_deleted_installations_show_nothing(client, people, world, sf):
    ids, reviews = world
    for status in ("suspended", "deleted"):
        s = sf()
        s.query(GitHubInstallation).filter_by(installation_id=100).update({"status": status})
        s.commit()
        assert client.get("/accounts", headers=people["alice"]).json() == []
        assert client.get(f"/reviews/{reviews['acme/web']}", headers=people["alice"]).status_code == 404
        s.query(GitHubInstallation).filter_by(installation_id=100).update({"status": "active"})
        s.commit()
    assert client.get(f"/reviews/{reviews['acme/web']}", headers=people["alice"]).status_code == 200


def test_signing_in_does_not_revive_a_suspended_installation(client, github, sf, people):
    s = sf()
    s.query(GitHubInstallation).filter_by(installation_id=100).update({"status": "suspended"})
    s.commit()
    fresh = sign_in(client, "alice")
    assert client.get("/accounts", headers=fresh).json() == []
    assert s.query(GitHubInstallation).filter_by(installation_id=100).one().status == "suspended"
    assert s.query(RepositoryAccess).filter_by(user_id=1).count() == 0  # none is recorded at all


def test_a_renamed_account_is_updated_at_sign_in(client, github, sf, people):
    github.grants["alice"] = {100: ("acme-inc", "Organization", [(ACME_WEB, "acme-inc/web", True)])}
    fresh = sign_in(client, "alice")
    assert [a["login"] for a in client.get("/accounts", headers=fresh).json()] == ["acme-inc"]
    assert sf().query(Repository).filter_by(github_id=ACME_WEB).one().full_name == "acme-inc/web"


def test_repositories_taken_away_from_the_app_are_hidden(client, people, world, sf):
    ids, reviews = world
    s = sf()
    s.query(Repository).filter_by(full_name="acme/api").update({"removed_at": datetime.now()})
    s.commit()
    assert client.get(f"/repositories/{ids['acme/api']}", headers=people["alice"]).status_code == 404
    assert client.get(f"/reviews/{reviews['acme/api']}", headers=people["alice"]).status_code == 404


# ---- reviews ----

def test_review_list_has_counts_and_is_newest_first(client, people, sf, world):
    ids, _ = world
    seed_review(sf, "acme/web", pr=2, sha="b" * 40, severities=("major",), status="failed")
    r = client.get(f"/repositories/{ids['acme/web']}/reviews", headers=people["alice"])
    assert r.status_code == 200
    items = r.json()
    assert [i["pr_number"] for i in items] == [2, 1]
    assert items[1]["findings"] == {"critical": 1, "major": 0, "minor": 2, "nit": 0}
    assert items[1]["status"] == "completed" and items[0]["status"] == "failed"
    assert items[1]["repository"] == "acme/web" and items[1]["review_status"] == "posted"
    assert items[1]["review_url"].startswith("https://github.com/acme/web/pull/1")


def test_review_list_filters_and_pages(client, people, sf, world):
    ids, _ = world
    for pr in range(2, 6):
        seed_review(sf, "acme/web", pr=pr, sha=f"{pr:040d}")
    base = f"/repositories/{ids['acme/web']}/reviews"
    assert [i["pr_number"] for i in client.get(base, params={"limit": 2}, headers=people["alice"]).json()] == [5, 4]
    assert [i["pr_number"] for i in client.get(base, params={"limit": 2, "offset": 2}, headers=people["alice"]).json()] == [3, 2]
    assert [i["pr_number"] for i in client.get(base, params={"pr_number": 3}, headers=people["alice"]).json()] == [3]
    assert client.get(base, params={"limit": 101}, headers=people["alice"]).status_code == 422


def test_a_review_that_failed_to_download_is_failed(client, people, sf, world):
    ids, _ = world
    seed_review(sf, "acme/web", pr=9, sha="c" * 40, status="pending", error="GitHub refused access")
    items = client.get(f"/repositories/{ids['acme/web']}/reviews", headers=people["alice"]).json()
    assert items[0]["pr_number"] == 9 and items[0]["error"] == "GitHub refused access"
    s = sf()
    s.query(WebhookEvent).filter_by(pr_number=9).update({"status": "failed"})
    s.commit()
    items = client.get(f"/repositories/{ids['acme/web']}/reviews", headers=people["alice"]).json()
    assert items[0]["status"] == "failed"


def test_review_detail_has_files_and_findings(client, people, world):
    _, reviews = world
    r = client.get(f"/reviews/{reviews['acme/web']}", headers=people["alice"])
    assert r.status_code == 200
    body = r.json()
    assert body["repository"] == "acme/web" and body["findings"]["critical"] == 1
    [f] = body["files"]
    assert (f["path"], f["status"], f["summary"]) == ("app.py", "completed", "Looks mostly fine")
    assert [x["title"] for x in f["findings"]] == ["Problem 1", "Problem 2", "Problem 3"]
    assert [x["severity"] for x in f["findings"]] == ["critical", "minor", "minor"]
    assert "diff_text" not in json.dumps(body) and "api_key_id" not in body


# ---- settings ----

def test_an_admin_can_turn_reviews_off_and_on(client, people, world, sf):
    ids, _ = world
    url = f"/repositories/{ids['acme/web']}"
    r = client.patch(url, json={"auto_review": False}, headers=people["alice"])
    assert r.status_code == 200 and r.json()["auto_review"] is False
    assert client.get(url, headers=people["alice"]).json()["auto_review"] is False
    assert sf().get(Repository, ids["acme/web"]).auto_review is False
    assert client.patch(url, json={"auto_review": True}, headers=people["alice"]).json()["auto_review"] is True


def test_a_user_without_admin_rights_cannot_change_settings(client, people, world, sf):
    ids, _ = world
    for who, repo in (("alice", "acme/api"), ("carol", "acme/web")):
        r = client.patch(f"/repositories/{ids[repo]}", json={"auto_review": False}, headers=people[who])
        assert r.status_code == 403
        assert sf().get(Repository, ids[repo]).auto_review is True


@pytest.mark.parametrize("body", [{}, {"auto_review": "maybe"}, {"auto_review": False, "full_name": "x/y"}])
def test_settings_changes_are_validated(client, people, world, body):
    ids, _ = world
    assert client.patch(f"/repositories/{ids['acme/web']}", json=body, headers=people["alice"]).status_code == 422


# ---- the webhook respects the setting ----

def deliver_pr(client, repo_id, repo_name, installation=100, number=3, sha=SHA, delivery="aaaa1111"):
    body = json.dumps({
        "action": "opened", "number": number,
        "pull_request": {"number": number, "title": "Fix", "draft": False, "head": {"sha": sha}},
        "repository": {"id": repo_id, "full_name": repo_name, "private": True},
        "installation": {"id": installation},
        "sender": {"login": "octocat"},
    }).encode()
    return client.post("/webhooks/github", content=body, headers={
        "x-hub-signature-256": sign(body), "x-github-event": "pull_request", "x-github-delivery": delivery,
        "content-type": "application/json",
    })


def test_a_review_made_for_an_installation_is_attached_to_its_repository(client, people, sf):
    r = deliver_pr(client, ACME_WEB, "acme/web")
    assert r.status_code == 202, r.text
    s = sf()
    event = s.query(WebhookEvent).one()
    assert event.repository_id == s.query(Repository).filter_by(full_name="acme/web").one().id
    web = event.repository_id
    r = client.get(f"/repositories/{web}/reviews", headers=people["alice"])
    assert [i["pr_number"] for i in r.json()] == [3]
    assert client.get(f"/repositories/{web}/reviews", headers=people["bob"]).status_code == 404


def test_pull_requests_are_not_reviewed_while_reviews_are_off(client, people, world, sf):
    ids, _ = world
    client.patch(f"/repositories/{ids['acme/web']}", json={"auto_review": False}, headers=people["alice"])
    before = sf().query(WebhookEvent).count()
    r = deliver_pr(client, ACME_WEB, "acme/web", delivery="bbbb2222")
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    assert "turned off" in r.json()["reason"]
    s = sf()
    assert s.query(WebhookEvent).count() == before and s.query(Changeset).count() == before

    client.patch(f"/repositories/{ids['acme/web']}", json={"auto_review": True}, headers=people["alice"])
    assert deliver_pr(client, ACME_WEB, "acme/web", delivery="cccc3333").status_code == 202


def test_turning_reviews_off_for_one_repository_leaves_others_alone(client, people, world):
    ids, _ = world
    client.patch(f"/repositories/{ids['acme/web']}", json={"auto_review": False}, headers=people["alice"])
    assert deliver_pr(client, ACME_API, "acme/api", delivery="dddd4444").status_code == 202


def test_a_new_repository_is_reviewed_by_default(client, sf):
    assert deliver_pr(client, 777, "acme/new", delivery="eeee5555").status_code == 202
    assert sf().query(Repository).filter_by(full_name="acme/new").one().auto_review is True


# ---- the sign-in client ----

def test_github_oauth_validates_its_settings():
    with pytest.raises(ValueError):
        GitHubOAuth("", "secret", REDIRECT)
    with pytest.raises(ValueError):
        GitHubOAuth("id", "", REDIRECT)
    with pytest.raises(ValueError):
        GitHubOAuth("id", "secret", "javascript:alert(1)")


def test_github_oauth_reads_every_page_of_repositories(github):
    github.grants["alice"] = {100: ("acme", "Organization", [(i, f"acme/r{i}", False) for i in range(1, 251)])}
    oauth = make_oauth(github)
    granted = oauth.granted_installations("ghu_alice")
    assert len(granted) == 1 and len(granted[0].repositories) == 250
    pages = [r.url.params["page"] for r in github.requests if r.url.path.endswith("/repositories")]
    assert pages == ["1", "2", "3"]


def test_github_oauth_skips_malformed_entries(github):
    def handler(request):
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": [
                {"id": 100, "account": {"login": "acme", "type": "Organization"}},
                {"id": "x", "account": {"login": "bad"}},
                {"id": 101, "account": {}},
                "nonsense",
            ]})
        return httpx.Response(200, json={"repositories": [
            {"id": 1, "full_name": "acme/ok", "permissions": {"admin": True}},
            {"id": 2, "full_name": "../../evil"},
            {"id": True, "full_name": "acme/bool"},
            {"id": 3, "full_name": "acme/noperms"},
            None,
        ]})

    oauth = GitHubOAuth("id", "secret", REDIRECT, transport=httpx.MockTransport(handler))
    [inst] = oauth.granted_installations("ghu_x")
    assert inst.installation_id == 100
    assert [(r.full_name, r.admin) for r in inst.repositories] == [("acme/ok", True), ("acme/noperms", False)]


def test_github_oauth_only_trusts_an_explicit_admin_permission(github):
    def handler(request):
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": [{"id": 1, "account": {"login": "a"}}]})
        return httpx.Response(200, json={"repositories": [
            {"id": 1, "full_name": "a/one", "permissions": {"admin": "yes"}},
            {"id": 2, "full_name": "a/two", "permissions": {"admin": 1}},
            {"id": 3, "full_name": "a/three", "permissions": {"push": True}},
        ]})

    oauth = GitHubOAuth("id", "secret", REDIRECT, transport=httpx.MockTransport(handler))
    assert [r.admin for r in oauth.granted_installations("t")[0].repositories] == [False, False, False]


def test_the_oauth_secret_is_never_in_an_authorize_url_or_error(client, github):
    url = client.get("/auth/github/url", params={"state": STATE}).json()["url"]
    assert "the-secret" not in url
    github.fail_with = httpx.Response(500, text="the-secret")
    r = client.post("/auth/github/exchange", json={"code": "code-alice"})
    assert "the-secret" not in r.text
