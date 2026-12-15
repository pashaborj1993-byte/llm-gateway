"""OpenAI provider (also works with any OpenAI-compatible API via GATEWAY_OPENAI_BASE_URL)."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from gateway.providers.base import Provider, http_error, make_client
from gateway.providers.sse import iter_sse
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    StreamChunk,
    Usage,
)


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(
        self,
        api_key: str,
        default_model: str,
        base_url: str = "https://api.openai.com/v1",
        timeout_s: float = 30.0,
        connect_timeout_s: float = 0.5,
    ) -> None:
        self.default_model = default_model
        self._client = make_client(
            base_url.rstrip("/") + "/",
            timeout_s,
            connect_timeout_s,
            headers={"Authorization": f"Bearer {api_key}"},
        )

    def _payload(self, req: ChatCompletionRequest, stream: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": req.model,
            "messages": [m.model_dump() for m in req.messages],
            "stream": stream,
        }
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if req.max_tokens is not None:
            body["max_completion_tokens"] = req.max_tokens
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse:
        try:
            resp = await self._client.post("chat/completions", json=self._payload(req, False))
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise http_error(self.name, exc) from exc
        data = resp.json()
        choice = data["choices"][0]
        return ChatCompletionResponse(
            model=data.get("model", req.model),
            provider=self.name,
            choices=[
                Choice(
                    message=ChatMessage(
                        role="assistant", content=choice["message"].get("content") or ""
                    ),
                    finish_reason=choice.get("finish_reason"),
                )
            ],
            usage=Usage(**data.get("usage", {})) if data.get("usage") else Usage(),
        )

    async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]:
        finish: str | None = None
        try:
            async with self._client.stream(
                "POST", "chat/completions", json=self._payload(req, True)
            ) as resp:
                resp.raise_for_status()
                async for _, raw in iter_sse(resp):
                    if raw == "[DONE]":
                        break
                    data = json.loads(raw)
                    for choice in data.get("choices", []):
                        if text := choice.get("delta", {}).get("content"):
                            yield StreamChunk(delta=text)
                        finish = choice.get("finish_reason") or finish
                    if usage := data.get("usage"):
                        # With include_usage, usage arrives in its own final chunk.
                        yield StreamChunk(finish_reason=finish or "stop", usage=Usage(**usage))
                        return
        except httpx.HTTPError as exc:
            raise http_error(self.name, exc) from exc
        yield StreamChunk(finish_reason=finish or "stop")

    async def aclose(self) -> None:
        await self._client.aclose()
