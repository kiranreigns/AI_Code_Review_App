import pytest
from contextlib import contextmanager

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.worker import Worker
from db.models import Base, Changeset
from services.llm_client import LLMAuthError, LLMError

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"


class FakeLLM:
    def __init__(self, fail_paths=(), auth_fail_paths=()):
        self.calls = []
        self.fail_paths = set(fail_paths)
        self.auth_fail_paths = set(auth_fail_paths)

    def review_diff(self, file_path, diff, commit_message=None, context=None):
        self.calls.append((file_path, commit_message))
        if file_path in self.auth_fail_paths:
            raise LLMAuthError("bad key")
        if file_path in self.fail_paths:
            raise LLMError("model exploded")
        return f"review of {file_path}"


@pytest.fixture
def session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def api_key(session_factory):
    s = session_factory()
    _, key = create_api_key(s, "test")
    s.close()
    return key


@pytest.fixture
def llm():
    return FakeLLM()


@contextmanager
def make_client(session_factory, api_key, llm):
    app = create_app(session_factory=session_factory, llm_factory=lambda: llm, embedded_worker=False)
    with TestClient(app, headers={"X-API-Key": api_key}) as c:
        c.sf, c.llm = session_factory, llm
        yield c


@pytest.fixture
def client(session_factory, api_key, llm):
    with make_client(session_factory, api_key, llm) as c:
        yield c


def run_worker(client):
    """Reviews are done by a worker, not the request. Run queued jobs now."""
    return Worker(client.sf, lambda: client.llm).drain()


def submit(client, files, message=None):
    body = {"files": [{"path": p, "diff": d} for p, d in files]}
    if message is not None:
        body["commit_message"] = message
    return client.post("/changesets", json=body)


def test_root_points_to_the_docs(client):
    r = client.get("/")
    assert r.status_code == 200
    assert r.json()["docs"] == "/docs"


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


# --- validation ------------------------------------------------------------

@pytest.mark.parametrize(
    "body",
    [
        {},
        {"files": []},
        {"files": [{"path": "", "diff": DIFF}]},
        {"files": [{"path": "   ", "diff": DIFF}]},
        {"files": [{"path": "a.py", "diff": ""}]},
        {"files": [{"path": "a.py", "diff": "   \n"}]},
        {"files": [{"path": "a.py", "diff": "just some text, not a diff"}]},
        {"files": [{"path": "a.py", "diff": "@@ -1,x +1 @@\n+a"}]},
        {"files": [{"path": "a.py"}]},
        {"files": [{"path": "a.py", "diff": DIFF}, {"path": "a.py", "diff": DIFF}]},
        {"files": "nope"},
    ],
)
def test_invalid_submissions_are_rejected_with_422(client, body):
    assert client.post("/changesets", json=body).status_code == 422


def test_diff_spanning_several_files_is_rejected(client):
    two_files = (
        "diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
        "diff --git a/y b/y\n--- a/y\n+++ b/y\n@@ -1 +1 @@\n-a\n+b\n"
    )
    r = submit(client, [("x", two_files)])
    assert r.status_code == 422
    assert "exactly one file" in r.text


def test_too_many_files_rejected(client):
    r = submit(client, [(f"f{i}.py", DIFF) for i in range(51)])
    assert r.status_code == 422


def test_invalid_submission_stores_nothing(client, session_factory):
    submit(client, [("a.py", "garbage")])
    assert session_factory().query(Changeset).count() == 0


# --- submit and fetch ------------------------------------------------------

def test_submit_returns_202_and_queues_without_reviewing(client, llm):
    r = submit(client, [("a.py", DIFF), ("b.py", DIFF)], message="Fix things")
    assert r.status_code == 202
    body = r.json()
    assert body["file_count"] == 2
    assert body["status"] == "pending"
    assert r.headers["location"] == body["status_url"]
    assert llm.calls == []  # the request itself never calls the model
    assert client.get(body["status_url"]).json()["status"] == "pending"


def test_worker_completes_the_changeset(client, llm):
    r = submit(client, [("a.py", DIFF), ("b.py", DIFF)], message="Fix things")
    assert run_worker(client) == 1

    got = client.get(r.json()["status_url"]).json()
    assert got["status"] == "completed"
    assert got["commit_message"] == "Fix things"
    assert [(f["path"], f["status"], f["review"]) for f in got["files"]] == [
        ("a.py", "completed", "review of a.py"),
        ("b.py", "completed", "review of b.py"),
    ]
    assert got["completed_at"] is not None
    assert llm.calls == [("a.py", "Fix things"), ("b.py", "Fix things")]


def test_commit_message_is_optional(client):
    r = submit(client, [("a.py", DIFF)])
    run_worker(client)
    got = client.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "completed"
    assert got["commit_message"] is None


def test_unknown_changeset_is_404(client):
    assert client.get("/changesets/999").status_code == 404


def test_non_integer_id_is_422(client):
    assert client.get("/changesets/abc").status_code == 422


def test_response_does_not_leak_the_stored_diff(client):
    r = submit(client, [("a.py", DIFF)])
    assert "diff" not in client.get(f"/changesets/{r.json()['id']}").json()["files"][0]


# --- listing ---------------------------------------------------------------

def test_list_is_newest_first_and_paginated(client):
    ids = [submit(client, [("a.py", DIFF)]).json()["id"] for _ in range(3)]
    listed = client.get("/changesets").json()
    assert [c["id"] for c in listed] == ids[::-1]
    page = client.get("/changesets", params={"limit": 1, "offset": 1}).json()
    assert [c["id"] for c in page] == [ids[1]]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
def test_list_rejects_bad_paging(client, params):
    assert client.get("/changesets", params=params).status_code == 422


# --- review outcomes -------------------------------------------------------

def test_one_failing_file_gives_partial_and_does_not_stop_the_others(session_factory, api_key):
    with make_client(session_factory, api_key, FakeLLM(fail_paths={"a.py"})) as c:
        r = submit(c, [("a.py", DIFF), ("b.py", DIFF)])
        run_worker(c)
        got = c.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "partial"
    assert [f["status"] for f in got["files"]] == ["failed", "completed"]
    assert "model exploded" in got["files"][0]["error"]


def test_all_files_failing_gives_failed(session_factory, api_key):
    with make_client(session_factory, api_key, FakeLLM(fail_paths={"a.py", "b.py"})) as c:
        r = submit(c, [("a.py", DIFF), ("b.py", DIFF)])
        run_worker(c)
        assert c.get(f"/changesets/{r.json()['id']}").json()["status"] == "failed"


def test_auth_error_stops_the_run(session_factory, api_key):
    llm = FakeLLM(auth_fail_paths={"a.py"})
    with make_client(session_factory, api_key, llm) as c:
        r = submit(c, [("a.py", DIFF), ("b.py", DIFF)])
        run_worker(c)
        got = c.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "failed"
    assert got["error"] == "authentication failed"
    assert got["files"][1]["error"] == "not attempted: authentication failed"
    assert [p for p, _ in llm.calls] == ["a.py"]


def test_missing_llm_client_fails_the_changeset_without_crashing(session_factory, api_key):
    def broken():
        raise RuntimeError("no API key")

    app = create_app(session_factory, broken, embedded_worker=False)
    with TestClient(app, headers={"X-API-Key": api_key}) as c:
        r = submit(c, [("a.py", DIFF)])
        assert r.status_code == 202
        Worker(session_factory, broken).drain()
        got = c.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "failed"
    assert "no API key" in got["error"]
    assert got["files"][0]["status"] == "failed"


def test_deleted_and_binary_files_are_skipped_not_failed(client, llm):
    deleted = "@@ -1,2 +0,0 @@\n-a\n-b\n"
    binary = "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"
    r = submit(client, [("gone.py", deleted), ("i.png", binary), ("ok.py", DIFF)])
    run_worker(client)
    got = client.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "completed"
    assert [f["status"] for f in got["files"]] == ["skipped", "skipped", "completed"]
    assert [p for p, _ in llm.calls] == ["ok.py"]


def test_large_diff_is_reviewed_in_parts(client, llm):
    hunks = []
    for i in range(3):
        start = i * 1000 + 1
        body = "\n".join("+" + "x" * 99 for _ in range(100))
        hunks.append(f"@@ -{start},0 +{start},100 @@\n{body}")
    r = submit(client, [("big.py", "\n".join(hunks))])
    run_worker(client)
    got = client.get(f"/changesets/{r.json()['id']}").json()
    assert got["status"] == "completed"
    assert len(llm.calls) > 1
    assert "(Part 1/" in got["files"][0]["review"]


def test_per_key_limit_on_unfinished_changesets(session_factory, api_key, llm):
    app = create_app(session_factory, lambda: llm, embedded_worker=False, max_active_per_key=2)
    with TestClient(app, headers={"X-API-Key": api_key}) as c:
        assert submit(c, [("a.py", DIFF)]).status_code == 202
        assert submit(c, [("a.py", DIFF)]).status_code == 202
        r = submit(c, [("a.py", DIFF)])
        assert r.status_code == 429
        assert r.headers["retry-after"]
        Worker(session_factory, lambda: llm).drain()  # finishing work frees capacity
        assert submit(c, [("a.py", DIFF)]).status_code == 202
