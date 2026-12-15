"""Scriptable providers for router and API tests."""

import asyncio
from collections.abc import AsyncIterator

from gateway.providers import ProviderError
from gateway.providers.mock import MockProvider


class ScriptedProvider(MockProvider):
    """Plays a script of outcomes, one per call: "ok", "error", "bad_request" or "hang".
    After the script runs out it keeps answering "ok"."""

    def __init__(self, name: str, script: list[str] | None = None, fail_after_chunks: int = 0):
        super().__init__(name=name)
        self.default_model = f"{name}-default"
        self.script = list(script or [])
        self.calls: list[str] = []  # model per call
        self.fail_after_chunks = fail_after_chunks

    async def _next(self, model: str) -> None:
        self.calls.append(model)
        step = self.script.pop(0) if self.script else "ok"
        if step == "error":
            raise ProviderError(self.name, "HTTP 503", status=503)
        if step == "bad_request":
            raise ProviderError(self.name, "HTTP 400", status=400, retryable=False)
        if step == "hang":
            await asyncio.sleep(3600)

    async def complete(self, req):
        await self._next(req.model)
        return await super().complete(req)

    async def stream(self, req) -> AsyncIterator:
        await self._next(req.model)
        n = 0
        async for chunk in super().stream(req):
            if self.fail_after_chunks and n >= self.fail_after_chunks:
                raise ProviderError(self.name, "connection reset mid-stream")
            n += 1
            yield chunk
