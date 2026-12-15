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
   refuse it, so it is returned to the client without fallback.

Streams fail over only until the first token arrives. After that the client already has part
of an answer, so a later failure is reported inside the stream instead.
"""

import asyncio
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from opentelemetry import trace as otel_trace

from gateway.breaker import CircuitBreaker
from gateway.config import Settings
from gateway.providers import Provider, ProviderError
from gateway.schemas import ChatCompletionRequest, ChatCompletionResponse, StreamChunk

tracer = otel_trace.get_tracer("gateway.router")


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

    async def complete(
        self, req: ChatCompletionRequest
    ) -> tuple[ChatCompletionResponse, RouteTrace]:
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
                    raise NoProviderAvailable(trace)
                started = time.perf_counter()
                try:
                    async with asyncio.timeout(min(self.s.request_timeout_s, remaining)):
                        resp = await provider.complete(sub)
                except TimeoutError:
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "timeout", "timed out", _ms(started)))
                except ProviderError as exc:
                    if not exc.retryable:
                        breaker.record_success()  # the provider is healthy; the request is not
                        trace.add(Attempt(provider.name, model, "rejected", str(exc), _ms(started)))
                        raise RequestRejected(exc, trace) from exc
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "error", str(exc), _ms(started)))
                else:
                    breaker.record_success()
                    trace.add(Attempt(provider.name, model, "ok", None, _ms(started)))
                    return resp, trace
                if retry < self.s.retries_per_provider:
                    pause = min(self._backoff(retry), max(0, deadline - time.monotonic()))
                    trace.backoff_s += pause
                    await asyncio.sleep(pause)

        raise NoProviderAvailable(trace)

    async def stream(
        self, req: ChatCompletionRequest
    ) -> tuple[AsyncIterator[StreamChunk], RouteTrace]:
        """Find a provider that produces a first chunk, then hand back the rest of its stream."""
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
                    raise NoProviderAvailable(trace)
                started = time.perf_counter()
                it = aiter(provider.stream(sub))
                try:
                    async with asyncio.timeout(min(self.s.first_token_timeout_s, remaining)):
                        first = await anext(it)
                except TimeoutError:
                    await _aclose(it)
                    breaker.record_failure()
                    trace.add(
                        Attempt(provider.name, model, "timeout", "no first token", _ms(started))
                    )
                except ProviderError as exc:
                    await _aclose(it)
                    if not exc.retryable:
                        breaker.record_success()
                        trace.add(Attempt(provider.name, model, "rejected", str(exc), _ms(started)))
                        raise RequestRejected(exc, trace) from exc
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "error", str(exc), _ms(started)))
                except StopAsyncIteration:
                    breaker.record_failure()
                    trace.add(Attempt(provider.name, model, "error", "empty stream", _ms(started)))
                else:
                    trace.add(Attempt(provider.name, model, "ok", None, _ms(started)))
                    return self._rest(first, it, breaker), trace
                if retry < self.s.retries_per_provider:
                    pause = min(self._backoff(retry), max(0, deadline - time.monotonic()))
                    trace.backoff_s += pause
                    await asyncio.sleep(pause)

        raise NoProviderAvailable(trace)

    @staticmethod
    async def _rest(
        first: StreamChunk, it: AsyncIterator[StreamChunk], breaker: CircuitBreaker
    ) -> AsyncIterator[StreamChunk]:
        yield first
        try:
            async for chunk in it:
                yield chunk
        except ProviderError:
            breaker.record_failure()
            raise
        breaker.record_success()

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


async def _aclose(it: AsyncIterator) -> None:
    aclose = getattr(it, "aclose", None)
    if aclose is not None:
        try:
            await aclose()
        except Exception:  # noqa: BLE001 - best effort cleanup of a failed stream
            pass
