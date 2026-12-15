import time

import pytest

from gateway.config import Settings
from gateway.router import NoProviderAvailable, RequestRejected, Router
from gateway.schemas import ChatCompletionRequest
from tests.fakes import ScriptedProvider


def settings(**kw) -> Settings:
    base = dict(
        retries_per_provider=1,
        retry_backoff_ms=1,
        request_timeout_s=0.2,
        first_token_timeout_s=0.2,
        breaker_failure_threshold=3,
        breaker_cooldown_s=60,
    )
    return Settings(_env_file=None, **(base | kw))


def req(model: str = "auto", **kw) -> ChatCompletionRequest:
    return ChatCompletionRequest(model=model, messages=[{"role": "user", "content": "hi"}], **kw)


def test_plan_pinned_auto_and_plain():
    a, b, c = ScriptedProvider("a"), ScriptedProvider("b"), ScriptedProvider("c")
    r = Router([a, b, c], settings())
    names = lambda plan: [(p.name, m) for p, m in plan]  # noqa: E731
    assert names(r.plan("b/custom")) == [("b", "custom"), ("a", "a-default"), ("c", "c-default")]
    assert names(r.plan("auto")) == [("a", "a-default"), ("b", "b-default"), ("c", "c-default")]
    assert names(r.plan("gpt-x")) == [("a", "gpt-x"), ("b", "b-default"), ("c", "c-default")]
    # an unknown prefix is just part of the model name
    assert names(r.plan("org/model"))[0] == ("a", "org/model")


async def test_happy_path_uses_first_provider():
    a, b = ScriptedProvider("a"), ScriptedProvider("b")
    resp, trace = await Router([a, b], settings()).complete(req())
    assert resp.provider == "a"
    assert not trace.fell_back
    assert b.calls == []


async def test_retries_same_provider_then_succeeds():
    a, b = ScriptedProvider("a", ["error"]), ScriptedProvider("b")
    resp, trace = await Router([a, b], settings()).complete(req())
    assert resp.provider == "a"
    assert [x.outcome for x in trace.attempts] == ["error", "ok"]


async def test_falls_back_after_retries_exhausted():
    a, b = ScriptedProvider("a", ["error", "error"]), ScriptedProvider("b")
    resp, trace = await Router([a, b], settings()).complete(req())
    assert resp.provider == "b"
    assert trace.fell_back and trace.served_by == "b"
    assert b.calls == ["b-default"]


async def test_timeout_falls_back():
    a, b = ScriptedProvider("a", ["hang"]), ScriptedProvider("b")
    started = time.perf_counter()
    resp, trace = await Router([a, b], settings(retries_per_provider=0)).complete(req())
    assert resp.provider == "b"
    assert trace.attempts[0].outcome == "timeout"
    assert time.perf_counter() - started < 1.0


async def test_bad_request_is_not_retried_or_failed_over():
    a, b = ScriptedProvider("a", ["bad_request"]), ScriptedProvider("b")
    with pytest.raises(RequestRejected):
        await Router([a, b], settings()).complete(req())
    assert len(a.calls) == 1 and b.calls == []


async def test_all_fail_raises_with_trace():
    a, b = ScriptedProvider("a", ["error"] * 2), ScriptedProvider("b", ["error"] * 2)
    with pytest.raises(NoProviderAvailable) as ei:
        await Router([a, b], settings()).complete(req())
    assert [x.provider for x in ei.value.trace.attempts] == ["a", "a", "b", "b"]


async def test_open_circuit_skips_provider_instantly():
    a, b = ScriptedProvider("a", ["error"] * 10), ScriptedProvider("b")
    router = Router([a, b], settings(retries_per_provider=0, breaker_failure_threshold=2))
    for _ in range(2):
        await router.complete(req())
    assert router.breakers["a"].state == "open"

    calls_before = len(a.calls)
    started = time.perf_counter()
    resp, trace = await router.complete(req())
    assert resp.provider == "b"
    assert trace.attempts[0].outcome == "skipped_open_circuit"
    assert len(a.calls) == calls_before  # a was not called at all
    assert time.perf_counter() - started < 0.05


async def test_total_deadline_is_respected():
    providers = [ScriptedProvider(n, ["hang"] * 5) for n in "abc"]
    s = settings(request_timeout_s=10, total_timeout_s=0.3)
    started = time.perf_counter()
    with pytest.raises(NoProviderAvailable):
        await Router(providers, s).complete(req())
    assert time.perf_counter() - started < 0.6


async def test_stream_fails_over_before_first_token():
    a, b = ScriptedProvider("a", ["error", "error"]), ScriptedProvider("b")
    chunks, trace = await Router([a, b], settings()).stream(req(stream=True))
    text = "".join([c.delta async for c in chunks])
    assert trace.served_by == "b"
    assert text.startswith("[b]")


async def test_stream_first_token_timeout_fails_over():
    a, b = ScriptedProvider("a", ["hang"]), ScriptedProvider("b")
    chunks, trace = await Router([a, b], settings(retries_per_provider=0)).stream(req())
    assert [c async for c in chunks]
    assert trace.attempts[0].outcome == "timeout"


async def test_stream_failure_after_first_token_propagates_and_counts():
    from gateway.providers import ProviderError

    a = ScriptedProvider("a", fail_after_chunks=2)
    router = Router([a, ScriptedProvider("b")], settings())
    chunks, trace = await router.stream(req())
    got = []
    with pytest.raises(ProviderError):
        async for c in chunks:
            got.append(c)
    assert len(got) == 2
    assert router.breakers["a"]._failures == 1


async def test_retry_on_same_provider_is_not_a_fallback():
    a = ScriptedProvider("a", ["error"])
    _, trace = await Router([a, ScriptedProvider("b")], settings()).complete(req())
    assert trace.served_by == "a" and not trace.fell_back
