"""Providers with no network calls, used by tests, demos and load tests.

`MockProvider` echoes the prompt. `ChaosProvider` fails on purpose (errors or hangs) so you
can watch the router fail over to the next provider.
"""

import asyncio
import random
from collections.abc import AsyncIterator

from gateway.providers.base import Provider, ProviderError, estimate_tokens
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
        self.default_model = "mock-1"
        self.latency_s = latency_ms / 1000

    def _answer(self, req: ChatCompletionRequest) -> str:
        return f"[{self.name}] You said: {req.messages[-1].content}"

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


class ChaosProvider(MockProvider):
    """A mock that fails some or all of the time.

    mode="error": raise a retryable 503. mode="hang": never answer (tests timeouts).
    fail_rate: the share of requests that fail, from 0 to 1.
    """

    def __init__(self, mode: str = "error", fail_rate: float = 1.0, latency_ms: float = 0.0):
        super().__init__(name="chaos", latency_ms=latency_ms)
        if mode not in ("error", "hang"):
            raise ValueError("chaos mode must be 'error' or 'hang'")
        self.mode = mode
        self.fail_rate = fail_rate

    async def _maybe_fail(self) -> None:
        if random.random() >= self.fail_rate:
            return
        if self.mode == "hang":
            await asyncio.sleep(3600)
        raise ProviderError(self.name, "HTTP 503 (injected)", status=503)

    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse:
        await self._maybe_fail()
        return await super().complete(req)

    async def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]:
        await self._maybe_fail()
        async for chunk in super().stream(req):
            yield chunk
