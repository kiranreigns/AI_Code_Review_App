from datetime import datetime
from unittest import mock

import pytest
from git import Actor, Repo
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import cli
import db.database as database
from db.models import Base, CodeFile, Commit, FileCommit

DIFF = "@@ -1,2 +1,2 @@\n-a\n+b\n c\n"


@pytest.fixture
def session(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine)
    monkeypatch.setattr(cli, "get_session", maker)
    monkeypatch.setattr(cli, "init_db", lambda: None)
    monkeypatch.setattr(cli, "reset_db", lambda: None)
    s = maker()
    yield s
    s.close()


@pytest.fixture
def fake_llm(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    llm = mock.Mock(spec=["review_diff", "model", "max_diff_chars"], max_diff_chars=20000, model="test-model")
    llm.review_diff.side_effect = lambda path, diff, commit_message=None, context=None: f"review of {path}"
    monkeypatch.setattr(cli, "LLMClient", lambda: llm)
    return llm


def add_commit(session, hash_, date, path="a.py"):
    commit = Commit(hash=hash_, message=f"msg {hash_}", author="a", date=date)
    f = session.query(CodeFile).filter_by(file_path=path).first()
    if not f:
        f = CodeFile(file_path=path, content="x", language="Python")
        session.add(f)
    session.add(commit)
    session.flush()
    session.add(FileCommit(file_id=f.id, commit_id=commit.id, diff_text=DIFF))
    session.commit()


def make_repo(path):
    repo = Repo.init(path)
    who = Actor("T", "t@example.com")
    for i in (1, 2):
        (path / "a.py").write_text(f"x = {i}\n")
        repo.index.add(["a.py"])
        repo.index.commit(f"c{i}", author=who, committer=who)


# --- scan ---------------------------------------------------------------

def test_scan_populates_and_summarises(session, tmp_path, capsys):
    repo = tmp_path / "repo"
    repo.mkdir()
    make_repo(repo)
    assert cli.main(["scan", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "File diffs: 1" in out and "Python (1)" in out
    assert session.query(Commit).count() == 2


def test_scan_rejects_missing_path(session, capsys):
    assert cli.main(["scan", "/no/such/dir"]) == 1
    assert "not a directory" in capsys.readouterr().err


def test_scan_rejects_non_git_dir(session, tmp_path, capsys):
    assert cli.main(["scan", str(tmp_path)]) == 1
    assert "not a git repository" in capsys.readouterr().err


# --- review -------------------------------------------------------------

def test_review_one_commit(session, fake_llm, capsys):
    add_commit(session, "abc123", datetime(2026, 1, 1))
    assert cli.main(["review", "abc1"]) == 0
    assert "review of a.py" in capsys.readouterr().out


def test_review_last_n_newest_first(session, fake_llm, capsys):
    add_commit(session, "old111", datetime(2026, 1, 1))
    add_commit(session, "new222", datetime(2026, 3, 1))
    add_commit(session, "mid333", datetime(2026, 2, 1))
    assert cli.main(["review", "--last", "2"]) == 0
    out = capsys.readouterr().out
    assert out.index("new222") < out.index("mid333") and "old111" not in out


def test_review_markdown_to_file(session, fake_llm, tmp_path, capsys):
    add_commit(session, "abc123", datetime(2026, 1, 1))
    out_file = tmp_path / "r.md"
    assert cli.main(["review", "abc123", "--format", "markdown", "-o", str(out_file)]) == 0
    text = out_file.read_text()
    assert text.startswith("# Review of `abc123`") and "## `a.py`" in text
    assert capsys.readouterr().out == ""


def test_review_unknown_commit(session, fake_llm, capsys):
    assert cli.main(["review", "nope"]) == 1
    assert "No stored commit" in capsys.readouterr().err


def test_review_last_with_empty_db(session, fake_llm, capsys):
    assert cli.main(["review", "--last", "3"]) == 1
    assert "Run `scan` first" in capsys.readouterr().err


def test_review_requires_api_key(session, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert cli.main(["review", "abc"]) == 1
    assert "OPENAI_API_KEY" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["review"], ["review", "abc", "--last", "2"], ["review", "--last", "0"]])
def test_review_bad_arguments(session, fake_llm, argv, capsys):
    assert cli.main(argv) == 2


def test_no_command_is_an_error():
    with pytest.raises(SystemExit):
        cli.main([])


# --- db -----------------------------------------------------------------

def test_init_db_keeps_data_and_reset_db_clears_it(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'd.db'}")
    monkeypatch.setattr(database, "engine", engine)
    database.init_db()
    s = sessionmaker(bind=engine)()
    s.add(CodeFile(file_path="a.py", content="x", language="Python"))
    s.commit()
    database.init_db()
    assert s.query(CodeFile).count() == 1
    database.reset_db()
    assert s.query(CodeFile).count() == 0
    s.close()
