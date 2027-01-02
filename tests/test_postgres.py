"""Checks that only mean something on a real Postgres server.

The rest of the suite runs on SQLite, which doesn't enforce foreign keys and
serialises writers. These tests cover what differs: migrations on Postgres,
foreign keys on delete, and workers claiming jobs at the same time.

They run when TEST_DATABASE_URL points at a Postgres database (CI sets it).
The database is wiped before every test, so never point it at real data.
"""

import hashlib
import hmac
import json
import os
import threading

import httpx
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from api.main import create_app
from core.api_keys import create_api_key
from core.github_pipeline import GitHubPreparer
from core.job_queue import claim_next, enqueue
from core.worker import Worker
from db import migrate
from db.migrate import current_revision, head_revision, upgrade
from db.models import Base, Changeset, ChangesetFile, GitHubInstallation, WebhookEvent
from services.github_client import GitHubClient
from services.review_schema import Finding, ReviewResult

URL = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not URL.startswith("postgresql"), reason="set TEST_DATABASE_URL to a Postgres database to run these"
)

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"
SECRET = "postgres-test-secret-0123456789"


class LLM:
    """Returns one finding, so the findings table and its foreign key are exercised."""

    def review_structured(self, file_path, diff, commit_message=None, context=None):
        return ReviewResult(summary=f"review of {file_path}", findings=[Finding(line=2, title="Check b")])


@pytest.fixture
def engine():
    engine = create_engine(URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    yield engine
    engine.dispose()


@pytest.fixture
def sf(engine):
    upgrade(engine)
    return sessionmaker(bind=engine, autoflush=False)


def new_key(sf, name="test"):
    s = sf()
    row, key = create_api_key(s, name)
    key_id = row.id
    s.close()
    return key_id, key


# --- migrations -----------------------------------------------------------------

def test_migrations_build_the_schema_the_models_describe(engine):
    upgrade(engine)
    assert current_revision(engine) == head_revision()
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_migrations_downgrade_and_upgrade_again(engine):
    upgrade(engine)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "base")
    assert set(inspect(engine).get_table_names()) == {"alembic_version"}
    upgrade(engine)
    assert current_revision(engine) == head_revision()


# --- the queue ------------------------------------------------------------------

def test_concurrent_workers_never_claim_the_same_job(sf):
    setup = sf()
    expected = set()
    for _ in range(40):
        cs = Changeset(status="pending", files=[ChangesetFile(path="a.py", diff_text=DIFF)])
        setup.add(cs)
        setup.flush()
        job = enqueue(setup, cs.id)
        setup.flush()
        expected.add(job.id)
    setup.commit()
    setup.close()

    claimed, errors, lock = [], [], threading.Lock()

    def work(name):
        session = sf()
        try:
            while (job := claim_next(session, name)) is not None:
                with lock:
                    claimed.append(job.id)
        except Exception as exc:  # surfaced below; a thread can't fail the test itself
            errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert sorted(claimed) == sorted(expected)  # every job once, none twice


# --- the API end to end -------------------------------------------------------------

def test_submit_review_and_delete_a_changeset(sf):
    _, key = new_key(sf)
    app = create_app(sf, lambda: LLM(), embedded_worker=False)
    with TestClient(app, headers={"X-API-Key": key}) as c:
        r = c.post("/changesets", json={"title": "t", "files": [{"path": "a.py", "diff": DIFF}]})
        assert r.status_code == 202
        cs_id = r.json()["id"]
        assert Worker(sf, lambda: LLM()).drain() == 1
        body = c.get(f"/changesets/{cs_id}").json()
        assert body["status"] == "completed"
        assert body["files"][0]["summary"] == "review of a.py"
        assert [(f["line"], f["title"]) for f in body["files"][0]["findings"]] == [(2, "Check b")]
        # Postgres enforces the foreign keys from jobs and files, which SQLite doesn't.
        assert c.delete(f"/changesets/{cs_id}").status_code == 204
        assert c.get(f"/changesets/{cs_id}").status_code == 404


def test_a_webhook_delivery_is_reviewed_and_its_changeset_can_be_deleted(sf):
    owner_id, key = new_key(sf, "github-webhook")
    app = create_app(sf, lambda: LLM(), embedded_worker=False,
                     github_webhook_secret=SECRET, webhook_key_id=owner_id)
    payload = {
        "action": "opened", "number": 3,
        "pull_request": {"number": 3, "title": "Fix", "draft": False, "head": {"sha": "b" * 40}},
        "repository": {"full_name": "octo/app"}, "sender": {"login": "octocat"},
    }
    body = json.dumps(payload).encode()
    headers = {
        "content-type": "application/json",
        "x-github-event": "pull_request",
        "x-github-delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0958",
        "x-hub-signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
    }
    github = GitHubClient("token", base_url="https://api.test", transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=[{"filename": "a.py", "patch": DIFF.rstrip("\n")}])
    ))

    with TestClient(app, headers={"X-API-Key": key}) as c:
        r = c.post("/webhooks/github", content=body, headers=headers)
        assert r.status_code == 202, r.text
        cs_id = r.json()["changeset_id"]
        again = c.post("/webhooks/github", content=body, headers=headers)
        assert again.json()["status"] == "duplicate"

        Worker(sf, lambda: LLM(), prepare=GitHubPreparer(github)).drain()
        assert c.get(f"/changesets/{cs_id}").json()["status"] == "completed"
        assert c.get("/webhooks/github/events").json()[0]["status"] == "fetched"

        assert c.delete(f"/changesets/{cs_id}").status_code == 204
        event = c.get("/webhooks/github/events").json()[0]
        assert event["changeset_id"] is None  # history kept, link removed


def test_an_app_installation_is_recorded_and_its_pull_request_queued(sf):
    """Savepoints, BIGINT ids and the installation foreign keys, on Postgres."""
    app = create_app(sf, lambda: LLM(), embedded_worker=False, github_webhook_secret=SECRET)

    def send(c, event, payload, delivery):
        body = json.dumps(payload).encode()
        return c.post("/webhooks/github", content=body, headers={
            "content-type": "application/json", "x-github-event": event, "x-github-delivery": delivery,
            "x-hub-signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
        })

    big_id = 9_000_000_000  # larger than a 32-bit integer
    install = {"action": "created", "installation": {"id": big_id, "account": {"login": "octo", "type": "User"}},
               "repositories": [{"id": big_id + 1, "full_name": "octo/app", "private": True}]}
    pr = {"action": "opened", "number": 3, "installation": {"id": big_id},
          "pull_request": {"number": 3, "title": "Fix", "draft": False, "head": {"sha": "c" * 40}},
          "repository": {"full_name": "octo/app", "id": big_id + 1}, "sender": {"login": "octocat"}}
    with TestClient(app) as c:
        for _ in range(2):  # the second one finds the rows already there
            assert send(c, "installation", install, "72d3162e-cc78-11e3-81ab-4c9367dc0001").status_code == 200
        r = send(c, "pull_request", pr, "72d3162e-cc78-11e3-81ab-4c9367dc0002")
        assert r.status_code == 202, r.text
        assert send(c, "installation", dict(install, action="deleted"), "72d3162e-cc78-11e3-81ab-4c9367dc0003").status_code == 200

    s = sf()
    installation = s.query(GitHubInstallation).one()
    assert (installation.installation_id, installation.status) == (big_id, "deleted")
    assert [(r.github_id, r.removed_at is not None) for r in installation.repositories] == [(big_id + 1, True)]
    assert s.query(WebhookEvent).one().installation_id == installation.id
    assert s.query(Changeset).one().api_key_id is None
    s.close()


def test_a_review_is_posted_and_its_github_ids_are_stored(sf, keypair):
    """The publisher's bookkeeping (64-bit GitHub ids, commits between steps) on Postgres."""
    from core.github_publisher import GitHubPublisher
    from tests.test_github_publisher import FakeGitHub

    github = FakeGitHub()
    app = create_app(sf, lambda: LLM(), embedded_worker=False, github_webhook_secret=SECRET)
    payload = {"action": "opened", "number": 7, "installation": {"id": 9_000_000_000},
               "pull_request": {"number": 7, "title": "Fix", "draft": False, "head": {"sha": "d" * 40}},
               "repository": {"full_name": "octo/app", "id": 5}, "sender": {"login": "octocat"}}
    body = json.dumps(payload).encode()
    with TestClient(app) as c:
        r = c.post("/webhooks/github", content=body, headers={
            "content-type": "application/json", "x-github-event": "pull_request",
            "x-github-delivery": "72d3162e-cc78-11e3-81ab-4c9367dc0009",
            "x-hub-signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
        })
        assert r.status_code == 202, r.text
    github_app = github.app(keypair[0])
    Worker(sf, lambda: LLM(), prepare=GitHubPreparer(app=github_app), publish=GitHubPublisher(github_app)).drain()

    s = sf()
    event = s.query(WebhookEvent).one()
    assert (event.review_status, event.github_review_id, event.check_run_id) == ("posted", 9_000_000_001, 9_000_000_002)
    assert len(github.accepted_reviews) == 1 and github.accepted_reviews[0]["comments"][0]["line"] == 2
    s.close()


def test_a_second_push_is_reviewed_incrementally_and_repeats_are_left_out(sf, keypair):
    """The queries behind incremental reviews (previous commit, fingerprints already posted) on Postgres."""
    from core.github_publisher import GitHubPublisher
    from tests.test_incremental_reviews import PR_V1, PR_V2, SHA1, SHA2, SINCE_V1, GitHub

    class SameFinding:  # reports line 4, which both the first diff and the increment contain
        def review_structured(self, file_path, diff, commit_message=None, context=None):
            return ReviewResult(summary="s", findings=[Finding(line=4, title="Check d")])

    github = GitHub()
    app = create_app(sf, lambda: LLM(), embedded_worker=False, github_webhook_secret=SECRET)
    github_app = github.app(keypair[0])

    def push(c, sha, action, delivery, pr_patch):
        github.files = [{"filename": "a.py", "patch": pr_patch}]
        payload = {"action": action, "number": 7, "installation": {"id": 4242},
                   "pull_request": {"number": 7, "title": "Fix", "draft": False, "head": {"sha": sha}},
                   "repository": {"full_name": "octo/app", "id": 5}, "sender": {"login": "octocat"}}
        body = json.dumps(payload).encode()
        r = c.post("/webhooks/github", content=body, headers={
            "content-type": "application/json", "x-github-event": "pull_request", "x-github-delivery": delivery,
            "x-hub-signature-256": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest(),
        })
        assert r.status_code == 202, r.text
        Worker(sf, SameFinding, prepare=GitHubPreparer(app=github_app), publish=GitHubPublisher(github_app)).drain()

    with TestClient(app) as c:
        push(c, SHA1, "opened", "72d3162e-cc78-11e3-81ab-4c9367dc0011", PR_V1)
        push(c, SHA2, "synchronize", "72d3162e-cc78-11e3-81ab-4c9367dc0012", PR_V2)

    s = sf()
    first, second = s.query(WebhookEvent).order_by(WebhookEvent.id).all()
    assert (first.base_sha, second.base_sha) == (None, SHA1)
    assert s.query(ChangesetFile).filter(ChangesetFile.changeset_id == second.changeset_id).one().diff_text == SINCE_V1
    s.close()
    # The same finding is reported both times: posted once, then left out.
    assert len(github.accepted_reviews[0]["comments"]) == 1 and "comments" not in github.accepted_reviews[1]
    assert "not repeated" in github.accepted_reviews[1]["body"]


def test_signing_in_and_the_dashboard_queries_work_on_postgres(sf):
    """Sign-in, access sync, and the grouped dashboard queries, including what one tenant may not see."""
    from tests.test_accounts import FakeGitHub, make_oauth, seed_review, sign_in

    github = FakeGitHub()
    app = create_app(sf, embedded_worker=False, github_oauth=make_oauth(github))
    with TestClient(app) as client:
        people = {who: sign_in(client, who) for who in ("alice", "bob", "carol")}
        web = seed_review(sf, "acme/web", severities=("critical", "minor", "minor"))
        api_review = seed_review(sf, "acme/api", severities=("major",))
        site = seed_review(sf, "bobco/site", severities=("nit",))

        accounts = client.get("/accounts", headers=people["alice"]).json()
        assert [(a["login"], a["repository_count"]) for a in accounts] == [("acme", 2)]
        assert [(a["login"], a["repository_count"]) for a in client.get("/accounts", headers=people["carol"]).json()] \
            == [("acme", 1)]
        acme = accounts[0]["id"]

        repos = client.get(f"/accounts/{acme}/repositories", headers=people["alice"]).json()
        assert [(r["full_name"], r["review_count"], r["can_admin"]) for r in repos] \
            == [("acme/api", 1, False), ("acme/web", 1, True)]
        usage = client.get(f"/accounts/{acme}/usage", headers=people["carol"]).json()
        assert (usage["reviews"], usage["findings"]["minor"]) == (1, 2)

        assert client.get(f"/reviews/{web}", headers=people["alice"]).json()["findings"]["critical"] == 1
        for who, review in (("carol", api_review), ("alice", site), ("bob", web)):
            assert client.get(f"/reviews/{review}", headers=people[who]).status_code == 404

        repo_id = repos[1]["id"]
        assert client.patch(f"/repositories/{repo_id}", json={"auto_review": False}, headers=people["alice"]) \
            .json()["auto_review"] is False


def test_talking_to_the_bot_works_on_postgres(sf, keypair):
    """Queued comments, the commands' rows and foreign keys, and a review asked for in a comment."""
    from db.models import ChatRequest, Job, PausedPullRequest, RepositoryPreference
    from tests.test_chat import Bot

    bot = Bot(sf, keypair)
    bot.say("@my-review-app pause")
    bot.say("@my-review-app remember we use tabs")
    bot.say("@my-review-app review")
    bot.say("@my-review-app which matters most?")
    assert bot.say("@my-review-app help", comment_id=101).json()["status"] == "duplicate"
    with sf() as s:
        assert [r.status for r in s.query(ChatRequest).order_by(ChatRequest.id)] == ["answered"] * 4
        assert {j.status for j in s.query(Job)} == {"done"}
        assert s.query(PausedPullRequest).count() == s.query(RepositoryPreference).count() == 1
        assert s.query(Changeset).one().status == "completed"
    assert "we use tabs" in bot.llm.prompts[-1]
