import pytest

from gateway.keys import main as keys_main
from gateway.keys import new_key
from gateway.teams import TeamsConfig, hash_key, load_teams


def config(**kw) -> TeamsConfig:
    return TeamsConfig.model_validate(
        {
            "teams": [
                {"id": "search", "key_hashes": [hash_key("gw-search")]},
                {"id": "support", "key_hashes": [hash_key("gw-support")]},
            ],
            "pricing": {
                "gpt-5-mini": {"input": 0.25, "output": 2.0},
                "gpt-5": {"input": 1.25, "output": 10.0},
            },
            **kw,
        }
    )


def test_authenticate():
    cfg = config()
    assert cfg.authenticate("gw-search").id == "search"
    assert cfg.authenticate("gw-wrong") is None
    assert cfg.authenticate("sk-not-ours") is None


def test_price_lookup_exact_then_longest_prefix():
    cfg = config()
    assert cfg.price("gpt-5").input == 1.25
    assert cfg.price("gpt-5-mini-2026-08-07").input == 0.25  # not matched by "gpt-5"
    assert cfg.price("unknown").input == 0


def test_cost():
    assert config().cost_usd("gpt-5-mini", 1_000_000, 500_000) == pytest.approx(0.25 + 1.0)


def test_duplicate_key_rejected():
    with pytest.raises(ValueError, match="two teams"):
        TeamsConfig.model_validate(
            {
                "teams": [
                    {"id": "a", "key_hashes": [hash_key("gw-x")]},
                    {"id": "b", "key_hashes": [hash_key("gw-x")]},
                ]
            }
        )


def test_plaintext_key_in_config_rejected():
    with pytest.raises(ValueError, match="SHA-256"):
        TeamsConfig.model_validate({"teams": [{"id": "a", "key_hashes": ["gw-plaintext"]}]})


def test_default_burst_is_ten_seconds_of_traffic():
    cfg = config()
    assert cfg.teams[0].limits.request_burst == 100  # 600 rpm / 6


def test_example_file_loads():
    cfg = load_teams("teams.example.yaml")
    assert cfg.authenticate("gw-demo-key-change-me").id == "demo"


def test_key_cli(capsys):
    assert keys_main(["new"]) == 0
    out = capsys.readouterr().out
    key = out.split("key:")[1].split()[0]
    assert key.startswith("gw-") and hash_key(key) in out
    assert new_key() != new_key()
