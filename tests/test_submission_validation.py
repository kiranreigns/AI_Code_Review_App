import json
import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.dml import Update

import api.routes.changesets as changesets_routes
from api.main import create_app
from api.schemas import MAX_DIFF_BYTES, MAX_FILES, MAX_TOTAL_DIFF_BYTES, validate_file_path
from core.api_keys import create_api_key
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"
SURROGATE = "\ud800"  # not valid UTF-8, and it used to crash the error response


class LLM:
    def review_diff(self, file_path, diff, commit_message=None, context=None):
        return "ok"


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def key(sf):
    s = sf()
    _, k = create_api_key(s, "k")
    s.close()
    return k


@pytest.fixture
def client(sf, key):
    app = create_app(sf, lambda: LLM(), embedded_worker=False)
    with TestClient(app, headers={"X-API-Key": key}, raise_server_exceptions=False) as c:
        c.get("/changesets")  # the first request records the key's last use; get that write out of the way
        yield c


def body(**overrides):
    data = {"files": [{"path": "a.py", "diff": DIFF}]}
    data.update(overrides)
    return data


def diff_of_size(n_bytes):
    """A valid single-file diff of exactly n_bytes bytes."""
    head = "@@ -0,0 +1 @@\n+"
    return head + "x" * (n_bytes - len(head))


def post_raw(client, **data):
    """Send JSON with non-ASCII text escaped, the way a real client could."""
    return client.post(
        "/changesets",
        content=json.dumps(data, ensure_ascii=True).encode(),
        headers={"content-type": "application/json"},
    )


def count(sf, model):
    s = sf()
    try:
        return s.query(model).count()
    finally:
        s.close()


def raises(exc):
    """A stand-in function that raises."""
    def fail(*args, **kwargs):
        raise exc
    return fail


# --- title -------------------------------------------------------------------------

def test_title_is_optional(client):
    r = client.post("/changesets", json=body())
    assert r.status_code == 202
    assert client.get(r.json()["status_url"]).json()["title"] is None


@pytest.mark.parametrize("title", ["", "   ", "\n\t "])
def test_blank_titles_are_rejected(client, title):
    r = client.post("/changesets", json=body(title=title))
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "title"]


def test_title_of_200_characters_is_accepted_and_201_is_not(client):
    assert client.post("/changesets", json=body(title="t" * 200)).status_code == 202
    r = client.post("/changesets", json=body(title="t" * 201))
    assert r.status_code == 422 and r.json()["detail"][0]["loc"] == ["body", "title"]


def test_padding_does_not_count_toward_the_limit_and_is_trimmed(client):
    r = client.post("/changesets", json=body(title="  " + "t" * 200 + "  "))
    assert r.status_code == 202
    assert client.get(r.json()["status_url"]).json()["title"] == "t" * 200


@pytest.mark.parametrize("title", [5, ["x"], {"a": 1}, True])
def test_title_must_be_text(client, title):
    assert client.post("/changesets", json=body(title=title)).status_code == 422


def test_title_is_returned_and_listed(client):
    cid = client.post("/changesets", json=body(title="Fix pager")).json()["id"]
    assert client.get(f"/changesets/{cid}").json()["title"] == "Fix pager"
    assert client.get("/changesets").json()[0]["title"] == "Fix pager"


# --- author --------------------------------------------------------------------------

@pytest.mark.parametrize("email", ["dev@example.com", "first.last+tag@sub.example.co.uk", "A@Example.COM"])
def test_valid_emails_are_accepted_and_returned(client, email):
    r = client.post("/changesets", json=body(author=email))
    assert r.status_code == 202
    stored = client.get(r.json()["status_url"]).json()["author"]
    assert stored.lower() == email.lower()


@pytest.mark.parametrize(
    "email",
    [
        "not-an-email", "a@", "@example.com", "a b@example.com", "a@@example.com",
        "a@example", "a@exa mple.com", "", "   ", ".a@example.com", "a..b@example.com",
        "dev@example.com\nBcc: victim@example.com", "<dev@example.com>", "Dev <dev@example.com>",
        "a" * 250 + "@example.com", 5, ["a@b.com"],
    ],
)
def test_invalid_emails_are_rejected(client, email):
    r = client.post("/changesets", json=body(author=email))
    assert r.status_code == 422
    assert r.json()["detail"][0]["loc"] == ["body", "author"]


def test_author_is_optional(client):
    assert client.post("/changesets", json=body()).status_code == 202


def test_author_is_private_to_the_owning_key(client, sf):
    cid = client.post("/changesets", json=body(author="dev@example.com")).json()["id"]
    s = sf()
    _, other_key = create_api_key(s, "other")
    s.close()
    with TestClient(client.app, headers={"X-API-Key": other_key}) as other:
        assert other.get(f"/changesets/{cid}").status_code == 404


# --- file paths ----------------------------------------------------------------------

GOOD_PATHS = [
    "a.py", "src/app.py", "a/b/c/d.py", ".github/workflows/ci.yml", ".gitignore",
    "dir/..hidden", "a/b..c/d", "my file.py", "src/ünï.py", "x" * 100 + ".py", "a-b_c/d.e.f",
]
BAD_PATHS = [
    "../etc/passwd", "a/../../b", "a/..", "..", "../", "a/../b", "/etc/passwd", "/", "C:\\Windows\\x",
    "C:/Windows/x", "c:x", "a\\b.py", "..\\x", "a/./b", "./a.py", ".", "a//b", "dir/", "//server/share",
    "a\x00b", "a\nb", "a\rb", "a\tb", "a\x1fb", "a\x7fb", "", "   ", "a/ /b/../c",
]


@pytest.mark.parametrize("path", GOOD_PATHS)
def test_ordinary_paths_are_accepted(client, path):
    r = client.post("/changesets", json={"files": [{"path": path, "diff": DIFF}]})
    assert r.status_code == 202, r.text
    assert client.get(r.json()["status_url"]).json()["files"][0]["path"] == path


@pytest.mark.parametrize("path", BAD_PATHS)
def test_unsafe_paths_are_rejected_and_nothing_is_stored(client, sf, path):
    r = client.post("/changesets", json={"files": [{"path": path, "diff": DIFF}]})
    assert r.status_code == 422, path
    assert r.json()["detail"][0]["loc"][-1] == "path"
    assert count(sf, Changeset) == 0


def test_paths_longer_than_500_characters_are_rejected(client):
    assert client.post("/changesets", json={"files": [{"path": "a" * 501, "diff": DIFF}]}).status_code == 422
    assert client.post("/changesets", json={"files": [{"path": "a" * 500, "diff": DIFF}]}).status_code == 202


def test_one_bad_path_rejects_the_whole_request(client, sf):
    files = [{"path": "ok.py", "diff": DIFF}, {"path": "../bad.py", "diff": DIFF}]
    assert client.post("/changesets", json={"files": files}).status_code == 422
    assert count(sf, Changeset) == 0


def test_validate_file_path_trims_and_returns_the_clean_path():
    assert validate_file_path("  src/a.py  ") == "src/a.py"


# --- diff size -----------------------------------------------------------------------

def test_a_diff_of_exactly_50_kb_is_accepted_and_one_byte_more_is_not(client):
    assert MAX_DIFF_BYTES == 50 * 1024
    ok = client.post("/changesets", json={"files": [{"path": "a.py", "diff": diff_of_size(MAX_DIFF_BYTES)}]})
    assert ok.status_code == 202
    too_big = client.post("/changesets", json={"files": [{"path": "a.py", "diff": diff_of_size(MAX_DIFF_BYTES + 1)}]})
    assert too_big.status_code == 422
    assert "too large" in too_big.text


def test_the_limit_is_in_bytes_not_characters(client):
    # 30,000 characters, but each takes 2 bytes, so 60,000 bytes.
    diff = "@@ -0,0 +1 @@\n+" + "é" * 30_000
    assert len(diff) < MAX_DIFF_BYTES < len(diff.encode("utf-8"))
    r = client.post("/changesets", json={"files": [{"path": "a.py", "diff": diff}]})
    assert r.status_code == 422 and "too large" in r.text


def test_a_huge_diff_is_rejected(client):
    r = client.post("/changesets", json={"files": [{"path": "a.py", "diff": diff_of_size(1_000_000)}]})
    assert r.status_code == 422 and "too large" in r.text


def test_the_diffs_of_one_request_are_limited_in_total(client, sf):
    assert MAX_TOTAL_DIFF_BYTES == 10 * MAX_DIFF_BYTES
    ten = [{"path": f"f{i}.py", "diff": diff_of_size(MAX_DIFF_BYTES)} for i in range(10)]
    assert client.post("/changesets", json={"files": ten}).status_code == 202
    eleven = ten + [{"path": "f10.py", "diff": diff_of_size(MAX_DIFF_BYTES)}]
    r = client.post("/changesets", json={"files": eleven})
    assert r.status_code == 422 and "together" in r.text
    assert count(sf, Changeset) == 1  # only the first request was stored


def test_more_than_the_maximum_number_of_files_is_rejected(client):
    files = [{"path": f"f{i}.py", "diff": DIFF} for i in range(MAX_FILES + 1)]
    assert client.post("/changesets", json={"files": files}).status_code == 422


# --- text the database or the response can't carry -----------------------------------------

def test_a_lone_surrogate_in_a_diff_is_a_422_not_a_crash(client, sf):
    r = post_raw(client, files=[{"path": "a.py", "diff": "@@ -0,0 +1 @@\n+" + SURROGATE}])
    assert r.status_code == 422 and "unicode" in r.text.lower()
    assert SURROGATE not in r.text  # and the bad text is not echoed back
    assert count(sf, Changeset) == 0


@pytest.mark.parametrize("field", ["title", "commit_message"])
@pytest.mark.parametrize("bad", [SURROGATE, "a\x00b"])
def test_nul_and_surrogates_are_rejected_in_text_fields(client, sf, field, bad):
    r = post_raw(client, files=[{"path": "a.py", "diff": DIFF}], **{field: "x" + bad})
    assert r.status_code == 422, (field, bad)
    assert count(sf, Changeset) == 0


def test_a_surrogate_in_a_path_is_rejected(client):
    assert post_raw(client, files=[{"path": "a" + SURROGATE + ".py", "diff": DIFF}]).status_code == 422


def test_a_nul_byte_in_a_diff_is_rejected(client):
    r = post_raw(client, files=[{"path": "a.py", "diff": DIFF + "\x00"}])
    assert r.status_code == 422 and "null" in r.text


def test_a_surrogate_in_the_author_is_rejected(client):
    r = post_raw(client, files=[{"path": "a.py", "diff": DIFF}], author="a" + SURROGATE + "@example.com")
    assert r.status_code == 422


# --- error responses never echo what was sent ------------------------------------------------

def test_a_validation_error_does_not_send_a_big_diff_back(client):
    r = client.post("/changesets", json={"files": [{"path": "a.py", "diff": diff_of_size(MAX_DIFF_BYTES + 1)}]})
    assert r.status_code == 422
    assert len(r.content) < 1000
    assert "xxxxxxxx" not in r.text
    assert set(r.json()["detail"][0]) == {"type", "loc", "msg"}


def test_a_validation_error_does_not_echo_the_submitted_email(client):
    r = client.post("/changesets", json=body(author="secret-person-not-an-email"))
    assert r.status_code == 422 and "secret-person" not in r.text


# --- request body size -------------------------------------------------------------------

def test_an_oversized_request_is_refused_before_it_is_parsed(sf, key):
    app = create_app(sf, lambda: LLM(), embedded_worker=False, max_request_bytes=1000)
    with TestClient(app, headers={"X-API-Key": key}) as c:
        r = c.post("/changesets", content=b"x" * 5000, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert "too large" in r.json()["detail"]


def test_requests_within_the_limit_are_unaffected(sf, key):
    app = create_app(sf, lambda: LLM(), embedded_worker=False, max_request_bytes=5000)
    with TestClient(app, headers={"X-API-Key": key}) as c:
        assert c.post("/changesets", json=body()).status_code == 202


def test_the_default_body_limit_allows_a_maximum_size_submission(client):
    ten = [{"path": f"f{i}.py", "diff": diff_of_size(MAX_DIFF_BYTES)} for i in range(10)]
    assert client.post("/changesets", json={"files": ten}).status_code == 202


def test_the_default_body_limit_stops_a_huge_body(client):
    r = client.post("/changesets", content=b"x" * (3 * 1024 * 1024), headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_the_body_limit_can_be_set_with_an_environment_variable(sf, key, monkeypatch):
    monkeypatch.setenv("MAX_REQUEST_BYTES", "1000")
    app = create_app(sf, lambda: LLM(), embedded_worker=False)
    with TestClient(app, headers={"X-API-Key": key}) as c:
        assert c.post("/changesets", content=b"x" * 5000).status_code == 413


# --- the new fields survive the whole flow -----------------------------------------------

def test_title_and_author_survive_review(client, sf):
    cid = client.post("/changesets", json=body(title="T", author="dev@example.com")).json()["id"]
    Worker(sf, lambda: LLM()).drain()
    got = client.get(f"/changesets/{cid}").json()
    assert (got["status"], got["title"], got["author"]) == ("completed", "T", "dev@example.com")


# --- transactions ------------------------------------------------------------------------

def test_a_constraint_violation_while_saving_is_a_409_and_stores_nothing(client, sf, monkeypatch):
    monkeypatch.setattr(
        changesets_routes, "enqueue",
        raises(IntegrityError("INSERT INTO jobs", {}, Exception("UNIQUE constraint failed"))),
    )
    r = client.post("/changesets", json=body())
    assert r.status_code == 409
    assert "UNIQUE" not in r.text  # no database internals in the response
    # Rolled back, including the rows that had already been flushed.
    assert (count(sf, Changeset), count(sf, ChangesetFile), count(sf, Job)) == (0, 0, 0)


def test_the_service_keeps_working_after_a_failed_write(client, sf, monkeypatch):
    real = changesets_routes.enqueue
    monkeypatch.setattr(changesets_routes, "enqueue", raises(IntegrityError("x", {}, Exception("boom"))))
    assert client.post("/changesets", json=body()).status_code == 409
    monkeypatch.setattr(changesets_routes, "enqueue", real)
    assert client.post("/changesets", json=body()).status_code == 202
    assert count(sf, Changeset) == 1


def test_a_database_outage_on_commit_is_a_503_and_rolls_back(client, sf, monkeypatch):
    real_commit, state = Session.commit, {"failed": False}

    def commit_fails_once(self):
        if not state["failed"]:
            state["failed"] = True
            raise OperationalError("COMMIT", {}, Exception("connection to server lost: secret-host:5432"))
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", commit_fails_once)
    r = client.post("/changesets", json=body())
    assert r.status_code == 503
    assert r.headers["retry-after"]
    assert "secret-host" not in r.text  # connection details stay out of the response
    assert (count(sf, Changeset), count(sf, Job)) == (0, 0)
    assert client.post("/changesets", json=body()).status_code == 202  # and it recovers


def test_any_other_database_error_is_a_generic_500(client, sf, monkeypatch, caplog):
    monkeypatch.setattr(changesets_routes, "enqueue", raises(SQLAlchemyError("internal table name: jobs_secret")))
    with caplog.at_level(logging.ERROR):
        r = client.post("/changesets", json=body())
    assert r.status_code == 500 and r.json() == {"detail": "Database error"}
    assert "jobs_secret" in caplog.text  # logged for operators, not shown to callers
    assert count(sf, Changeset) == 0


def test_a_non_database_error_also_rolls_back(client, sf, monkeypatch):
    monkeypatch.setattr(changesets_routes, "enqueue", raises(RuntimeError("bug")))
    assert client.post("/changesets", json=body()).status_code == 500
    assert count(sf, Changeset) == 0


def test_read_endpoints_also_turn_database_outages_into_503(client, monkeypatch):
    monkeypatch.setattr(Session, "execute", raises(OperationalError("SELECT", {}, Exception("down"))))
    assert client.get("/changesets").status_code == 503


def test_a_failed_delete_leaves_the_changeset_and_its_job_intact(client, sf, monkeypatch):
    cid = client.post("/changesets", json=body()).json()["id"]
    Worker(sf, lambda: LLM()).drain()
    real, calls = Session.delete, {"n": 0}

    def second_delete_fails(self, obj, *a, **k):
        calls["n"] += 1
        if calls["n"] == 2:  # the job went first; now the changeset itself fails
            raise IntegrityError("DELETE", {}, Exception("foreign key"))
        return real(self, obj, *a, **k)

    monkeypatch.setattr(Session, "delete", second_delete_fails)
    assert client.delete(f"/changesets/{cid}").status_code == 409
    monkeypatch.undo()
    # The job's deletion was undone too.
    assert (count(sf, Changeset), count(sf, ChangesetFile), count(sf, Job)) == (1, 1, 1)
    assert client.delete(f"/changesets/{cid}").status_code == 204


def test_a_failed_cancel_is_rolled_back_as_a_whole(client, sf, monkeypatch):
    cid = client.post("/changesets", json=body()).json()["id"]
    real = Session.execute

    def file_update_fails(self, statement, *a, **k):
        if isinstance(statement, Update) and statement.table.name == "changeset_files":
            raise OperationalError("UPDATE", {}, Exception("down"))
        return real(self, statement, *a, **k)

    monkeypatch.setattr(Session, "execute", file_update_fails)
    assert client.post(f"/changesets/{cid}/cancel").status_code == 503
    monkeypatch.undo()
    # The status change that had already happened was undone as well.
    assert client.get(f"/changesets/{cid}").json()["status"] == "pending"
    assert client.post(f"/changesets/{cid}/cancel").status_code == 200


def test_a_failed_retry_changes_nothing(client, sf, monkeypatch):
    cid = client.post("/changesets", json=body()).json()["id"]
    s = sf()
    s.query(Changeset).update({"status": "failed"})
    s.query(ChangesetFile).update({"status": "failed", "error": "x"})
    s.query(Job).update({"status": "failed"})
    s.commit()
    s.close()
    real = Session.execute

    def job_update_fails(self, statement, *a, **k):
        if isinstance(statement, Update) and statement.table.name == "jobs":
            raise OperationalError("UPDATE", {}, Exception("down"))
        return real(self, statement, *a, **k)

    monkeypatch.setattr(Session, "execute", job_update_fails)
    assert client.post(f"/changesets/{cid}/retry").status_code == 503
    monkeypatch.undo()
    got = client.get(f"/changesets/{cid}").json()
    assert (got["status"], got["files"][0]["status"]) == ("failed", "failed")  # not left half-reset
    assert client.post(f"/changesets/{cid}/retry").status_code == 202


# --- transaction() on its own -------------------------------------------------------------
# Over HTTP the session is also closed at the end of the request, which rolls back too.
# These tests use one session throughout, so they notice if transaction() stops rolling back.

def test_transaction_commits_when_the_block_succeeds(sf):
    from api.db_errors import transaction

    s, other = sf(), sf()
    with transaction(s):
        s.add(Changeset(status="pending"))
    assert other.query(Changeset).count() == 1  # visible to another connection, so committed


@pytest.mark.parametrize(
    "error, expected_status",
    [
        (IntegrityError("INSERT", {}, Exception("dup")), 409),
        (RuntimeError("bug"), None),
        (OperationalError("INSERT", {}, Exception("down")), None),
    ],
)
def test_transaction_rolls_back_and_the_session_stays_usable(sf, error, expected_status):
    from fastapi import HTTPException

    from api.db_errors import transaction

    s = sf()
    expected = HTTPException if expected_status else type(error)
    with pytest.raises(expected) as caught:
        with transaction(s):
            s.add(Changeset(status="pending"))
            s.flush()  # the row is now in this session's open transaction
            raise error
    if expected_status:
        assert caught.value.status_code == expected_status
    # Without a rollback this would be 1: the flushed row would still be there.
    assert s.query(Changeset).count() == 0
    s.add(Changeset(status="pending"))  # and the same session can carry on
    s.commit()
    assert s.query(Changeset).count() == 1


def test_transaction_rolls_back_when_the_block_raises_an_http_error(sf):
    from fastapi import HTTPException

    from api.db_errors import transaction

    s = sf()
    with pytest.raises(HTTPException):
        with transaction(s):
            s.add(Changeset(status="pending"))
            s.flush()
            raise HTTPException(status_code=409, detail="nope")
    assert s.query(Changeset).count() == 0


def test_transaction_rolls_back_when_the_commit_itself_fails(sf, monkeypatch):
    from api.db_errors import transaction

    s = sf()
    real = Session.commit
    monkeypatch.setattr(Session, "commit", raises(OperationalError("COMMIT", {}, Exception("lost"))))
    with pytest.raises(OperationalError):
        with transaction(s):
            s.add(Changeset(status="pending"))
            s.flush()
    monkeypatch.setattr(Session, "commit", real)
    assert s.query(Changeset).count() == 0
