"""Request ids, request logs, readiness, body limits and last-resort errors."""

import json
import logging
from contextlib import asynccontextmanager

import fakeredis
import httpx
import pytest
from redis.asyncio import Redis

from gateway.config import Settings
from gateway.limits import RedisLimiter
from gateway.logs import JsonFormatter, TextFormatter
from gateway.main import create_app
from gateway.providers.mock import MockProvider
from tests.conftest import chat
from tests.fakes import ScriptedProvider
from tests.test_api_auth import KEY, teams


@pytest.fixture
def logged():
    """Every line the gateway logs, as the JSON it would print."""
    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(JsonFormatter().format(record))

    logger = logging.getLogger("gateway")
    handler, level = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield lines
    logger.removeHandler(handler)
    logger.setLevel(level)


def request_lines(lines: list[str]) -> list[dict]:
    return [d for d in map(json.loads, lines) if d["msg"] == "request"]


@asynccontextmanager
async def running(*providers, redis=None, fail_open=True, **kw):
    s = Settings(_env_file=None, retry_backoff_ms=1, rate_limit_fail_open=fail_open, **kw)
    cfg = teams() if redis is not None else None
    limiter = RedisLimiter(redis, fail_open=fail_open) if redis is not None else None
    app = create_app(s, providers=list(providers) or [MockProvider()], teams=cfg, limiter=limiter)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://t",
            headers={"Authorization": f"Bearer {KEY}"},
        ) as c:
            yield c


def dead_redis() -> Redis:
    return Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.05)


async def test_request_id_is_echoed_or_generated():
    async with running() as c:
        mine = await c.get("/healthz", headers={"X-Request-ID": "order-42.retry_1"})
        fresh = [(await c.get("/healthz")).headers["x-request-id"] for _ in range(2)]
        unsafe = await c.get("/healthz", headers={"X-Request-ID": "a b{}"})
        too_long = await c.get("/healthz", headers={"X-Request-ID": "x" * 129})
        failed = await c.post("/v1/chat/completions", json={})
    assert mine.headers["x-request-id"] == "order-42.retry_1"
    assert fresh[0] != fresh[1]
    assert unsafe.headers["x-request-id"] != "a b{}"
    assert len(too_long.headers["x-request-id"]) == 32
    assert failed.status_code == 400 and failed.headers["x-request-id"]


async def test_one_log_line_has_cost_and_latency(logged):
    a = ScriptedProvider("a", ["error"] * 2)
    b = ScriptedProvider("b")
    b.default_model = "mock-1"  # has a price in the test teams file
    async with running(a, b, redis=fakeredis.FakeAsyncRedis()) as c:
        r = await c.post(
            "/v1/chat/completions", json=chat("hi there"), headers={"X-Request-ID": "r1"}
        )
    (line,) = request_lines(logged)
    usage = r.json()["usage"]
    assert line["request_id"] == "r1"
    assert (line["team"], line["provider"], line["model"]) == ("a", "b", "mock-1")
    assert (line["status"], line["attempts"], line["fallback"]) == (200, 3, True)
    assert line["prompt_tokens"] == usage["prompt_tokens"]
    assert line["cost_usd"] == pytest.approx(usage["total_tokens"] * 0.001)
    assert line["duration_ms"] >= line["upstream_ms"] >= 0
    assert line["overhead_ms"] >= 0


async def test_stream_is_logged_when_it_ends(logged):
    async with running(redis=fakeredis.FakeAsyncRedis()) as c:
        await c.post("/v1/chat/completions", json=chat("a b", stream=True))
    (line,) = request_lines(logged)
    assert line["stream"] is True and line["stream_outcome"] == "ok"
    assert line["cost_usd"] > 0 and line["ttft_ms"] >= 0
    assert line["usage_estimated"] is False


async def test_broken_stream_is_logged_with_estimated_usage(logged):
    async with running(ScriptedProvider("a", fail_after_chunks=2)) as c:
        await c.post("/v1/chat/completions", json=chat("a b c", stream=True))
    (line,) = request_lines(logged)
    assert line["stream_outcome"] == "provider_failed"
    assert line["usage_estimated"] is True


async def test_client_hanging_up_mid_stream_is_charged_and_logged(logged):
    """Drives the ASGI app directly: the server's `send` fails once the client has gone."""
    app = create_app(Settings(_env_file=None), providers=[MockProvider()])
    body = json.dumps(chat("one two three four", stream=True)).encode()
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    sent = 0

    async def receive():
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        nonlocal sent
        sent += 1
        if sent == 3:  # headers, one chunk, then the connection is gone
            raise OSError("client gone")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "method": "POST",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "scheme": "http",
        "server": ("t", 80),
        "client": ("c", 1),
        "http_version": "1.1",
        "root_path": "",
    }
    async with app.router.lifespan_context(app):
        await app(scope, receive, send)
    (line,) = request_lines(logged)
    assert line["stream_outcome"] == "client_disconnected"
    assert line["prompt_tokens"] > 0 and line["usage_estimated"] is True
    assert "error_code" not in line  # a client leaving is not a gateway error


async def test_logs_never_contain_prompts_answers_or_keys(logged):
    async with running(redis=fakeredis.FakeAsyncRedis()) as c:
        for stream in (False, True):
            await c.post("/v1/chat/completions", json=chat("my secret prompt", stream=stream))
        await c.post("/v1/chat/completions", json={"model": "x", "messages": "secret prompt"})
        await c.post(
            "/v1/chat/completions", json=chat(), headers={"Authorization": "Bearer gw-wrong"}
        )
    text = "\n".join(logged)
    assert len(request_lines(logged)) == 4
    for private in ("secret", KEY, "gw-wrong"):
        assert private not in text


async def test_refusals_are_logged_with_their_code(logged):
    async with running(redis=fakeredis.FakeAsyncRedis()) as c:
        await c.post("/v1/chat/completions", json=chat(), headers={"Authorization": "Bearer x"})
    (line,) = request_lines(logged)
    assert (line["status"], line["error_code"]) == (401, "invalid_api_key")


async def test_polled_endpoints_are_not_logged_at_info(logged):
    async with running() as c:
        for path in ("/healthz", "/readyz", "/metrics"):
            await c.get(path)
    assert request_lines(logged) == []


def test_text_format_is_key_value():
    record = logging.LogRecord("gateway", logging.INFO, "", 0, "request", None, None)
    record.fields = {"status": 200, "provider": None}
    assert TextFormatter().format(record).endswith("gateway: request status=200")


async def test_ready_when_everything_is_up():
    async with running(redis=fakeredis.FakeAsyncRedis()) as c:
        r = await c.get("/readyz")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "redis": "ok", "circuits": {"mock": "closed"}}


@pytest.mark.parametrize(
    ("fail_open", "code", "status"), [(True, 200, "degraded"), (False, 503, "not_ready")]
)
async def test_redis_down_matters_only_when_limits_fail_closed(fail_open, code, status):
    async with running(redis=dead_redis(), fail_open=fail_open) as c:
        r = await c.get("/readyz")
    assert (r.status_code, r.json()["status"]) == (code, status)


async def test_open_circuit_is_degraded_but_ready():
    async with running(
        ScriptedProvider("a", ["error"]), retries_per_provider=0, breaker_failure_threshold=1
    ) as c:
        await c.post("/v1/chat/completions", json=chat())
        r = await c.get("/readyz")
    assert r.status_code == 200
    assert r.json() == {"status": "degraded", "redis": "not_used", "circuits": {"a": "open"}}


async def test_usage_with_redis_down_is_a_clean_503():
    async with running(redis=dead_redis()) as c:
        r = await c.get("/v1/usage")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "limiter_unavailable"


@pytest.mark.parametrize("chunked", [False, True])
async def test_oversized_body_is_413(chunked):
    body = json.dumps(chat("x" * 5000)).encode()

    async def pieces():
        for i in range(0, len(body), 500):
            yield body[i : i + 500]

    async with running(max_body_bytes=1000) as c:
        r = await c.post(
            "/v1/chat/completions",
            content=pieces() if chunked else body,
            headers={"content-type": "application/json"},
        )
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "request_too_large"


async def test_unknown_route_uses_the_error_shape():
    async with running() as c:
        r = await c.get("/nope")
    assert r.status_code == 404
    assert r.json()["error"]["type"] == "invalid_request_error"


async def test_a_crash_is_a_json_500_without_details(logged):
    class Broken(RedisLimiter):
        async def admit(self, team, max_cost_usd=0):
            raise RuntimeError("internal detail")

    app = create_app(
        Settings(_env_file=None),
        providers=[MockProvider()],
        teams=teams(),
        limiter=Broken(fakeredis.FakeAsyncRedis()),
    )
    async with app.router.lifespan_context(app):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        r = await c.post(
            "/v1/chat/completions", json=chat(), headers={"Authorization": f"Bearer {KEY}"}
        )
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert "internal detail" not in r.text
    assert r.headers["x-request-id"]
    crash = next(json.loads(x) for x in logged if "unhandled" in x)
    assert crash["request_id"] == r.headers["x-request-id"]
    assert "internal detail" in crash["exception"]
