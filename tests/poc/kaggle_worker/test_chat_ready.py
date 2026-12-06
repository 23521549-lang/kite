"""Ngữ nghĩa "chat sẵn sàng" (V1-3, sửa Kite vòng 3 — Việc 1).

``GET /api/chat/info`` phải nói đúng chat có bắt đầu được không và vì sao
chưa: chưa có worker phục vụ model (``no_worker``) khác với gateway chưa nạp
cấu hình worker (``gateway_pending``), gateway không trả lời
(``gateway_down``) và thư mục chat chưa dựng được (``chat_setup_failed``).
Khi worker đầu tiên đã được gateway nạp, thư mục chat legacy
(``~/kite-chat/opencode.json``) phải tự được dựng — không chờ khởi động lại
dịch vụ OpenCode — để trạng thái tự chuyển sang sẵn sàng qua vòng poll của FE.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import (  # noqa: E402
    GatewayDown,
    WebContext,
    _ensure_legacy_chat_files,
    create_app,
)
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "correct horse battery staple"
NOW = 1_795_400_000.0


class FakeOps:
    def __init__(self, tmp_path: Path):
        self._db_path = tmp_path / "scheduler.sqlite3"

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    async def list_tasks(self, limit=10):
        return []


class FakeGateway:
    """Gateway theo chế độ: đã nạp worker / chưa nạp / sập / trả lời lạ."""

    def __init__(self, mode: str = "loaded"):
        self.mode = mode

    async def __call__(self, method, path, body):
        if self.mode == "down":
            raise GatewayDown("ConnectionRefused")
        if path == "/status":
            if self.mode == "loaded":
                return {"workers": [{"worker_id": "kaggle-han", "alive": True,
                                     "models": ["qwen3.6", "gemma4-26b"]}],
                        "queued_jobs": 0, "running_jobs": 0}
            if self.mode == "pending":
                return {"workers": [], "queued_jobs": 0, "running_jobs": 0}
            if self.mode == "other":
                return {"workers": [{"worker_id": "worker-khac", "alive": True,
                                     "models": ["qwen3.6"]}],
                        "queued_jobs": 0, "running_jobs": 0}
            if self.mode == "junk":
                # Danh sách worker có mặt nhưng mọi mục đều hỏng: không mục
                # nào khẳng định được worker đã nạp.
                return {"workers": ["x", {"nope": 1}, {"worker_id": ""}, 42, None],
                        "queued_jobs": 0, "running_jobs": 0}
            if self.mode == "http500":
                # Gateway trả lỗi HTTP: closure gateway ném ValueError.
                raise ValueError("gateway HTTP 500")
            if self.mode == "null":
                return None
            if self.mode == "list":
                return ["weird"]
            if self.mode == "workers_str":
                return {"workers": "kaggle-han"}
            return {"ok": True}          # "unknown": không có danh sách worker
        return {"ok": True}


def dead_port() -> int:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


def make_site(tmp_path: Path, *, with_worker: bool = True, gateway_mode: str = "loaded",
              chat_dir: Path | None = None, no_chat_dir: bool = False,
              disabled_worker: bool = False):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    if not with_worker:
        raw["providers"] = []
    if disabled_worker:
        raw["providers"][0]["enabled"] = False
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    gateway = FakeGateway(gateway_mode)
    ctx = WebContext(config_path, store, sealer,
                     ops_factory=lambda _config: FakeOps(tmp_path), gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05,
                     chat_dir=None if no_chat_dir else (
                         chat_dir if chat_dir is not None else tmp_path / "kite-chat"))
    ctx.opencode_locator = lambda: (f"http://127.0.0.1:{dead_port()}", None)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "gateway": gateway, "clock": clock,
            "path": tmp_path, "config": config_path}


def signed_in(site) -> dict:
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post("/api/auth/login",
                                   json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def info(site) -> dict:
    response = site["client"].get("/api/chat/info")
    assert response.status_code == 200, response.text
    return response.json()


def poll_info(site, predicate, timeout: float = 12.0) -> dict:
    """Poll như FE (cache 3s + stale-while-revalidate) tới khi predicate đúng."""
    deadline = time.time() + timeout
    last = info(site)
    while not predicate(last) and time.time() < deadline:
        time.sleep(0.3)
        last = info(site)
    return last


def test_no_worker_reason_is_no_worker(tmp_path):
    site = make_site(tmp_path, with_worker=False)
    signed_in(site)
    report = info(site)
    assert report["ready"] is False
    assert report["reason"] == "no_worker"
    assert report["has_model"] is False
    assert not (tmp_path / "kite-chat" / "opencode.json").exists()


def test_first_worker_heals_chat_setup_and_becomes_ready(tmp_path):
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    signed_in(site)
    report = info(site)
    assert report["ready"] is True, report
    assert report["reason"] is None
    assert report["has_model"] is True
    assert report["gateway_loaded"] is True
    # OpenCode không nghe cổng vẫn tách riêng: ready là "chat bắt đầu được",
    # reachable là máy chủ chat có trả lời không (FE ghép hai cờ).
    assert report["opencode"]["reachable"] is False
    chat = tmp_path / "kite-chat"
    written = json.loads((chat / "opencode.json").read_text(encoding="utf-8"))
    assert set(written["provider"]["kite"]["models"]) == {"qwen3.6", "gemma4-26b"}
    assert (chat / "AGENTS.md").is_file()
    assert (chat / ".git").exists()


def test_gateway_pending_blocks_ready_but_heals_setup(tmp_path):
    site = make_site(tmp_path, with_worker=True, gateway_mode="pending")
    signed_in(site)
    report = info(site)
    assert report["ready"] is False
    assert report["reason"] == "gateway_pending"
    assert report["has_model"] is True
    assert report["gateway_loaded"] is False
    # Setup đã dựng sẵn: gateway nạp xong là ready tự bật, không chờ bước khác.
    assert (tmp_path / "kite-chat" / "opencode.json").is_file()


def test_gateway_down_blocks_ready_with_reason(tmp_path):
    site = make_site(tmp_path, with_worker=True, gateway_mode="down")
    signed_in(site)
    report = info(site)
    assert report["ready"] is False
    assert report["reason"] == "gateway_down"
    assert report["gateway_loaded"] is None


def test_pending_to_loaded_transition_flips_ready(tmp_path):
    site = make_site(tmp_path, with_worker=True, gateway_mode="pending")
    signed_in(site)
    assert info(site)["reason"] == "gateway_pending"
    site["gateway"].mode = "loaded"          # gateway khởi động lại, nạp worker
    report = poll_info(site, lambda r: r["ready"] is True)
    assert report["ready"] is True, report
    assert report["reason"] is None


def test_stale_opencode_json_is_refreshed_preserving_command(tmp_path):
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    custom_command = ["kite", "--config", "/x/config.yaml", "mcp", "serve",
                      "--lead-model", "qwen3.6", "--chat-dir", str(chat),
                      "--allow-root", "/custom/root"]
    (chat / "opencode.json").write_text(json.dumps({
        "model": "kite/qwen3.6",
        "provider": {"kite": {"models": {"model-cu": {}}}},
        "mcp": {"kite": {"type": "local", "command": custom_command, "enabled": True}},
    }), encoding="utf-8")
    (chat / "AGENTS.md").write_text("cu\n", encoding="utf-8")
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert report["ready"] is True, report
    written = json.loads((chat / "opencode.json").read_text(encoding="utf-8"))
    assert set(written["provider"]["kite"]["models"]) == {"qwen3.6", "gemma4-26b"}
    # Lệnh MCP người dùng đã đặt (allow-root riêng) không bị ghi đè mất.
    assert written["mcp"]["kite"]["command"] == custom_command


def test_removing_last_worker_flips_ready_back_to_no_worker(tmp_path):
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    signed_in(site)
    assert info(site)["ready"] is True
    raw = json.loads(site["config"].read_text(encoding="utf-8"))
    raw["providers"] = []
    site["config"].write_text(json.dumps(raw))
    bumped = time.time() + 2
    os.utime(site["config"], (bumped, bumped))
    report = poll_info(site, lambda r: r.get("reason") == "no_worker")
    assert report["ready"] is False, report
    assert report["reason"] == "no_worker"
    assert report["has_model"] is False


def test_legacy_session_create_without_worker_says_add_worker(tmp_path):
    site = make_site(tmp_path, with_worker=False)
    headers = signed_in(site)
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "worker" in response.text


def test_kite_session_create_without_worker_is_409_and_creates_nothing(tmp_path):
    """V1-9: gọi thẳng API tạo phiên Kite khi chưa có worker phải 409 đúng
    lý do (thêm worker), không 500, và không để lại phiên/thư mục nào."""
    site = make_site(tmp_path, with_worker=False)
    headers = signed_in(site)
    for body in ({}, {"title": "tan cong"}, {"environment_id": "default", "kind": "chat"}):
        response = site["client"].post("/api/chat/sessions", headers=headers, json=body)
        assert response.status_code == 409, (body, response.text)
        assert "worker" in response.text, (body, response.text)
    listed = site["client"].get("/api/chat/sessions")
    assert listed.status_code == 200, listed.text
    assert listed.json()["sessions"] == []
    sessions_dir = site["ctx"].state_dir / "chat-sessions"
    assert not sessions_dir.exists() or list(sessions_dir.iterdir()) == []


def test_direct_api_attacks_without_worker_never_500(tmp_path):
    """V1-9: mọi đường gọi thẳng API quanh phiên/gửi tin khi chat chưa sẵn
    sàng đều bị từ chối đúng mã (400/403/404/409), không đường nào 500 và
    không đường nào tạo được phiên. Prompt tới OpenCode đã chết cổng là
    502 (cổng máy chủ chat), vẫn không phải 500."""
    site = make_site(tmp_path, with_worker=False)
    headers = signed_in(site)
    fake = "a" * 32
    cases = [
        ("POST", "/api/chat/sessions", {"kind": "bogus"}, 400),
        ("POST", "/api/chat/sessions", {"environment_id": "bogus-xyz"}, 404),
        ("POST", "/api/opencode/api/session", {"kite_session_id": fake}, 404),
        ("POST", "/api/opencode/api/session", {"kite_session_id": "../evil"}, 400),
        ("POST", "/api/opencode/api/session", {"evil_field": 1}, 400),
        ("POST", f"/api/chat/sessions/{fake}/prompt", {"text": "hi"}, 404),
        ("POST", "/api/opencode/api/session/ses_fake123/prompt", {"text": "hi", "evil": 1}, 400),
        ("POST", f"/api/chat/sessions/{fake}/move", {"to_env": "default"}, 404),
        ("POST", f"/api/chat/sessions/{fake}/archive", {}, 404),
        ("DELETE", f"/api/chat/sessions/{fake}", None, 404),
        ("POST", f"/api/chat/sessions/{fake}/lead-agent", {"worker_id": "nope"}, 404),
        ("POST", f"/api/chat/sessions/{fake}/stop", {}, 404),
    ]
    for method, path, body, want in cases:
        response = site["client"].request(method, path, headers=headers, json=body)
        assert response.status_code == want, (method, path, response.status_code, response.text)
        assert response.status_code != 500
    # Prompt qua proxy khi chat chưa sẵn sàng: 409 đúng lý do (chưa có
    # worker) — cổng sẵn sàng chặn trước khi chạm OpenCode (V1-9b).
    response = site["client"].post("/api/opencode/api/session/ses_fake123/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "worker" in response.text
    # Thiếu/sai CSRF: 403, không lách được khóa bằng cách bỏ header.
    for bad_headers in ({}, {"X-CSRF-Token": "wrong-token"}):
        response = site["client"].post("/api/chat/sessions", headers=bad_headers, json={})
        assert response.status_code == 403, response.text
    listed = site["client"].get("/api/chat/sessions")
    assert listed.json()["sessions"] == []


class OpenCodeStub(BaseHTTPRequestHandler):
    seen: list = []

    def _answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/info":
            return self._answer(200, {"version": "2.4.0"})
        return self._answer(200, {"data": []})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        self.seen.append((self.path, body))
        return self._answer(200, {"data": {"id": "ses_1", "echo": json.loads(body or "{}")}})

    def log_message(self, *args):
        pass


def test_legacy_session_create_heals_setup_when_worker_ready(tmp_path):
    OpenCodeStub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
        site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", None)
        headers = signed_in(site)
        assert not (tmp_path / "kite-chat" / "opencode.json").exists()
        response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
        assert response.status_code == 200, response.text
        assert (tmp_path / "kite-chat" / "opencode.json").is_file()
        assert response.json()["data"]["echo"] == {
            "location": {"directory": str(tmp_path / "kite-chat")}}
    finally:
        server.shutdown()


# ---------------------------------------------------------------- V1-9b: cổng sẵn sàng cho API gọi thẳng
def _remove_workers(site) -> None:
    raw = json.loads(site["config"].read_text(encoding="utf-8"))
    raw["providers"] = []
    site["config"].write_text(json.dumps(raw), encoding="utf-8")
    stamp = time.time() + 5
    os.utime(site["config"], (stamp, stamp))


def _create_session(site, headers) -> str:
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 200, response.text
    return response.json()["kite_session_id"]


def test_create_session_gateway_pending_is_409_with_reason(tmp_path):
    """V1-9b: worker đã tạo nhưng gateway chưa nạp (gateway_pending) thì
    gọi thẳng API tạo phiên phải 409 đúng lý do gateway, không tạo phiên
    mồ côi không chat được."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="pending")
    headers = signed_in(site)
    assert poll_info(site, lambda r: r["reason"] == "gateway_pending")["reason"] == "gateway_pending"
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "gateway" in response.text.lower(), response.text
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "gateway" in response.text.lower(), response.text
    listed = site["client"].get("/api/chat/sessions")
    assert listed.json()["sessions"] == []


def test_create_session_gateway_down_is_409_with_reason(tmp_path):
    """V1-9b: gateway không trả lời (gateway_down) thì tạo phiên 409,
    không 500 và không 502 lạc lý do."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="down")
    headers = signed_in(site)
    assert poll_info(site, lambda r: r["reason"] == "gateway_down")["reason"] == "gateway_down"
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "gateway" in response.text.lower(), response.text
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    listed = site["client"].get("/api/chat/sessions")
    assert listed.json()["sessions"] == []


def test_create_session_config_error_is_409_not_500(tmp_path):
    """V1-9b: config hỏng (config_error) thì tạo phiên/gửi tin 409 đúng
    lý do cấu hình — không 500, không 400 lạc nghĩa (lỗi không do request)."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    site["config"].write_text("{hong", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(site["config"], (stamp, stamp))
    assert poll_info(site, lambda r: r["reason"] == "config_error")["reason"] == "config_error"
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "cấu hình" in response.text, response.text
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    # Đọc danh sách phiên khi config hỏng: store cần config nên degraded
    # 400 rõ lý do ("cannot read config") — chấp nhận được, miễn không
    # 500 và không phiên nào được tạo (kiểm thẳng ở store).
    listed = site["client"].get("/api/chat/sessions")
    assert listed.status_code in (200, 400), listed.text
    with SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3") as store:
        assert store.list_chat_sessions() == []


def test_prompt_existing_session_blocked_when_not_ready(tmp_path):
    """V1-9b: phiên tạo lúc sẵn sàng, sau đó chat mất sẵn sàng (pending ->
    down -> xóa worker) thì gửi tin qua cả hai đường (chat_api prompt +
    proxy prompt + tạo OC session cho phiên cũ) đều 409 đúng lý do từng
    trạng thái; đọc lịch sử vẫn được (không 500)."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    sid = _create_session(site, headers)

    site["gateway"].mode = "pending"
    response = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "gateway" in response.text.lower(), response.text
    response = site["client"].post("/api/opencode/api/session/ses_1/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    response = site["client"].post("/api/opencode/api/session", headers=headers,
                                    json={"kite_session_id": sid})
    assert response.status_code == 409, response.text

    site["gateway"].mode = "down"
    response = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "gateway" in response.text.lower(), response.text

    site["gateway"].mode = "loaded"
    _remove_workers(site)
    response = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "worker" in response.text, response.text
    response = site["client"].post("/api/opencode/api/session/ses_1/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "worker" in response.text, response.text

    # Đọc lịch sử khi chưa sẵn sàng: OpenCode cổng chết -> 502 đúng nghĩa
    # (hoặc 200 rỗng), không bao giờ 500.
    response = site["client"].get(f"/api/chat/sessions/{sid}/messages")
    assert response.status_code in (200, 502), response.text


def test_plan_create_race_single_winner_single_schedule(tmp_path):
    """V1-9b: hai tab cùng tạo kế hoạch một tên: đúng một 201, còn lại
    409, không 500 (file tạm dùng chung tên), và đúng một lịch chạy."""
    site = make_site(tmp_path, with_worker=False)
    # Đăng nhập một lần rồi dùng chung client: mỗi TestClient riêng chạy một
    # event loop riêng, mà _login_lock của app là asyncio.Lock gắn loop đầu
    # tiên tranh chấp — 4 login đồng thời từ 4 loop vỡ lock (lỗi harness,
    # không phải lỗi đua tạo kế hoạch đang kiểm).
    headers = signed_in(site)
    barrier = threading.Barrier(4)
    results: list[int] = []

    def worker() -> None:
        barrier.wait(timeout=30)
        response = site["client"].post(
            "/api/chat/plans", headers=headers,
            json={"name": "v1-9-race.md", "content": "dua",
                  "schedule": {"weekdays": [2], "run_at": "09:00"}})
        results.append(response.status_code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(results) == [201, 409, 409, 409], results
    listed = site["client"].get("/api/chat/plans", headers=headers)
    plans = [p for p in listed.json()["plans"] if p["name"] == "v1-9-race.md"]
    assert len(plans) == 1, plans
    assert len(plans[0]["schedules"]) == 1, plans


def test_legacy_session_create_blocked_after_worker_removed(tmp_path):
    """V1-9b (bằng chứng live agent-9): thư mục legacy đã dựng lúc còn
    worker, xóa hết worker xong gọi thẳng POST /api/opencode/api/session
    vẫn phải 409 — file opencode.json còn sót không được lách khóa."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    assert poll_info(site, lambda r: r["ready"])["ready"] is True
    assert (tmp_path / "kite-chat" / "opencode.json").is_file()
    _remove_workers(site)
    assert poll_info(site, lambda r: r["reason"] == "no_worker")["reason"] == "no_worker"
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "worker" in response.text, response.text


# ---------------------------------------------------------------- U1 (Pha 4): nhánh chat-ready còn thiếu test khóa
def test_chat_setup_failed_when_chat_dir_is_a_file(tmp_path):
    """U1: chat_dir hỏng (đường dẫn là file thường) → reason
    chat_setup_failed + setup_error, không 500; tạo session legacy 409
    đúng lý do dựng thư mục. Phiên Kite có thư mục riêng nên cổng tạo
    phiên Kite không phụ thuộc thư mục legacy (khóa hành vi hiện tại;
    FE vẫn khóa theo info — lệch phạm vi này ghi ở báo cáo lane U1)."""
    chat = tmp_path / "kite-chat"
    chat.write_text("khong phai thu muc\n", encoding="utf-8")
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    headers = signed_in(site)
    report = info(site)
    assert report["ready"] is False, report
    assert report["reason"] == "chat_setup_failed", report
    assert report["has_model"] is True
    assert report["gateway_loaded"] is True
    assert report["setup_error"], report
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "chưa dựng được thư mục chat" in response.text, response.text
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 200, response.text


def test_chat_setup_failed_when_chat_dir_unset(tmp_path):
    """U1: web chưa đặt chat_dir (None) → chat_setup_failed rõ lý do,
    chat_dir trong report là None, không 500."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", no_chat_dir=True)
    headers = signed_in(site)
    report = info(site)
    assert report["ready"] is False, report
    assert report["reason"] == "chat_setup_failed", report
    assert report["chat_dir"] is None
    assert "chat_dir" in (report["setup_error"] or ""), report
    response = site["client"].post("/api/opencode/api/session", headers=headers, json={})
    assert response.status_code == 409, response.text


def test_corrupt_opencode_json_heals_to_ready(tmp_path):
    """U1: opencode.json hỏng JSON → tự dựng lại, ready bật, không 500."""
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    (chat / "opencode.json").write_text("{hong", encoding="utf-8")
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert report["ready"] is True, report
    written = json.loads((chat / "opencode.json").read_text(encoding="utf-8"))
    assert set(written["provider"]["kite"]["models"]) == {"qwen3.6", "gemma4-26b"}


def test_opencode_json_directory_is_setup_failed_not_500(tmp_path):
    """U1: opencode.json là một thư mục → chat_setup_failed, info vẫn 200."""
    chat = tmp_path / "kite-chat"
    (chat / "opencode.json").mkdir(parents=True)
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert report["ready"] is False, report
    assert report["reason"] == "chat_setup_failed", report
    assert report["setup_error"], report


def test_reason_precedence_no_worker_beats_gateway_down(tmp_path):
    """U1: chưa có worker + gateway sập → no_worker (hướng tạo worker
    trước, thang reason của _chat_info_report)."""
    site = make_site(tmp_path, with_worker=False, gateway_mode="down")
    signed_in(site)
    report = info(site)
    assert report["reason"] == "no_worker", report
    assert report["gateway_loaded"] is None


def test_reason_precedence_config_error_beats_gateway_down(tmp_path):
    """U1: config hỏng + gateway sập → config_error thắng."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="down")
    signed_in(site)
    site["config"].write_text("{hong", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(site["config"], (stamp, stamp))
    report = poll_info(site, lambda r: r.get("reason") == "config_error")
    assert report["ready"] is False, report
    assert report["reason"] == "config_error", report
    assert report["setup_error"], report


def test_setup_failure_surfaces_after_gateway_loads(tmp_path):
    """U1: gateway_pending che chat_setup_failed (thang reason); gateway
    nạp xong thì lỗi dựng thư mục hiện ra, không kẹt pending mãi."""
    chat = tmp_path / "kite-chat"
    chat.write_text("khong phai thu muc\n", encoding="utf-8")
    site = make_site(tmp_path, with_worker=True, gateway_mode="pending", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert report["reason"] == "gateway_pending", report
    assert report["setup_error"], report
    site["gateway"].mode = "loaded"
    report = poll_info(site, lambda r: r.get("reason") == "chat_setup_failed")
    assert report["reason"] == "chat_setup_failed", report


def test_gateway_status_without_workers_list_does_not_block(tmp_path):
    """U1: gateway trả lời nhưng không có danh sách worker (không khẳng
    định được đã nạp hay chưa) thì cả ba cổng phải nhất quán không chặn:
    info ready, tạo phiên 200, gửi tin qua cổng chat_api tới được bước
    gọi OpenCode (502 vì cổng chết) chứ không 409 gateway_pending."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    sid = _create_session(site, headers)
    site["gateway"].mode = "unknown"
    report = poll_info(site, lambda r: r.get("gateway_loaded") is None and r["ready"] is True)
    assert report["ready"] is True, report
    assert report["reason"] is None, report
    assert report["gateway_loaded"] is None, report
    response = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 502, response.text
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 200, response.text


def test_gateway_junk_worker_entries_are_pending_not_crash(tmp_path):
    """U1: danh sách worker toàn mục hỏng → gateway_pending ở mọi cổng
    (info/tạo phiên/gửi tin), không 500 và không lạc thành gateway_down."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    sid = _create_session(site, headers)
    site["gateway"].mode = "junk"
    report = poll_info(site, lambda r: r.get("reason") == "gateway_pending")
    assert report["gateway_loaded"] is False, report
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "chưa nạp" in response.text, response.text
    response = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                    headers=headers, json={"text": "hi"})
    assert response.status_code == 409, response.text
    assert "chưa nạp" in response.text, response.text


def test_gateway_other_worker_only_is_pending(tmp_path):
    """U1: gateway chỉ nạp worker khác (không phải worker trong config)
    → gateway_pending, không ready nhầm."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="other")
    signed_in(site)
    report = info(site)
    assert report["ready"] is False, report
    assert report["reason"] == "gateway_pending", report
    assert report["gateway_loaded"] is False


def test_disabled_worker_is_no_worker_even_if_gateway_loaded(tmp_path):
    """U1: worker bị tắt (enabled=false) thì gateway_models rỗng →
    no_worker dù gateway còn báo worker đó; tạo phiên 409 nhắc worker."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", disabled_worker=True)
    headers = signed_in(site)
    report = info(site)
    assert report["ready"] is False, report
    assert report["reason"] == "no_worker", report
    assert report["has_model"] is False
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "worker" in response.text, response.text


def test_ready_flaps_down_and_recovers(tmp_path):
    """U1: ready → gateway sập → gateway sống lại: trạng thái đi theo
    từng vòng poll, không kẹt ở trạng thái cũ."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    signed_in(site)
    assert info(site)["ready"] is True
    site["gateway"].mode = "down"
    report = poll_info(site, lambda r: r.get("reason") == "gateway_down")
    assert report["ready"] is False, report
    site["gateway"].mode = "loaded"
    report = poll_info(site, lambda r: r["ready"] is True)
    assert report["ready"] is True, report
    assert report["reason"] is None


def test_ensure_legacy_chat_files_empty_models_returns_error_not_raise(tmp_path):
    """U1: hợp đồng của _ensure_legacy_chat_files là không bao giờ raise
    (lỗi trả về chuỗi cho reason). Danh sách model rỗng (config đổi giữa
    hai lần đọc ở đường proxy) phải trả lỗi, không IndexError thành 500."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    error = _ensure_legacy_chat_files(site["ctx"], [])
    assert error, "model rỗng phải trả chuỗi lỗi, không None và không raise"


def test_ensure_heals_missing_agents_and_git(tmp_path):
    """U1: opencode.json đúng model nhưng AGENTS.md/.git bị mất → dựng
    lại đủ bộ như kite chat setup, không báo 'đã đúng' trong khi thiếu."""
    import shutil as _shutil

    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    signed_in(site)
    report = info(site)
    assert report["ready"] is True, report
    chat = tmp_path / "kite-chat"
    (chat / "AGENTS.md").unlink()
    _shutil.rmtree(chat / ".git")
    error = _ensure_legacy_chat_files(site["ctx"], list(report["models"]))
    assert error is None, error
    assert (chat / "AGENTS.md").is_file()
    assert (chat / ".git").exists()


def test_ensure_preserves_user_agents_when_models_match(tmp_path):
    """U1: đủ bộ + model khớp → không viết đè AGENTS.md người dùng đã sửa."""
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    signed_in(site)
    report = info(site)
    assert report["ready"] is True, report
    chat = tmp_path / "kite-chat"
    (chat / "AGENTS.md").write_text("chi dan rieng cua nguoi dung\n", encoding="utf-8")
    error = _ensure_legacy_chat_files(site["ctx"], list(report["models"]))
    assert error is None, error
    assert (chat / "AGENTS.md").read_text(encoding="utf-8") == "chi dan rieng cua nguoi dung\n"


# ---------------------------------------------------------------- A1: hợp đồng API GET /api/chat/info
# Lane API A1 (Pha 4 vòng 3): khóa schema + kiểu + mã trạng thái + không rò
# secret/đường dẫn của GET /api/chat/info trên app thật. Ngưỡng đăng ký:
# 0 endpoint 500 cho dữ liệu hợp lệ, 0 secret rò, mã đúng hợp đồng.

CHAT_REASONS = {"no_worker", "gateway_pending", "gateway_down",
                "chat_setup_failed", "config_error"}


def assert_chat_info_schema(report):
    """Schema đầy đủ của /api/chat/info: đủ trường, đúng kiểu, bất biến khớp."""
    assert set(report) == {"chat_dir", "ready", "reason", "has_model", "models",
                           "gateway_loaded", "setup_error", "tested_version",
                           "busy", "opencode"}, report
    assert report["chat_dir"] is None or isinstance(report["chat_dir"], str)
    assert isinstance(report["ready"], bool)
    assert report["reason"] is None or report["reason"] in CHAT_REASONS
    assert isinstance(report["has_model"], bool)
    assert isinstance(report["models"], list)
    assert all(isinstance(model, str) for model in report["models"])
    assert report["gateway_loaded"] is None or isinstance(report["gateway_loaded"], bool)
    assert report["setup_error"] is None or isinstance(report["setup_error"], str)
    assert isinstance(report["tested_version"], str) and report["tested_version"]
    assert isinstance(report["busy"], int) and not isinstance(report["busy"], bool)
    assert report["busy"] >= 0
    opencode = report["opencode"]
    assert set(opencode) == {"reachable", "version", "error"}, opencode
    assert isinstance(opencode["reachable"], bool)
    assert opencode["version"] is None or isinstance(opencode["version"], str)
    assert opencode["error"] is None or isinstance(opencode["error"], str)
    # Bất biến hợp đồng: ready đúng khi không có lý do chặn; has_model đúng
    # khi danh sách model không rỗng; sẵn sàng thì không còn lỗi setup.
    assert report["ready"] == (report["reason"] is None)
    assert report["has_model"] == bool(report["models"])
    if report["ready"]:
        assert report["gateway_loaded"] is not False
        assert report["setup_error"] is None
    if report["reason"] == "no_worker":
        assert report["models"] == [] and report["has_model"] is False


def _a1_site(tmp_path, name, **kwargs):
    root = tmp_path / name
    root.mkdir(parents=True)
    site = make_site(root, **kwargs)
    signed_in(site)
    return site


def test_a1_chat_info_schema_across_reasons(tmp_path):
    """Mọi nhánh reason đều trả 200 đúng schema; gateway sập là reason
    gateway_down trong body (không phải 502 — đây là endpoint trạng thái)."""
    site = _a1_site(tmp_path, "no-worker", with_worker=False)
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "no_worker"
    assert report["gateway_loaded"] is False       # gateway trả lời, không worker nào được nạp
    assert report["setup_error"] is None

    site = _a1_site(tmp_path, "ready", with_worker=True, gateway_mode="loaded")
    report = info(site)
    assert_chat_info_schema(report)
    assert report["ready"] is True and report["reason"] is None
    assert report["gateway_loaded"] is True
    assert set(report["models"]) == {"qwen3.6", "gemma4-26b"}
    assert report["opencode"]["reachable"] is False  # cổng chết: cờ tách riêng
    assert isinstance(report["opencode"]["error"], str)

    site = _a1_site(tmp_path, "pending", with_worker=True, gateway_mode="pending")
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "gateway_pending" and report["gateway_loaded"] is False

    site = _a1_site(tmp_path, "down", with_worker=True, gateway_mode="down")
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "gateway_down" and report["gateway_loaded"] is None

    site = _a1_site(tmp_path, "unknown", with_worker=True, gateway_mode="unknown")
    report = info(site)
    assert_chat_info_schema(report)
    # Gateway trả lời nhưng không có danh sách worker: không khẳng định
    # được thì không chặn (gateway_loaded=None, ready theo setup).
    assert report["ready"] is True and report["gateway_loaded"] is None

    site = _a1_site(tmp_path, "config-error", with_worker=True, gateway_mode="loaded")
    site["config"].write_text("{hong", encoding="utf-8")
    stamp = time.time() + 5
    os.utime(site["config"], (stamp, stamp))
    report = poll_info(site, lambda r: r.get("reason") == "config_error")
    assert_chat_info_schema(report)
    assert report["reason"] == "config_error"
    assert report["gateway_loaded"] is None
    assert isinstance(report["setup_error"], str) and report["setup_error"]

    root = tmp_path / "setup-failed"
    root.mkdir(parents=True)
    chat = root / "kite-chat"
    chat.write_text("khong phai thu muc", encoding="utf-8")
    site = make_site(root, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "chat_setup_failed"
    assert report["gateway_loaded"] is True
    assert isinstance(report["setup_error"], str) and report["setup_error"]


def test_a1_chat_info_setup_error_carries_no_path(tmp_path):
    """setup_error là chi tiết kỹ thuật cho chủ máy, không được chứa đường
    dẫn file hệ thống (ngoại lệ thô của OSError mang theo đường dẫn)."""
    root = tmp_path / "setup-path"
    root.mkdir(parents=True)
    chat = root / "kite-chat"
    chat.write_text("khong phai thu muc", encoding="utf-8")
    site = make_site(root, with_worker=True, gateway_mode="loaded", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert report["reason"] == "chat_setup_failed", report
    assert str(root) not in report["setup_error"]
    assert str(chat) not in report["setup_error"]

    site = _a1_site(tmp_path, "config-missing", with_worker=True, gateway_mode="loaded")
    site["config"].unlink()
    report = poll_info(site, lambda r: r.get("reason") == "config_error")
    assert report["reason"] == "config_error", report
    assert str(site["config"]) not in report["setup_error"]
    assert str(tmp_path) not in report["setup_error"]


def test_a1_chat_info_locator_failure_still_answers(tmp_path):
    """Bộ định vị OpenCode hỏng (file mật khẩu không đọc được, service.json
    chứa URL lạ) không được làm /api/chat/info 500/400: endpoint trạng thái
    phải trả 200 với opencode.reachable=False."""
    for name, exc in (("perm", PermissionError(13, "Permission denied", "/x/opencode_server_password")),
                      ("value", ValueError("Invalid IPv6 URL"))):
        site = _a1_site(tmp_path, f"locator-{name}", with_worker=True, gateway_mode="loaded")
        site["ctx"].opencode_url = f"http://127.0.0.1:{dead_port()}"

        def boom(exc=exc):
            raise exc

        site["ctx"].opencode_locator = boom
        report = info(site)
        assert_chat_info_schema(report)
        assert report["ready"] is True, report
        assert report["opencode"]["reachable"] is False
        assert isinstance(report["opencode"]["error"], str)


class _A1BoomClient:
    def get(self, *args, **kwargs):
        raise RuntimeError("Session is closed")


class _A1BoomFactory:
    async def __aenter__(self):
        return _A1BoomClient()

    async def __aexit__(self, *exc):
        return False


class _A1BoomEnterFactory:
    async def __aenter__(self):
        raise RuntimeError("cannot create session")

    async def __aexit__(self, *exc):
        return False


def test_a1_chat_info_fetch_unexpected_error_degrades(tmp_path):
    """Lỗi bất ngờ khi hỏi OpenCode (RuntimeError của aiohttp khi session
    đã đóng, factory không dựng được) phải thành reachable=False kèm tên
    lỗi, không thành 500 của cả endpoint trạng thái."""
    site = _a1_site(tmp_path, "fetch-boom", with_worker=True, gateway_mode="loaded")
    site["ctx"].http_factory = lambda: _A1BoomFactory()
    report = info(site)
    assert_chat_info_schema(report)
    assert report["ready"] is True, report
    assert report["opencode"] == {"reachable": False, "version": None, "error": "RuntimeError"}

    site = _a1_site(tmp_path, "factory-boom", with_worker=True, gateway_mode="loaded")
    site["ctx"].http_factory = lambda: _A1BoomEnterFactory()
    report = info(site)
    assert_chat_info_schema(report)
    assert report["opencode"]["reachable"] is False
    assert report["opencode"]["error"] == "RuntimeError"


class _A1OpenCodeStub(BaseHTTPRequestHandler):
    info_payload = b'{"version": "9.9"}'
    sessions_payload = b'{"data": []}'

    def do_GET(self):
        payload = self.info_payload if self.path.startswith("/api/info") else self.sessions_payload
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


def test_a1_chat_info_opencode_payload_shape(tmp_path):
    """Phản hồi OpenCode lạ hình dạng không được phá schema: version không
    phải chuỗi thành None, /api/info không phải object thì error có chữ,
    busy đếm đúng và không sập vì mục phiên hỏng."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _A1OpenCodeStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        def site_with(name, info_payload, sessions_payload=b'{"data": []}'):
            _A1OpenCodeStub.info_payload = info_payload
            _A1OpenCodeStub.sessions_payload = sessions_payload
            site = _a1_site(tmp_path, name, with_worker=True, gateway_mode="loaded")
            site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", None)
            return info(site)

        report = site_with("info-list", b'["khong", "phai", "object"]')
        assert_chat_info_schema(report)
        assert report["opencode"]["reachable"] is False
        assert isinstance(report["opencode"]["error"], str) and report["opencode"]["error"]
        assert report["opencode"]["version"] is None

        report = site_with("version-number", b'{"version": 123}')
        assert_chat_info_schema(report)
        assert report["opencode"] == {"reachable": True, "version": None, "error": None}

        report = site_with("version-object", b'{"version": {"x": 1}}')
        assert_chat_info_schema(report)
        assert report["opencode"]["version"] is None

        busy_sessions = json.dumps({"data": [
            {"time": {"busy": 10, "idle": 5}},
            {"time": {"busy": 3, "idle": 9}},
            {"time": {"busy": 10}, "parentID": "ses_0"},
            {"time": {"busy": 10, "archived": 1}},
            {"time": {"busy": 7}},
            "khong-phai-object",
            {"time": "hong"},
        ]}).encode()
        report = site_with("busy-count", b'{"version": "9.9"}', busy_sessions)
        assert_chat_info_schema(report)
        assert report["opencode"] == {"reachable": True, "version": "9.9", "error": None}
        assert report["busy"] == 2, report

        report = site_with("sessions-junk", b'{"version": "9.9"}', b'{"data": "khong-phai-list"}')
        assert_chat_info_schema(report)
        assert report["busy"] == 0
        report = site_with("sessions-list", b'{"version": "9.9"}', b'["x"]')
        assert_chat_info_schema(report)
        assert report["busy"] == 0
    finally:
        server.shutdown()


def test_a1_chat_info_gateway_status_weird_shapes(tmp_path):
    """Gateway trả /status lạ hình dạng: lỗi HTTP/null thành gateway_down,
    không khẳng định được worker đã nạp thì không chặn, danh sách worker
    hỏng toàn bộ thì gateway_pending — không trường hợp nào 500."""
    expected = {
        "http500": ("gateway_down", None),
        "null": ("gateway_down", None),
        "list": (None, None),
        "junk": ("gateway_pending", False),
        "workers_str": (None, None),
        "other": ("gateway_pending", False),
    }
    for mode, (reason, loaded) in expected.items():
        site = _a1_site(tmp_path, f"gw-{mode}", with_worker=True, gateway_mode=mode)
        report = info(site)
        assert_chat_info_schema(report)
        assert report["reason"] == reason, (mode, report)
        assert report["gateway_loaded"] is loaded, (mode, report)


def test_a1_chat_info_reason_precedence(tmp_path):
    """Thứ tự ưu tiên reason: gateway_down/gateway_pending đứng trước
    chat_setup_failed, nhưng setup_error vẫn được báo kèm."""
    root = tmp_path / "precedence-down"
    root.mkdir(parents=True)
    chat = root / "kite-chat"
    chat.write_text("khong phai thu muc", encoding="utf-8")
    site = make_site(root, with_worker=True, gateway_mode="down", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "gateway_down", report
    assert isinstance(report["setup_error"], str) and report["setup_error"]

    root = tmp_path / "precedence-pending"
    root.mkdir(parents=True)
    chat = root / "kite-chat"
    chat.write_text("khong phai thu muc", encoding="utf-8")
    site = make_site(root, with_worker=True, gateway_mode="pending", chat_dir=chat)
    signed_in(site)
    report = info(site)
    assert_chat_info_schema(report)
    assert report["reason"] == "gateway_pending", report
    assert isinstance(report["setup_error"], str) and report["setup_error"]


def test_a1_chat_info_chat_dir_unset_is_setup_failed(tmp_path):
    """chat_dir chưa đặt (web chạy không thư mục chat) là chat_setup_failed
    với chat_dir=null, không phải 500."""
    site = _a1_site(tmp_path, "no-chat-dir", with_worker=True, gateway_mode="loaded")
    site["ctx"].chat_dir = None
    report = info(site)
    assert_chat_info_schema(report)
    assert report["chat_dir"] is None
    assert report["reason"] == "chat_setup_failed", report
    assert isinstance(report["setup_error"], str) and report["setup_error"]


def test_a1_chat_info_no_secrets_in_response(tmp_path):
    """Response không chứa mật khẩu OpenCode, token worker, bí mật TOTP,
    mật khẩu đăng nhập hay mã CSRF của phiên."""
    root = tmp_path / "no-secrets"
    root.mkdir(parents=True)
    site = make_site(root, with_worker=True, gateway_mode="loaded")
    headers = signed_in(site)
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{dead_port()}", "MARKER-OC-PASSWORD")
    response = site["client"].get("/api/chat/info")
    assert response.status_code == 200, response.text
    for marker in ("MARKER-OC-PASSWORD", "w" * 32, SECRET, PASSWORD, headers["X-CSRF-Token"]):
        assert marker not in response.text


def test_a1_chat_info_auth_and_methods(tmp_path):
    """Chưa đăng nhập 401 (kể cả sai phương thức — cổng phiên đứng trước
    router); đã đăng nhập sai phương thức 405 kèm Allow; GET không cần CSRF."""
    root = tmp_path / "methods"
    root.mkdir(parents=True)
    site = make_site(root, with_worker=True, gateway_mode="loaded")
    client = site["client"]
    denied = client.get("/api/chat/info")
    assert denied.status_code == 401
    assert denied.json() == {"error": "cần đăng nhập"}
    assert client.post("/api/chat/info", json={}).status_code == 401

    headers = signed_in(site)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = client.request(method, "/api/chat/info", headers=headers, json={})
        assert response.status_code == 405, (method, response.text)
        assert response.json() == {"error": "phương thức không được phép"}
        assert "GET" in response.headers.get("allow", "")
    assert client.get("/api/chat/info?kiem=tra").status_code == 200
    assert client.get("/api/chat/info").status_code == 200   # GET an toàn: không cần CSRF


# ---------------------------------------------------------------- Pha 2 (Việc 1): busy Gói 2 + tiết lưu warning


class BusyOpenCodeStub(BaseHTTPRequestHandler):
    """OpenCode giả: danh sách phiên theo thư mục (legacy + Gói 2)."""

    legacy_dir = ""
    goi2_dir = ""
    seen_dirs: list = []

    def _answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(self.path)
        if parsed.path == "/api/info":
            return self._answer(200, {"version": "2.4.0"})
        if parsed.path == "/api/session":
            directory = (parse_qs(parsed.query).get("directory") or [""])[0]
            BusyOpenCodeStub.seen_dirs.append(directory)
            busy = {"time": {"busy": 2000, "idle": 1000}}
            idle = {"time": {"busy": 1000, "idle": 2000}}
            if directory == BusyOpenCodeStub.legacy_dir:
                return self._answer(200, {"data": [
                    {"id": "ses_legacy", **busy},
                    {"id": "ses_idle", **idle},
                ]})
            if directory == BusyOpenCodeStub.goi2_dir:
                return self._answer(200, {"data": [
                    {"id": "ses_goi2", **busy},
                    # Trùng id với legacy: không được đếm hai lần.
                    {"id": "ses_legacy", **busy},
                ]})
            return self._answer(200, {"data": []})
        return self._answer(200, {"data": []})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        return self._answer(200, {"data": {"id": "ses_goi2"}})

    def log_message(self, *args):
        pass


def test_busy_counts_goi2_sessions_and_dedupes(tmp_path):
    """busy trong /api/chat/info đếm cả phiên Gói 2 (thư mục riêng theo
    phiên), không chỉ thư mục legacy; trùng id chỉ đếm một lần; phiên
    Gói 2 đã lưu trữ thì không còn được đếm."""
    BusyOpenCodeStub.seen_dirs = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), BusyOpenCodeStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
        site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", None)
        # TestClient phải chạy trong context manager: portal/event loop
        # sống xuyên các request như uvicorn thật. Không có nó, mỗi
        # request dùng một portal tạm bị đóng ngay sau response, hủy task
        # refresh nền (stale-while-revalidate của /api/chat/info) trước
        # khi nó ghi report mới — busy đứng yên ở report đầu tiên dù
        # phần đếm đúng (probe fix-busy-count: tính trực tiếp ra 2,
        # poll qua portal tạm 39 lượt vẫn 0, qua portal sống ra 2).
        with site["client"]:
            headers = signed_in(site)
            assert info(site)["ready"] is True
            created = site["client"].post("/api/chat/sessions", headers=headers, json={})
            assert created.status_code in (200, 201), created.text
            kite_id = created.json()["kite_session_id"]
            ensured = site["client"].post("/api/opencode/api/session", headers=headers,
                                           json={"kite_session_id": kite_id})
            assert ensured.status_code == 200, ensured.text
            BusyOpenCodeStub.legacy_dir = str(tmp_path / "kite-chat")
            BusyOpenCodeStub.goi2_dir = str(site["ctx"].state_dir / "chat-sessions" / kite_id)
            report = poll_info(site, lambda r: r.get("busy") == 2)
            assert report["busy"] == 2, report
            assert BusyOpenCodeStub.goi2_dir in BusyOpenCodeStub.seen_dirs
            assert BusyOpenCodeStub.legacy_dir in BusyOpenCodeStub.seen_dirs
            # Ca biên: lưu trữ phiên Gói 2 → thư mục của nó rời khỏi vòng
            # đếm (chỉ phiên active đã gắn OpenCode mới được hỏi), busy
            # còn đúng phiên legacy đang bận.
            archived = site["client"].post(f"/api/chat/sessions/{kite_id}/archive",
                                            headers=headers, json={})
            assert archived.status_code == 200, archived.text
            report = poll_info(site, lambda r: r.get("busy") == 1)
            assert report["busy"] == 1, report
    finally:
        server.shutdown()


def test_setup_warning_throttled_per_distinct_error(tmp_path, caplog):
    """Cùng một lỗi dựng thư mục chat qua nhiều vòng poll chỉ ghi warning
    một lần; lỗi đổi thì ghi lại (không ngập log mỗi 30s)."""
    import logging

    from poc.kaggle_worker.web import app as web_app

    web_app._clear_chat_setup_warn()  # trạng thái tiết lưu dùng chung cả process
    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded", no_chat_dir=True)
    signed_in(site)
    with caplog.at_level(logging.WARNING, logger="poc.kaggle_worker.web.app"):
        report = info(site)
        assert report["reason"] == "chat_setup_failed", report
        # Qua TTL cache 3s để buộc tính lại report ít nhất một lần nữa.
        time.sleep(3.4)
        info(site)
        time.sleep(0.5)
        info(site)
        warnings = [r for r in caplog.records if "không dựng được thư mục chat" in r.getMessage()]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        # Lỗi khác (chat_dir là file): khóa cache đổi → tính lại + ghi mới.
        broken = tmp_path / "chat-la-file"
        broken.write_text("khong phai thu muc\n", encoding="utf-8")
        site["ctx"].chat_dir = broken
        report = poll_info(site, lambda r: r.get("reason") == "chat_setup_failed"
                           and "chat_dir chưa đặt" not in (r.get("setup_error") or ""))
        assert report["reason"] == "chat_setup_failed", report
        warnings = [r for r in caplog.records if "không dựng được thư mục chat" in r.getMessage()]
        assert len(warnings) == 2, [r.getMessage() for r in warnings]
