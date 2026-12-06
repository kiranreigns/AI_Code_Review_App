import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job
from services.llm_client import LLMError

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"


class LLM:
    def __init__(self, fail=(), on_call=None):
        self.calls = []
        self.fail = set(fail)
        self.on_call = on_call

    def review_diff(self, file_path, diff, commit_message=None, context=None):
        self.calls.append(file_path)
        if self.on_call:
            self.on_call(file_path)
        if file_path in self.fail:
            raise LLMError("model exploded")
        return f"review of {file_path}"


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def make_key(sf, name="k"):
    s = sf()
    _, key = create_api_key(s, name)
    s.close()
    return key


@pytest.fixture
def app(sf):
    return create_app(sf, lambda: LLM(), embedded_worker=False)


@pytest.fixture
def client(app, sf):
    with TestClient(app, headers={"X-API-Key": make_key(sf)}) as c:
        yield c


@pytest.fixture
def other(app, sf):
    with TestClient(app, headers={"X-API-Key": make_key(sf, "other")}) as c:
        yield c


def submit(c, paths=("a.py",)):
    r = c.post("/changesets", json={"files": [{"path": p, "diff": DIFF} for p in paths]})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def work(sf, llm):
    return Worker(sf, lambda: llm).drain()


def states(c, cid):
    d = c.get(f"/changesets/{cid}").json()
    return d["status"], [(f["path"], f["status"], f["error"]) for f in d["files"]]


# --- listing with a status filter ------------------------------------------------

def test_list_can_be_filtered_by_status(client, sf):
    done = submit(client)
    work(sf, LLM())
    pending = submit(client)
    assert [c["id"] for c in client.get("/changesets", params={"status": "completed"}).json()] == [done]
    assert [c["id"] for c in client.get("/changesets", params={"status": "pending"}).json()] == [pending]
    assert client.get("/changesets", params={"status": "failed"}).json() == []


def test_list_defaults_to_ten_results(client, sf):
    from db.models import ApiKey

    s = sf()
    api_key_id = s.query(ApiKey).one().id
    s.add_all([Changeset(status="completed", api_key_id=api_key_id) for _ in range(12)])
    s.commit()
    r = client.get("/changesets")
    assert len(r.json()) == 10
    assert r.headers["x-total-count"] == "12"
    assert len(client.get("/changesets", params={"limit": 3}).json()) == 3


def test_list_is_ordered_by_creation_date_not_by_id(client, sf):
    from datetime import datetime, timedelta

    from db.models import ApiKey

    s = sf()
    api_key_id = s.query(ApiKey).one().id
    now = datetime.now()
    # Higher ids are *older* here, so ordering by id would give the wrong answer.
    s.add_all([
        Changeset(status="completed", api_key_id=api_key_id, created_at=now - timedelta(days=d))
        for d in (1, 5, 3)
    ])
    s.commit()
    listed = client.get("/changesets").json()
    assert [c["id"] for c in listed] == [1, 3, 2]


def test_changesets_created_at_the_same_instant_are_ordered_by_id(client, sf):
    from datetime import datetime

    from db.models import ApiKey

    s = sf()
    api_key_id = s.query(ApiKey).one().id
    t = datetime.now()
    s.add_all([Changeset(status="completed", api_key_id=api_key_id, created_at=t) for _ in range(3)])
    s.commit()
    assert [c["id"] for c in client.get("/changesets").json()] == [3, 2, 1]


def test_unknown_status_filter_is_422(client):
    assert client.get("/changesets", params={"status": "bogus"}).status_code == 422


def test_total_count_ignores_paging_but_respects_the_filter(client, sf):
    for _ in range(3):
        submit(client)
    work(sf, LLM())
    submit(client)
    r = client.get("/changesets", params={"limit": 1})
    assert len(r.json()) == 1 and r.headers["x-total-count"] == "4"
    r = client.get("/changesets", params={"status": "completed", "limit": 1})
    assert r.headers["x-total-count"] == "3"


def test_total_count_only_counts_your_own(client, other):
    submit(client)
    assert other.get("/changesets").headers["x-total-count"] == "0"


# --- cancel ---------------------------------------------------------------------

def test_cancelling_a_pending_changeset_skips_its_files_and_frees_the_queue(client, sf):
    cid = submit(client, ("a.py", "b.py"))
    r = client.post(f"/changesets/{cid}/cancel")
    assert r.status_code == 200
    assert r.json()["status"] == "cancelled" and r.json()["completed_at"]
    assert states(client, cid) == (
        "cancelled",
        [("a.py", "skipped", "cancelled"), ("b.py", "skipped", "cancelled")],
    )
    s = sf()
    assert s.query(Job).one().status == "done"  # no worker will pick it up
    llm = LLM()
    assert work(sf, llm) == 0
    assert llm.calls == []  # and nothing was sent to the model


def test_cancelling_twice_is_fine(client):
    cid = submit(client)
    assert client.post(f"/changesets/{cid}/cancel").status_code == 200
    assert client.post(f"/changesets/{cid}/cancel").status_code == 200


def test_a_finished_changeset_cannot_be_cancelled(client, sf):
    cid = submit(client)
    work(sf, LLM())
    r = client.post(f"/changesets/{cid}/cancel")
    assert r.status_code == 409 and "completed" in r.json()["detail"]
    assert states(client, cid)[0] == "completed"


def test_cancelling_frees_capacity(sf):
    app = create_app(sf, lambda: LLM(), embedded_worker=False, max_active_per_key=1)
    with TestClient(app, headers={"X-API-Key": make_key(sf)}) as c:
        cid = submit(c)
        assert c.post("/changesets", json={"files": [{"path": "a.py", "diff": DIFF}]}).status_code == 429
        c.post(f"/changesets/{cid}/cancel")
        assert c.post("/changesets", json={"files": [{"path": "a.py", "diff": DIFF}]}).status_code == 202


def test_cancelling_a_running_changeset_stops_after_the_current_file(client, sf):
    cid = submit(client, ("a.py", "b.py", "c.py"))

    def cancel_during_first_file(path):
        if path == "a.py":
            assert client.post(f"/changesets/{cid}/cancel").status_code == 200

    llm = LLM(on_call=cancel_during_first_file)
    work(sf, llm)

    assert llm.calls == ["a.py"]  # b.py and c.py were never sent to the model
    status, files = states(client, cid)
    assert status == "cancelled"  # not overwritten when the worker finished
    assert files[0][1] == "completed"  # the file in flight keeps its review
    assert client.get(f"/changesets/{cid}").json()["files"][0]["review"] == "review of a.py"
    assert files[1:] == [("b.py", "skipped", "cancelled"), ("c.py", "skipped", "cancelled")]
    assert sf().query(Job).one().status == "done"


def test_a_cancel_that_arrives_as_the_last_file_finishes_wins(client, sf):
    cid = submit(client, ("a.py", "b.py"))

    def cancel_during_last_file(path):
        if path == "b.py":
            client.post(f"/changesets/{cid}/cancel")

    work(sf, LLM(on_call=cancel_during_last_file))
    assert states(client, cid)[0] == "cancelled"  # not "completed"


def test_a_cancel_just_before_the_worker_starts_is_not_undone(client, sf, monkeypatch):
    from sqlalchemy.orm import Session

    cid = submit(client)
    real_get = Session.get

    def get_then_cancel(self, *args, **kwargs):
        changeset = real_get(self, *args, **kwargs)  # the worker has read "pending"...
        other = sf()
        other.query(Changeset).update({"status": "cancelled"})  # ...then the cancel lands
        other.commit()
        other.close()
        return changeset

    monkeypatch.setattr(Session, "get", get_then_cancel)
    llm = LLM()
    from core.changeset_review import run_changeset_review

    run_changeset_review(cid, sf, lambda: llm)
    monkeypatch.undo()
    assert llm.calls == []
    assert states(client, cid)[0] == "cancelled"


def test_cancel_is_404_for_someone_elses_changeset(client, other):
    cid = submit(client)
    assert other.post(f"/changesets/{cid}/cancel").status_code == 404
    assert client.get(f"/changesets/{cid}").json()["status"] == "pending"


# --- retry ----------------------------------------------------------------------

def test_retry_reviews_only_the_failed_files_again(client, sf):
    cid = submit(client, ("a.py", "b.py", "c.py"))
    work(sf, LLM(fail={"b.py"}))
    assert states(client, cid)[0] == "partial"

    r = client.post(f"/changesets/{cid}/retry")
    assert r.status_code == 202
    assert r.json()["status"] == "pending" and r.headers["location"] == r.json()["status_url"]
    status, files = states(client, cid)
    assert status == "pending"
    assert [(p, st) for p, st, _ in files] == [("a.py", "completed"), ("b.py", "pending"), ("c.py", "completed")]

    llm = LLM()
    work(sf, llm)
    assert llm.calls == ["b.py"]  # the others were not paid for again
    got = client.get(f"/changesets/{cid}").json()
    assert got["status"] == "completed" and got["error"] is None
    assert [f["review"] for f in got["files"]] == ["review of a.py", "review of b.py", "review of c.py"]


def test_retry_gives_the_job_a_fresh_set_of_attempts(client, sf):
    cid = submit(client)
    work(sf, LLM(fail={"a.py"}))
    assert states(client, cid)[0] == "failed"
    client.post(f"/changesets/{cid}/retry")
    job = sf().query(Job).one()
    assert (job.status, job.attempts, job.locked_by, job.last_error) == ("queued", 0, None, None)


def test_a_retry_can_fail_again_and_be_retried_again(client, sf):
    cid = submit(client)
    work(sf, LLM(fail={"a.py"}))
    client.post(f"/changesets/{cid}/retry")
    work(sf, LLM(fail={"a.py"}))
    assert states(client, cid)[0] == "failed"
    assert client.post(f"/changesets/{cid}/retry").status_code == 202
    work(sf, LLM())
    assert states(client, cid)[0] == "completed"


@pytest.mark.parametrize("make_status", ["completed", "cancelled", "pending"])
def test_only_failed_or_partial_changesets_can_be_retried(client, sf, make_status):
    cid = submit(client)
    if make_status == "completed":
        work(sf, LLM())
    elif make_status == "cancelled":
        client.post(f"/changesets/{cid}/cancel")
    r = client.post(f"/changesets/{cid}/retry")
    assert r.status_code == 409 and make_status in r.json()["detail"]
    assert states(client, cid)[0] == make_status


def test_retry_is_refused_while_a_worker_still_holds_the_job(client, sf):
    cid = submit(client)
    work(sf, LLM(fail={"a.py"}))
    s = sf()
    s.query(Job).update({"status": "running", "locked_by": "w"})
    s.commit()
    assert client.post(f"/changesets/{cid}/retry").status_code == 409


def test_retry_respects_the_capacity_limit(sf):
    app = create_app(sf, lambda: LLM(), embedded_worker=False, max_active_per_key=1)
    with TestClient(app, headers={"X-API-Key": make_key(sf)}) as c:
        failed = submit(c)
        work(sf, LLM(fail={"a.py"}))
        submit(c)  # fills the one slot
        assert c.post(f"/changesets/{failed}/retry").status_code == 429
        assert states(c, failed)[0] == "failed"  # untouched


def test_retry_creates_a_job_if_there_is_none(client, sf):
    cid = submit(client)
    work(sf, LLM(fail={"a.py"}))
    s = sf()
    s.query(Job).delete()
    s.commit()
    assert client.post(f"/changesets/{cid}/retry").status_code == 202
    llm = LLM()
    work(sf, llm)
    assert llm.calls == ["a.py"]


def test_retry_is_404_for_someone_elses_changeset(client, other, sf):
    cid = submit(client)
    work(sf, LLM(fail={"a.py"}))
    assert other.post(f"/changesets/{cid}/retry").status_code == 404
    assert states(client, cid)[0] == "failed"


# --- delete ---------------------------------------------------------------------

def test_delete_removes_the_changeset_its_files_and_its_job(client, sf):
    cid = submit(client, ("a.py", "b.py"))
    work(sf, LLM())
    assert client.delete(f"/changesets/{cid}").status_code == 204
    assert client.get(f"/changesets/{cid}").status_code == 404
    assert client.get("/changesets").json() == []
    s = sf()
    assert (s.query(Changeset).count(), s.query(ChangesetFile).count(), s.query(Job).count()) == (0, 0, 0)


def test_delete_leaves_other_changesets_alone(client, sf):
    keep, gone = submit(client), submit(client)
    work(sf, LLM())
    client.delete(f"/changesets/{gone}")
    assert client.get(f"/changesets/{keep}").json()["status"] == "completed"
    s = sf()
    assert (s.query(Changeset).count(), s.query(ChangesetFile).count(), s.query(Job).count()) == (1, 1, 1)


def test_an_unfinished_changeset_must_be_cancelled_before_it_can_be_deleted(client):
    cid = submit(client)
    r = client.delete(f"/changesets/{cid}")
    assert r.status_code == 409 and "cancel" in r.json()["detail"]
    client.post(f"/changesets/{cid}/cancel")
    assert client.delete(f"/changesets/{cid}").status_code == 204


def test_delete_waits_while_a_worker_is_still_stopping(client, sf):
    cid = submit(client)
    client.post(f"/changesets/{cid}/cancel")
    s = sf()
    s.query(Job).update({"status": "running", "locked_by": "w"})  # the worker hasn't noticed yet
    s.commit()
    assert client.delete(f"/changesets/{cid}").status_code == 409
    assert client.get(f"/changesets/{cid}").status_code == 200


def test_delete_is_404_for_someone_elses_changeset(client, other, sf):
    cid = submit(client)
    work(sf, LLM())
    assert other.delete(f"/changesets/{cid}").status_code == 404
    assert client.get(f"/changesets/{cid}").status_code == 200


def test_deleting_twice_is_404(client, sf):
    cid = submit(client)
    work(sf, LLM())
    assert client.delete(f"/changesets/{cid}").status_code == 204
    assert client.delete(f"/changesets/{cid}").status_code == 404


# --- all of it needs a key ---------------------------------------------------------

@pytest.mark.parametrize("method, path", [("post", "/changesets/1/cancel"), ("post", "/changesets/1/retry"), ("delete", "/changesets/1")])
def test_management_endpoints_need_a_key(app, method, path):
    with TestClient(app) as anon:
        assert getattr(anon, method)(path).status_code == 401
