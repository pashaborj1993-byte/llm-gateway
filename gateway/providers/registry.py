from collections.abc import Callable

from gateway.config import Settings
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.base import Provider
from gateway.providers.mock import ChaosProvider, MockProvider
from gateway.providers.ollama import OllamaProvider
from gateway.providers.openai import OpenAIProvider


def _require(key, name: str) -> str:
    if key is None or not key.get_secret_value():
        raise ValueError(f"Provider '{name}' needs GATEWAY_{name.upper()}_API_KEY")
    return key.get_secret_value()


def build_providers(s: Settings) -> list[Provider]:
    """Build the provider chain in the order given by GATEWAY_PROVIDERS."""
    timeouts = {"timeout_s": s.request_timeout_s, "connect_timeout_s": s.connect_timeout_s}
    factories: dict[str, Callable[[], Provider]] = {
        "mock": lambda: MockProvider(latency_ms=s.mock_latency_ms),
        "chaos": lambda: ChaosProvider(
            mode=s.chaos_mode, fail_rate=s.chaos_fail_rate, latency_ms=s.mock_latency_ms
        ),
        "ollama": lambda: OllamaProvider(s.ollama_base_url, s.ollama_default_model, **timeouts),
        "openai": lambda: OpenAIProvider(
            _require(s.openai_api_key, "openai"),
            s.openai_default_model,
            s.openai_base_url,
            **timeouts,
        ),
        "anthropic": lambda: AnthropicProvider(
            _require(s.anthropic_api_key, "anthropic"),
            s.anthropic_default_model,
            s.anthropic_base_url,
            **timeouts,
        ),
    }
    if not s.providers:
        raise ValueError("GATEWAY_PROVIDERS must name at least one provider")
    unknown = [p for p in s.providers if p not in factories]
    if unknown:
        raise ValueError(f"Unknown providers {unknown}; choose from {sorted(factories)}")
    if len(set(s.providers)) != len(s.providers):
        raise ValueError("GATEWAY_PROVIDERS lists a provider twice")
    return [factories[name]() for name in s.providers]
