import pytest

from gateway.config import Settings
from gateway.providers import build_providers


def test_providers_parsed_from_csv_env(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROVIDERS", " Mock , ollama ")
    s = Settings(_env_file=None)
    assert s.providers == ["mock", "ollama"]
    assert [p.name for p in build_providers(s)] == ["mock", "ollama"]


def test_unknown_provider_rejected():
    with pytest.raises(ValueError, match="Unknown providers"):
        build_providers(Settings(providers=["nope"], _env_file=None))


def test_empty_chain_rejected():
    with pytest.raises(ValueError):
        build_providers(Settings(providers=[], _env_file=None))
