import httpx
import pytest

from gateway.config import Settings
from gateway.main import create_app
from tests.conftest import chat
from tests.fakes import ScriptedProvider


@pytest.fixture
def make_client():
    async def _make(*providers, **kw):
        s = Settings(_env_file=None, retry_backoff_ms=1, request_timeout_s=0.2, **kw)
        app = create_app(s, providers=list(providers))
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        return client, ctx

    return _make


async def test_fallback_is_visible_in_headers(make_client):
    c, ctx = await make_client(ScriptedProvider("a", ["error"] * 2), ScriptedProvider("b"))
    r = await c.post("/v1/chat/completions", json=chat())
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 200
    assert r.json()["provider"] == "b"
    assert r.headers["x-gateway-provider"] == "b"
    assert r.headers["x-gateway-fallback"] == "true"
    assert r.headers["x-gateway-attempts"] == "3"


async def test_all_failed_is_502_with_attempts(make_client):
    c, ctx = await make_client(ScriptedProvider("a", ["error"] * 2))
    r = await c.post("/v1/chat/completions", json=chat())
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 502
    err = r.json()["error"]
    assert err["code"] == "all_providers_failed"
    assert [a["outcome"] for a in err["attempts"]] == ["error", "error"]


async def test_all_circuits_open_is_503(make_client):
    c, ctx = await make_client(
        ScriptedProvider("a", ["error"] * 9), retries_per_provider=0, breaker_failure_threshold=1
    )
    await c.post("/v1/chat/completions", json=chat())
    r = await c.post("/v1/chat/completions", json=chat())
    providers = (await c.get("/v1/providers")).json()["providers"]
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "all_circuits_open"
    assert providers[0]["circuit"] == "open"


async def test_bad_request_passes_through(make_client):
    c, ctx = await make_client(ScriptedProvider("a", ["bad_request"]), ScriptedProvider("b"))
    r = await c.post("/v1/chat/completions", json=chat())
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "rejected_by_provider"


async def test_stream_failure_before_first_token_is_plain_json_error(make_client):
    c, ctx = await make_client(ScriptedProvider("a", ["error"] * 2))
    r = await c.post("/v1/chat/completions", json=chat(stream=True))
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 502
    assert r.headers["content-type"].startswith("application/json")


async def test_stream_failure_mid_stream_emits_error_then_done(make_client):
    c, ctx = await make_client(ScriptedProvider("a", fail_after_chunks=1))
    async with c.stream("POST", "/v1/chat/completions", json=chat(stream=True)) as r:
        lines = [ln async for ln in r.aiter_lines() if ln.startswith("data: ")]
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 200
    assert '"upstream_error"' in lines[-2]
    assert lines[-1] == "data: [DONE]"
