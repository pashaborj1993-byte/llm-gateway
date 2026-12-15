from collections.abc import AsyncIterator

import httpx

from gateway.config import Settings
from gateway.main import create_app
from gateway.providers import Provider, ProviderError
from tests.conftest import chat


class FailingProvider(Provider):
    name = "broken"

    async def complete(self, req):
        raise ProviderError(self.name, "HTTP 503", status=503)

    async def stream(self, req) -> AsyncIterator:
        raise ProviderError(self.name, "HTTP 503", status=503)
        yield  # pragma: no cover


async def _client(provider):
    app = create_app(Settings(_env_file=None), providers=[provider])
    return app, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_provider_failure_returns_502():
    app, c = await _client(FailingProvider())
    async with app.router.lifespan_context(app), c:
        r = await c.post("/v1/chat/completions", json=chat())
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "provider_failed"


async def test_provider_failure_mid_stream_emits_error_then_done():
    app, c = await _client(FailingProvider())
    async with app.router.lifespan_context(app), c:
        async with c.stream("POST", "/v1/chat/completions", json=chat(stream=True)) as r:
            lines = [ln async for ln in r.aiter_lines() if ln.startswith("data: ")]
    assert '"upstream_error"' in lines[0]
    assert lines[-1] == "data: [DONE]"
