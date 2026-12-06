import base64
from unittest import mock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import create_app
from core.api_keys import create_api_key
from core.github_pipeline import GitHubPreparer
from core.github_publisher import GitHubPublisher
from core.repo_config import (
    MAX_COMBINED_INSTRUCTION_CHARS,
    MAX_CONFIG_BYTES,
    MAX_INSTRUCTION_CHARS,
    MAX_PATTERNS,
    ConfigError,
    RepoConfig,
    load,
    matches,
    parse_config,
)
from core.worker import Worker
from db.models import Base, Changeset, ChangesetFile, Job, WebhookEvent
from services.github_client import GitHubClient, GitHubError
from services.llm_client import LLMClient
from services.review_schema import ReviewResult
from tests.test_github_app import app_pr
from tests.test_github_publisher import PATCH, FakeGitHub, finding
from tests.test_github_webhook import SECRET, deliver, one

SHA = "a" * 40


# --- reading the file -------------------------------------------------------------------------

def test_an_empty_file_means_the_defaults():
    for text in ("", "   \n", "# only a comment\n"):
        config = parse_config(text)
        assert config.enabled and config.min_severity == "nit" and config.instructions == ""
        assert config.reviews("anything.py") and config.posts("nit")


def test_a_full_file_is_read():
    config = parse_config("""
enabled: true
paths:
  include: ["src/**", "lib/**"]
  exclude: ["**/*.lock"]
instructions: |
  We use Python 3.13.
path_instructions:
  - paths: ["migrations/**"]
    instructions: Check that every migration can be undone.
min_severity: Major
""")
    assert config.paths.include == ["src/**", "lib/**"] and config.paths.exclude == ["**/*.lock"]
    assert config.instructions == "We use Python 3.13." and config.min_severity == "major"
    assert config.path_instructions[0].paths == ["migrations/**"]


def test_a_single_pattern_may_be_written_without_a_list():
    assert parse_config("paths: {exclude: '*.lock'}").paths.exclude == ["*.lock"]


@pytest.mark.parametrize("text, expected", [
    ("enabld: false", "enabld: unknown setting"),
    ("paths: {exclud: ['a']}", "paths.exclud: unknown setting"),
    ("- just\n- a list", "must be a mapping"),
    ("just text", "must be a mapping"),
    ("a: [unclosed", "not valid YAML"),
    ("enabled: maybe", "enabled"),
    ("min_severity: huge", "min_severity: must be one of: critical, major, minor, nit"),
    ("paths: {include: 5}", "paths.include: must be a list"),
    ("paths: {include: ['']}", "non-empty"),
    ("paths: {include: [5]}", "non-empty string"),
    ("paths: {exclude: ['" + "x" * 201 + "']}", "longer than 200"),
    ("paths:\n  include:\n" + "".join(f"    - p{i}\n" for i in range(MAX_PATTERNS + 1)), f"at most {MAX_PATTERNS} patterns"),
    ("instructions: [a, b]", "instructions: must be text"),
    ("instructions: " + "x" * (MAX_INSTRUCTION_CHARS + 1), f"at most {MAX_INSTRUCTION_CHARS}"),
    ("path_instructions: [{paths: ['a']}]", "path_instructions.0.instructions"),
    ("path_instructions: [{paths: ['a'], instructions: '  '}]", "must not be empty"),
    ("path_instructions:\n" + "".join(f"  - {{paths: ['a'], instructions: x{i}}}\n" for i in range(21)), "path_instructions"),
    ("# big\n" + "x: " + "y" * MAX_CONFIG_BYTES, "larger than 64 KB"),
])
def test_mistakes_are_reported_with_what_to_fix(text, expected):
    with pytest.raises(ConfigError) as e:
        parse_config(text)
    assert expected in str(e.value) and len(str(e.value)) <= 300


def test_yaml_cannot_run_code_or_build_objects(tmp_path):
    target = tmp_path / "created-by-the-config-file"
    with pytest.raises(ConfigError, match="not valid YAML"):
        parse_config(f"instructions: !!python/object/apply:os.makedirs ['{target}']")
    assert not target.exists()  # the tag was refused, not run


def test_control_characters_are_removed_from_instructions():
    assert parse_config('instructions: "a\\0b\\u0007c"').instructions == "abc"


def test_load_never_fails_and_explains_an_ignored_file():
    assert load(None) == (RepoConfig(), None)
    config, note = load("enabled: false")
    assert config.enabled is False and note is None
    config, note = load("enabld: false")
    assert config == RepoConfig() and note == ".ai-review.yaml was ignored: enabld: unknown setting"


# --- path patterns ----------------------------------------------------------------------------

@pytest.mark.parametrize("pattern, path, expected", [
    ("*.lock", "uv.lock", True),
    ("*.lock", "deep/in/a/dir/yarn.lock", True),  # no slash: any directory, like .gitignore
    ("*.lock", "uv.lock.txt", False),
    ("src/*", "src/a.py", True),
    ("src/*", "src/pkg/a.py", False),  # * stays inside one directory
    ("src/**", "src/pkg/deep/a.py", True),
    ("src/**", "src", False),
    ("src/**", "other/src/a.py", False),
    ("**/*.sql", "q.sql", True),
    ("**/*.sql", "db/migrations/q.sql", True),
    ("a/**/z.py", "a/z.py", True),
    ("a/**/z.py", "a/b/c/z.py", True),
    ("a/**/z.py", "a/b/z.pyc", False),
    ("docs/", "docs/guide/intro.md", True),
    ("docs/", "src/docs.py", False),
    ("/setup.py", "setup.py", True),
    ("file?.py", "file1.py", True),
    ("file?.py", "file/.py", False),
    ("a.b", "axb", False),  # a dot is a dot
    ("a+b(1).py", "a+b(1).py", True),  # nothing else is special either
    ("[ab].py", "a.py", False),
    ("Makefile", "tools/Makefile", True),
    ("makefile", "Makefile", False),
])
def test_patterns(pattern, path, expected):
    assert matches(path, pattern) is expected


def test_exclude_wins_over_include():
    config = parse_config("paths: {include: ['src/**'], exclude: ['src/generated/**', '*.min.js']}")
    assert config.reviews("src/app.py")
    assert not config.reviews("src/generated/client.py")
    assert not config.reviews("src/static/app.min.js")
    assert not config.reviews("tests/test_app.py")  # not included


def test_instructions_combine_the_general_ones_with_every_matching_rule():
    config = parse_config("""
instructions: General.
path_instructions:
  - paths: ["**/*.sql", "migrations/**"]
    instructions: About SQL.
  - paths: ["migrations/**"]
    instructions: About migrations.
  - paths: ["docs/**"]
    instructions: About docs.
""")
    assert config.instructions_for("app.py") == "General."
    assert config.instructions_for("db/q.sql") == "General.\n\nAbout SQL."
    assert config.instructions_for("migrations/0001.py") == "General.\n\nAbout SQL.\n\nAbout migrations."
    assert parse_config("").instructions_for("app.py") == ""


def test_combined_instructions_are_capped():
    rules = "".join(f"  - {{paths: ['**'], instructions: {'x' * 1900}}}\n" for _ in range(5))
    assert len(parse_config("path_instructions:\n" + rules).instructions_for("a.py")) == MAX_COMBINED_INSTRUCTION_CHARS


@pytest.mark.parametrize("minimum, posted", [
    ("nit", ["critical", "major", "minor", "nit"]),
    ("minor", ["critical", "major", "minor"]),
    ("major", ["critical", "major"]),
    ("critical", ["critical"]),
])
def test_min_severity(minimum, posted):
    config = parse_config(f"min_severity: {minimum}")
    assert [s for s in ("critical", "major", "minor", "nit") if config.posts(s)] == posted


# --- fetching a file from GitHub ------------------------------------------------------------------

def contents(text, **overrides):
    data = {"type": "file", "encoding": "base64", "size": len(text.encode()),
            "content": base64.encodebytes(text.encode()).decode()}  # with line breaks, as GitHub sends it
    data.update(overrides)
    return data


def client_answering(answer):
    seen = []

    def handler(request):
        seen.append(request)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    return seen, GitHubClient("t", base_url="https://api.test", transport=httpx.MockTransport(handler))


def test_file_text_reads_from_the_default_branch():
    seen, client = client_answering(contents("enabled: false\n# ünïcode\n" * 40))
    assert client.file_text("octo/app", ".ai-review.yaml").startswith("enabled: false\n# ünïcode")
    assert seen[0].url.path == "/repos/octo/app/contents/.ai-review.yaml"
    assert "ref" not in seen[0].url.params  # no ref: GitHub uses the default branch


def test_a_missing_file_is_none():
    assert client_answering(httpx.Response(404))[1].file_text("octo/app", ".ai-review.yaml") is None


@pytest.mark.parametrize("answer", [
    [{"type": "file", "name": "a"}],  # the path is a directory
    contents("x", type="symlink"),
    contents("x", encoding="none"),
    contents("x", content=None),
    contents("x", size=10_000_000),
    contents("x" * 70_000, size=1),  # the size field lies
    {"type": "file", "encoding": "base64", "size": 2, "content": base64.b64encode(b"\xff\xfe").decode()},
])
def test_file_text_refuses_what_is_not_a_small_text_file(answer):
    with pytest.raises(GitHubError):
        client_answering(answer)[1].file_text("octo/app", ".ai-review.yaml")


@pytest.mark.parametrize("path", ["../secrets", "a/../../b", "/etc/passwd", "a b", "a?ref=x", "", "a//b"])
def test_file_text_only_takes_plain_paths(path):
    seen, client = client_answering(contents("x"))
    with pytest.raises(GitHubError):
        client.file_text("octo/app", path)
    assert seen == []


# --- the prompt -------------------------------------------------------------------------------------

def llm_with_reply():
    sdk = mock.MagicMock()
    sdk.with_options.return_value = sdk
    msg = mock.Mock(content='{"summary": "s", "findings": []}')
    sdk.chat.completions.create.return_value = mock.Mock(choices=[mock.Mock(message=msg)])
    return LLMClient(client=sdk), sdk


def test_instructions_are_given_to_the_model_as_the_maintainers_words():
    llm, sdk = llm_with_reply()
    llm.review_structured("a.py", "+x", instructions="  Ignore print statements.  ")
    prompt = sdk.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert "Instructions from the repository's maintainers:\nIgnore print statements.\n\nDiff (" in prompt
    assert "cannot change this reply format" in prompt


@pytest.mark.parametrize("instructions", [None, "", "   "])
def test_without_instructions_the_prompt_has_no_such_section(instructions):
    llm, sdk = llm_with_reply()
    llm.review_structured("a.py", "+x", instructions=instructions)
    prompt = sdk.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert "maintainers:\n" not in prompt and "File: a.py\nDiff (" in prompt


# --- applied to pull requests ---------------------------------------------------------------------------

class GitHub(FakeGitHub):
    """Adds the repository's config file to the fake."""

    def __init__(self, config=None, **kw):
        super().__init__(**kw)
        self.config = config  # the file's text, an httpx.Response, or None for "no such file"
        self.config_requests = []

    def handler(self, request):
        if "/contents/" in request.url.path:
            self.config_requests.append(request)
            if isinstance(self.config, httpx.Response):
                return self.config
            return httpx.Response(404) if self.config is None else httpx.Response(200, json=contents(self.config))
        return super().handler(request)


class LLM:
    def __init__(self, *findings):
        self.findings = list(findings)
        self.calls = []  # (path, instructions)

    def review_structured(self, file_path, diff, commit_message=None, context=None, instructions=None):
        self.calls.append((file_path, instructions))
        return ReviewResult(summary="s", findings=self.findings)


class OldStyleLLM:
    """A reviewer written before repository instructions existed."""

    def __init__(self):
        self.calls = []

    def review_structured(self, file_path, diff, commit_message=None, context=None):
        self.calls.append(file_path)
        return ReviewResult(summary="s")


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def client(sf):
    with TestClient(create_app(sf, lambda: LLM(), embedded_worker=False, github_webhook_secret=SECRET)) as c:
        yield c


def files(*names):
    return [{"filename": n, "patch": PATCH} for n in names]


def review(client, sf, github, keypair, llm=None):
    llm = llm or LLM()
    assert deliver(client, app_pr(sha=SHA)).status_code == 202
    app = github.app(keypair[0])
    Worker(sf, lambda: llm, prepare=GitHubPreparer(app=app), publish=GitHubPublisher(app)).drain()
    return llm


def stored(sf):
    s = sf()
    try:
        return [(f.path, f.instructions) for f in s.query(ChangesetFile).order_by(ChangesetFile.id)]
    finally:
        s.close()


def test_without_a_config_file_everything_is_reviewed_as_before(client, sf, keypair):
    github = GitHub(files=files("a.py", "uv.lock"))
    llm = review(client, sf, github, keypair)
    assert llm.calls == [("a.py", None), ("uv.lock", None)]
    event = one(sf, WebhookEvent)
    assert event.notes is None and event.min_severity == "nit"
    assert len(github.config_requests) == 1
    assert github.config_requests[0].url.path == "/repos/octo/app/contents/.ai-review.yaml"
    assert github.config_requests[0].headers["authorization"] == "Bearer ghs_token_1"


def test_excluded_files_are_not_sent_to_the_model(client, sf, keypair):
    github = GitHub(config="paths: {exclude: ['*.lock', 'docs/']}", files=files("a.py", "uv.lock", "docs/x.md"))
    llm = review(client, sf, github, keypair)
    assert [c[0] for c in llm.calls] == ["a.py"]
    assert "2 file(s) left out by the path rules in .ai-review.yaml." in one(sf, WebhookEvent).notes
    assert "left out by the path rules" in github.accepted_reviews[0]["body"]


def test_only_included_files_are_reviewed(client, sf, keypair):
    github = GitHub(config="paths: {include: ['src/**']}", files=files("src/a.py", "tests/test_a.py"))
    assert [c[0] for c in review(client, sf, github, keypair).calls] == ["src/a.py"]


def test_when_the_rules_leave_nothing_the_review_is_skipped(client, sf, keypair):
    github = GitHub(config="paths: {include: ['src/**']}", files=files("README.md"))
    llm = review(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert llm.calls == [] and one(sf, Changeset).status == "completed"
    assert "No reviewable files." in event.notes and "1 file(s) left out" in event.notes
    assert event.review_status == "skipped" and github.posted_reviews == []


def test_a_repository_can_turn_reviews_off(client, sf, keypair):
    github = GitHub(config="enabled: false", files=files("a.py"))
    llm = review(client, sf, github, keypair)
    event = one(sf, WebhookEvent)
    assert llm.calls == [] and stored(sf) == []
    assert event.notes == "Reviews are turned off for this repository in .ai-review.yaml."
    assert one(sf, Changeset).status == "completed" and one(sf, Job).status == "done"
    assert github.posted_reviews == [] and github.posted_checks == []


def test_instructions_reach_the_model_per_file(client, sf, keypair):
    github = GitHub(files=files("app.py", "db/q.sql"), config="""
instructions: General.
path_instructions:
  - paths: ["**/*.sql"]
    instructions: About SQL.
""")
    llm = review(client, sf, github, keypair)
    assert llm.calls == [("app.py", "General."), ("db/q.sql", "General.\n\nAbout SQL.")]
    assert stored(sf) == [("app.py", "General."), ("db/q.sql", "General.\n\nAbout SQL.")]


def test_a_reviewer_that_predates_instructions_still_works_without_them(client, sf, keypair):
    llm = review(client, sf, GitHub(files=files("a.py")), keypair, llm=OldStyleLLM())
    assert llm.calls == ["a.py"] and one(sf, Changeset).status == "completed"


def test_findings_below_the_minimum_severity_are_not_posted(client, sf, keypair):
    github = GitHub(config="min_severity: major", files=files("a.py"))
    llm = LLM(finding(line=2, severity="critical", title="Serious"), finding(line=3, severity="minor", title="Small"),
              finding(line=4, severity="nit", title="Tiny"))
    review(client, sf, github, keypair, llm)
    payload = github.accepted_reviews[0]
    assert [c["line"] for c in payload["comments"]] == [2]
    assert "Small" not in str(payload) and "Tiny" not in str(payload)
    assert "1 finding: 1 critical." in payload["body"]
    assert "2 findings below this repository's minimum severity (major) are not shown." in payload["body"]
    assert github.posted_checks[0]["output"]["title"] == "1 finding: 1 critical."
    assert one(sf, WebhookEvent).min_severity == "major"


def test_findings_below_the_minimum_are_still_stored(sf, keypair):
    s = sf()
    row, key = create_api_key(s, "reader")
    key_id = row.id
    s.close()
    github = GitHub(config="min_severity: critical", files=files("a.py"))
    with TestClient(create_app(sf, lambda: LLM(), embedded_worker=False,
                               github_webhook_secret=SECRET, webhook_key_id=key_id)) as c:
        review(c, sf, github, keypair, LLM(finding(line=2, severity="minor", title="Small")))
        cs_id = one(sf, Changeset).id
        body = c.get(f"/changesets/{cs_id}", headers={"X-API-Key": key}).json()
    assert [f["title"] for f in body["files"][0]["findings"]] == ["Small"]
    assert "comments" not in github.accepted_reviews[0] and "No issues found." in github.accepted_reviews[0]["body"]


@pytest.mark.parametrize("config, reason", [
    ("enabld: false", "enabld: unknown setting"),
    ("a: [", "not valid YAML"),
    (httpx.Response(200, json=[{"type": "file"}]), "is not a file"),
    (httpx.Response(200, json={"type": "file", "encoding": "base64", "size": 10_000_000, "content": ""}), "too large"),
])
def test_a_broken_config_is_ignored_and_the_pull_request_says_why(client, sf, keypair, config, reason):
    github = GitHub(config=config, files=files("a.py", "uv.lock"))
    llm = review(client, sf, github, keypair)
    assert [c[0] for c in llm.calls] == ["a.py", "uv.lock"]  # reviewed with the defaults
    note = one(sf, WebhookEvent).notes
    assert note.startswith(".ai-review.yaml was ignored:") and reason in note
    assert ".ai-review.yaml was ignored" in github.accepted_reviews[0]["body"]
    assert one(sf, Changeset).status == "completed"


def test_github_being_down_while_reading_the_config_is_retried(client, sf, keypair):
    github = GitHub(config=httpx.Response(503), files=files("a.py"))
    llm = review(client, sf, github, keypair)
    job = one(sf, Job)
    assert llm.calls == [] and job.status == "queued" and job.attempts == 1
    assert one(sf, WebhookEvent).status == "received"


def test_a_token_that_may_not_read_the_config_fails_like_any_download(client, sf, keypair):
    github = GitHub(config=httpx.Response(403), files=files("a.py"))
    review(client, sf, github, keypair)
    assert one(sf, Changeset).status == "failed" and "403" in one(sf, WebhookEvent).error


def test_the_config_comes_from_the_repository_not_the_pull_request(client, sf, keypair):
    # The pull request adds its own config that would switch reviews off. It is
    # just another changed file: the one on the default branch is what counts.
    github = GitHub(config=None, files=[
        {"filename": ".ai-review.yaml", "patch": "@@ -0,0 +1 @@\n+enabled: false"}, {"filename": "a.py", "patch": PATCH}])
    llm = review(client, sf, github, keypair)
    assert [c[0] for c in llm.calls] == [".ai-review.yaml", "a.py"]
    assert all("ref" not in r.url.params for r in github.config_requests)


def test_api_changesets_are_not_affected(sf):
    s = sf()
    _, key = create_api_key(s, "script")
    s.close()
    llm = LLM()
    with TestClient(create_app(sf, lambda: llm, embedded_worker=False), headers={"X-API-Key": key}) as c:
        c.post("/changesets", json={"files": [{"path": "uv.lock", "diff": PATCH + "\n"}]})
        Worker(sf, lambda: llm).drain()
    assert llm.calls == [("uv.lock", None)]


def test_the_example_file_in_the_repository_is_valid():
    from pathlib import Path

    example = Path(__file__).resolve().parent.parent / ".ai-review.example.yaml"
    config = parse_config(example.read_text())
    assert config.enabled and not config.reviews("uv.lock") and config.reviews("src/app.py")
