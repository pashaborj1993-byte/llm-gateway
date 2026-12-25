"""Teams, API keys and model prices, loaded from a YAML file at startup.

This is static configuration, the same on every gateway instance, so it can live in memory.
Anything that changes per request (rate-limit buckets, spend) lives in Redis.

API keys are stored only as SHA-256 hashes. Create one with:

    python -m gateway.keys new
"""

import hashlib
from collections.abc import Iterable
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator

KEY_PREFIX = "gw-"


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Limits(BaseModel):
    requests_per_minute: int = Field(default=600, gt=0)
    burst: int | None = Field(default=None, gt=0)  # bucket size; defaults to 1/6 of a minute
    tokens_per_minute: int = Field(default=200_000, gt=0)
    monthly_budget_usd: float = Field(default=100.0, ge=0)

    @property
    def request_burst(self) -> int:
        return self.burst or max(1, self.requests_per_minute // 6)


class Team(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")
    key_hashes: list[str] = Field(min_length=1)
    limits: Limits = Field(default_factory=Limits)

    @field_validator("key_hashes")
    @classmethod
    def _hex(cls, v: list[str]) -> list[str]:
        for h in v:
            if len(h) != 64 or any(c not in "0123456789abcdef" for c in h):
                raise ValueError("key_hashes must be lowercase SHA-256 hex digests")
        return v


class Price(BaseModel):
    """US dollars per million tokens."""

    input: float = Field(ge=0)
    output: float = Field(ge=0)


class TeamsConfig(BaseModel):
    teams: list[Team] = Field(default_factory=list)
    # Model name -> price. Looked up by exact name, then by the longest matching prefix
    # (so "gpt-5-mini" matches a "gpt-5-mini-2026-08-07" response).
    pricing: dict[str, Price] = Field(default_factory=dict)
    default_price: Price = Field(default_factory=lambda: Price(input=0, output=0))

    def model_post_init(self, _: object) -> None:
        self._by_hash: dict[str, Team] = {}
        for team in self.teams:
            for h in team.key_hashes:
                if h in self._by_hash:
                    raise ValueError(f"API key hash used by two teams: {h[:12]}...")
                self._by_hash[h] = team
        ids = [t.id for t in self.teams]
        if len(ids) != len(set(ids)):
            raise ValueError("team ids must be unique")
        self._prefixes = sorted(self.pricing, key=len, reverse=True)

    def authenticate(self, key: str) -> Team | None:
        if not key.startswith(KEY_PREFIX):
            return None
        return self._by_hash.get(hash_key(key))

    def price(self, model: str) -> Price:
        if model in self.pricing:
            return self.pricing[model]
        for prefix in self._prefixes:
            if model.startswith(prefix):
                return self.pricing[prefix]
        return self.default_price

    def cost_usd(self, model: str, prompt_tokens: int, completion_tokens: int) -> float:
        p = self.price(model)
        return (prompt_tokens * p.input + completion_tokens * p.output) / 1_000_000

    def max_cost_usd(self, models: Iterable[str], prompt_tokens: int, output_tokens: int) -> float:
        """The most a request could cost, whichever of `models` ends up answering it."""
        return max(self.cost_usd(m, prompt_tokens, output_tokens) for m in models)


def load_teams(path: str | Path) -> TeamsConfig:
    data = yaml.safe_load(Path(path).read_text()) or {}
    return TeamsConfig.model_validate(data)
