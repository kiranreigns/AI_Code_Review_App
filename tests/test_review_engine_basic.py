from datetime import datetime
from unittest import mock

import pytest
from git import Actor, Repo
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.db_population import populate_database
from core.diff_parser import parse_diff
from core.review_engine import (
    CommitNotFoundError,
    ReviewEngine,
    format_review,
    skip_reason,
    split_into_chunks,
)
from core.storage import store_file_commits
from db.models import Base, CodeFile, Commit, FileCommit
from git_extractor import FileChange
from services.llm_client import LLMAuthError, LLMError


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def seed(session, diffs):
    """Create one commit and a file+FileCommit per (path, diff_text)."""
    commit = Commit(hash="abc123def", message="fix things", author="a", date=datetime.now())
    session.add(commit)
    session.flush()
    for path, diff in diffs.items():
        f = CodeFile(file_path=path, content="x", language="Python", last_updated=datetime.now())
        session.add(f)
        session.flush()
        session.add(FileCommit(file_id=f.id, commit_id=commit.id, diff_text=diff))
    session.commit()
    return commit


DIFF = "@@ -1,2 +1,2 @@ def f():\n-a\n+b\n c\n"


def fake_llm(**kw):
    llm = mock.Mock(spec=["review_diff", "model", "max_diff_chars"])  # a reviewer that only returns text
    llm.model = kw.get("model", "test-model")
    llm.max_diff_chars = kw.get("max_diff_chars", 20000)
    llm.review_diff.side_effect = kw.get("side_effect", lambda path, diff, commit_message=None, context=None: f"review of {path}")
    return llm


# --- store_file_commits -------------------------------------------------

def test_store_file_commits_added_existing_and_skipped(session):
    session.add(CodeFile(file_path="a.py", content="x", language="Python"))
    session.add(Commit(hash="h1", message="m"))
    session.commit()
    changes = [
        FileChange("a.py", "h1", "diff"),
        FileChange("gone.py", "h1", "diff"),   # file not tracked
        FileChange("a.py", "missing", "diff"),  # commit not stored
    ]
    assert store_file_commits(changes, session) == {"added": 1, "existing": 0, "skipped": 2}
    assert store_file_commits(changes, session) == {"added": 0, "existing": 1, "skipped": 2}
    assert session.query(FileCommit).count() == 1


def test_populate_database_stores_diffs(session, tmp_path):
    repo = Repo.init(tmp_path)
    who = Actor("T", "t@example.com")
    (tmp_path / "a.py").write_text("x = 1\n")
    repo.index.add(["a.py"])
    repo.index.commit("first", author=who, committer=who)
    (tmp_path / "a.py").write_text("x = 2\n")
    repo.index.add(["a.py"])
    repo.index.commit("second", author=who, committer=who)

    populate_database(str(tmp_path), session)

    fcs = session.query(FileCommit).all()
    assert len(fcs) == 1  # the root commit has no parent, so no diff
    assert "+x = 2" in fcs[0].diff_text
    assert fcs[0].file.file_path == "a.py" and fcs[0].commit.message == "second"


# --- chunking / skipping -------------------------------------------------

def test_split_packs_hunks_and_respects_limit():
    text = "".join(f"@@ -{i},1 +{i},1 @@\n-a\n+b\n" for i in (1, 10, 20))
    (fd,) = parse_diff(text)
    assert len(split_into_chunks(fd, 10_000)) == 1
    chunks = split_into_chunks(fd, 30)
    assert len(chunks) == 3 and all(c.startswith("@@") for c in chunks)


def test_split_truncates_single_oversized_hunk():
    (fd,) = parse_diff("@@ -1,1 +1,1 @@\n-" + "a" * 500 + "\n+b\n")
    (chunk,) = split_into_chunks(fd, 100)
    assert chunk.endswith("[hunk truncated]")


@pytest.mark.parametrize("text,reason", [
    ("@@ -1,2 +0,0 @@\n-a\n-b\n", "deleted file"),
    (DIFF, None),
])
def test_skip_reason(text, reason):
    assert skip_reason(parse_diff(text)[0]) == reason


def test_skip_reason_binary():
    text = "diff --git a/i.png b/i.png\nBinary files a/i.png and b/i.png differ\n"
    assert skip_reason(parse_diff(text)[0]) == "binary file"


# --- pipeline ------------------------------------------------------------

def test_review_commit_reviews_each_file(session):
    seed(session, {"a.py": DIFF, "b.py": DIFF})
    llm = fake_llm()
    result = ReviewEngine(session, llm).review_commit("abc123")  # prefix works
    assert [f.file_path for f in result.files] == ["a.py", "b.py"]
    assert [f.review for f in result.files] == ["review of a.py", "review of b.py"]
    assert llm.review_diff.call_args.kwargs["commit_message"] == "fix things"


def test_skips_deleted_and_empty_diffs(session):
    seed(session, {"d.py": "@@ -1,2 +0,0 @@\n-a\n-b\n", "e.py": ""})
    llm = fake_llm()
    result = ReviewEngine(session, llm).review_commit("abc123def")
    reasons = {f.file_path: f.skipped_reason for f in result.files}
    assert reasons == {"d.py": "deleted file", "e.py": "no changes"}
    llm.review_diff.assert_not_called()


def test_one_failure_does_not_stop_others(session):
    seed(session, {"a.py": DIFF, "b.py": DIFF})

    def effect(path, diff, commit_message=None, context=None):
        if path == "a.py":
            raise LLMError("boom")
        return "ok"

    result = ReviewEngine(session, fake_llm(side_effect=effect)).review_commit("abc123")
    a, b = result.files
    assert a.error == "boom" and a.review is None
    assert b.review == "ok"


def test_auth_error_aborts(session):
    seed(session, {"a.py": DIFF, "b.py": DIFF})
    llm = fake_llm(side_effect=LLMAuthError("bad key"))
    with pytest.raises(LLMAuthError):
        ReviewEngine(session, llm).review_commit("abc123")
    assert llm.review_diff.call_count == 1


def test_large_diff_reviewed_in_parts(session):
    big = "".join(f"@@ -{i},1 +{i},1 @@\n-a\n+b\n" for i in (1, 10, 20))
    seed(session, {"a.py": big})
    llm = fake_llm(max_diff_chars=30)
    result = ReviewEngine(session, llm).review_commit("abc123")
    assert llm.review_diff.call_count == 3
    assert "(Part 1/3)" in result.files[0].review and "(Part 3/3)" in result.files[0].review


@pytest.mark.parametrize("h", ["", "nope"])
def test_unknown_commit(session, h):
    seed(session, {"a.py": DIFF})
    with pytest.raises(CommitNotFoundError):
        ReviewEngine(session, fake_llm()).review_commit(h)


def test_ambiguous_prefix(session):
    session.add_all([Commit(hash="aa1", message="m"), Commit(hash="aa2", message="m")])
    session.commit()
    with pytest.raises(CommitNotFoundError, match="2 commits"):
        ReviewEngine(session, fake_llm()).find_commit("aa")


def test_format_review(session):
    seed(session, {"a.py": DIFF, "d.py": "@@ -1,1 +0,0 @@\n-a\n"})
    out = format_review(ReviewEngine(session, fake_llm()).review_commit("abc123"))
    assert "=== a.py ===" in out and "review of a.py" in out and "Skipped: deleted file" in out
