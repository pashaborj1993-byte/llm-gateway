"""Fallback router: try providers in order, retry what is worth retrying, skip what is down.

For each request the router builds a plan: an ordered list of (provider, model).
- `model="openai/gpt-5-mini"` pins a provider: it goes first, the rest of the chain follows.
- `model="auto"` uses each provider's default model.
- Any other model name goes to the first provider as is; fallbacks use their default model.

Then, for each provider in the plan:
1. If its circuit breaker is open, skip it at once (no timeout to wait for).
2. Call it with a timeout. Retry retryable errors (timeouts, 429, 5xx) up to
   `retries_per_provider` times with jittered backoff.
3. A non-retryable error (such as 400) means the request itself is bad. Every provider would
   refuse it, so it is returned to the client without fallback. The exception is 401 and 403:
   those are about the gateway's own key, so the next provider is tried at once.

Streams fail over only until the first token arrives. After that the client already has part
of an answer, so a later failure is reported inside the stream instead.
"""

import asyncio
import logging
import random
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

from opentelemetry import trace as otel_trace

from gateway.breaker import CircuitBreaker
from gateway.config import Settings
from gateway.providers import Provider, ProviderError
from gateway.schemas import ChatCompletionRequest, ChatCompletionResponse, StreamChunk

log = logging.getLogger("gateway.router")
tracer = otel_trace.get_tracer("gateway.router")

CREDENTIAL_ERRORS = (401, 403)


@dataclass
class Attempt:
    provider: str
    model: str
    outcome: str  # "ok", "error", "timeout", "skipped_open_circuit", "rejected"
    error: str | None = None
    duration_ms: float = 0.0


@dataclass
class RouteTrace:
    attempts: list[Attempt] = field(default_factory=list)
    backoff_s: float = 0.0

    def add(self, attempt: Attempt) -> None:
        self.attempts.append(attempt)
        # One span per attempt, so failovers are visible in a trace. With no tracing
        # configured this is a no-op span and costs almost nothing.
        span = tracer.start_span(
            "llm.attempt",
            start_time=time.time_ns() - int(attempt.duration_ms * 1e6),
            attributes={
                "llm.provider": attempt.provider,
                "llm.model": attempt.model,
                "llm.outcome": attempt.outcome,
            },
        )
        if attempt.error:
            span.set_status(otel_trace.Status(otel_trace.StatusCode.ERROR, attempt.error))
        span.end()

    @property
    def upstream_s(self) -> float:
        """Time spent waiting on providers, including retry backoff."""
        return sum(a.duration_ms for a in self.attempts) / 1000 + self.backoff_s

    @property
    def served_by(self) -> str | None:
        ok = [a for a in self.attempts if a.outcome == "ok"]
        return ok[-1].provider if ok else None

    @property
    def fell_back(self) -> bool:
        """True when the answer came from a provider other than the first one tried."""
        served = self.served_by
        return served is not None and bool(self.attempts) and served != self.attempts[0].provider


class NoProviderAvailable(Exception):
    """Every provider failed or was skipped."""

    def __init__(self, trace: RouteTrace) -> None:
        super().__init__("all providers failed")
        self.trace = trace


class RequestRejected(Exception):
    """A provider said the request itself is invalid (for example HTTP 400)."""

    def __init__(self, error: ProviderError, trace: RouteTrace) -> None:
        super().__init__(str(error))
        self.error = error
        self.trace = trace


class Router:
    def __init__(self, providers: list[Provider], settings: Settings) -> None:
        if not providers:
            raise ValueError("router needs at least one provider")
        self.providers = providers
        self.s = settings
        self.breakers = {
            p.name: CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_cooldown_s)
            for p in providers
        }

    def plan(self, model: str) -> list[tuple[Provider, str]]:
        by_name = {p.name: p for p in self.providers}
        prefix, _, rest = model.partition("/")
        if rest and prefix in by_name:
            pinned = by_name[prefix]
            others = [p for p in self.providers if p is not pinned]
            return [(pinned, rest)] + [(p, p.default_model) for p in others]
        if model == "auto":
            return [(p, p.default_model) for p in self.providers]
        first, *others = self.providers
        return [(first, model)] + [(p, p.default_model) for p in others]

    def _backoff(self, attempt: int) -> float:
        base = self.s.retry_backoff_ms / 1000 * (2**attempt)
        return random.uniform(0, base)  # full jitter

    async def _route[T](
        self,
        req: ChatCompletionRequest,
        timeout_s: float,
        call: Callable[[Provider, ChatCompletionRequest], Awaitable[T]],
    ) -> tuple[T, CircuitBreaker, RouteTrace]:
        """Walk the plan until `call` succeeds. The caller tells the breaker about success."""
        trace = RouteTrace()
        deadline = time.monotonic() + self.s.total_timeout_s

        for provider, model in self.plan(req.model):
            breaker = self.breakers[provider.name]
            sub = req.model_copy(update={"model": model})
            for retry in range(self.s.retries_per_provider + 1):
                if not breaker.allow():
                    trace.add(Attempt(provider.name, model, "skipped_open_circuit"))
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    breaker.release()
                    raise NoProviderAvailable(trace)
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(min(timeout_s, remaining)):
                        result = await call(provider, sub)
                except TimeoutError:
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "timeout", "timed out", _ms(started)))
                except ProviderError as exc:
                    if exc.status in CREDENTIAL_ERRORS:
                        # Our key for this provider is bad, not the client's request. Trying
                        # again won't help, but another provider will.
                        log.error("%s refused the gateway's credentials", provider.name)
                        breaker.record_failure()
                        trace.add(Attempt(provider.name, model, "error", str(exc), _ms(started)))
                        break
                    if not exc.retryable:
                        breaker.record_success()  # the provider is healthy; the request is not
                        trace.add(Attempt(provider.name, model, "rejected", str(exc), _ms(started)))
                        raise RequestRejected(exc, trace) from exc
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "error", str(exc), _ms(started)))
                except asyncio.CancelledError:
                    breaker.release()
                    raise
                except Exception as exc:
                    # Usually a 200 with a body we can't parse, such as a proxy's HTML page.
                    log.exception("unexpected error from %s", provider.name)
                    breaker.record_failure()
                    error = f"{provider.name}: unreadable response ({type(exc).__name__})"
                    trace.add(Attempt(provider.name, model, "error", error, _ms(started)))
                else:
                    trace.add(Attempt(provider.name, model, "ok", None, _ms(started)))
                    return result, breaker, trace
                if retry < self.s.retries_per_provider:
                    pause = min(self._backoff(retry), max(0, deadline - time.monotonic()))
                    trace.backoff_s += pause
                    await asyncio.sleep(pause)

        raise NoProviderAvailable(trace)

    async def complete(
        self, req: ChatCompletionRequest
    ) -> tuple[ChatCompletionResponse, RouteTrace]:
        resp, breaker, trace = await self._route(
            req, self.s.request_timeout_s, lambda provider, sub: provider.complete(sub)
        )
        breaker.record_success()
        return resp, trace

    async def stream(
        self, req: ChatCompletionRequest
    ) -> tuple[AsyncGenerator[StreamChunk], RouteTrace]:
        """Find a provider that produces a first chunk, then hand back the rest of its stream."""
        (first, it), breaker, trace = await self._route(
            req, self.s.first_token_timeout_s, _first_chunk
        )
        # A first token answers a half-open probe. Success is recorded only at the end of the
        # stream, so a provider that keeps breaking mid-answer still opens its circuit.
        breaker.release()
        return self._rest(first, it, breaker, trace.served_by or ""), trace

    @staticmethod
    async def _rest(
        first: StreamChunk, it: AsyncIterator[StreamChunk], breaker: CircuitBreaker, provider: str
    ) -> AsyncGenerator[StreamChunk]:
        try:
            yield first
            async for chunk in it:
                yield chunk
        except ProviderError:
            breaker.record_failure()
            raise
        except Exception as exc:
            log.exception("unexpected error in a stream from %s", provider)
            breaker.record_failure()
            message = f"unreadable response ({type(exc).__name__})"
            raise ProviderError(provider, message) from exc
        else:
            breaker.record_success()
        finally:
            await _aclose(it)

    def status(self) -> list[dict]:
        return [
            {
                "name": p.name,
                "default_model": p.default_model,
                "circuit": self.breakers[p.name].state.value,
            }
            for p in self.providers
        ]


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


async def _first_chunk(
    provider: Provider, req: ChatCompletionRequest
) -> tuple[StreamChunk, AsyncIterator[StreamChunk]]:
    it = aiter(provider.stream(req))
    try:
        return await anext(it), it
    except StopAsyncIteration:
        raise ProviderError(provider.name, "empty stream") from None
    except BaseException:
        await _aclose(it)
        raise


async def _aclose(it: AsyncIterator) -> None:
    aclose = getattr(it, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # noqa: BLE001 - best effort cleanup of a failed stream
            pass
