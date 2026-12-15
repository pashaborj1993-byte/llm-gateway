"""Ollama provider, for free local models. Uses Ollama's native /api/chat endpoint."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from gateway.providers.base import Provider, ProviderError
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    StreamChunk,
    Usage,
)


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(
        self,
        base_url: str,
        default_model: str,
        timeout_s: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.default_model = default_model
        self._client = client or httpx.AsyncClient(
            base_url=base_url,
            timeout=httpx.Timeout(timeout_s, connect=2.0),
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
        )

    def _model(self, req: ChatCompletionRequest) -> str:
        # Clients may ask for "ollama/<model>" or a generic name; "auto" means "your default".
        model = req.model.removeprefix("ollama/")
        return self.default_model if model in ("", "auto") else model

    def _payload(self, req: ChatCompletionRequest, stream: bool) -> dict[str, Any]:
        options: dict[str, Any] = {}
        if req.temperature is not None:
            options["temperature"] = req.temperature
        if req.max_tokens is not None:
            options["num_predict"] = req.max_tokens
        return {
            "model": self._model(req),
            "messages": [m.model_dump() for m in req.messages],
            "stream": stream,
            "options": options,
        }

    @staticmethod
    def _usage(data: dict[str, Any]) -> Usage:
        p, c = data.get("prompt_eval_count", 0), data.get("eval_count", 0)
        return Usage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c)

    def _error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return ProviderError(
                self.name, f"HTTP {status}", status=status, retryable=status == 429 or status >= 500
            )
        return ProviderError(self.name, f"{type(exc).__name__}: {exc}")

    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse:
        try:
            resp = await self._client.post("/api/chat", json=self._payload(req, stream=False))
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise self._error(exc) from exc
        data = resp.json()
        return ChatCompletionResponse(
            model=data.get("model", self._model(req)),
            provider=self.name,
            choices=[
                Choice(
                    message=ChatMessage(role="assistant", content=data["message"]["content"]),
                    finish_reason=data.get("done_reason", "stop"),
                )
            ],
            usage=self._usage(data),
        )

    async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]:
        try:
            async with self._client.stream(
                "POST", "/api/chat", json=self._payload(req, stream=True)
            ) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    data = json.loads(line)
                    if data.get("done"):
                        yield StreamChunk(
                            finish_reason=data.get("done_reason", "stop"), usage=self._usage(data)
                        )
                        return
                    yield StreamChunk(delta=data.get("message", {}).get("content", ""))
        except httpx.HTTPError as exc:
            raise self._error(exc) from exc

    async def aclose(self) -> None:
        await self._client.aclose()
