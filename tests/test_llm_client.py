from unittest import mock

import httpx2 as httpx
import openai
import pytest

from services.llm_client import LLMClient, LLMError

REQ = httpx.Request("POST", "http://test")


def make_response(content="ok"):
    msg = mock.Mock(content=content)
    return mock.Mock(choices=[mock.Mock(message=msg)])


def make_llm(effects, **kwargs):
    sdk = mock.MagicMock()
    sdk.with_options.return_value = sdk
    sdk.chat.completions.create.side_effect = effects
    return LLMClient(client=sdk, **kwargs), sdk


def status_error(cls, code):
    return cls("err", response=httpx.Response(code, request=REQ), body=None)


@pytest.fixture(autouse=True)
def no_sleep():
    with mock.patch("time.sleep") as s:
        yield s


def test_success_first_try(no_sleep):
    llm, sdk = make_llm([make_response("great")])
    assert llm.complete("hi") == "great"
    assert sdk.chat.completions.create.call_count == 1
    no_sleep.assert_not_called()


def test_retries_then_succeeds(no_sleep):
    rl = status_error(openai.RateLimitError, 429)
    llm, sdk = make_llm([rl, rl, make_response()])
    assert llm.complete("hi") == "ok"
    assert sdk.chat.completions.create.call_count == 3
    assert no_sleep.call_count == 2


def test_backoff_grows(no_sleep):
    rl = status_error(openai.RateLimitError, 429)
    llm, _ = make_llm([rl, rl, rl, make_response()])
    llm.complete("hi")
    delays = [c.args[0] for c in no_sleep.call_args_list]
    assert delays[0] < delays[1] < delays[2]


def test_gives_up_after_max_retries(no_sleep):
    rl = status_error(openai.RateLimitError, 429)
    llm, sdk = make_llm([rl] * 10, max_retries=2)
    with pytest.raises(LLMError):
        llm.complete("hi")
    assert sdk.chat.completions.create.call_count == 3


def test_connection_error_is_retried():
    llm, sdk = make_llm([openai.APIConnectionError(request=REQ), make_response()])
    assert llm.complete("hi") == "ok"
    assert sdk.chat.completions.create.call_count == 2


def test_auth_error_not_retried():
    llm, sdk = make_llm([status_error(openai.AuthenticationError, 401)])
    with pytest.raises(LLMError, match="Authentication"):
        llm.complete("hi")
    assert sdk.chat.completions.create.call_count == 1


def test_bad_request_not_retried():
    llm, sdk = make_llm([status_error(openai.BadRequestError, 400)])
    with pytest.raises(LLMError):
        llm.complete("hi")
    assert sdk.chat.completions.create.call_count == 1


def test_empty_response_raises():
    llm, _ = make_llm([make_response("")])
    with pytest.raises(LLMError):
        llm.complete("hi")


@pytest.mark.parametrize("prompt", ["", "   ", None])
def test_empty_prompt_rejected(prompt):
    llm, _ = make_llm([])
    with pytest.raises(ValueError):
        llm.complete(prompt)


REVIEW_JSON = '{"summary": "Adds a print.", "findings": []}'


def prompt_of(sdk, call=-1):
    return sdk.chat.completions.create.call_args_list[call].kwargs["messages"][0]["content"]


def test_review_diff_builds_prompt():
    llm, sdk = make_llm([make_response(REVIEW_JSON)])
    llm.review_diff("a.py", "+print(1)", commit_message="add print")
    prompt = prompt_of(sdk)
    assert "a.py" in prompt and "+print(1)" in prompt and "add print" in prompt
    for word in ('"summary"', '"findings"', '"severity"', '"suggestion"'):
        assert word in prompt


def test_review_diff_returns_markdown():
    llm, _ = make_llm([make_response(REVIEW_JSON)])
    text = llm.review_diff("a.py", "+print(1)")
    assert "## Summary" in text and "Adds a print." in text and "No issues found." in text


def test_review_diff_truncates_large_diff():
    llm, sdk = make_llm([make_response(REVIEW_JSON)], max_diff_chars=50)
    llm.review_diff("a.py", "x" * 500)
    prompt = prompt_of(sdk)
    assert "x" * 51 not in prompt and "[diff truncated]" in prompt


def test_model_from_env(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    llm, _ = make_llm([])
    assert llm.model == "env-model"


def test_explicit_model_wins(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "env-model")
    llm, _ = make_llm([], model="explicit")
    assert llm.model == "explicit"


@pytest.mark.parametrize("kwargs", [
    {"max_retries": -1}, {"base_delay": -1}, {"base_delay": 5, "max_delay": 1},
    {"max_completion_tokens": 0},
])
def test_invalid_config_rejected(kwargs):
    with pytest.raises(ValueError):
        make_llm([], **kwargs)


def test_review_diff_includes_context_block():
    llm, sdk = make_llm([make_response(REVIEW_JSON)])
    llm.review_diff("a.py", "+x", context="History: foo")
    assert "Context:\nHistory: foo" in prompt_of(sdk)


def test_review_diff_without_context_has_no_context_block():
    llm, sdk = make_llm([make_response(REVIEW_JSON)])
    llm.review_diff("a.py", "+x")
    prompt = prompt_of(sdk)
    assert "Context:" not in prompt and "File: a.py\nDiff (" in prompt


# --- structured reviews ---------------------------------------------------------

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c"
GOOD = (
    '{"summary": "Adds b.", "findings": [{"line": 2, "end_line": null, "severity": "major",'
    ' "category": "bug", "title": "b is wrong", "body": "Use c.", "suggestion": "c"}]}'
)


def test_the_model_sees_new_file_line_numbers():
    llm, sdk = make_llm([make_response(GOOD)])
    llm.review_structured("a.py", DIFF)
    assert "     2 +b" in prompt_of(sdk) and "     1  a" in prompt_of(sdk)


def test_structured_output_is_requested_and_parsed():
    llm, sdk = make_llm([make_response(GOOD)])
    result = llm.review_structured("a.py", DIFF)
    fmt = sdk.chat.completions.create.call_args.kwargs["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    assert result.raw is None and result.summary == "Adds b."
    (finding,) = result.findings
    assert (finding.line, finding.severity, finding.category, finding.suggestion) == (2, "major", "bug", "c")


def test_a_model_without_structured_output_is_asked_without_it_from_then_on():
    llm, sdk = make_llm([status_error(openai.BadRequestError, 400), make_response(GOOD), make_response(GOOD)])
    assert llm.review_structured("a.py", DIFF).summary == "Adds b."
    assert llm.review_structured("a.py", DIFF).summary == "Adds b."
    calls = sdk.chat.completions.create.call_args_list
    assert ["response_format" in c.kwargs for c in calls] == [True, False, False]


def test_a_request_that_is_bad_for_another_reason_keeps_structured_output_on():
    bad = status_error(openai.BadRequestError, 400)
    llm, sdk = make_llm([bad, bad, make_response(GOOD)])
    with pytest.raises(LLMError):
        llm.review_structured("a.py", DIFF)
    llm.review_structured("a.py", DIFF)
    assert "response_format" in sdk.chat.completions.create.call_args.kwargs


def test_invalid_json_is_asked_for_once_more():
    llm, sdk = make_llm([make_response("Looks fine to me!"), make_response(GOOD)])
    result = llm.review_structured("a.py", DIFF)
    assert result.raw is None and len(result.findings) == 1
    assert sdk.chat.completions.create.call_count == 2
    assert "could not be read as JSON" in prompt_of(sdk) and "could not be read" not in prompt_of(sdk, 0)


def test_two_invalid_replies_keep_the_first_as_plain_text():
    llm, sdk = make_llm([make_response("Looks fine to me!"), make_response("still prose")])
    result = llm.review_structured("a.py", DIFF)
    assert result.raw == "Looks fine to me!" and result.findings == []
    assert sdk.chat.completions.create.call_count == 2
    # review_diff returns that text unchanged
    llm2, _ = make_llm([make_response("Looks fine to me!"), make_response("still prose")])
    assert llm2.review_diff("a.py", DIFF) == "Looks fine to me!"


def test_a_failed_repair_call_keeps_the_first_reply():
    llm, _ = make_llm([make_response("prose"), status_error(openai.BadRequestError, 400),
                       status_error(openai.BadRequestError, 400)])
    assert llm.review_structured("a.py", DIFF).raw == "prose"


def test_an_auth_error_during_repair_is_not_swallowed():
    llm, _ = make_llm([make_response("prose"), status_error(openai.AuthenticationError, 401)])
    with pytest.raises(LLMError, match="Authentication"):
        llm.review_structured("a.py", DIFF)


def test_an_empty_diff_is_rejected():
    llm, _ = make_llm([])
    with pytest.raises(ValueError):
        llm.review_structured("a.py", "  ")
