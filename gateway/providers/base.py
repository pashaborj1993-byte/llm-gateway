from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

import httpx

from gateway.schemas import ChatCompletionRequest, ChatCompletionResponse, StreamChunk


class ProviderError(Exception):
    """A provider failed.

    `retryable` tells the router whether trying again (or trying another provider) makes
    sense: timeouts, connection errors, 429s and 5xx are retryable. A 400 means the request
    itself is wrong, so every provider would reject it and the router returns it as is.
    """

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.retryable = retryable


class Provider(ABC):
    name: str
    default_model: str

    @abstractmethod
    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse: ...

    @abstractmethod
    def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]: ...

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release network resources. Called once on shutdown."""


def http_error(provider: str, exc: Exception) -> ProviderError:
    """Turn an httpx exception into a ProviderError with the right retry hint."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return ProviderError(
            provider,
            f"HTTP {status}",
            status=status,
            retryable=status in (408, 409, 429) or status >= 500,
        )
    return ProviderError(provider, f"{type(exc).__name__}: {exc}".rstrip(": "))


def make_client(
    base_url: str, timeout_s: float, connect_timeout_s: float, headers: dict[str, str] | None = None
) -> httpx.AsyncClient:
    """Shared HTTP client settings: pooled keep-alive connections and a short connect timeout,
    so a dead provider is detected fast and the router can fail over."""
    return httpx.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=httpx.Timeout(timeout_s, connect=connect_timeout_s),
        limits=httpx.Limits(max_connections=500, max_keepalive_connections=100),
    )


def estimate_tokens(text: str) -> int:
    """Rough token count (about 4 characters per token) for providers that don't report usage."""
    return max(1, len(text) // 4)
