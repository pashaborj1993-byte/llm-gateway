import json

import httpx
import pytest
import respx

from gateway.providers import ProviderError
from gateway.providers.ollama import OllamaProvider
from gateway.schemas import ChatCompletionRequest

BASE = "http://ollama.test"


def req(**kw) -> ChatCompletionRequest:
    return ChatCompletionRequest(
        model=kw.pop("model", "ollama/llama3.2:1b"),
        messages=[{"role": "user", "content": "hi"}],
        **kw,
    )


@pytest.fixture
async def provider():
    p = OllamaProvider(BASE, default_model="default-model")
    yield p
    await p.aclose()


@respx.mock
async def test_complete_maps_response_and_usage(provider):
    route = respx.post(f"{BASE}/api/chat").respond(
        json={
            "model": "llama3.2:1b",
            "message": {"role": "assistant", "content": "hello!"},
            "done": True,
            "done_reason": "stop",
            "prompt_eval_count": 7,
            "eval_count": 3,
        }
    )
    resp = await provider.complete(req(temperature=0.2, max_tokens=5))

    sent = json.loads(route.calls.last.request.content)
    assert sent["model"] == "llama3.2:1b"  # "ollama/" prefix stripped
    assert sent["stream"] is False
    assert sent["options"] == {"temperature": 0.2, "num_predict": 5}
    assert resp.provider == "ollama"
    assert resp.choices[0].message.content == "hello!"
    assert resp.usage.total_tokens == 10


@respx.mock
async def test_auto_model_uses_default(provider):
    route = respx.post(f"{BASE}/api/chat").respond(
        json={"message": {"role": "assistant", "content": "x"}, "done": True}
    )
    await provider.complete(req(model="auto"))
    assert json.loads(route.calls.last.request.content)["model"] == "default-model"


@respx.mock
async def test_stream_parses_ndjson(provider):
    lines = [
        {"message": {"content": "Hel"}, "done": False},
        {"message": {"content": "lo"}, "done": False},
        {"done": True, "done_reason": "stop", "prompt_eval_count": 2, "eval_count": 2},
    ]
    respx.post(f"{BASE}/api/chat").respond(content="\n".join(json.dumps(x) for x in lines).encode())
    chunks = [c async for c in provider.stream(req(stream=True))]
    assert "".join(c.delta for c in chunks) == "Hello"
    assert chunks[-1].finish_reason == "stop"
    assert chunks[-1].usage.total_tokens == 4


@respx.mock
@pytest.mark.parametrize(
    ("status", "retryable"), [(500, True), (503, True), (429, True), (400, False), (404, False)]
)
async def test_http_errors_classified(provider, status, retryable):
    respx.post(f"{BASE}/api/chat").respond(status_code=status)
    with pytest.raises(ProviderError) as ei:
        await provider.complete(req())
    assert ei.value.status == status
    assert ei.value.retryable is retryable


@respx.mock
async def test_connection_error_is_retryable(provider):
    respx.post(f"{BASE}/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ProviderError) as ei:
        await provider.complete(req())
    assert ei.value.retryable
