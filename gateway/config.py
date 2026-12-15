from functools import lru_cache
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """All settings come from env vars prefixed with GATEWAY_ (or a .env file)."""

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    # Provider chain, tried in order. Comma-separated in the env var.
    providers: Annotated[list[str], NoDecode] = Field(default_factory=lambda: ["mock"])
    request_timeout_s: float = 30.0

    mock_latency_ms: float = 0.0

    ollama_base_url: str = "http://localhost:11434"
    ollama_default_model: str = "llama3.2:1b"

    @field_validator("providers", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [p.strip().lower() for p in v.split(",") if p.strip()]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
