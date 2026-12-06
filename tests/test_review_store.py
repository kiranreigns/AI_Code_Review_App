from datetime import datetime
from unittest import mock

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

import cli
from core.review_engine import ReviewEngine, format_review, format_review_markdown
from core.review_store import compute_input_hash, get_cached_review, save_review
from db.models import Base, CodeFile, Commit, FileCommit, Review
from services.llm_client import LLMAuthError, LLMError

DIFF = "@@ -1,2 +1,2 @@\n-a\n+b\n c\n"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def seed(session, paths=("a.py",), message="fix", diff=DIFF):
    commit = Commit(hash="abc123", message=message, author="a", date=datetime(2026, 1, 1))
    session.add(commit)
    session.flush()
    for path in paths:
        f = CodeFile(file_path=path, content="a\nb\nc\n", language="Python")
        session.add(f)
        session.flush()
        session.add(FileCommit(file_id=f.id, commit_id=commit.id, diff_text=diff))
    session.commit()


def make_llm(model="m1", max_diff_chars=20000, side_effect=None):
    llm = mock.Mock(spec=["review_diff", "model", "max_diff_chars"], model=model, max_diff_chars=max_diff_chars)
    llm.review_diff.side_effect = side_effect or (lambda path, diff, **kw: f"review of {path}")
    return llm


def run(session, llm, **kw):
    return ReviewEngine(session, llm, **kw).review_commit("abc123")


# --- hash ----------------------------------------------------------------

def test_hash_is_stable_and_sensitive_to_every_input():
    base = ("m", "tpl", "msg", "ctx", ["d1"])
    h = compute_input_hash(*base)
    assert h == compute_input_hash(*base)
    for changed in [("m2", "tpl", "msg", "ctx", ["d1"]), ("m", "tpl2", "msg", "ctx", ["d1"]),
                    ("m", "tpl", "msg2", "ctx", ["d1"]), ("m", "tpl", "msg", "ctx2", ["d1"]),
                    ("m", "tpl", "msg", "ctx", ["d2"]), ("m", "tpl", "msg", "ctx", ["d1", "d2"])]:
        assert compute_input_hash(*changed) != h


def test_hash_does_not_confuse_field_boundaries():
    assert compute_input_hash("ab", "c", "", "", []) != compute_input_hash("a", "bc", "", "", [])


# --- store ---------------------------------------------------------------

def test_save_then_get_and_replace_stale(session):
    seed(session)
    fc = session.query(FileCommit).one()
    save_review(session, fc.id, "h1", "m1", "first")
    assert get_cached_review(session, fc.id, "h1").review_text == "first"
    assert get_cached_review(session, fc.id, "other") is None
    save_review(session, fc.id, "h2", "m1", "second")
    assert session.query(Review).count() == 1  # replaced, not duplicated
    assert get_cached_review(session, fc.id, "h1") is None
    assert get_cached_review(session, fc.id, "h2").review_text == "second"


def test_init_db_adds_reviews_table_to_existing_database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    Base.metadata.tables["code_files"].create(engine)  # an "old" database without reviews
    assert "reviews" not in inspect(engine).get_table_names()
    Base.metadata.create_all(engine)  # what init_db() does
    assert "reviews" in inspect(engine).get_table_names()


# --- pipeline caching ----------------------------------------------------

def test_second_run_makes_no_api_calls(session):
    seed(session)
    first = make_llm()
    r1 = run(session, first)
    assert first.review_diff.call_count == 1 and not r1.files[0].cached
    second = make_llm()
    r2 = run(session, second)
    second.review_diff.assert_not_called()
    assert r2.files[0].cached and r2.files[0].review == r1.files[0].review
    assert session.query(Review).count() == 1


def test_changed_model_regenerates(session):
    seed(session)
    run(session, make_llm(model="m1"))
    llm = make_llm(model="m2")
    run(session, llm)
    assert llm.review_diff.call_count == 1
    review = session.query(Review).one()
    assert review.model == "m2"


def test_changed_commit_message_regenerates(session):
    seed(session)
    run(session, make_llm())
    session.query(Commit).update({"message": "reworded"})
    session.commit()
    llm = make_llm()
    run(session, llm)
    assert llm.review_diff.call_count == 1


def test_changed_context_regenerates(session):
    seed(session)
    run(session, make_llm())
    gen = mock.Mock()
    gen.generate.return_value = "brand new context"
    llm = make_llm()
    ReviewEngine(session, llm, context_generator=gen).review_commit("abc123")
    assert llm.review_diff.call_count == 1


def test_refresh_ignores_stored_review_but_saves_new_one(session):
    seed(session)
    run(session, make_llm())
    llm = make_llm(side_effect=lambda path, diff, **kw: "fresh")
    result = run(session, llm, refresh=True)
    assert llm.review_diff.call_count == 1 and not result.files[0].cached
    assert session.query(Review).one().review_text == "fresh"


def test_failures_are_not_stored(session):
    seed(session)
    run(session, make_llm(side_effect=LLMError("boom")))
    assert session.query(Review).count() == 0
    llm = make_llm()
    run(session, llm)  # retried on the next run
    assert llm.review_diff.call_count == 1 and session.query(Review).count() == 1


def test_skipped_files_are_not_stored(session):
    seed(session, diff="@@ -1,2 +0,0 @@\n-a\n-b\n")
    run(session, make_llm())
    assert session.query(Review).count() == 0


def test_auth_abort_keeps_reviews_already_saved(session):
    seed(session, paths=("a.py", "b.py"))

    def effect(path, diff, **kw):
        if path == "b.py":
            raise LLMAuthError("bad key")
        return "ok"

    with pytest.raises(LLMAuthError):
        run(session, make_llm(side_effect=effect))
    assert session.query(Review).count() == 1  # a.py was kept

    llm = make_llm()
    run(session, llm)
    assert llm.review_diff.call_count == 1  # only b.py needs the API now


def test_multi_part_review_is_stored_whole_and_reused(session):
    big = "".join(f"@@ -{i},1 +{i},1 @@\n-a\n+b\n" for i in (1, 10, 20))
    seed(session, diff=big)
    first = make_llm(max_diff_chars=30)
    r1 = run(session, first)
    assert first.review_diff.call_count == 3
    second = make_llm(max_diff_chars=30)
    r2 = run(session, second)
    second.review_diff.assert_not_called()
    assert r2.files[0].review == r1.files[0].review and "(Part 3/3)" in r2.files[0].review


def test_each_file_is_cached_independently(session):
    seed(session, paths=("a.py", "b.py"))
    run(session, make_llm())
    assert session.query(Review).count() == 2


# --- output + cli --------------------------------------------------------

def test_formatters_mark_stored_reviews(session):
    seed(session)
    run(session, make_llm())
    result = run(session, make_llm())
    assert "(stored review)" in format_review(result)
    assert "_Stored review._" in format_review_markdown(result)
    fresh = run(session, make_llm(), refresh=True)
    assert "(stored review)" not in format_review(fresh)


def test_cli_refresh_flag(session, tmp_path, monkeypatch, capsys):
    maker = sessionmaker(bind=session.get_bind())
    monkeypatch.setattr(cli, "get_session", maker)
    monkeypatch.setattr(cli, "init_db", lambda: None)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    seed(session)
    llm = make_llm()
    monkeypatch.setattr(cli, "LLMClient", lambda: llm)

    assert cli.main(["review", "abc123"]) == 0
    assert cli.main(["review", "abc123"]) == 0
    assert llm.review_diff.call_count == 1
    assert "(stored review)" in capsys.readouterr().out
    assert cli.main(["review", "abc123", "--refresh"]) == 0
    assert llm.review_diff.call_count == 2
