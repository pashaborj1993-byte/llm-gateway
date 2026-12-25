import asyncio
import gc
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from starlette.exceptions import HTTPException
from starlette.types import Receive, Scope, Send

from gateway import __version__
from gateway.config import Settings, get_settings
from gateway.errors import GatewayError, openai_error
from gateway.limits import Decision, Limiter, RedisLimiter, make_redis
from gateway.logs import setup_logging, to_json
from gateway.metrics import CIRCUIT_VALUE, Metrics
from gateway.middleware import RequestMiddleware
from gateway.providers import Provider, ProviderError, build_providers
from gateway.providers.base import estimate_tokens
from gateway.router import NoProviderAvailable, RequestRejected, Router, RouteTrace
from gateway.schemas import (
    ChatCompletionRequest,
    ChatMessage,
    StreamChunk,
    Usage,
    new_completion_id,
)
from gateway.teams import Team, TeamsConfig, load_teams
from gateway.tracing import setup_tracing

log = logging.getLogger("gateway")


def trace_headers(trace: RouteTrace) -> dict[str, str]:
    h = {
        "X-Gateway-Attempts": str(len(trace.attempts)),
        "X-Gateway-Fallback": str(trace.fell_back).lower(),
    }
    if trace.served_by:
        h["X-Gateway-Provider"] = trace.served_by
    return h


def limit_headers(d: Decision | None) -> dict[str, str]:
    if d is None or d.degraded:
        return {}
    return {
        "X-RateLimit-Limit-Requests": str(d.requests_limit),
        "X-RateLimit-Remaining-Requests": str(d.requests_remaining),
        "X-RateLimit-Remaining-Tokens": str(d.tokens_remaining),
    }


def sse(chunk: StreamChunk, *, completion_id: str, model: str, provider: str) -> str:
    body: dict = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "model": model,
        "provider": provider,
        "choices": [
            {
                "index": 0,
                "delta": {"content": chunk.delta} if chunk.delta else {},
                "finish_reason": chunk.finish_reason,
            }
        ],
    }
    if chunk.usage is not None:
        body["usage"] = chunk.usage.model_dump()
    return f"data: {to_json(body)}\n\n"


class ClosingStreamingResponse(StreamingResponse):
    """Closes its generator as soon as the response ends, even if the client hung up.

    Otherwise an abandoned stream is only cleaned up when Python garbage-collects it, so the
    provider call would stay open and its tokens would be charged late.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.body_iterator.aclose()


def max_prompt_tokens(messages: list[ChatMessage]) -> int:
    """A deliberately high guess, to hold budget with. English is about 4 bytes per token and
    most other languages 2 to 3, plus a few tokens of framing per message."""
    return sum(
        8 + (len(m.content) if m.content.isascii() else len(m.content.encode())) // 2
        for m in messages
    )


LIMIT_ERRORS = {
    "requests": ("Rate limit reached for requests", "rate_limit_exceeded"),
    "tokens": ("Rate limit reached for tokens", "tokens_rate_limit_exceeded"),
    "budget": (
        "Not enough of this team's monthly budget is left for this request",
        "budget_exceeded",
    ),
    "unavailable": ("Rate limiter unavailable", "limiter_unavailable"),
}


def create_app(
    settings: Settings | None = None,
    providers: list[Provider] | None = None,
    teams: TeamsConfig | None = None,
    limiter: Limiter | None = None,
    metrics: Metrics | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    metrics = metrics or Metrics()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        chain = providers if providers is not None else build_providers(settings)
        app.state.router = Router(chain, settings)
        app.state.teams = teams
        if app.state.teams is None and settings.teams_file:
            app.state.teams = load_teams(settings.teams_file)
        app.state.limiter = limiter
        if app.state.teams is not None and app.state.limiter is None:
            redis = make_redis(settings.redis_url, settings.redis_timeout_ms / 1000)
            app.state.limiter = RedisLimiter(redis, fail_open=settings.rate_limit_fail_open)
        if app.state.teams is None:
            log.warning("No GATEWAY_TEAMS_FILE: API keys, rate limits and budgets are OFF")
        app.state.background = set()
        # Long-lived objects created at startup never need collecting: move them out of the
        # GC's view and collect less often, which cuts GC pauses from the latency tail.
        gc.collect()
        gc.freeze()
        gc.set_threshold(*settings.gc_thresholds)
        yield
        if app.state.background:
            await asyncio.gather(*app.state.background, return_exceptions=True)
        if app.state.limiter is not None:
            await app.state.limiter.aclose()
        for p in chain:
            await p.aclose()

    app = FastAPI(title="LLM Gateway", version=__version__, lifespan=lifespan)
    app.state.metrics = metrics
    app.add_middleware(RequestMiddleware, max_body_bytes=settings.max_body_bytes)
    setup_tracing(app)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", ()) if x != "body")
        return openai_error(
            400, f"{where}: {first.get('msg', 'invalid request')}", "invalid_request_error"
        )

    @app.exception_handler(GatewayError)
    async def _gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        request.state.log_fields["error_code"] = exc.code
        return openai_error(exc.status, exc.message, exc.err_type, exc.code, exc.headers)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        """404, 405 and 413 raised by the framework or the middleware."""
        code = "request_too_large" if exc.status_code == 413 else None
        return openai_error(
            exc.status_code, str(exc.detail), "invalid_request_error", code, exc.headers
        )

    async def current_team(request: Request) -> Team | None:
        cfg: TeamsConfig | None = request.app.state.teams
        if cfg is None:
            return None
        auth = request.headers.get("authorization", "")
        scheme, _, key = auth.partition(" ")
        team = cfg.authenticate(key.strip()) if scheme.lower() == "bearer" else None
        if team is None:
            raise GatewayError(
                401,
                "Missing or invalid API key",
                "invalid_request_error",
                "invalid_api_key",
                {"WWW-Authenticate": "Bearer"},
            )
        request.state.log_fields["team"] = team.id
        return team

    TeamDep = Annotated[Team | None, Depends(current_team)]

    def spawn(request: Request, coro) -> None:
        """Run work after the response is sent, without losing track of it on shutdown."""
        task = asyncio.create_task(coro)
        request.app.state.background.add(task)
        task.add_done_callback(request.app.state.background.discard)

    def settle(
        request: Request,
        team: Team | None,
        provider: str,
        model: str,
        usage: Usage,
        hold: str,
    ) -> None:
        """Count a finished answer's tokens and cost, and charge the team in the background."""
        team_id = team.id if team else "anonymous"
        metrics.tokens.labels(team_id, provider, "prompt").inc(usage.prompt_tokens)
        metrics.tokens.labels(team_id, provider, "completion").inc(usage.completion_tokens)
        fields = request.state.log_fields
        fields["model"] = model
        fields["prompt_tokens"] = usage.prompt_tokens
        fields["completion_tokens"] = usage.completion_tokens
        if team is None:
            return  # no teams file means no price table either, so the cost is unknown
        cfg: TeamsConfig = request.app.state.teams
        cost = cfg.cost_usd(model, usage.prompt_tokens, usage.completion_tokens)
        metrics.cost.labels(team.id).inc(cost)
        fields["cost_usd"] = round(cost, 8)
        spawn(request, request.app.state.limiter.record(team, usage.total_tokens, cost, hold))

    def give_back(request: Request, team: Team | None, hold: str) -> None:
        """The request got no answer: free the money held for it."""
        if team is not None and hold:
            spawn(request, request.app.state.limiter.record(team, 0, 0, hold))

    def observe(
        request: Request,
        team: Team | None,
        trace: RouteTrace,
        status: int,
        stream: bool,
        started: float,
    ) -> None:
        elapsed = time.perf_counter() - started
        team_id = team.id if team else "anonymous"
        provider = trace.served_by or "none"
        s = str(stream).lower()
        metrics.requests.labels(team_id, provider, str(status), s).inc()
        metrics.latency.labels(provider, s).observe(elapsed)
        overhead = max(0.0, elapsed - trace.upstream_s)
        metrics.overhead.labels(s).observe(overhead)
        if stream and trace.served_by:
            metrics.ttft.labels(provider).observe(elapsed)
        for a in trace.attempts:
            metrics.attempts.labels(a.provider, a.outcome).inc()
        if trace.served_by and trace.fell_back:
            metrics.fallbacks.labels(provider).inc()
        fields = request.state.log_fields
        fields["provider"] = trace.served_by
        fields["attempts"] = len(trace.attempts)
        fields["fallback"] = trace.fell_back
        fields["upstream_ms"] = round(trace.upstream_s * 1000, 2)
        fields["overhead_ms"] = round(overhead * 1000, 2)
        if stream and trace.served_by:
            fields["ttft_ms"] = round(elapsed * 1000, 2)

    @app.get("/healthz")
    async def healthz() -> dict:
        """Liveness: the process is up. Does not call providers or Redis."""
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", response_model=None)
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: can this instance do its job? Point load balancers here.

        Redis being down only makes the instance unready when limits fail closed; failing
        open, it still serves. Open circuits are reported but never fail the check: a provider
        outage hits every instance at once, and taking them all out of rotation would replace
        a clear error with none.
        """
        state = request.app.state
        redis = "not_used"
        if state.limiter is not None:
            redis = "ok" if await state.limiter.ping() else "down"
        ready = redis != "down" or settings.rate_limit_fail_open
        circuits = {p["name"]: p["circuit"] for p in state.router.status()}
        degraded = redis == "down" or "open" in circuits.values()
        status = "not_ready" if not ready else "degraded" if degraded else "ready"
        return JSONResponse(
            {"status": status, "redis": redis, "circuits": circuits}, 200 if ready else 503
        )

    @app.get("/metrics", include_in_schema=False)
    async def prometheus_metrics(request: Request) -> Response:
        for p in request.app.state.router.status():
            metrics.circuit.labels(p["name"]).set(CIRCUIT_VALUE[p["circuit"]])
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/v1/providers")
    async def list_providers(request: Request) -> dict:
        """The provider chain in order, with each circuit breaker's state."""
        return {"providers": request.app.state.router.status()}

    @app.get("/v1/usage")
    async def usage(request: Request, team: TeamDep) -> dict:
        """The calling team's limits and spend this month."""
        if team is None:
            return {"team": None, "auth": "disabled"}
        try:
            spent = await request.app.state.limiter.spent_usd(team)
        except (RedisError, OSError) as exc:
            raise GatewayError(
                503, "Usage is unavailable right now", "server_error", "limiter_unavailable"
            ) from exc
        budget = team.limits.monthly_budget_usd
        return {
            "team": team.id,
            "limits": team.limits.model_dump(),
            "spent_usd_this_month": round(spent, 6),
            "remaining_usd_this_month": round(max(0.0, budget - spent), 6),
        }

    def _failure(exc: NoProviderAvailable | RequestRejected, extra: dict) -> JSONResponse:
        attempts = [a.__dict__ for a in exc.trace.attempts]
        headers = {**trace_headers(exc.trace), **extra}
        if isinstance(exc, RequestRejected):
            return openai_error(
                exc.error.status or 400,
                str(exc.error),
                "invalid_request_error",
                "rejected_by_provider",
                headers,
                attempts=attempts,
            )
        all_open = all(a.outcome == "skipped_open_circuit" for a in exc.trace.attempts)
        return openai_error(
            503 if all_open else 502,
            "No provider could serve this request",
            "upstream_error",
            "all_circuits_open" if all_open else "all_providers_failed",
            headers,
            attempts=attempts,
        )

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(body: ChatCompletionRequest, request: Request, team: TeamDep):
        router: Router = request.app.state.router
        started = time.perf_counter()
        request.state.log_fields.update(requested_model=body.model, stream=body.stream)

        decision: Decision | None = None
        if team is not None:
            cfg: TeamsConfig = request.app.state.teams
            worst_case = cfg.max_cost_usd(
                (model for _, model in router.plan(body.model)),
                max_prompt_tokens(body.messages),
                body.max_tokens or settings.budget_default_output_tokens,
            )
            decision = await request.app.state.limiter.admit(team, worst_case)
            if decision.degraded:
                metrics.limiter_degraded.inc()
            if not decision.allowed:
                metrics.limited.labels(team.id, decision.reason).inc()
                message, code = LIMIT_ERRORS[decision.reason]
                headers = limit_headers(decision)
                if decision.retry_after_s:
                    headers["Retry-After"] = str(max(1, round(decision.retry_after_s)))
                status = 503 if decision.reason == "unavailable" else 429
                raise GatewayError(status, message, "rate_limit_error", code, headers)
        lim_h = limit_headers(decision)
        hold = decision.hold if decision else ""

        if body.stream:
            try:
                chunks, trace = await router.stream(body)
            except (NoProviderAvailable, RequestRejected) as exc:
                give_back(request, team, hold)
                err = _failure(exc, lim_h)
                observe(request, team, exc.trace, err.status_code, True, started)
                return err
            except BaseException:
                give_back(request, team, hold)
                raise
            observe(request, team, trace, 200, True, started)
            served_model = next(a.model for a in trace.attempts if a.outcome == "ok")
            return ClosingStreamingResponse(
                _sse_body(request, team, chunks, body, served_model, trace.served_by or "", hold),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", **trace_headers(trace), **lim_h},
            )

        try:
            resp, trace = await router.complete(body)
        except (NoProviderAvailable, RequestRejected) as exc:
            give_back(request, team, hold)
            err = _failure(exc, lim_h)
            observe(request, team, exc.trace, err.status_code, False, started)
            return err
        except BaseException:
            give_back(request, team, hold)
            raise
        observe(request, team, trace, 200, False, started)
        settle(request, team, resp.provider, resp.model, resp.usage, hold)
        # Serialise with pydantic-core (Rust) directly instead of dict -> json.dumps.
        return Response(
            resp.model_dump_json(),
            media_type="application/json",
            headers={**trace_headers(trace), **lim_h},
        )

    async def _sse_body(
        request: Request,
        team: Team | None,
        chunks: AsyncGenerator[StreamChunk],
        body: ChatCompletionRequest,
        served_model: str,
        provider: str,
        hold: str,
    ) -> AsyncIterator[str]:
        cid = new_completion_id()
        usage: Usage | None = None
        text_len = 0
        fields = request.state.log_fields
        fields["stream_outcome"] = "client_disconnected"  # until we know better
        try:
            async for chunk in chunks:
                usage = chunk.usage or usage
                text_len += len(chunk.delta)
                yield sse(chunk, completion_id=cid, model=body.model, provider=provider)
            fields["stream_outcome"] = "ok"
        except ProviderError as exc:
            # Headers and part of the answer are already sent, so report it inside the stream.
            log.warning("provider failed mid-stream: %s", exc)
            fields["stream_outcome"] = "provider_failed"
            err = {"error": {"message": str(exc), "type": "upstream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
        finally:
            await chunks.aclose()  # hang up on the provider if the client has gone
            fields["usage_estimated"] = usage is None
            if usage is None:  # the stream broke before usage arrived: charge an estimate
                prompt = sum(estimate_tokens(m.content) for m in body.messages)
                completion = max(1, text_len // 4)
                usage = Usage(
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=prompt + completion,
                )
            settle(request, team, provider, served_model, usage, hold)
        yield "data: [DONE]\n\n"

    # Routes are matched in order. Nearly all traffic is chat, so try that one first.
    app.router.routes.insert(0, app.router.routes.pop())
    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory gateway.main:app_factory`."""
    settings = get_settings()
    setup_logging(settings.log_level, settings.log_format)
    return create_app(settings)
