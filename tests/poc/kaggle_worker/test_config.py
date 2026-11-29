import json

import pytest

from poc.kaggle_worker.config import (ConfigError, load_config, redact_config, sandbox_settings_from_config,
                                      validate_config)


def valid_config():
    return {
        "schema_version": 1,
        "temporal": {"endpoint": "127.0.0.1:7233", "task_queue": "kite"},
        "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
        "harness2": {"checkout": ".kite/harness2", "cli": "harness2"},
        "providers": [{
            "id": "local-kaggle", "adapter": "kaggle", "enabled": False,
            "model": "qwen/coder-7b", "capabilities": ["coding", "python"],
            "quota": {"gpu_seconds": 3600, "concurrency": 1},
            "secrets": {"kaggle_token": "env:KAGGLE_TOKEN"},
        }],
    }


def test_valid_config_loads_with_provider_disabled(tmp_path):
    path = tmp_path / "kite.yaml"
    import yaml
    path.write_text(yaml.safe_dump(valid_config()), encoding="utf-8")
    config = load_config(path)
    assert config.providers[0].enabled is False
    assert config.providers[0].adapter == "kaggle"


@pytest.mark.parametrize("field,value", [
    ("id", "bad id"), ("model", "../secret"), ("capabilities", ["Bad Capability"]),
])
def test_rejects_malformed_provider_fields(field, value):
    raw = valid_config()
    raw["providers"][0][field] = value
    with pytest.raises(ConfigError):
        validate_config(raw)


def test_the_web_section_takes_only_the_confirm_codes_switch():
    raw = valid_config()
    assert validate_config(raw).web_confirm_codes is False             # off unless the owner turns it on
    raw["web"] = {"confirm_codes": True}
    assert validate_config(raw).web_confirm_codes is True
    for wrong in ({"confirm_code": True}, {"confirm_codes": "yes"}):
        raw["web"] = wrong
        with pytest.raises(ConfigError, match="web accepts only confirm_codes"):
            validate_config(raw)


def test_the_cascade_is_off_unless_listed_and_only_for_coding():
    raw = valid_config()
    assert validate_config(raw).routing.cascade == ()
    raw["routing"] = {"cascade": {"coding": ["qwen3.6", "muse-spark-1.3", "claude-opus-5.5"]},
                      "cascade_max_usd": 0.5}
    routing = validate_config(raw).routing
    assert routing.cascade == ("qwen3.6", "muse-spark-1.3", "claude-opus-5.5")
    assert (routing.cascade_max_seconds, routing.cascade_max_usd) == (1800.0, 0.5)
    raw["sandbox"] = {}
    settings = sandbox_settings_from_config(validate_config(raw))
    assert settings.cascade == routing.cascade and settings.cascade_max_usd == 0.5 and not settings.lessons_bm25
    raw["sandbox"] = {"lessons_bm25": True}                     # item 5's switch, off by default too
    assert sandbox_settings_from_config(validate_config(raw)).lessons_bm25 and not settings.review_model
    raw["sandbox"] = {"review_model": "claude-opus-5.5"}        # item 4: another model reviews, off by default
    assert sandbox_settings_from_config(validate_config(raw)).review_model == "claude-opus-5.5"
    raw["sandbox"] = {"review_model": "bad model"}
    with pytest.raises(ConfigError, match="sandbox.review_model must be a model ID"):
        validate_config(raw)
    raw["sandbox"] = {}
    for wrong, message in (({"cascade": {"analysis": ["qwen3.6"]}}, "only takes coding"),
                           ({"cascade": {"coding": "qwen3.6"}}, "must be a list of model IDs"),
                           ({"cascade_max_usd": -1}, "at least 0")):
        raw["routing"] = wrong
        with pytest.raises(ConfigError, match=message):
            validate_config(raw)


def test_rejects_unknown_adapter_and_missing_secret_reference():
    raw = valid_config()
    raw["providers"][0]["adapter"] = "mystery"
    with pytest.raises(ConfigError, match="adapter"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["secrets"]["kaggle_token"] = ""
    with pytest.raises(ConfigError, match="secret"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["secrets"] = {}
    with pytest.raises(ConfigError, match="requires a token"):
        validate_config(raw)


def test_inline_credential_values_are_rejected_and_redacted():
    raw = valid_config()
    raw["providers"][0]["secrets"]["kaggle_token"] = "super-secret-token"
    with pytest.raises(ConfigError, match="reference"):
        validate_config(raw)
    raw = valid_config()
    config = validate_config(raw)
    safe = json.dumps(redact_config(config))
    assert "KAGGLE_TOKEN" not in safe
    assert "env:KAGGLE_TOKEN" not in safe



def test_resolve_secret_reads_a_web_sealed_file(tmp_path):
    from poc.kaggle_worker.config import resolve_secret
    from poc.kaggle_worker.web.security import Sealer
    from poc.kaggle_worker.web.workers import SEALED_PREFIX, write_secret

    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    sealer = Sealer(secrets_dir / "web_key")
    key_file = secrets_dir / "api_key_relay"
    write_secret(key_file, "sk-live-123", sealer=sealer)
    assert key_file.read_text(encoding="utf-8").startswith(SEALED_PREFIX)
    assert resolve_secret(f"file:{key_file}") == "sk-live-123"
    plain = secrets_dir / "api_key_plain"
    plain.write_text("sk-plain-9\n", encoding="utf-8")
    assert resolve_secret(f"file:{plain}") == "sk-plain-9"
