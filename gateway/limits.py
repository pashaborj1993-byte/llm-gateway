"""Rate limits and budgets, shared by all gateway instances through Redis.

Each team has three limits:
- requests per minute: a token bucket (refills continuously, allows short bursts)
- LLM tokens per minute: a token bucket that is charged after the answer, when the real
  token count is known. It may go negative ("debt"), which blocks the team until it refills.
- a monthly budget in US dollars, kept as integer micro-dollars

Checking all three is ONE Redis round trip: a Lua script that Redis runs atomically, so two
gateway instances can never both take the last request in a bucket. The script uses
Redis's own clock, so instance clocks don't need to agree.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Protocol

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from gateway.teams import Team

log = logging.getLogger("gateway.limits")

MICRO = 1_000_000
RECORD_WINDOW_S = 0.01  # usage reported within this window is written in one call
SPEND_TTL_S = 40 * 24 * 3600  # a month key outlives its month, then cleans itself up

# KEYS: request bucket, token bucket, spend counter
# ARGV: req capacity, req refill per second, tok capacity, tok refill per second, budget (micro $)
ADMIT_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local function refill(key, cap, rate)
  local b = redis.call('HMGET', key, 'v', 'ts')
  local v = tonumber(b[1]) or cap
  local ts = tonumber(b[2]) or now
  v = math.min(cap, v + math.max(0, now - ts) / 1000 * rate)
  return v
end

local req_cap, req_rate = tonumber(ARGV[1]), tonumber(ARGV[2])
local tok_cap, tok_rate = tonumber(ARGV[3]), tonumber(ARGV[4])
local budget = tonumber(ARGV[5])

local req = refill(KEYS[1], req_cap, req_rate)
local tok = refill(KEYS[2], tok_cap, tok_rate)
local spent = tonumber(redis.call('GET', KEYS[3]) or '0')

local reason, retry_ms = '', 0
if req < 1 then
  reason, retry_ms = 'requests', math.ceil((1 - req) / req_rate * 1000)
elseif tok <= 0 then
  reason, retry_ms = 'tokens', math.ceil((1 - tok) / tok_rate * 1000)
elseif spent >= budget then
  reason = 'budget'
else
  req = req - 1
end

local ttl = 120000
redis.call('HSET', KEYS[1], 'v', req, 'ts', now)
redis.call('PEXPIRE', KEYS[1], ttl)
redis.call('HSET', KEYS[2], 'v', tok, 'ts', now)
redis.call('PEXPIRE', KEYS[2], ttl)

return {reason, retry_ms, math.floor(req), math.floor(tok), spent}
"""

# KEYS: token bucket, spend counter
# ARGV: tok capacity, tok refill per second, tokens used, cost (micro $), spend ttl (s)
RECORD_LUA = """
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local cap, rate = tonumber(ARGV[1]), tonumber(ARGV[2])

local b = redis.call('HMGET', KEYS[1], 'v', 'ts')
local v = tonumber(b[1]) or cap
local ts = tonumber(b[2]) or now
v = math.min(cap, v + math.max(0, now - ts) / 1000 * rate)
v = math.max(-cap, v - tonumber(ARGV[3]))
redis.call('HSET', KEYS[1], 'v', v, 'ts', now)
redis.call('PEXPIRE', KEYS[1], 120000)

local spent = redis.call('INCRBY', KEYS[2], ARGV[4])
redis.call('EXPIRE', KEYS[2], ARGV[5])
return spent
"""


@dataclass
class Decision:
    allowed: bool
    reason: str = ""  # "", "requests", "tokens" or "budget"
    retry_after_s: float = 0.0
    requests_limit: int = 0
    requests_remaining: int = 0
    tokens_remaining: int = 0
    spent_usd: float = 0.0
    degraded: bool = False  # Redis was unreachable and the limiter failed open


class Limiter(Protocol):
    async def admit(self, team: Team) -> Decision: ...
    async def record(self, team: Team, tokens: int, cost_usd: float) -> None: ...
    async def spent_usd(self, team: Team) -> float: ...
    async def ping(self) -> bool: ...
    async def aclose(self) -> None: ...


def make_redis(url: str, timeout_s: float = 0.05, max_connections: int = 200) -> Redis:
    """A Redis client whose pool waits for a free connection instead of failing.

    The default pool raises "Too many connections" once it is exhausted. Under load that
    would make the limiter fail open exactly when limits matter most, so we block (briefly)
    instead and let the timeout decide.
    """
    pool = BlockingConnectionPool.from_url(
        url,
        max_connections=max_connections,
        timeout=timeout_s,
        socket_timeout=timeout_s,
        socket_connect_timeout=timeout_s,
    )
    return Redis(connection_pool=pool)


def month_key(team_id: str, now: float | None = None) -> str:
    return f"gw:spend:{team_id}:{time.strftime('%Y-%m', time.gmtime(now))}"


class RedisLimiter:
    def __init__(self, redis: Redis, fail_open: bool = True) -> None:
        self.redis = redis
        self.fail_open = fail_open
        self._admit = redis.register_script(ADMIT_LUA)
        self._record = redis.register_script(RECORD_LUA)
        self._unwritten: dict[str, tuple[int, float]] = {}  # team id -> tokens, dollars

    @staticmethod
    def _keys(team: Team) -> tuple[str, str, str]:
        # The {team} hash tag keeps a team's keys on one Redis Cluster slot,
        # which multi-key scripts require.
        tag = f"{{{team.id}}}"
        return f"gw:rl:{tag}:req", f"gw:rl:{tag}:tok", month_key(tag)

    async def admit(self, team: Team) -> Decision:
        lim = team.limits
        try:
            reason, retry_ms, req_left, tok_left, spent = await self._admit(
                keys=list(self._keys(team)),
                args=[
                    lim.request_burst,
                    lim.requests_per_minute / 60,
                    lim.tokens_per_minute,
                    lim.tokens_per_minute / 60,
                    int(lim.monthly_budget_usd * MICRO),
                ],
            )
        except (RedisError, OSError) as exc:
            log.warning(
                "rate limiter unavailable (%s); failing %s",
                exc,
                "open" if self.fail_open else "closed",
            )
            return Decision(
                allowed=self.fail_open,
                reason="" if self.fail_open else "unavailable",
                retry_after_s=1.0,
                degraded=True,
            )
        reason = reason.decode() if isinstance(reason, bytes) else reason
        return Decision(
            allowed=not reason,
            reason=reason,
            retry_after_s=int(retry_ms) / 1000,
            requests_limit=lim.requests_per_minute,
            requests_remaining=max(0, int(req_left)),
            tokens_remaining=max(0, int(tok_left)),
            spent_usd=int(spent) / MICRO,
        )

    async def record(self, team: Team, tokens: int, cost_usd: float) -> None:
        """Charge a team. Under load, charges that arrive together share one Redis call.

        The first charge waits a moment and then writes the total; the others only add to it.
        """
        if team.id in self._unwritten:
            t, c = self._unwritten[team.id]
            self._unwritten[team.id] = (t + tokens, c + cost_usd)
            return
        self._unwritten[team.id] = (tokens, cost_usd)
        try:
            await asyncio.sleep(RECORD_WINDOW_S)
        finally:
            tokens, cost_usd = self._unwritten.pop(team.id)
        lim = team.limits
        req_key, tok_key, spend_key = self._keys(team)
        try:
            await self._record(
                keys=[tok_key, spend_key],
                args=[
                    lim.tokens_per_minute,
                    lim.tokens_per_minute / 60,
                    tokens,
                    round(cost_usd * MICRO),
                    SPEND_TTL_S,
                ],
            )
        except (RedisError, OSError) as exc:
            log.warning(
                "could not record $%.6f and %d tokens for %s: %s", cost_usd, tokens, team.id, exc
            )

    async def spent_usd(self, team: Team) -> float:
        raw = await self.redis.get(self._keys(team)[2])
        return int(raw or 0) / MICRO

    async def ping(self) -> bool:
        try:
            return bool(await self.redis.ping())
        except (RedisError, OSError):
            return False

    async def aclose(self) -> None:
        await self.redis.aclose()
