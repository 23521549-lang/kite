"""U7 (Pha 4, kiểm thử 12 loại — Unit): logic form Worker.

Khóa các biên validation/slug/trần/test_connection mà lane U7 tấn công:
validate_config relay (cap/giá inf-NaN-âm, concurrency biên), _int_field/
_gpu_seconds không nổ OverflowError (500), PATCH chéo loại bị từ chối,
PATCH secret rỗng = giữ cũ, secret chứa ký tự điều khiển bị từ chối lúc
ghi (không chỉ lúc probe), test_connection lọc id model rác, ghim địa chỉ
sidecar cho Muse, chuẩn hoá base Anthropic kết thúc /v1, giá 0 → chi phí
0, trần 0 → chặn ngay không chia 0.
"""
import asyncio
import copy
import json
import math

import pytest
import yaml

from poc.kaggle_worker.config import ConfigError, validate_config
from poc.kaggle_worker.relay import RelaySpec, SpendLedger
from poc.kaggle_worker.web import workers as wk

BASE = {
    "schema_version": 1,
    "temporal": {"endpoint": "localhost:7233", "task_queue": "kite"},
    "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
    "harness2": {"checkout": "/tmp/h", "cli": "harness2"},
    "providers": [{
        "id": "api-one", "adapter": "relay", "enabled": True, "model": "m1",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 2},
        "secrets": {"api_key": "env:KITE_TEST_KEY"},
        "relay": {"kind": "openai", "base_url": "https://api.example/v1",
                  "price": {"input": 1.0, "output": 2.0}, "caps": {"daily_usd": 5.0}},
    }],
}


def _cfg(mut=None):
    raw = copy.deepcopy(BASE)
    if mut:
        mut(raw["providers"][0])
    return raw


@pytest.fixture()
def cfg_path(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(BASE), encoding="utf-8")
    return path


def _providers(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))["providers"]


# ---------------------------------------------------------------- validate_config
@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan, -1, -0.01])
def test_relay_cap_must_be_finite_non_negative(bad):
    with pytest.raises(ConfigError):
        validate_config(_cfg(lambda p: p["relay"]["caps"].update(daily_usd=bad)))
    with pytest.raises(ConfigError):
        validate_config(_cfg(lambda p: p["relay"]["caps"].update(monthly_usd=bad)))


@pytest.mark.parametrize("bad", [math.inf, math.nan, -1])
def test_relay_prices_must_be_finite_non_negative(bad):
    for key in ("input", "output", "cached", "cache_write"):
        with pytest.raises(ConfigError):
            validate_config(_cfg(lambda p, k=key: p["relay"]["price"].update({k: bad})))


@pytest.mark.parametrize("bad", [math.inf, math.nan, -1])
def test_pod_price_hour_must_be_finite_non_negative(bad):
    def mut(p):
        p["relay"]["pod"] = {"provider": "runpod", "id": "pod12345", "port": 8000, "price_hour": bad}
        p["secrets"]["runpod_api_key"] = "env:KITE_RP_KEY"
    with pytest.raises(ConfigError, match="price_hour must be a non-negative"):
        validate_config(_cfg(mut))


@pytest.mark.parametrize("field,bad", [("concurrency", True), ("concurrency", False),
                                       ("gpu_seconds", True), ("concurrency", 0),
                                       ("concurrency", -2), ("concurrency", 1.5),
                                       ("gpu_seconds", -1), ("gpu_seconds", 1.5)])
def test_quota_values_reject_bool_and_out_of_range(field, bad):
    with pytest.raises(ConfigError, match="quota values are invalid"):
        validate_config(_cfg(lambda p: p["quota"].update({field: bad})))


def test_relay_zero_price_and_zero_cap_are_valid():
    cfg = validate_config(_cfg(lambda p: (p["relay"]["price"].update(input=0, output=0),
                                          p["relay"]["caps"].update(daily_usd=0))))
    relay = cfg.providers[0].relay
    assert relay.price_in == 0 and relay.daily_cap == 0


def test_anthropic_base_url_trailing_v1_is_normalized():
    # Runtime cộng /v1/messages (relay.py) nên base lưu kèm /v1 sẽ thành /v1/v1.
    def mut(p):
        p["relay"].update(kind="anthropic", base_url="https://api.anthropic.com/v1/")
    cfg = validate_config(_cfg(mut))
    assert cfg.providers[0].relay.base_url == "https://api.anthropic.com"


def test_openai_base_url_v1_is_kept():
    cfg = validate_config(_cfg())
    assert cfg.providers[0].relay.base_url == "https://api.example/v1"


# ---------------------------------------------------------------- numeric helpers
@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan, "1e999", "abc", 1.5, True])
def test_int_field_rejects_non_finite_and_non_integral_as_config_error(bad):
    with pytest.raises(ConfigError):
        wk._int_field(bad, "concurrency")


@pytest.mark.parametrize("bad", [math.inf, math.nan, 1e308, True, "abc", -1, None, [1]])
def test_gpu_seconds_rejects_bad_hours_as_config_error(bad):
    with pytest.raises(ConfigError):
        wk._gpu_seconds(bad)


def test_gpu_seconds_converts_hours():
    assert wk._gpu_seconds(0) == 0
    assert wk._gpu_seconds("1.5") == 5400
    assert wk._gpu_seconds(30) == 108000


# ---------------------------------------------------------------- add_worker
def test_add_duplicate_id_is_the_409_case(cfg_path):
    # app.py ánh xạ ConfigError kết thúc "đã có" → 409 (trùng slug sau slugify).
    with pytest.raises(ConfigError) as exc:
        wk.add_worker(cfg_path, {"type": "openai", "id": "api-one", "models": ["m1"],
                                 "base_url": "https://api.example/v1"})
    assert str(exc.value).endswith("đã có")


@pytest.mark.parametrize("field,bad", [("daily_cap", -5), ("daily_cap", "abc"), ("daily_cap", math.inf),
                                       ("monthly_cap", math.nan), ("concurrency", math.inf),
                                       ("concurrency", -1), ("price_in", -1), ("price_out", "abc")])
def test_add_worker_rejects_bad_caps_prices_concurrency(cfg_path, field, bad):
    body = {"type": "openai", "id": "api-two", "models": ["m1"],
            "base_url": "https://api.example/v1", field: bad}
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, body)
    assert len(_providers(cfg_path)) == 1  # không ghi gì khi từ chối


def test_add_worker_empty_cap_and_cached_price_mean_not_filled(cfg_path):
    wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                             "base_url": "https://api.example/v1",
                             "daily_cap": "", "price_cached": "", "api_key": "sk-test"})
    relay = _providers(cfg_path)[1]["relay"]
    assert "caps" not in relay and "cached" not in relay["price"]


def test_add_worker_rejects_api_key_with_control_chars(cfg_path):
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                                 "base_url": "https://api.example/v1", "api_key": "abc\ndef"})
    assert len(_providers(cfg_path)) == 1
    assert not (cfg_path.parent / "secrets" / "api_key_api-two").exists()


def test_add_kaggle_gpu_hours_inf_is_config_error(cfg_path):
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, {"type": "kaggle", "id": "kag-one", "models": ["m1"],
                                 "gpu_hours": math.inf})


def test_add_kaggle_kernel_without_token_refused(cfg_path):
    with pytest.raises(ConfigError, match="Kaggle API token"):
        wk.add_worker(cfg_path, {"type": "kaggle", "id": "kag-one", "models": ["m1"],
                                 "kernel": "han/kite-worker"})


def test_add_runpod_negative_price_hour_refused(cfg_path):
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, {"type": "runpod", "id": "pod-one", "models": ["m1"],
                                 "runpod_api_key": "rk", "pod_id": "pod12345",
                                 "api_key": "sk", "price_hour": -2})


def test_add_label_over_100_refused(cfg_path):
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                                 "base_url": "https://api.example/v1", "label": "x" * 101})


# ---------------------------------------------------------------- update_worker (PATCH)
@pytest.fixture()
def two_workers(cfg_path):
    wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                             "base_url": "https://api.example/v1", "api_key": "sk-old",
                             "price_cached": 0.5, "daily_cap": 5})
    wk.add_worker(cfg_path, {"type": "kaggle", "id": "kag-one", "models": ["m1"]})
    return cfg_path


@pytest.mark.parametrize("empty", ["", None])
def test_patch_empty_secret_keeps_old_key(two_workers, empty):
    secret = two_workers.parent / "secrets" / "api_key_api-two"
    before = secret.read_text(encoding="utf-8")
    wk.update_worker(two_workers, "api-two", {"api_key": empty})
    assert secret.read_text(encoding="utf-8") == before


def test_patch_secret_with_control_chars_refused_and_old_kept(two_workers):
    secret = two_workers.parent / "secrets" / "api_key_api-two"
    before = secret.read_text(encoding="utf-8")
    with pytest.raises(ConfigError):
        wk.update_worker(two_workers, "api-two", {"api_key": "a\nb"})
    assert secret.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("wid,changes", [
    ("kag-one", {"price_in": 1}), ("kag-one", {"daily_cap": 5}),
    ("kag-one", {"base_url": "https://x.example"}), ("kag-one", {"price_hour": 1}),
    ("api-two", {"price_hour": 1.5}), ("api-two", {"gpu_hours": 5}),
    ("api-two", {"via": "browser"}), ("api-two", {"kernel": "han/x"}),
    ("api-two", {"idle_minutes": 10}),
])
def test_patch_field_of_another_kind_is_refused(two_workers, wid, changes):
    with pytest.raises(ConfigError):
        wk.update_worker(two_workers, wid, changes)


@pytest.mark.parametrize("changes", [{"daily_cap": -3}, {"daily_cap": "abc"}, {"daily_cap": math.inf},
                                     {"concurrency": math.inf}, {"concurrency": 0},
                                     {"models": []}, {"models": "m1"}, {"models": [123]},
                                     {"label": "y" * 101}, {"bogus": 1}])
def test_patch_bad_values_are_config_errors(two_workers, changes):
    with pytest.raises(ConfigError):
        wk.update_worker(two_workers, "api-two", changes)


def test_patch_empty_cap_clears_it(two_workers):
    wk.update_worker(two_workers, "api-two", {"daily_cap": ""})
    relay = next(p for p in _providers(two_workers) if p["id"] == "api-two")["relay"]
    assert "daily_usd" not in relay.get("caps", {})


def test_patch_empty_cached_price_clears_it(two_workers):
    wk.update_worker(two_workers, "api-two", {"price_cached": ""})
    relay = next(p for p in _providers(two_workers) if p["id"] == "api-two")["relay"]
    assert "cached" not in relay["price"]


# ---------------------------------------------------------------- test_connection
class _Resp:
    def __init__(self, status, body, raise_exc=None):
        self.status, self._body, self._raise = status, body, raise_exc

    async def text(self):
        if self._raise:
            raise self._raise
        return self._body if isinstance(self._body, str) else json.dumps(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Session:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, dict(headers or {})))
        status, body = self.routes.get(("GET", url), (404, "no route"))
        return _Resp(status, body)

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url, dict(headers or {})))
        spec = self.routes.get(("POST", url), (404, "no route"))
        if isinstance(spec, Exception):
            return _Resp(0, "", raise_exc=spec)
        return _Resp(*spec)


def _probe(body, routes):
    session = _Session(routes)
    result = asyncio.run(wk.test_connection(body, session_factory=lambda: session))
    return result, session


B = "https://api.example/v1"


def test_probe_filters_junk_model_ids_and_still_probes_real_one():
    result, session = _probe(
        {"type": "openai", "base_url": B, "api_key": "k"},
        {("GET", B + "/models"): (200, {"data": [{"id": None}, {"id": 123}, {"name": "x"}, {"id": "m1"}]}),
         ("POST", B + "/chat/completions"): (200, {"usage": {"prompt_tokens": 1}})})
    assert result["models"] == ["m1"] and result["model_tested"] == "m1"
    assert result["ok"] is True and result["model_ok"] is True


@pytest.mark.parametrize("status,body", [(500, "boom"), (200, "<html>hi</html>"), (200, "")])
def test_probe_models_failure_is_ok_false(status, body):
    result, _ = _probe({"type": "openai", "base_url": B, "api_key": "k", "models": ["m1"]},
                       {("GET", B + "/models"): (status, body)})
    assert result["ok"] is False


def test_probe_empty_listing_with_typed_model_is_unusable():
    # Quyết 05/12/2026 (thay hợp đồng cũ pha2/viec3): listing thành công
    # mà model đã gõ vắng mặt trong danh sách không bị cắt → unusable
    # ngay, không probe; ok:true giữ nguyên vì listing + khóa đều đúng.
    result, session = _probe({"type": "openai", "base_url": B, "api_key": "k", "models": ["m1"]},
                             {("GET", B + "/models"): (200, {"data": []}),
                              ("POST", B + "/chat/completions"): (404, "no model")})
    assert result["ok"] is True and result["model_ok"] is False
    assert result["model_verdict"] == "unusable"
    assert "không có trong danh sách" in result["chat_detail"]
    assert [c[0] for c in session.calls] == ["GET"]


def test_probe_chat_timeout_keeps_ok_with_latency():
    result, _ = _probe({"type": "openai", "base_url": B, "api_key": "k", "models": ["m1"]},
                       {("GET", B + "/models"): (200, {"data": [{"id": "m1"}]}),
                        ("POST", B + "/chat/completions"): asyncio.TimeoutError()})
    assert result["ok"] is True and result["model_ok"] is False
    assert isinstance(result["latency_ms"], int)


def test_probe_base_url_trailing_slash_and_spaces():
    result, session = _probe(
        {"type": "openai", "base_url": "  " + B + "///  ", "api_key": "k", "models": ["m1"]},
        {("GET", B + "/models"): (200, {"data": [{"id": "m1"}]}),
         ("POST", B + "/chat/completions"): (200, {"usage": {}})})
    assert result["ok"] is True
    assert session.calls[0][1] == B + "/models"


def test_probe_anthropic_base_with_v1_does_not_double_it():
    result, session = _probe(
        {"type": "anthropic", "base_url": "https://api.anthropic.com/v1", "api_key": "k",
         "models": ["c1"]},
        {("GET", "https://api.anthropic.com/v1/models"): (200, {"data": [{"id": "c1"}]}),
         ("POST", "https://api.anthropic.com/v1/messages"): (200, {"usage": {"input_tokens": 1}})})
    assert result["ok"] is True and result["model_ok"] is True
    assert [c[1] for c in session.calls] == ["https://api.anthropic.com/v1/models",
                                             "https://api.anthropic.com/v1/messages"]


def test_probe_muse_refuses_foreign_base_without_sending_key():
    result, session = _probe(
        {"type": "muse", "base_url": "https://evil.example/v1", "api_key": "k" * 32,
         "models": ["muse-spark-1.3"]},
        {("GET", "https://evil.example/v1/models"): (200, {"data": [{"id": "muse-spark-1.3"}]})})
    assert result["ok"] is False
    assert session.calls == []  # khóa sidecar không bao giờ rời máy tới host lạ


def test_probe_muse_loopback_lookalike_host_refused():
    # "127.0.0.1.evil.example" bắt đầu bằng "127." nhưng không phải loopback.
    result, session = _probe(
        {"type": "muse", "base_url": "http://127.0.0.1.evil.example/v1", "api_key": "k" * 32},
        {})
    assert result["ok"] is False and session.calls == []


def test_secret_whitespace_only_refused_and_padded_key_stripped(cfg_path):
    with pytest.raises(ConfigError):
        wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                                 "base_url": "https://api.example/v1", "api_key": "   \n"})
    wk.add_worker(cfg_path, {"type": "openai", "id": "api-two", "models": ["m1"],
                             "base_url": "https://api.example/v1", "api_key": "  sk-test\n"})
    assert wk.read_secret(cfg_path.parent / "secrets" / "api_key_api-two") == "sk-test"


def test_anthropic_base_url_double_v1_is_fully_normalized():
    def mut(p):
        p["relay"].update(kind="anthropic", base_url="https://api.anthropic.com/v1/v1")
    cfg = validate_config(_cfg(mut))
    assert cfg.providers[0].relay.base_url == "https://api.anthropic.com"


def test_probe_muse_loopback_custom_port_still_probed():
    # Địa chỉ form ghi trên loopback (sidecar cổng khác) vẫn được probe —
    # hợp đồng cũ của test_workers_muse; chỉ host ngoài máy mới bị chặn.
    custom = "http://127.0.0.1:9999/v1"
    result, session = _probe(
        {"type": "muse", "base_url": custom, "api_key": "k" * 32, "models": ["muse-spark-1.3"]},
        {("GET", custom + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
         ("POST", custom + "/chat/completions"): (200, {"usage": {"prompt_tokens": 1}})})
    assert result["ok"] is True and result["model_ok"] is True


def test_probe_models_items_must_be_strings():
    result, session = _probe({"type": "openai", "base_url": B, "api_key": "k", "models": [123]}, {})
    assert result["ok"] is False and session.calls == []


def test_probe_runpod_exited_pod_reports_status_and_price(monkeypatch):
    from poc.kaggle_worker import pods

    class FakeRP:
        def __init__(self, key, session_factory=None):
            self.key = key

        async def get(self, pod_id):
            return {"id": pod_id, "status": "EXITED", "cost": 0.44}

    monkeypatch.setattr(pods, "RunPodClient", FakeRP)
    result = asyncio.run(wk.test_connection(
        {"type": "runpod", "runpod_api_key": "rk", "pod_id": "exited1"}))
    assert result["ok"] is True and result["status"] == "EXITED" and result["price_hour"] == 0.44


@pytest.mark.parametrize("body", [{}, {"kernel": "han/x"}, {"kaggle_api_token": "tok"},
                                  {"kernel": "  ", "kaggle_api_token": "tok"},
                                  {"kernel": "han/x", "kaggle_api_token": "  "}])
def test_probe_kaggle_missing_kernel_or_token(body):
    called = []
    result = asyncio.run(wk.test_connection(
        {"type": "kaggle", **body}, runner=lambda *a: called.append(a) or (0, "")))
    assert result["ok"] is False and called == []


# ---------------------------------------------------------------- money maths edges
def test_zero_price_costs_zero_and_zero_cap_blocks_without_division():
    spec = RelaySpec("w1", "openai", B, "k", ("m1",), price_in=0, price_out=0, daily_cap=0)
    assert spec.cost({"prompt_tokens": 1000, "completion_tokens": 500}) == 0.0
    assert spec.estimate({"messages": [{"role": "user", "content": "hi"}]}) == 0.0
    ledger = SpendLedger()
    assert ledger.over_cap(spec) is not None  # trần $0: chặn ngay, không chia cho 0
    assert ledger.reserve(spec, 0.0) is not None  # ước tính 0 vẫn giữ chỗ được
    free = RelaySpec("w1", "openai", B, "k", ("m1",), price_in=0, price_out=0)
    assert ledger.over_cap(free) is None
