import threading
from datetime import datetime
from unittest import mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import cli
from core.review_engine import CommitNotFoundError, ReviewEngine
from db.models import Base, CodeFile, Commit, FileCommit, Review
from services.llm_client import LLMAuthError, LLMError

DIFF = "@@ -1,2 +1,2 @@\n-a\n+b\n c\n"


@pytest.fixture
def session(tmp_path):
    # A file database (not :memory:) so the test is realistic about connections.
    engine = create_engine(f"sqlite:///{tmp_path / 't.db'}")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def seed_commit(session, hash_, day, paths, diff=DIFF):
    commit = Commit(hash=hash_, message=f"msg {hash_}", author="a", date=datetime(2026, 1, day))
    session.add(commit)
    session.flush()
    for path in paths:
        f = session.query(CodeFile).filter_by(file_path=path).first()
        if not f:
            f = CodeFile(file_path=path, content="a\nb\nc\n", language="Python")
            session.add(f)
            session.flush()
        session.add(FileCommit(file_id=f.id, commit_id=commit.id, diff_text=diff))
    session.commit()


def make_llm(effect=None):
    llm = mock.Mock(spec=["review_diff", "model", "max_diff_chars"], model="m", max_diff_chars=20000)
    llm.review_diff.side_effect = effect or (lambda path, diff, **kw: f"review of {path}")
    return llm


def paths_of(result):
    return [f.file_path for f in result.files]


# --- scaling: batches and parallelism --------------------------------------

def test_review_commits_batch_preserves_order(session):
    seed_commit(session, "c1", 1, ["b.py", "a.py"])
    seed_commit(session, "c2", 2, ["z.py"])
    results = ReviewEngine(session, make_llm()).review_commits(["c2", "c1"])
    assert [r.commit_hash for r in results] == ["c2", "c1"]
    assert paths_of(results[1]) == ["a.py", "b.py"]  # sorted within a commit


def test_duplicate_and_prefix_hashes_review_a_commit_once(session):
    seed_commit(session, "abcdef1", 1, ["a.py"])
    llm = make_llm()
    results = ReviewEngine(session, llm).review_commits(["abcdef1", "abc", "abcdef1"])
    assert len(results) == 1 and llm.review_diff.call_count == 1


def test_unknown_commit_in_batch_fails_before_any_model_call(session):
    seed_commit(session, "c1", 1, ["a.py"])
    llm = make_llm()
    with pytest.raises(CommitNotFoundError):
        ReviewEngine(session, llm).review_commits(["c1", "nope"])
    llm.review_diff.assert_not_called()


def test_parallel_workers_really_run_concurrently(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py", "c.py"])
    barrier = threading.Barrier(3)  # only passes if 3 calls are in flight at once

    def effect(path, diff, **kw):
        barrier.wait(timeout=5)
        return f"review of {path}"

    result = ReviewEngine(session, make_llm(effect), max_workers=3).review_commit("c1")
    assert [f.review for f in result.files] == ["review of a.py", "review of b.py", "review of c.py"]


def test_parallel_results_keep_file_order_and_are_all_stored(session):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(8)])
    engine = ReviewEngine(session, make_llm(), max_workers=4)
    result = engine.review_commit("c1")
    assert paths_of(result) == sorted(paths_of(result))
    assert all(f.review for f in result.files)
    assert session.query(Review).count() == 8 and engine.stats.reviewed == 8


def test_workers_never_touch_the_session(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])
    main = threading.get_ident()
    threads = []
    original = session.query

    def tracking_query(*a, **kw):
        threads.append(threading.get_ident())
        return original(*a, **kw)

    session.query = tracking_query
    ReviewEngine(session, make_llm(), max_workers=2).review_commit("c1")
    assert set(threads) == {main}


def test_max_files_caps_model_calls_but_not_stored_reviews(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py", "c.py"])
    llm = make_llm()
    result = ReviewEngine(session, llm, max_files=2).review_commit("c1")
    assert llm.review_diff.call_count == 2
    assert result.files[2].skipped_reason.startswith("file limit reached")
    # next run: a.py and b.py are stored, so the cap is spent on c.py only
    llm2 = make_llm()
    result2 = ReviewEngine(session, llm2, max_files=1).review_commit("c1")
    assert llm2.review_diff.call_count == 1 and result2.files[2].review


def test_progress_callback_reports_each_model_call(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])
    seen = []
    engine = ReviewEngine(session, make_llm(), progress=lambda d, t, f: seen.append((d, t, f.file_path)))
    engine.review_commit("c1")
    assert seen == [(1, 2, "a.py"), (2, 2, "b.py")]


def test_stats_count_every_outcome(session):
    seed_commit(session, "c1", 1, ["a.py"])
    seed_commit(session, "c2", 2, ["a.py", "gone.py", "bad.py"])
    session.query(FileCommit).filter(FileCommit.file.has(file_path="gone.py")).update({"diff_text": "@@ -1,1 +0,0 @@\n-a\n"}, synchronize_session=False)
    ReviewEngine(session, make_llm()).review_commit("c1")  # a.py stored for c1

    def effect(path, diff, **kw):
        if path == "bad.py":
            raise LLMError("boom")
        return "ok"

    engine = ReviewEngine(session, make_llm(effect))
    engine.review_commits(["c1", "c2"])
    s = engine.stats
    assert (s.reviewed, s.cached, s.skipped, s.failed) == (1, 1, 1, 1)


# --- error proofing ----------------------------------------------------------

@pytest.mark.parametrize("workers", [1, 3])
def test_one_failure_does_not_stop_others(session, workers):
    seed_commit(session, "c1", 1, ["a.py", "b.py", "c.py"])

    def effect(path, diff, **kw):
        if path == "b.py":
            raise LLMError("boom")
        return "ok"

    result = ReviewEngine(session, make_llm(effect), max_workers=workers).review_commit("c1")
    a, b, c = result.files
    assert a.review == "ok" and c.review == "ok" and b.error == "boom"
    assert session.query(Review).count() == 2


def test_unexpected_exception_is_contained(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])

    def effect(path, diff, **kw):
        if path == "a.py":
            raise KeyError("bug")
        return "ok"

    engine = ReviewEngine(session, make_llm(effect))
    result = engine.review_commit("c1")
    assert "unexpected error: KeyError" in result.files[0].error
    assert result.files[1].review == "ok" and engine.stats.failed == 1


def test_auth_error_stops_run_but_keeps_finished_reviews(session):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(6)])

    def effect(path, diff, **kw):
        if path == "f2.py":
            raise LLMAuthError("bad key")
        return "ok"

    llm = make_llm(effect)
    engine = ReviewEngine(session, llm)
    with pytest.raises(LLMAuthError):
        engine.review_commit("c1")
    assert llm.review_diff.call_count == 3  # f0, f1 ok, f2 fails, the rest never run
    assert session.query(Review).count() == 2  # f0 and f1 were kept
    assert engine.stats.aborted_reason == "authentication failed"

    # after fixing the key only the missing files need the model
    llm2 = make_llm()
    ReviewEngine(session, llm2).review_commit("c1")
    assert llm2.review_diff.call_count == 4


def test_auth_error_with_parallel_workers_is_consistent(session):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(8)])
    f1_done = threading.Event()

    def effect(path, diff, **kw):
        if path == "f0.py":
            f1_done.wait(timeout=5)
            raise LLMAuthError("bad key")
        if path == "f1.py":
            f1_done.set()
        return "ok"

    engine = ReviewEngine(session, make_llm(effect), max_workers=2)
    with pytest.raises(LLMAuthError):
        engine.review_commit("c1")
    # Timing decides how many other files ran, but the bookkeeping must be exact.
    reviews = session.query(Review).count()
    assert reviews >= 1 and engine.stats.reviewed == reviews
    assert engine.stats.failed == 1 and engine.stats.aborted_reason == "authentication failed"
    assert engine.stats.reviewed + engine.stats.failed + engine.stats.skipped == 8


def test_auth_error_marks_unattempted_files_as_skipped(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py", "c.py"])
    llm = make_llm(lambda path, diff, **kw: (_ for _ in ()).throw(LLMAuthError("bad key")))
    engine = ReviewEngine(session, llm)
    with pytest.raises(LLMAuthError):
        engine.review_commit("c1")
    assert llm.review_diff.call_count == 1
    assert engine.stats.skipped == 2


def test_circuit_breaker_stops_after_consecutive_failures(session):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(10)])
    llm = make_llm(lambda path, diff, **kw: (_ for _ in ()).throw(LLMError("down")))
    engine = ReviewEngine(session, llm, max_consecutive_failures=3)
    result = engine.review_commit("c1")  # does not raise: partial results are returned
    assert llm.review_diff.call_count == 3
    assert "3 failures in a row" in engine.stats.aborted_reason
    assert engine.stats.failed == 3 and engine.stats.skipped == 7
    assert sum(1 for f in result.files if f.skipped_reason) == 7


def test_a_success_resets_the_failure_streak(session):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(6)])

    def effect(path, diff, **kw):
        if path in {"f0.py", "f1.py", "f3.py", "f4.py"}:
            raise LLMError("flaky")
        return "ok"

    engine = ReviewEngine(session, make_llm(effect), max_consecutive_failures=3)
    engine.review_commit("c1")
    assert engine.stats.aborted_reason is None and engine.stats.failed == 4


def test_malformed_stored_diff_is_an_error_for_that_file_only(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])
    session.query(FileCommit).filter(FileCommit.file.has(file_path="a.py")).update(
        {"diff_text": "@@ garbage @@\n+x\n"}, synchronize_session=False)
    session.commit()
    result = ReviewEngine(session, make_llm()).review_commit("c1")
    assert "could not parse diff" in result.files[0].error
    assert result.files[1].review == "review of b.py"


def test_context_failure_falls_back_to_reviewing_without_context(session):
    seed_commit(session, "c1", 1, ["a.py"])
    gen = mock.Mock()
    gen.generate.side_effect = RuntimeError("context broke")
    llm = make_llm()
    result = ReviewEngine(session, llm, context_generator=gen).review_commit("c1")
    assert result.files[0].review and llm.review_diff.call_args.kwargs["context"] == ""


def test_storage_failure_does_not_lose_the_review(session):
    seed_commit(session, "c1", 1, ["a.py"])
    with mock.patch("core.review_engine.save_review", side_effect=OperationalError("x", {}, Exception("disk full"))):
        result = ReviewEngine(session, make_llm()).review_commit("c1")
    assert result.files[0].review == "review of a.py"
    assert session.query(Review).count() == 0
    assert session.query(Commit).count() == 1  # session is still usable after rollback


def test_unexpected_planning_error_is_contained(session):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])
    llm = make_llm()
    real = ReviewEngine._plan_file_unsafe

    def flaky(self, fc, commit, n, path):
        if path == "a.py":
            raise RuntimeError("surprise")
        return real(self, fc, commit, n, path)

    with mock.patch.object(ReviewEngine, "_plan_file_unsafe", flaky):
        result = ReviewEngine(session, llm).review_commit("c1")
    assert "could not prepare review" in result.files[0].error
    assert result.files[1].review


@pytest.mark.parametrize("kw", [{"max_workers": 0}, {"max_files": 0}, {"max_consecutive_failures": 0}])
def test_invalid_settings_rejected(session, kw):
    with pytest.raises(ValueError):
        ReviewEngine(session, make_llm(), **kw)


# --- cli ------------------------------------------------------------------------

@pytest.fixture
def cli_env(session, monkeypatch):
    maker = sessionmaker(bind=session.get_bind())
    monkeypatch.setattr(cli, "get_session", maker)
    monkeypatch.setattr(cli, "init_db", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "test")


def test_cli_summary_and_progress(session, cli_env, monkeypatch, capsys):
    seed_commit(session, "c1", 1, ["a.py", "b.py"])
    monkeypatch.setattr(cli, "LLMClient", lambda: make_llm())
    assert cli.main(["review", "c1", "--workers", "2"]) == 0
    err = capsys.readouterr().err
    assert "[2/2]" in err and "Done: 2 reviewed, 0 stored, 0 skipped, 0 failed." in err


def test_cli_exit_code_reflects_failures(session, cli_env, monkeypatch, capsys):
    seed_commit(session, "c1", 1, ["a.py"])
    monkeypatch.setattr(cli, "LLMClient", lambda: make_llm(lambda *a, **k: (_ for _ in ()).throw(LLMError("x"))))
    assert cli.main(["review", "c1"]) == 1
    assert "1 failed" in capsys.readouterr().err


def test_cli_reports_early_stop(session, cli_env, monkeypatch, capsys):
    seed_commit(session, "c1", 1, [f"f{i}.py" for i in range(8)])
    monkeypatch.setattr(cli, "LLMClient", lambda: make_llm(lambda *a, **k: (_ for _ in ()).throw(LLMError("x"))))
    assert cli.main(["review", "c1", "--workers", "1"]) == 1
    assert "Run stopped early" in capsys.readouterr().err


def test_cli_max_files(session, cli_env, monkeypatch, capsys):
    seed_commit(session, "c1", 1, ["a.py", "b.py", "c.py"])
    llm = make_llm()
    monkeypatch.setattr(cli, "LLMClient", lambda: llm)
    assert cli.main(["review", "c1", "--max-files", "1"]) == 0
    assert llm.review_diff.call_count == 1
    assert "file limit reached" in capsys.readouterr().out


@pytest.mark.parametrize("flag", [["--workers", "0"], ["--max-files", "0"]])
def test_cli_rejects_bad_numbers(session, cli_env, flag):
    assert cli.main(["review", "c1", *flag]) == 2
