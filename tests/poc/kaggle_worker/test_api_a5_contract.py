"""API lane A5 (Pha 4, vòng 3): hợp đồng sâu Workers + Muse sidecar, sau lane A2.

A2 (test_api_a2_contract.py) đã khóa khung hợp đồng (401/CSRF, trùng id 409,
sai kiểu 400, providers/test thân hỏng, muse trạng thái rỗng). A5 đào các khe
A2 chưa chạm, theo đề bài lane: label >100, PATCH secret rỗng giữ cũ (file
secret nguyên byte + nguyên tử khi PATCH hỏng), PATCH/tạo trường chéo loại,
test-connection từng nhánh (base_url sai, models rỗng, chat probe hỏng giữ
ok:true+model_ok:false, muse sidecar tắt/model thiếu), login body lạ không
khởi động gì, GET key không rò đường dẫn, presets không chứa secret, quét
secret thô trên mọi response (ngoại lệ duy nhất: tạo muse/kaggle trả khóa
một lần + GET sidecar/key có phiên+audit).

Tên đường trong đề bài ánh xạ sang đường thật (FE Workers.api.ts + BE app.py):
test-connection = POST /api/providers/test; presets = GET /api/provider-presets
+ alias /api/workers/presets; không có GET detail worker / GET muse/models /
GET /api/providers — các đường vắng mặt phải trả 404/405 sạch, không 500.

Ngưỡng đã đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò; mã đúng hợp đồng. Không chạm mạng thật: upstream là
fake HTTP session ghi lại cuộc gọi; sidecar là spy trên SidecarManager.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web import workers as wk  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.muse_sidecar import SidecarError, SidecarManager  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import FakeGateway, FakeOps, NOW, PASSWORD, SECRET, signed_in  # noqa: E402

KEY_O = "sk-a5-openai-AAAA1111"
KEY_A = "sk-a5-anthropic-BBBB2222"
KEY_RP = "rp-a5-runpod-CCCC3333"
KEY_POD = "vllm-a5-pod-DDDD4444"
MUSE_KEY = "k" * 32
BASE = "https://api.example.test/v1"
RUNPOD_API = "https://api.runpod.io/v2"


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    return {"client": client, "ctx": ctx, "store": store, "clock": clock,
            "path": tmp_path, "config": config_path}


def _fresh(site):
    return TestClient(site["client"].app, base_url="https://testserver",
                      raise_server_exceptions=False)


class _Resp:
    def __init__(self, status, payload):
        self.status = status
        self._text = payload if isinstance(payload, str) else json.dumps(payload)

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Sess:
    """aiohttp-shaped recording fake: routes (method,url)->(status,payload)|Exception."""

    def __init__(self, routes, calls):
        self.routes, self.calls = routes, calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _answer(self, method, url):
        route = self.routes.get((method, url), (404, {"error": "no route"}))
        if isinstance(route, BaseException):
            raise route
        return _Resp(route[0], route[1])

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url, headers, None))
        return self._answer("GET", url)

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url, headers, json))
        return self._answer("POST", url)

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.calls.append((method, url, headers, json))
        return self._answer(method, url)


def _upstream(site, routes):
    calls: list = []
    site["ctx"].http_factory = lambda: _Sess(routes, calls)
    return calls


def _add(site, headers, body):
    response = site["client"].post("/api/workers", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response


def _add_openai(site, headers, wid="o1", **extra):
    return _add(site, headers, {"type": "openai", "id": wid, "models": ["m1"],
                                "base_url": BASE, "api_key": KEY_O, **extra})


def _add_runpod(site, headers, wid="r1", **extra):
    return _add(site, headers, {"type": "runpod", "id": wid, "models": ["m1"],
                                "pod_id": "pod123", "runpod_api_key": KEY_RP,
                                "api_key": KEY_POD, **extra})


def _secret_file(site, name):
    return site["path"] / "secrets" / name


def _config_bytes(site):
    return site["config"].read_bytes()


def _row(site, wid):
    rows = site["client"].get("/api/workers").json()["workers"]
    return next(w for w in rows if w["id"] == wid)


def _tc(site, headers, body):
    response = site["client"].post("/api/providers/test", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response


# ================================================================== đường vắng mặt + presets
def test_absent_routes_answer_clean_404_405_never_500(site):
    """Đường đề bài nêu nhưng sản phẩm không có (FE không gọi): 404/405 sạch."""
    anon = _fresh(site)
    for path in ("/api/workers/kaggle-han", "/api/providers", "/api/workers/muse/models",
                 "/api/workers/muse/login/status"):
        assert anon.get(path).status_code == 401, path  # cổng phiên chạy trước routing
    headers = signed_in(site)
    client = site["client"]
    cases = [("get", "/api/workers/kaggle-han", 405), ("get", "/api/workers/nobody-xyz", 405),
             ("get", "/api/providers", 404), ("get", "/api/workers/muse/models", 404),
             ("get", "/api/workers/muse/login/status", 404)]
    for method, path, expected in cases:
        response = client.request(method.upper(), path)
        assert response.status_code == expected, (path, response.text)
        assert isinstance(response.json().get("error"), str), path
    response = client.post("/api/workers/test-connection", headers=headers, json={})
    assert response.status_code == 405 and isinstance(response.json().get("error"), str)


def test_presets_aliases_identical_and_secret_free(site):
    signed_in(site)
    client = site["client"]
    a = client.get("/api/provider-presets")
    b = client.get("/api/workers/presets")
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json()  # hai đường, một catalog
    presets = a.json()["presets"]
    assert [p["brand"] for p in presets] == ["openai", "deepseek", "xai", "groq", "openrouter",
                                             "together", "mistral", "gemini", "anthropic", "meta"]

    def keys_of(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys_of(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys_of(item)

    assert "api_key" not in set(keys_of(presets))  # catalog không có trường khóa nào
    assert KEY_O not in a.text and "sk-" not in a.text
    meta = next(p for p in presets if p["brand"] == "meta")
    assert {m["id"] for m in meta["models"]} == {"muse-spark-1.3", "muse-wonder-1.0"}
    assert not any(m["id"].endswith("-contributor") for p in presets for m in p["models"])
    types = client.get("/api/provider-types").json()["types"]
    assert [t["type"] for t in types] == ["kaggle", "openai", "anthropic", "runpod"]


def test_workers_list_schema_per_kind_and_no_paths_or_secrets(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers, price_in=1.0, price_out=2.0, daily_cap=5)
    _add(site, headers, {"type": "anthropic", "id": "a1", "models": ["claude-x"],
                         "api_key": KEY_A})
    _add_runpod(site, headers)
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"}).json()
    listed = client.get("/api/workers")
    assert listed.status_code == 200
    for secret in (KEY_O, KEY_A, KEY_RP, KEY_POD, muse["api_key"], "w" * 32):
        assert secret not in listed.text
    assert str(site["path"]) not in listed.text and "secrets/" not in listed.text
    o1, a1, r1, m1, kg = (_row(site, w) for w in ("o1", "a1", "r1", "muse-1", "kaggle-han"))
    assert o1["api"]["base_url"] == BASE and o1["api"]["caps"]["daily_usd"] == 5.0
    assert a1["type"] == "anthropic" and a1["api"]["base_url"] == "https://api.anthropic.com"
    assert r1["pod"]["id"] == "pod123" and r1["pod"]["port"] == 8000
    assert r1["api"]["base_url"] == "https://pod123-8000.proxy.runpod.net/v1"
    assert m1["brand"] == "Meta (Muse)" and m1["api"]["base_url"] == wk.MUSE_BASE_URL
    assert m1["api"]["price"] == {"input": 0.0, "output": 0.0, "cached": None}
    assert m1["models"] == ["muse-spark-1.3", "muse-wonder-1.0"]
    assert kg["kaggle"]["kernel"] == "hanle/kite-worker" and kg["gpu_hours"] == 30.0


# ================================================================== label + secret rỗng + nguyên tử
def test_label_length_boundaries_create_and_patch(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers, label="x" * 100)
    assert _row(site, "o1")["label"] == "x" * 100
    before = _config_bytes(site)
    too_long = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "o2", "models": ["m1"], "base_url": BASE,
        "api_key": KEY_O, "label": "y" * 101})
    assert too_long.status_code == 400 and "label" in too_long.json()["error"]
    assert not _secret_file(site, "api_key_o2").exists()  # từ chối trước khi ghi khóa
    assert _config_bytes(site) == before
    padded = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "o2", "models": ["m1"], "base_url": BASE,
        "label": "  " + "y" * 100 + "  "})
    assert padded.status_code == 200, padded.text  # độ dài tính sau strip
    assert _row(site, "o2")["label"] == "y" * 100
    before = _config_bytes(site)
    bad_patch = client.patch("/api/workers/o1", headers=headers, json={"label": "z" * 101})
    assert bad_patch.status_code == 400 and _config_bytes(site) == before
    cleared = client.patch("/api/workers/o1", headers=headers, json={"label": "   "})
    assert cleared.status_code == 200 and _row(site, "o1")["label"] is None


def test_patch_empty_secret_keeps_stored_key(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers)
    _add(site, headers, {"type": "muse", "id": "muse-1"})
    o1_file, muse_file = _secret_file(site, "api_key_o1"), _secret_file(site, "api_key_muse-1")
    o1_bytes, muse_bytes = o1_file.read_bytes(), muse_file.read_bytes()
    for empty in ("", None):
        response = client.patch("/api/workers/o1", headers=headers, json={"api_key": empty})
        assert response.status_code == 200, response.text
        assert o1_file.read_bytes() == o1_bytes  # rỗng = giữ cũ, file không đổi một byte
        assert wk.read_secret(o1_file, sealer=site["ctx"].sealer) == KEY_O
    spaces = client.patch("/api/workers/o1", headers=headers, json={"api_key": "   "})
    assert spaces.status_code == 400 and o1_file.read_bytes() == o1_bytes
    muse_empty = client.patch("/api/workers/muse-1", headers=headers, json={"api_key": ""})
    assert muse_empty.status_code == 200 and muse_file.read_bytes() == muse_bytes
    kaggle_file = _secret_file(site, "kaggle_api_token_kaggle-han")
    kaggle_bytes = kaggle_file.read_bytes() if kaggle_file.exists() else None
    kaggle_empty = client.patch("/api/workers/kaggle-han", headers=headers,
                                json={"kaggle_api_token": ""})
    assert kaggle_empty.status_code == 200
    assert (kaggle_file.read_bytes() if kaggle_file.exists() else None) == kaggle_bytes


def test_patch_failed_combo_writes_nothing(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers, label="Tên cũ")
    secret_before = _secret_file(site, "api_key_o1").read_bytes()
    config_before = _config_bytes(site)
    combo = client.patch("/api/workers/o1", headers=headers,
                         json={"api_key": "sk-a5-new-9999", "daily_cap": "abc"})
    assert combo.status_code == 400
    assert _secret_file(site, "api_key_o1").read_bytes() == secret_before
    assert _config_bytes(site) == config_before
    control = client.patch("/api/workers/o1", headers=headers, json={"api_key": "sk-a5\n9999"})
    assert control.status_code == 400
    assert _secret_file(site, "api_key_o1").read_bytes() == secret_before
    combo2 = client.patch("/api/workers/o1", headers=headers,
                          json={"label": "Tên mới", "models": []})
    assert combo2.status_code == 400 and _row(site, "o1")["label"] == "Tên cũ"
    assert _config_bytes(site) == config_before


# ================================================================== trường chéo loại
def test_patch_cross_type_secrets_refused(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers)
    _add_runpod(site, headers)
    _add(site, headers, {"type": "muse", "id": "muse-1"})
    refused = [("o1", "runpod_api_key", KEY_RP), ("o1", "kaggle_api_token", "kg-a5-1111"),
               ("kaggle-han", "api_key", KEY_O), ("kaggle-han", "runpod_api_key", KEY_RP),
               ("muse-1", "runpod_api_key", KEY_RP), ("muse-1", "kaggle_api_token", "kg-a5-1111"),
               ("r1", "kaggle_api_token", "kg-a5-1111")]
    config_before = _config_bytes(site)
    for wid, field, value in refused:
        response = client.patch(f"/api/workers/{wid}", headers=headers, json={field: value})
        assert response.status_code == 400, (wid, field, response.text)
        assert field in response.json()["error"], (wid, field)
        assert not _secret_file(site, f"{field}_{wid}").exists(), (wid, field)
    assert _config_bytes(site) == config_before
    # Đối chứng dương: đúng loại vẫn xoay khóa được.
    assert client.patch("/api/workers/o1", headers=headers,
                        json={"api_key": "sk-a5-rotated-5555"}).status_code == 200
    assert client.patch("/api/workers/r1", headers=headers,
                        json={"runpod_api_key": "rp-a5-rotated-5555"}).status_code == 200
    assert client.patch("/api/workers/r1", headers=headers,
                        json={"api_key": "vllm-a5-rotated-5555"}).status_code == 200
    assert client.patch("/api/workers/kaggle-han", headers=headers,
                        json={"kaggle_api_token": "kg-a5-rotated-5555"}).status_code == 200


def test_patch_cross_type_fields_refused(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers)
    _add_runpod(site, headers)
    _add(site, headers, {"type": "anthropic", "id": "a1", "models": ["claude-x"],
                         "api_key": KEY_A})
    refused = [("o1", {"gpu_hours": 5}), ("o1", {"kernel": "a/b"}), ("o1", {"via": "browser"}),
               ("o1", {"price_hour": 1}), ("kaggle-han", {"base_url": BASE}),
               ("kaggle-han", {"daily_cap": 5}), ("a1", {"price_hour": 1}),
               ("r1", {"price_in": 1}), ("o1", {"pod_id": "x"}), ("o1", {"type": "anthropic"}),
               ("o1", {"id": "o9"}), ("o1", {"worker_token": "t" * 32}),
               ("o1", {"base_url": "https://[::1/v1"})]
    for wid, changes in refused:
        response = client.patch(f"/api/workers/{wid}", headers=headers, json=changes)
        assert response.status_code == 400, (wid, changes, response.text)


def test_create_cross_type_secrets_refused(site):
    headers = signed_in(site)
    client = site["client"]
    ids_before = {w["id"] for w in client.get("/api/workers").json()["workers"]}
    refused = [
        {"type": "openai", "id": "x1", "models": ["m1"], "base_url": BASE,
         "api_key": KEY_O, "runpod_api_key": KEY_RP},
        {"type": "openai", "id": "x2", "models": ["m1"], "base_url": BASE,
         "kaggle_api_token": "kg-a5-1111"},
        {"type": "openai", "id": "x3", "models": ["m1"], "base_url": BASE,
         "worker_token": "t" * 32},
        {"type": "anthropic", "id": "x4", "models": ["claude-x"], "api_key": KEY_A,
         "runpod_api_key": KEY_RP},
        {"type": "runpod", "id": "x5", "models": ["m1"], "pod_id": "pod123",
         "runpod_api_key": KEY_RP, "api_key": KEY_POD, "kaggle_api_token": "kg-a5-1111"},
        {"type": "kaggle", "id": "x6", "models": ["m1"], "api_key": KEY_O},
        {"type": "muse", "id": "x7", "runpod_api_key": KEY_RP},
        {"type": "muse", "id": "x8", "kaggle_api_token": "kg-a5-1111"},
    ]
    for body in refused:
        response = client.post("/api/workers", headers=headers, json=body)
        assert response.status_code == 400, (body["id"], response.text)
        assert not list((site["path"] / "secrets").glob(f"*_{body['id']}")), body["id"]
    ids_after = {w["id"] for w in client.get("/api/workers").json()["workers"]}
    assert ids_after == ids_before


def test_runpod_base_url_must_be_the_derived_proxy(site):
    headers = signed_in(site)
    client = site["client"]
    derived = "https://pod123-8000.proxy.runpod.net/v1"
    evil = client.post("/api/workers", headers=headers, json={
        "type": "runpod", "id": "r1", "models": ["m1"], "pod_id": "pod123",
        "runpod_api_key": KEY_RP, "api_key": KEY_POD, "base_url": "https://evil.example/v1"})
    assert evil.status_code == 400 and "base_url" in evil.json()["error"]
    _add_runpod(site, headers, base_url=derived + "/")
    assert _row(site, "r1")["api"]["base_url"] == derived
    before = _config_bytes(site)
    bad = client.patch("/api/workers/r1", headers=headers,
                       json={"base_url": "https://evil.example/v1"})
    assert bad.status_code == 400 and _config_bytes(site) == before
    good = client.patch("/api/workers/r1", headers=headers, json={"base_url": derived})
    assert good.status_code == 200 and _row(site, "r1")["api"]["base_url"] == derived
    wrong_port = client.post("/api/workers", headers=headers, json={
        "type": "runpod", "id": "r3", "models": ["m1"], "pod_id": "pod123", "port": 9000,
        "runpod_api_key": KEY_RP, "api_key": KEY_POD, "base_url": derived})
    assert wrong_port.status_code == 400  # địa chỉ suy ra theo cổng 9000, không phải 8000


def test_base_url_userinfo_refused_everywhere(site):
    headers = signed_in(site)
    client = site["client"]
    userinfo = "https://user:URLPASS-a5@api.example.test/v1"
    created = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "u1", "models": ["m1"], "base_url": userinfo,
        "api_key": KEY_O})
    assert created.status_code == 400 and "URLPASS-a5" not in created.text
    _add_openai(site, headers)
    before = _config_bytes(site)
    patched = client.patch("/api/workers/o1", headers=headers, json={"base_url": userinfo})
    assert patched.status_code == 400 and _config_bytes(site) == before
    assert "URLPASS-a5" not in client.get("/api/workers").text
    local = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "u2", "models": ["m1"], "base_url": "http://127.0.0.1:9999/v1"})
    assert local.status_code == 200, local.text  # http mạng riêng vẫn được (vLLM local)


def test_create_required_secrets_per_type(site):
    headers = signed_in(site)
    client = site["client"]
    refused = [
        {"type": "anthropic", "id": "a1", "models": ["claude-x"]},
        {"type": "runpod", "id": "r1", "models": ["m1"], "pod_id": "pod123",
         "runpod_api_key": KEY_RP},
        {"type": "runpod", "id": "r2", "models": ["m1"], "pod_id": "pod123",
         "api_key": KEY_POD},
        {"type": "runpod", "id": "r3", "models": ["m1"],
         "runpod_api_key": KEY_RP, "api_key": KEY_POD},
        {"type": "openai", "id": "o2", "models": ["m1"]},
    ]
    for body in refused:
        response = client.post("/api/workers", headers=headers, json=body)
        assert response.status_code == 400, (body["id"], response.text)
    # OpenAI không khóa vẫn tạo được: hành vi hiện tại đã ghi chú chờ Thuận quyết
    # trong workers.py (endpoint local không khóa / thêm khóa sau) — khóa nguyên trạng.
    keyless = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "o1", "models": ["m1"], "base_url": BASE})
    assert keyless.status_code == 200, keyless.text


def test_duplicate_id_cross_type_409_and_no_secret_written(site):
    headers = signed_in(site)
    client = site["client"]
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"}).json()
    muse_bytes = _secret_file(site, "api_key_muse-1").read_bytes()
    dup = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "muse-1", "models": ["m1"], "base_url": BASE,
        "api_key": KEY_O})
    assert dup.status_code == 409 and KEY_O not in dup.text
    assert _secret_file(site, "api_key_muse-1").read_bytes() == muse_bytes
    assert wk.read_secret(_secret_file(site, "api_key_muse-1"),
                          sealer=site["ctx"].sealer) == muse["api_key"]


# ================================================================== DELETE
def test_delete_removes_only_own_secrets_and_orphan_cleanup(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers, "o1")
    _add_openai(site, headers, "o2")
    _add_openai(site, headers, "o3")
    # Sửa tay config: o2 dùng chung file khóa của o1 (web không bao giờ tạo vậy).
    cfg = json.loads(site["config"].read_text())
    shared_ref = next(p["secrets"]["api_key"] for p in cfg["providers"] if p["id"] == "o1")
    for p in cfg["providers"]:
        if p["id"] == "o2":
            p["secrets"] = {"api_key": shared_ref}
    site["config"].write_text(json.dumps(cfg))
    shared = Path(shared_ref[5:])
    removed1 = client.delete("/api/workers/o1", headers=headers)
    assert removed1.status_code == 200 and removed1.json()["secret_files_removed"] == []
    assert shared.exists()  # o2 còn tham chiếu: không xóa
    removed2 = client.delete("/api/workers/o2", headers=headers)
    assert removed2.status_code == 200
    assert removed2.json()["secret_files_removed"] == ["api_key_o1"]
    assert not shared.exists()  # không còn ai tham chiếu: dọn mồ côi
    removed3 = client.delete("/api/workers/o3", headers=headers)
    assert removed3.json()["secret_files_removed"] == ["api_key_o3"]
    assert client.delete("/api/workers/o3", headers=headers).status_code == 404
    assert (site["path"] / "secrets" / "web_key").exists()  # khóa web không bao giờ bị đụng


def test_delete_muse_then_key_route_409(site):
    headers = signed_in(site)
    client = site["client"]
    _add(site, headers, {"type": "muse", "id": "muse-1"})
    assert client.delete("/api/workers/muse-1", headers=headers).status_code == 200
    assert not _secret_file(site, "api_key_muse-1").exists()
    key = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "muse-1"})
    assert key.status_code == 409


# ================================================================== test-connection
def test_tc_openai_empty_models_contract(site):
    headers = signed_in(site)
    calls = _upstream(site, {("GET", BASE + "/models"): (200, {"data": []})})
    bare = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O}).json()
    assert bare == {"ok": True, "detail": "kết nối được; 0 model", "models": []}
    assert [c[0] for c in calls] == ["GET"]  # không model để thử: không gọi chat
    calls = _upstream(site, {("GET", BASE + "/models"): (200, {"data": []}),
                             ("POST", BASE + "/chat/completions"): (404, "no model")})
    typed = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O,
                                "models": ["gpt-x"]}).json()
    # Quyết 05/12/2026: danh sách rỗng (không bị cắt) mà model đã gõ vắng
    # mặt thì unusable ngay, không probe — chat_detail nói model không có
    # trong danh sách thay cho câu 404 của probe cũ.
    assert typed["ok"] is True and typed["model_ok"] is False
    assert typed["model_tested"] == "gpt-x" and typed["model_verdict"] == "unusable"
    assert "không có trong danh sách" in typed["chat_detail"]
    assert [c[0] for c in calls] == ["GET"]
    calls = _upstream(site, {("GET", BASE + "/models"): (200, {"data": [{"id": "upstream-1"}]}),
                             ("POST", BASE + "/chat/completions"):
                             (200, {"usage": {"total_tokens": 2}})})
    mapped = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O,
                                 "models": ["m1=upstream-1"]}).json()
    assert mapped["model_ok"] is True and mapped["model_tested"] == "upstream-1"
    assert calls[-1][3]["model"] == "upstream-1"  # probe dùng id phía API


def test_tc_openai_key_echo_redaction_and_model_id_filter(site):
    headers = signed_in(site)
    _upstream(site, {("GET", BASE + "/models"): (401, f"bad key {KEY_O}")})
    refused = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O})
    assert refused.json()["ok"] is False and KEY_O not in refused.text
    assert "***" in refused.json()["detail"]
    _upstream(site, {("GET", BASE + "/models"):
                     (200, {"data": [{"id": KEY_O}, {"id": "m1"}]})})
    listed = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O})
    assert listed.json()["models"] == ["m1"] and KEY_O not in listed.text
    _upstream(site, {("GET", BASE + "/models"): (200, {"data": [{"id": "m1"}]}),
                     ("POST", BASE + "/chat/completions"): (500, f"boom {KEY_O}")})
    probed = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O,
                                 "models": ["m1"]})
    assert probed.json()["ok"] is True and probed.json()["model_ok"] is False
    assert KEY_O not in probed.text


def test_tc_openai_bad_base_and_types_no_500(site):
    headers = signed_in(site)
    calls = _upstream(site, {})
    cases = [
        ({"type": "openai", "base_url": "ftp://x", "api_key": KEY_O}, "base URL"),
        ({"type": "openai", "base_url": 123, "api_key": KEY_O}, "base URL"),
        ({"type": "openai", "base_url": "https://user:URLPASS-a5@api.example.test/v1",
          "api_key": KEY_O}, "mật khẩu"),
        ({"type": "openai", "base_url": BASE, "models": "m1"}, "models"),
        ({"type": 123, "base_url": BASE}, "không thử được"),
    ]
    for body, needle in cases:
        result = _tc(site, headers, body).json()
        assert result["ok"] is False and needle in result["detail"], body
    assert calls == []  # mọi ca trên từ chối trước khi gọi mạng
    _upstream(site, {("GET", BASE + "/models"): (401, "bad 987654321")})
    numeric = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": 987654321})
    assert numeric.json()["ok"] is False and "987654321" not in numeric.text


def test_tc_anthropic_contract(site):
    headers = signed_in(site)
    calls = _upstream(site, {
        ("GET", "https://api.anthropic.com/v1/models"): (200, {"data": [{"id": "claude-x"}]}),
        ("POST", "https://api.anthropic.com/v1/messages"): (500, f"boom {KEY_A}")})
    result = _tc(site, headers, {"type": "anthropic", "base_url": "https://api.anthropic.com/v1",
                                 "api_key": KEY_A, "models": ["claude-x"]})
    body = result.json()
    assert body["ok"] is True and body["model_ok"] is False  # probe hỏng không hủy listing
    assert KEY_A not in result.text
    get_call, post_call = calls
    assert get_call[2]["x-api-key"] == KEY_A and "anthropic-version" in get_call[2]
    assert post_call[1] == "https://api.anthropic.com/v1/messages"
    assert post_call[3] == {"model": "claude-x", "max_tokens": 1,
                            "messages": [{"role": "user", "content": "ping"}]}
    calls = _upstream(site, {("GET", "https://api.anthropic.com/v1/models"):
                             (200, {"data": "khong-phai-list"})})
    broken = _tc(site, headers, {"type": "anthropic", "api_key": KEY_A}).json()
    assert broken["ok"] is False and "không đọc được" in broken["detail"]
    assert calls[0][1] == "https://api.anthropic.com/v1/models"  # base mặc định


def test_tc_runpod_contract(site):
    headers = signed_in(site)
    calls = _upstream(site, {})
    for body in ({"type": "runpod"}, {"type": "runpod", "runpod_api_key": KEY_RP},
                 {"type": "runpod", "pod_id": "pod123"},
                 {"type": "runpod", "runpod_api_key": "rp\nkey", "pod_id": "pod123"},
                 {"type": "runpod", "runpod_api_key": KEY_RP, "pod_id": "a/b"},
                 {"type": "runpod", "runpod_api_key": KEY_RP, "pod_id": "a b"}):
        result = _tc(site, headers, body).json()
        assert result["ok"] is False and result["detail"], body
    assert calls == []  # thiếu/hỏng thông tin: không gọi mạng
    calls = _upstream(site, {("GET", RUNPOD_API + "/pods/pod123"):
                             (200, {"id": "pod123", "status": "RUNNING", "cost": 0.5})})
    good = _tc(site, headers, {"type": "runpod", "runpod_api_key": KEY_RP, "pod_id": "pod123"})
    assert good.json() == {"ok": True, "detail": "pod pod123 đang RUNNING",
                           "status": "RUNNING", "price_hour": 0.5}
    assert calls[0][2]["Authorization"] == f"Bearer {KEY_RP}" and KEY_RP not in good.text
    _upstream(site, {("GET", RUNPOD_API + "/pods/pod123"): (401, f"bad {KEY_RP}")})
    refused = _tc(site, headers, {"type": "runpod", "runpod_api_key": KEY_RP, "pod_id": "pod123"})
    assert refused.json()["ok"] is False and KEY_RP not in refused.text
    _upstream(site, {("GET", RUNPOD_API + "/pods/pod123"): asyncio.TimeoutError()})
    slow = _tc(site, headers, {"type": "runpod", "runpod_api_key": KEY_RP, "pod_id": "pod123"})
    assert slow.json()["ok"] is False and "in time" in slow.json()["detail"]


def test_tc_kaggle_contract(site):
    headers = signed_in(site)
    missing = _tc(site, headers, {"type": "kaggle", "kernel": "a/b"}).json()
    assert missing["ok"] is False and "notebook" in missing["detail"]

    ran: list = []

    def runner(command, env, timeout):
        ran.append(command)
        return 0, "hanle/kite-worker has status \"complete\""

    ok = wk._kaggle_test({"kernel": "hanle/kite-worker", "kaggle_api_token": "kg-a5-tok-1"},
                         runner=runner)
    assert ok["ok"] is True and ok["status"] == "complete" and len(ran) == 1

    def bad_runner(command, env, timeout):
        ran.append(command)
        return 1, "error with token kg-a5-tok-1 inside"

    bad = wk._kaggle_test({"kernel": "hanle/kite-worker", "kaggle_api_token": "kg-a5-tok-1"},
                          runner=bad_runner)
    assert bad["ok"] is False and "kg-a5-tok-1" not in bad["detail"]

    def auth_runner(command, env, timeout):
        # Kaggle CLI 2.2.5 with a fake token: the verdict is the first line,
        # followed by pages of setup guidance (Pha 3 Việc 2-B, ca 3f).
        return 1, ("Authentication required to call the Kaggle API.\n\n"
                   "First, you will need a Kaggle account. " + "guidance " * 60 +
                   "token kg-a5-tok-1 echoed")

    auth = wk._kaggle_test({"kernel": "hanle/kite-worker", "kaggle_api_token": "kg-a5-tok-1"},
                           runner=auth_runner)
    assert auth["ok"] is False and "xác thực" in auth["detail"]
    assert "Authentication required" in auth["detail"] and "kg-a5-tok-1" not in auth["detail"]
    ran.clear()
    for body in ({"kernel": "hanle/kite-worker", "kaggle_api_token": "tok\nline"},
                 {"kernel": "noslash", "kaggle_api_token": "kg-a5-tok-1"},
                 {"kernel": "a b/c", "kaggle_api_token": "kg-a5-tok-1"}):
        result = wk._kaggle_test(body, runner=runner)
        assert result["ok"] is False and result["detail"], body
    assert ran == []  # đầu vào hỏng: CLI không được chạy


def test_tc_muse_contract(site):
    headers = signed_in(site)
    calls = _upstream(site, {})
    foreign = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                                  "base_url": "https://evil.example/v1",
                                  "models": ["muse-spark-1.3"]}).json()
    assert foreign["ok"] is False and "sidecar" in foreign["detail"] and calls == []
    userinfo = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                                   "base_url": "http://user:URLPASS-a5@127.0.0.1:8317/v1",
                                   "models": ["muse-spark-1.3"]}).json()
    assert userinfo["ok"] is False and "mật khẩu" in userinfo["detail"] and calls == []
    newline = _tc(site, headers, {"type": "muse", "api_key": "k\n" + "k" * 31,
                                  "models": ["muse-spark-1.3"]}).json()
    assert newline["ok"] is False and calls == []
    import aiohttp
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"): aiohttp.ClientError("down")})
    down = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                               "models": ["muse-spark-1.3"]}).json()
    assert down["ok"] is False and "sidecar chưa chạy" in down["detail"]
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"): (500, f"boom {MUSE_KEY}")})
    echo = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                               "models": ["muse-spark-1.3"]})
    assert echo.json()["ok"] is False and MUSE_KEY not in echo.text
    calls = _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"):
                             (200, {"data": [{"id": "muse-spark-1.3"}, {"id": MUSE_KEY}]})})
    not_listed = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                                     "models": ["muse-wonder-1.0"]})
    body = not_listed.json()
    assert body["ok"] is True and body["model_ok"] is False
    assert body["models"] == ["muse-spark-1.3"] and MUSE_KEY not in not_listed.text
    assert [c[0] for c in calls] == ["GET"]  # model không được liệt kê: không gọi chat
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"):
                     (200, {"data": [{"id": "muse-spark-1.3"}]}),
                     ("POST", wk.MUSE_BASE_URL + "/chat/completions"): asyncio.TimeoutError()})
    slow = _tc(site, headers, {"type": "muse", "api_key": MUSE_KEY,
                               "models": ["muse-spark-1.3"]}).json()
    assert slow["ok"] is True and slow["model_ok"] is False
    assert "TimeoutError" in slow["chat_detail"]


def test_tc_chat_probe_timeout_and_no_usage_openai(site):
    headers = signed_in(site)
    _upstream(site, {("GET", BASE + "/models"): (200, {"data": [{"id": "m1"}]}),
                     ("POST", BASE + "/chat/completions"): asyncio.TimeoutError()})
    slow = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O,
                               "models": ["m1"]}).json()
    assert slow["ok"] is True and slow["model_ok"] is False
    assert "TimeoutError" in slow["chat_detail"]
    _upstream(site, {("GET", BASE + "/models"): (200, {"data": [{"id": "m1"}]}),
                     ("POST", BASE + "/chat/completions"):
                     (200, {"choices": [{"message": {"content": "pong"}}]})})
    answered = _tc(site, headers, {"type": "openai", "base_url": BASE, "api_key": KEY_O,
                                   "models": ["m1"]}).json()
    assert answered["model_ok"] is True and answered["usage_reported"] is False


# ================================================================== muse routes
def test_muse_login_garbage_body_starts_nothing(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    calls = {"begin": 0}

    def spy_begin(self):
        calls["begin"] += 1
        raise SidecarError("chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài")

    monkeypatch.setattr(SidecarManager, "begin_login", spy_begin)
    for payload in ([1, 2], "chuoi", 123):
        response = client.post("/api/workers/muse/login", headers=headers, json=payload)
        assert response.status_code == 400, response.text
    raw = client.post("/api/workers/muse/login", content=b"{hong",
                      headers={**headers, "Content-Type": "application/json"})
    assert raw.status_code == 400
    assert calls["begin"] == 0  # body lạ: không khởi động gì
    assert not (site["path"] / "muse-sidecar").exists()
    no_csrf = client.post("/api/workers/muse/login", json={})
    assert no_csrf.status_code == 403 and calls["begin"] == 0
    ok_body = client.post("/api/workers/muse/login", headers=headers, json={})
    assert ok_body.status_code == 409 and calls["begin"] == 1
    wid = client.post("/api/workers/muse/login", headers=headers, json={"worker_id": 123})
    assert wid.status_code == 409 and calls["begin"] == 2


def test_muse_login_success_202_and_error_redaction(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    monkeypatch.setattr(SidecarManager, "config_api_keys", lambda self: [MUSE_KEY])
    monkeypatch.setattr(SidecarManager, "start",
                        lambda self, api_keys=None: {"running": True})
    monkeypatch.setattr(SidecarManager, "begin_login",
                        lambda self: {"state": "waiting", "login_url": None, "user_code": None})
    started = client.post("/api/workers/muse/login", headers=headers, json={})
    assert started.status_code == 202 and started.json()["state"] == "waiting"
    assert MUSE_KEY not in started.text

    def failing(self):
        raise SidecarError(f"lỗi với khóa {MUSE_KEY} tại /duong/dan/bi/mat")

    monkeypatch.setattr(SidecarManager, "begin_login", failing)
    refused = client.post("/api/workers/muse/login", headers=headers, json={})
    assert refused.status_code == 409
    assert MUSE_KEY not in refused.text and "***" in refused.text


def test_muse_sidecar_key_contract(site):
    headers = signed_in(site)
    client = site["client"]
    empty = client.get("/api/workers/muse/sidecar/key")
    assert empty.json() == {"api_key": None, "base_url": wk.MUSE_BASE_URL, "configured": False}
    _add_openai(site, headers)
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"}).json()
    key = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "muse-1"})
    assert key.status_code == 200 and key.json()["api_key"] == muse["api_key"]
    assert str(site["path"]) not in key.text and "secrets/" not in key.text
    fallback = client.get("/api/workers/muse/sidecar/key")
    assert fallback.json()["api_key"] == muse["api_key"]
    wrong = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "o1"})
    assert wrong.status_code == 409
    assert wrong.json()["error"] == "worker Muse o1 không có khóa sidecar"
    traversal = client.get("/api/workers/muse/sidecar/key",
                           params={"worker_id": "../../etc/passwd"})
    assert traversal.status_code == 409 and "root:" not in traversal.text
    outside = site["path"] / "outside-secret.txt"
    outside.write_text("OUTSIDE-CONTENT-a5")
    cfg = json.loads(site["config"].read_text())
    for p in cfg["providers"]:
        if p["id"] == "muse-1":
            p["secrets"]["api_key"] = f"file:{outside}"
    site["config"].write_text(json.dumps(cfg))
    tampered = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "muse-1"})
    assert tampered.status_code == 409
    assert "OUTSIDE-CONTENT-a5" not in tampered.text and str(outside) not in tampered.text
    audit_text = json.dumps(site["store"].audit_rows())
    assert "muse_sidecar_key_read" in audit_text and muse["api_key"] not in audit_text


def test_muse_sidecar_status_and_health_contract(site):
    signed_in(site)
    client = site["client"]
    status = client.get("/api/workers/muse/sidecar")
    assert status.status_code == 200
    assert set(status.json()) == {"installed", "pinned_version", "running", "pid",
                                  "port_open", "config_exists", "auth_dir_exists",
                                  "login", "base_url"}
    assert str(site["path"]) not in status.text and "muse-sidecar/" not in status.text
    health = client.get("/api/workers/muse/health")
    assert health.json()["ok"] is False and "chưa có cấu hình" in health.json()["detail"]
    SidecarManager(site["path"]).ensure_config(MUSE_KEY)
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"):
                     (200, {"data": [{"id": "muse-spark-1.3"}, {"id": MUSE_KEY}]})})
    health = client.get("/api/workers/muse/health")
    assert health.json()["logged_in"] is True
    assert health.json()["models"] == ["muse-spark-1.3"] and MUSE_KEY not in health.text
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"): (500, f"boom {MUSE_KEY}")})
    health = client.get("/api/workers/muse/health")
    assert health.json()["ok"] is False and MUSE_KEY not in health.text
    manager = SidecarManager(site["path"])
    manager.config_path.write_text(yaml.safe_dump(
        {"access": {"api-keys": ["abc\n" + "k" * 30]}}, sort_keys=False))
    calls = _upstream(site, {})
    health = client.get("/api/workers/muse/health")
    assert health.json()["ok"] is False and "ký tự điều khiển" in health.json()["detail"]
    assert calls == []  # khóa hỏng: không gọi sidecar


def test_muse_sidecar_start_stop_contract(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    started = {"n": 0}
    real_start = SidecarManager.start

    def counting_start(self, api_keys=None):
        started["n"] += 1
        return real_start(self, api_keys=api_keys)

    monkeypatch.setattr(SidecarManager, "start", counting_start)
    garbage = client.post("/api/workers/muse/sidecar/start", headers=headers, json=[1])
    assert garbage.status_code == 400 and started["n"] == 0
    empty = client.post("/api/workers/muse/sidecar/start", headers=headers, json={})
    assert empty.status_code == 409 and started["n"] == 0
    listed = client.post("/api/workers/muse/sidecar/start", headers=headers,
                         json={"worker_id": [1]})
    assert listed.status_code == 409 and started["n"] == 0
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"}).json()
    refused = client.post("/api/workers/muse/sidecar/start", headers=headers, json={})
    assert refused.status_code == 409 and "chưa cài sidecar" in refused.text
    assert muse["api_key"] not in refused.text
    stopped = client.post("/api/workers/muse/sidecar/stop", headers=headers, json={})
    assert stopped.status_code == 200 and stopped.json()["running"] is False
    bad_stop = client.post("/api/workers/muse/sidecar/stop", headers=headers, json=[1])
    assert bad_stop.status_code == 400


# ================================================================== quét secret
def test_secret_sweep_across_responses(site):
    headers = signed_in(site)
    client = site["client"]
    _add_openai(site, headers)
    _add(site, headers, {"type": "anthropic", "id": "a1", "models": ["claude-x"],
                         "api_key": KEY_A})
    _add_runpod(site, headers)
    minted = client.post("/api/workers/kaggle/token", headers=headers, json={}).json()
    token = minted["worker_token"]
    kaggle = _add(site, headers, {"type": "kaggle", "id": "kaggle-2",
                                  "worker_token": token}).json()
    assert kaggle["worker_token"] == token  # ngoại lệ một lần khi tạo
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"}).json()
    muse_key = muse["api_key"]
    secrets = {"openai": KEY_O, "anthropic": KEY_A, "runpod": KEY_RP, "pod": KEY_POD,
               "kaggle": token, "muse": muse_key}

    texts: dict[str, str] = {}
    texts["list"] = client.get("/api/workers").text
    texts["presets"] = client.get("/api/provider-presets").text
    texts["presets-alias"] = client.get("/api/workers/presets").text
    texts["types"] = client.get("/api/provider-types").text
    for wid in ("o1", "a1", "r1", "kaggle-2", "muse-1"):
        texts[f"patch-{wid}"] = client.patch(
            f"/api/workers/{wid}", headers=headers, json={"label": f"Nhãn {wid}"}).text
    _upstream(site, {("GET", BASE + "/models"): (401, f"bad {KEY_O}")})
    texts["tc-openai"] = _tc(site, headers, {"type": "openai", "base_url": BASE,
                                             "api_key": KEY_O}).text
    _upstream(site, {("GET", "https://api.anthropic.com/v1/models"): (403, f"bad {KEY_A}")})
    texts["tc-anthropic"] = _tc(site, headers, {"type": "anthropic",
                                                "api_key": KEY_A}).text
    _upstream(site, {("GET", RUNPOD_API + "/pods/pod123"): (401, f"bad {KEY_RP}")})
    texts["tc-runpod"] = _tc(site, headers, {"type": "runpod", "runpod_api_key": KEY_RP,
                                             "pod_id": "pod123"}).text
    _upstream(site, {("GET", wk.MUSE_BASE_URL + "/models"): (500, f"boom {muse_key}")})
    texts["tc-muse"] = _tc(site, headers, {"type": "muse", "api_key": muse_key,
                                           "models": ["muse-spark-1.3"]}).text
    texts["muse-health"] = client.get("/api/workers/muse/health").text
    texts["muse-login"] = client.get("/api/workers/muse/login").text
    texts["muse-sidecar"] = client.get("/api/workers/muse/sidecar").text
    texts["dup-409"] = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "o1", "models": ["m1"], "base_url": BASE,
        "api_key": KEY_O}).text
    texts["patch-400"] = client.patch("/api/workers/o1", headers=headers,
                                      json={"api_key": KEY_O, "daily_cap": "abc"}).text
    texts["delete-o1"] = client.delete("/api/workers/o1", headers=headers).text
    for name, text in texts.items():
        for label, secret in secrets.items():
            assert secret not in text, (name, label)
    # Ngoại lệ duy nhất còn lại: GET sidecar/key trả khóa sidecar cho phiên chủ.
    key_text = client.get("/api/workers/muse/sidecar/key",
                          params={"worker_id": "muse-1"}).text
    assert muse_key in key_text
    for label, secret in secrets.items():
        if label != "muse":
            assert secret not in key_text, label
    audit_text = json.dumps(site["store"].audit_rows())
    config_text = site["config"].read_text()
    for label, secret in secrets.items():
        assert secret not in audit_text, label
        assert secret not in config_text, label  # config chỉ giữ file: ref
    for name in ("api_key_a1", "runpod_api_key_r1", "api_key_r1",
                 "worker_token_kaggle-2", "api_key_muse-1"):
        raw = _secret_file(site, name).read_text()
        assert raw.startswith(wk.SEALED_PREFIX), name
        for secret in secrets.values():
            assert secret not in raw, name


def test_create_responses_secret_exceptions_exact(site):
    headers = signed_in(site)
    client = site["client"]
    created = _add_openai(site, headers)
    assert "api_key" not in created.json() and KEY_O not in created.text
    runpod = _add_runpod(site, headers)
    assert KEY_RP not in runpod.text and KEY_POD not in runpod.text
    muse = _add(site, headers, {"type": "muse", "id": "muse-1"})
    assert muse.json()["api_key"] and len(muse.json()["api_key"]) >= 24
    assert muse.json()["api_key"] not in client.get("/api/workers").text
    patched = client.patch("/api/workers/muse-1", headers=headers, json={"label": "Muse"})
    assert muse.json()["api_key"] not in patched.text
