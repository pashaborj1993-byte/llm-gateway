"""Limiter tests. They run against a real Redis when REDIS_URL is set (as in CI),
otherwise against fakeredis, which runs the same Lua scripts in-process."""

import asyncio
import os
import uuid

import fakeredis
import pytest
from redis.asyncio import Redis

from gateway.limits import RedisLimiter, make_redis
from gateway.teams import Limits, Team, hash_key

REDIS_URL = os.environ.get("REDIS_URL")


@pytest.fixture
async def redis():
    if REDIS_URL:
        r = make_redis(REDIS_URL, timeout_s=2)
    else:
        r = fakeredis.FakeAsyncRedis()
    yield r
    await r.aclose()


def team(**limits) -> Team:
    # A unique id per test, so tests sharing a real Redis don't see each other's buckets.
    return Team(
        id=f"t-{uuid.uuid4().hex[:8]}",
        key_hashes=[hash_key(uuid.uuid4().hex)],
        limits=Limits(**limits),
    )


async def test_request_bucket_allows_burst_then_blocks(redis):
    lim = RedisLimiter(redis)
    t = team(requests_per_minute=60, burst=3)
    results = [await lim.admit(t) for _ in range(4)]
    assert [d.allowed for d in results] == [True, True, True, False]
    assert results[2].requests_remaining == 0
    blocked = results[3]
    assert blocked.reason == "requests"
    assert 0 < blocked.retry_after_s <= 1.0  # 1 request per second refill


async def test_bucket_refills_over_time(redis):
    lim = RedisLimiter(redis)
    t = team(requests_per_minute=600, burst=1)  # 10 per second
    assert (await lim.admit(t)).allowed
    assert not (await lim.admit(t)).allowed
    await asyncio.sleep(0.15)
    assert (await lim.admit(t)).allowed


async def test_token_debt_blocks_until_refilled(redis):
    lim = RedisLimiter(redis)
    t = team(tokens_per_minute=600)  # 10 tokens per second
    assert (await lim.admit(t)).allowed
    await lim.record(t, tokens=700, cost_usd=0)  # more than the whole bucket
    d = await lim.admit(t)
    assert not d.allowed and d.reason == "tokens"
    assert d.retry_after_s > 1


async def test_budget_blocks_once_spent(redis):
    lim = RedisLimiter(redis)
    t = team(monthly_budget_usd=0.01)
    assert (await lim.admit(t)).allowed
    await lim.record(t, tokens=10, cost_usd=0.004)
    await lim.record(t, tokens=10, cost_usd=0.006)
    assert await lim.spent_usd(t) == pytest.approx(0.01)
    d = await lim.admit(t)
    assert not d.allowed and d.reason == "budget"


async def test_concurrent_admits_never_exceed_bucket(redis):
    """Many gateway instances hitting one bucket at once: exactly `burst` get through."""
    limiters = [RedisLimiter(redis) for _ in range(4)]  # stands in for 4 instances
    t = team(requests_per_minute=1, burst=50)
    decisions = await asyncio.gather(*(limiters[i % 4].admit(t) for i in range(500)))
    assert not any(d.degraded for d in decisions)  # the pool waited instead of failing open
    assert sum(d.allowed for d in decisions) == 50


async def test_charges_that_arrive_together_share_one_write(redis):
    lim = RedisLimiter(redis)
    a, b = team(tokens_per_minute=1000), team()
    calls = 0
    write = lim._record

    async def counted(**kw):
        nonlocal calls
        calls += 1
        return await write(**kw)

    lim._record = counted
    await asyncio.gather(
        *(lim.record(a, tokens=3, cost_usd=0.001) for _ in range(100)),
        lim.record(b, tokens=1, cost_usd=0.5),
    )
    assert calls == 2  # one per team
    assert await lim.spent_usd(a) == pytest.approx(0.1)
    assert await lim.spent_usd(b) == pytest.approx(0.5)
    assert (await lim.admit(a)).tokens_remaining == pytest.approx(700, abs=5)

    await lim.record(a, tokens=3, cost_usd=0.001)  # a later charge is written on its own
    assert await lim.spent_usd(a) == pytest.approx(0.101)


async def test_redis_down_fails_open_by_default():
    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.05)
    try:
        d = await RedisLimiter(dead).admit(team())
        assert d.allowed and d.degraded
        d = await RedisLimiter(dead, fail_open=False).admit(team())
        assert not d.allowed and d.reason == "unavailable"
        await RedisLimiter(dead).record(team(), 10, 0.1)  # must not raise
    finally:
        await dead.aclose()


async def test_requests_in_flight_cannot_overspend_the_budget(redis):
    """The case a check-then-charge budget gets wrong: everybody asks before anybody pays."""
    limiters = [RedisLimiter(redis) for _ in range(4)]
    t = team(requests_per_minute=60_000, burst=10_000, monthly_budget_usd=1)
    decisions = await asyncio.gather(*(limiters[i % 4].admit(t, 0.05) for i in range(500)))
    admitted = [d for d in decisions if d.allowed]
    assert len(admitted) == 20
    await asyncio.gather(*(limiters[0].record(t, 10, 0.05, d.hold) for d in admitted))
    assert await limiters[0].spent_usd(t) == pytest.approx(1.0)


async def test_what_a_request_did_not_use_goes_back_to_the_budget(redis):
    lim = RedisLimiter(redis)
    t = team(monthly_budget_usd=1)
    first = await lim.admit(t, 0.9)
    busy = await lim.admit(t, 0.9)
    assert not busy.allowed and busy.reason == "budget"
    assert busy.retry_after_s > 0  # it may fit once the first one has ended
    await lim.record(t, 10, 0.05, first.hold)
    second = await lim.admit(t, 0.9)
    assert second.allowed
    await lim.record(t, 0, 0, second.hold)  # failed: nothing to pay
    too_big = await lim.admit(t, 0.96)
    assert not too_big.allowed and too_big.retry_after_s == 0  # waiting won't help
    assert await lim.spent_usd(t) == pytest.approx(0.05)


async def test_hold_of_a_dead_gateway_expires(redis, monkeypatch):
    monkeypatch.setattr("gateway.limits.HOLD_TTL_S", 0.1)
    lim = RedisLimiter(redis)
    t = team(monthly_budget_usd=1)
    lost = await lim.admit(t, 1)
    assert not (await lim.admit(t, 1)).allowed
    await asyncio.sleep(0.15)
    again = await lim.admit(t, 1)
    assert again.allowed
    await lim.record(t, 0, 0, lost.hold)  # late, already expired: must not be counted twice
    assert not (await lim.admit(t, 1)).allowed


async def test_cancelled_caller_does_not_lose_the_charges_of_others(redis):
    lim = RedisLimiter(redis)
    t = team()
    first = asyncio.create_task(lim.record(t, 1, 0.25))
    second = asyncio.create_task(lim.record(t, 1, 0.5))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.gather(first, second, return_exceptions=True)
    await asyncio.sleep(0.05)  # the batch is written about 10 ms after its first charge
    assert await lim.spent_usd(t) == pytest.approx(0.75)
