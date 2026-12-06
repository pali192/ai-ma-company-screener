import json

import anthropic
import httpx
import openai
import pytest

from app.config import Settings
from app.llm import provider
from app.llm.demo_provider import analyze as demo_analyze
from app.llm.demo_provider import load_company
from app.llm.provider import Budget, InvalidOutput, ProviderError, Usage
from app.llm.tools import TOOL_NAME, EvidenceSearch
from app.schemas import CompanyInput
from app.services.sample import EXAMPLE

COMPANY = CompanyInput(name="Kesselwerk Controls", website="https://kesselwerk.example/")


def finished_openai(text):
    return [
        {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    ]


def mock_sdk(monkeypatch, name, handler):
    module = openai if name == "openai" else anthropic
    constructor = module.OpenAI if name == "openai" else module.Anthropic
    monkeypatch.setattr(
        module,
        constructor.__name__,
        lambda **kwargs: constructor(
            **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler))
        ),
    )


@pytest.mark.parametrize("name", ["openai", "anthropic"])
def test_sdk_structured_output_with_evidence_tool(monkeypatch, name):
    passages = load_company(COMPANY.website)
    sample = demo_analyze(passages, EXAMPLE, EvidenceSearch(passages))
    requests = []

    def handler(request):
        data = json.loads(request.content)
        requests.append(data)
        call = len(requests) == 1
        if name == "openai":
            assert request.url.path.endswith("/responses")
            output = (
                [
                    {
                        "type": "function_call",
                        "id": "fc_1",
                        "call_id": "call_1",
                        "name": TOOL_NAME,
                        "arguments": '{"query":"annual sales","limit":2}',
                        "status": "completed",
                    }
                ]
                if call
                else finished_openai(sample.model_dump_json())
            )
            return httpx.Response(
                200,
                json=dict(
                    id="resp_1",
                    status="completed",
                    output=output,
                    usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                ),
            )
        assert request.url.path.endswith("/messages")
        blocks = (
            [
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": TOOL_NAME,
                    "input": {"query": "annual sales", "limit": 2},
                }
            ]
            if call
            else [{"type": "text", "text": sample.model_dump_json()}]
        )
        return httpx.Response(
            200,
            json=dict(
                id="msg_1",
                content=blocks,
                role="assistant",
                type="message",
                model="fixture-model",
                stop_reason="tool_use" if call else "end_turn",
                usage={"input_tokens": 10, "output_tokens": 5},
            ),
        )

    mock_sdk(monkeypatch, name, handler)
    settings = Settings(
        _env_file=None,
        **{
            f"{name}_api_key": "test-key",
            f"{name}_model": "fixture-model",
            f"{name}_input_usd_per_million": 2,
            f"{name}_output_usd_per_million": 8,
        },
    )
    usage = Usage()
    actual = provider.analyze(settings, name, COMPANY, EXAMPLE, passages, Budget(settings, name), usage)
    assert actual == sample
    assert usage.requests == 2 and usage.tool_calls == 1
    assert usage.input_tokens == 20 and usage.output_tokens == 10 and usage.cost == 0.00012
    if name == "openai":
        assert requests[0]["text"]["format"]["strict"] is True
        assert requests[1]["input"][-1]["call_id"] == "call_1"
        assert requests[0]["store"] is False
        tool_result = requests[1]["input"][-1]["output"]
    else:
        assert requests[0]["output_config"]["format"]["type"] == "json_schema"
        assert requests[1]["messages"][-1]["content"][0]["tool_use_id"] == "toolu_1"
        tool_result = requests[1]["messages"][-1]["content"][0]["content"]
    assert json.loads(tool_result)["passages"][0]["text"].startswith("Annual sales:")


@pytest.mark.parametrize("always_invalid", [False, True])
@pytest.mark.parametrize("name", ["openai", "anthropic"])
def test_fallback_repairs_once_then_rejects(monkeypatch, always_invalid, name):
    passages = load_company(COMPANY.website)
    sample = demo_analyze(passages, EXAMPLE, EvidenceSearch(passages))
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        text = '{"nonsense": true}' if always_invalid or len(requests) == 1 else sample.model_dump_json()
        if name == "anthropic":
            return httpx.Response(200, json=anthropic_message(text))
        return httpx.Response(
            200,
            json=dict(
                id="resp_1",
                status="completed",
                output=finished_openai(text),
                usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            ),
        )

    mock_sdk(monkeypatch, name, handler)
    settings = Settings(
        _env_file=None,
        **{f"{name}_native_schema": False, f"{name}_api_key": "test-key", f"{name}_model": "fixture-model"},
    )
    usage = Usage()
    args = (settings, name, COMPANY, EXAMPLE, passages, Budget(settings, name), usage)
    if always_invalid:
        with pytest.raises(InvalidOutput):
            provider.analyze(*args)
    else:
        assert provider.analyze(*args) == sample
    assert usage.requests == 2
    format_key, system_key = ("text", "instructions") if name == "openai" else ("output_config", "system")
    assert format_key not in requests[0]
    assert "Return JSON matching this schema" in requests[0][system_key]
    assert "previous output failed validation" in requests[1][system_key]


def anthropic_message(text, stop_reason="end_turn"):
    return {
        "id": "msg_fixture",
        "type": "message",
        "role": "assistant",
        "model": "fixture-model",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 30, "output_tokens": 10},
    }


def run_mocked_provider(monkeypatch, name, handler):
    mock_sdk(monkeypatch, name, handler)
    settings = Settings(
        _env_file=None,
        **{
            f"{name}_api_key": "test-key",
            f"{name}_model": "fixture-model",
            f"{name}_input_usd_per_million": 2,
            f"{name}_output_usd_per_million": 8,
        },
    )
    usage = Usage()
    passages = load_company(COMPANY.website)
    return (settings, name, COMPANY, EXAMPLE, passages, Budget(settings, name), usage), usage


def test_openai_incomplete_without_usage_reports_reason_and_repairs_once(monkeypatch):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp_incomplete",
                "object": "response",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
                "usage": None,
            },
        )

    args, usage = run_mocked_provider(monkeypatch, "openai", handler)
    with pytest.raises(InvalidOutput, match="output token limit"):
        provider.analyze(*args)
    assert len(requests) == usage.requests == usage.unmetered_requests == 2
    assert usage.cost is None
    assert "previous output failed validation" in requests[1]["instructions"]


def test_openai_completed_response_without_usage_still_parses(monkeypatch):
    passages = load_company(COMPANY.website)
    expected = demo_analyze(passages, EXAMPLE, EvidenceSearch(passages))

    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": "resp_completed",
                "object": "response",
                "status": "completed",
                "output": finished_openai(expected.model_dump_json()),
                "usage": None,
            },
        )

    args, usage = run_mocked_provider(monkeypatch, "openai", handler)
    assert provider.analyze(*args) == expected
    assert usage.requests == usage.unmetered_requests == 1 and usage.cost is None


def test_openai_content_filter_is_reported_without_repair(monkeypatch):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": "resp_filtered",
                "object": "response",
                "status": "incomplete",
                "incomplete_details": {"reason": "content_filter"},
                "output": [],
                "usage": None,
            },
        )

    args, usage = run_mocked_provider(monkeypatch, "openai", handler)
    with pytest.raises(ProviderError, match="content filtering") as raised:
        provider.analyze(*args)
    assert not isinstance(raised.value, InvalidOutput)
    assert usage.requests == usage.unmetered_requests == 1


@pytest.mark.parametrize("name", ["openai", "anthropic"])
def test_provider_refusal_is_safe_and_does_not_trigger_repair(monkeypatch, name):
    def handler(request):
        if name == "anthropic":
            return httpx.Response(200, json=anthropic_message("Provider refusal details", "refusal"))
        output = finished_openai("")
        output[0]["content"] = [{"type": "refusal", "refusal": "Provider refusal details"}]
        return httpx.Response(
            200, json={"id": "resp_refusal", "status": "completed", "output": output, "usage": None}
        )

    args, usage = run_mocked_provider(monkeypatch, name, handler)
    with pytest.raises(ProviderError, match="declined to complete") as raised:
        provider.analyze(*args)
    assert "Provider refusal details" not in str(raised.value)
    assert usage.requests == 1


def test_openai_rate_limit_retries_once_and_omits_response_body(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    def handler(request):
        return httpx.Response(
            429,
            headers={"x-request-id": "req_fixture123", "retry-after": "1"},
            json={"error": {"message": "Private provider response body", "type": "rate_limit_error"}},
        )

    args, usage = run_mocked_provider(monkeypatch, "openai", handler)
    with pytest.raises(ProviderError, match=r"quota or spending limit.*HTTP 429.*req_fixture123") as raised:
        provider.analyze(*args)
    assert "Private provider response body" not in str(raised.value)
    assert usage.requests == usage.unmetered_requests == 2


def test_budget_blocks_unauthorized_estimated_cost():
    settings = Settings(
        _env_file=None, max_spend_usd=0.00001, openai_input_usd_per_million=2, openai_output_usd_per_million=8
    )
    budget = Budget(settings, "openai")
    usage = Usage()
    with pytest.raises(ProviderError, match="spending limit"):
        budget.call(lambda: None, {}, usage, lambda _: (0, 0))
    assert usage.requests == 0
