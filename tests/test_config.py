import pytest

from gateway.config import Settings
from gateway.providers import build_providers


def test_providers_parsed_from_csv_env(monkeypatch):
    monkeypatch.setenv("GATEWAY_PROVIDERS", " Chaos , mock, ollama ")
    s = Settings(_env_file=None)
    assert s.providers == ["chaos", "mock", "ollama"]
    assert [p.name for p in build_providers(s)] == ["chaos", "mock", "ollama"]


def test_cloud_providers_need_keys():
    with pytest.raises(ValueError, match="GATEWAY_OPENAI_API_KEY"):
        build_providers(Settings(providers=["openai"], _env_file=None))
    s = Settings(
        providers=["openai", "anthropic"],
        openai_api_key="sk-x",
        anthropic_api_key="ant-x",
        _env_file=None,
    )
    assert [p.name for p in build_providers(s)] == ["openai", "anthropic"]


@pytest.mark.parametrize("chain", [["nope"], [], ["mock", "mock"]])
def test_bad_chains_rejected(chain):
    with pytest.raises(ValueError):
        build_providers(Settings(providers=chain, _env_file=None))


def test_api_key_is_not_printed():
    s = Settings(openai_api_key="sk-secret", _env_file=None)
    assert "sk-secret" not in repr(s)
