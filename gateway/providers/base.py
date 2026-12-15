from abc import ABC, abstractmethod
from collections.abc import AsyncIterator

from gateway.schemas import ChatCompletionRequest, ChatCompletionResponse, StreamChunk


class ProviderError(Exception):
    """A provider failed in a way that another provider might not.

    `retryable` tells the router (milestone 2) whether falling back makes sense:
    timeouts, 429s and 5xx are retryable, a 400 for a bad request is not.
    """

    def __init__(
        self, provider: str, message: str, *, status: int | None = None, retryable: bool = True
    ) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.status = status
        self.retryable = retryable


class Provider(ABC):
    name: str

    @abstractmethod
    async def complete(self, req: ChatCompletionRequest) -> ChatCompletionResponse: ...

    @abstractmethod
    def stream(self, req: ChatCompletionRequest) -> AsyncIterator[StreamChunk]: ...

    async def aclose(self) -> None:  # noqa: B027 - optional hook
        """Release network resources. Called once on shutdown."""


def estimate_tokens(text: str) -> int:
    """Rough token count (about 4 characters per token) for providers that don't report usage."""
    return max(1, len(text) // 4)
