"""Anthropic provider. Translates between the OpenAI chat format and the Messages API."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from gateway.providers.base import Provider, ProviderError, http_error, make_client
from gateway.providers.sse import iter_sse
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    StreamChunk,
    Usage,
)

API_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 1024

# Anthropic stop reasons mapped to OpenAI finish reasons.
FINISH = {"end_turn": "stop", "stop_sequence": "stop", "max_tokens": "length"}


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        default_model: str,
        base_url: str = "https://api.anthropic.com/v1",
        timeout_s: float = 30.0,
        connect_timeout_s: float = 0.5,
    ) -> None:
        self.default_model = default_model
        self._client = make_client(
            base_url.rstrip("/") + "/",
            timeout_s,
            connect_timeout_s,
            headers={"x-api-key": api_key, "anthropic-version": API_VERSION},
        )

    def _payload(self, req: ChatCompletionRequest, stream: bool) -> dict[str, Any]:
        # Anthropic takes system prompts as a top-level field, not as messages.
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        messages = [
            {"role": "assistant" if m.role == "assistant" else "user", "content": m.content}
            for m in req.messages
            if m.role != "system"
        ]
        body: dict[str, Any] = {
            "model": req.model,
            "messages": messages,
            "max_tokens": req.max_tokens or DEFAULT_MAX_TOKENS,
            "stream": stream,
        }
        if system:
            body["system"] = system
        if req.temperature is not None:
            body["temperature"] = min(req.temperature, 1.0)  # Anthropic's range is 0 to 1
        return body

    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse:
        try:
            resp = await self._client.post("messages", json=self._payload(req, False))
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise http_error(self.name, exc) from exc
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b["type"] == "text")
        u = data.get("usage", {})
        p, c = u.get("input_tokens", 0), u.get("output_tokens", 0)
        return ChatCompletionResponse(
            model=data.get("model", req.model),
            provider=self.name,
            choices=[
                Choice(
                    message=ChatMessage(role="assistant", content=text),
                    finish_reason=FINISH.get(data.get("stop_reason"), "stop"),
                )
            ],
            usage=Usage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c),
        )

    async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]:
        prompt = completion = 0
        finish = "stop"
        try:
            async with self._client.stream("POST", "messages", json=self._payload(req, True)) as r:
                r.raise_for_status()
                async for event, raw in iter_sse(r):
                    data = json.loads(raw)
                    if event == "message_start":
                        prompt = data["message"].get("usage", {}).get("input_tokens", 0)
                    elif event == "content_block_delta":
                        if text := data.get("delta", {}).get("text"):
                            yield StreamChunk(delta=text)
                    elif event == "message_delta":
                        completion = data.get("usage", {}).get("output_tokens", completion)
                        finish = FINISH.get(data.get("delta", {}).get("stop_reason"), finish)
                    elif event == "error":
                        raise ProviderError(self.name, data.get("error", {}).get("message", ""))
                    elif event == "message_stop":
                        break
        except httpx.HTTPError as exc:
            raise http_error(self.name, exc) from exc
        yield StreamChunk(
            finish_reason=finish,
            usage=Usage(
                prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
            ),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
