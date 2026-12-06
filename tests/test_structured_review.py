import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.diff_parser import commentable_lines, number_diff
from core.structured_review import anchor_findings, review_chunk, review_chunks
from core.worker import Worker
from db.models import Base, ChangesetFile, ReviewFinding
from services.llm_client import LLMError
from services.review_schema import (
    MAX_BODY_CHARS,
    MAX_FINDINGS,
    MAX_TITLE_CHARS,
    Finding,
    ReviewFormatError,
    ReviewResult,
    parse_review,
    render_markdown,
)

DIFF = "@@ -1,3 +1,4 @@\n a\n-old\n+new\n+more\n c\n@@ -20,2 +21,3 @@\n x\n+y\n z"


def finding(**kw):
    base = dict(line=2, end_line=None, severity="major", category="bug", title="Problem", body="Why.", suggestion=None)
    base.update(kw)
    return base


def reply(*findings, summary="Changes things."):
    return json.dumps({"summary": summary, "findings": list(findings)})


# --- parsing the model's reply --------------------------------------------------

def test_a_valid_reply_is_parsed():
    result = parse_review(reply(finding(suggestion="fixed()")))
    assert result.summary == "Changes things." and result.raw is None
    (f,) = result.findings
    assert (f.line, f.end_line, f.severity, f.category, f.title, f.body, f.suggestion) == (
        2, None, "major", "bug", "Problem", "Why.", "fixed()")


def test_a_code_fence_around_the_json_is_accepted():
    assert parse_review("```json\n" + reply() + "\n```").summary == "Changes things."


@pytest.mark.parametrize("text", [
    "", "   ", "Looks good to me!", "[1, 2]", '"text"', "{not json",
    '{"findings": []}', '{"summary": "s"}', '{"summary": 5, "findings": []}',
    '{"summary": "s", "findings": {}}', None,
])
def test_replies_in_the_wrong_shape_are_rejected(text):
    with pytest.raises(ReviewFormatError):
        parse_review(text)


def test_one_malformed_finding_does_not_lose_the_others():
    result = parse_review(reply(finding(title="ok"), "nonsense", finding(title=""), finding(title=None), finding(title="also ok")))
    assert [f.title for f in result.findings] == ["ok", "also ok"]


def test_unknown_severity_and_category_get_defaults():
    (f,) = parse_review(reply(finding(severity="BLOCKER", category="vibes"))).findings
    assert (f.severity, f.category) == ("minor", "maintainability")
    (g,) = parse_review(reply(finding(severity=" Critical ", category="Security"))).findings
    assert (g.severity, g.category) == ("critical", "security")


@pytest.mark.parametrize("line", [0, -3, "12", 1.5, True, None])
def test_unusable_line_numbers_become_none(line):
    (f,) = parse_review(reply(finding(line=line, end_line=line))).findings
    assert f.line is None and f.end_line is None


def test_long_text_is_cut_and_control_characters_are_removed():
    (f,) = parse_review(reply(finding(title="t\x00i\ntle " + "x" * 500, body="b\x00ody" + "y" * 9000, suggestion="  "))).findings
    assert f.title.startswith("ti tle") and len(f.title) == MAX_TITLE_CHARS
    assert f.body.startswith("body") and len(f.body) == MAX_BODY_CHARS
    assert f.suggestion is None  # blank means no suggestion


def test_a_suggestion_keeps_its_indentation():
    (f,) = parse_review(reply(finding(suggestion="\n    return x\n"))).findings
    assert f.suggestion == "    return x"


def test_the_number_of_findings_is_capped():
    result = parse_review(reply(*[finding(title=f"f{i}") for i in range(MAX_FINDINGS + 10)]))
    assert len(result.findings) == MAX_FINDINGS


def test_extra_keys_from_the_model_are_ignored():
    data = {"summary": "s", "findings": [dict(finding(), confidence=0.9)], "verdict": "approve"}
    assert len(parse_review(json.dumps(data)).findings) == 1


# --- rendering -------------------------------------------------------------------

def test_markdown_lists_findings_with_location_and_suggestion():
    text = render_markdown(ReviewResult(summary="Sum.", findings=[
        Finding(line=4, end_line=6, severity="critical", category="security", title="Injection", body="Bad.", suggestion="safe()"),
        Finding(line=9, title="Single"),
        Finding(line=None, title="Whole file"),
    ]))
    assert "## Summary\n\nSum." in text and "## Findings (3)" in text
    assert "### 1. Injection\n\n**critical** · security · lines 4-6\n\nBad." in text
    assert "Suggested change:\n```\nsafe()\n```" in text
    assert "· line 9" in text and "· file" in text


def test_markdown_without_findings_says_so():
    assert render_markdown(ReviewResult(summary="Fine.")).endswith("No issues found.")


def test_plain_text_reviews_are_rendered_unchanged():
    assert render_markdown(ReviewResult(raw="free text")) == "free text"


def test_a_suggestion_containing_a_code_fence_gets_a_longer_fence():
    text = render_markdown(ReviewResult(summary="s", findings=[Finding(line=1, title="t", suggestion="```py\nx\n```")]))
    assert "````\n```py\nx\n```\n````" in text


# --- line numbers ------------------------------------------------------------------

def test_number_diff_puts_new_line_numbers_in_front():
    assert number_diff(DIFF).splitlines() == [
        "@@ -1,3 +1,4 @@", "     1  a", "       -old", "     2 +new", "     3 +more", "     4  c",
        "@@ -20,2 +21,3 @@", "    21  x", "    22 +y", "    23  z",
    ]


@pytest.mark.parametrize("text", ["not a diff", "@@ nonsense @@\n+x", DIFF + "\n... [hunk truncated]"])
def test_number_diff_leaves_what_it_cannot_number_alone(text):
    assert number_diff(text) == text


def test_commentable_lines_are_grouped_by_hunk():
    assert commentable_lines(DIFF) == [[1, 2, 3, 4], [21, 22, 23]]


HUNKS = [[1, 2, 3, 4], [21, 22, 23]]


def anchored(**kw):
    (f,) = anchor_findings([Finding(**finding(**kw))], HUNKS)
    return f.line, f.end_line, f.suggestion


def test_a_line_in_the_diff_is_kept():
    assert anchored(line=3, suggestion="s") == (3, None, "s")


def test_a_line_slightly_off_moves_to_the_nearest_diff_line():
    assert anchored(line=6, suggestion="s") == (4, None, "s")
    assert anchored(line=19) == (21, None, None)


def test_a_line_far_from_the_diff_becomes_a_file_level_finding_without_suggestion():
    assert anchored(line=12, suggestion="s") == (None, None, None)
    assert anchored(line=500, end_line=501, suggestion="s") == (None, None, None)


def test_a_finding_without_a_line_stays_file_level():
    assert anchored(line=None, suggestion="s") == (None, None, None)


def test_a_range_inside_one_hunk_is_kept():
    assert anchored(line=2, end_line=4, suggestion="s") == (2, 4, "s")


@pytest.mark.parametrize("end", [22, 9, 1])  # another hunk, outside the diff, before the start
def test_a_bad_range_becomes_a_single_line_and_drops_its_suggestion(end):
    assert anchored(line=2, end_line=end, suggestion="s") == (2, None, None)


def test_a_range_ending_on_its_first_line_is_a_single_line():
    assert anchored(line=2, end_line=2, suggestion="s") == (2, None, "s")


def test_findings_are_never_dropped_even_with_nothing_to_anchor_to():
    out = anchor_findings([Finding(**finding(line=5)), Finding(**finding(line=None))], [])
    assert [f.line for f in out] == [None, None]


# --- reviewing chunks ----------------------------------------------------------------

class StructuredLLM:
    """Replies with canned JSON per call, parsed the way the real client does."""

    def __init__(self, *replies, fail_paths=()):
        self.replies = list(replies) or [reply(finding())]
        self.calls = []
        self.fail_paths = set(fail_paths)

    def review_structured(self, file_path, diff, commit_message=None, context=None):
        self.calls.append((file_path, diff))
        if file_path in self.fail_paths:
            raise LLMError("model exploded")
        text = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        try:
            return parse_review(text)
        except ReviewFormatError:
            return ReviewResult(raw=text)


class TextLLM:
    def review_diff(self, file_path, diff, commit_message=None, context=None):
        return f"review of {file_path}"


def test_findings_are_anchored_to_the_chunk_that_was_reviewed():
    llm = StructuredLLM(reply(finding(line=22), finding(line=400, suggestion="s")))
    result = review_chunk(llm, "a.py", DIFF)
    assert [(f.line, f.suggestion) for f in result.findings] == [(22, None), (None, None)]


def test_a_text_only_reviewer_gives_a_plain_review():
    result = review_chunks(TextLLM(), "a.py", [DIFF])
    assert (result.text, result.summary, result.findings) == ("review of a.py", "", [])


def test_chunks_are_merged_into_one_review():
    first, second = DIFF.split("\n@@")[0], "@@" + DIFF.split("\n@@")[1]
    llm = StructuredLLM(reply(finding(line=2, title="one"), summary="Part one."),
                        reply(finding(line=22, title="two"), summary="Part two."))
    result = review_chunks(llm, "a.py", [first, second])
    assert [f.title for f in result.findings] == ["one", "two"]
    assert result.summary == "Part one.\n\nPart two."
    assert "## Findings (2)" in result.text and "(Part" not in result.text


def test_a_plain_text_part_is_shown_next_to_the_structured_one():
    first, second = DIFF.split("\n@@")[0], "@@" + DIFF.split("\n@@")[1]
    llm = StructuredLLM(reply(finding(title="one"), summary="Part one."), "just prose")
    result = review_chunks(llm, "a.py", [first, second])
    assert "(Part 1/2)\n## Summary" in result.text and "(Part 2/2)\njust prose" in result.text
    assert [f.title for f in result.findings] == ["one"] and result.summary == "Part one."


# --- stored with the changeset and returned by the API ---------------------------------

@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def key(sf):
    s = sf()
    _, value = create_api_key(s, "test")
    s.close()
    return value


def client_for(sf, key, llm):
    return TestClient(create_app(sf, lambda: llm, embedded_worker=False), headers={"X-API-Key": key})


def submit(client, *paths):
    r = client.post("/changesets", json={"files": [{"path": p, "diff": DIFF + "\n"} for p in paths]})
    assert r.status_code == 202, r.text
    return r.json()["id"]


def test_findings_are_stored_and_returned_in_order(sf, key):
    llm = StructuredLLM(reply(
        finding(line=22, severity="critical", category="security", title="First", suggestion="safe()"),
        finding(line=2, end_line=3, title="Second"),
        finding(line=300, title="Third"),
        summary="Risky change.",
    ))
    with client_for(sf, key, llm) as c:
        cs_id = submit(c, "a.py")
        Worker(sf, lambda: llm).drain()
        (f,) = c.get(f"/changesets/{cs_id}").json()["files"]

    assert f["status"] == "completed" and f["summary"] == "Risky change."
    assert "## Findings (3)" in f["review"] and "Risky change." in f["review"]
    assert f["findings"] == [
        {"line": 22, "end_line": None, "severity": "critical", "category": "security",
         "title": "First", "body": "Why.", "suggestion": "safe()"},
        {"line": 2, "end_line": 3, "severity": "major", "category": "bug",
         "title": "Second", "body": "Why.", "suggestion": None},
        {"line": None, "end_line": None, "severity": "major", "category": "bug",
         "title": "Third", "body": "Why.", "suggestion": None},
    ]


def test_a_review_without_findings_has_an_empty_list(sf, key):
    llm = StructuredLLM(reply(summary="Clean."))
    with client_for(sf, key, llm) as c:
        cs_id = submit(c, "a.py")
        Worker(sf, lambda: llm).drain()
        (f,) = c.get(f"/changesets/{cs_id}").json()["files"]
    assert f["findings"] == [] and f["summary"] == "Clean." and "No issues found." in f["review"]


def test_a_text_only_review_is_stored_as_before(sf, key):
    with client_for(sf, key, TextLLM()) as c:
        cs_id = submit(c, "a.py")
        Worker(sf, lambda: TextLLM()).drain()
        (f,) = c.get(f"/changesets/{cs_id}").json()["files"]
    assert (f["review"], f["summary"], f["findings"]) == ("review of a.py", None, [])


def test_pending_files_have_no_findings_yet(sf, key):
    with client_for(sf, key, StructuredLLM()) as c:
        (f,) = c.get(f"/changesets/{submit(c, 'a.py')}").json()["files"]
    assert f["findings"] == [] and f["summary"] is None and f["review"] is None


def test_a_retried_file_gets_findings_and_others_keep_theirs(sf, key):
    failing = StructuredLLM(fail_paths={"b.py"})
    with client_for(sf, key, failing) as c:
        cs_id = submit(c, "a.py", "b.py")
        Worker(sf, lambda: failing).drain()
        assert c.get(f"/changesets/{cs_id}").json()["status"] == "partial"
        assert c.post(f"/changesets/{cs_id}/retry").status_code == 202
        working = StructuredLLM(reply(finding(title="found on retry")))
        Worker(sf, lambda: working).drain()
        files = c.get(f"/changesets/{cs_id}").json()["files"]
    assert [call[0] for call in working.calls] == ["b.py"]
    assert [[x["title"] for x in f["findings"]] for f in files] == [["Problem"], ["found on retry"]]
    s = sf()
    assert s.query(ReviewFinding).count() == 2
    s.close()


def test_deleting_a_changeset_deletes_its_findings(sf, key):
    llm = StructuredLLM(reply(finding(), finding(line=3)))
    with client_for(sf, key, llm) as c:
        cs_id = submit(c, "a.py")
        Worker(sf, lambda: llm).drain()
        s = sf()
        assert s.query(ReviewFinding).count() == 2
        s.close()
        assert c.delete(f"/changesets/{cs_id}").status_code == 204
    s = sf()
    assert s.query(ReviewFinding).count() == 0 and s.query(ChangesetFile).count() == 0
    s.close()


def test_the_list_endpoint_does_not_include_findings(sf, key):
    llm = StructuredLLM()
    with client_for(sf, key, llm) as c:
        submit(c, "a.py")
        Worker(sf, lambda: llm).drain()
        (row,) = c.get("/changesets").json()
    assert "files" not in row and "findings" not in row
