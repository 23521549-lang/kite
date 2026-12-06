"""Lane U10 — gate coverage: the money/security lines no U1-U9 file executes.

Created by lane U10 (30/11/2026) under Thuan's loop-fix order of the same day
("khong dat cho nao thi loop sua cho do"): the U1-U9-only measurement left
``poc.kaggle_worker.config`` at 73% and ``poc.kaggle_worker.relay`` at 21%
(union of every existing test file: config 86%, relay 86%), below the lane
gate of >= 90% for money/security modules. The uncovered lines are almost
all error/edge branches, so this file tests exactly those branches and
nothing else. No product code is touched; no existing test file is modified.

Measured with pytest-cov 7.0.0 / coverage 7.11.3 from a private venv
(``/tmp/u10-cov-venv``), PYTHONPATH pointing at the kite venv site-packages.
"""

from __future__ import annotations

import asyncio
import json
import sys

import aiohttp
import pytest

from poc.kaggle_worker.config import (
    ConfigError,
    ProviderAdapter,
    _validate_launch,
    _validate_pod,
    _validate_relay,
    _validate_warm,
    load_config,
    redact_config,
    refresh_configured_providers,
    register_provider_adapter,
    resolve_secret,
    sandbox_settings_from_config,
    unregister_provider_adapter,
    validate_config,
)
from poc.kaggle_worker.relay import (
    RelayCancelled,
    RelayError,
    RelayWorker,
    SpendLedger,
    ThinkingMemory,
    _anthropic_stream,
    _post,
    _responses_stream,
    _stream,
    anthropic_body,
    http_error,
    openai_body,
    openai_call,
    responses_body,
    responses_call,
)
from tests.poc.kaggle_worker.test_config import valid_config
from tests.poc.kaggle_worker.test_relay import openai_answer
from tests.poc.kaggle_worker.test_relay import spec as relay_spec

DAY = 1795400000.0  # 2026-11-23 UTC, same as test_relay.py


def _spec(**kwargs):
    """A RelaySpec with a dummy base URL (test_relay.spec needs one)."""
    return relay_spec("https://example.com/v1", **kwargs)


# --------------------------------------------------------------------- fakes


class _FakeContent:
    """``response.content``: an async iterator over raw SSE lines."""

    def __init__(self, lines):
        self._lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._lines:
            raise StopAsyncIteration
        return self._lines.pop(0)


class _FakeResponse:
    def __init__(self, status=200, lines=(), text=""):
        self.status = status
        self.content = _FakeContent(lines)
        self._text = text
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text


class _FakeSession:
    """An aiohttp session stub: ``post()`` returns the canned response or raises."""

    def __init__(self, response=None, exc=None):
        self._response = response
        self._exc = exc

    def post(self, *args, **kwargs):
        if self._exc is not None:
            raise self._exc
        return self._response


def _json_response(payload, status=200):
    return _FakeResponse(status=status, text=json.dumps(payload))


class _FakeJob:
    def __init__(self, body, model="gpt", tag="t", job_id="j1"):
        self.body = body
        self.model = model
        self.tag = tag
        self.job_id = job_id


class _FakeGateway:
    def __init__(self, chunks_ok=True, heartbeat_exc=None):
        self.chunks_ok = chunks_ok
        self.heartbeat_exc = heartbeat_exc
        self.completed = []
        self.heartbeats = []
        self.chunks = []
        self.next_job_calls = 0
        self.beat_attempts = 0

    def add_chunks(self, worker_id, job_id, index, chunks):
        self.chunks.extend(chunks)
        return self.chunks_ok

    def complete(self, worker_id, job_id, result):
        self.completed.append((worker_id, job_id, result))

    async def heartbeat(self, worker_id, status):
        self.beat_attempts += 1
        if self.heartbeat_exc is not None:
            raise self.heartbeat_exc
        self.heartbeats.append((worker_id, status))

    async def next_job(self, worker_id, timeout):
        self.next_job_calls += 1
        await asyncio.sleep(0)
        return None


def _sse_data(payload):
    if isinstance(payload, bytes):
        return payload
    return b"data: " + json.dumps(payload).encode() + b"\n"


def _collect(seen):
    """A chunk sink that keeps every chunk and always wants more."""

    def sink(chunk):
        seen.append(chunk)
        return True

    return sink


# ================================================================ config: pod


def test_u10_pod_validation_rejects_each_bad_field():
    secrets = {"runpod_api_key": "env:RUNPOD_KEY"}
    with pytest.raises(ConfigError, match="unsupported fields"):
        _validate_pod({"bogus": 1}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="provider must be one of"):
        _validate_pod({"id": "abcd", "provider": "aws"}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="pod id from the provider"):
        _validate_pod({"id": "ab"}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="port must be between"):
        _validate_pod({"id": "abcd", "port": 0}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="price_hour must be a non-negative"):
        _validate_pod({"id": "abcd", "price_hour": -1}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="idle_minutes must be between"):
        _validate_pod({"id": "abcd", "idle_minutes": 1}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="start_timeout_seconds must be at most"):
        _validate_pod({"id": "abcd", "start_timeout_seconds": 4000}, "w.pod", secrets)
    with pytest.raises(ConfigError, match="needs secrets.runpod_api_key"):
        _validate_pod({"id": "abcd"}, "w.pod", {})
    pod = _validate_pod({"id": "abcd1234"}, "w.pod", secrets)
    assert (pod.pod_id, pod.port, pod.idle_minutes) == ("abcd1234", 8000, 30)


# ============================================================== config: relay


def test_u10_relay_validation_rejects_each_bad_field():
    secrets = {"runpod_api_key": "env:RUNPOD_KEY"}
    base = {"kind": "openai", "base_url": "https://example.com/v1"}
    with pytest.raises(ConfigError, match="unsupported fields"):
        _validate_relay({**base, "bogus": 1}, "w.relay", secrets, ("m",))
    with pytest.raises(ConfigError, match="a pod serves an OpenAI-compatible API"):
        _validate_relay(
            {**base, "kind": "anthropic", "pod": {"id": "abcd1234"}},
            "w.relay",
            secrets,
            ("m",),
        )
    with pytest.raises(ConfigError, match="stream must be true or false"):
        _validate_relay({**base, "stream": "yes"}, "w.relay", secrets, ("m",))
    with pytest.raises(ConfigError, match="base_url must be an http"):
        _validate_relay(
            {"kind": "openai", "base_url": "ftp://x"}, "w.relay", secrets, ("m",)
        )
    with pytest.raises(ConfigError, match="needs secrets.api_key"):
        _validate_relay({**base, "pod": {"id": "abcd1234"}}, "w.relay", secrets, ("m",))
    with pytest.raises(ConfigError, match="upstream.m must be the provider"):
        _validate_relay({**base, "upstream": {"m": ""}}, "w.relay", secrets, ("m",))
    with pytest.raises(ConfigError, match="max_tokens must be an integer"):
        _validate_relay({**base, "max_tokens": 5}, "w.relay", secrets, ("m",))


# ============================================================== config: launch


def test_u10_launch_validation_rejects_each_bad_field():
    secrets = {"kaggle_api_token": "env:KAGGLE_TOKEN"}
    base = {"kernel": "user/slug"}
    with pytest.raises(ConfigError, match="unsupported fields"):
        _validate_launch({**base, "bogus": 1}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="kernel must be"):
        _validate_launch({"kernel": "bad"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="idle_minutes must be between"):
        _validate_launch({**base, "idle_minutes": 1}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="token must be one of"):
        _validate_launch({**base, "token": "weird"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="accelerator is malformed"):
        _validate_launch({**base, "accelerator": "!!!"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="cannot exceed Kaggle"):
        _validate_launch({**base, "max_hours": 13}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="model must be one of this worker"):
        _validate_launch({**base, "model": "other"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="kaggle_username is malformed"):
        _validate_launch(
            {**base, "kaggle_username": "bad name!"}, "w.launch", secrets, ("m",)
        )
    with pytest.raises(ConfigError, match="needs secrets.kaggle_api_token"):
        _validate_launch(base, "w.launch", {}, ("m",))
    with pytest.raises(ConfigError, match="via must be one of"):
        _validate_launch({**base, "via": "smoke"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="notebook must be one of"):
        _validate_launch({**base, "notebook": "weird"}, "w.launch", secrets, ("m",))
    with pytest.raises(ConfigError, match="llama_server_sha256 must be a 64-character"):
        _validate_launch(
            {**base, "llama_server_sha256": "xyz"}, "w.launch", secrets, ("m",)
        )
    launch = _validate_launch(
        {**base, "llama_server_sha256": "AB" * 32}, "w.launch", secrets, ("m",)
    )
    assert launch.llama_server_sha256 == "ab" * 32


def test_u10_warm_window_validation():
    good = {"days": [1, 3], "from": "08:00", "to": "10:00", "min_quota_hours": 2}
    warm = _validate_warm(good, "w.warm")
    assert (warm.days, warm.start, warm.end) == ((1, 3), "08:00", "10:00")
    with pytest.raises(ConfigError, match="needs exactly days"):
        _validate_warm({"days": [1]}, "w.warm")
    with pytest.raises(ConfigError, match="days must be ISO weekdays"):
        _validate_warm({**good, "days": [8]}, "w.warm")
    with pytest.raises(ConfigError, match="from and .to must be HH:MM"):
        _validate_warm({**good, "from": "10:00", "to": "08:00"}, "w.warm")


# ============================================ config: adapters / _mapping


def test_u10_register_adapter_rejects_bad_id_and_kaggle():
    with pytest.raises(ConfigError, match="adapter ID is malformed"):
        register_provider_adapter(
            ProviderAdapter("bad id", lambda p: None, lambda p: {})
        )
    with pytest.raises(
        ConfigError, match="reserved as a disabled validation-only stub"
    ):
        register_provider_adapter(
            ProviderAdapter("kaggle", lambda p: None, lambda p: {})
        )


def _u10_provider(adapter):
    return {
        "id": "u10prov",
        "adapter": adapter,
        "enabled": False,
        "model": "m",
        "capabilities": ["coding"],
        "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {},
    }


def test_u10_refresh_reports_adapters_that_raise_or_return_non_dict():
    def _boom(provider):
        raise RuntimeError("a secret-looking message that must never leak")

    register_provider_adapter(ProviderAdapter("u10bad", _boom, lambda p: {}))
    register_provider_adapter(
        ProviderAdapter("u10bad2", lambda p: None, lambda p: "not-a-dict")
    )
    try:
        raw = valid_config()
        raw["providers"] = [_u10_provider("u10bad")]
        cfg = validate_config(raw)
        refreshed, unknown = refresh_configured_providers(cfg)
        assert refreshed == [] and unknown == ["u10prov"]
        raw["providers"] = [_u10_provider("u10bad2")]
        cfg = validate_config(raw)
        refreshed, unknown = refresh_configured_providers(cfg)
        assert refreshed == [] and unknown == ["u10prov"]
    finally:
        unregister_provider_adapter("u10bad")
        unregister_provider_adapter("u10bad2")


def test_u10_mapping_rejects_non_objects():
    with pytest.raises(ConfigError, match="must be an object"):
        validate_config(None)


# ============================================ config: validate_config branches


def test_u10_validate_config_rejects_bad_root_and_provider_fields():
    raw = valid_config()
    raw["temporal"]["endpoint"] = ""
    with pytest.raises(ConfigError, match="non-empty strings"):
        validate_config(raw)
    raw = valid_config()
    raw["opencode"]["server"]["port"] = 0
    with pytest.raises(ConfigError, match="opencode.server.port must be between"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"] = "x"
    with pytest.raises(ConfigError, match="providers must be a list"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["bogus"] = 1
    with pytest.raises(ConfigError, match="has unsupported fields"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["enabled"] = "yes"
    with pytest.raises(ConfigError, match="enabled must be boolean"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["quota"]["gpu_seconds"] = -1
    with pytest.raises(ConfigError, match="quota values are invalid"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["secrets"] = {"bad key!": "env:X"}
    with pytest.raises(ConfigError, match="secrets has an invalid key"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["enabled"] = True
    with pytest.raises(ConfigError, match="disabled schema stub and cannot be enabled"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["owner"] = "bad owner!"
    with pytest.raises(ConfigError, match="owner is malformed"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["worker_id"] = "bad id!"
    with pytest.raises(ConfigError, match="worker_id is malformed"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["roles"] = ["Bad Role"]
    with pytest.raises(ConfigError, match="roles contains malformed values"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["models"] = ["../x"]
    with pytest.raises(ConfigError, match="models contains malformed values"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["launch"] = {"kernel": "user/slug"}
    with pytest.raises(ConfigError, match="launch is only for adapter 'pull'"):
        validate_config(raw)
    raw = valid_config()
    raw["providers"][0]["relay"] = {
        "kind": "openai",
        "base_url": "https://example.com/v1",
    }
    with pytest.raises(ConfigError, match="relay is only for adapter 'relay'"):
        validate_config(raw)
    raw = valid_config()
    second = dict(raw["providers"][0])
    second["id"] = "other-one"
    second["worker_id"] = "w1"
    raw["providers"][0]["worker_id"] = "w1"
    raw["providers"].append(second)
    with pytest.raises(ConfigError, match="provider worker IDs must be unique"):
        validate_config(raw)


def test_u10_validate_config_rejects_bad_notify_routing_gateway_sandbox():
    raw = valid_config()
    raw["notify"] = {"bogus": 1}
    with pytest.raises(ConfigError, match="notify accepts only"):
        validate_config(raw)
    raw = valid_config()
    raw["notify"] = {"ntfy": "plain-string"}
    with pytest.raises(ConfigError, match="notify.ntfy must be an env:NAME"):
        validate_config(raw)
    raw = valid_config()
    raw["notify"] = {"near_cap_pct": "high"}
    with pytest.raises(ConfigError, match="must be a finite number"):
        validate_config(raw)
    raw = valid_config()
    raw["routing"] = {"bogus": 1}
    with pytest.raises(ConfigError, match="routing has unsupported fields"):
        validate_config(raw)
    raw = valid_config()
    raw["routing"] = {"model_skill": {"Bad Type": {}}}
    with pytest.raises(ConfigError, match="task types must be lowercase"):
        validate_config(raw)
    raw = valid_config()
    raw["routing"] = {"model_skill": {"coding": {"bad model!!": 1.0}}}
    with pytest.raises(ConfigError, match="has a malformed model ID"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"bogus": 1}
    with pytest.raises(ConfigError, match="gateway has unsupported fields"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"port": 0}
    with pytest.raises(ConfigError, match="gateway.port must be between"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"public_url": "http://example.com"}
    with pytest.raises(ConfigError, match="public_url must be an https"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"aliases": {"bad name!": {"model": "m"}}}
    with pytest.raises(ConfigError, match="malformed alias name"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"aliases": {"a1": {"model": "bad!!"}}}
    with pytest.raises(ConfigError, match="aliases.a1.model is malformed"):
        validate_config(raw)
    raw = valid_config()
    raw["gateway"] = {"aliases": {"a1": {"model": "m", "params": {"model": "x"}}}}
    with pytest.raises(ConfigError, match="cannot override model, messages or stream"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"bogus": 1}
    with pytest.raises(ConfigError, match="sandbox has unsupported fields"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"image": "Bad Image!"}
    with pytest.raises(ConfigError, match="sandbox.image is malformed"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"gateway_host": "not-an-ip"}
    with pytest.raises(ConfigError, match="must be an IP address"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"test_command": 123}
    with pytest.raises(ConfigError, match="test_command must be a string"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"pids_limit": "many"}
    with pytest.raises(ConfigError, match="must be an integer of at least"):
        validate_config(raw)
    raw = valid_config()
    raw["sandbox"] = {"fix_rounds": 9}
    with pytest.raises(ConfigError, match="fix_rounds must be between 0 and 5"):
        validate_config(raw)


# ============================================ config: secrets / load / redact


def test_u10_resolve_secret_branches(monkeypatch, tmp_path):
    monkeypatch.setenv("U10_SOME_VAR", "v123")
    assert resolve_secret("env:U10_SOME_VAR") == "v123"
    with pytest.raises(ConfigError, match="resolved to an empty value"):
        resolve_secret("env:U10_DEFINITELY_ABSENT_VAR")
    with pytest.raises(ConfigError, match="must be env:NAME or file:PATH"):
        resolve_secret("plain")
    with pytest.raises(ConfigError, match="cannot read secret file"):
        resolve_secret("file:/tmp/u10-definitely-missing-secret")
    sealed = tmp_path / "api_key"
    sealed.write_text("kite-sealed:v1:AAAA", encoding="utf-8")
    with pytest.raises(ConfigError, match="is sealed but .* is missing"):
        resolve_secret(f"file:{sealed}")
    from poc.kaggle_worker.web.security import Sealer

    Sealer(tmp_path / "web_key").seal("probe")  # creates the key file
    sealed.write_text("kite-sealed:v1:%%%corrupt%%%", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot unseal secret file"):
        resolve_secret(f"file:{sealed}")


def test_u10_sandbox_settings_needs_a_sandbox_block_and_redact_keeps_it():
    cfg = validate_config(valid_config())
    with pytest.raises(ConfigError, match="config has no sandbox block"):
        sandbox_settings_from_config(cfg)
    raw = valid_config()
    raw["sandbox"] = {}
    safe = redact_config(validate_config(raw))
    assert safe["sandbox"]["image"] == "kite-sandbox:latest"


def test_u10_load_config_read_errors(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="cannot read config"):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="cannot read config"):
        load_config(bad)
    good = tmp_path / "good.yaml"
    import yaml

    good.write_text(yaml.safe_dump(valid_config()), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "yaml", None)
    with pytest.raises(ConfigError, match="YAML support requires PyYAML"):
        load_config(good)


# ================================================================ relay: pure


def test_u10_http_error_with_non_json_text():
    err = http_error(500, "not-json{", {})
    assert isinstance(err, RelayError) and "HTTP 500" in str(err)
    assert err.spend_limit is None and err.retry_after is None


def test_u10_cache_write_price_explicit_and_estimate_unserializable():
    assert _spec(price_cache_write=1.5).cache_write_price == 1.5
    spec = _spec()
    est = spec.estimate(
        {"messages": [{"role": "user", "content": {1, 2}}], "max_tokens": 10}
    )
    assert est == pytest.approx((1 * 2.0 + 10 * 8.0) / 1_000_000)


def test_u10_over_cap_monthly_message_and_reserved_branches():
    ledger = SpendLedger(clock=lambda: DAY)
    ledger.add("api", 2.0, DAY)
    monthly = _spec(monthly_cap=1.0, daily_cap=None)
    assert ledger.over_cap(monthly, DAY).startswith("đã chi 2.00/1.00 USD tháng này")
    assert ledger.over_cap(_spec(), DAY) is None
    ledger = SpendLedger(clock=lambda: DAY)
    plain = _spec()
    other = _spec(worker_id="other")
    assert ledger.reserve(plain, 0.5, DAY) is not None
    assert ledger.reserve(other, 0.3, DAY) is not None
    assert ledger.reserved("api", DAY) == (
        0.5,
        0.5,
    )  # the other worker's hold is skipped
    assert ledger.reserved("api", DAY + 8000) == (0.0, 0.0)  # stale holds are skipped


def test_u10_reserve_drops_stale_holds_and_enforces_monthly_cap():
    ledger = SpendLedger(clock=lambda: DAY)
    plain = _spec()
    assert ledger.reserve(plain, 0.5, DAY) is not None
    assert (
        ledger.reserve(plain, 0.1, DAY + 8000) is not None
    )  # the stale hold is dropped first
    ledger = SpendLedger(clock=lambda: DAY)
    ledger.add("api", 0.9, DAY)
    assert ledger.reserve(_spec(monthly_cap=1.0, daily_cap=None), 0.2, DAY) is None


def test_u10_openai_body_clamps_max_tokens_to_the_ceiling():
    out = openai_body(_spec(), {"model": "gpt", "max_tokens": 999999})
    assert out["max_tokens"] == 8192


def test_u10_thinking_memory_keep_with_no_key_returns():
    memory = ThinkingMemory()
    memory.keep([], "", [{"type": "text", "text": ""}])
    assert memory.recall({"tool_calls": [], "content": ""}) is None


def test_u10_anthropic_body_image_blocks_and_empty_add():
    spec = _spec(kind="anthropic", models=("claude",), upstream={})
    body = {
        "model": "claude",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": 123}},
                    {"type": "image_url", "image_url": "https://example.com/y.png"},
                    {"type": "image_url", "image_url": "ftp://example.com/y.png"},
                ],
            },
            {"role": "user", "content": ""},
        ],
    }
    out = anthropic_body(spec, body)
    images = [
        b for m in out["messages"] for b in m["content"] if b.get("type") == "image"
    ]
    assert images == [
        {"type": "image", "source": {"type": "url", "url": "https://example.com/y.png"}}
    ]
    assert all(m["content"] for m in out["messages"])  # the empty message added nothing


def test_u10_anthropic_body_keeps_raw_tool_arguments_on_bad_json():
    spec = _spec(kind="anthropic", models=("claude",), upstream={})
    body = {
        "model": "claude",
        "messages": [
            {
                "role": "assistant",
                "content": "x",
                "tool_calls": [
                    {"id": "c1", "function": {"name": "read", "arguments": "{bad"}}
                ],
            },
        ],
    }
    out = anthropic_body(spec, body)
    [call] = [
        b for m in out["messages"] for b in m["content"] if b.get("type") == "tool_use"
    ]
    assert call["input"] == {"_raw": "{bad"}


def test_u10_responses_body_keeps_assistant_text():
    spec = _spec()
    out = responses_body(
        spec, {"model": "gpt", "messages": [{"role": "assistant", "content": "hello"}]}
    )
    assert out["input"] == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "hello"}]}
    ]


# ================================================================ relay: _post


def test_u10_post_rejects_non_json_and_network_errors():
    session = _FakeSession(_FakeResponse(text="{bad"))
    with pytest.raises(RelayError, match="did not answer with JSON"):
        asyncio.run(_post(session, "https://x/v1/chat", {}, {}, 5.0))
    session = _FakeSession(exc=asyncio.TimeoutError())
    with pytest.raises(RelayError, match="no answer within"):
        asyncio.run(_post(session, "https://x/v1/chat", {}, {}, 5.0))
    session = _FakeSession(exc=aiohttp.ClientError("boom"))
    with pytest.raises(RelayError, match="cannot reach the provider"):
        asyncio.run(_post(session, "https://x/v1/chat", {}, {}, 5.0))


def test_u10_openai_call_stream_and_no_choices():
    chunk = {"choices": [{"delta": {"content": "hi"}, "finish_reason": "stop"}]}
    session = _FakeSession(_FakeResponse(lines=[_sse_data(chunk), b"data: [DONE]\n"]))
    got = asyncio.run(
        openai_call(_spec(stream=True), {"model": "gpt", "messages": []}, session)
    )
    assert got["choices"][0]["message"]["content"] == "hi"
    session = _FakeSession(_json_response({"choices": []}))
    with pytest.raises(RelayError, match="has no choices"):
        asyncio.run(openai_call(_spec(), {"model": "gpt", "messages": []}, session))


# ================================================================ relay: _stream


def _stream_chunk(text="hi"):
    return {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}


def test_u10_stream_happy_path_skips_non_data_lines():
    seen = []
    session = _FakeSession(
        _FakeResponse(
            lines=[b"event: message\n", _sse_data(_stream_chunk()), b"data: [DONE]\n"]
        )
    )
    got = asyncio.run(
        _stream(session, "https://x/v1/chat", {}, {}, 5.0, _collect(seen))
    )
    assert got["choices"][0]["message"]["content"] == "hi" and len(seen) == 1


def test_u10_stream_rejects_bad_chunks_and_cancelled_sinks():
    with pytest.raises(RelayError, match="HTTP 400"):
        asyncio.run(
            _stream(
                _FakeSession(_FakeResponse(status=400, text="nope")),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )
    with pytest.raises(RelayError, match="not JSON"):
        asyncio.run(
            _stream(
                _FakeSession(_FakeResponse(lines=[b"data: {bad\n"])),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )
    with pytest.raises(RelayError, match="stopped"):
        asyncio.run(
            _stream(
                _FakeSession(_FakeResponse(lines=[_sse_data({"error": "boom"})])),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )
    with pytest.raises(RelayCancelled):
        asyncio.run(
            _stream(
                _FakeSession(_FakeResponse(lines=[_sse_data(_stream_chunk())])),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                lambda c: False,
            )
        )
    with pytest.raises(RelayError, match="had no answer"):
        asyncio.run(
            _stream(
                _FakeSession(_FakeResponse(lines=[_sse_data({"type": "ping"})])),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )
    got = asyncio.run(
        _stream(
            _FakeSession(
                _FakeResponse(lines=[b"data: 42\n", _sse_data(_stream_chunk("ok"))])
            ),
            "https://x/v1/chat",
            {},
            {},
            5.0,
            None,
        )
    )
    assert (
        got["choices"][0]["message"]["content"] == "ok"
    )  # a non-dict chunk is skipped


def test_u10_stream_network_errors():
    with pytest.raises(RelayError, match="no answer within"):
        asyncio.run(
            _stream(
                _FakeSession(exc=asyncio.TimeoutError()),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )
    with pytest.raises(RelayError, match="cannot reach the provider"):
        asyncio.run(
            _stream(
                _FakeSession(exc=aiohttp.ClientError("boom")),
                "https://x/v1/chat",
                {},
                {},
                5.0,
                None,
            )
        )


# ================================================================ relay: anthropic stream


def _claude_events(*events):
    return [_sse_data(e) for e in events]


def test_u10_anthropic_stream_status_error_and_bad_json():
    session = _FakeSession(_FakeResponse(status=400, text="nope"))
    with pytest.raises(RelayError, match="HTTP 400"):
        asyncio.run(
            _anthropic_stream(
                session, "https://x/v1/messages", {}, {}, 5.0, None, "claude"
            )
        )
    session = _FakeSession(_FakeResponse(lines=[b"data: {bad\n"]))
    with pytest.raises(RelayError, match="not JSON"):
        asyncio.run(
            _anthropic_stream(
                session, "https://x/v1/messages", {}, {}, 5.0, None, "claude"
            )
        )


def test_u10_anthropic_stream_sink_cancel_and_no_answer():
    events = _claude_events(
        {"type": "message_start", "message": {"id": "m1", "usage": {}}}
    )
    with pytest.raises(RelayCancelled):
        asyncio.run(
            _anthropic_stream(
                _FakeSession(_FakeResponse(lines=events)),
                "https://x/v1/messages",
                {},
                {},
                5.0,
                lambda c: False,
                "claude",
            )
        )
    events = _claude_events({"type": "ping"})
    with pytest.raises(RelayError, match="had no answer"):
        asyncio.run(
            _anthropic_stream(
                _FakeSession(_FakeResponse(lines=events)),
                "https://x/v1/messages",
                {},
                {},
                5.0,
                None,
                "claude",
            )
        )


def test_u10_anthropic_stream_bad_tool_json_and_network_errors():
    events = _claude_events(
        {"type": "message_start", "message": {"id": "m1", "usage": {}}},
        {
            "type": "content_block_start",
            "index": 2,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "read"},
        },
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "input_json_delta", "partial_json": '{"bad'},
        },
        {"type": "content_block_stop", "index": 2},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        {"type": "message_stop"},
    )
    got = asyncio.run(
        _anthropic_stream(
            _FakeSession(_FakeResponse(lines=events)),
            "https://x/v1/messages",
            {},
            {},
            5.0,
            None,
            "claude",
        )
    )
    assert got["content"][0]["input"] == {"_raw": '{"bad'}
    with pytest.raises(RelayError, match="no answer within"):
        asyncio.run(
            _anthropic_stream(
                _FakeSession(exc=asyncio.TimeoutError()),
                "https://x/v1/messages",
                {},
                {},
                5.0,
                None,
                "claude",
            )
        )
    with pytest.raises(RelayError, match="cannot reach the provider"):
        asyncio.run(
            _anthropic_stream(
                _FakeSession(exc=aiohttp.ClientError("boom")),
                "https://x/v1/messages",
                {},
                {},
                5.0,
                None,
                "claude",
            )
        )


# ================================================================ relay: responses stream


def _responses_final():
    return {
        "id": "r1",
        "status": "completed",
        "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "hi"}]}
        ],
        "usage": {"input_tokens": 1, "output_tokens": 2},
    }


def test_u10_responses_call_failed_and_stream_branches():
    session = _FakeSession(_json_response({"status": "failed", "error": "boom"}))
    with pytest.raises(RelayError, match="the provider failed"):
        asyncio.run(responses_call(_spec(), {"model": "gpt", "messages": []}, session))
    with pytest.raises(RelayCancelled):
        asyncio.run(
            _responses_stream(
                _FakeSession(
                    _FakeResponse(lines=_claude_events({"type": "response.created"}))
                ),
                "https://x/responses",
                {},
                {},
                5.0,
                lambda c: False,
                "gpt",
            )
        )
    session = _FakeSession(_FakeResponse(status=400, text="nope"))
    with pytest.raises(RelayError, match="HTTP 400"):
        asyncio.run(
            _responses_stream(session, "https://x/responses", {}, {}, 5.0, None, "gpt")
        )
    session = _FakeSession(_FakeResponse(lines=[b"data: {bad\n"]))
    with pytest.raises(RelayError, match="not JSON"):
        asyncio.run(
            _responses_stream(session, "https://x/responses", {}, {}, 5.0, None, "gpt")
        )
    events = _claude_events(
        {"type": "response.created"},
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {
                "type": "message",
                "content": [{"type": "output_text", "text": "hello"}],
            },
        },
        {"type": "response.completed", "response": _responses_final()},
    )
    seen = []
    got = asyncio.run(
        _responses_stream(
            _FakeSession(_FakeResponse(lines=events)),
            "https://x/responses",
            {},
            {},
            5.0,
            _collect(seen),
            "gpt",
        )
    )
    assert (
        got["id"] == "r1"
    )  # the done message's text was streamed although never spoken
    assert any("hello" in json.dumps(c) for c in seen)
    events = _claude_events(
        {
            "type": "response.failed",
            "response": {"error": {"code": "server_error", "message": "boom"}},
        }
    )
    with pytest.raises(RelayError, match="the provider stopped"):
        asyncio.run(
            _responses_stream(
                _FakeSession(_FakeResponse(lines=events)),
                "https://x/responses",
                {},
                {},
                5.0,
                None,
                "gpt",
            )
        )
    got = asyncio.run(
        _responses_stream(
            _FakeSession(
                _FakeResponse(
                    lines=[
                        b"data: 42\n",
                        _sse_data(
                            {
                                "type": "response.completed",
                                "response": _responses_final(),
                            }
                        ),
                    ]
                )
            ),
            "https://x/responses",
            {},
            {},
            5.0,
            None,
            "gpt",
        )
    )
    assert got["id"] == "r1"  # a non-dict event is skipped
    with pytest.raises(RelayError, match="no answer within"):
        asyncio.run(
            _responses_stream(
                _FakeSession(exc=asyncio.TimeoutError()),
                "https://x/responses",
                {},
                {},
                5.0,
                None,
                "gpt",
            )
        )
    with pytest.raises(RelayError, match="cannot reach the provider"):
        asyncio.run(
            _responses_stream(
                _FakeSession(exc=aiohttp.ClientError("boom")),
                "https://x/responses",
                {},
                {},
                5.0,
                None,
                "gpt",
            )
        )


# ================================================================ relay: worker


def _serve_body():
    return {"model": "gpt", "messages": [{"role": "user", "content": "hi"}]}


def test_u10_serve_cancelled_releases_the_reservation():
    async def scenario():
        gateway = _FakeGateway(chunks_ok=False)
        worker = RelayWorker(
            _spec(stream=True),
            gateway,
            SpendLedger(clock=lambda: DAY),
            clock=lambda: DAY,
        )
        session = _FakeSession(_FakeResponse(lines=[_sse_data(_stream_chunk())]))
        await worker._serve(_FakeJob(_serve_body()), session)
        return gateway, worker

    gateway, worker = asyncio.run(scenario())
    assert gateway.completed == []  # cancelled: the gateway already dropped the job
    assert worker.ledger.reserved("api", DAY) == (0.0, 0.0)


def test_u10_serve_settles_at_zero_when_only_cached_tokens_are_billed():
    async def scenario():
        gateway = _FakeGateway()
        spec = _spec(price_in=0.0, price_out=0.0, pod=object())
        worker = RelayWorker(
            spec, gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY
        )
        answer = openai_answer()
        session = _FakeSession(_json_response(answer))
        await worker._serve(_FakeJob(_serve_body()), session)
        return gateway, worker

    gateway, worker = asyncio.run(scenario())
    assert gateway.completed[0][2]["status"] == "ok"
    assert worker.ledger.spent("api", DAY) == (0.0, 0.0)  # nothing was really spent


def test_u10_serve_adds_cached_only_cost_without_a_reservation():
    async def scenario():
        gateway = _FakeGateway()
        spec = _spec(price_in=0.0, price_out=0.0, price_cached=5.0)
        worker = RelayWorker(
            spec, gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY
        )
        answer = openai_answer(prompt=100, completion=10)
        answer["usage"]["prompt_tokens_details"] = {"cached_tokens": 100}
        session = _FakeSession(_json_response(answer))
        await worker._serve(_FakeJob(_serve_body()), session)
        return gateway, worker

    gateway, worker = asyncio.run(scenario())
    assert gateway.completed[0][2]["status"] == "ok"
    assert worker.ledger.spent("api", DAY) == pytest.approx((0.0005, 0.0005))


def test_u10_serve_beats_when_the_cap_is_hit_after_settling():
    async def scenario():
        gateway = _FakeGateway()
        # Estimate (~1.1e-6 USD: 100 completion tokens at $0.01/M) fits under the
        # cap, but the settled usage (1000 + 500 tokens) costs ~1.5e-5 USD: over it.
        worker = RelayWorker(
            _spec(price_in=0.01, price_out=0.01, max_tokens=100, daily_cap=0.00001),
            gateway,
            SpendLedger(clock=lambda: DAY),
            clock=lambda: DAY,
        )
        session = _FakeSession(_json_response(openai_answer()))
        await worker._serve(_FakeJob(_serve_body()), session)
        return gateway, worker

    gateway, worker = asyncio.run(scenario())
    assert gateway.completed[0][2]["status"] == "ok"
    assert any(h[1]["ready"] is False for h in gateway.heartbeats)


def test_u10_beat_leaves_at_once_when_unavailable():
    async def scenario():
        gateway = _FakeGateway()
        worker = RelayWorker(
            _spec(),
            gateway,
            SpendLedger(clock=lambda: DAY),
            clock=lambda: DAY,
            available=lambda: False,
        )
        worker.beating = True
        await worker.beat()
        return gateway, worker

    gateway, worker = asyncio.run(scenario())
    assert worker.beating is False
    assert gateway.heartbeats[0][1]["draining"] is True


def test_u10_record_never_breaks_a_request():
    def _boom(name, record):
        raise RuntimeError("journal is down")

    worker = RelayWorker(
        _spec(),
        _FakeGateway(),
        SpendLedger(clock=lambda: DAY),
        journal=_boom,
        clock=lambda: DAY,
    )
    worker._record("spend", {"worker": "api", "usd": 0.01})  # prints, does not raise


def test_u10_run_survives_a_failing_heartbeat_and_an_unavailable_worker():
    async def scenario():
        gateway = _FakeGateway(heartbeat_exc=RuntimeError("boom"))
        worker = RelayWorker(
            _spec(), gateway, SpendLedger(clock=lambda: DAY), clock=lambda: DAY
        )
        task = asyncio.create_task(worker.run(beat_every=0.05))
        await asyncio.sleep(0.25)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return gateway

    gateway = asyncio.run(scenario())
    assert gateway.beat_attempts >= 1  # beats kept retrying despite the error

    async def scenario2():
        gateway = _FakeGateway()
        worker = RelayWorker(
            _spec(),
            gateway,
            SpendLedger(clock=lambda: DAY),
            clock=lambda: DAY,
            available=lambda: False,
        )
        task = asyncio.create_task(worker.run(beat_every=0.05))
        await asyncio.sleep(0.25)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return gateway

    gateway = asyncio.run(scenario2())
    assert gateway.next_job_calls == 0  # an unavailable worker is never asked for jobs
