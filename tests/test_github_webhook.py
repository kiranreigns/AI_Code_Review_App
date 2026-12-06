import hashlib
import hmac
import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key, revoke_api_key
from core.github_pipeline import GitHubPreparer, build_preparer_from_env, select_reviewable_files
from core.job_queue import utcnow
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job, WebhookEvent
from services.github_client import GitHubClient
from services.github_webhook import one_line, parse_allowed_repos, repo_allowed, verify_signature

SECRET = "test-webhook-secret-0123456789"
SHA = "a" * 40
PATCH = "@@ -1,2 +1,3 @@\n a\n+b\n c"


class LLM:
    def __init__(self):
        self.calls = []

    def review_diff(self, file_path, diff, commit_message=None, context=None):
        self.calls.append((file_path, commit_message))
        return f"review of {file_path}"


class FakeGitHub:
    """Stands in for GitHub's API: answers from a list of responses, in order."""

    def __init__(self, *responses):
        self.responses = list(responses) or [[{"filename": "a.py", "patch": PATCH}]]
        self.requests = []

    def handler(self, request):
        if "/contents/" in request.url.path:
            return httpx.Response(404)  # no .ai-review.yaml (config files are covered in test_repo_config.py)
        self.requests.append(request)
        answer = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def client(self):
        return GitHubClient("ghp_token", base_url="https://api.test", transport=httpx.MockTransport(self.handler))


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def owner(sf):
    s = sf()
    row, key = create_api_key(s, "github-webhook")
    key_id = row.id
    s.close()
    return key_id, key


def make_app(sf, owner_id, **kwargs):
    options = dict(embedded_worker=False, github_webhook_secret=SECRET, webhook_key_id=owner_id)
    options.update(kwargs)
    return create_app(sf, lambda: LLM(), **options)


@pytest.fixture
def client(sf, owner):
    with TestClient(make_app(sf, owner[0])) as c:
        yield c


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_payload(action="opened", number=7, sha=SHA, repo="octo/app", title="Fix pager", draft=False, sender="octocat"):
    """A delivery from a webhook set up on one repository (GitHub App deliveries are in test_github_app.py)."""
    return {
        "action": action,
        "number": number,
        "pull_request": {"number": number, "title": title, "draft": draft, "head": {"sha": sha, "ref": "feature"},
                         "body": "long description", "user": {"login": sender}},
        "repository": {"full_name": repo, "private": False},
        "sender": {"login": sender},
    }


_delivery_counter = [0]


def deliver(client, payload=None, event="pull_request", delivery=None, signature=None, body=None, headers=None):
    if body is None:
        body = json.dumps(payload if payload is not None else pr_payload()).encode()
    if delivery is None:
        _delivery_counter[0] += 1
        delivery = f"delivery-{_delivery_counter[0]:08d}"
    h = {
        "content-type": "application/json",
        "x-github-event": event,
        "x-github-delivery": delivery,
        "x-hub-signature-256": sign(body) if signature is None else signature,
    }
    if headers:
        h.update(headers)
    return client.post("/webhooks/github", content=body, headers={k: v for k, v in h.items() if v is not False})


def count(sf, model):
    s = sf()
    try:
        return s.query(model).count()
    finally:
        s.close()


def one(sf, model):
    s = sf()
    try:
        return s.query(model).one()
    finally:
        s.close()


def run_worker(sf, github=None, llm=None, preparer=None):
    llm = llm or LLM()
    preparer = preparer or GitHubPreparer((github or FakeGitHub()).client())
    Worker(sf, lambda: llm, prepare=preparer).drain()
    return llm


# --- signature verification ---------------------------------------------------------

def test_verify_signature_accepts_githubs_signature():
    body = b'{"zen": "Keep it logically awesome."}'
    assert verify_signature(SECRET, body, sign(body))


@pytest.mark.parametrize(
    "header",
    [
        None, "", "sha256=", "sha1=" + "0" * 40, "sha256=" + "0" * 64, "sha256=" + "0" * 63,
        "SHA256=deadbeef", "sha256 =abc", "garbage",
    ],
)
def test_verify_signature_rejects_bad_headers(header):
    assert not verify_signature(SECRET, b"{}", header)


def test_the_signature_covers_the_exact_bytes_not_the_parsed_json():
    payload = pr_payload()
    compact = json.dumps(payload, separators=(",", ":")).encode()
    pretty = json.dumps(payload, indent=2).encode()
    # Same JSON, different bytes: a signature over one does not fit the other.
    assert json.loads(compact) == json.loads(pretty)
    assert not verify_signature(SECRET, pretty, sign(compact))


def test_uppercase_hex_is_not_accepted():
    body = b"{}"
    assert not verify_signature(SECRET, body, sign(body).upper().replace("SHA256=", "sha256="))


def test_an_empty_secret_never_verifies():
    assert not verify_signature("", b"{}", sign(b"{}", secret=""))


def test_the_comparison_is_constant_time(monkeypatch):
    import services.github_webhook as module

    calls = []
    real = hmac.compare_digest
    monkeypatch.setattr(module.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    verify_signature(SECRET, b"{}", sign(b"{}"))
    assert calls == [1]


# --- the endpoint refuses anything it can't trust -------------------------------------

def test_webhooks_are_refused_when_no_secret_is_configured(sf, owner, monkeypatch):
    monkeypatch.delenv("GITHUB_WEBHOOK_SECRET", raising=False)
    with TestClient(create_app(sf, lambda: LLM(), embedded_worker=False)) as c:
        r = deliver(c, signature=sign(json.dumps(pr_payload()).encode(), secret=""))
    assert r.status_code == 503
    assert count(sf, WebhookEvent) == 0


@pytest.mark.parametrize(
    "signature",
    [False, "", "sha256=" + "0" * 64, "sha1=abc", "not-a-signature"],
)
def test_a_missing_or_wrong_signature_is_401(client, sf, signature):
    r = deliver(client, signature=signature)
    assert r.status_code == 401 and r.json() == {"detail": "Invalid signature"}
    assert count(sf, WebhookEvent) == 0


def test_a_signature_made_with_another_secret_is_401(client, sf):
    body = json.dumps(pr_payload()).encode()
    assert deliver(client, body=body, signature=sign(body, secret="someone-elses-secret-123")).status_code == 401


def test_a_tampered_body_is_401(client, sf):
    body = json.dumps(pr_payload()).encode()
    signature = sign(body)
    tampered = body.replace(b"octo/app", b"evil/app")
    assert deliver(client, body=tampered, signature=signature).status_code == 401
    assert count(sf, Changeset) == 0


def test_a_short_secret_is_refused_at_startup(sf):
    with pytest.raises(ValueError, match="at least"):
        create_app(sf, lambda: LLM(), github_webhook_secret="short")


def test_an_oversized_delivery_is_refused_before_it_is_read(sf, owner):
    with TestClient(make_app(sf, owner[0], max_request_bytes=500)) as c:
        assert deliver(c, body=b"x" * 2000, signature="sha256=" + "0" * 64).status_code == 413


def test_the_webhook_needs_no_api_key(client):
    assert deliver(client).status_code == 202


# --- events that are acknowledged but not reviewed ---------------------------------------

def test_ping_answers_pong_and_stores_nothing(client, sf):
    r = deliver(client, payload={"zen": "Design for failure.", "hook_id": 1}, event="ping")
    assert r.status_code == 200 and r.json() == {"status": "pong"}
    assert count(sf, WebhookEvent) == 0


@pytest.mark.parametrize("event", ["push", "issues", "check_run"])
def test_other_events_are_ignored(client, sf, event):
    r = deliver(client, payload={"anything": True}, event=event)
    assert r.status_code == 200
    assert r.json()["status"] == "ignored" and event in r.json()["reason"]
    assert count(sf, WebhookEvent) == 0


def test_an_odd_event_name_is_not_echoed_back(client):
    r = deliver(client, payload={}, event="<script>alert(1)</script>")
    assert r.status_code == 200 and "script" not in r.text and "unknown" in r.text


@pytest.mark.parametrize("action", ["closed", "edited", "labeled", "assigned", "converted_to_draft"])
def test_other_pull_request_actions_are_ignored(client, sf, action):
    r = deliver(client, pr_payload(action=action))
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    assert count(sf, WebhookEvent) == 0


def test_draft_pull_requests_are_ignored_until_ready(client, sf):
    assert deliver(client, pr_payload(action="opened", draft=True)).json()["status"] == "ignored"
    assert count(sf, WebhookEvent) == 0
    assert deliver(client, pr_payload(action="ready_for_review", draft=False)).status_code == 202


def test_repositories_outside_the_allow_list_are_ignored(sf, owner):
    with TestClient(make_app(sf, owner[0], github_allowed_repos=["octo/app", "acme/*"])) as c:
        assert deliver(c, pr_payload(repo="octo/app")).status_code == 202
        assert deliver(c, pr_payload(repo="acme/anything")).status_code == 202
        r = deliver(c, pr_payload(repo="octo/other"))
        assert r.status_code == 200 and r.json()["status"] == "ignored"
    assert count(sf, WebhookEvent) == 2


# --- payloads that can't be used ------------------------------------------------------------

def test_a_payload_that_is_not_json_is_400(client):
    body = b"payload=%7B%22action%22%3A%22opened%22%7D"  # GitHub's form-encoded option
    r = deliver(client, body=body, headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400 and "application/json" in r.json()["detail"]


def test_a_payload_that_is_not_an_object_is_400(client):
    assert deliver(client, body=b"[1, 2, 3]").status_code == 400


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p.pop("pull_request"),
        lambda p: p.pop("repository"),
        lambda p: p["pull_request"]["head"].update(sha="not-a-sha"),
        lambda p: p["pull_request"].update(number=0),
        lambda p: p["pull_request"].update(number="seven"),
        lambda p: p["repository"].update(full_name="../etc"),
        lambda p: p["repository"].update(full_name="octo/app/extra"),
    ],
)
def test_a_pull_request_payload_missing_what_we_need_is_400(client, sf, change):
    payload = pr_payload()
    change(payload)
    r = deliver(client, payload)
    assert r.status_code == 400
    assert count(sf, WebhookEvent) == 0


@pytest.mark.parametrize("delivery", [False, "", "short", "has spaces in it", "x" * 65, "bad/chars!!"])
def test_a_missing_or_odd_delivery_id_is_400(client, delivery):
    assert deliver(client, delivery=delivery).status_code == 400


# --- a delivery that is reviewed: extraction and storage -------------------------------------

def test_a_pull_request_is_recorded_and_queued(client, sf, owner):
    r = deliver(client, pr_payload(number=42, title="Fix pager", sender="mona"), delivery="72d3162e-cc78-11e3-81ab-4c9367dc0958")
    assert r.status_code == 202
    body = r.json()
    assert body["status"] == "queued"

    event = one(sf, WebhookEvent)
    assert (event.id, event.changeset_id) == (body["event_id"], body["changeset_id"])
    assert (event.delivery_id, event.event, event.action) == ("72d3162e-cc78-11e3-81ab-4c9367dc0958", "pull_request", "opened")
    assert (event.repo, event.pr_number, event.head_sha) == ("octo/app", 42, SHA)
    assert (event.pr_title, event.sender, event.status, event.api_key_id) == ("Fix pager", "mona", "received", owner[0])
    assert event.received_at is not None

    changeset = one(sf, Changeset)
    assert changeset.title == "octo/app#42: Fix pager"
    assert (changeset.status, changeset.api_key_id) == ("pending", owner[0])
    assert count(sf, ChangesetFile) == 0  # the worker downloads the files
    assert one(sf, Job).status == "queued"


def test_only_the_fields_we_use_are_stored(client, sf):
    deliver(client, pr_payload())
    stored = {c.name: getattr(one(sf, WebhookEvent), c.name) for c in WebhookEvent.__table__.columns}
    assert "long description" not in json.dumps(stored, default=str)  # the PR body is not kept


def test_a_title_with_newlines_and_control_characters_is_stored_on_one_line(client, sf):
    deliver(client, pr_payload(title="Fix\npager\x00 now\t\r\nplease  "))
    assert one(sf, WebhookEvent).pr_title == "Fix pager now please"
    assert one(sf, Changeset).title == "octo/app#7: Fix pager now please"


def test_a_very_long_title_is_cut(client, sf):
    deliver(client, pr_payload(title="t" * 1000))
    assert len(one(sf, WebhookEvent).pr_title) == 200
    assert len(one(sf, Changeset).title) == 200


def test_one_line_helper():
    assert one_line("a\nb\tc\x07d", 100) == "a b cd"
    assert one_line("x" * 10, 3) == "xxx"


# --- duplicates ------------------------------------------------------------------------------

def test_a_redelivery_is_acknowledged_once(client, sf):
    first = deliver(client, delivery="same-delivery-id-0001").json()
    again = deliver(client, delivery="same-delivery-id-0001")
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert again.json()["event_id"] == first["event_id"]
    assert count(sf, WebhookEvent) == 1 and count(sf, Changeset) == 1


def test_a_redelivery_is_a_duplicate_even_when_the_first_review_failed(client, sf, owner):
    # The same-commit rule allows a new review after a failure, so this checks the
    # delivery id rule on its own. Retrying a failed review is done through the API.
    deliver(client, delivery="same-delivery-id-0002")
    s = sf()
    s.query(Changeset).update({"status": "failed"})
    s.commit()
    s.close()
    again = deliver(client, delivery="same-delivery-id-0002")
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert count(sf, WebhookEvent) == 1 and count(sf, Changeset) == 1


def test_the_same_commit_is_not_reviewed_twice(client, sf):
    assert deliver(client, pr_payload(action="opened")).status_code == 202
    r = deliver(client, pr_payload(action="reopened"))  # same head commit
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    assert count(sf, Changeset) == 1


def test_a_new_commit_on_the_same_pull_request_is_reviewed(client, sf):
    deliver(client, pr_payload(sha="a" * 40))
    assert deliver(client, pr_payload(action="synchronize", sha="b" * 40)).status_code == 202
    assert count(sf, Changeset) == 2


def test_a_commit_whose_review_failed_can_be_reviewed_again(client, sf):
    deliver(client)
    s = sf()
    s.query(Changeset).update({"status": "failed"})
    s.commit()
    s.close()
    assert deliver(client, pr_payload(action="reopened")).status_code == 202


# --- the key that owns webhook reviews ------------------------------------------------------

def test_no_owner_key_configured_is_503(sf, owner, monkeypatch):
    monkeypatch.delenv("WEBHOOK_API_KEY_ID", raising=False)
    with TestClient(create_app(sf, lambda: LLM(), embedded_worker=False, github_webhook_secret=SECRET)) as c:
        assert deliver(c).status_code == 503
    assert count(sf, WebhookEvent) == 0


def test_an_unknown_owner_key_is_503(sf, owner):
    with TestClient(make_app(sf, 999)) as c:
        assert deliver(c).status_code == 503


def test_a_revoked_owner_key_is_503(client, sf, owner):
    s = sf()
    revoke_api_key(s, owner[0])
    s.close()
    assert deliver(client).status_code == 503


def test_owner_key_from_the_environment(sf, owner, monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_KEY_ID", str(owner[0]))
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", SECRET)
    with TestClient(create_app(sf, lambda: LLM(), embedded_worker=False)) as c:
        assert deliver(c).status_code == 202


def test_a_non_numeric_owner_key_is_refused_at_startup(sf, monkeypatch):
    monkeypatch.setenv("WEBHOOK_API_KEY_ID", "github-webhook")
    with pytest.raises(ValueError, match="numeric"):
        create_app(sf, lambda: LLM())


def test_the_owner_keys_limit_on_unfinished_reviews_applies(sf, owner):
    with TestClient(make_app(sf, owner[0], max_active_per_key=1)) as c:
        assert deliver(c, pr_payload(number=1)).status_code == 202
        r = deliver(c, pr_payload(number=2))
    assert r.status_code == 429
    assert count(sf, WebhookEvent) == 1


# --- listing events --------------------------------------------------------------------------

def test_the_owner_key_can_list_events(client, sf, owner):
    deliver(client, pr_payload(number=1))
    deliver(client, pr_payload(number=2))
    r = client.get("/webhooks/github/events", headers={"X-API-Key": owner[1]})
    assert r.status_code == 200
    assert [e["pr_number"] for e in r.json()] == [2, 1]
    assert r.json()[0]["status"] == "received"


def test_other_keys_see_no_events(client, sf):
    deliver(client)
    s = sf()
    _, other = create_api_key(s, "other")
    s.close()
    assert client.get("/webhooks/github/events", headers={"X-API-Key": other}).json() == []


def test_listing_events_needs_a_key(client):
    assert client.get("/webhooks/github/events").status_code == 401


# --- the whole pipeline: webhook -> download -> review -------------------------------------------

def test_a_pull_request_is_downloaded_reviewed_and_readable_through_the_api(client, sf, owner):
    github = FakeGitHub([
        {"filename": "src/pager.py", "status": "modified", "patch": PATCH},
        {"filename": "README.md", "status": "modified", "patch": PATCH},
    ])
    cid = deliver(client, pr_payload(number=7, title="Fix pager")).json()["changeset_id"]
    llm = run_worker(sf, github)

    assert github.requests[0].url.path == "/repos/octo/app/pulls/7/files"
    assert llm.calls == [("src/pager.py", "Fix pager"), ("README.md", "Fix pager")]
    got = client.get(f"/changesets/{cid}", headers={"X-API-Key": owner[1]}).json()
    assert got["status"] == "completed"
    assert [(f["path"], f["status"], f["review"]) for f in got["files"]] == [
        ("src/pager.py", "completed", "review of src/pager.py"),
        ("README.md", "completed", "review of README.md"),
    ]
    event = one(sf, WebhookEvent)
    assert (event.status, event.error, event.notes) == ("fetched", None, None)


def test_files_that_cannot_be_reviewed_are_skipped_and_noted(client, sf):
    github = FakeGitHub([
        {"filename": "ok.py", "patch": PATCH},
        {"filename": "logo.png", "status": "modified"},  # binary: no patch
        {"filename": "../escape.py", "patch": PATCH},
        {"filename": "huge.py", "patch": "@@ -0,0 +1 @@\n+" + "x" * 60_000},
    ])
    cid = deliver(client).json()["changeset_id"]
    llm = run_worker(sf, github)
    assert [p for p, _ in llm.calls] == ["ok.py"]
    notes = one(sf, WebhookEvent).notes
    assert notes.startswith("3 file(s) not reviewed")
    assert "logo.png" in notes and "../escape.py" in notes and "huge.py (diff is too large" in notes
    s = sf()
    assert s.get(Changeset, cid).status == "completed"


def test_a_pull_request_with_nothing_reviewable_completes_with_a_note(client, sf):
    github = FakeGitHub([{"filename": "logo.png"}])
    cid = deliver(client).json()["changeset_id"]
    llm = run_worker(sf, github)
    assert llm.calls == []
    assert sf().get(Changeset, cid).status == "completed"
    assert one(sf, WebhookEvent).notes.startswith("No reviewable files.")


def test_large_pull_requests_are_paged_and_capped(client, sf):
    many = [{"filename": f"f{i:03}.py", "patch": PATCH} for i in range(150)]
    github = FakeGitHub(many[:100], many[100:])
    deliver(client)
    llm = run_worker(sf, github)
    assert [r.url.params["page"] for r in github.requests] == ["1", "2"]
    assert len(llm.calls) == 50
    assert "100 file(s) not reviewed" in one(sf, WebhookEvent).notes
    assert "more than 50 files" in one(sf, WebhookEvent).notes


@pytest.mark.parametrize(
    "answer, message",
    [
        (httpx.Response(404), "not found"),
        (httpx.Response(401), "token"),
        (httpx.Response(403), "refused access"),
    ],
)
def test_a_permanent_github_problem_fails_the_review_without_retrying(client, sf, answer, message):
    github = FakeGitHub(answer)
    cid = deliver(client).json()["changeset_id"]
    llm = run_worker(sf, github)
    assert llm.calls == []
    assert len(github.requests) == 1  # not retried
    event = one(sf, WebhookEvent)
    assert event.status == "failed" and message in event.error
    changeset = sf().get(Changeset, cid)
    assert changeset.status == "failed" and message in changeset.error
    assert one(sf, Job).status == "done"


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(502), httpx.Response(429), httpx.Response(403, headers={"x-ratelimit-remaining": "0"}),
     httpx.ReadTimeout("slow")],
)
def test_a_temporary_github_problem_is_retried_by_the_queue(client, sf, answer):
    github = FakeGitHub(answer, [{"filename": "a.py", "patch": PATCH}])
    cid = deliver(client).json()["changeset_id"]
    run_worker(sf, github)
    job = one(sf, Job)
    assert job.status == "queued" and job.run_after is not None  # backing off, not failed
    assert one(sf, WebhookEvent).status == "received"

    s = sf()
    s.query(Job).update({"run_after": utcnow() - timedelta(seconds=1)})
    s.commit()
    s.close()
    llm = run_worker(sf, github)
    assert [p for p, _ in llm.calls] == ["a.py"]
    assert sf().get(Changeset, cid).status == "completed"


def test_without_a_github_token_the_review_fails_with_a_clear_message(client, sf):
    cid = deliver(client).json()["changeset_id"]
    run_worker(sf, preparer=GitHubPreparer(None))
    changeset = sf().get(Changeset, cid)
    assert changeset.status == "failed" and "GITHUB_TOKEN" in changeset.error
    assert one(sf, WebhookEvent).status == "failed"


def test_a_failed_download_can_be_retried_through_the_api(client, sf, owner):
    github = FakeGitHub(httpx.Response(404), [{"filename": "a.py", "patch": PATCH}])
    cid = deliver(client).json()["changeset_id"]
    run_worker(sf, github)
    assert sf().get(Changeset, cid).status == "failed"

    assert client.post(f"/changesets/{cid}/retry", headers={"X-API-Key": owner[1]}).status_code == 202
    llm = run_worker(sf, github)
    assert [p for p, _ in llm.calls] == ["a.py"]
    assert sf().get(Changeset, cid).status == "completed"
    event = one(sf, WebhookEvent)
    assert (event.status, event.error) == ("fetched", None)


def test_a_rerun_after_a_crash_does_not_download_again(client, sf):
    github = FakeGitHub([{"filename": "a.py", "patch": PATCH}])
    cid = deliver(client).json()["changeset_id"]
    preparer = GitHubPreparer(github.client())
    s = sf()
    preparer(s, s.get(Changeset, cid))  # downloaded, then the worker died
    s.close()
    run_worker(sf, preparer=preparer)
    assert len(github.requests) == 1
    assert sf().get(Changeset, cid).status == "completed"


def test_changesets_submitted_through_the_api_never_touch_github(client, sf, owner):
    github = FakeGitHub()
    r = client.post("/changesets", headers={"X-API-Key": owner[1]},
                    json={"files": [{"path": "a.py", "diff": PATCH + "\n"}]})
    assert r.status_code == 202
    run_worker(sf, github)
    assert github.requests == []
    assert sf().get(Changeset, r.json()["id"]).status == "completed"


def test_deleting_a_webhook_changeset_keeps_the_event_history(client, sf, owner):
    cid = deliver(client).json()["changeset_id"]
    run_worker(sf)
    assert client.delete(f"/changesets/{cid}", headers={"X-API-Key": owner[1]}).status_code == 204
    event = one(sf, WebhookEvent)
    assert event.changeset_id is None and event.status == "fetched"
    # The commit has no review any more, so a new delivery for it is reviewed again.
    assert deliver(client, pr_payload(action="reopened")).status_code == 202


def test_the_embedded_worker_runs_the_whole_pipeline(sf, owner):
    import time

    github = FakeGitHub([{"filename": "a.py", "patch": PATCH}])
    app = make_app(sf, owner[0], embedded_worker=True, worker_poll_interval=0.05,
                   github_preparer=GitHubPreparer(github.client()))
    with TestClient(app) as c:
        cid = deliver(c).json()["changeset_id"]
        deadline, status = time.time() + 5, None
        while time.time() < deadline:
            status = c.get(f"/changesets/{cid}", headers={"X-API-Key": owner[1]}).json()["status"]
            if status == "completed":
                break
            time.sleep(0.05)
    assert status == "completed"


# --- helpers -------------------------------------------------------------------------------------

def test_select_reviewable_files_keeps_the_total_within_the_limit():
    big = "@@ -0,0 +1 @@\n+" + "x" * (50 * 1024 - 20)
    items = [{"filename": f"f{i}.py", "patch": big} for i in range(12)]
    chosen, skipped = select_reviewable_files(items)
    assert len(chosen) == 10
    assert [reason for _, reason in skipped] == ["the diffs together are too large"] * 2


def test_select_reviewable_files_handles_junk_entries():
    chosen, skipped = select_reviewable_files([{"patch": PATCH}, {"filename": 5, "patch": PATCH}, {"filename": "a.py"}])
    assert chosen == [] and len(skipped) == 3


@pytest.mark.parametrize("raw, expected", [
    ("", []), ("octo/app", ["octo/app"]), (" Octo/App , acme/* ,", ["octo/app", "acme/*"]),
])
def test_allowed_repos_parsing(raw, expected):
    assert parse_allowed_repos(raw) == expected


@pytest.mark.parametrize("raw", ["octo", "*/app", "octo/app/x", "octo/ap p"])
def test_bad_allowed_repos_entries_are_refused(raw):
    with pytest.raises(ValueError):
        parse_allowed_repos(raw)


def test_repo_matching_is_case_insensitive_and_supports_owner_wildcards():
    assert repo_allowed("Octo/App", ["octo/app"])
    assert repo_allowed("acme/x", ["acme/*"])
    assert not repo_allowed("acmes/x", ["acme/*"])
    assert repo_allowed("any/thing", [])


def test_build_preparer_from_env(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert build_preparer_from_env().client is None
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    assert build_preparer_from_env().client is not None
