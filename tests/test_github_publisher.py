import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.github_pipeline import GitHubPreparer, build_github_hooks_from_env
from core.github_publisher import MAX_BODY_CHARS, MAX_INLINE_COMMENTS, GitHubPublisher, marker, plain
from core.worker import Worker
from db.models import Base, Changeset, Job, WebhookEvent
from services.github_client import GitHubClient
from services.review_schema import Finding, ReviewResult
from tests.test_github_app import INSTALLATION, FakeGitHubApp, app_pr
from tests.test_github_webhook import SECRET, deliver, one, pr_payload

PATCH = "@@ -1,3 +1,5 @@\n a\n+b\n+c\n+d\n e"  # new-file lines 1-5
SHA = "a" * 40


class FakeGitHub(FakeGitHubApp):
    """Adds the pull request's reviews and check runs to the fake App."""

    def __init__(self, review_answers=None, check_answers=None, existing_reviews=None, files=None, **kw):
        super().__init__(**kw)
        self.files = files or [{"filename": "a.py", "patch": PATCH}]
        self.review_answers = list(review_answers or [])
        self.check_answers = list(check_answers or [])
        self.existing_reviews = existing_reviews or []
        self.posted_reviews = []  # (token, payload)
        self.posted_checks = []
        self.review_listings = 0

    def handler(self, request):
        path, method = request.url.path, request.method
        token = request.headers["authorization"].removeprefix("Bearer ")
        if path.endswith("/reviews") and method == "GET":
            self.requests.append(request)
            self.review_listings += 1
            return httpx.Response(200, json=self.existing_reviews)
        if path.endswith("/reviews") and method == "POST":
            self.requests.append(request)
            answer = self.review_answers.pop(0) if self.review_answers else None
            if isinstance(answer, httpx.Response) and answer.status_code not in (200, 201):
                self.posted_reviews.append((token, json.loads(request.content), "refused"))
                return answer
            self.posted_reviews.append((token, json.loads(request.content), "ok"))
            return answer or httpx.Response(200, json={
                "id": 9_000_000_001, "html_url": "https://github.com/octo/app/pull/7#pullrequestreview-9000000001"})
        if path.endswith("/check-runs") and method == "POST":
            self.requests.append(request)
            answer = self.check_answers.pop(0) if self.check_answers else None
            if isinstance(answer, httpx.Response) and answer.status_code != 201:
                return answer
            self.posted_checks.append(json.loads(request.content))
            return answer or httpx.Response(201, json={"id": 9_000_000_002})
        if "/pulls/" in path and path.endswith("/files"):
            self.requests.append(request)
            return httpx.Response(200, json=self.files)
        return super().handler(request)

    @property
    def accepted_reviews(self):
        return [payload for _, payload, outcome in self.posted_reviews if outcome == "ok"]


class StructuredLLM:
    def __init__(self, *findings, summary="Adds three lines.", fail_paths=()):
        self.findings = list(findings)
        self.summary = summary
        self.fail_paths = set(fail_paths)
        self.calls = []

    def review_structured(self, file_path, diff, commit_message=None, context=None):
        self.calls.append(file_path)
        if file_path in self.fail_paths:
            raise RuntimeError("model exploded")
        return ReviewResult(summary=self.summary, findings=self.findings)


def finding(line=2, **kw):
    base = dict(line=line, severity="major", category="bug", title="Problem here", body="Because.")
    base.update(kw)
    return Finding(**base)


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def client(sf):
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False, github_webhook_secret=SECRET)) as c:
        yield c


def review_pr(client, sf, github, keypair, llm=None, payload=None, check_runs=True, publisher=None):
    """Deliver a pull request from the App installation and run the worker once."""
    llm = llm or StructuredLLM(finding())
    r = deliver(client, payload or app_pr(sha=SHA))
    assert r.status_code == 202, r.text
    app = github.app(keypair[0])
    worker = Worker(sf, lambda: llm, prepare=GitHubPreparer(app=app),
                    publish=publisher or GitHubPublisher(app, check_runs=check_runs))
    worker.drain()
    return worker, llm


def the_review(github):
    (payload,) = github.accepted_reviews
    return payload


# --- what is posted ------------------------------------------------------------------------

def test_a_finished_review_is_posted_as_one_pull_request_review(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair)

    (token, payload, _) = github.posted_reviews[0]
    request = [r for r in github.requests if r.method == "POST" and r.url.path.endswith("/reviews")][0]
    assert request.url.path == "/repos/octo/app/pulls/7/reviews"
    assert token == "ghs_token_1"  # the installation's token, not a personal one
    assert payload["commit_id"] == SHA and payload["event"] == "COMMENT"
    # Each line comment carries the finding's id, hidden, so a reply can be matched to it.
    assert payload["comments"] == [{
        "path": "a.py", "side": "RIGHT", "line": 2,
        "body": "<!-- ai-code-review finding:1 -->\n\n**Problem here**\n\n_major · bug_\n\nBecause.",
    }]
    body = payload["body"]
    assert body.startswith("## AI Code Review")
    assert "1 finding: 1 major." in body and "Reviewed 1 file at `aaaaaaa`" in body
    assert "- `a.py`: Adds three lines." in body

    event = one(sf, WebhookEvent)
    assert marker(event) in body
    assert (event.review_status, event.review_error) == ("posted", None)
    assert event.github_review_id == 9_000_000_001 and event.check_run_id == 9_000_000_002
    assert event.review_url.endswith("#pullrequestreview-9000000001") and event.posted_at is not None
    assert one(sf, Changeset).status == "completed" and one(sf, Job).status == "done"


def test_the_review_never_approves_or_requests_changes(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, llm=StructuredLLM(finding(severity="critical")))
    assert the_review(github)["event"] == "COMMENT"


def test_a_range_and_a_suggestion_use_githubs_format(client, sf, keypair):
    github = FakeGitHub()
    llm = StructuredLLM(finding(line=2, end_line=4, suggestion="    b = 1\n    c = 2"))
    review_pr(client, sf, github, keypair, llm=llm)
    (comment,) = the_review(github)["comments"]
    assert (comment["start_line"], comment["line"], comment["start_side"], comment["side"]) == (2, 4, "RIGHT", "RIGHT")
    assert comment["body"].endswith("```suggestion\n    b = 1\n    c = 2\n```")


def test_a_suggestion_containing_a_code_fence_gets_a_longer_fence(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, llm=StructuredLLM(finding(suggestion="```\nx\n```")))
    assert "````suggestion\n```\nx\n```\n````" in the_review(github)["comments"][0]["body"]


def test_findings_without_a_line_go_in_the_body(client, sf, keypair):
    github = FakeGitHub()
    llm = StructuredLLM(finding(line=2, title="On a line"), finding(line=None, title="About the file", severity="minor"))
    review_pr(client, sf, github, keypair, llm=llm)
    payload = the_review(github)
    assert [c["line"] for c in payload["comments"]] == [2]
    assert "### Other findings\n- **About the file** (minor · bug) `a.py`\n  Because." in payload["body"]
    assert "2 findings: 1 major, 1 minor." in payload["body"]


def test_a_clean_review_says_so_and_passes_the_check(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, llm=StructuredLLM())
    payload = the_review(github)
    assert "comments" not in payload and "No issues found." in payload["body"]
    (check,) = github.posted_checks
    assert check["conclusion"] == "success" and check["output"]["title"] == "No issues found."


def test_the_check_run_reports_counts_and_never_fails_the_commit(client, sf, keypair):
    github = FakeGitHub()
    llm = StructuredLLM(finding(severity="critical"), finding(line=3, severity="nit"), finding(line=4, severity="nit"))
    review_pr(client, sf, github, keypair, llm=llm)
    (check,) = github.posted_checks
    assert check["name"] == "AI Code Review" and check["head_sha"] == SHA
    assert check["status"] == "completed" and check["conclusion"] == "neutral"
    assert check["output"]["title"] == "3 findings: 1 critical, 2 nit."
    assert "| critical | 1 |" in check["output"]["summary"] and "| nit | 2 |" in check["output"]["summary"]


def test_only_minor_findings_still_pass_the_check(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, llm=StructuredLLM(finding(severity="minor"), finding(line=3, severity="nit")))
    assert github.posted_checks[0]["conclusion"] == "success"


def test_the_most_serious_findings_keep_their_line_when_there_are_too_many(client, sf, keypair):
    github = FakeGitHub()
    nits = [finding(line=2, severity="nit", title=f"nit {i}") for i in range(MAX_INLINE_COMMENTS + 5)]
    llm = StructuredLLM(*nits, finding(line=3, severity="critical", title="the serious one"))
    review_pr(client, sf, github, keypair, llm=llm)
    payload = the_review(github)
    assert len(payload["comments"]) == MAX_INLINE_COMMENTS
    assert "the serious one" in payload["comments"][0]["body"]
    assert payload["body"].count("- **nit ") == 6  # the ones that didn't fit, with their place
    assert "`a.py:2`" in payload["body"]


def test_text_from_the_model_cannot_notify_people(client, sf, keypair):
    github = FakeGitHub()
    llm = StructuredLLM(
        finding(title="Ping @octocat", body="cc @org/team, see `@cache` and\n```\n@decorator\n```", suggestion="@property"),
        summary="Thanks @maintainer!",
    )
    review_pr(client, sf, github, keypair, llm=llm)
    payload = the_review(github)
    comment = payload["comments"][0]["body"]
    assert "@octocat" not in comment and "@org/team" not in comment and "@maintainer" not in payload["body"]
    assert "@\u200boctocat" in comment
    assert "`@cache`" in comment and "\n@decorator\n" in comment and "\n@property\n" in comment  # code is untouched


def test_plain_leaves_email_like_text_and_bare_at_signs_readable():
    assert plain("a @ b") == "a @ b"
    assert plain("x@y") == "x@\u200by"


def test_files_that_were_not_reviewed_are_listed(client, sf, keypair):
    github = FakeGitHub(files=[{"filename": "a.py", "patch": PATCH}, {"filename": "b.py", "patch": PATCH},
                               {"filename": "logo.png"}])
    llm = StructuredLLM(finding(), fail_paths={"b.py"})
    review_pr(client, sf, github, keypair, llm=llm)
    body = the_review(github)["body"]
    assert one(sf, Changeset).status == "partial"
    assert "Files not reviewed (1)" in body and "- `b.py`: model exploded" in body
    assert "logo.png" in body  # skipped before review, from the event's notes
    assert "1 file(s) were not reviewed" in github.posted_checks[0]["output"]["summary"]


def test_a_very_long_body_is_cut_but_keeps_its_marker(client, sf, keypair):
    github = FakeGitHub()
    llm = StructuredLLM(*[finding(line=None, title=f"t{i}", body="x" * 3900) for i in range(30)])
    review_pr(client, sf, github, keypair, llm=llm)
    body = the_review(github)["body"]
    assert len(body) <= MAX_BODY_CHARS + 20 and body.endswith("(shortened)")
    assert marker(one(sf, WebhookEvent)) in body


def test_the_events_endpoint_shows_where_the_review_went(sf, keypair):
    s = sf()
    row, key = create_api_key(s, "reader")
    key_id = row.id
    s.close()
    github = FakeGitHub()
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False,
                               github_webhook_secret=SECRET, webhook_key_id=key_id)) as c:
        review_pr(c, sf, github, keypair)
        (event,) = c.get("/webhooks/github/events", headers={"X-API-Key": key}).json()
    assert event["review_status"] == "posted" and event["review_url"].startswith("https://github.com/")
    assert event["posted_at"] is not None and event["review_error"] is None


# --- when nothing is posted --------------------------------------------------------------------

def test_a_repository_webhook_review_is_not_posted(sf, keypair):
    s = sf()
    row, _ = create_api_key(s, "owner")
    key_id = row.id
    s.close()
    github = FakeGitHub()
    pat = GitHubClient("ghp_x", base_url="https://api.test", transport=httpx.MockTransport(github.handler))
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False,
                               github_webhook_secret=SECRET, webhook_key_id=key_id)) as c:
        deliver(c, pr_payload(sha=SHA))
        app = github.app(keypair[0])
        Worker(sf, lambda: StructuredLLM(finding()), prepare=GitHubPreparer(pat, app), publish=GitHubPublisher(app)).drain()
    assert one(sf, Changeset).status == "completed" and one(sf, Job).status == "done"
    assert github.posted_reviews == [] and github.posted_checks == [] and one(sf, WebhookEvent).review_status is None


def test_an_api_changeset_is_not_posted(sf, keypair):
    s = sf()
    _, key = create_api_key(s, "script")
    s.close()
    github = FakeGitHub()
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False), headers={"X-API-Key": key}) as c:
        c.post("/changesets", json={"files": [{"path": "a.py", "diff": PATCH + "\n"}]})
        Worker(sf, lambda: StructuredLLM(finding()), publish=GitHubPublisher(github.app(keypair[0]))).drain()
    assert one(sf, Changeset).status == "completed" and github.requests == []


def test_a_failed_review_is_not_posted(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, llm=StructuredLLM(fail_paths={"a.py"}))
    assert one(sf, Changeset).status == "failed"
    assert github.posted_reviews == [] and github.posted_checks == [] and one(sf, WebhookEvent).review_status is None


def test_a_pull_request_with_nothing_to_review_is_skipped(client, sf, keypair):
    github = FakeGitHub(files=[{"filename": "logo.png"}])
    review_pr(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert (event.review_status, event.review_error) == ("skipped", "no files were reviewed")
    assert github.posted_reviews == [] and github.posted_checks == []


def test_without_app_settings_posting_is_skipped_with_a_reason(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, publisher=GitHubPublisher(None))
    event = one(sf, WebhookEvent)
    assert event.review_status == "skipped" and "not configured" in event.review_error
    assert github.posted_reviews == []


def test_check_runs_can_be_turned_off(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair, check_runs=False)
    assert len(github.accepted_reviews) == 1 and github.posted_checks == []
    assert one(sf, WebhookEvent).review_status == "posted"


# --- problems on GitHub's side -------------------------------------------------------------------

def test_comments_github_refuses_are_moved_into_the_body(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(422, json={"message": "line must be part of the diff"})])
    llm = StructuredLLM(finding(line=2, title="First"), finding(line=4, title="Second", severity="nit"))
    review_pr(client, sf, github, keypair, llm=llm)
    assert [outcome for _, _, outcome in github.posted_reviews] == ["refused", "ok"]
    payload = the_review(github)
    assert "comments" not in payload
    assert "### Findings\n- **First** (major · bug) `a.py:2`" in payload["body"]
    assert "- **Second** (nit · bug) `a.py:4`" in payload["body"]
    assert one(sf, WebhookEvent).review_status == "posted"


def test_a_refused_review_without_comments_is_recorded_as_failed(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(422)])
    review_pr(client, sf, github, keypair, llm=StructuredLLM())
    event = one(sf, WebhookEvent)
    assert event.review_status == "failed" and "422" in event.review_error
    assert len(github.posted_reviews) == 1


def test_a_missing_permission_fails_the_post_but_not_the_review(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(403)])
    review_pr(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert event.review_status == "failed" and "403" in event.review_error
    assert one(sf, Changeset).status == "completed" and one(sf, Job).status == "done"
    assert len(github.token_requests) == 1  # a new token would have the same permissions
    assert github.posted_checks == []


def test_a_rejected_token_is_replaced_once_when_posting(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(401)])
    review_pr(client, sf, github, keypair)
    assert [token for token, _, _ in github.posted_reviews] == ["ghs_token_1", "ghs_token_2"]
    assert one(sf, WebhookEvent).review_status == "posted"


def test_a_missing_checks_permission_still_posts_the_review(client, sf, keypair):
    github = FakeGitHub(check_answers=[httpx.Response(403)])
    review_pr(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert event.review_status == "posted" and event.check_run_id is None
    assert "check run was not created" in event.review_error and event.github_review_id is not None


def test_a_review_without_an_id_is_recorded_as_failed(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(200, json={"html_url": "https://github.com/x"})])
    review_pr(client, sf, github, keypair)
    assert one(sf, WebhookEvent).review_status == "failed"


def test_only_https_review_links_are_stored(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(200, json={"id": 5, "html_url": "javascript:alert(1)"})])
    review_pr(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert event.github_review_id == 5 and event.review_url is None


def rerun(sf, worker):
    """Make the job due again and run the same worker (it keeps its token cache)."""
    s = sf()
    s.query(Job).update({"run_after": None})
    s.commit()
    s.close()
    worker.drain()


def test_github_being_down_retries_the_post_without_reviewing_again(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(502)])
    worker, llm = review_pr(client, sf, github, keypair)
    job, event = one(sf, Job), one(sf, WebhookEvent)
    assert job.status == "queued" and job.attempts == 1
    assert one(sf, Changeset).status == "completed"  # the review itself is done and kept
    assert event.review_status is None and event.review_error.startswith("not posted yet")
    assert llm.calls == ["a.py"]

    rerun(sf, worker)
    assert llm.calls == ["a.py"]  # no second model call
    event = one(sf, WebhookEvent)
    assert (event.review_status, event.review_error) == ("posted", None)
    assert len(github.accepted_reviews) == 1 and one(sf, Job).status == "done"


def test_a_retry_after_the_review_was_posted_only_creates_the_check(client, sf, keypair):
    github = FakeGitHub(check_answers=[httpx.Response(503)])
    worker, _ = review_pr(client, sf, github, keypair)
    assert one(sf, WebhookEvent).github_review_id is not None and one(sf, Job).status == "queued"
    rerun(sf, worker)
    assert len(github.accepted_reviews) == 1 and len(github.posted_checks) == 1
    assert one(sf, WebhookEvent).review_status == "posted"


def test_a_review_posted_by_a_crashed_attempt_is_recognised(client, sf, keypair):
    github = FakeGitHub()
    deliver(client, app_pr(sha=SHA))
    event = one(sf, WebhookEvent)
    github.existing_reviews = [
        {"id": 1, "body": "someone else's review"},
        {"id": 2, "body": None},
        {"id": 777, "body": f"## AI Code Review\n{marker(event)}\n...", "html_url": "https://github.com/octo/app/pull/7#r777"},
    ]
    app = github.app(keypair[0])
    Worker(sf, lambda: StructuredLLM(finding()), prepare=GitHubPreparer(app=app), publish=GitHubPublisher(app)).drain()
    event = one(sf, WebhookEvent)
    assert github.posted_reviews == [] and event.github_review_id == 777 and event.review_status == "posted"
    assert len(github.posted_checks) == 1


def test_another_commits_review_is_not_mistaken_for_this_one(client, sf, keypair):
    github = FakeGitHub()
    deliver(client, app_pr(sha=SHA))
    event = one(sf, WebhookEvent)
    github.existing_reviews = [{"id": 777, "body": marker(event).replace(SHA, "b" * 40)}]
    app = github.app(keypair[0])
    Worker(sf, lambda: StructuredLLM(finding()), prepare=GitHubPreparer(app=app), publish=GitHubPublisher(app)).drain()
    assert len(github.accepted_reviews) == 1 and one(sf, WebhookEvent).github_review_id == 9_000_000_001


def test_a_post_that_failed_for_good_is_not_attempted_again(client, sf, keypair):
    github = FakeGitHub(review_answers=[httpx.Response(403)])
    review_pr(client, sf, github, keypair)
    publisher = GitHubPublisher(github.app(keypair[0]))
    s = sf()
    publisher(s, s.query(Changeset).one())  # for example the job running again after an API retry
    s.close()
    assert len(github.posted_reviews) == 1 and one(sf, WebhookEvent).review_status == "failed"


def test_an_unexpected_error_after_posting_does_not_forget_the_review(client, sf, keypair):
    class Exploding(FakeGitHub):
        boom = True

        def handler(self, request):
            if request.url.path.endswith("/check-runs") and self.boom:
                self.boom = False
                raise RuntimeError("a bug, not a GitHub answer")
            return super().handler(request)

    github = Exploding()
    worker, _ = review_pr(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert event.github_review_id == 9_000_000_001 and event.review_status is None
    assert one(sf, Job).status == "queued"
    rerun(sf, worker)
    assert len(github.accepted_reviews) == 1 and github.review_listings == 1  # not posted or even looked up again
    assert one(sf, WebhookEvent).review_status == "posted"


def test_publishing_twice_posts_once(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair)
    publisher = GitHubPublisher(github.app(keypair[0]))
    s = sf()
    publisher(s, s.query(Changeset).one())
    s.close()
    assert len(github.accepted_reviews) == 1 and len(github.posted_checks) == 1


# --- settings ------------------------------------------------------------------------------------------

@pytest.fixture
def app_env(monkeypatch, keypair):
    for name in ("GITHUB_TOKEN", "GITHUB_API_URL", "GITHUB_APP_PRIVATE_KEY_PATH", "GITHUB_POST_REVIEWS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_APP_ID", "99")
    monkeypatch.setenv("GITHUB_APP_PRIVATE_KEY", keypair[0])
    return monkeypatch


def test_with_an_app_reviews_are_posted_by_default(app_env):
    preparer, publisher = build_github_hooks_from_env()
    assert isinstance(publisher, GitHubPublisher)
    assert publisher.app is preparer.app  # one token cache for both steps


@pytest.mark.parametrize("value", ["false", "0", "no", "OFF"])
def test_posting_can_be_turned_off(app_env, value):
    app_env.setenv("GITHUB_POST_REVIEWS", value)
    preparer, publisher = build_github_hooks_from_env()
    assert publisher is None and preparer.app is not None


def test_without_an_app_there_is_no_publisher(app_env):
    app_env.delenv("GITHUB_APP_ID")
    assert build_github_hooks_from_env()[1] is None


def test_the_installation_id_used_for_posting_is_the_events(client, sf, keypair):
    github = FakeGitHub()
    review_pr(client, sf, github, keypair)
    assert {r.url.path for r in github.token_requests} == {f"/app/installations/{INSTALLATION}/access_tokens"}
