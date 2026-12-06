from datetime import datetime, timezone

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import cli
from api.main import create_app
from core import github_installations
from core.api_keys import create_api_key, revoke_api_key
from core.github_installations import link_installation, upsert_installation, upsert_repository
from core.github_pipeline import GitHubPreparer, build_preparer_from_env
from core.worker import Worker
from db.models import ApiKey, Base, Changeset, GitHubInstallation, Job, Repository, WebhookEvent
from services.github_app import GitHubApp, build_app_from_env, load_private_key
from services.github_client import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubTransientError,
)
from tests.test_github_webhook import LLM, PATCH, SECRET, count, deliver, one, pr_payload

INSTALLATION = 4242
NOW = 1_800_000_000.0


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()
    return pem, key.public_key()


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


class FakeGitHubApp:
    """GitHub's side of App authentication: hands out numbered installation tokens and serves PR files."""

    def __init__(self, token_answer=None, files_answers=None, lifetime=3600, clock=None):
        self.requests = []
        self.token_requests = []
        self.files_tokens = []  # the bearer token of each files request
        self.token_answer = token_answer
        self.files_answers = list(files_answers or [])
        self.lifetime = lifetime
        self.clock = clock or Clock()

    def handler(self, request):
        self.requests.append(request)
        path = request.url.path
        if path.startswith("/app/installations/") and request.method == "POST":
            self.token_requests.append(request)
            if self.token_answer is not None:
                if isinstance(self.token_answer, Exception):
                    raise self.token_answer
                return self.token_answer
            expires = self.clock() + self.lifetime
            stamp = datetime.fromtimestamp(expires, timezone.utc)
            return httpx.Response(201, json={
                "token": f"ghs_token_{len(self.token_requests)}",
                "expires_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            })
        if path == "/app":
            return httpx.Response(200, json={"id": 99, "slug": "my-review-app", "name": "My Review App"})
        if "/pulls/" in path:
            self.files_tokens.append(request.headers["authorization"].removeprefix("Bearer "))
            answer = self.files_answers.pop(0) if self.files_answers else [{"filename": "a.py", "patch": PATCH}]
            return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)
        return httpx.Response(404)

    def app(self, pem, **kw):
        return GitHubApp("99", pem, base_url="https://api.test", transport=httpx.MockTransport(self.handler),
                         clock=self.clock, **kw)


# --- the App's own identity (JWT) ----------------------------------------------------

def test_the_jwt_is_signed_with_the_private_key_and_short_lived(keypair):
    pem, public = keypair
    app = GitHubApp("99", pem, clock=Clock())
    claims = jwt.decode(app.jwt(), public, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})
    assert claims["iss"] == "99"
    assert claims["iat"] == NOW - 60  # backdated, in case our clock runs fast
    assert claims["exp"] - NOW <= 600  # GitHub's maximum is ten minutes
    assert claims["exp"] > NOW


@pytest.mark.parametrize("app_id", ["", "  ", None])
def test_an_app_id_is_required(keypair, app_id):
    with pytest.raises(ValueError, match="GITHUB_APP_ID"):
        GitHubApp(app_id, keypair[0])


@pytest.mark.parametrize("key", ["", "   ", "not a key", "-----BEGIN RSA PRIVATE KEY-----\nAAAA\n-----END RSA PRIVATE KEY-----"])
def test_an_unusable_private_key_is_refused_without_repeating_it(key):
    with pytest.raises(ValueError) as e:
        GitHubApp("99", key)
    assert "private key" in str(e.value) and "AAAA" not in str(e.value) and "not a key" not in str(e.value)


# --- installation tokens ---------------------------------------------------------------

def test_a_token_is_requested_with_the_jwt(keypair):
    pem, public = keypair
    github = FakeGitHubApp()
    assert github.app(pem).installation_token(INSTALLATION) == "ghs_token_1"
    (request,) = github.token_requests
    assert request.url.path == f"/app/installations/{INSTALLATION}/access_tokens"
    bearer = request.headers["authorization"].removeprefix("Bearer ")
    assert jwt.decode(bearer, public, algorithms=["RS256"], options={"verify_exp": False, "verify_iat": False})["iss"] == "99"
    assert request.headers["x-github-api-version"] == "2022-11-28"


def test_a_token_is_reused_until_shortly_before_it_expires(keypair):
    clock = Clock()
    github = FakeGitHubApp(clock=clock)
    app = github.app(keypair[0])
    assert app.installation_token(INSTALLATION) == "ghs_token_1"
    clock.now += 3600 - 301  # just over five minutes left
    assert app.installation_token(INSTALLATION) == "ghs_token_1"
    clock.now += 2  # just under five minutes left
    assert app.installation_token(INSTALLATION) == "ghs_token_2"
    assert len(github.token_requests) == 2


def test_each_installation_has_its_own_token(keypair):
    github = FakeGitHubApp()
    app = github.app(keypair[0])
    assert app.installation_token(1) != app.installation_token(2)
    assert app.installation_token(1) == "ghs_token_1" and len(github.token_requests) == 2


def test_a_forgotten_token_is_requested_again(keypair):
    github = FakeGitHubApp()
    app = github.app(keypair[0])
    app.installation_token(INSTALLATION)
    app.forget_token(INSTALLATION)
    app.forget_token(555)  # unknown ids are fine
    assert app.installation_token(INSTALLATION) == "ghs_token_2"


@pytest.mark.parametrize("installation_id", [0, -1, "42", None, True, 1.5])
def test_an_invalid_installation_id_never_reaches_github(keypair, installation_id):
    github = FakeGitHubApp()
    with pytest.raises(GitHubError):
        github.app(keypair[0]).installation_token(installation_id)
    assert github.requests == []


@pytest.mark.parametrize("answer, expected", [
    (httpx.Response(401), GitHubAuthError),
    (httpx.Response(403), GitHubAuthError),
    (httpx.Response(404), GitHubNotFound),
    (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), GitHubRateLimited),
    (httpx.Response(429), GitHubRateLimited),
    (httpx.Response(500), GitHubTransientError),
    (httpx.Response(422), GitHubError),
    (httpx.Response(200, json={"token": "t"}), GitHubError),  # only 201 is a new token
    (httpx.Response(201, text="not json"), GitHubError),
    (httpx.Response(201, json=["a list"]), GitHubError),
    (httpx.Response(201, json={"expires_at": "2030-01-01T00:00:00Z"}), GitHubError),
    (httpx.Response(201, json={"token": ""}), GitHubError),
    (httpx.ConnectTimeout("slow"), GitHubTransientError),
    (httpx.ConnectError("down"), GitHubTransientError),
])
def test_token_request_failures_are_sorted_into_permanent_and_transient(keypair, answer, expected):
    app = FakeGitHubApp(token_answer=answer).app(keypair[0])
    with pytest.raises(expected) as e:
        app.installation_token(INSTALLATION)
    assert type(e.value) is expected or expected in (GitHubError, GitHubTransientError)
    if expected in (GitHubTransientError, GitHubRateLimited):
        assert not isinstance(e.value, GitHubError)  # so the queue retries instead of failing the review


def test_a_failed_request_is_not_cached(keypair):
    github = FakeGitHubApp(token_answer=httpx.Response(500))
    app = github.app(keypair[0])
    with pytest.raises(GitHubTransientError):
        app.installation_token(INSTALLATION)
    github.token_answer = None
    assert app.installation_token(INSTALLATION) == "ghs_token_2"


def test_a_token_without_a_readable_expiry_is_given_a_short_life(keypair):
    clock = Clock()
    github = FakeGitHubApp(token_answer=httpx.Response(201, json={"token": "t1", "expires_at": "soon"}), clock=clock)
    app = github.app(keypair[0])
    assert app.installation_token(INSTALLATION) == "t1"
    clock.now += 4 * 60
    assert app.installation_token(INSTALLATION) == "t1" and len(github.token_requests) == 1
    clock.now += 2 * 60
    app.installation_token(INSTALLATION)
    assert len(github.token_requests) == 2


def test_the_installation_client_sends_the_installation_token(keypair):
    github = FakeGitHubApp()
    client = github.app(keypair[0]).client_for(INSTALLATION)
    assert isinstance(client, GitHubClient)
    assert client.pull_request_files("octo/app", 7) == [{"filename": "a.py", "patch": PATCH}]
    assert github.files_tokens == ["ghs_token_1"]


def test_a_rejected_installation_token_is_not_blamed_on_github_token(keypair):
    github = FakeGitHubApp(files_answers=[httpx.Response(401)])
    with pytest.raises(GitHubAuthError) as e:
        github.app(keypair[0]).client_for(INSTALLATION).pull_request_files("octo/app", 7)
    assert "GITHUB_TOKEN" not in str(e.value) and "installation" in str(e.value)


def test_describe_asks_github_who_the_app_is(keypair):
    assert FakeGitHubApp().app(keypair[0]).describe()["slug"] == "my-review-app"


# --- settings from the environment --------------------------------------------------------

@pytest.fixture
def no_app_env(monkeypatch):
    for name in ("GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_PRIVATE_KEY_PATH", "GITHUB_TOKEN", "GITHUB_API_URL"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_no_app_id_means_no_app(no_app_env):
    assert build_app_from_env() is None
    preparer = build_preparer_from_env()
    assert preparer.app is None and preparer.client is None


def test_the_key_can_be_given_inline_with_escaped_newlines(no_app_env, keypair):
    no_app_env.setenv("GITHUB_APP_ID", "99")
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY", keypair[0].replace("\n", "\\n"))
    assert load_private_key() == keypair[0]
    assert build_app_from_env().app_id == "99"


def test_the_key_can_be_read_from_a_file(no_app_env, keypair, tmp_path):
    path = tmp_path / "app.pem"
    path.write_text(keypair[0])
    no_app_env.setenv("GITHUB_APP_ID", "99")
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(path))
    assert build_preparer_from_env().app.app_id == "99"


def test_an_app_id_without_a_key_is_an_error(no_app_env, tmp_path):
    no_app_env.setenv("GITHUB_APP_ID", "99")
    with pytest.raises(ValueError, match="GITHUB_APP_PRIVATE_KEY"):
        build_app_from_env()
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY_PATH", str(tmp_path / "missing.pem"))
    with pytest.raises(ValueError, match="could not read"):
        build_app_from_env()


def test_both_the_app_and_a_token_can_be_configured(no_app_env, keypair):
    no_app_env.setenv("GITHUB_APP_ID", "99")
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY", keypair[0])
    no_app_env.setenv("GITHUB_TOKEN", "ghp_x")
    preparer = build_preparer_from_env()
    assert preparer.app is not None and preparer.client is not None


# --- installation events ----------------------------------------------------------------------

@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def new_key(sf, name="reader"):
    s = sf()
    row, key = create_api_key(s, name)
    key_id = row.id
    s.close()
    return key_id, key


def make_client(sf, **kwargs):
    options = dict(embedded_worker=False, github_webhook_secret=SECRET)
    options.update(kwargs)
    return TestClient(create_app(sf, lambda: LLM(), **options))


@pytest.fixture
def client(sf):
    """An API with the webhook secret but no default owner key: a pure GitHub App setup."""
    with make_client(sf) as c:
        yield c


def repo_item(repo_id=1, name="octo/app", private=False):
    return {"id": repo_id, "full_name": name, "private": private}


def installation_payload(action="created", installation_id=INSTALLATION, login="octo", account_type="Organization", **lists):
    return {"action": action, "installation": {"id": installation_id, "account": {"login": login, "type": account_type}},
            "sender": {"login": "octocat"}, **lists}


def app_pr(installation_id=INSTALLATION, repo_id=1, **kw):
    payload = pr_payload(**kw)
    payload["installation"] = {"id": installation_id}
    payload["repository"]["id"] = repo_id
    return payload


def link(sf, github_installation_id, key_id):
    s = sf()
    moved = link_installation(s, github_installations.get_installation(s, github_installation_id), s.get(ApiKey, key_id))
    s.commit()
    s.close()
    return moved


def installations(sf):
    s = sf()
    try:
        return [(i.installation_id, i.account_login, i.account_type, i.status) for i in s.query(GitHubInstallation)]
    finally:
        s.close()


def repos(sf):
    s = sf()
    try:
        return [(r.github_id, r.full_name, r.removed_at is None) for r in s.query(Repository).order_by(Repository.github_id)]
    finally:
        s.close()


def test_installing_the_app_records_the_account_and_its_repositories(client, sf):
    r = deliver(client, installation_payload(repositories=[repo_item(1, "octo/app"), repo_item(2, "octo/lib", True)]),
                event="installation")
    assert r.status_code == 200 and r.json() == {"status": "ok", "installation": "active"}
    assert installations(sf) == [(INSTALLATION, "octo", "Organization", "active")]
    assert repos(sf) == [(1, "octo/app", True), (2, "octo/lib", True)]


def test_installation_events_need_a_valid_signature(client, sf):
    r = deliver(client, installation_payload(), event="installation", signature="sha256=" + "0" * 64)
    assert r.status_code == 401 and installations(sf) == []


def test_a_repeated_created_event_changes_nothing(client, sf):
    for _ in range(2):
        deliver(client, installation_payload(repositories=[repo_item()]), event="installation")
    assert len(installations(sf)) == 1 and len(repos(sf)) == 1


def test_uninstalling_marks_the_installation_and_its_repositories(client, sf):
    deliver(client, installation_payload(repositories=[repo_item()]), event="installation")
    r = deliver(client, installation_payload("deleted"), event="installation")
    assert r.json()["installation"] == "deleted"
    assert installations(sf)[0][3] == "deleted" and repos(sf) == [(1, "octo/app", False)]


def test_suspending_and_unsuspending(client, sf):
    deliver(client, installation_payload(), event="installation")
    assert deliver(client, installation_payload("suspend"), event="installation").json()["installation"] == "suspended"
    assert installations(sf)[0][3] == "suspended"
    deliver(client, installation_payload("unsuspend"), event="installation")
    assert installations(sf)[0][3] == "active"


def test_an_event_for_an_installation_never_seen_before_still_records_it(client, sf):
    deliver(client, installation_payload("suspend"), event="installation")
    assert installations(sf) == [(INSTALLATION, "octo", "Organization", "suspended")]


def test_other_installation_actions_are_ignored(client, sf):
    r = deliver(client, installation_payload("new_permissions_accepted"), event="installation")
    assert r.status_code == 200 and r.json()["status"] == "ignored" and installations(sf) == []
    r = deliver(client, installation_payload("renamed"), event="installation_repositories")
    assert r.json()["status"] == "ignored" and installations(sf) == []


def test_repositories_can_be_added_and_removed_later(client, sf):
    deliver(client, installation_payload(repositories=[repo_item(1, "octo/app")]), event="installation")
    deliver(client, installation_payload("added", repositories_added=[repo_item(2, "octo/lib")]),
            event="installation_repositories")
    assert repos(sf) == [(1, "octo/app", True), (2, "octo/lib", True)]
    deliver(client, installation_payload("removed", repositories_removed=[repo_item(1, "octo/app")]),
            event="installation_repositories")
    assert repos(sf) == [(1, "octo/app", False), (2, "octo/lib", True)]
    deliver(client, installation_payload("added", repositories_added=[repo_item(1, "octo/app")]),
            event="installation_repositories")
    assert repos(sf) == [(1, "octo/app", True), (2, "octo/lib", True)]


def test_removing_repositories_only_touches_that_installation(client, sf):
    deliver(client, installation_payload(repositories=[repo_item(1, "octo/app")]), event="installation")
    deliver(client, installation_payload(installation_id=7, login="other", repositories=[repo_item(2, "other/x")]),
            event="installation")
    deliver(client, installation_payload("removed", repositories_removed=[repo_item(2, "other/x")]),
            event="installation_repositories")  # octo's installation names another account's repository
    assert repos(sf) == [(1, "octo/app", True), (2, "other/x", True)]


def test_a_renamed_repository_keeps_one_row(client, sf):
    deliver(client, installation_payload(repositories=[repo_item(1, "octo/old-name")]), event="installation")
    deliver(client, installation_payload("added", repositories_added=[repo_item(1, "octo/new-name")]),
            event="installation_repositories")
    assert repos(sf) == [(1, "octo/new-name", True)]


@pytest.mark.parametrize("payload", [
    {"action": "created"},
    {"action": "created", "installation": {"id": 0, "account": {"login": "octo"}}},
    {"action": "created", "installation": {"id": "abc", "account": {"login": "octo"}}},
    {"action": "created", "installation": {"id": 5}},
    {"action": "created", "installation": {"id": 5, "account": {"login": ""}}},
    {"action": "created", "installation": {"id": 5, "account": {"login": "octo"}},
     "repositories": [{"id": 1, "full_name": "../etc"}]},
    {"action": "created", "installation": {"id": 5, "account": {"login": "octo"}}, "repositories": [{"full_name": "a/b"}]},
])
def test_malformed_installation_payloads_are_refused(client, sf, payload):
    assert deliver(client, payload, event="installation").status_code == 400
    assert installations(sf) == [] and repos(sf) == []


def test_an_installation_payload_that_is_not_json_is_refused(client):
    assert deliver(client, body=b"action=created", event="installation").status_code == 400


# --- pull requests from an installation ----------------------------------------------------------

def test_a_pull_request_from_an_installation_is_queued_without_any_api_key(client, sf):
    deliver(client, installation_payload(repositories=[repo_item()]), event="installation")
    r = deliver(client, app_pr())
    assert r.status_code == 202, r.text
    event = one(sf, WebhookEvent)
    s = sf()
    assert s.get(GitHubInstallation, event.installation_id).installation_id == INSTALLATION
    s.close()
    assert event.api_key_id is None and one(sf, Changeset).api_key_id is None
    assert count(sf, Job) == 1


def test_a_missed_install_event_is_made_up_for_by_the_pull_request(client, sf):
    assert deliver(client, app_pr(repo_id=31)).status_code == 202
    assert installations(sf) == [(INSTALLATION, "octo", None, "active")]
    assert repos(sf) == [(31, "octo/app", True)]


def test_a_pull_request_reactivates_an_installation_marked_deleted(client, sf):
    deliver(client, installation_payload("deleted"), event="installation")
    assert deliver(client, app_pr()).status_code == 202
    assert installations(sf)[0][3] == "active"


def test_the_account_type_survives_a_pull_request(client, sf):
    deliver(client, installation_payload(), event="installation")
    deliver(client, app_pr())
    assert installations(sf) == [(INSTALLATION, "octo", "Organization", "active")]


def test_reviews_belong_to_the_key_linked_to_the_installation(sf):
    default_id, _ = new_key(sf, "default")
    linked_id, linked_key = new_key(sf, "octo-team")
    with make_client(sf, webhook_key_id=default_id) as c:
        deliver(c, installation_payload(), event="installation")
        link(sf, INSTALLATION, linked_id)
        cs_id = deliver(c, app_pr()).json()["changeset_id"]
        assert one(sf, Changeset).api_key_id == linked_id
        assert c.get(f"/changesets/{cs_id}", headers={"X-API-Key": linked_key}).status_code == 200
        assert len(c.get("/webhooks/github/events", headers={"X-API-Key": linked_key}).json()) == 1


def test_without_a_linked_key_the_default_key_owns_the_review(sf):
    default_id, _ = new_key(sf, "default")
    with make_client(sf, webhook_key_id=default_id) as c:
        assert deliver(c, app_pr()).status_code == 202
    assert one(sf, Changeset).api_key_id == default_id and one(sf, WebhookEvent).api_key_id == default_id


def test_a_revoked_linked_key_falls_back_to_the_default_key(sf):
    default_id, _ = new_key(sf, "default")
    linked_id, _ = new_key(sf, "octo-team")
    with make_client(sf, webhook_key_id=default_id) as c:
        deliver(c, installation_payload(), event="installation")
        link(sf, INSTALLATION, linked_id)
        s = sf()
        revoke_api_key(s, linked_id)
        s.close()
        assert deliver(c, app_pr()).status_code == 202
    assert one(sf, Changeset).api_key_id == default_id


def test_with_every_key_revoked_an_installation_is_still_reviewed(sf):
    default_id, _ = new_key(sf, "default")
    s = sf()
    revoke_api_key(s, default_id)
    s.close()
    with make_client(sf, webhook_key_id=default_id) as c:
        assert deliver(c, app_pr()).status_code == 202
    assert one(sf, Changeset).api_key_id is None


def test_a_delivery_without_an_installation_still_needs_the_default_key(client, sf):
    assert deliver(client, pr_payload()).status_code == 503
    assert count(sf, WebhookEvent) == 0 and installations(sf) == []


def test_linking_hands_over_reviews_that_had_no_owner(client, sf):
    cs_id = deliver(client, app_pr()).json()["changeset_id"]
    deliver(client, app_pr(installation_id=7, repo="other/x", repo_id=2))  # another installation's review
    key_id, key = new_key(sf)
    assert client.get(f"/changesets/{cs_id}", headers={"X-API-Key": key}).status_code == 404
    assert link(sf, INSTALLATION, key_id) == 1
    assert client.get(f"/changesets/{cs_id}", headers={"X-API-Key": key}).status_code == 200
    listed = client.get("/changesets", headers={"X-API-Key": key}).json()
    assert [c["id"] for c in listed] == [cs_id]  # and not the other installation's


def test_linking_does_not_take_reviews_from_another_key(sf):
    default_id, _ = new_key(sf, "default")
    other_id, _ = new_key(sf, "other")
    with make_client(sf, webhook_key_id=default_id) as c:
        deliver(c, app_pr())
    assert link(sf, INSTALLATION, other_id) == 0
    assert one(sf, Changeset).api_key_id == default_id


def test_each_installation_has_its_own_limit_on_unfinished_reviews(sf):
    with make_client(sf, max_active_per_key=2) as c:
        assert deliver(c, app_pr(number=1, sha="1" * 40)).status_code == 202
        assert deliver(c, app_pr(number=2, sha="2" * 40)).status_code == 202
        full = deliver(c, app_pr(number=3, sha="3" * 40))
        assert full.status_code == 429 and "retry-after" in full.headers
        # another installation is not affected
        assert deliver(c, app_pr(installation_id=7, repo="other/x", repo_id=2)).status_code == 202
    assert count(sf, Changeset) == 3


def test_an_invalid_installation_reference_is_refused(client, sf):
    payload = pr_payload()
    payload["installation"] = {"id": "abc"}
    assert deliver(client, payload).status_code == 400
    assert count(sf, WebhookEvent) == 0


def test_losing_the_race_to_record_an_installation_uses_the_winners_row(sf, monkeypatch):
    s = sf()
    winner = upsert_installation(s, INSTALLATION, "octo", "Organization")
    s.commit()
    winner_id = winner.id
    real = github_installations.get_installation
    answers = [None]  # the first look finds nothing, as if the other delivery hadn't committed yet
    monkeypatch.setattr(github_installations, "get_installation",
                        lambda session, i: answers.pop() if answers else real(session, i))
    row = upsert_installation(s, INSTALLATION, "octo")
    s.commit()
    assert row.id == winner_id and s.query(GitHubInstallation).count() == 1
    s.close()


def test_losing_the_race_to_record_a_repository_uses_the_winners_row(sf, monkeypatch):
    s = sf()
    installation = upsert_installation(s, INSTALLATION, "octo")
    s.flush()
    first = upsert_repository(s, installation, 1, "octo/app")
    s.commit()
    first_id = first.id

    class Blind:  # hides the existing row from the first lookup only
        used = False

    real_query = s.query

    def query(model, *a, **kw):
        q = real_query(model, *a, **kw)
        if model is Repository and not Blind.used:
            Blind.used = True
            return q.filter(Repository.id < 0)
        return q

    monkeypatch.setattr(s, "query", query)
    again = upsert_repository(s, installation, 1, "octo/app-renamed")
    s.commit()
    assert again.id == first_id and again.full_name == "octo/app-renamed"
    assert real_query(Repository).count() == 1
    s.close()


# --- downloading as the installation -----------------------------------------------------------------

def run(sf, preparer):
    Worker(sf, lambda: LLM(), prepare=preparer).drain()


def test_the_files_are_downloaded_with_the_installations_token(client, sf, keypair):
    github = FakeGitHubApp()
    cs_id = deliver(client, app_pr()).json()["changeset_id"]
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    s = sf()
    assert s.get(Changeset, cs_id).status == "completed"
    s.close()
    assert one(sf, WebhookEvent).status == "fetched"
    assert f"/app/installations/{INSTALLATION}/access_tokens" == github.token_requests[0].url.path
    assert github.files_tokens == ["ghs_token_1"]


def test_the_app_is_preferred_over_a_personal_token(client, sf, keypair):
    github = FakeGitHubApp()
    personal_calls = []

    def personal(request):
        personal_calls.append(request)
        return httpx.Response(200, json=[])

    pat = GitHubClient("ghp_personal", base_url="https://api.test", transport=httpx.MockTransport(personal))
    deliver(client, app_pr())
    run(sf, GitHubPreparer(pat, github.app(keypair[0])))
    assert github.files_tokens == ["ghs_token_1"] and personal_calls == []


def test_two_reviews_for_one_installation_share_a_token(client, sf, keypair):
    github = FakeGitHubApp()
    deliver(client, app_pr(number=1, sha="1" * 40))
    deliver(client, app_pr(number=2, sha="2" * 40))
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert len(github.token_requests) == 1 and github.files_tokens == ["ghs_token_1", "ghs_token_1"]


def test_a_rejected_token_is_replaced_once(client, sf, keypair):
    github = FakeGitHubApp(files_answers=[httpx.Response(401), [{"filename": "a.py", "patch": PATCH}]])
    deliver(client, app_pr())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert github.files_tokens == ["ghs_token_1", "ghs_token_2"]
    assert one(sf, Changeset).status == "completed"


def test_a_token_rejected_twice_fails_the_review(client, sf, keypair):
    github = FakeGitHubApp(files_answers=[httpx.Response(401), httpx.Response(401)])
    deliver(client, app_pr())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert len(github.files_tokens) == 2
    event = one(sf, WebhookEvent)
    assert one(sf, Changeset).status == "failed" and event.status == "failed"
    assert "GITHUB_TOKEN" not in event.error


def test_an_uninstalled_app_fails_the_review_with_a_reason(client, sf, keypair):
    github = FakeGitHubApp(token_answer=httpx.Response(404))
    deliver(client, app_pr())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert one(sf, Changeset).status == "failed"
    assert "uninstalled" in one(sf, WebhookEvent).error and github.files_tokens == []


def test_wrong_app_credentials_fail_the_review_with_a_reason(client, sf, keypair):
    github = FakeGitHubApp(token_answer=httpx.Response(401))
    deliver(client, app_pr())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert "GITHUB_APP_ID" in one(sf, WebhookEvent).error


def test_github_being_down_during_the_token_request_is_retried_by_the_queue(client, sf, keypair):
    github = FakeGitHubApp(token_answer=httpx.Response(503))
    deliver(client, app_pr())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    job = one(sf, Job)
    assert job.status == "queued" and job.attempts == 1 and job.run_after is not None
    assert one(sf, WebhookEvent).status == "received" and one(sf, Changeset).status == "running"


def test_an_installation_review_without_app_settings_says_what_is_missing(client, sf):
    deliver(client, app_pr())
    run(sf, GitHubPreparer())
    error = one(sf, WebhookEvent).error
    assert "GITHUB_APP_ID" in error and one(sf, Changeset).status == "failed"


def test_an_installation_review_falls_back_to_a_personal_token(client, sf):
    seen = []

    def personal(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json=[{"filename": "a.py", "patch": PATCH}])

    pat = GitHubClient("ghp_personal", base_url="https://api.test", transport=httpx.MockTransport(personal))
    deliver(client, app_pr())
    run(sf, GitHubPreparer(pat))
    assert seen == ["Bearer ghp_personal"] and one(sf, Changeset).status == "completed"


def test_a_repository_webhook_does_not_use_the_app(sf, keypair):
    default_id, _ = new_key(sf, "default")
    github = FakeGitHubApp()
    with make_client(sf, webhook_key_id=default_id) as c:
        deliver(c, pr_payload())
    run(sf, GitHubPreparer(app=github.app(keypair[0])))
    assert github.requests == [] and "GITHUB_TOKEN" in one(sf, WebhookEvent).error


def test_deleting_a_changeset_keeps_the_installation(sf, keypair):
    key_id, key = new_key(sf)
    with make_client(sf, webhook_key_id=key_id) as c:
        cs_id = deliver(c, app_pr()).json()["changeset_id"]
        run(sf, GitHubPreparer(app=FakeGitHubApp().app(keypair[0])))
        assert c.delete(f"/changesets/{cs_id}", headers={"X-API-Key": key}).status_code == 204
    assert len(installations(sf)) == 1 and one(sf, WebhookEvent).changeset_id is None


# --- command line ----------------------------------------------------------------------------------------

@pytest.fixture
def cli_db(tmp_path, monkeypatch):
    from db.migrate import upgrade

    engine = create_engine(f"sqlite:///{tmp_path / 'cli.db'}")
    upgrade(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setattr(cli, "get_session", maker)
    return maker


def test_cli_lists_installations(cli_db, capsys):
    assert cli.main(["github", "installations"]) == 0
    assert "No installations yet" in capsys.readouterr().out
    s = cli_db()
    row = upsert_installation(s, INSTALLATION, "octo", "Organization")
    s.flush()
    upsert_repository(s, row, 1, "octo/app")
    s.commit()
    s.close()
    assert cli.main(["github", "installations"]) == 0
    out = capsys.readouterr().out
    assert str(INSTALLATION) in out and "octo" in out and "1 repo(s)" in out and "no key linked" in out


def test_cli_links_an_installation_to_a_key(cli_db, capsys):
    s = cli_db()
    upsert_installation(s, INSTALLATION, "octo")
    key, _ = create_api_key(s, "octo-team")
    s.commit()
    key_id = key.id
    s.close()
    assert cli.main(["github", "link", str(INSTALLATION), str(key_id)]) == 0
    assert "octo" in capsys.readouterr().out
    s = cli_db()
    assert s.query(GitHubInstallation).one().api_key_id == key_id
    s.close()
    cli.main(["github", "installations"])
    assert f"key {key_id}" in capsys.readouterr().out


def test_cli_link_refuses_unknown_ids_and_revoked_keys(cli_db, capsys):
    s = cli_db()
    upsert_installation(s, INSTALLATION, "octo")
    key, _ = create_api_key(s, "gone")
    s.commit()
    key_id = key.id
    revoke_api_key(s, key_id)
    s.close()
    assert cli.main(["github", "link", "1", str(key_id)]) == 1
    assert "no installation" in capsys.readouterr().err
    assert cli.main(["github", "link", str(INSTALLATION), "999"]) == 1
    assert cli.main(["github", "link", str(INSTALLATION), str(key_id)]) == 1
    assert "no active API key" in capsys.readouterr().err
    s = cli_db()
    assert s.query(GitHubInstallation).one().api_key_id is None
    s.close()


def test_cli_check_reports_missing_and_broken_settings(no_app_env, capsys):
    assert cli.main(["github", "check"]) == 2
    assert "GITHUB_APP_ID is not set" in capsys.readouterr().err
    no_app_env.setenv("GITHUB_APP_ID", "99")
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY", "garbage")
    assert cli.main(["github", "check"]) == 2
    err = capsys.readouterr().err
    assert "private key" in err and "garbage" not in err


def test_cli_check_confirms_working_credentials(no_app_env, keypair, capsys, monkeypatch):
    import services.github_app as module

    monkeypatch.setattr(module, "build_app_from_env", lambda: FakeGitHubApp().app(keypair[0]))
    assert cli.main(["github", "check"]) == 0
    assert "my-review-app" in capsys.readouterr().out
    rejecting = GitHubApp("99", keypair[0], base_url="https://api.test",
                          transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    monkeypatch.setattr(module, "build_app_from_env", lambda: rejecting)
    assert cli.main(["github", "check"]) == 1
    assert "GITHUB_APP_ID" in capsys.readouterr().err


def test_the_worker_refuses_to_start_with_a_broken_app_key(cli_db, no_app_env, capsys):
    no_app_env.setenv("OPENAI_API_KEY", "test")
    no_app_env.setenv("GITHUB_APP_ID", "99")
    no_app_env.setenv("GITHUB_APP_PRIVATE_KEY", "garbage")
    assert cli.main(["worker", "--once"]) == 2
    assert "private key" in capsys.readouterr().err


def test_the_worker_notes_when_github_access_is_not_configured(cli_db, no_app_env, capsys):
    no_app_env.setenv("OPENAI_API_KEY", "test")
    assert cli.main(["worker", "--once"]) == 0
    assert "GITHUB_APP_ID" in capsys.readouterr().err
