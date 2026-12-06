import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import core.worker as worker_module
from api.main import create_app
from core import job_queue
from core.api_keys import create_api_key
from core.changeset_review import LeaseLost, run_changeset_review
from core.job_queue import claim_next, complete, enqueue, extend_lease, retry_or_fail, utcnow
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"


class LLM:
    def __init__(self, on_call=None):
        self.calls = []
        self.on_call = on_call

    def review_diff(self, file_path, diff, commit_message=None, context=None):
        self.calls.append(file_path)
        if self.on_call:
            self.on_call(file_path)
        return f"review of {file_path}"


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def s(sf):
    session = sf()
    yield session
    session.close()


def add_changeset(session, paths=("a.py",), max_attempts=3):
    cs = Changeset(status="pending", files=[ChangesetFile(path=p, diff_text=DIFF) for p in paths])
    session.add(cs)
    session.flush()
    job = enqueue(session, cs.id, max_attempts=max_attempts)
    session.commit()
    return cs.id, job.id


def job_of(session, job_id):
    session.expire_all()
    return session.get(Job, job_id)


def changeset_of(session, cs_id):
    session.expire_all()
    return session.get(Changeset, cs_id)


# --- claiming ---------------------------------------------------------------

def test_claim_marks_the_job_running_with_a_lease(s):
    _, job_id = add_changeset(s)
    now = utcnow()
    job = claim_next(s, "w1", lease_seconds=60, now=now)
    assert (job.id, job.status, job.locked_by, job.attempts) == (job_id, "running", "w1", 1)
    assert job.lease_expires_at == now + timedelta(seconds=60)


def test_nothing_to_claim(s):
    assert claim_next(s, "w1") is None


def test_a_claimed_job_cannot_be_claimed_again(s):
    add_changeset(s)
    assert claim_next(s, "w1") is not None
    assert claim_next(s, "w2") is None


def test_oldest_job_first(s):
    ids = [add_changeset(s)[1] for _ in range(3)]
    assert [claim_next(s, "w").id for _ in range(3)] == ids


def test_jobs_wait_until_run_after(s):
    _, job_id = add_changeset(s)
    now = utcnow()
    s.query(Job).update({"run_after": now + timedelta(seconds=60)})
    s.commit()
    assert claim_next(s, "w", now=now) is None
    assert claim_next(s, "w", now=now + timedelta(seconds=61)).id == job_id


def test_enqueue_does_not_commit(sf):
    s1, s2 = sf(), sf()
    cs = Changeset(status="pending")
    s1.add(cs)
    s1.flush()
    enqueue(s1, cs.id)
    s1.rollback()
    assert s2.query(Job).count() == 0  # queued if and only if stored


def test_one_job_per_changeset(s):
    cs_id, _ = add_changeset(s)
    enqueue(s, cs_id)
    with pytest.raises(Exception):
        s.commit()


# --- crash recovery ---------------------------------------------------------

def test_a_job_with_an_expired_lease_is_taken_over(s):
    _, job_id = add_changeset(s)
    t0 = utcnow()
    claim_next(s, "dead-worker", lease_seconds=60, now=t0)
    assert claim_next(s, "w2", now=t0 + timedelta(seconds=30)) is None  # still leased
    job = claim_next(s, "w2", now=t0 + timedelta(seconds=61))
    assert (job.id, job.locked_by, job.attempts) == (job_id, "w2", 2)


def test_a_job_that_keeps_killing_workers_is_failed_and_its_changeset_with_it(s):
    cs_id, job_id = add_changeset(s, paths=("a.py", "b.py"), max_attempts=2)
    t = utcnow()
    for attempt in range(2):
        assert claim_next(s, f"w{attempt}", lease_seconds=10, now=t) is not None
        t += timedelta(seconds=11)  # the worker dies; its lease runs out
    assert claim_next(s, "w9", now=t) is None

    job = job_of(s, job_id)
    assert job.status == "failed" and "stopped responding" in job.last_error
    cs = changeset_of(s, cs_id)
    assert cs.status == "failed" and cs.completed_at is not None
    assert [f.status for f in cs.files] == ["failed", "failed"]


def test_giving_up_keeps_files_that_were_already_reviewed(s):
    cs_id, _ = add_changeset(s, paths=("a.py", "b.py"), max_attempts=1)
    f = s.query(ChangesetFile).first()
    f.status, f.review_text = "completed", "kept"
    s.commit()
    t = utcnow()
    claim_next(s, "w", lease_seconds=1, now=t)
    claim_next(s, "w2", now=t + timedelta(seconds=5))
    assert [(x.status, x.review_text) for x in changeset_of(s, cs_id).files] == [
        ("completed", "kept"),
        ("failed", None),
    ]


# --- leases, completion, retry ----------------------------------------------

def test_only_the_owner_can_extend_or_complete(s):
    _, job_id = add_changeset(s)
    t0 = utcnow()
    claim_next(s, "w1", lease_seconds=10, now=t0)
    assert extend_lease(s, job_id, "w1", 100) is True
    assert extend_lease(s, job_id, "intruder", 100) is False
    assert complete(s, job_id, "intruder") is False
    assert job_of(s, job_id).status == "running"
    assert complete(s, job_id, "w1") is True
    assert job_of(s, job_id).status == "done"
    assert extend_lease(s, job_id, "w1", 100) is False  # finished


def test_a_worker_that_lost_its_job_cannot_extend_it(s):
    _, job_id = add_changeset(s)
    t0 = utcnow()
    claim_next(s, "slow", lease_seconds=10, now=t0)
    claim_next(s, "fast", now=t0 + timedelta(seconds=11))
    assert extend_lease(s, job_id, "slow", 100) is False
    assert complete(s, job_id, "slow") is False
    assert extend_lease(s, job_id, "fast", 100) is True


def test_a_failed_run_is_requeued_with_backoff(s):
    _, job_id = add_changeset(s)
    job = claim_next(s, "w1")
    before = utcnow()
    assert retry_or_fail(s, job, "w1", "boom") == "queued"
    job = job_of(s, job_id)
    assert (job.status, job.locked_by, job.last_error) == ("queued", None, "boom")
    assert job.run_after >= before + timedelta(seconds=job_queue.RETRY_BASE_SECONDS - 1)
    assert claim_next(s, "w2") is None  # not due yet


def test_backoff_grows_with_each_attempt(s):
    _, job_id = add_changeset(s, max_attempts=5)
    delays = []
    for _ in range(3):
        job = claim_next(s, "w", now=utcnow() + timedelta(days=1))
        retry_or_fail(s, job, "w", "boom")
        delays.append((job_of(s, job_id).run_after - utcnow()).total_seconds())
        s.query(Job).update({"run_after": None})
        s.commit()
    assert delays[0] < delays[1] < delays[2]


def test_a_run_that_fails_on_its_last_attempt_fails_for_good(s):
    cs_id, job_id = add_changeset(s, max_attempts=1)
    job = claim_next(s, "w1")
    assert retry_or_fail(s, job, "w1", "boom") == "failed"
    assert job_of(s, job_id).status == "failed"
    cs = changeset_of(s, cs_id)
    assert cs.status == "failed" and "boom" in cs.error


def test_retry_or_fail_ignores_a_worker_that_lost_the_job(s):
    _, job_id = add_changeset(s)
    t0 = utcnow()
    old = claim_next(s, "slow", lease_seconds=1, now=t0)
    claim_next(s, "fast", now=t0 + timedelta(seconds=5))
    assert retry_or_fail(s, old, "slow", "boom") == "running"
    assert job_of(s, job_id).locked_by == "fast"


# --- no job runs twice ------------------------------------------------------

def test_concurrent_workers_never_claim_the_same_job(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'q.db'}", connect_args={"check_same_thread": False, "timeout": 30}
    )
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autoflush=False)
    setup = maker()
    expected = {add_changeset(setup)[1] for _ in range(24)}
    setup.close()

    claimed, lock = [], threading.Lock()

    def work(name):
        session = maker()
        try:
            idle = 0
            while idle < 3:
                try:
                    job = claim_next(session, name)
                except OperationalError:  # SQLite lock contention; the worker loop retries
                    session.rollback()
                    continue
                if job is None:
                    idle += 1
                    continue
                with lock:
                    claimed.append(job.id)
        finally:
            session.close()

    threads = [threading.Thread(target=work, args=(f"w{i}",)) for i in range(4)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sorted(claimed) == sorted(expected)  # every job exactly once


# --- the worker -------------------------------------------------------------

def test_worker_runs_a_job_to_completion(sf, s):
    cs_id, job_id = add_changeset(s, paths=("a.py", "b.py"))
    llm = LLM()
    assert Worker(sf, lambda: llm).drain() == 1
    assert changeset_of(s, cs_id).status == "completed"
    assert job_of(s, job_id).status == "done"
    assert llm.calls == ["a.py", "b.py"]


def test_worker_with_an_empty_queue(sf):
    assert Worker(sf, lambda: LLM()).process_one() is False
    assert Worker(sf, lambda: LLM()).drain() == 0


def test_a_review_failure_is_a_result_not_a_job_failure(sf, s):
    def broken():
        raise RuntimeError("no key")

    cs_id, job_id = add_changeset(s)
    Worker(sf, broken).drain()
    assert changeset_of(s, cs_id).status == "failed"
    assert job_of(s, job_id).status == "done"  # handled, so the job is not retried


def test_unexpected_errors_requeue_the_job_and_it_succeeds_later(sf, s, monkeypatch):
    cs_id, job_id = add_changeset(s)
    real = worker_module.run_changeset_review
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("database went away")
        return real(*args, **kwargs)

    monkeypatch.setattr(worker_module, "run_changeset_review", flaky)
    w = Worker(sf, lambda: LLM())
    assert w.process_one() is True
    job = job_of(s, job_id)
    assert job.status == "queued" and "database went away" in job.last_error
    assert changeset_of(s, cs_id).status != "completed"

    assert w.process_one() is False  # backing off
    s.query(Job).update({"run_after": utcnow() - timedelta(seconds=1)})
    s.commit()
    assert w.process_one() is True
    assert changeset_of(s, cs_id).status == "completed"
    assert job_of(s, job_id).status == "done" and job_of(s, job_id).attempts == 2


def test_a_job_that_always_raises_ends_up_failed(sf, s, monkeypatch):
    cs_id, job_id = add_changeset(s, max_attempts=2)
    monkeypatch.setattr(
        worker_module, "run_changeset_review", lambda *a, **k: (_ for _ in ()).throw(OSError("disk"))
    )
    w = Worker(sf, lambda: LLM())
    for _ in range(2):
        w.process_one()
        s.query(Job).filter(Job.status == "queued").update({"run_after": None})
        s.commit()
    assert job_of(s, job_id).status == "failed"
    assert changeset_of(s, cs_id).status == "failed"


def test_a_new_worker_resumes_after_a_crash_without_repeating_finished_files(sf, s):
    cs_id, job_id = add_changeset(s, paths=("a.py", "b.py"))
    # Worker 1 claimed the job, reviewed a.py, then died.
    t0 = utcnow() - timedelta(minutes=30)
    claim_next(s, "dead", lease_seconds=60, now=t0)
    f = s.query(ChangesetFile).filter_by(path="a.py").one()
    f.status, f.review_text = "completed", "review before the crash"
    s.commit()

    llm = LLM()
    assert Worker(sf, lambda: llm, worker_id="w2").drain() == 1
    assert llm.calls == ["b.py"]  # a.py was not reviewed (or paid for) again
    cs = changeset_of(s, cs_id)
    assert cs.status == "completed"
    assert [f.review_text for f in cs.files] == ["review before the crash", "review of b.py"]
    assert job_of(s, job_id).attempts == 2


def test_a_worker_stops_when_it_loses_the_lease_mid_run(sf, s):
    cs_id, job_id = add_changeset(s, paths=("a.py", "b.py", "c.py"))

    def steal_after_first_file(path):
        if path == "a.py":
            other = sf()
            other.query(Job).update({"locked_by": "someone-else"})
            other.commit()
            other.close()

    llm = LLM(on_call=steal_after_first_file)
    Worker(sf, lambda: llm, worker_id="slow").process_one()
    assert llm.calls == ["a.py"]  # stopped before b.py
    job = job_of(s, job_id)
    assert job.status == "running" and job.locked_by == "someone-else"  # not touched


def test_the_review_task_does_nothing_for_a_finished_changeset(sf, s):
    cs_id, _ = add_changeset(s)
    s.query(Changeset).update({"status": "completed"})
    s.commit()
    llm = LLM()
    run_changeset_review(cs_id, sf, lambda: llm)
    assert llm.calls == []


def test_heartbeat_false_raises_lease_lost(sf, s):
    cs_id, _ = add_changeset(s)
    with pytest.raises(LeaseLost):
        run_changeset_review(cs_id, sf, lambda: LLM(), heartbeat=lambda: False)


def test_invalid_worker_settings(sf):
    with pytest.raises(ValueError):
        Worker(sf, lambda: LLM(), poll_interval=0)
    with pytest.raises(ValueError):
        Worker(sf, lambda: LLM(), lease_seconds=-1)


def test_run_forever_processes_jobs_and_stops_on_request(sf, s):
    cs_id, _ = add_changeset(s)
    w = Worker(sf, lambda: LLM(), poll_interval=0.05)
    t = threading.Thread(target=w.run_forever)
    t.start()
    deadline = time.time() + 5
    while changeset_of(s, cs_id).status != "completed" and time.time() < deadline:
        time.sleep(0.05)
    w.stop()
    t.join(5)
    assert not t.is_alive()
    assert changeset_of(s, cs_id).status == "completed"


def test_run_forever_survives_loop_errors(sf, monkeypatch):
    w = Worker(sf, lambda: LLM(), poll_interval=0.01)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise OperationalError("select", {}, Exception("db down"))
        w.stop()
        return False

    monkeypatch.setattr(w, "process_one", flaky)
    w.run_forever()
    assert calls["n"] == 3


# --- embedded worker (local development) --------------------------------------

def test_embedded_worker_reviews_submitted_changesets(sf):
    s0 = sf()
    _, key = create_api_key(s0, "dev")
    s0.close()
    app = create_app(sf, lambda: LLM(), embedded_worker=True, worker_poll_interval=0.05)
    with TestClient(app, headers={"X-API-Key": key}) as c:
        url = c.post("/changesets", json={"files": [{"path": "a.py", "diff": DIFF}]}).json()["status_url"]
        deadline = time.time() + 5
        status = None
        while time.time() < deadline:
            status = c.get(url).json()["status"]
            if status == "completed":
                break
            time.sleep(0.05)
    assert status == "completed"


def test_embedded_worker_is_off_by_default(sf, monkeypatch):
    monkeypatch.delenv("EMBEDDED_WORKER", raising=False)
    s0 = sf()
    _, key = create_api_key(s0, "dev")
    s0.close()
    with TestClient(create_app(sf, lambda: LLM()), headers={"X-API-Key": key}) as c:
        url = c.post("/changesets", json={"files": [{"path": "a.py", "diff": DIFF}]}).json()["status_url"]
        time.sleep(0.3)
        assert c.get(url).json()["status"] == "pending"


@pytest.mark.parametrize("value, expected", [("true", True), ("1", True), ("YES", True), ("", False), ("no", False)])
def test_embedded_worker_env_flag(sf, monkeypatch, value, expected):
    from api.main import _env_flag
    monkeypatch.setenv("EMBEDDED_WORKER", value)
    assert _env_flag("EMBEDDED_WORKER") is expected
