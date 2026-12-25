from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """All settings come from env vars prefixed with GATEWAY_ (or a .env file)."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    # Provider chain, tried in order. Comma-separated in the env var.
    providers: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["mock"])

    # Routing and failover
    request_timeout_s: float = 30.0  # one non-streaming attempt
    first_token_timeout_s: float = 5.0  # streaming: time allowed until the first token
    total_timeout_s: float = 60.0  # whole request, all attempts included
    connect_timeout_s: float = 0.5  # TCP/TLS connect; low so dead hosts fail over fast
    retries_per_provider: int = Field(default=1, ge=0)
    retry_backoff_ms: float = 50.0
    breaker_failure_threshold: int = Field(default=5, ge=1)
    breaker_cooldown_s: float = 30.0

    # Teams, API keys, rate limits and budgets. Without a teams file, auth is off (dev mode).
    teams_file: str | None = None
    redis_url: str = "redis://localhost:6379/0"
    redis_timeout_ms: float = 50.0
    rate_limit_fail_open: bool = True  # if Redis is down, let requests through
    # Answer length assumed when holding budget for a request that sets no max_tokens.
    budget_default_output_tokens: int = Field(default=4096, gt=0)

    max_body_bytes: int = Field(default=10 * 1024 * 1024, gt=0)  # bigger requests get a 413

    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"

    # Python GC thresholds (gen0, gen1, gen2). Higher gen0 means fewer, cheaper pauses.
    gc_thresholds: tuple[int, int, int] = (50_000, 20, 20)

    # Mock and chaos providers (no API keys needed)
    mock_latency_ms: float = 0.0
    chaos_mode: str = "error"  # "error" or "hang"
    chaos_fail_rate: float = Field(default=1.0, ge=0, le=1)

    ollama_base_url: str = "http://localhost:11434"
    ollama_default_model: str = "llama3.2:1b"

    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    openai_default_model: str = "gpt-5-mini"

    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = "https://api.anthropic.com/v1"
    anthropic_default_model: str = "claude-haiku-5-5"

    @field_validator("providers", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [p.strip().lower() for p in v.split(",") if p.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
