"""A deterministic provider with no network calls. Used by tests and load tests."""

import asyncio
from collections.abc import AsyncIterator

from gateway.providers.base import Provider, estimate_tokens
from gateway.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    Choice,
    StreamChunk,
    Usage,
)


class MockProvider(Provider):
    def __init__(self, name: str = "mock", latency_ms: float = 0.0) -> None:
        self.name = name
        self.latency_s = latency_ms / 1000

    def _answer(self, req: ChatCompletionRequest) -> str:
        return f"[mock] You said: {req.messages[-1].content}"

    def _usage(self, req: ChatCompletionRequest, answer: str) -> Usage:
        prompt = sum(estimate_tokens(m.content) for m in req.messages)
        completion = estimate_tokens(answer)
        return Usage(
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
        )

    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse:
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        answer = self._answer(req)
        return ChatCompletionResponse(
            model=req.model,
            provider=self.name,
            choices=[Choice(message=ChatMessage(role="assistant", content=answer))],
            usage=self._usage(req, answer),
        )

    async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]:
        answer = self._answer(req)
        words = answer.split(" ")
        for i, word in enumerate(words):
            if self.latency_s:
                await asyncio.sleep(self.latency_s / len(words))
            yield StreamChunk(delta=word if i == 0 else f" {word}")
        yield StreamChunk(finish_reason="stop", usage=self._usage(req, answer))
