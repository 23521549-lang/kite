"""API lane A2 (Pha 4, vòng 3): hợp đồng endpoint Workers + Muse + Bench + Monitor.

Khóa ở tầng app (TestClient trên ``create_app`` thật cho Workers/Muse/Monitor;
router Bench đứng riêng như ``test_bench_api.py`` nhưng gắn cùng bộ handler
envelope ``install_error_handlers`` của create_app — A10): schema + kiểu, 401 chưa
đăng nhập, CSRF 403, body sai/thiếu/sai kiểu → 400 (422 với schema pydantic,
chuẩn FastAPI đã có test ghim), trùng ID → 409, không rò api_key/token/đường
dẫn secret (ngoại lệ duy nhất đã ghi: tạo worker trả api_key/worker_token đúng
một lần cho phiên tạo), bench run-gate từng điều kiện → 409 kèm lý do, monitor
node lỗi không có last_error vẫn có detail=cause và uptime_note riêng trường.

Ngưỡng đã đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò; mã đúng hợp đồng.
"""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app, install_error_handlers  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router as create_bench_router  # noqa: E402
from poc.kaggle_worker.web import bench_store as bs  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.monitor_api import (  # noqa: E402
    FE_SERVICE_IDS, NORMALIZED_STATUSES, PgProbe, Probes, normalize_service)
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import FakeGateway, FakeOps, NOW, PASSWORD, SECRET, signed_in  # noqa: E402

API_KEY = "sk-a2-secret-0123456789abcdef"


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
    ops, gateway = FakeOps(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}


def _fresh_client(site):
    return TestClient(site["client"].app, base_url="https://testserver",
                      raise_server_exceptions=False)


class BenchOps:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.db_path: Path | None = None
        self.calls: list[tuple] = []
        self.start_error: Exception | None = None

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append((tool, args, kwargs))
        return await method(*args, **kwargs)

    async def bench_start(self, confirm=False, label="", suites="code", models="",
                          repo_source="", polyglot="", polyglot_count=0, worker="",
                          network_hosts=None, network_ack=False, bench_root=""):
        self.calls.append(("bench_start", label, suites, models, worker, bench_root))
        if self.start_error is not None:
            raise self.start_error
        return {"started": confirm, "out": str(self.state_dir / "bench" / label)}


@pytest.fixture
def bench_site(tmp_path):
    ops = BenchOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    # Cùng bộ handler envelope như create_app (A10): app trần mặc định trả
    # 422 cho JSON hỏng cú pháp, app thật trả 400 json_invalid — fixture
    # phải đi qua handler thật thì hợp đồng mới khóa đúng hành vi deploy.
    install_error_handlers(app, scrub_roots=(tmp_path,))
    app.include_router(create_bench_router(
        ctx, lambda request: SimpleNamespace(id="han"), lambda *args: None))
    return {"client": TestClient(app, raise_server_exceptions=False), "ctx": ctx,
            "ops": ops, "path": tmp_path}


def _write_tagged_task(state: Path, task_id: str, set_id: str, *, axis: str | None) -> None:
    task_dir = state / "bench-tasks" / task_id
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "files" / "note.txt").write_text("dữ kiện của bài\n", encoding="utf-8")
    payload: dict = {"id": task_id, "goal": "Trả lời câu hỏi.", "kind": "scenario",
                     "language": "vi", "difficulty": "easy",
                     "timeouts": {"agent": 600, "test": 300}, "environment": {},
                     "scenario": {"prompt": "Repo này làm gì?", "expect": []},
                     "bench_set": set_id}
    if axis is not None:
        payload["axis"] = axis
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")


def _add_custom_set(state: Path, set_id: str, task_ids: list[str], *, status: str = "ready") -> None:
    store = bs.BenchStore(state / "bench-store.sqlite3")
    try:
        store.add_set(f"Bộ {set_id}", "external", len(task_ids), source="",
                      added_at="2026-12-03", set_id=set_id)
        store.set_set_detail(set_id, format="json", origin_type="file", origin_url="",
                             origin_filename="bo.json", status=status, note="",
                             task_ids=task_ids, skipped=[], created_at="2026-12-03 10:00")
    finally:
        store.close()


def _bench_start_calls(ops) -> list[tuple]:
    return [c for c in ops.calls if c[0] == "bench_start"]


V1_TASKS = [
    {"id": "a2-task-1", "goal": "Viết hàm cộng hai số.", "kind": "code", "language": "vi",
     "axes": ["Coding"], "difficulty": "easy",
     "timeouts": {"agent": 600, "test": 300}, "environment": {},
     "files": {"add.py": "def add(a, b):\n    raise NotImplementedError\n"},
     "tests": {"test_add.py": "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}},
    {"id": "a2-task-2", "goal": "Trả lời câu hỏi về repo.", "kind": "scenario", "language": "vi",
     "axes": ["Suy luận"], "difficulty": "easy",
     "timeouts": {"agent": 600, "test": 300}, "environment": {},
     "scenario": {"prompt": "Repo này làm gì?", "expect": []}},
]


# ================================================================== WORKERS
def test_workers_and_muse_routes_need_session_then_csrf(site):
    """Mọi route trong phạm vi A2: chưa đăng nhập → 401; có phiên mà thiếu
    CSRF (route ghi) → 403; route đọc không cần CSRF."""
    anon = _fresh_client(site)
    reads = ["/api/workers", "/api/workers/presets", "/api/workers/muse/sidecar",
             "/api/workers/muse/sidecar/key", "/api/workers/muse/login",
             "/api/workers/muse/health", "/api/bench/sets", "/api/bench/runs",
             "/api/bench/levels", "/api/monitor/services"]
    for path in reads:
        assert anon.get(path).status_code == 401, path
    writes = [("post", "/api/workers"), ("patch", "/api/workers/kaggle-han"),
              ("delete", "/api/workers/kaggle-han"), ("post", "/api/providers/test"),
              ("post", "/api/workers/muse/sidecar/start"), ("post", "/api/workers/muse/sidecar/stop"),
              ("post", "/api/workers/muse/login"), ("post", "/api/workers/kaggle/token"),
              ("post", "/api/bench/sets/kite/run"), ("post", "/api/bench/sets")]
    for method, path in writes:
        assert anon.request(method.upper(), path, json={}).status_code == 401, (method, path)

    headers = signed_in(site)
    client = site["client"]
    for method, path in writes:
        assert client.request(method.upper(), path, json={}).status_code == 403, (method, path)
    # Sai CSRF cũng 403, không lọt qua handler.
    assert client.post("/api/workers", headers={"X-CSRF-Token": "sai"},
                       json={}).status_code == 403
    # Route đọc chỉ cần phiên.
    assert client.get("/api/workers").status_code == 200
    assert headers  # fixture thật sự đã đăng nhập


def test_create_worker_happy_schema_and_secret_never_leaks(site):
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "a2-relay", "models": ["gpt-a2"],
        "base_url": "https://api.example.test/v1", "api_key": API_KEY,
        "price_in": 1.0, "price_out": 2.0, "daily_cap": 5})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["added"] == "a2-relay" and body["type"] == "openai"
    assert body["restart_needed"] is True and isinstance(body["backup"], str)
    assert API_KEY not in created.text  # relay thường: không trả key (chỉ muse/kaggle-token trả 1 lần)

    listed = client.get("/api/workers")
    assert listed.status_code == 200
    assert API_KEY not in listed.text and "secrets/" not in listed.text
    row = next(w for w in listed.json()["workers"] if w["id"] == "a2-relay")
    assert isinstance(row["models"], list) and row["models"] == ["gpt-a2"]
    assert isinstance(row["enabled"], bool) and isinstance(row["concurrency"], int)
    assert row["api"]["base_url"] == "https://api.example.test/v1"
    assert row["api"]["caps"] == {"daily_usd": 5.0, "monthly_usd": None}
    assert isinstance(row["spend"]["today_usd"], (int, float))

    edited = client.patch("/api/workers/a2-relay", headers=headers,
                          json={"daily_cap": 7, "api_key": "sk-a2-rotated-9876543210"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["fields"] == ["api_key", "daily_cap"]
    assert "sk-a2-rotated" not in edited.text
    assert "sk-a2-rotated" not in client.get("/api/workers").text
    audit_text = json.dumps(site["store"].audit_rows())
    assert API_KEY not in audit_text and "sk-a2-rotated" not in audit_text


def test_create_worker_duplicate_id_is_409(site):
    headers = signed_in(site)
    client = site["client"]
    payload = {"type": "openai", "id": "a2-dup", "models": ["m1"],
               "base_url": "https://api.example.test/v1"}
    assert client.post("/api/workers", headers=headers, json=payload).status_code == 200
    again = client.post("/api/workers", headers=headers, json=payload)
    assert again.status_code == 409, again.text
    assert "a2-dup" in again.json()["error"]
    # Trùng với worker có sẵn trong config cũng 409, không phải 400.
    clash = client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "kaggle-han", "models": ["m1"]})
    assert clash.status_code == 409, clash.text


@pytest.mark.parametrize("body", [
    {},
    {"type": "openai"},
    {"type": "openai", "id": "Bad Id", "models": ["m1"]},
    {"type": "khong-co", "id": "a2-x", "models": ["m1"]},
    {"type": "openai", "id": "a2-x", "models": []},
    {"type": "openai", "id": "a2-x", "models": 123, "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": "gpt-x", "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": [123], "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "concurrency": "abc",
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "concurrency": [2],
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "concurrency": True,
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "price_in": "abc",
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "price_in": [1],
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "price_in": "inf",
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "daily_cap": "abc",
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "daily_cap": -1,
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "daily_cap": "inf",
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "label": 123,
     "base_url": "https://api.example.test/v1"},
    {"type": "openai", "id": "a2-x", "models": ["m1"], "api_key": 12345,
     "base_url": "https://api.example.test/v1"},
    {"type": "runpod", "id": "a2-x", "models": ["m1"]},
    {"type": "runpod", "id": "a2-x", "models": ["m1"], "runpod_api_key": "k",
     "port": [8000]},
    {"type": "kaggle", "id": "a2-x", "models": 123},
    {"type": "kaggle", "id": "a2-x", "models": ["m1"], "worker_token": 12345},
    {"type": "kaggle", "id": "a2-x", "models": ["m1"], "gpu_hours": "abc"},
    {"type": "kaggle", "id": "a2-x", "models": ["m1"], "gpu_hours": -2},
    {"type": "kaggle", "id": "a2-x", "models": ["m1"], "kernel": "hanle/kite-worker"},
    {"type": "muse", "id": "a2-x", "models": 123},
    {"type": "muse", "id": "a2-x", "models": ["muse-spark-1.3-contributor"]},
    {"type": "muse", "id": "a2-x", "api_key": "ngan"},
    {"type": "muse", "id": "a2-x", "base_url": "https://khac.example/v1"},
    {"type": "muse", "id": "a2-x", "concurrency": "abc"},
])
def test_create_worker_bad_bodies_are_400_never_500(site, body):
    headers = signed_in(site)
    response = site["client"].post("/api/workers", headers=headers, json=body)
    assert response.status_code == 400, (body, response.text)
    assert isinstance(response.json().get("error"), str) and response.json()["error"]
    # Không worker nào được tạo dở từ body sai.
    ids = {w["id"] for w in site["client"].get("/api/workers").json()["workers"]}
    assert "a2-x" not in ids


def test_worker_write_bodies_must_be_json_objects(site):
    headers = signed_in(site)
    client = site["client"]
    for method, path in (("post", "/api/workers"), ("patch", "/api/workers/kaggle-han"),
                         ("post", "/api/providers/test")):
        bad = getattr(client, method)(path, headers={**headers, "Content-Type": "application/json"},
                                      content=b"{khong-phai-json")
        assert bad.status_code == 400, (method, path, bad.text)
        listed = getattr(client, method)(path, headers=headers, json=["khong-phai-object"])
        assert listed.status_code == 400, (method, path, listed.text)
        empty = getattr(client, method)(path, headers={**headers, "Content-Type": "application/json"},
                                        content=b"")
        assert empty.status_code == 400, (method, path, empty.text)


@pytest.mark.parametrize("changes", [
    {"owner": "x"},
    {"models": 123},
    {"models": "abc"},
    {"models": []},
    {"models": None},
    {"concurrency": "abc"},
    {"concurrency": [1]},
    {"enabled": "false"},
    {"label": 123},
    {"price_in": 1.0},          # worker pull không có price
    {"daily_cap": "abc"},
    {"daily_cap": [5]},
    {"concurrency": 2.5},
    {"gpu_hours": "abc"},
    {"gpu_hours": -1},
    {"idle_minutes": 3},        # dưới sàn 5 của launch
    {"kernel": 123},
    {"via": "khong-co"},
    {"api_key": 12345},
])
def test_patch_worker_bad_changes_are_400_never_500(site, changes):
    headers = signed_in(site)
    response = site["client"].patch("/api/workers/kaggle-han", headers=headers, json=changes)
    assert response.status_code == 400, (changes, response.text)


def test_patch_delete_worker_contract(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.patch("/api/workers/khong-co", headers=headers,
                        json={"label": "x"}).status_code == 404
    assert client.delete("/api/workers/khong-co", headers=headers).status_code == 404

    created = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "a2-del", "models": ["m1"],
        "base_url": "https://api.example.test/v1", "api_key": API_KEY})
    assert created.status_code == 200, created.text
    secret_file = site["path"] / "secrets" / "api_key_a2-del"
    assert secret_file.is_file()

    noop = client.patch("/api/workers/a2-del", headers=headers, json={})
    assert noop.status_code == 200 and noop.json()["fields"] == []

    removed = client.delete("/api/workers/a2-del", headers=headers)
    assert removed.status_code == 200, removed.text
    assert removed.json()["removed"] == "a2-del"
    assert removed.json()["secret_files_removed"] == ["api_key_a2-del"]
    assert not secret_file.exists()
    assert client.delete("/api/workers/a2-del", headers=headers).status_code == 404
    assert "a2-del" not in {w["id"] for w in client.get("/api/workers").json()["workers"]}


def test_create_muse_worker_key_returned_once_then_never(site):
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/workers", headers=headers,
                          json={"type": "muse", "id": "a2-muse", "label": "Meta A2"})
    assert created.status_code == 200, created.text
    body = created.json()
    key = body["api_key"]  # ngoại lệ đã ghi: khóa sidecar trả đúng 1 lần cho phiên tạo
    assert isinstance(key, str) and len(key) >= 24

    assert key not in client.get("/api/workers").text
    edited = client.patch("/api/workers/a2-muse", headers=headers, json={"label": "Meta A2b"})
    assert edited.status_code == 200 and key not in edited.text
    # Worker Muse không sửa được địa chỉ/giá/khóa ở PATCH.
    for changes in ({"base_url": "https://khac.example/v1"}, {"price_in": 1},
                    {"api_key": "x" * 32}, {"models": ["model-la"]}):
        refused = client.patch("/api/workers/a2-muse", headers=headers, json=changes)
        assert refused.status_code == 400, (changes, refused.text)
    ok_models = client.patch("/api/workers/a2-muse", headers=headers,
                             json={"models": ["muse-wonder-1.0"]})
    assert ok_models.status_code == 200, ok_models.text

    # Đường đọc khóa duy nhất còn lại là route key có phiên + audit không chứa khóa.
    key_read = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "a2-muse"})
    assert key_read.status_code == 200 and key_read.json()["api_key"] == key
    assert key_read.json()["configured"] is True
    assert key not in json.dumps(site["store"].audit_rows())


def test_kaggle_token_mint_redeem_and_reuse(site):
    headers = signed_in(site)
    client = site["client"]
    minted = client.post("/api/workers/kaggle/token", headers=headers)
    assert minted.status_code == 200, minted.text
    token = minted.json()["worker_token"]
    assert isinstance(token, str) and len(token) >= 24

    created = client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "a2-kaggle", "models": ["qwen3.6"], "worker_token": token})
    assert created.status_code == 200, created.text
    assert created.json()["worker_token"] == token  # trả 1 lần cho phiên tạo
    assert token not in client.get("/api/workers").text

    reuse = client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "a2-kaggle-2", "models": ["qwen3.6"], "worker_token": token})
    assert reuse.status_code == 400 and "token" in reuse.json()["error"]
    unminted = client.post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "a2-kaggle-3", "models": ["qwen3.6"],
        "worker_token": "token-chua-cap-0123456789"})
    assert unminted.status_code == 400


# ---------------------------------------------------------- providers/test
class _StubHandler(BaseHTTPRequestHandler):
    routes: dict = {}

    def _answer(self, method):
        status, payload = self.routes.get((method, self.path), (404, {"error": "no route"}))
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._answer("GET")

    def do_POST(self):
        self._answer("POST")

    def log_message(self, *args):
        pass


@pytest.fixture
def stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def test_providers_test_bad_inputs_are_probe_answers_not_500(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    cases = [
        ({}, "không thử được"),
        ({"type": "la"}, "không thử được"),
        ({"type": "openai"}, "base URL"),
        ({"type": "openai", "base_url": "ftp://x", "api_key": "k"}, "base URL"),
        ({"type": "openai", "base_url": "https://api.example.test/v1", "models": 123}, "models"),
        ({"type": "muse", "api_key": "k" * 32, "models": 123}, "models"),
        ({"type": "kaggle"}, "notebook"),
    ]
    for body, needle in cases:
        response = client.post("/api/providers/test", headers=headers, json=body)
        assert response.status_code == 200, (body, response.text)
        assert response.json()["ok"] is False and needle in response.json()["detail"], body

    # RunPod: client giả lập, không gọi mạng thật.
    import poc.kaggle_worker.pods as pods

    class FakePodClient:
        def __init__(self, key, session_factory=None):
            self.key = key

        async def get(self, pod_id):
            if not pod_id:
                raise pods.PodError("thiếu pod id")
            return {"id": pod_id, "status": "RUNNING", "cost": 0.5}

    monkeypatch.setattr(pods, "RunPodClient", FakePodClient)
    no_pod = client.post("/api/providers/test", headers=headers,
                         json={"type": "runpod", "runpod_api_key": "k"})
    assert no_pod.status_code == 200 and no_pod.json()["ok"] is False
    good = client.post("/api/providers/test", headers=headers,
                       json={"type": "runpod", "runpod_api_key": "k", "pod_id": "p1"})
    assert good.json() == {"ok": True, "detail": "pod p1 đang RUNNING",
                           "status": "RUNNING", "price_hour": 0.5}


def test_providers_test_openai_upstream_contract(site, stub):
    headers = signed_in(site)
    client = site["client"]
    base = stub + "/v1"

    _StubHandler.routes = {
        ("GET", "/v1/models"): (200, {"data": [{"id": "m1"}, {"id": "m2"}]}),
        ("POST", "/v1/chat/completions"): (200, {"usage": {"total_tokens": 2}}),
    }
    good = client.post("/api/providers/test", headers=headers, json={
        "type": "openai", "base_url": base, "api_key": API_KEY, "models": ["m1"]})
    assert good.status_code == 200, good.text
    assert good.json()["ok"] is True and good.json()["models"] == ["m1", "m2"]
    assert good.json()["model_ok"] is True and good.json()["usage_reported"] is True
    assert API_KEY not in good.text

    # Upstream echo khóa trong thân lỗi: detail phải bị che.
    _StubHandler.routes = {("GET", "/v1/models"): (401, {"error": f"bad key {API_KEY}"})}
    refused = client.post("/api/providers/test", headers=headers, json={
        "type": "openai", "base_url": base, "api_key": API_KEY})
    assert refused.status_code == 200 and refused.json()["ok"] is False
    assert "401" in refused.json()["detail"] and API_KEY not in refused.text

    # Upstream 200 nhưng thân không phải JSON / không phải object: đáp án probe, không 500.
    for payload in (b"<html>khong phai json</html>", b'["khong", "phai", "object"]'):
        _StubHandler.routes = {("GET", "/v1/models"): (200, payload)}
        broken = client.post("/api/providers/test", headers=headers, json={
            "type": "openai", "base_url": base, "api_key": API_KEY})
        assert broken.status_code == 200, broken.text
        assert broken.json()["ok"] is False and "không đọc được" in broken.json()["detail"]

    # Chat probe hỏng không hủy listing thành công.
    _StubHandler.routes = {
        ("GET", "/v1/models"): (200, {"data": [{"id": "m1"}]}),
        ("POST", "/v1/chat/completions"): (500, {"error": "boom"}),
    }
    listed = client.post("/api/providers/test", headers=headers, json={
        "type": "openai", "base_url": base, "api_key": API_KEY, "models": ["m1"]})
    assert listed.json()["ok"] is True and listed.json()["model_ok"] is False


def test_providers_test_muse_sidecar_states(site, stub):
    headers = signed_in(site)
    client = site["client"]
    base = stub + "/v1"
    key = "k" * 32

    no_key = client.post("/api/providers/test", headers=headers,
                         json={"type": "muse", "base_url": base})
    assert no_key.json()["ok"] is False and "chưa có khóa sidecar" in no_key.json()["detail"]

    _StubHandler.routes = {("GET", "/v1/models"): (401, {"error": "unauthorized"})}
    wrong = client.post("/api/providers/test", headers=headers,
                        json={"type": "muse", "base_url": base, "api_key": key})
    assert wrong.json()["ok"] is False and "key sai" in wrong.json()["detail"]
    assert key not in wrong.text

    _StubHandler.routes = {("GET", "/v1/models"): (200, {"data": []})}
    logged_out = client.post("/api/providers/test", headers=headers,
                             json={"type": "muse", "base_url": base, "api_key": key})
    assert logged_out.json()["ok"] is False
    assert "chưa đăng nhập Meta" in logged_out.json()["detail"]

    _StubHandler.routes = {
        ("GET", "/v1/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
        ("POST", "/v1/chat/completions"): (200, {"usage": {"total_tokens": 1}}),
    }
    good = client.post("/api/providers/test", headers=headers, json={
        "type": "muse", "base_url": base, "api_key": key, "models": ["muse-spark-1.3"]})
    assert good.json()["ok"] is True and good.json()["model_ok"] is True

    not_listed = client.post("/api/providers/test", headers=headers, json={
        "type": "muse", "base_url": base, "api_key": key, "models": ["muse-wonder-1.0"]})
    assert not_listed.json()["ok"] is True and not_listed.json()["model_ok"] is False
    assert "không có trong danh sách" in not_listed.json()["chat_detail"]

    _StubHandler.routes = {("GET", "/v1/models"): (200, b"khong phai json")}
    broken = client.post("/api/providers/test", headers=headers,
                         json={"type": "muse", "base_url": base, "api_key": key})
    assert broken.json()["ok"] is False and "không đọc được" in broken.json()["detail"]

    down = client.post("/api/providers/test", headers=headers, json={
        "type": "muse", "base_url": "http://127.0.0.1:1/v1", "api_key": key})
    assert down.json()["ok"] is False and "sidecar chưa chạy" in down.json()["detail"]


# ==================================================================== MUSE
def test_muse_routes_empty_state_contract(site):
    """Máy mới: chưa binary/chưa config/chưa worker — mọi route Muse trả
    trạng thái rỗng dùng được hoặc 409 có lý do, không route nào 500."""
    headers = signed_in(site)
    client = site["client"]

    status = client.get("/api/workers/muse/sidecar")
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["installed"] is False and body["running"] is False
    assert body["config_exists"] is False and body["pid"] is None
    assert isinstance(body["pinned_version"], str) and body["pinned_version"]
    assert body["base_url"] == "http://127.0.0.1:8317/v1"

    key = client.get("/api/workers/muse/sidecar/key")
    assert key.status_code == 200
    assert key.json() == {"api_key": None, "base_url": "http://127.0.0.1:8317/v1",
                          "configured": False}
    unknown = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "khong-co"})
    assert unknown.status_code == 409

    for payload in ({}, {"worker_id": 123}):
        started = client.post("/api/workers/muse/sidecar/start", headers=headers, json=payload)
        assert started.status_code == 409, (payload, started.text)
    # Body không phải object JSON / JSON hỏng → 400 (hợp đồng _json_body:
    # body rác không được lặng lẽ thành {} rồi khởi động sidecar).
    started_list = client.post("/api/workers/muse/sidecar/start",
                               headers=headers, json=["khong-phai-object"])
    assert started_list.status_code == 400, started_list.text
    assert started_list.json()["error"] == "body phải là một object JSON"
    started_raw = client.post("/api/workers/muse/sidecar/start",
                              headers={**headers, "Content-Type": "application/json"},
                              content=b"{hong")
    assert started_raw.status_code == 400, started_raw.text
    assert started_raw.json()["error"] == "body phải là JSON"

    stopped = client.post("/api/workers/muse/sidecar/stop", headers=headers)
    assert stopped.status_code == 200 and stopped.json()["running"] is False

    login = client.post("/api/workers/muse/login", headers=headers)
    assert login.status_code == 409, login.text  # chưa cài binary
    assert isinstance(login.json()["error"], str) and login.json()["error"]

    state = client.get("/api/workers/muse/login")
    assert state.status_code == 200 and isinstance(state.json().get("state"), str)

    health = client.get("/api/workers/muse/health")
    assert health.status_code == 200, health.text
    assert health.json()["ok"] is False and health.json()["logged_in"] is False
    assert "chưa có cấu hình" in health.json()["detail"]

    presets = client.get("/api/workers/presets")
    assert presets.status_code == 200
    meta = next(p for p in presets.json()["presets"] if p["brand"] == "meta")
    model_ids = [m["id"] if isinstance(m, dict) else m for m in meta["models"]]
    assert "muse-spark-1.3" in model_ids
    assert not any(str(m).endswith("-contributor") for m in model_ids)


# =================================================================== BENCH
def test_bench_endpoints_require_auth(tmp_path):
    ops = BenchOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)

    def refuse(request):
        raise HTTPException(401, "cần đăng nhập")

    app = FastAPI()
    app.include_router(create_bench_router(ctx, refuse, lambda *args: None))
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get("/api/bench/sets").status_code == 401
    assert client.get("/api/bench/sets/kite").status_code == 401
    assert client.get("/api/bench/runs").status_code == 401
    assert client.get("/api/bench/levels").status_code == 401
    assert client.post("/api/bench/sets", data={}).status_code == 401
    assert client.post("/api/bench/sets/kite/run", json={}).status_code == 401
    assert client.post("/api/bench/sets/x/checkout", json={}).status_code == 401


def test_bench_create_bad_inputs_are_400_never_500(bench_site):
    client = bench_site["client"]

    def upload(name, data, **form):
        if isinstance(data, str):
            data = data.encode()
        return client.post("/api/bench/sets",
                           files={"file": (name, io.BytesIO(data), "application/octet-stream")},
                           data=form)

    assert client.post("/api/bench/sets", data={}).status_code == 400
    both = client.post("/api/bench/sets",
                       files={"file": ("a.json", io.BytesIO(b"[]"), "application/json")},
                       data={"link": "https://example.test/a.json"})
    assert both.status_code == 400
    assert client.post("/api/bench/sets", data={"link": "ftp://x/a.json"}).status_code == 400
    assert upload("a.txt", b"xin chao").status_code == 400
    assert upload("a.json", b"{hong").status_code == 400
    assert upload("a.json", b"[]").status_code == 400
    assert upload("a.md", "# khong co muc nao\n").status_code == 400
    assert upload("a.md", b"\xff\xfe khong utf8").status_code == 400
    assert upload("a.json", json.dumps(V1_TASKS).encode(), agent_timeout="0").status_code == 400
    inf = upload("a.json", json.dumps(V1_TASKS).encode(), agent_timeout="inf")
    assert inf.status_code == 400 and "agent_timeout" in inf.text
    # Số không phải số: chuẩn FastAPI 422 (đã có test ghim ở nơi khác), tuyệt đối không 500.
    assert upload("a.json", json.dumps(V1_TASKS).encode(),
                  agent_timeout="abc").status_code == 422


def test_bench_create_happy_schema_and_task_count_loaded(bench_site):
    client = bench_site["client"]
    created = client.post("/api/bench/sets",
                          files={"file": ("bo-a2.json", io.BytesIO(json.dumps(V1_TASKS).encode()),
                                          "application/json")},
                          data={"name": "Bộ A2"})
    assert created.status_code == 201, created.text
    entry = created.json()
    assert entry["task_count"] == 2 and entry["imported"] == 2
    assert entry["task_count_loaded"] == 2 and entry["source_total"] == 2
    assert entry["status"] == "ready" and entry["task_ids"] == ["a2-task-1", "a2-task-2"]
    assert isinstance(entry["id"], str) and entry["kind"] == "custom"

    listed = {s["id"]: s for s in client.get("/api/bench/sets").json()["sets"]}
    assert listed[entry["id"]]["task_count_loaded"] == 2

    detail = client.get(f"/api/bench/sets/{entry['id']}")
    assert detail.status_code == 200
    tasks = detail.json()["tasks"]
    assert [t["id"] for t in tasks] == ["a2-task-1", "a2-task-2"]
    assert all(t["ok"] is True for t in tasks)

    # Trùng tên bộ: xung đột trạng thái 409 nêu tên bộ (Pha 3 Việc 5-B,
    # bench_api.py) — không còn hậu tố id lặng lẽ tạo bộ thứ hai cùng tên.
    other_tasks = [{**t, "id": t["id"] + "-b"} for t in V1_TASKS]
    again = client.post("/api/bench/sets",
                        files={"file": ("bo-a2.json", io.BytesIO(json.dumps(other_tasks).encode()),
                                        "application/json")},
                        data={"name": "Bộ A2"})
    assert again.status_code == 409, again.text
    assert "Bộ A2" in again.text
    listed_after = {s["id"]: s for s in client.get("/api/bench/sets").json()["sets"]}
    assert [s for s in listed_after.values() if s["name"] == "Bộ A2"] == [
        listed_after[entry["id"]]]

    # Nhập lại đúng task id đã có trên đĩa: từ chối, không ghi đè, và lý do
    # không lộ đường dẫn tuyệt đối của máy chủ.
    reimport = client.post("/api/bench/sets",
                           files={"file": ("bo-a2.json", io.BytesIO(json.dumps(V1_TASKS).encode()),
                                           "application/json")},
                           data={"name": "Bộ A2 nữa"})
    assert reimport.status_code == 400, reimport.text
    assert str(bench_site["path"]) not in reimport.text

    assert client.get("/api/bench/sets/khong-co").status_code == 404


def test_bench_create_partial_and_pending_loaded_counts(bench_site):
    client = bench_site["client"]
    partial_tasks = [V1_TASKS[0], {**V1_TASKS[1], "id": "a2-bad", "axes": ["Không phải trục"]}]
    partial = client.post("/api/bench/sets",
                          files={"file": ("p.json", io.BytesIO(json.dumps(partial_tasks).encode()),
                                          "application/json")},
                          data={"name": "Bộ partial"})
    assert partial.status_code == 201, partial.text
    assert partial.json()["status"] == "partial"
    assert partial.json()["task_count_loaded"] == 1 and partial.json()["source_total"] == 2
    assert partial.json()["skipped"] and partial.json()["skipped"][0]["reason"]

    swe = [{"instance_id": "repo__x-1", "repo": "repo/x", "base_commit": "abc",
            "problem_statement": "sửa lỗi", "test_patch": "", "FAIL_TO_PASS": ["t1"]}]
    pending = client.post("/api/bench/sets",
                          files={"file": ("swe.json", io.BytesIO(json.dumps(swe).encode()),
                                          "application/json")},
                          data={"name": "Bộ SWE"})
    assert pending.status_code == 201, pending.text
    assert pending.json()["status"] == "pending_checkout"
    assert pending.json()["task_count_loaded"] == 0 and pending.json()["source_total"] == 1

    set_id = pending.json()["id"]
    run = client.post(f"/api/bench/sets/{set_id}/run", json={})
    assert run.status_code == 409 and "repo_checkout" in run.text
    assert client.post(f"/api/bench/sets/{set_id}/checkout",
                       json={"repo_checkout": ""}).status_code == 400
    assert client.post(f"/api/bench/sets/{set_id}/checkout",
                       json={"repo_checkout": "/khong/co/thu/muc"}).status_code == 400
    assert client.post("/api/bench/sets/khong-co/checkout",
                       json={"repo_checkout": "/tmp"}).status_code == 404
    ready = client.post(f"/api/bench/sets/{partial.json()['id']}/checkout",
                        json={"repo_checkout": "/tmp"})
    assert ready.status_code == 409 and "pending_checkout" in ready.text


def test_bench_run_gates_409_with_exact_reasons(bench_site):
    client, ops, state = bench_site["client"], bench_site["ops"], bench_site["path"]

    assert client.post("/api/bench/sets/khong-co/run", json={}).status_code == 404

    # Bài invalid (thiếu trục chính): 409 nêu đúng bài, không gọi bench_start.
    _write_tagged_task(state, "ok-1", "bo-gate", axis="Suy luận")
    _write_tagged_task(state, "bad-1", "bo-gate", axis=None)
    _add_custom_set(state, "bo-gate", ["ok-1", "bad-1"])
    invalid = client.post("/api/bench/sets/bo-gate/run", json={})
    assert invalid.status_code == 409 and "bad-1" in invalid.text
    assert "không đạt chuẩn v2" in invalid.text
    assert not _bench_start_calls(ops)

    # Thư mục bài còn files/ nhưng mất task.yaml: cổng thư mục hỏng.
    _write_tagged_task(state, "ok-2", "bo-hong", axis="Suy luận")
    _add_custom_set(state, "bo-hong", ["ok-2"])
    broken_dir = state / "bench-tasks" / "hong-1" / "files"
    broken_dir.mkdir(parents=True)
    (broken_dir / "x.txt").write_text("x", encoding="utf-8")
    broken = client.post("/api/bench/sets/bo-hong/run", json={})
    assert broken.status_code == 409 and "hong-1" in broken.text
    assert "thư mục bài bench hỏng" in broken.text
    shutil.rmtree(state / "bench-tasks" / "hong-1")

    # Bộ 0 bài chạy được: lý do theo bộ (SWE riêng, bộ thường riêng).
    swe_zero = client.post("/api/bench/sets/swe-bench/run", json={})
    assert swe_zero.status_code == 409 and "SWE-bench" in swe_zero.text
    tb_zero = client.post("/api/bench/sets/terminal-bench/run", json={})
    assert tb_zero.status_code == 409 and "chưa có bài nào chạy được" in tb_zero.text

    # Task đang LEASED giữ worker: bench không đo cùng lúc.
    db_path = state / "scheduler.sqlite3"
    with SQLiteSchedulerStore(db_path):
        pass
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks (task_id, role, repo_head, branch, payload_json,"
            " estimated_gpu_seconds, priority, created_at, state)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("chat-a2-leased", "coding", "abc1234", "main",
             json.dumps({"goal": "Sửa lỗi"}), 60, 1, NOW, "LEASED"))
    ops.db_path = db_path
    leased = client.post("/api/bench/sets/kite/run", json={})
    assert leased.status_code == 409 and "chat-a2-leased" in leased.text
    assert "đang có task chạy" in leased.text
    ops.db_path = None
    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM tasks")

    # Đang có lần đo chạy (khóa bench): 409 nêu nhãn.
    from poc.kaggle_worker import bench as bench_mod

    lock = bench_mod.acquire_lock(state, label="dang-do-a2", out=state / "bench" / "dang-do-a2")
    try:
        running = client.post("/api/bench/sets/kite/run", json={})
        assert running.status_code == 409 and "dang-do-a2" in running.text
    finally:
        bench_mod.release_lock(lock)

    # bench_start từ chối bằng KiteToolError: 409 nguyên văn lý do.
    ops.start_error = KiteToolError("chưa có worker nào sẵn sàng phục vụ model qwen3.6")
    refused = client.post("/api/bench/sets/kite/run", json={})
    assert refused.status_code == 409
    assert "chưa có worker nào sẵn sàng" in refused.text
    ops.start_error = None

    # Body sai kiểu: 422 chuẩn pydantic, không 500. JSON hỏng cú pháp: 400
    # (A10 — json_invalid là lỗi cú pháp, không phải lệch schema).
    assert client.post("/api/bench/sets/kite/run", json={"worker": 123}).status_code == 422
    assert client.post("/api/bench/sets/kite/run",
                       content=b"{hong",
                       headers={"Content-Type": "application/json"}).status_code == 400

    # Đường hạnh phúc: 200 + nhãn được ghi, ops nhận đúng suites lead cho bộ Kite.
    started = client.post("/api/bench/sets/kite/run", json={"worker": "kaggle-han"})
    assert started.status_code == 200, started.text
    assert started.json()["set_id"] == "kite" and started.json()["suites"] == "lead"
    assert started.json()["label_recorded"] is True


def test_bench_run_without_bench_start_is_501(tmp_path):
    class NoBenchOps:
        db_path = None

        async def logged(self, tool, method, *args, **kwargs):  # pragma: no cover
            return await method(*args, **kwargs)

    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: NoBenchOps())
    app = FastAPI()
    app.include_router(create_bench_router(
        ctx, lambda request: SimpleNamespace(id="han"), lambda *args: None))
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 501 and "bench_start" in response.text


def test_bench_runs_and_levels_schema(bench_site):
    client = bench_site["client"]
    runs = client.get("/api/bench/runs")
    assert runs.status_code == 200
    assert isinstance(runs.json()["runs"], list) and isinstance(runs.json()["official"], dict)

    levels = client.get("/api/bench/levels")
    assert levels.status_code == 200
    body = levels.json()
    assert isinstance(body["criteria_version"], str) and body["criteria_version"]
    assert len(body["levels"]) == 5 and len(body["axes"]) == 8
    assert isinstance(body["min_tasks_per_axis"], int)


# ================================================================= MONITOR
def _raw_service(**overrides):
    row = {"id": "gateway", "status": "ok", "latency_ms": 12.5, "uptime_ms": None,
           "uptime_note": "ghi chú uptime riêng", "last_error": None,
           "detail": "chạy; 2/2 worker sống"}
    row.update(overrides)
    return row


def test_normalize_service_detail_is_cause_matrix():
    healthy = normalize_service(_raw_service())
    assert healthy["status"] == "healthy" and healthy["detail"] == "chạy; 2/2 worker sống"
    assert healthy["uptime_note"] == "ghi chú uptime riêng"
    assert healthy["detail"] != healthy["uptime_note"]

    # Node lỗi có last_error: detail = nguyên nhân đó, last_error là chuỗi.
    down = normalize_service(_raw_service(
        status="down", detail="", last_error={"at": "2026-12-03T00:00:00", "message": "cổng đóng"}))
    assert down["status"] == "error" and down["detail"] == "cổng đóng"
    assert down["last_error"] == "cổng đóng" and down["uptime_note"] == "ghi chú uptime riêng"

    # Node lỗi KHÔNG có last_error: vẫn phải có detail nguyên nhân, không trống,
    # không mượn uptime_note.
    bare = normalize_service(_raw_service(status="down", detail="", last_error=None))
    assert bare["status"] == "error" and bare["detail"] and bare["detail"].strip()
    assert bare["detail"] != bare["uptime_note"] and bare["last_error"] is None

    # detail toàn khoảng trắng + message rỗng: coi như không có, vẫn có nguyên nhân.
    blank = normalize_service(_raw_service(
        status="down", detail="   ", last_error={"message": "  "}))
    assert blank["detail"] and blank["detail"].strip() and blank["last_error"] is None

    # not_configured → off (đã biết nguyên nhân), detail nói rõ chưa cấu hình.
    off = normalize_service(_raw_service(status="not_configured", detail="", last_error=None))
    assert off["status"] == "off" and "chưa được cấu hình" in off["detail"]
    off_cause = normalize_service(_raw_service(
        status="not_configured", detail="chưa có worker Kaggle nào", last_error=None))
    assert off_cause["status"] == "off" and off_cause["detail"] == "chưa có worker Kaggle nào"

    unknown = normalize_service(_raw_service(status="unknown", detail="", last_error=None))
    assert unknown["status"] == "unknown" and unknown["detail"]

    # Khỏe mà đầu đo không ghi detail: detail None (câu uptime không phải detail).
    quiet = normalize_service(_raw_service(detail="", last_error=None))
    assert quiet["status"] == "healthy" and quiet["detail"] is None

    # Kiểu số: uptime_ms → uptime_seconds; bool không phải số đo.
    measured = normalize_service(_raw_service(uptime_ms=3723500, latency_ms=True))
    assert measured["uptime_seconds"] == 3723.5 and measured["latency_ms"] is None
    assert normalize_service(_raw_service(uptime_ms=True))["uptime_seconds"] is None

    # id FE + last_error chuỗi đi thẳng.
    browser = normalize_service(_raw_service(id="kaggle_browser", last_error="lỗi cũ"))
    assert browser["id"] == "kaggle-browser" and browser["last_error"] == "lỗi cũ"


def test_monitor_services_endpoint_contract(tmp_path):
    from tests.poc.kaggle_worker.test_monitor_page import _make_site, _raw_temporal_down, signed_in as monitor_signed_in

    probes = Probes(
        pg_uptime=lambda ctx: PgProbe(
            ok=False, error="127.0.0.1:5432/postgres: OperationalError: connection refused"),
        run=lambda cmd, t: (2, "postgres:5432 - no response"),
        browser_missing=lambda: "Chromium của Playwright")
    site = _make_site(tmp_path, probes=probes, raw=_raw_temporal_down(tmp_path))
    client = site["client"]
    assert client.get("/api/monitor/services").status_code == 401

    monitor_signed_in(site)
    response = client.get("/api/monitor/services")
    assert response.status_code == 200, response.text
    payload = response.json()
    services = payload["services"]
    assert [s["id"] for s in services] == list(FE_SERVICE_IDS)
    assert isinstance(payload["edges"], list) and len(payload["edges"]) == 18
    for service in services:
        assert set(service) == {"id", "status", "latency_ms", "uptime_seconds",
                                "uptime_note", "last_error", "detail"}
        assert service["status"] in NORMALIZED_STATUSES
        assert service["last_error"] is None or isinstance(service["last_error"], str)
        if service["status"] in ("error", "off", "unknown"):
            assert service["detail"] and service["detail"].strip(), service
            assert service["detail"] != service["uptime_note"], service

    temporal = next(s for s in services if s["id"] == "temporal")
    assert temporal["status"] == "error" and temporal["detail"]

    for secret in ("KGAT_secret", "sk-or-secret", "rp-secret", "vllm-secret", "secrets/"):
        assert secret not in response.text
