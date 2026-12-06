import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.github_pipeline import GitHubPreparer
from core.github_publisher import GitHubPublisher
from core.structured_review import fingerprint
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job, ReviewFinding, WebhookEvent
from services.github_client import MAX_COMPARE_FILES, GitHubClient, GitHubError
from services.review_schema import Finding
from tests.test_github_app import app_pr
from tests.test_github_publisher import FakeGitHub, StructuredLLM, finding
from tests.test_github_webhook import SECRET, deliver, pr_payload

SHA1, SHA2, SHA3 = "1" * 40, "2" * 40, "3" * 40

# The pull request after the first push: lines 1-5 of a.py, b-d added.
PR_V1 = "@@ -1,2 +1,5 @@\n a\n+b\n+c\n+d\n e"
# The second push adds x after d. The pull request's diff now covers lines 1-6.
PR_V2 = "@@ -1,2 +1,6 @@\n a\n+b\n+c\n+d\n+x\n e"
SINCE_V1 = "@@ -3,3 +3,4 @@\n c\n d\n+x\n e"  # what the second push changed: new lines 3-6


class GitHub(FakeGitHub):
    """Adds commit comparison to the fake."""

    def __init__(self, compare=None, **kw):
        super().__init__(**kw)
        self.compare = compare  # a dict, an httpx.Response, or None for "ahead with SINCE_V1"
        self.compare_paths = []

    def handler(self, request):
        if "/compare/" in request.url.path:
            self.requests.append(request)
            self.compare_paths.append(request.url.path)
            if isinstance(self.compare, httpx.Response):
                return self.compare
            answer = self.compare or {"status": "ahead", "files": [{"filename": "a.py", "patch": SINCE_V1}]}
            return httpx.Response(200, json=answer)
        return super().handler(request)


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def client(sf):
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False, github_webhook_secret=SECRET)) as c:
        yield c


def push(client, sf, github, keypair, sha, llm=None, payload=None, action="synchronize"):
    """Deliver a push to the pull request and run the worker. Returns the changeset id."""
    llm = llm or StructuredLLM()
    r = deliver(client, payload or app_pr(sha=sha, action=action))
    assert r.status_code == 202, r.text
    app = github.app(keypair[0])
    Worker(sf, lambda: llm, prepare=GitHubPreparer(app=app), publish=GitHubPublisher(app)).drain()
    return r.json()["changeset_id"]


def first_push(client, sf, github, keypair, llm=None):
    github.files = [{"filename": "a.py", "patch": PR_V1}]
    return push(client, sf, github, keypair, SHA1, llm, action="opened")


def second_push(client, sf, github, keypair, llm=None, sha=SHA2):
    github.files = [{"filename": "a.py", "patch": PR_V2}]
    return push(client, sf, github, keypair, sha, llm)


def event_of(sf, changeset_id):
    s = sf()
    try:
        return s.query(WebhookEvent).filter(WebhookEvent.changeset_id == changeset_id).one()
    finally:
        s.close()


def files_of(sf, changeset_id):
    s = sf()
    try:
        rows = s.query(ChangesetFile).filter(ChangesetFile.changeset_id == changeset_id).order_by(ChangesetFile.id)
        return [(f.path, f.diff_text, f.pr_diff_text) for f in rows]
    finally:
        s.close()


# --- fingerprints ----------------------------------------------------------------------------

DIFF = "@@ -1,2 +1,4 @@\n a\n+    total = a / b\n+\n e"


def fp(path="a.py", diff=DIFF, **kw):
    base = dict(line=2, category="bug", title="Division by zero")
    base.update(kw)
    return fingerprint(path, Finding(**base), diff)


def test_the_same_code_and_category_is_the_same_finding_however_it_is_worded():
    assert fp() == fp(title="b can be zero here", severity="critical", body="different words")


def test_whitespace_and_the_line_number_do_not_matter():
    moved = "@@ -10,2 +10,3 @@\n a\n+total = a/b\n e".replace("a/b", "a / b")
    assert fp() == fp(diff=moved, line=11)


def test_a_different_file_category_or_line_is_a_different_finding():
    assert len({fp(), fp(path="b.py"), fp(category="security"), fp(line=1)}) == 4


def test_a_finding_about_the_whole_file_is_identified_by_its_title():
    assert fp(line=None, title="Missing  Tests") == fp(line=None, title="missing tests")
    assert fp(line=None, title="Missing tests") != fp(line=None, title="No docstring")
    assert fp(line=None) != fp()


@pytest.mark.parametrize("kw", [dict(line=3), dict(line=99), dict(diff="not a diff"), dict(diff="@@ broken @@\n+x")])
def test_without_code_to_go_by_the_title_is_used(kw):
    assert fp(**kw) == fp(**kw) and fp(**kw) != fp(**kw, title="Something else")


def test_fingerprints_are_stored_with_the_findings(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair, StructuredLLM(finding(line=2)))
    s = sf()
    (stored,) = s.query(ReviewFinding).all()
    assert stored.fingerprint == fingerprint("a.py", Finding(line=2, category="bug", title="x"), PR_V1)
    s.close()


# --- comparing commits ------------------------------------------------------------------------

def test_compare_asks_for_the_range_and_reads_status_and_files():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"status": "ahead", "files": [{"filename": "a.py"}, "junk"], "commits": []})

    client = GitHubClient("t", base_url="https://api.test", transport=httpx.MockTransport(handler))
    assert client.compare("octo/app", SHA1, SHA2) == {"status": "ahead", "files": [{"filename": "a.py"}]}
    assert seen[0].url.path == f"/repos/octo/app/compare/{SHA1}...{SHA2}"


@pytest.mark.parametrize("answer, expected", [
    ({}, {"status": "", "files": []}),
    ({"status": 5, "files": "x"}, {"status": "", "files": []}),
])
def test_compare_tolerates_missing_parts(answer, expected):
    client = GitHubClient("t", base_url="https://api.test",
                          transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer)))
    assert client.compare("octo/app", SHA1, SHA2) == expected


@pytest.mark.parametrize("base, head", [("main", SHA2), (SHA1, "HEAD~1"), (SHA1, "../../x"), (None, SHA2), (SHA1[:7], SHA2)])
def test_compare_only_accepts_full_commit_ids(base, head):
    seen = []
    client = GitHubClient("t", base_url="https://api.test",
                          transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={})))
    with pytest.raises(GitHubError):
        client.compare("octo/app", base, head)
    assert seen == []


def test_compare_refuses_an_answer_that_is_not_an_object():
    client = GitHubClient("t", base_url="https://api.test",
                          transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])))
    with pytest.raises(GitHubError):
        client.compare("octo/app", SHA1, SHA2)


# --- what gets reviewed -------------------------------------------------------------------------

def test_the_first_review_covers_the_whole_pull_request(client, sf, keypair):
    github = GitHub()
    cs = first_push(client, sf, github, keypair)
    assert github.compare_paths == []
    assert files_of(sf, cs) == [("a.py", PR_V1, None)]
    assert event_of(sf, cs).base_sha is None


def test_a_later_push_reviews_only_what_changed_since_the_last_review(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair)
    llm = StructuredLLM()
    cs = second_push(client, sf, github, keypair, llm)
    assert github.compare_paths == [f"/repos/octo/app/compare/{SHA1}...{SHA2}"]
    assert files_of(sf, cs) == [("a.py", SINCE_V1, PR_V2)]  # reviewed the increment, remembers the full diff
    assert event_of(sf, cs).base_sha == SHA1
    assert llm.calls == ["a.py"]


def test_the_third_push_builds_on_the_second(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair)
    second_push(client, sf, github, keypair)
    cs = second_push(client, sf, github, keypair, sha=SHA3)
    assert github.compare_paths[-1] == f"/repos/octo/app/compare/{SHA2}...{SHA3}"
    assert event_of(sf, cs).base_sha == SHA2


def test_files_untouched_by_the_push_are_not_reviewed_again(client, sf, keypair):
    github = GitHub()
    github.files = [{"filename": "a.py", "patch": PR_V1}, {"filename": "b.py", "patch": PR_V1}]
    push(client, sf, github, keypair, SHA1, action="opened")
    github.files = [{"filename": "a.py", "patch": PR_V2}, {"filename": "b.py", "patch": PR_V1}]
    llm = StructuredLLM()
    cs = push(client, sf, github, keypair, SHA2, llm)
    assert llm.calls == ["a.py"] and [f[0] for f in files_of(sf, cs)] == ["a.py"]


def test_changes_merged_in_from_the_base_branch_are_left_out(client, sf, keypair):
    github = GitHub(compare={"status": "ahead", "files": [
        {"filename": "a.py", "patch": SINCE_V1},
        {"filename": "from_main.py", "patch": "@@ -0,0 +1 @@\n+not part of this pull request"},
    ]})
    first_push(client, sf, github, keypair)
    cs = second_push(client, sf, github, keypair)
    assert [f[0] for f in files_of(sf, cs)] == ["a.py"]


@pytest.mark.parametrize("compare", [
    {"status": "diverged", "files": [{"filename": "a.py", "patch": SINCE_V1}]},  # force-push or rebase
    {"status": "behind", "files": []},
    {"status": "identical", "files": []},
    {"files": [{"filename": "a.py", "patch": SINCE_V1}]},
    httpx.Response(404),  # the old commit is gone
    httpx.Response(422),
    {"status": "ahead", "files": [{"filename": f"f{i}.py", "patch": SINCE_V1} for i in range(MAX_COMPARE_FILES)]},
])
def test_when_the_increment_cannot_be_trusted_everything_is_reviewed(client, sf, keypair, compare):
    github = GitHub(compare=compare)
    first_push(client, sf, github, keypair)
    cs = second_push(client, sf, github, keypair)
    assert files_of(sf, cs) == [("a.py", PR_V2, None)]
    assert event_of(sf, cs).base_sha is None
    s = sf()
    assert s.get(Changeset, cs).status == "completed"
    s.close()


def test_github_being_down_during_the_comparison_is_retried(client, sf, keypair):
    github = GitHub(compare=httpx.Response(503))
    first_push(client, sf, github, keypair)
    cs = second_push(client, sf, github, keypair)
    s = sf()
    job = s.query(Job).filter(Job.changeset_id == cs).one()
    assert job.status == "queued" and job.attempts == 1 and s.get(Changeset, cs).files == []
    s.close()


@pytest.mark.parametrize("status", ["partial", "failed", "cancelled", "running"])
def test_an_incomplete_earlier_review_is_not_built_on(client, sf, keypair, status):
    github = GitHub()
    first = first_push(client, sf, github, keypair)
    s = sf()
    s.get(Changeset, first).status = status
    s.commit()
    s.close()
    cs = second_push(client, sf, github, keypair)
    assert github.compare_paths == [] and files_of(sf, cs) == [("a.py", PR_V2, None)]


def test_reviews_of_other_pull_requests_and_installations_are_not_built_on(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair)  # octo/app #7, installation 4242
    github.files = [{"filename": "a.py", "patch": PR_V2}]
    other_pr = push(client, sf, github, keypair, SHA2, payload=app_pr(sha=SHA2, number=8, action="synchronize"))
    other_repo = push(client, sf, github, keypair, SHA2,
                      payload=app_pr(sha=SHA2, repo="octo/lib", repo_id=2, action="synchronize"))
    other_install = push(client, sf, github, keypair, SHA3,
                         payload=app_pr(sha=SHA3, installation_id=7, action="synchronize"))
    assert github.compare_paths == []
    assert [event_of(sf, cs).base_sha for cs in (other_pr, other_repo, other_install)] == [None, None, None]


def test_a_push_with_nothing_new_for_this_pull_request_reviews_nothing(client, sf, keypair):
    github = GitHub(compare={"status": "ahead", "files": [{"filename": "from_main.py", "patch": "@@ -0,0 +1 @@\n+x"}]})
    first_push(client, sf, github, keypair)
    llm = StructuredLLM()
    cs = second_push(client, sf, github, keypair, llm)
    event = event_of(sf, cs)
    assert llm.calls == [] and files_of(sf, cs) == []
    assert "Nothing new to review" in event.notes and event.base_sha == SHA1
    assert event.review_status == "skipped" and len(github.accepted_reviews) == 1  # only the first push's


def test_a_repository_webhook_is_reviewed_incrementally_too(sf):
    s = sf()
    row, _ = create_api_key(s, "owner")
    key_id = row.id
    s.close()
    github = GitHub()
    pat = GitHubClient("ghp_x", base_url="https://api.test", transport=httpx.MockTransport(github.handler))
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False,
                               github_webhook_secret=SECRET, webhook_key_id=key_id)) as c:
        github.files = [{"filename": "a.py", "patch": PR_V1}]
        deliver(c, pr_payload(sha=SHA1))
        Worker(sf, lambda: StructuredLLM(), prepare=GitHubPreparer(pat)).drain()
        github.files = [{"filename": "a.py", "patch": PR_V2}]
        cs = deliver(c, pr_payload(sha=SHA2, action="synchronize")).json()["changeset_id"]
        Worker(sf, lambda: StructuredLLM(), prepare=GitHubPreparer(pat)).drain()
    assert files_of(sf, cs) == [("a.py", SINCE_V1, PR_V2)]


def test_the_events_endpoint_shows_what_a_review_was_based_on(sf, keypair):
    s = sf()
    row, key = create_api_key(s, "reader")
    key_id = row.id
    s.close()
    github = GitHub()
    with TestClient(create_app(sf, lambda: StructuredLLM(), embedded_worker=False,
                               github_webhook_secret=SECRET, webhook_key_id=key_id)) as c:
        first_push(c, sf, github, keypair)
        second_push(c, sf, github, keypair)
        events = c.get("/webhooks/github/events", headers={"X-API-Key": key}).json()
    assert [(e["head_sha"], e["base_sha"]) for e in events] == [(SHA2, SHA1), (SHA1, None)]


# --- what gets posted ------------------------------------------------------------------------------

def test_an_incremental_review_says_what_it_covered(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair)
    second_push(client, sf, github, keypair, StructuredLLM(finding(line=5, title="About x")))
    first, second = github.accepted_reviews
    assert "Reviewed 1 file at `1111111`" in first["body"]
    assert "Reviewed the changes since `1111111` in 1 file at `2222222`" in second["body"]
    assert second["commit_id"] == SHA2 and [c["line"] for c in second["comments"]] == [5]


def test_a_finding_already_posted_is_not_posted_again(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair, StructuredLLM(finding(line=4, title="d is wrong")))
    # The second review sees line 4 again as context and reports it in other words, plus something new.
    llm = StructuredLLM(finding(line=4, title="Problem with d", severity="critical"), finding(line=5, title="x is new"))
    second_push(client, sf, github, keypair, llm)
    second = github.accepted_reviews[1]
    assert [c["line"] for c in second["comments"]] == [5]
    assert "Problem with d" not in str(second)
    assert "1 finding: 1 major." in second["body"]
    assert "1 finding already reported in an earlier review of this pull request is not repeated." in second["body"]
    # The check describes the commit, so it still counts both.
    assert github.posted_checks[1]["output"]["title"] == "2 findings: 1 critical, 1 major."
    assert github.posted_checks[1]["conclusion"] == "neutral"


def test_when_everything_was_reported_before_the_review_says_so(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair, StructuredLLM(finding(line=4), finding(line=3, title="Other")))
    second_push(client, sf, github, keypair, StructuredLLM(finding(line=4), finding(line=3, title="Other")))
    second = github.accepted_reviews[1]
    assert "comments" not in second
    assert "No issues found." in second["body"] and "2 findings already reported" in second["body"] and "are not repeated" in second["body"]
    # Nothing new to say, but the commit still has the problems.
    assert github.posted_checks[1]["conclusion"] == "neutral"


def test_a_finding_that_was_never_posted_is_posted_now(client, sf, keypair):
    github = GitHub(review_answers=[httpx.Response(403)])  # the first review could not be posted
    first_push(client, sf, github, keypair, StructuredLLM(finding(line=4)))
    second_push(client, sf, github, keypair, StructuredLLM(finding(line=4)))
    (posted,) = github.accepted_reviews
    assert [c["line"] for c in posted["comments"]] == [4] and "not repeated" not in posted["body"]


def test_findings_from_another_pull_request_do_not_hide_this_ones(client, sf, keypair):
    github = GitHub()
    github.files = [{"filename": "a.py", "patch": PR_V1}]
    push(client, sf, github, keypair, SHA1, StructuredLLM(finding(line=4)), action="opened")
    push(client, sf, github, keypair, SHA2, StructuredLLM(finding(line=4)),
         payload=app_pr(sha=SHA2, number=8, action="opened"))
    assert [len(r["comments"]) for r in github.accepted_reviews] == [1, 1]


def test_a_line_outside_the_pull_requests_diff_is_reported_in_the_body(client, sf, keypair):
    # The push touched line 41. The increment shows lines 40-43, but the pull
    # request's own diff only covers 40-41, so GitHub would refuse a comment on 43.
    github = GitHub(compare={"status": "ahead", "files": [{"filename": "a.py", "patch": "@@ -40,3 +40,4 @@\n p\n+q\n r\n s"}]})
    first_push(client, sf, github, keypair)
    github.files = [{"filename": "a.py", "patch": "@@ -40,1 +40,2 @@\n p\n+q"}]
    llm = StructuredLLM(finding(line=41, title="On q"), finding(line=43, title="On s"),
                        finding(line=41, end_line=42, title="Range leaving the diff", category="style"))
    push(client, sf, github, keypair, SHA2, llm)
    second = github.accepted_reviews[1]
    assert [(c["line"], "On q" in c["body"]) for c in second["comments"]] == [(41, True)]
    assert "- **On s** (major · bug) `a.py:43`" in second["body"]
    assert "- **Range leaving the diff** (major · style) `a.py:41`" in second["body"]
    assert [outcome for _, _, outcome in github.posted_reviews] == ["ok", "ok"]  # nothing was refused


def test_without_the_pull_requests_diff_for_a_file_its_findings_go_in_the_body(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair)
    github.files = [{"filename": "a.py"}]  # GitHub gave no patch for the whole pull request (too large)
    push(client, sf, github, keypair, SHA2, StructuredLLM(finding(line=5, title="About x")))
    second = github.accepted_reviews[1]
    assert "comments" not in second and "- **About x** (major · bug) `a.py:5`" in second["body"]


def test_the_fallback_after_a_refusal_still_leaves_out_repeats(client, sf, keypair):
    github = GitHub()
    first_push(client, sf, github, keypair, StructuredLLM(finding(line=4, title="Old one")))
    github.review_answers = [httpx.Response(422)]
    second_push(client, sf, github, keypair, StructuredLLM(finding(line=4, title="Old one"), finding(line=5, title="New one")))
    second = github.accepted_reviews[1]
    assert "comments" not in second and "New one" in second["body"] and "Old one" not in second["body"]
