import json

import pytest
import respx

from gateway.providers import ProviderError
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.openai import OpenAIProvider
from gateway.schemas import ChatCompletionRequest

OAI = "https://openai.test/v1"
ANT = "https://anthropic.test/v1"


def req(**kw) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=kw.pop("model", "m"),
        messages=[
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
        ],
        **kw,
    )


def sse_body(events: list[tuple[str | None, dict | str]]) -> bytes:
    out = []
    for event, data in events:
        if event:
            out.append(f"event: {event}")
        out.append(f"data: {data if isinstance(data, str) else json.dumps(data)}")
        out.append("")
    return ("\n".join(out) + "\n").encode()


@pytest.fixture
async def openai():
    p = OpenAIProvider("sk-test", "gpt-default", base_url=OAI)
    yield p
    await p.aclose()


@pytest.fixture
async def anthropic():
    p = AnthropicProvider("ant-test", "claude-default", base_url=ANT)
    yield p
    await p.aclose()


@respx.mock
async def test_openai_complete(openai):
    route = respx.post(f"{OAI}/chat/completions").respond(
        json={
            "model": "m",
            "choices": [
                {"message": {"role": "assistant", "content": "yo"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
    )
    resp = await openai.complete(req(max_tokens=9))
    sent = route.calls.last.request
    assert sent.headers["authorization"] == "Bearer sk-test"
    assert json.loads(sent.content)["max_completion_tokens"] == 9
    assert resp.choices[0].message.content == "yo"
    assert resp.usage.total_tokens == 4


@respx.mock
async def test_openai_stream_with_usage(openai):
    respx.post(f"{OAI}/chat/completions").respond(
        content=sse_body(
            [
                (None, {"choices": [{"delta": {"content": "Hel"}, "finish_reason": None}]}),
                (None, {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]}),
                (
                    None,
                    {
                        "choices": [],
                        "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
                    },
                ),
                (None, "[DONE]"),
            ]
        )
    )
    chunks = [c async for c in openai.stream(req(stream=True))]
    assert "".join(c.delta for c in chunks) == "Hello"
    assert chunks[-1].finish_reason == "stop"
    assert chunks[-1].usage.total_tokens == 4


@respx.mock
async def test_openai_429_is_retryable(openai):
    respx.post(f"{OAI}/chat/completions").respond(status_code=429)
    with pytest.raises(ProviderError) as ei:
        await openai.complete(req())
    assert ei.value.retryable and ei.value.status == 429


@respx.mock
async def test_anthropic_complete_translates_format(anthropic):
    route = respx.post(f"{ANT}/messages").respond(
        json={
            "model": "m",
            "content": [{"type": "text", "text": "hey"}],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    )
    resp = await anthropic.complete(req(temperature=1.5))
    sent = json.loads(route.calls.last.request.content)
    assert route.calls.last.request.headers["x-api-key"] == "ant-test"
    assert sent["system"] == "be brief"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]
    assert sent["max_tokens"] == 1024
    assert sent["temperature"] == 1.0  # clamped to Anthropic's range
    assert resp.choices[0].message.content == "hey"
    assert resp.choices[0].finish_reason == "length"
    assert resp.usage.total_tokens == 7


@respx.mock
async def test_anthropic_stream(anthropic):
    respx.post(f"{ANT}/messages").respond(
        content=sse_body(
            [
                ("message_start", {"message": {"usage": {"input_tokens": 4}}}),
                ("content_block_delta", {"delta": {"type": "text_delta", "text": "Hi "}}),
                ("content_block_delta", {"delta": {"type": "text_delta", "text": "there"}}),
                (
                    "message_delta",
                    {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
                ),
                ("message_stop", {}),
            ]
        )
    )
    chunks = [c async for c in anthropic.stream(req(stream=True))]
    assert "".join(c.delta for c in chunks) == "Hi there"
    assert chunks[-1].finish_reason == "stop"
    assert chunks[-1].usage.total_tokens == 6


@respx.mock
async def test_anthropic_overloaded_error_event(anthropic):
    respx.post(f"{ANT}/messages").respond(
        content=sse_body([("error", {"error": {"type": "overloaded_error", "message": "busy"}})])
    )
    with pytest.raises(ProviderError):
        _ = [c async for c in anthropic.stream(req(stream=True))]
