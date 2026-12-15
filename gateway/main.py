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
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    StreamChunk,
    new_completion_id,
)

log = logging.getLogger("gateway")


def openai_error(status: int, message: str, err_type: str, code: str | None = None) -> JSONResponse:
    """Errors use the OpenAI error shape so existing SDKs can parse them."""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "code": code}},
    )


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
        app.state.providers = providers if providers is not None else build_providers(settings)
        yield
        for p in app.state.providers:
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
        return {"providers": [p.name for p in request.app.state.providers]}

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(
        body: ChatCompletionRequest, request: Request
    ) -> ChatCompletionResponse | StreamingResponse | JSONResponse:
        # Milestone 1: the first provider in the chain serves the request.
        # Milestone 2 replaces this with the fallback router.
        provider: Provider = request.app.state.providers[0]

        if body.stream:
            return StreamingResponse(
                _stream(provider, body),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Gateway-Provider": provider.name},
            )

        try:
            resp = await provider.complete(body)
        except ProviderError as exc:
            log.warning("provider failed: %s", exc)
            return openai_error(502, str(exc), "upstream_error", "provider_failed")
        return resp

    async def _stream(provider: Provider, body: ChatCompletionRequest) -> AsyncIterator[str]:
        cid = new_completion_id()
        try:
            async for chunk in provider.stream(body):
                yield sse(chunk, completion_id=cid, model=body.model, provider=provider.name)
        except ProviderError as exc:
            # Headers are already sent, so report the failure inside the stream.
            log.warning("provider failed mid-stream: %s", exc)
            err = {"error": {"message": str(exc), "type": "upstream_error"}}
            yield f"data: {json.dumps(err)}\n\n"
        yield "data: [DONE]\n\n"

    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn --factory gateway.main:app_factory`."""
    return create_app()
