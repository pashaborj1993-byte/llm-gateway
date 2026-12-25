import asyncio

import fakeredis
import httpx
import pytest

from gateway.config import Settings
from gateway.limits import RedisLimiter
from gateway.main import create_app
from gateway.providers.mock import MockProvider
from gateway.router import Router
from gateway.teams import TeamsConfig, hash_key
from tests.conftest import chat
from tests.fakes import ScriptedProvider

KEY = "gw-team-a"


def teams(**limits) -> TeamsConfig:
    return TeamsConfig.model_validate(
        {
            "teams": [{"id": "a", "key_hashes": [hash_key(KEY)], "limits": limits}],
            "pricing": {"mock-1": {"input": 1000, "output": 1000}},  # $0.001 per token
        }
    )


@pytest.fixture
def make_client():
    async def _make(cfg: TeamsConfig):
        redis = fakeredis.FakeAsyncRedis()
        app = create_app(
            Settings(_env_file=None),
            providers=[MockProvider()],
            teams=cfg,
            limiter=RedisLimiter(redis),
        )
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://t",
            headers={"Authorization": f"Bearer {KEY}"},
        )
        return c, ctx, app

    return _make


async def drain(app) -> None:
    await asyncio.gather(*list(app.state.background))


async def test_missing_or_bad_key_is_401(make_client):
    c, ctx, _ = await make_client(teams())
    r1 = await c.post("/v1/chat/completions", json=chat(), headers={"Authorization": ""})
    r2 = await c.post("/v1/chat/completions", json=chat(), headers={"Authorization": "Bearer gw-x"})
    await ctx.__aexit__(None, None, None)
    for r in (r1, r2):
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "invalid_api_key"


async def test_rate_limit_headers_and_429(make_client):
    c, ctx, _ = await make_client(teams(requests_per_minute=60, burst=2))
    r1 = await c.post("/v1/chat/completions", json=chat())
    r2 = await c.post("/v1/chat/completions", json=chat())
    r3 = await c.post("/v1/chat/completions", json=chat())
    await ctx.__aexit__(None, None, None)
    assert r1.status_code == r2.status_code == 200
    assert r1.headers["x-ratelimit-limit-requests"] == "60"
    assert r1.headers["x-ratelimit-remaining-requests"] == "1"
    assert r3.status_code == 429
    assert r3.json()["error"]["code"] == "rate_limit_exceeded"
    assert r3.headers["retry-after"] == "1"


async def test_spend_is_recorded_and_budget_enforced(make_client):
    c, ctx, app = await make_client(teams(monthly_budget_usd=0.04))
    ask = chat("hello there", max_tokens=10)
    r = await c.post("/v1/chat/completions", json=ask)
    await drain(app)
    usage = (await c.get("/v1/usage")).json()
    tokens = r.json()["usage"]["total_tokens"]
    assert usage["team"] == "a"
    assert usage["spent_usd_this_month"] == pytest.approx(tokens * 0.001)

    # keep going until the budget is used up
    for _ in range(20):
        r = await c.post("/v1/chat/completions", json=ask)
        await drain(app)
        if r.status_code == 429:
            break
    await ctx.__aexit__(None, None, None)
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "budget_exceeded"


async def test_simultaneous_requests_stay_inside_the_budget(make_client):
    c, ctx, app = await make_client(teams(monthly_budget_usd=0.1))
    ask = chat("hello there", max_tokens=10)
    replies = await asyncio.gather(
        *(c.post("/v1/chat/completions", json=ask) for _ in range(40)),
        *(c.post("/v1/chat/completions", json=ask | {"stream": True}) for _ in range(40)),
    )
    await drain(app)
    spent = (await c.get("/v1/usage")).json()["spent_usd_this_month"]
    held = await app.state.limiter.redis.get("gw:hold:{a}:sum")
    await ctx.__aexit__(None, None, None)
    codes = {r.status_code for r in replies}
    assert codes == {200, 429}
    assert 0 < spent <= 0.1
    assert int(held) == 0  # every hold was given back


@pytest.mark.parametrize("stream", [False, True])
async def test_failed_request_gives_its_hold_back(make_client, stream):
    c, ctx, app = await make_client(teams(monthly_budget_usd=0.03))
    app.state.router = Router([ScriptedProvider("mock", ["bad_request"])], Settings(_env_file=None))
    ask = chat("hello there", max_tokens=10, stream=stream)
    first = await c.post("/v1/chat/completions", json=ask)
    await drain(app)
    second = await c.post("/v1/chat/completions", json=ask)
    await ctx.__aexit__(None, None, None)
    assert (first.status_code, second.status_code) == (400, 200)


async def test_streaming_usage_is_recorded(make_client):
    c, ctx, app = await make_client(teams())
    async with c.stream("POST", "/v1/chat/completions", json=chat("a b c", stream=True)) as r:
        _ = [ln async for ln in r.aiter_lines()]
    await drain(app)
    spent = (await c.get("/v1/usage")).json()["spent_usd_this_month"]
    await ctx.__aexit__(None, None, None)
    assert spent > 0


async def test_auth_off_without_teams():
    app = create_app(Settings(_env_file=None), providers=[MockProvider()])
    async with app.router.lifespan_context(app):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        r = await c.post("/v1/chat/completions", json=chat())
        u = await c.get("/v1/usage")
    assert r.status_code == 200
    assert u.json() == {"team": None, "auth": "disabled"}
