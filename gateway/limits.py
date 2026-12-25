"""Rate limits and budgets, shared by all gateway instances through Redis.

Each team has three limits:
- requests per minute: a token bucket (refills continuously, allows short bursts)
- LLM tokens per minute: a token bucket that is charged after the answer, when the real
  token count is known. It may go negative ("debt"), which blocks the team until it refills.
- a monthly budget in US dollars, kept as integer micro-dollars. A request's highest likely
  cost is held when it is admitted and swapped for the real cost when it ends, so requests
  running at the same time can't all spend the same last dollar.

Checking all three is ONE Redis round trip: a Lua script that Redis runs atomically, so two
gateway instances can never both take the last request in a bucket. The script uses
Redis's own clock, so instance clocks don't need to agree.
"""

import asyncio
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Protocol

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from gateway.teams import Team

log = logging.getLogger("gateway.limits")

MICRO = 1_000_000
RECORD_WINDOW_S = 0.01  # usage reported within this window is written in one call
SPEND_TTL_S = 40 * 24 * 3600  # a month key outlives its month, then cleans itself up

# A gateway that dies can't give its holds back, so each one expires. Much longer than
# GATEWAY_TOTAL_TIMEOUT_S; only a stream that runs even longer loses its hold early.
HOLD_TTL_S = 600

# KEYS: request bucket, token bucket, spend counter, holds (sorted set by expiry), sum of holds
# ARGV: req capacity, req refill per second, tok capacity, tok refill per second,
#       budget, amount to hold (both micro $), hold id, hold ttl (ms)
# A hold is stored as "<id>:<amount>".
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
local budget, hold = tonumber(ARGV[5]), tonumber(ARGV[6])

local req = refill(KEYS[1], req_cap, req_rate)
local tok = refill(KEYS[2], tok_cap, tok_rate)
local spent = tonumber(redis.call('GET', KEYS[3]) or '0')
local held = tonumber(redis.call('GET', KEYS[5]) or '0')
if held > 0 then
  for _, h in ipairs(redis.call('ZRANGEBYSCORE', KEYS[4], '-inf', now, 'LIMIT', 0, 100)) do
    redis.call('ZREM', KEYS[4], h)
    held = redis.call('DECRBY', KEYS[5], string.match(h, ':(%d+)$'))
  end
end

local reason, retry_ms = '', 0
if req < 1 then
  reason, retry_ms = 'requests', math.ceil((1 - req) / req_rate * 1000)
elseif tok <= 0 then
  reason, retry_ms = 'tokens', math.ceil((1 - tok) / tok_rate * 1000)
elseif spent >= budget or spent + hold > budget then
  reason = 'budget'
elseif spent + held + hold > budget then
  reason, retry_ms = 'budget', 1000  -- may fit once the requests in flight have ended
else
  req = req - 1
  if hold > 0 then
    redis.call('ZADD', KEYS[4], now + ARGV[8], ARGV[7] .. ':' .. ARGV[6])
    redis.call('INCRBY', KEYS[5], ARGV[6])
    redis.call('PEXPIRE', KEYS[4], ARGV[8] * 2)
    redis.call('PEXPIRE', KEYS[5], ARGV[8] * 2)
  end
end

local ttl = 120000
redis.call('HSET', KEYS[1], 'v', req, 'ts', now)
redis.call('PEXPIRE', KEYS[1], ttl)
redis.call('HSET', KEYS[2], 'v', tok, 'ts', now)
redis.call('PEXPIRE', KEYS[2], ttl)

return {reason, retry_ms, math.floor(req), math.floor(tok), spent}
"""

# KEYS: token bucket, spend counter, holds, sum of holds
# ARGV: tok capacity, tok refill per second, tokens used, cost (micro $), spend ttl (s),
#       then the holds to give back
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
for i = 6, #ARGV do
  if redis.call('ZREM', KEYS[3], ARGV[i]) == 1 then  -- not if it had already expired
    redis.call('DECRBY', KEYS[4], string.match(ARGV[i], ':(%d+)$'))
  end
end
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
    hold: str = ""  # money held for this request; pass it to `record` when it ends


class Limiter(Protocol):
    async def admit(self, team: Team, max_cost_usd: float = 0) -> Decision: ...
    async def record(self, team: Team, tokens: int, cost_usd: float, hold: str = "") -> None: ...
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


@dataclass
class _Batch:
    """One team's charges that are waiting to be written together."""

    tokens: int = 0
    cost_usd: float = 0.0
    holds: list[str] = field(default_factory=list)


class RedisLimiter:
    def __init__(self, redis: Redis, fail_open: bool = True) -> None:
        self.redis = redis
        self.fail_open = fail_open
        self._admit = redis.register_script(ADMIT_LUA)
        self._record = redis.register_script(RECORD_LUA)
        self._unwritten: dict[str, _Batch] = {}  # by team id
        self._writes: set[asyncio.Task[None]] = set()

    @staticmethod
    def _keys(team: Team) -> tuple[str, str, str, str, str]:
        # The {team} hash tag keeps a team's keys on one Redis Cluster slot,
        # which multi-key scripts require.
        tag = f"{{{team.id}}}"
        return (
            f"gw:rl:{tag}:req",
            f"gw:rl:{tag}:tok",
            month_key(tag),
            f"gw:hold:{tag}:items",
            f"gw:hold:{tag}:sum",
        )

    async def admit(self, team: Team, max_cost_usd: float = 0) -> Decision:
        """Check all limits and hold `max_cost_usd` of the budget until `record` is called."""
        lim = team.limits
        amount = math.ceil(max_cost_usd * MICRO)
        hold_id = uuid.uuid4().hex if amount else ""
        try:
            reason, retry_ms, req_left, tok_left, spent = await self._admit(
                keys=list(self._keys(team)),
                args=[
                    lim.request_burst,
                    lim.requests_per_minute / 60,
                    lim.tokens_per_minute,
                    lim.tokens_per_minute / 60,
                    int(lim.monthly_budget_usd * MICRO),
                    amount,
                    hold_id,
                    HOLD_TTL_S * 1000,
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
            hold=f"{hold_id}:{amount}" if amount and not reason else "",
        )

    async def record(self, team: Team, tokens: int, cost_usd: float, hold: str = "") -> None:
        """Charge a team and give its hold back, in one step. Under load, charges that arrive
        together share one Redis call: the first one waits for it, the others only add to it.

        The write is a task of its own: if the first caller is cancelled, the batch is
        still written.
        """
        batch = self._unwritten.get(team.id)
        first = batch is None
        if batch is None:
            batch = self._unwritten[team.id] = _Batch()
        batch.tokens += tokens
        batch.cost_usd += cost_usd
        if hold:
            batch.holds.append(hold)
        if first:
            write = asyncio.create_task(self._write_soon(team))
            self._writes.add(write)
            write.add_done_callback(self._writes.discard)
            await asyncio.shield(write)

    async def _write_soon(self, team: Team) -> None:
        await asyncio.sleep(RECORD_WINDOW_S)
        batch = self._unwritten.pop(team.id)
        lim = team.limits
        _, tok_key, spend_key, holds_key, held_key = self._keys(team)
        try:
            await self._record(
                keys=[tok_key, spend_key, holds_key, held_key],
                args=[
                    lim.tokens_per_minute,
                    lim.tokens_per_minute / 60,
                    batch.tokens,
                    round(batch.cost_usd * MICRO),
                    SPEND_TTL_S,
                    *batch.holds,
                ],
            )
        except (RedisError, OSError) as exc:
            log.warning(
                "could not record $%.6f and %d tokens for %s: %s",
                batch.cost_usd,
                batch.tokens,
                team.id,
                exc,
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
        await asyncio.gather(*self._writes, return_exceptions=True)
        await self.redis.aclose()
