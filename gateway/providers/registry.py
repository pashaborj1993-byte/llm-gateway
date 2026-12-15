from gateway.config import Settings
from gateway.providers.base import Provider
from gateway.providers.mock import MockProvider
from gateway.providers.ollama import OllamaProvider


def build_providers(settings: Settings) -> list[Provider]:
    """Build the provider chain in the order given by GATEWAY_PROVIDERS."""
    factories = {
        "mock": lambda: MockProvider(latency_ms=settings.mock_latency_ms),
        "ollama": lambda: OllamaProvider(
            base_url=settings.ollama_base_url,
            default_model=settings.ollama_default_model,
            timeout_s=settings.request_timeout_s,
        ),
    }
    unknown = [p for p in settings.providers if p not in factories]
    if unknown:
        raise ValueError(f"Unknown providers {unknown}; choose from {sorted(factories)}")
    if not settings.providers:
        raise ValueError("GATEWAY_PROVIDERS must name at least one provider")
    return [factories[name]() for name in settings.providers]
