from datetime import datetime
from unittest import mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.context_generator import ContextGenerator
from core.diff_parser import FileDiff, parse_diff
from core.review_engine import ReviewEngine
from db.models import Base, CodeFile, Commit, FileCommit

CONTENT = "\n".join(f"line{i}" for i in range(1, 101))
DIFF = "@@ -50,2 +50,3 @@ def target():\n line50\n+added\n line51\n"


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def add_change(session, hash_, day, message="msg", diff=DIFF, path="a.py", content=CONTENT):
    f = session.query(CodeFile).filter_by(file_path=path).first()
    if not f:
        f = CodeFile(file_path=path, content=content, language="Python")
        session.add(f)
    date = datetime(2026, 1, day) if day else None
    c = Commit(hash=hash_, message=message, author="a", date=date)
    session.add(c)
    session.flush()
    fc = FileCommit(file_id=f.id, commit_id=c.id, diff_text=diff)
    session.add(fc)
    session.commit()
    return fc


def gen(session, fc, **kw):
    return ContextGenerator(session, **kw).generate(fc, parse_diff(fc.diff_text)[0])


def test_file_info_and_stats(session):
    ctx = gen(session, add_change(session, "h1", 1))
    assert "Python, 100 lines" in ctx and "1 hunk(s), +1 -0" in ctx


def test_history_lists_earlier_commits_newest_first(session):
    add_change(session, "aaaaaaa1", 1, message="first change\nbody")
    add_change(session, "bbbbbbb2", 2, message="second change")
    fc = add_change(session, "ccccccc3", 3, message="this-commit-itself")
    ctx = gen(session, fc)
    assert "2026-01-02 bbbbbbb: second change" in ctx
    assert ctx.index("second change") < ctx.index("first change")
    assert "body" not in ctx and "this-commit-itself" not in ctx  # subject only, not itself


def test_history_excludes_later_commits(session):
    fc = add_change(session, "h1", 1)
    add_change(session, "h2", 5, message="future change")
    assert "future change" not in gen(session, fc)


def test_history_limit(session):
    for i in range(1, 6):
        add_change(session, f"h{i}", i, message=f"change {i}")
    fc = add_change(session, "h9", 9)
    ctx = gen(session, fc, history_limit=2)
    assert "change 5" in ctx and "change 4" in ctx and "change 3" not in ctx
    assert "Recent history" not in gen(session, fc, history_limit=0)


def test_surrounding_code_for_latest_change(session):
    ctx = gen(session, add_change(session, "h1", 1), code_padding=2)
    # the hunk covers new lines 50-52, so only the padding around it is shown
    assert "--- lines 48-49 ---" in ctx and "--- lines 53-54 ---" in ctx
    assert "  48 | line48" in ctx and "  54 | line54" in ctx and "line55" not in ctx


def test_surrounding_code_does_not_repeat_the_diff(session):
    ctx = gen(session, add_change(session, "h1", 1), code_padding=5)
    code_section = ctx.split("Surrounding code")[1]
    for n in (50, 51, 52):  # lines inside the hunk are already in the diff
        assert f"line{n}\n" not in code_section + "\n"
    assert "line49" in code_section and "line53" in code_section


def test_no_surrounding_code_when_file_changed_later(session):
    fc = add_change(session, "h1", 1)
    add_change(session, "h2", 2)
    assert "Surrounding code" not in gen(session, fc)


def test_no_surrounding_code_when_date_unknown(session):
    assert "Surrounding code" not in gen(session, add_change(session, "h1", None))


def test_gap_between_hunks_is_shown_once_and_hunks_are_not(session):
    diff = "@@ -10,1 +10,1 @@\n-a\n+b\n@@ -15,1 +15,1 @@\n-c\n+d\n@@ -90,1 +90,1 @@\n-e\n+f\n"
    ctx = gen(session, add_change(session, "h1", 1, diff=diff), code_padding=3)
    # lines 10, 15 and 90 are inside hunks. The padding of the first two hunks
    # overlaps in 12-14, which appears once.
    for run in ("7-9", "11-14", "16-18", "87-89", "91-93"):
        assert f"--- lines {run} ---" in ctx
    assert ctx.count("--- lines") == 5
    assert "  10 |" not in ctx and "  15 |" not in ctx and "  90 |" not in ctx


def test_windows_clamped_to_file_bounds(session):
    diff = "@@ -1,1 +1,1 @@\n-a\n+b\n"
    ctx = gen(session, add_change(session, "h1", 1, diff=diff, content="x\ny\nz"), code_padding=10)
    assert "--- lines 2-3 ---" in ctx and "   1 |" not in ctx


def test_large_hunk_does_not_consume_the_code_budget(session):
    big = "@@ -10,200 +10,200 @@\n" + "".join(f"-old{i}\n+new{i}\n" for i in range(100)) + "".join(f" same{i}\n" for i in range(100))
    long_file = "\n".join(f"line{i}" for i in range(1, 301))
    ctx = gen(session, add_change(session, "h1", 1, diff=big, content=long_file), code_padding=3)
    # only 3 lines before and 3 after the 200-line hunk, not the 200 lines in it
    assert ctx.count(" | line") == 6


def test_mid_file_deletion_shows_code_around_the_deletion_point(session):
    diff = "@@ -50,3 +49,0 @@\n-a\n-b\n-c\n"  # lines removed after new line 49
    ctx = gen(session, add_change(session, "h1", 1, diff=diff), code_padding=2)
    assert "--- lines 48-51 ---" in ctx
    assert "  49 | line49" in ctx and "  50 | line50" in ctx


def test_zero_padding_gives_no_code_section(session):
    assert "Surrounding code" not in gen(session, add_change(session, "h1", 1), code_padding=0)


def test_deleted_hunk_gets_no_code_window(session):
    diff = "@@ -5,2 +0,0 @@\n-a\n-b\n"
    assert "Surrounding code" not in gen(session, add_change(session, "h1", 1, diff=diff))


def test_budget_cuts_code_before_history(session):
    add_change(session, "aaaaaaa1", 1, message="earlier")
    fc = add_change(session, "bbbbbbb2", 2)
    ctx = gen(session, fc, max_chars=400)
    assert len(ctx) <= 400
    assert "File info" in ctx and "earlier" in ctx
    assert "[context truncated]" in ctx


def test_tiny_budget_keeps_only_what_fits(session):
    ctx = gen(session, add_change(session, "h1", 1), max_chars=50)
    assert len(ctx) <= 50


@pytest.mark.parametrize("kw", [{"max_chars": 0}, {"history_limit": -1}, {"code_padding": -1}])
def test_invalid_config(session, kw):
    with pytest.raises(ValueError):
        ContextGenerator(session, **kw)


def test_pipeline_passes_context_to_llm(session):
    add_change(session, "aaaaaaa1", 1, message="earlier")
    add_change(session, "bbbbbbb2", 2, message="current")
    llm = mock.Mock(spec=["review_diff", "model", "max_diff_chars"], max_diff_chars=20000, model="test-model")
    llm.review_diff.return_value = "ok"
    ReviewEngine(session, llm).review_commit("bbbbbbb")
    ctx = llm.review_diff.call_args.kwargs["context"]
    assert "earlier" in ctx and "Surrounding code" in ctx


# --- empty files -----------------------------------------------------------

@pytest.mark.parametrize("content", ["", "   \n\n"])
def test_empty_file_is_stated_explicitly(session, content):
    fc = add_change(session, "h1", 1, diff="@@ -0,0 +1,1 @@\n+x\n", content=content)
    ctx = gen(session, fc)
    assert "currently empty" in ctx and "Surrounding code" not in ctx


def test_empty_diff_and_empty_file_do_not_crash(session):
    fc = add_change(session, "h1", 1, diff="", content="")
    assert "0 hunk(s), +0 -0" in ContextGenerator(session).generate(fc, FileDiff())


def test_all_content_removed_file(session):
    fc = add_change(session, "h1", 1, diff="@@ -1,2 +0,0 @@\n-a\n-b\n", content="")
    ctx = gen(session, fc)
    assert "currently empty" in ctx and "+0 -2" in ctx


# --- related files ---------------------------------------------------------

def make_project(session):
    """app.py imports util.py; util.py imports nothing; tests import app.py."""
    add_change(session, "c1", 1, path="util.py", content="def helper(x, y=2):\n    return x\n\nclass Tool: pass\n", diff="@@ -0,0 +1,1 @@\n+x\n", message="add util")
    add_change(session, "c2", 2, path="app.py", content="import util\nimport os\n\ndef run(): util.helper(1)\n", diff="@@ -0,0 +1,1 @@\n+x\n", message="add app")
    add_change(session, "c3", 3, path="test_app.py", content="import app\n", diff="@@ -0,0 +1,1 @@\n+x\n", message="add test")
    return session.query(FileCommit).join(Commit).filter(Commit.hash == "c2").one()


def test_related_imports_and_importers(session):
    ctx = gen(session, make_project(session))
    assert "Related files:" in ctx
    assert "- Imports: util.py" in ctx
    assert "- Imported by: test_app.py" in ctx
    assert "os" not in ctx.split("Related files:")[1].split("\n\n")[0]  # stdlib ignored


def test_imported_api_outline(session):
    ctx = gen(session, make_project(session))
    assert "API of imported files:" in ctx
    assert "- util.py: def helper(x, y=2); class Tool" in ctx


def test_also_changed_in_this_commit(session):
    fc = add_change(session, "c1", 1, path="a.py")
    c = fc.commit
    other = CodeFile(file_path="b.py", content="x", language="Python")
    session.add(other)
    session.flush()
    session.add(FileCommit(file_id=other.id, commit_id=c.id, diff_text=DIFF))
    session.commit()
    assert "Also changed in this commit: b.py" in gen(session, fc)


def test_changed_together_counts_earlier_commits(session):
    # a.py and b.py changed together twice before; c.py once
    for day, extra in [(1, ["b.py", "c.py"]), (2, ["b.py"])]:
        fc = add_change(session, f"old{day}", day, path="a.py")
        for p in extra:
            f = session.query(CodeFile).filter_by(file_path=p).first() or CodeFile(file_path=p, content="x", language="Python")
            session.add(f)
            session.flush()
            session.add(FileCommit(file_id=f.id, commit_id=fc.commit_id, diff_text=DIFF))
    session.commit()
    now = add_change(session, "now", 5, path="a.py")
    ctx = gen(session, now)
    assert "Often changed together with: b.py (2x), c.py (1x)" in ctx


def test_changed_together_ignores_later_commits(session):
    now = add_change(session, "now", 1, path="a.py")
    later = add_change(session, "later", 9, path="a.py")
    f = CodeFile(file_path="z.py", content="x", language="Python")
    session.add(f)
    session.flush()
    session.add(FileCommit(file_id=f.id, commit_id=later.commit_id, diff_text=DIFF))
    session.commit()
    assert "z.py" not in gen(session, now)


def test_related_limit_and_off_switch(session):
    fc = make_project(session)
    assert "Related files" not in gen(session, fc, related_limit=0)
    assert "API of imported" not in gen(session, fc, related_limit=0)
    assert "Related files" in gen(session, fc, related_limit=1)


def test_related_files_listing_is_capped(session):
    fc = add_change(session, "c1", 1, path="a.py")
    for i in range(8):
        f = CodeFile(file_path=f"f{i}.py", content="x", language="Python")
        session.add(f)
        session.flush()
        session.add(FileCommit(file_id=f.id, commit_id=fc.commit_id, diff_text=DIFF))
    session.commit()
    ctx = gen(session, fc, related_limit=3)
    assert "f0.py, f1.py, f2.py (+5 more)" in ctx and "f3.py" not in ctx


def test_budget_keeps_related_files_over_code(session):
    fc = make_project(session)
    ctx = gen(session, fc, max_chars=400)
    assert len(ctx) <= 400 and "Related files:" in ctx
