import httpx
import pytest

from services.github_client import (
    GitHubAuthError,
    GitHubClient,
    GitHubError,
    GitHubForbidden,
    GitHubInvalidRequest,
    GitHubNotFound,
    GitHubRateLimited,
    GitHubTransientError,
)

TOKEN = "ghp_supersecrettoken123"


def client_with(handler):
    return GitHubClient(TOKEN, base_url="https://api.test", transport=httpx.MockTransport(handler))


def files(n, start=0):
    return [{"filename": f"f{i}.py", "patch": "@@ -0,0 +1 @@\n+x"} for i in range(start, start + n)]


def test_sends_the_token_and_github_headers_and_returns_the_files():
    seen = {}

    def handler(request):
        seen["request"] = request
        return httpx.Response(200, json=files(2))

    result = client_with(handler).pull_request_files("octo/app", 7)
    r = seen["request"]
    assert r.method == "GET"
    assert r.url.path == "/repos/octo/app/pulls/7/files"
    assert r.url.params["per_page"] == "100" and r.url.params["page"] == "1"
    assert r.headers["authorization"] == f"Bearer {TOKEN}"
    assert r.headers["accept"] == "application/vnd.github+json"
    assert r.headers["x-github-api-version"]
    assert [f["filename"] for f in result] == ["f0.py", "f1.py"]


def test_follows_pages_until_a_short_page():
    pages = []

    def handler(request):
        page = int(request.url.params["page"])
        pages.append(page)
        return httpx.Response(200, json=files(100 if page < 3 else 7, start=(page - 1) * 100))

    result = client_with(handler).pull_request_files("octo/app", 1)
    assert pages == [1, 2, 3]
    assert len(result) == 207


def test_stops_after_the_page_limit():
    pages = []

    def handler(request):
        pages.append(int(request.url.params["page"]))
        return httpx.Response(200, json=files(100))

    client_with(handler).pull_request_files("octo/app", 1)
    assert len(pages) == 30


def test_non_object_entries_are_dropped():
    result = client_with(lambda r: httpx.Response(200, json=[{"filename": "a"}, "junk", 3])).pull_request_files("o/r", 1)
    assert result == [{"filename": "a"}]


@pytest.mark.parametrize(
    "response, error",
    [
        (httpx.Response(401), GitHubAuthError),
        (httpx.Response(403), GitHubAuthError),
        (httpx.Response(403, headers={"x-ratelimit-remaining": "0"}), GitHubRateLimited),
        (httpx.Response(403, headers={"retry-after": "60"}), GitHubRateLimited),
        (httpx.Response(429), GitHubRateLimited),
        (httpx.Response(404), GitHubNotFound),
        (httpx.Response(422), GitHubError),
        (httpx.Response(302, headers={"location": "https://evil.test/"}), GitHubError),
        (httpx.Response(500), GitHubTransientError),
        (httpx.Response(502), GitHubTransientError),
        (httpx.Response(200, content=b"not json"), GitHubError),
        (httpx.Response(200, json={"message": "not a list"}), GitHubError),
    ],
)
def test_answers_map_to_the_right_error(response, error):
    with pytest.raises(error) as caught:
        client_with(lambda r: response).pull_request_files("octo/app", 7)
    assert TOKEN not in str(caught.value)


def test_redirects_are_not_followed():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://evil.test/steal"})

    with pytest.raises(GitHubError):
        client_with(handler).pull_request_files("octo/app", 7)
    assert len(calls) == 1  # the token was never sent anywhere else


@pytest.mark.parametrize("exc", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.ConnectError("c")])
def test_network_problems_are_transient(exc):
    def handler(request):
        raise exc

    with pytest.raises(GitHubTransientError) as caught:
        client_with(handler).pull_request_files("octo/app", 7)
    assert TOKEN not in str(caught.value)


def test_transient_errors_are_not_github_errors():
    # The pipeline fails a review for good on GitHubError but retries transient ones,
    # so the two must never overlap.
    assert not issubclass(GitHubTransientError, GitHubError)
    assert not issubclass(GitHubRateLimited, GitHubError)


@pytest.mark.parametrize("repo", [
    "../etc", "octo/..", "octo/.", "-octo/app", ".octo/app", "octo", "octo/app/extra", "octo/app?x=1",
    "octo/app#x", "octo/a b", "", None, "o/" + "a" * 101, "o" * 40 + "/app",
])
def test_invalid_repository_names_are_refused_without_a_request(repo):
    calls = []
    with pytest.raises(GitHubError):
        client_with(lambda r: calls.append(r) or httpx.Response(200, json=[])).pull_request_files(repo, 1)
    assert calls == []


@pytest.mark.parametrize("number", [0, -1, "7", 1.5, True, None])
def test_invalid_pull_request_numbers_are_refused(number):
    with pytest.raises(GitHubError):
        client_with(lambda r: httpx.Response(200, json=[])).pull_request_files("octo/app", number)


@pytest.mark.parametrize("token", ["", "   ", None])
def test_a_token_is_required(token):
    with pytest.raises(ValueError):
        GitHubClient(token)


@pytest.mark.parametrize("repo", ["octo/app", "Octo-Org/my.repo_name", "a/b", "octo/.github", "octo/a..b", "x1/-repo"])
def test_ordinary_repository_names_are_accepted(repo):
    from services.github_client import is_valid_repo_name

    assert is_valid_repo_name(repo)


# --- writing: reviews and check runs ------------------------------------------------------

def recording(answer):
    seen = []

    def handler(request):
        seen.append(request)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    return seen, client_with(handler)


def test_create_review_posts_a_comment_review_on_the_commit():
    import json

    seen, client = recording({"id": 5})
    comments = [{"path": "a.py", "line": 2, "side": "RIGHT", "body": "x"}]
    assert client.create_review("octo/app", 7, "c" * 40, "body", comments) == {"id": 5}
    (request,) = seen
    assert (request.method, request.url.path) == ("POST", "/repos/octo/app/pulls/7/reviews")
    assert json.loads(request.content) == {"commit_id": "c" * 40, "event": "COMMENT", "body": "body", "comments": comments}


def test_create_review_without_comments_leaves_the_field_out():
    import json

    seen, client = recording({"id": 5})
    client.create_review("octo/app", 7, "c" * 40, "body", [])
    assert "comments" not in json.loads(seen[0].content)


def test_create_check_run_reports_a_completed_check():
    import json

    seen, client = recording(httpx.Response(201, json={"id": 8}))
    assert client.create_check_run("octo/app", "c" * 40, "AI Code Review", "neutral", "title", "summary") == {"id": 8}
    assert seen[0].url.path == "/repos/octo/app/check-runs"
    assert json.loads(seen[0].content) == {
        "name": "AI Code Review", "head_sha": "c" * 40, "status": "completed", "conclusion": "neutral",
        "output": {"title": "title", "summary": "summary"},
    }


def test_list_reviews_follows_pages_up_to_the_limit():
    pages = []

    def handler(request):
        pages.append(int(request.url.params["page"]))
        return httpx.Response(200, json=[{"id": i} for i in range(100)])

    assert len(client_with(handler).list_reviews("octo/app", 7, max_pages=2)) == 200
    assert pages == [1, 2]


@pytest.mark.parametrize("status, expected", [
    (422, GitHubInvalidRequest), (403, GitHubForbidden), (401, GitHubAuthError),
    (404, GitHubNotFound), (500, GitHubTransientError), (429, GitHubRateLimited),
])
def test_write_failures_are_sorted_like_read_failures(status, expected):
    _, client = recording(httpx.Response(status))
    with pytest.raises(expected):
        client.create_review("octo/app", 7, "c" * 40, "body", [])


def test_a_missing_permission_is_an_auth_error_but_a_distinct_one():
    assert issubclass(GitHubForbidden, GitHubAuthError)
    _, client = recording(httpx.Response(401))
    with pytest.raises(GitHubAuthError) as e:
        client.create_review("octo/app", 7, "c" * 40, "body", [])
    assert not isinstance(e.value, GitHubForbidden)


@pytest.mark.parametrize("call", [
    lambda c: c.create_review("../etc", 7, "c" * 40, "b", []),
    lambda c: c.create_review("octo/app", 0, "c" * 40, "b", []),
    lambda c: c.list_reviews("octo/app/x", 7),
    lambda c: c.create_check_run("octo", "c" * 40, "n", "success", "t", "s"),
])
def test_bad_targets_never_reach_github(call):
    seen, client = recording({"id": 1})
    with pytest.raises(GitHubError):
        call(client)
    assert seen == []


def test_a_write_answered_with_a_list_is_an_error():
    _, client = recording([1, 2])
    with pytest.raises(GitHubError):
        client.create_review("octo/app", 7, "c" * 40, "b", [])
