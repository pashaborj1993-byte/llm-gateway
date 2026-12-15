import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from gateway import __version__
from gateway.config import Settings, get_settings
from gateway.providers import Provider, ProviderError, build_providers
from gateway.router import NoProviderAvailable, RequestRejected, Router, RouteTrace
from gateway.schemas import ChatCompletionRequest, StreamChunk, new_completion_id

log = logging.getLogger("gateway")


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


def create_app(
    settings: Settings | None = None, providers: list[Provider] | None = None
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        chain = providers if providers is not None else build_providers(settings)
        app.state.router = Router(chain, settings)
        yield
        for p in chain:
            await p.aclose()

    app = FastAPI(title="LLM Gateway", version=__version__, lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(x) for x in first.get("loc", ()) if x != "body")
        return openai_error(
            400, f"{where}: {first.get('msg', 'invalid request')}", "invalid_request_error"
        )

    @app.get("/healthz")
    async def healthz() -> dict:
        """Liveness: the process is up. Does not call providers."""
        return {"status": "ok", "version": __version__}

    @app.get("/v1/providers")
    async def list_providers(request: Request) -> dict:
        """The provider chain in order, with each circuit breaker's state."""
        return {"providers": request.app.state.router.status()}

    def _failure(exc: NoProviderAvailable | RequestRejected) -> JSONResponse:
        attempts = [a.__dict__ for a in exc.trace.attempts]
        if isinstance(exc, RequestRejected):
            return openai_error(
                exc.error.status or 400,
                str(exc.error),
                "invalid_request_error",
                "rejected_by_provider",
                trace_headers(exc.trace),
                attempts=attempts,
            )
        all_open = all(a.outcome == "skipped_open_circuit" for a in exc.trace.attempts)
        return openai_error(
            503 if all_open else 502,
            "No provider could serve this request",
            "upstream_error",
            "all_circuits_open" if all_open else "all_providers_failed",
            trace_headers(exc.trace),
            attempts=attempts,
        )

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(body: ChatCompletionRequest, request: Request):
        router: Router = request.app.state.router

        if body.stream:
            try:
                chunks, trace = await router.stream(body)
            except (NoProviderAvailable, RequestRejected) as exc:
                return _failure(exc)
            return StreamingResponse(
                _sse_body(chunks, body.model, trace.served_by or ""),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", **trace_headers(trace)},
            )

        try:
            resp, trace = await router.complete(body)
        except (NoProviderAvailable, RequestRejected) as exc:
            return _failure(exc)
        return JSONResponse(resp.model_dump(), headers=trace_headers(trace))

    async def _sse_body(
        chunks: AsyncIterator[StreamChunk], model: str, provider: str
    ) -> AsyncIterator[str]:
        cid = new_completion_id()
        try:
            async for chunk in chunks:
                yield sse(chunk, completion_id=cid, model=model, provider=provider)
        except ProviderError as exc:
            # Headers and part of the answer are already sent, so report it inside the stream.
            log.warning("provider failed mid-stream: %s", exc)
            err = {"error": {"message": str(exc), "type": "upstream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
        yield "data: [DONE]\n\n"

    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory gateway.main:app_factory`."""
    return create_app()
