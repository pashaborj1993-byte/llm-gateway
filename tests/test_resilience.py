"""Failure cases that must not take a provider out for good or reach the client as a crash."""

import asyncio

import httpx
import pytest
import respx

from gateway.breaker import State
from gateway.config import Settings
from gateway.main import create_app
from gateway.providers import ProviderError
from gateway.providers.openai import OpenAIProvider
from gateway.router import Router
from gateway.schemas import ChatCompletionRequest
from tests.conftest import chat
from tests.fakes import ScriptedProvider

REQ = ChatCompletionRequest(model="auto", messages=[{"role": "user", "content": "one two three"}])
OPENAI = "https://openai.test/v1"


def settings(**kw) -> Settings:
    base = {"retries_per_provider": 0, "retry_backoff_ms": 1, "breaker_failure_threshold": 1}
    return Settings(_env_file=None, **{**base, **kw})


async def half_open_router(provider) -> Router:
    r = Router([provider], settings(breaker_cooldown_s=0))
    r.breakers[provider.name].record_failure()
    assert r.breakers[provider.name].state is State.HALF_OPEN
    return r


async def test_cancelled_probe_does_not_lock_the_provider_out():
    r = await half_open_router(ScriptedProvider("a", ["hang"]))
    task = asyncio.create_task(r.complete(REQ))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    resp, _ = await r.complete(REQ)  # the next request gets to probe
    assert resp.provider == "a"


async def test_abandoned_stream_probe_does_not_lock_the_provider_out():
    r = await half_open_router(ScriptedProvider("a"))
    chunks, _ = await r.stream(REQ)
    await anext(chunks)
    await chunks.aclose()  # the client hung up after the first token
    resp, _ = await r.complete(REQ)
    assert resp.provider == "a"


async def test_provider_that_keeps_breaking_mid_stream_opens_its_circuit():
    r = Router(
        [ScriptedProvider("a", fail_after_chunks=1)],
        settings(breaker_failure_threshold=2, breaker_cooldown_s=60),
    )
    for _ in range(2):
        chunks, _ = await r.stream(REQ)
        with pytest.raises(ProviderError):
            _ = [c async for c in chunks]
    assert r.breakers["a"].state is State.OPEN


def openai_provider() -> OpenAIProvider:
    return OpenAIProvider("sk-test", "gpt-test", OPENAI)


@respx.mock
@pytest.mark.parametrize(
    "body", ["<html>gateway timeout</html>", '{"choices": []}', '{"error": "x"}', "[]"]
)
async def test_unreadable_200_falls_back(body):
    respx.post(f"{OPENAI}/chat/completions").respond(200, text=body)
    resp, trace = await Router([openai_provider(), ScriptedProvider("b")], settings()).complete(REQ)
    assert resp.provider == "b"
    assert "unreadable response" in trace.attempts[0].error


@respx.mock
async def test_garbage_mid_stream_becomes_a_provider_error():
    good = 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
    respx.post(f"{OPENAI}/chat/completions").respond(200, text=good + "data: {oops\n\n")
    r = Router([openai_provider()], settings())
    chunks, _ = await r.stream(REQ)
    with pytest.raises(ProviderError, match="unreadable"):
        _ = [c async for c in chunks]
    assert r.breakers["openai"].state is State.OPEN


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
async def test_bad_provider_key_falls_back_without_retrying(status):
    route = respx.post(f"{OPENAI}/chat/completions").respond(status)
    r = Router([openai_provider(), ScriptedProvider("b")], settings(retries_per_provider=3))
    resp, _ = await r.complete(REQ)
    assert resp.provider == "b"
    assert route.call_count == 1


@respx.mock
async def test_bad_provider_key_is_not_reported_as_the_clients_401():
    respx.post(f"{OPENAI}/chat/completions").respond(401)
    app = create_app(settings(), providers=[openai_provider()])
    async with app.router.lifespan_context(app):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        r = await c.post("/v1/chat/completions", json=chat())
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "all_providers_failed"
