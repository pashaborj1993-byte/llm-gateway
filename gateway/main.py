import asyncio
import gc
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from gateway import __version__
from gateway.config import Settings, get_settings
from gateway.limits import Decision, Limiter, RedisLimiter, make_redis
from gateway.metrics import CIRCUIT_VALUE, Metrics
from gateway.providers import Provider, ProviderError, build_providers
from gateway.providers.base import estimate_tokens
from gateway.router import NoProviderAvailable, RequestRejected, Router, RouteTrace
from gateway.schemas import ChatCompletionRequest, StreamChunk, Usage, new_completion_id
from gateway.teams import Team, TeamsConfig, load_teams
from gateway.tracing import setup_tracing

log = logging.getLogger("gateway")


class GatewayError(Exception):
    def __init__(
        self,
        status: int,
        message: str,
        err_type: str,
        code: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status, self.message, self.err_type, self.code = status, message, err_type, code
        self.headers = headers


def openai_error(
    status: int,
    message: str,
    err_type: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
    **extra,
) -> JSONResponse:
    """Errors use the OpenAI error shape so existing SDKs can parse them."""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "code": code, **extra}},
        headers=headers,
    )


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
    return f"data: {json.dumps(body, separators=(',', ':'))}\n\n"


LIMIT_ERRORS = {
    "requests": ("Rate limit reached for requests", "rate_limit_exceeded"),
    "tokens": ("Rate limit reached for tokens", "tokens_rate_limit_exceeded"),
    "budget": ("Monthly budget used up for this team", "budget_exceeded"),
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
    setup_tracing(app)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", ()) if x != "body")
        return openai_error(
            400, f"{where}: {first.get('msg', 'invalid request')}", "invalid_request_error"
        )

    @app.exception_handler(GatewayError)
    async def _gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        return openai_error(exc.status, exc.message, exc.err_type, exc.code, exc.headers)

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
        return team

    TeamDep = Annotated[Team | None, Depends(current_team)]

    def spawn(request: Request, coro) -> None:
        """Run work after the response is sent, without losing track of it on shutdown."""
        task = asyncio.create_task(coro)
        request.app.state.background.add(task)
        task.add_done_callback(request.app.state.background.discard)

    async def record_usage(request: Request, team: Team | None, model: str, usage: Usage) -> None:
        if team is None:
            return
        cfg: TeamsConfig = request.app.state.teams
        cost = cfg.cost_usd(model, usage.prompt_tokens, usage.completion_tokens)
        metrics.cost.labels(team.id).inc(cost)
        await request.app.state.limiter.record(team, usage.total_tokens, cost)

    def count_tokens(team: Team | None, provider: str, usage: Usage) -> None:
        team_id = team.id if team else "anonymous"
        metrics.tokens.labels(team_id, provider, "prompt").inc(usage.prompt_tokens)
        metrics.tokens.labels(team_id, provider, "completion").inc(usage.completion_tokens)

    def observe(
        team: Team | None, trace: RouteTrace, status: int, stream: bool, started: float
    ) -> None:
        elapsed = time.perf_counter() - started
        team_id = team.id if team else "anonymous"
        provider = trace.served_by or "none"
        s = str(stream).lower()
        metrics.requests.labels(team_id, provider, str(status), s).inc()
        metrics.latency.labels(provider, s).observe(elapsed)
        metrics.overhead.labels(s).observe(max(0.0, elapsed - trace.upstream_s))
        if stream and trace.served_by:
            metrics.ttft.labels(provider).observe(elapsed)
        for a in trace.attempts:
            metrics.attempts.labels(a.provider, a.outcome).inc()
        if trace.served_by and trace.fell_back:
            metrics.fallbacks.labels(provider).inc()

    @app.get("/healthz")
    async def healthz() -> dict:
        """Liveness: the process is up. Does not call providers or Redis."""
        return {"status": "ok", "version": __version__}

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
        spent = await request.app.state.limiter.spent_usd(team)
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

        decision: Decision | None = None
        if team is not None:
            decision = await request.app.state.limiter.admit(team)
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

        if body.stream:
            try:
                chunks, trace = await router.stream(body)
            except (NoProviderAvailable, RequestRejected) as exc:
                err = _failure(exc, lim_h)
                observe(team, exc.trace, err.status_code, True, started)
                return err
            observe(team, trace, 200, True, started)
            served_model = next(a.model for a in trace.attempts if a.outcome == "ok")
            return StreamingResponse(
                _sse_body(request, team, chunks, body, served_model, trace.served_by or ""),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", **trace_headers(trace), **lim_h},
            )

        try:
            resp, trace = await router.complete(body)
        except (NoProviderAvailable, RequestRejected) as exc:
            err = _failure(exc, lim_h)
            observe(team, exc.trace, err.status_code, False, started)
            return err
        observe(team, trace, 200, False, started)
        count_tokens(team, resp.provider, resp.usage)
        spawn(request, record_usage(request, team, resp.model, resp.usage))
        # Serialise with pydantic-core (Rust) directly instead of dict -> json.dumps.
        return Response(
            resp.model_dump_json(),
            media_type="application/json",
            headers={**trace_headers(trace), **lim_h},
        )

    async def _sse_body(
        request: Request,
        team: Team | None,
        chunks: AsyncIterator[StreamChunk],
        body: ChatCompletionRequest,
        served_model: str,
        provider: str,
    ) -> AsyncIterator[str]:
        cid = new_completion_id()
        usage: Usage | None = None
        text_len = 0
        try:
            async for chunk in chunks:
                usage = chunk.usage or usage
                text_len += len(chunk.delta)
                yield sse(chunk, completion_id=cid, model=body.model, provider=provider)
        except ProviderError as exc:
            # Headers and part of the answer are already sent, so report it inside the stream.
            log.warning("provider failed mid-stream: %s", exc)
            err = {"error": {"message": str(exc), "type": "upstream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
        finally:
            if usage is None:  # the stream broke before usage arrived: charge an estimate
                prompt = sum(estimate_tokens(m.content) for m in body.messages)
                completion = max(1, text_len // 4)
                usage = Usage(
                    prompt_tokens=prompt,
                    completion_tokens=completion,
                    total_tokens=prompt + completion,
                )
            count_tokens(team, provider, usage)
            spawn(request, record_usage(request, team, served_model, usage))
        yield "data: [DONE]\n\n"

    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory gateway.main:app_factory`."""
    return create_app()
