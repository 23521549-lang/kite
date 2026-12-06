"""API lane A6 (Pha 4, vòng 3): hợp đồng Chat + phiên + kế hoạch/báo cáo.

Khóa ở tầng app thật (TestClient trên ``create_app``) cộng vài khóa ở tầng
router (tiêm worker_source/opencode như test_chat_api): ``GET /api/chat/info``
ready + taxonomy reason (no_worker/gateway_pending/gateway_down/
chat_setup_failed/config_error) theo từng trạng thái gateway giả, phiên
(tạo/liệt kê/chuyển một chiều Default→repo/xóa), gửi tin (chưa ready → 409
đúng thông điệp của info; phiên không tồn tại → 404), kế hoạch .md + lịch
chạy weekly (weekday+time; không đặt lịch → schedules rỗng, FE hiện "Chưa
đặt lịch"), lịch đến hạn kích hoạt đúng một lần vào đúng thư mục chat với
đúng file kế hoạch, báo cáo thư ký (ngày không có → 404, danh sách rỗng →
200 []), context 3 tầng token vs trần 32.000 (số nguyên không âm, không
NaN), 401/CSRF/405 toàn bề mặt, và quét secret trên mọi response.

Ngưỡng đã đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò; mã đúng hợp đồng.

Lỗi thật lane này bắt (probe 04/12, sửa kèm trong cùng lượt):
- D1 file trên đĩa không phải UTF-8 (.kite.md, AGENTS.md, plan .md, báo cáo)
  làm hỏng cả endpoint đọc (400 codec / 500 ở tầng router) thay vì suy giảm
  êm như chat_store.measure_context (errors="replace").
- D2 thư mục chat-plans tồn tại dưới dạng file → POST plan 500
  (FileExistsError không bắt); GET plan lỗi đọc khác FileNotFound → 500.
- D3 context liệt kê file session đua với xóa file → stat ném OSError → 500.
- D4 nội dung lone surrogate (JSON "\\ud800") → 400 nhưng thông điệp codec
  thô; khóa 400 rõ nghĩa.
- D5 thư mục chat-sessions bị chặn bởi file thường → tạo phiên 500 thay vì
  409 chat_setup_failed như nhánh git init đã có.
- D6 config hỏng kiểu UnicodeDecodeError/YAML (load_config không bọc thành
  ConfigError) → prompt báo gateway_down lệch taxonomy với info/create
  (config_error).
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sqlite3
import subprocess
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import secretary as sec_mod  # noqa: E402
from poc.kaggle_worker.protocol import ScheduledTask  # noqa: E402
from poc.kaggle_worker.schedules import ScheduleStore, SchedulerEngine  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.chat_store import estimate_tokens  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_chat_api import SID as ROUTER_SID  # noqa: E402
from tests.poc.kaggle_worker.test_chat_api import FakeOpenCode, _make_client  # noqa: E402
from tests.poc.kaggle_worker.test_chat_ready import (  # noqa: E402
    NOW, PASSWORD, SECRET, FakeGateway, FakeOps, info, poll_info,
)
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

BANGKOK = ZoneInfo("Asia/Bangkok")
BAD_UTF8 = b"\xff\xfe khong phai utf-8 \x80\x81"
WORKER_TOKEN = "w" * 32
OC_PASSWORD = "oc-pw-a6-secret"
REASONS = {"no_worker", "gateway_pending", "gateway_down", "chat_setup_failed", "config_error"}


# ------------------------------------------------------------------ OpenCode giả (tầng HTTP của ctx)
class _FakeResp:
    def __init__(self, status: int, payload):
        self.status = status
        self._payload = payload

    async def read(self) -> bytes:
        return json.dumps(self._payload).encode() if self._payload is not None else b""

    async def json(self, content_type=None):
        return self._payload


class _FakeReqCtx:
    def __init__(self, resp: _FakeResp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class FakeOpenCodeHTTP:
    """OpenCode server giả qua ctx.http_factory: đủ /api/info, /api/session,
    message, prompt, interrupt cho cả chat_api lẫn _chat_info_report."""

    def __init__(self):
        self.down = False
        self.sessions: list[dict] = [
            {"id": "oc-1", "time": {"created": 100, "busy": 150, "idle": 200}},
            {"id": "oc-2", "time": {"created": 200, "busy": 300, "idle": 250}},
        ]
        self.messages: dict[str, list] = {"oc-1": [{"role": "assistant", "text": "xin chào"}],
                                          "oc-2": []}
        self.prompt_calls: list[tuple] = []
        self.interrupt_calls: list[str] = []

    def factory(self):
        outer = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def close(self):
                return None

            def _route(self, method: str, url: str, data: bytes | None) -> _FakeResp:
                if outer.down:
                    raise ConnectionError("opencode down (fake)")
                path = url.split("://", 1)[-1].split("/", 1)[-1]
                if path == "api/info":
                    return _FakeResp(200, {"version": "2.0-a6"})
                if path == "api/session" and method == "GET":
                    return _FakeResp(200, {"data": list(outer.sessions)})
                if path == "api/session" and method == "POST":
                    outer.sessions.append({"id": "oc-new", "time": {"created": 300}})
                    outer.messages["oc-new"] = []
                    return _FakeResp(201, {"data": {"id": "oc-new"}})
                if path.endswith("/message"):
                    sid = path.split("/")[-2]
                    return _FakeResp(200, {"data": outer.messages.get(sid, [])})
                if path.endswith("/prompt"):
                    sid = path.split("/")[-2]
                    outer.prompt_calls.append((sid, json.loads(data or b"{}").get("text")))
                    return _FakeResp(200, {})
                if path.endswith("/interrupt"):
                    outer.interrupt_calls.append(path.split("/")[-2])
                    return _FakeResp(200, {})
                return _FakeResp(404, {})

            def get(self, url, headers=None, params=None, timeout=None):
                return _FakeReqCtx(self._route("GET", url, None))

            def request(self, method, url, params=None, data=None, headers=None, timeout=None):
                return _FakeReqCtx(self._route(method, url, data))

        return _Client()


class A6Ops(FakeOps):
    def resolve(self, task_id: str) -> str:
        if task_id == "missing":
            raise ValueError("không có task missing")
        return task_id

    async def repo_status(self, repo):
        """Như A3Ops: trạng thái git thật (route tạo môi trường local gọi)."""
        from poc.kaggle_worker.mcp_server import KiteToolError

        def git(*args):
            return subprocess.run(["git", "-C", str(repo), *args],
                                  capture_output=True, text=True, check=False)

        path = Path(repo)
        if not (path / ".git").is_dir():
            raise KiteToolError(f"{repo} không phải repo Git có ít nhất một commit")
        return {"repo": str(path),
                "branch": git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
                "head": git("rev-parse", "HEAD").stdout.strip(),
                "changes": git("status", "--short").stdout.strip() or "(không có thay đổi)",
                "diff_stat": "",
                "recent_commits": git("log", "-8", "--oneline").stdout.strip(),
                "kite_yml": None}


# ------------------------------------------------------------------ fixtures/helpers
_PW_HASH: str | None = None


def _password_hash() -> str:
    """Argon2 hash tính một lần cho cả file (mỗi site một user han/PASSWORD)."""
    global _PW_HASH
    if _PW_HASH is None:
        _PW_HASH = sec.hash_password(PASSWORD)
    return _PW_HASH


def make_a6_site(tmp_path: Path, *, with_worker: bool = True, gateway_mode: str = "loaded",
                 chat_dir: Path | None = None, no_chat_dir: bool = False,
                 disabled_worker: bool = False) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    if not with_worker:
        raw["providers"] = []
    if disabled_worker:
        raw["providers"][0]["enabled"] = False
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text(WORKER_TOKEN + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", _password_hash(), sealer.seal(SECRET))
    gateway = FakeGateway(gateway_mode)
    opencode = FakeOpenCodeHTTP()
    ctx = WebContext(config_path, store, sealer,
                     ops_factory=lambda _config: A6Ops(tmp_path), gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05,
                     chat_dir=None if no_chat_dir else (
                         chat_dir if chat_dir is not None else tmp_path / "kite-chat"))
    ctx.opencode_locator = lambda: ("http://opencode.test", OC_PASSWORD)
    ctx.http_factory = opencode.factory
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    return {"client": client, "ctx": ctx, "gateway": gateway, "opencode": opencode,
            "clock": clock, "path": tmp_path, "config": config_path, "store": store}


@pytest.fixture
def site(tmp_path):
    return make_a6_site(tmp_path)


def signed_in(site) -> dict:
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post("/api/auth/login",
                                   json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _fresh(site) -> TestClient:
    return TestClient(site["client"].app, base_url="https://testserver",
                      raise_server_exceptions=False)


def make_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    for args in (["config", "user.email", "t@t"], ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True)
    return path


def make_env(site, headers, name="demo", repo_name="repo-demo") -> dict:
    repo = make_repo(site["path"] / repo_name)
    response = site["client"].post("/api/environments", headers=headers,
                                   json={"name": name, "path": str(repo)})
    assert response.status_code == 200, response.text
    return {**response.json(), "repo": repo}


def create_session(site, headers, **body) -> dict:
    response = site["client"].post("/api/chat/sessions", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def corrupt_config(site) -> None:
    site["config"].write_text("{hong json", encoding="utf-8")
    stat = site["config"].stat()
    os.utime(site["config"], ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


def assert_no_secrets(*texts: str) -> None:
    blob = "\n".join(texts)
    for secret in (WORKER_TOKEN, PASSWORD, SECRET, OC_PASSWORD):
        assert secret not in blob, f"secret rò: {secret[:6]}…"


def strict_json(text: str):
    def reject(value):
        raise AssertionError(f"JSON chứa hằng số không hợp lệ: {value}")

    return json.loads(text, parse_constant=reject)


# ================================================================== AUTH / CSRF / METHOD
READ_ROUTES = [
    "/api/chat/info", "/api/chat/sessions", "/api/chat/sessions/abc123/moves",
    "/api/chat/sessions/abc123/context", "/api/chat/sessions/abc123/messages",
    "/api/chat/sessions/abc123/lead-agent", "/api/chat/lead-agents",
    "/api/chat/plans", "/api/chat/plans/x.md",
    "/api/chat/secretary/reports", "/api/chat/secretary/reports/2026-11-29",
    "/api/secretary/reports", "/api/secretary/reports/2026-11-29",
    "/api/schedules", "/api/schedules/abc123", "/api/chat/d2/task-1",
]

WRITE_ROUTES = [
    ("post", "/api/chat/sessions"), ("post", "/api/chat/sessions/abc123/move"),
    ("post", "/api/chat/sessions/abc123/archive"), ("delete", "/api/chat/sessions/abc123"),
    ("post", "/api/chat/sessions/abc123/prompt"), ("post", "/api/chat/sessions/abc123/stop"),
    ("post", "/api/chat/sessions/abc123/lead-agent"),
    ("delete", "/api/chat/sessions/abc123/lead-agent"),
    ("post", "/api/chat/plans"), ("patch", "/api/chat/plans/x.md"),
    ("delete", "/api/chat/plans/x.md"),
    ("post", "/api/schedules"), ("patch", "/api/schedules/abc123"),
    ("delete", "/api/schedules/abc123"),
]


def test_a6_read_routes_need_login(site):
    fresh = _fresh(site)
    for route in READ_ROUTES:
        response = fresh.get(route)
        assert response.status_code == 401, (route, response.status_code, response.text)


def test_a6_write_routes_need_login_then_csrf(site):
    fresh = _fresh(site)
    for method, route in WRITE_ROUTES:
        response = fresh.request(method, route, json={})
        assert response.status_code == 401, (method, route, response.status_code)
    headers = signed_in(site)
    client = site["client"]
    # Body hợp lệ theo schema pydantic (move cần to_env): FastAPI kiểm
    # schema trước khi handler gọi auth(), body {} sẽ 422 trước cả CSRF —
    # quét CSRF phải gửi body qua được schema để chạm tới cổng CSRF
    # (cùng cách lane A3 đã khóa).
    valid_bodies = {
        ("post", "/api/chat/sessions/abc123/move"): {"to_env": "default"},
    }
    for method, route in WRITE_ROUTES:
        body = valid_bodies.get((method, route), {})
        no_csrf = client.request(method, route, json=body)
        assert no_csrf.status_code == 403, (method, route, no_csrf.status_code, no_csrf.text)
        wrong = client.request(method, route, json=body, headers={"X-CSRF-Token": "sai"})
        assert wrong.status_code == 403, (method, route, wrong.status_code)
        cross = client.request(
            method, route, json=body, headers={**headers, "Origin": "https://evil.example"})
        assert cross.status_code == 403, (method, route, cross.status_code)


def test_a6_wrong_methods_are_405(site):
    headers = signed_in(site)
    client = site["client"]
    cases = [
        ("put", "/api/chat/plans"), ("delete", "/api/chat/info"),
        ("post", "/api/chat/info"), ("get", "/api/chat/sessions/abc123/prompt"),
        ("post", "/api/chat/sessions/abc123/context"),
        ("put", "/api/chat/sessions/abc123"), ("delete", "/api/chat/lead-agents"),
        ("post", "/api/chat/secretary/reports"), ("put", "/api/schedules"),
        ("get", "/api/chat/sessions/abc123/stop"),
    ]
    for method, route in cases:
        response = client.request(method, route, headers=headers, json={})
        assert response.status_code == 405, (method, route, response.status_code, response.text)


# ================================================================== CHAT/INFO TAXONOMY
def _assert_info_schema(report: dict) -> None:
    assert isinstance(report["ready"], bool)
    assert report["reason"] is None or report["reason"] in REASONS
    assert report["ready"] is (report["reason"] is None)
    assert isinstance(report["has_model"], bool)
    assert isinstance(report["models"], list)
    assert all(isinstance(m, str) for m in report["models"])
    assert report["gateway_loaded"] is None or isinstance(report["gateway_loaded"], bool)
    assert isinstance(report["busy"], int) and report["busy"] >= 0
    assert isinstance(report["opencode"]["reachable"], bool)


@pytest.mark.parametrize("kwargs,reason,loaded", [
    ({"with_worker": False}, "no_worker", False),
    ({"disabled_worker": True}, "no_worker", False),
    ({"gateway_mode": "pending"}, "gateway_pending", False),
    ({"gateway_mode": "other"}, "gateway_pending", False),
    ({"gateway_mode": "junk"}, "gateway_pending", False),
    ({"gateway_mode": "down"}, "gateway_down", None),
    ({"gateway_mode": "http500"}, "gateway_down", None),
    ({"gateway_mode": "null"}, "gateway_down", None),
    ({"gateway_mode": "loaded"}, None, True),
    ({"gateway_mode": "unknown"}, None, None),      # không có danh sách worker: không chặn
    ({"gateway_mode": "list"}, None, None),         # thân lạ: không khẳng định được
    ({"gateway_mode": "workers_str"}, None, None),
])
def test_a6_info_reason_taxonomy(tmp_path, kwargs, reason, loaded):
    site = make_a6_site(tmp_path, **kwargs)
    signed_in(site)
    report = info(site)
    _assert_info_schema(report)
    assert report["reason"] == reason, report
    assert report["gateway_loaded"] is loaded, report
    assert report["has_model"] is (reason != "no_worker"), report
    assert_no_secrets(json.dumps(report))


def test_a6_info_config_error_and_precedence(tmp_path):
    site = make_a6_site(tmp_path, gateway_mode="down")
    signed_in(site)
    corrupt_config(site)
    report = poll_info(site, lambda r: r["reason"] == "config_error")
    _assert_info_schema(report)
    assert report["ready"] is False
    # setup_error chỉ mang tên lớp lỗi: không đường dẫn máy chủ, không secret.
    assert str(tmp_path) not in (report["setup_error"] or "")
    assert_no_secrets(json.dumps(report))


def test_a6_info_setup_failed_and_legacy_heal(tmp_path):
    chat = tmp_path / "kite-chat"
    chat.write_text("khong phai thu muc\n", encoding="utf-8")
    site = make_a6_site(tmp_path, chat_dir=chat)
    signed_in(site)
    report = info(site)
    _assert_info_schema(report)
    assert report["reason"] == "chat_setup_failed", report
    assert report["gateway_loaded"] is True

    # opencode.json legacy không phải UTF-8: tự dựng lại như JSON hỏng.
    chat2 = tmp_path / "kite-chat-2"
    chat2.mkdir()
    (chat2 / "opencode.json").write_bytes(BAD_UTF8)
    site2 = make_a6_site(tmp_path / "s2", chat_dir=chat2)
    signed_in(site2)
    report2 = info(site2)
    assert report2["ready"] is True, report2
    written = json.loads((chat2 / "opencode.json").read_text(encoding="utf-8"))
    assert set(written["provider"]["kite"]["models"]) == {"qwen3.6", "gemma4-26b"}


def test_a6_info_opencode_down_still_answers(site):
    signed_in(site)
    site["opencode"].down = True
    report = poll_info(site, lambda r: r["opencode"]["reachable"] is False)
    _assert_info_schema(report)
    assert report["ready"] is True, report  # ready tách khỏi reachable


# ================================================================== PHIÊN
@pytest.mark.parametrize("kwargs,phrase", [
    ({"with_worker": False}, "chưa có worker"),
    ({"gateway_mode": "pending"}, "gateway chưa nạp"),
    ({"gateway_mode": "down"}, "gateway không trả lời"),
])
def test_a6_create_session_blocked_with_reason(tmp_path, kwargs, phrase):
    site = make_a6_site(tmp_path, **kwargs)
    headers = signed_in(site)
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert phrase in response.json()["error"]
    assert site["client"].get("/api/chat/sessions").json() == {"sessions": []}
    assert not (tmp_path / "chat-sessions").exists() or not any(
        (tmp_path / "chat-sessions").iterdir())


def test_a6_create_session_config_error_is_409(site):
    headers = signed_in(site)
    corrupt_config(site)
    poll_info(site, lambda r: r["reason"] == "config_error")
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "cấu hình" in response.json()["error"]
    assert site["client"].get("/api/chat/sessions").json() == {"sessions": []}


def test_a6_create_session_env_and_kind_contract(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/chat/sessions", headers=headers,
                       json={"environment_id": "khong-co"}).status_code == 404
    assert client.post("/api/chat/sessions", headers=headers,
                       json={"kind": "la"}).status_code == 400
    assert client.get("/api/chat/sessions").json() == {"sessions": []}
    env = make_env(site, headers)
    made = create_session(site, headers, environment_id=env["id"], kind="review", title="A6")
    assert made["environment_id"] == env["id"] and made["kind"] == "review"
    assert made["status"] == "active" and Path(made["directory"]).is_dir()


def test_a6_move_one_way_default_to_repo(site):
    headers = signed_in(site)
    client = site["client"]
    env1 = make_env(site, headers, name="env-mot", repo_name="repo-mot")
    env2 = make_env(site, headers, name="env-hai", repo_name="repo-hai")
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    # Default -> Default: 409.
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": "default"}).status_code == 409
    # Env lạ: 404. Phiên lạ: 404.
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": "khong-co"}).status_code == 404
    assert client.post(f"/api/chat/sessions/{'a' * 32}/move", headers=headers,
                       json={"to_env": env1["id"]}).status_code == 404
    moved = client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                        json={"to_env": env1["id"]})
    assert moved.status_code == 200, moved.text
    assert moved.json()["environment_id"] == env1["id"]
    moves = client.get(f"/api/chat/sessions/{sid}/moves").json()["moves"]
    assert len(moves) == 1 and moves[0]["from_env"] == "default" and moves[0]["to_env"] == env1["id"]
    # Đã ở repo: về Default hay sang repo khác đều 409 (một chiều).
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": "default"}).status_code == 409
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": env2["id"]}).status_code == 409
    # Archived: 409.
    assert client.post(f"/api/chat/sessions/{sid}/archive", headers=headers).status_code == 200
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": env2["id"]}).status_code == 409


def test_a6_session_delete_and_unknown_contract(site):
    headers = signed_in(site)
    client = site["client"]
    unknown = "b" * 32
    assert client.delete(f"/api/chat/sessions/{unknown}", headers=headers).status_code == 404
    assert client.post(f"/api/chat/sessions/{unknown}/archive", headers=headers).status_code == 404
    assert client.get(f"/api/chat/sessions/{unknown}/moves").status_code == 404
    assert client.delete("/api/chat/sessions/co.dau.cham", headers=headers).status_code == 400
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    deleted = client.delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 404


def test_a6_create_session_blocked_dir_is_409_not_500(site):
    """D5: chat-sessions tồn tại dưới dạng file → tạo phiên 409 đúng lý do
    dựng thư mục, không 500 trần."""
    headers = signed_in(site)
    (site["path"] / "chat-sessions").write_text("file chan duong", encoding="utf-8")
    response = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert response.status_code == 409, response.text
    assert "thư mục chat" in response.json()["error"]
    assert site["client"].get("/api/chat/sessions").json() == {"sessions": []}


# ================================================================== GỬI TIN / LỊCH SỬ / DỪNG
def test_a6_prompt_unknown_session_is_404(site):
    headers = signed_in(site)
    unknown = "c" * 32
    response = site["client"].post(f"/api/chat/sessions/{unknown}/prompt",
                                   headers=headers, json={"text": "xin chào"})
    assert response.status_code == 404, response.text
    assert "session" in response.json()["error"]
    assert site["client"].get(f"/api/chat/sessions/{unknown}/messages").status_code == 404
    assert site["client"].post(f"/api/chat/sessions/{unknown}/stop",
                                headers=headers, json={}).status_code == 404
    assert site["client"].get(f"/api/chat/sessions/{unknown}/context").status_code == 404
    # Phiên lạ vẫn 404 kể cả khi chat chưa ready (tồn tại xét trước cổng ready).
    site["gateway"].mode = "down"
    poll_info(site, lambda r: r["reason"] == "gateway_down")
    assert site["client"].post(f"/api/chat/sessions/{unknown}/prompt",
                                headers=headers, json={"text": "x"}).status_code == 404


@pytest.mark.parametrize("mode,reason", [
    ("pending", "gateway_pending"), ("down", "gateway_down"),
])
def test_a6_prompt_blocked_reason_matches_info(site, mode, reason):
    headers = signed_in(site)
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    site["gateway"].mode = mode
    report = poll_info(site, lambda r: r["reason"] == reason)
    prompt = site["client"].post(f"/api/chat/sessions/{sid}/prompt",
                                 headers=headers, json={"text": "làm đi"})
    create = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert prompt.status_code == 409, prompt.text
    assert create.status_code == 409, create.text
    # Cùng một taxonomy: thông điệp 409 của prompt khớp cổng tạo phiên.
    assert prompt.json()["error"] == create.json()["error"]
    assert report["reason"] == reason
    assert site["opencode"].prompt_calls == []  # bị chặn trước khi chạm OpenCode


def test_a6_prompt_blocked_no_worker_and_config_error(tmp_path):
    # no_worker: tạo phiên qua store trực tiếp (API tạo bị chặn), prompt 409.
    site = make_a6_site(tmp_path, with_worker=False)
    headers = signed_in(site)
    assert info(site)["reason"] == "no_worker"
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    store.create_chat_session("sess-a6", None, "default", "A6", kind="chat")
    store.close()
    session_dir = tmp_path / "chat-sessions" / "sess-a6"
    session_dir.mkdir(parents=True)
    (session_dir / "opencode.json").write_text("{}", encoding="utf-8")
    prompt = site["client"].post("/api/chat/sessions/sess-a6/prompt",
                                 headers=headers, json={"text": "làm đi"})
    create = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert prompt.status_code == 409 and create.status_code == 409
    assert prompt.json()["error"] == create.json()["error"]
    assert "chưa có worker" in prompt.json()["error"]

    # config_error: phiên có sẵn, config hỏng → prompt 409 khớp cổng tạo.
    site2 = make_a6_site(tmp_path / "s2")
    headers2 = signed_in(site2)
    made = create_session(site2, headers2)
    corrupt_config(site2)
    poll_info(site2, lambda r: r["reason"] == "config_error")
    prompt2 = site2["client"].post(
        f"/api/chat/sessions/{made['kite_session_id']}/prompt",
        headers=headers2, json={"text": "làm đi"})
    create2 = site2["client"].post("/api/chat/sessions", headers=headers2, json={})
    assert prompt2.status_code == 409 and create2.status_code == 409
    assert prompt2.json()["error"] == create2.json()["error"]
    assert "cấu hình" in prompt2.json()["error"]

    # D6: config không phải UTF-8 (load_config không bọc UnicodeDecodeError
    # thành ConfigError) vẫn phải là config_error ở cả ba cổng — prompt
    # không được báo gateway_down lệch với info.
    site2["config"].write_bytes(BAD_UTF8)
    stat = site2["config"].stat()
    os.utime(site2["config"], ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    poll_info(site2, lambda r: r["reason"] == "config_error"
              and "UnicodeDecodeError" in (r["setup_error"] or ""))
    prompt3 = site2["client"].post(
        f"/api/chat/sessions/{made['kite_session_id']}/prompt",
        headers=headers2, json={"text": "làm đi"})
    create3 = site2["client"].post("/api/chat/sessions", headers=headers2, json={})
    assert prompt3.status_code == 409 and create3.status_code == 409
    assert prompt3.json()["error"] == create3.json()["error"]
    assert "cấu hình" in prompt3.json()["error"]


def test_a6_prompt_messages_stop_happy_and_validation(site):
    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]

    messages = client.get(f"/api/chat/sessions/{sid}/messages")
    assert messages.status_code == 200, messages.text
    assert messages.json()["message_count"] == 1
    assert [s["opencode_session_id"] for s in messages.json()["sessions"]] == ["oc-1", "oc-2"]

    prompt = client.post(f"/api/chat/sessions/{sid}/prompt",
                         headers=headers, json={"text": "làm đi"})
    assert prompt.status_code == 200, prompt.text
    assert prompt.json()["accepted"] is True
    assert prompt.json()["opencode_session_id"] == "oc-2"  # mới nhất theo time.created
    assert site["opencode"].prompt_calls == [("oc-2", "làm đi")]

    stop = client.post(f"/api/chat/sessions/{sid}/stop", headers=headers, json={})
    assert stop.status_code == 200 and stop.json()["stopped"] is True
    assert site["opencode"].interrupt_calls == ["oc-2"]

    for body in ({"text": "  "}, {"text": 123}, {}, {"text": "x", "agent": 5},
                 {"text": "x", "opencode_session_id": 7}):
        response = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers, json=body)
        assert response.status_code == 400, (body, response.text)
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json=[1]).status_code == 400
    bad_json = client.post(f"/api/chat/sessions/{sid}/prompt",
                           headers={**headers, "Content-Type": "application/json"},
                           content=b"{hong")
    assert bad_json.status_code == 400
    foreign = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                          json={"text": "x", "opencode_session_id": "oc-cua-phien-khac"})
    assert foreign.status_code == 404
    # D4: lone surrogate → 400 rõ nghĩa, không phải 502/codec thô.
    surrogate = client.post(f"/api/chat/sessions/{sid}/prompt",
                            headers={**headers, "Content-Type": "application/json"},
                            content=b'{"text":"\\ud800"}')
    assert surrogate.status_code == 400, surrogate.text
    assert "UTF-8" in surrogate.json()["error"]


def test_a6_prompt_archived_missing_dir_and_opencode_down(site):
    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]

    # Thư mục session mất opencode.json → 409 (tạo session mới).
    (Path(made["directory"]) / "opencode.json").unlink()
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json={"text": "x"}).status_code == 409
    assert client.get(f"/api/chat/sessions/{sid}/messages").status_code == 409
    (Path(made["directory"]) / "opencode.json").write_text("{}", encoding="utf-8")

    # OpenCode sập → 502 đúng nghĩa ở cả ba đường.
    site["opencode"].down = True
    assert client.get(f"/api/chat/sessions/{sid}/messages").status_code == 502
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json={"text": "x"}).status_code == 502
    assert client.post(f"/api/chat/sessions/{sid}/stop", headers=headers,
                       json={}).status_code == 502
    site["opencode"].down = False

    # Archived: prompt/stop 409, lịch sử vẫn đọc được.
    assert client.post(f"/api/chat/sessions/{sid}/archive", headers=headers).status_code == 200
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json={"text": "x"}).status_code == 409
    assert client.post(f"/api/chat/sessions/{sid}/stop", headers=headers,
                       json={}).status_code == 409
    assert client.get(f"/api/chat/sessions/{sid}/messages").status_code == 200

    # Stop khi chưa có session OpenCode nào → 404.
    site["opencode"].sessions = []
    made2 = create_session(site, headers)
    assert client.post(f"/api/chat/sessions/{made2['kite_session_id']}/stop",
                       headers=headers, json={}).status_code == 404
    created = client.post(f"/api/chat/sessions/{made2['kite_session_id']}/prompt",
                          headers=headers, json={"text": "bắt đầu"})
    assert created.status_code == 200 and created.json()["opencode_session_id"] == "oc-new"


def test_a6_prompt_gate_router_taxonomy(tmp_path):
    """Cổng _chat_blocked ở tầng router: từng trạng thái worker_source →
    409 đúng thông điệp; gateway_state unknown thì không chặn (nhất quán
    với /api/chat/info: không bằng chứng thì không khẳng định)."""
    ready_row = {"id": "w1", "label": "W1", "type": "kaggle", "brand": "Kaggle",
                 "models": ["m1"], "enabled": True, "alive": True, "in_gateway": True,
                 "busy": False, "loaded_model": "m1", "draining": False,
                 "seconds_since_heartbeat": 1.0}

    def prompt_with(rows, gateway_up=True):
        client = _make_client(tmp_path, worker_rows=rows, opencode=FakeOpenCode(),
                              gateway_up=gateway_up)
        return client.post(f"/api/chat/sessions/{ROUTER_SID}/prompt", json={"text": "x"})

    no_models = prompt_with([{**ready_row, "enabled": False}])
    assert no_models.status_code == 409 and "chưa có worker" in no_models.json()["detail"]
    down = prompt_with([ready_row], gateway_up=False)
    assert down.status_code == 409 and "gateway không trả lời" in down.json()["detail"]
    pending = prompt_with([{**ready_row, "in_gateway": False, "gateway_state": "not_loaded"}])
    assert pending.status_code == 409 and "gateway chưa nạp" in pending.json()["detail"]
    unknown = prompt_with([{**ready_row, "in_gateway": False, "gateway_state": "unknown"}])
    assert unknown.status_code == 200, unknown.text


# ================================================================== CONTEXT 3 TẦNG
def _enqueue(site, sid: str, env_id: str, goal: str, task_id="task-a6") -> None:
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    store.enqueue(ScheduledTask(
        task_id=task_id, role="coder", model_id=None, repo_head="h", branch="b",
        payload_json=json.dumps({"goal": goal}), estimated_gpu_seconds=60,
        priority=1, created_at=100.0, chat_session_id=sid, environment_id=env_id,
        main_repo=str(site["path"])))
    store.close()


def _assert_context_shape(body: dict) -> None:
    assert body["token_cap"] == 32000
    assert [t["key"] for t in body["tiers"]] == ["repo", "session", "task"]
    total = 0
    for tier in body["tiers"]:
        assert isinstance(tier["tokens"], int) and tier["tokens"] >= 0
        assert isinstance(tier["chars"], int) and tier["chars"] >= 0
        assert tier["tokens"] == estimate_tokens(tier["chars"])
        assert math.isfinite(tier["tokens"])
        total += tier["tokens"]
    assert body["total_tokens"] == total
    assert body["over_cap"] is (total > 32000)


def test_a6_context_three_tiers_and_cap(site):
    headers = signed_in(site)
    env = make_env(site, headers)
    (env["repo"] / ".kite.md").write_text("# Repo\n" + "x" * 400, encoding="utf-8")
    made = create_session(site, headers, environment_id=env["id"], title="Phiên A6")
    sid = made["kite_session_id"]
    _enqueue(site, sid, env["id"], "sửa lỗi đăng nhập")
    response = site["client"].get(f"/api/chat/sessions/{sid}/context")
    assert response.status_code == 200, response.text
    body = strict_json(response.text)
    _assert_context_shape(body)
    tiers = {t["key"]: t for t in body["tiers"]}
    assert tiers["repo"]["present"] is True and tiers["repo"]["chars"] == len("# Repo\n" + "x" * 400)
    assert tiers["session"]["present"] is True
    assert "Phiên A6" in (tiers["session"]["detail"] or "")
    assert tiers["task"]["present"] is True
    assert tiers["task"]["tasks"][0]["goal"] == "sửa lỗi đăng nhập"
    assert body["over_cap"] is False

    # Vượt trần: goal rất dài → over_cap true, token vẫn nguyên không âm.
    _enqueue(site, sid, env["id"], "y" * 200_000, task_id="task-a6-big")
    body2 = strict_json(site["client"].get(f"/api/chat/sessions/{sid}/context").text)
    _assert_context_shape(body2)
    assert body2["over_cap"] is True and body2["total_tokens"] > 32000


def test_a6_context_default_and_missing_data(site):
    headers = signed_in(site)
    made = create_session(site, headers)
    body = site["client"].get(
        f"/api/chat/sessions/{made['kite_session_id']}/context").json()
    _assert_context_shape(body)
    tiers = {t["key"]: t for t in body["tiers"]}
    assert tiers["repo"]["present"] is False and "Default" in (tiers["repo"]["note"] or "")
    assert tiers["task"]["present"] is False
    assert tiers["repo"]["tokens"] == 0 and tiers["task"]["tokens"] == 0


def test_a6_context_non_utf8_files_degrade(site):
    """D1: .kite.md / AGENTS.md không phải UTF-8 → context vẫn 200, tầng
    vẫn present (đọc replace như chat_store.measure_context), không 400/500."""
    headers = signed_in(site)
    env = make_env(site, headers)
    (env["repo"] / ".kite.md").write_bytes(BAD_UTF8)
    made = create_session(site, headers, environment_id=env["id"])
    sid = made["kite_session_id"]
    (Path(made["directory"]) / "AGENTS.md").write_bytes(BAD_UTF8)
    response = site["client"].get(f"/api/chat/sessions/{sid}/context")
    assert response.status_code == 200, response.text
    body = strict_json(response.text)
    _assert_context_shape(body)
    tiers = {t["key"]: t for t in body["tiers"]}
    assert tiers["repo"]["present"] is True and tiers["repo"]["chars"] > 0
    assert tiers["session"]["present"] is True and tiers["session"]["chars"] > 0

    # .kite.md là thư mục → tầng repo trống kèm note, vẫn 200.
    (env["repo"] / ".kite.md").unlink()
    (env["repo"] / ".kite.md").mkdir()
    body2 = site["client"].get(f"/api/chat/sessions/{sid}/context").json()
    tiers2 = {t["key"]: t for t in body2["tiers"]}
    assert tiers2["repo"]["present"] is False


def test_a6_context_stat_race_degrades(tmp_path, monkeypatch):
    """D3: file session biến mất giữa iterdir và stat → bỏ qua file đó,
    context vẫn 200 (như guard V1-9b của list_plans)."""
    client = _make_client(tmp_path)
    real_stat = Path.stat
    calls = {"agents": 0}

    def flaky_stat(self, *args, **kwargs):
        # Lần stat đầu (is_file) còn thấy file; lần stat thứ hai (đo size)
        # file đã biến mất — đúng cửa sổ đua D3.
        if self.name == "AGENTS.md":
            calls["agents"] += 1
            if calls["agents"] >= 2:
                raise FileNotFoundError("vừa bị xóa")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)
    response = client.get(f"/api/chat/sessions/{ROUTER_SID}/context")
    assert response.status_code == 200, response.text
    tiers = {t["key"]: t for t in response.json()["tiers"]}
    assert all(f["name"] != "AGENTS.md" for f in tiers["session"]["files"])


# ================================================================== KẾ HOẠCH + LỊCH
def test_a6_plan_without_schedule_means_no_schedule(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/chat/plans").json() == {"plans": []}
    created = client.post("/api/chat/plans", headers=headers,
                          json={"name": "ke-hoach.md", "content": "# Kế hoạch\n"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["schedule"] is None and body["schedules"] == []
    assert body["name"] == "ke-hoach.md" and body["chars"] == len("# Kế hoạch\n")
    assert client.get("/api/schedules").json() == {"schedules": []}
    got = client.get("/api/chat/plans/ke-hoach.md")
    assert got.status_code == 200 and got.json()["content"] == "# Kế hoạch\n"
    assert got.json()["schedules"] == []


def test_a6_plan_weekly_schedule_contract(site):
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/chat/plans", headers=headers, json={
        "name": "tuan.md", "content": "# Tuần\n",
        "schedule": {"weekdays": [1, 3, 5], "run_at": "09:00"}})
    assert created.status_code == 201, created.text
    schedule = created.json()["schedule"]
    assert schedule["kind"] == "weekly" and schedule["weekdays"] == [1, 3, 5]
    assert schedule["run_at"] == "09:00" and schedule["status"] == "enabled"
    nxt = datetime.fromtimestamp(schedule["next_run"], BANGKOK)
    assert nxt.isoweekday() in (1, 3, 5) and (nxt.hour, nxt.minute) == (9, 0)
    assert nxt.timestamp() > time.time() - 120
    listed = client.get("/api/schedules").json()["schedules"]
    assert [s["id"] for s in listed] == [schedule["id"]]
    got = client.get("/api/chat/plans/tuan.md").json()
    assert got["schedules"] == [schedule["id"]]
    # Xóa plan kéo theo lịch.
    deleted = client.delete("/api/chat/plans/tuan.md", headers=headers)
    assert deleted.status_code == 200 and deleted.json()["schedules_deleted"] == 1
    assert client.get("/api/schedules").json() == {"schedules": []}
    assert client.delete("/api/chat/plans/tuan.md", headers=headers).status_code == 404


@pytest.mark.parametrize("schedule", [
    {"weekdays": [], "run_at": "09:00"},
    {"weekdays": [0], "run_at": "09:00"},
    {"weekdays": [8], "run_at": "09:00"},
    {"weekdays": [True], "run_at": "09:00"},
    {"weekdays": ["1"], "run_at": "09:00"},
    {"weekdays": [1.5], "run_at": "09:00"},
    {"weekdays": "135", "run_at": "09:00"},
    {"run_at": "09:00"},
    {"weekdays": [1], "run_at": "25:00"},
    {"weekdays": [1], "run_at": "9:00"},
    {"weekdays": [1], "run_at": "09:60"},
    {"weekdays": [1], "run_at": "0900"},
    {"weekdays": [1]},
    {"weekdays": [1], "run_at": 900},
    "khong-phai-object",
])
def test_a6_plan_bad_schedule_is_400_and_leaves_nothing(site, schedule):
    headers = signed_in(site)
    response = site["client"].post("/api/chat/plans", headers=headers, json={
        "name": "hong.md", "content": "x", "schedule": schedule})
    assert response.status_code == 400, (schedule, response.text)
    assert not (site["path"] / "chat-plans" / "hong.md").exists()
    assert site["client"].get("/api/schedules").json() == {"schedules": []}


@pytest.mark.parametrize("name", [
    # "a"*121 + ".md" = 124 ký tự, vượt trần 123 của _PLAN_NAME
    # (1 + 119 + ".md"); biên đúng 123 khóa ở test_a6_l3_plan_schedule_edges.
    "../x.md", "a/b.md", "noext", ".md", "a..md", "kế-hoạch.md", "a" * 121 + ".md", "",
])
def test_a6_plan_bad_names_are_400(site, name):
    headers = signed_in(site)
    response = site["client"].post("/api/chat/plans", headers=headers,
                                   json={"name": name, "content": "x"})
    assert response.status_code == 400, (name, response.text)


def test_a6_plan_crud_contract(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/chat/plans", headers=headers,
                       json={"name": "a.md", "content": "x"}).status_code == 201
    assert client.post("/api/chat/plans", headers=headers,
                       json={"name": "a.md", "content": "y"}).status_code == 409
    assert client.post("/api/chat/plans", headers=headers,
                       json={"name": "b.md", "content": 5}).status_code == 400
    assert client.post("/api/chat/plans", headers=headers,
                       json={"name": "b.md", "content": "x" * 200_001}).status_code == 400
    # D4: surrogate → 400 rõ nghĩa.
    surrogate = client.post("/api/chat/plans",
                            headers={**headers, "Content-Type": "application/json"},
                            content=b'{"name":"b.md","content":"\\ud800"}')
    assert surrogate.status_code == 400 and "UTF-8" in surrogate.json()["error"]
    assert not (site["path"] / "chat-plans" / "b.md").exists()

    patched = client.patch("/api/chat/plans/a.md", headers=headers, json={"content": "mới\n"})
    assert patched.status_code == 200 and patched.json()["content"] == "mới\n"
    assert client.patch("/api/chat/plans/a.md", headers=headers,
                        json={"content": "x", "schedule": {}}).status_code == 400
    assert client.patch("/api/chat/plans/khong-co.md", headers=headers,
                        json={"content": "x"}).status_code == 404
    assert client.get("/api/chat/plans/khong-co.md").status_code == 404
    assert client.get("/api/chat/plans/..%2Fx.md").status_code in (400, 404)
    assert client.get("/api/chat/plans/noext").status_code == 400


def test_a6_plan_non_utf8_and_blocked_dir(site):
    """D1/D2: một file plan hỏng UTF-8 không được làm hỏng cả danh sách;
    đọc riêng file hỏng → 409 rõ nghĩa; thư mục chat-plans bị chặn bởi
    file thường → tạo plan 409, không 500."""
    signed_in(site)
    client = site["client"]
    plans = site["path"] / "chat-plans"
    plans.mkdir()
    (plans / "hong.md").write_bytes(BAD_UTF8)
    (plans / "tot.md").write_text("# Tốt\n", encoding="utf-8")
    listed = client.get("/api/chat/plans")
    assert listed.status_code == 200, listed.text
    names = {p["name"] for p in listed.json()["plans"]}
    assert names == {"hong.md", "tot.md"}
    assert client.get("/api/chat/plans/tot.md").status_code == 200
    corrupt = client.get("/api/chat/plans/hong.md")
    assert corrupt.status_code == 409, corrupt.text
    assert "UTF-8" in corrupt.json()["error"]

    site2 = make_a6_site(site["path"] / "s2")
    headers2 = signed_in(site2)
    (site2["path"] / "chat-plans").write_text("file chan", encoding="utf-8")
    blocked = site2["client"].post("/api/chat/plans", headers=headers2,
                                   json={"name": "a.md", "content": "x"})
    assert blocked.status_code == 409, blocked.text
    assert site2["client"].get("/api/chat/plans").json() == {"plans": []}


def test_a6_plan_schedule_store_error_is_409_no_orphan(tmp_path, monkeypatch):
    """Kho lịch lỗi lúc tạo lịch kèm plan: 409 và file plan vừa tạo bị gỡ,
    không để kế hoạch mồ côi không lịch, không 500."""
    from poc.kaggle_worker.store import StoreError

    def boom(self, **kwargs):
        raise StoreError("could not create schedule: disk full (fake)")

    monkeypatch.setattr(ScheduleStore, "create", boom)
    client = _make_client(tmp_path)
    response = client.post("/api/chat/plans", json={
        "name": "mo-coi.md", "content": "x",
        "schedule": {"weekdays": [1], "run_at": "09:00"}})
    assert response.status_code == 409, response.text
    assert not (tmp_path / "chat-plans" / "mo-coi.md").exists()


def test_a6_schedules_api_contract(site):
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/schedules", headers=headers, json={
        "plan_path": "plans/a.md", "kind": "weekly", "run_at": "08:30", "weekdays": [2, 4]})
    assert created.status_code == 201, created.text
    schedule = created.json()
    assert schedule["status"] == "enabled" and schedule["next_run"] is not None
    nxt = datetime.fromtimestamp(schedule["next_run"], BANGKOK)
    assert nxt.isoweekday() in (2, 4) and (nxt.hour, nxt.minute) == (8, 30)

    once = client.post("/api/schedules", headers=headers, json={
        "plan_path": "plans/a.md", "kind": "once", "run_at": "23:59"})
    assert once.status_code == 201, once.text
    assert (once.json()["status"] == "expired") is (once.json()["next_run"] is None)

    for body in (
            {"kind": "weekly", "run_at": "08:00", "weekdays": [1]},
            {"plan_path": "p.md", "run_at": "08:00"},
            {"plan_path": "p.md", "kind": "weekly"},
            {"plan_path": "p.md", "kind": "monthly", "run_at": "08:00"},
            {"plan_path": "p.md", "kind": "weekly", "run_at": "08:00", "weekdays": []},
            {"plan_path": "p.md", "kind": "daily", "run_at": "08:00", "weekdays": [1]},
            {"plan_path": "p.md", "kind": "weekly", "run_at": "08:00", "weekdays": [0]},
            {"plan_path": "p.md", "kind": "weekly", "run_at": "8:00", "weekdays": [1]},
            {"plan_path": "   ", "kind": "daily", "run_at": "08:00"},
            {"plan_path": 5, "kind": "daily", "run_at": "08:00"},
            {"plan_path": "p.md", "kind": "daily", "run_at": "08:00", "weekdays": None, "x": 1},
    ):
        response = client.post("/api/schedules", headers=headers, json=body)
        # Trường lạ ở create bị bỏ qua theo thiết kế hiện tại (chỉ PATCH mới
        # cấm trường lạ) — case cuối chỉ khóa là không 500.
        assert response.status_code in (201, 400), (body, response.text)
        if "x" not in body:
            assert response.status_code == 400, (body, response.text)
    surrogate = client.post("/api/schedules",
                            headers={**headers, "Content-Type": "application/json"},
                            content=b'{"plan_path":"\\ud800.md","kind":"daily","run_at":"08:00"}')
    assert surrogate.status_code == 400 and "UTF-8" in surrogate.json()["error"]

    sid = schedule["id"]
    assert client.get(f"/api/schedules/{sid}").json()["id"] == sid
    assert client.get("/api/schedules/khong-co").status_code == 404
    disabled = client.patch(f"/api/schedules/{sid}", headers=headers, json={"status": "disabled"})
    assert disabled.status_code == 200 and disabled.json()["status"] == "disabled"
    assert client.patch(f"/api/schedules/{sid}", headers=headers,
                        json={"status": "expired"}).status_code == 400
    assert client.patch(f"/api/schedules/{sid}", headers=headers,
                        json={"next_run": 1}).status_code == 400
    assert client.patch("/api/schedules/khong-co", headers=headers,
                        json={"status": "disabled"}).status_code == 404
    assert client.patch(f"/api/schedules/{sid}", headers=headers,
                        json={"run_at": "25:00"}).status_code == 400
    to_daily = client.patch(f"/api/schedules/{sid}", headers=headers,
                            json={"kind": "daily", "weekdays": [], "status": "enabled"})
    assert to_daily.status_code == 200, to_daily.text
    assert to_daily.json()["kind"] == "daily" and to_daily.json()["status"] == "enabled"
    assert client.delete(f"/api/schedules/{sid}", headers=headers).status_code == 200
    assert client.get(f"/api/schedules/{sid}").status_code == 404
    assert client.delete(f"/api/schedules/{sid}", headers=headers).status_code == 404


class _FakeStarter:
    def __init__(self):
        self.created: list[tuple] = []
        self.prompts: list[tuple] = []
        self.fail = False

    def create_session(self, directory: str, title: str) -> str:
        if self.fail:
            raise RuntimeError("opencode down (fake)")
        self.created.append((directory, title))
        return "oc-plan-1"

    def send_prompt(self, session_id: str, prompt: str) -> None:
        self.prompts.append((session_id, prompt))


def test_a6_due_plan_triggers_once_in_chat_dir(site):
    """Lịch đến hạn: engine kích hoạt đúng 1 lần — session OpenCode trong
    thư mục chat legacy, prompt trỏ đúng file kế hoạch đã tạo qua API,
    next_run tiến tới lần khớp tiếp theo; chạy lại cùng thời điểm không
    kích hoạt lần hai. Kích hoạt hỏng thì lịch vẫn đến hạn để thử lại."""
    headers = signed_in(site)
    created = site["client"].post("/api/chat/plans", headers=headers, json={
        "name": "chay.md", "content": "# Chạy\n",
        "schedule": {"weekdays": [1, 2, 3, 4, 5, 6, 7], "run_at": "09:00"}})
    assert created.status_code == 201, created.text
    schedule_id = created.json()["schedule"]["id"]
    plan_path = str(site["path"] / "chat-plans" / "chay.md")
    now = time.time()
    with sqlite3.connect(site["path"] / "scheduler.sqlite3") as db:
        db.execute("UPDATE schedules SET next_run = ? WHERE id = ?", (now - 60, schedule_id))

    chat_dir = site["path"] / "kite-chat"
    chat_dir.mkdir(exist_ok=True)
    (chat_dir / "opencode.json").write_text("{}", encoding="utf-8")
    store = ScheduleStore(site["path"] / "scheduler.sqlite3")
    starter = _FakeStarter()
    engine = SchedulerEngine(store, chat_dir=chat_dir, starter=starter, clock=lambda: now)

    summary = asyncio.run(engine.run_once(now=now))
    assert len(summary["ran"]) == 1 and summary["errors"] == [], summary
    assert starter.created == [(str(chat_dir), f"Kế hoạch: {plan_path}")]
    assert starter.prompts[0][0] == "oc-plan-1" and plan_path in starter.prompts[0][1]
    after = store.get(schedule_id)
    assert after.last_run == now and after.next_run is not None and after.next_run > now
    nxt = datetime.fromtimestamp(after.next_run, BANGKOK)
    assert (nxt.hour, nxt.minute) == (9, 0)

    again = asyncio.run(engine.run_once(now=now))
    assert again["ran"] == [] and len(starter.created) == 1

    # Kích hoạt hỏng: lịch vẫn đến hạn (next_run không tiến), thử lại được.
    with sqlite3.connect(site["path"] / "scheduler.sqlite3") as db:
        db.execute("UPDATE schedules SET next_run = ?, last_run = NULL WHERE id = ?",
                   (now - 60, schedule_id))
    starter.fail = True
    failed = asyncio.run(engine.run_once(now=now))
    assert failed["ran"] == [] and len(failed["errors"]) == 1
    assert store.get(schedule_id).next_run == pytest.approx(now - 60)
    starter.fail = False
    retried = asyncio.run(engine.run_once(now=now))
    assert len(retried["ran"]) == 1


# ================================================================== BÁO CÁO THƯ KÝ
def test_a6_secretary_reports_contract(site):
    signed_in(site)
    client = site["client"]
    assert client.get("/api/chat/secretary/reports").json() == {"reports": []}
    assert client.get("/api/secretary/reports").json() == {"reports": []}
    assert client.get("/api/chat/secretary/reports/2026-11-29").status_code == 404
    for bad in ("29-11-2026", "2026-13-01", "2026-02-30", "2026-1-1", "x", "2026-11-29x"):
        assert client.get(f"/api/chat/secretary/reports/{bad}").status_code == 400, bad
        assert client.get(f"/api/secretary/reports/{bad}").status_code == 400, bad
    traversal = client.get("/api/chat/secretary/reports/..%2F..%2Fconfig.json")
    assert traversal.status_code in (400, 404) and "providers" not in traversal.text

    sec_mod.save_report(site["path"], date(2026, 11, 29), "# Báo cáo 29\n\nNội dung 29.\n")
    sec_mod.save_report(site["path"], date(2026, 11, 30), "# Báo cáo 30\n\nNội dung 30.\n")
    (site["path"] / "secretary" / "reports" / "2026-13-99.md").write_text("x", encoding="utf-8")
    listed = client.get("/api/chat/secretary/reports").json()["reports"]
    assert [r["date"] for r in listed] == ["2026-11-30", "2026-11-29"]  # mới nhất trước
    assert listed[0]["title"] == "Báo cáo 30"
    got = client.get("/api/chat/secretary/reports/2026-11-29")
    assert got.status_code == 200 and "Nội dung 29." in got.json()["markdown"]
    assert client.get("/api/secretary/reports/2026-11-29").json() == got.json()


def test_a6_secretary_report_non_utf8_degrades(site):
    """D1: file báo cáo hỏng UTF-8 → danh sách vẫn 200, đọc vẫn 200 (replace)."""
    signed_in(site)
    reports = site["path"] / "secretary" / "reports"
    reports.mkdir(parents=True)
    (reports / "2026-11-29.md").write_bytes(BAD_UTF8)
    (reports / "2026-11-30.md").write_text("# Báo cáo 30\n", encoding="utf-8")
    listed = site["client"].get("/api/chat/secretary/reports")
    assert listed.status_code == 200, listed.text
    assert {r["date"] for r in listed.json()["reports"]} == {"2026-11-29", "2026-11-30"}
    got = site["client"].get("/api/chat/secretary/reports/2026-11-29")
    assert got.status_code == 200, got.text
    assert got.json()["date"] == "2026-11-29"


# ================================================================== AGENT TRƯỞNG + D2
def test_a6_lead_agents_contract(site):
    headers = signed_in(site)
    client = site["client"]
    body = client.get("/api/chat/lead-agents").json()
    assert body["gateway_up"] is True
    agents = {a["worker_id"]: a for a in body["lead_agents"]}
    assert "kaggle-han" in agents and agents["kaggle-han"]["ready"] is True
    assert body["ready_count"] == sum(1 for a in body["lead_agents"] if a["ready"])
    site["gateway"].mode = "down"
    down = client.get("/api/chat/lead-agents").json()
    assert down["gateway_up"] is False
    assert all(a["ready"] is False for a in down["lead_agents"])
    site["gateway"].mode = "loaded"

    made = create_session(site, headers)
    sid = made["kite_session_id"]
    assert client.get(f"/api/chat/sessions/{sid}/lead-agent").json()["worker_id"] is None
    assert client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                       json={"worker_id": "khong-co"}).status_code == 404
    assert client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                       json={"worker_id": "  "}).status_code == 400
    assert client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                       json={"worker_id": 5}).status_code == 400
    chosen = client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                         json={"worker_id": "kaggle-han"})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["worker_id"] == "kaggle-han" and chosen.json()["ready"] is True
    assert client.get(f"/api/chat/sessions/{sid}/lead-agent").json()["worker_id"] == "kaggle-han"
    cleared = client.delete(f"/api/chat/sessions/{sid}/lead-agent", headers=headers)
    assert cleared.status_code == 200 and cleared.json()["cleared"] is True
    assert client.get(f"/api/chat/sessions/{sid}/lead-agent").json()["worker_id"] is None
    assert client.post(f"/api/chat/sessions/{'d' * 32}/lead-agent", headers=headers,
                       json={"worker_id": "kaggle-han"}).status_code == 404
    assert client.post(f"/api/chat/sessions/{sid}/archive", headers=headers).status_code == 200
    assert client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                       json={"worker_id": "kaggle-han"}).status_code == 409


def test_a6_d2_status_contract(site):
    signed_in(site)
    body = site["client"].get("/api/chat/d2/task-1")
    assert body.status_code == 200, body.text
    assert body.json()["patch_present"] is False and body.json()["patch_sha256"] is None
    assert site["client"].get("/api/chat/d2/missing").status_code == 404


# ================================================================== QUÉT SECRET TOÀN BỀ MẶT
def test_a6_no_secret_leaks_across_surface(site):
    headers = signed_in(site)
    client = site["client"]
    env = make_env(site, headers)
    made = create_session(site, headers, environment_id=env["id"])
    sid = made["kite_session_id"]
    texts: list[str] = []
    for route in ("/api/chat/info", "/api/chat/sessions", f"/api/chat/sessions/{sid}/moves",
                  f"/api/chat/sessions/{sid}/context", f"/api/chat/sessions/{sid}/messages",
                  f"/api/chat/sessions/{sid}/lead-agent", "/api/chat/lead-agents",
                  "/api/chat/plans", "/api/chat/secretary/reports", "/api/schedules",
                  "/api/chat/d2/task-1"):
        response = client.get(route)
        assert response.status_code == 200, (route, response.text)
        texts.append(response.text)
    created = client.post("/api/chat/plans", headers=headers, json={
        "name": "quet.md", "content": "# Quét\n",
        "schedule": {"weekdays": [1], "run_at": "07:00"}})
    assert created.status_code == 201
    texts.append(created.text)
    texts.append(client.get("/api/chat/plans/quet.md").text)
    prompt = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                         json={"text": "kiểm tra"})
    assert prompt.status_code == 200
    texts.append(prompt.text)
    for method, route, payload in (
            ("post", "/api/chat/sessions", {"environment_id": "khong-co"}),
            ("post", f"/api/chat/sessions/{sid}/prompt", {"text": ""}),
            ("post", "/api/chat/plans", {"name": "../x.md", "content": "x"}),
            ("post", "/api/schedules", {"plan_path": "p.md", "kind": "x", "run_at": "08:00"})):
        texts.append(client.request(method, route, headers=headers, json=payload).text)
    texts.append(json.dumps(site["store"].audit_rows()))
    assert_no_secrets(*texts)
    # setup_error của info không mang đường dẫn máy chủ.
    report = info(site)
    assert str(site["path"]) not in (report["setup_error"] or "")


# ================================================================== LƯỢT 3 (probe 04/12, /tmp/probe_a6_l3.py)
def test_a6_l3_opencode_huge_created_degrades(tmp_path):
    """D7: OpenCode trả time.created là số nguyên khổng lồ (10**400) hoặc
    NaN, và một mục không có id mang dấu thời gian mới nhất: prompt/stop
    không 500 (float() tràn) và chọn đúng session thật mới nhất thay vì
    bị mục không-id che mất."""
    huge = FakeOpenCode(sessions=[
        {"id": "oc-old", "time": {"created": 100}},
        {"id": "oc-huge", "time": {"created": 10 ** 400}},
        {"id": "oc-nan", "time": {"created": float("nan")}},
        {"time": {"created": 999}},
    ])
    client = _make_client(tmp_path, opencode=huge)
    prompt = client.post(f"/api/chat/sessions/{ROUTER_SID}/prompt", json={"text": "hi"})
    assert prompt.status_code == 200, prompt.text
    assert prompt.json()["opencode_session_id"] == "oc-old"
    stop = client.post(f"/api/chat/sessions/{ROUTER_SID}/stop", json={})
    assert stop.status_code == 200, stop.text
    assert stop.json()["opencode_session_id"] == "oc-old"


def test_a6_l3_delete_plan_schedule_store_error_409(tmp_path, monkeypatch):
    """D8: kho lịch lỗi lúc xóa lịch kèm plan → 409 và file plan còn nguyên
    để thử lại, không 500 trần."""
    from poc.kaggle_worker.store import StoreError

    def boom(self, schedule_id):
        raise StoreError("could not delete schedule: disk full (fake)")

    client = _make_client(tmp_path)
    created = client.post("/api/chat/plans", json={
        "name": "del.md", "content": "x",
        "schedule": {"weekdays": [1], "run_at": "09:00"}})
    assert created.status_code == 201, created.text
    monkeypatch.setattr(ScheduleStore, "delete", boom)
    response = client.delete("/api/chat/plans/del.md")
    assert response.status_code == 409, response.text
    assert (tmp_path / "chat-plans" / "del.md").exists()


def test_a6_l3_lead_agent_surrogate_worker_400(site):
    """D9: worker_id lone surrogate → 400 rõ nghĩa UTF-8, không lỗi codec
    thô vọng lại trong thông điệp."""
    headers = signed_in(site)
    made = create_session(site, headers)
    response = site["client"].post(
        f"/api/chat/sessions/{made['kite_session_id']}/lead-agent",
        headers={**headers, "Content-Type": "application/json"},
        content=b'{"worker_id":"\\ud800"}')
    assert response.status_code == 400, response.text
    assert "UTF-8" in response.json()["error"]


def test_a6_l3_weekdays_deduped_sorted(site):
    """D10: weekdays là tập thứ — [3, 1, 3] lưu thành [1, 3] ở cả tạo plan
    kèm lịch lẫn PATCH lịch trực tiếp."""
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/chat/plans", headers=headers, json={
        "name": "dup.md", "content": "x",
        "schedule": {"weekdays": [3, 1, 3], "run_at": "09:00"}})
    assert created.status_code == 201, created.text
    assert created.json()["schedule"]["weekdays"] == [1, 3]
    sid = created.json()["schedule"]["id"]
    patched = client.patch(f"/api/schedules/{sid}", headers=headers,
                           json={"weekdays": [5, 5, 2]})
    assert patched.status_code == 200, patched.text
    assert patched.json()["weekdays"] == [2, 5]


def test_a6_l3_context_iterdir_error_degrades(tmp_path, monkeypatch):
    """D11: thư mục session mất quyền đọc (iterdir ném OSError) → context
    vẫn 200 với tầng session trống, không 500."""
    client = _make_client(tmp_path)
    orig_iterdir = Path.iterdir

    def flaky(self):
        if self.name == ROUTER_SID:
            raise PermissionError("mat quyen doc (fake)")
        return orig_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", flaky)
    response = client.get(f"/api/chat/sessions/{ROUTER_SID}/context")
    assert response.status_code == 200, response.text
    tiers = {t["key"]: t for t in response.json()["tiers"]}
    assert tiers["session"]["files"] == []


def test_a6_l3_d2_patch_vanishes_degrades(tmp_path, monkeypatch):
    """D12: result.patch biến mất giữa is_file và read → d2 vẫn 200 với
    patch_present=false, không 500; patch còn nguyên thì hash đúng."""
    from poc.kaggle_worker import confirm
    from poc.kaggle_worker.backend import task_slug

    client = _make_client(tmp_path)
    task_dir = tmp_path / "tasks" / task_slug("task-x")
    task_dir.mkdir(parents=True)
    patch = task_dir / "result.patch"
    patch.write_bytes(b"diff --git a/x b/x\n")
    got = client.get("/api/chat/d2/task-x")
    assert got.status_code == 200, got.text
    assert got.json()["patch_present"] is True
    assert got.json()["patch_sha256"] == confirm.patch_sha256(b"diff --git a/x b/x\n")

    orig_read = Path.read_bytes

    def flaky(self):
        if self.name == "result.patch":
            raise FileNotFoundError("vua bi xoa (fake race)")
        return orig_read(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    gone = client.get("/api/chat/d2/task-x")
    assert gone.status_code == 200, gone.text
    assert gone.json()["patch_present"] is False and gone.json()["patch_sha256"] is None


def test_a6_l3_session_create_payload_edges(site):
    """Payload lạ ở tạo/chuyển phiên: surrogate/quá dài/kiểu sai → 422 của
    schema (không vọng input), kind hoa → 400, kind có khoảng trắng được
    cắt, trường lạ bị bỏ qua, move thiếu to_env → 422, to_env rỗng → 404."""
    headers = signed_in(site)
    client = site["client"]
    raw = {**headers, "Content-Type": "application/json"}
    assert client.post("/api/chat/sessions", headers=raw,
                       content=b'{"title":"\\ud800"}').status_code == 422
    assert client.post("/api/chat/sessions", headers=headers,
                       json={"title": "x" * 201}).status_code == 422
    assert client.post("/api/chat/sessions", headers=raw,
                       content=b'[1,2]').status_code == 422
    assert client.post("/api/chat/sessions", headers=raw,
                       content=b'').status_code == 422
    assert client.post("/api/chat/sessions", headers=headers,
                       json={"kind": "CHAT"}).status_code == 400
    assert client.post("/api/chat/sessions", headers=headers,
                       json={"environment_id": 5}).status_code == 422
    made = client.post("/api/chat/sessions", headers=headers,
                       json={"kind": " review ", "title": "ok", "unknown_field": {"a": 1}})
    assert made.status_code == 200, made.text
    assert made.json()["kind"] == "review" and made.json()["title"] == "ok"
    sid = made.json()["kite_session_id"]
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={}).status_code == 422
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": ""}).status_code == 404
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=raw,
                       content=b'{"to_env":"\\ud800"}').status_code == 404


def test_a6_l3_plan_schedule_edges(site):
    """Biên lịch của plan: 24:00 → 400 không để lại file; 00:00 Chủ nhật →
    201 next_run đúng 00:00; trường kind/status lạ trong schedule bị bỏ
    qua (luôn weekly/enabled); content rỗng hợp lệ; PATCH {} → 400; DELETE
    traversal không bao giờ xóa được file thật."""
    headers = signed_in(site)
    client = site["client"]
    bad = client.post("/api/chat/plans", headers=headers, json={
        "name": "h24.md", "content": "x",
        "schedule": {"weekdays": [1], "run_at": "24:00"}})
    assert bad.status_code == 400, bad.text
    assert not (site["path"] / "chat-plans" / "h24.md").exists()
    ok = client.post("/api/chat/plans", headers=headers, json={
        "name": "h00.md", "content": "x",
        "schedule": {"weekdays": [7], "run_at": "00:00", "kind": "daily",
                     "status": "disabled"}})
    assert ok.status_code == 201, ok.text
    schedule = ok.json()["schedule"]
    assert schedule["kind"] == "weekly" and schedule["status"] == "enabled"
    nxt = datetime.fromtimestamp(schedule["next_run"], BANGKOK)
    assert nxt.isoweekday() == 7 and (nxt.hour, nxt.minute) == (0, 0)
    empty = client.post("/api/chat/plans", headers=headers,
                        json={"name": "empty.md", "content": ""})
    assert empty.status_code == 201 and empty.json()["chars"] == 0
    # Biên tên plan: đúng 123 ký tự (trần _PLAN_NAME) → 201.
    longest = client.post("/api/chat/plans", headers=headers,
                          json={"name": "b" * 120 + ".md", "content": "x"})
    assert longest.status_code == 201, longest.text
    assert client.patch("/api/chat/plans/empty.md", headers=headers,
                        json={}).status_code == 400
    client.post("/api/chat/plans", headers=headers,
                json={"name": "secret.md", "content": "x"})
    traversal = client.delete("/api/chat/plans/..%2Fsecret.md", headers=headers)
    assert traversal.status_code in (400, 404, 405), traversal.text
    assert client.get("/api/chat/plans/secret.md").status_code == 200


def test_a6_l3_schedules_create_ignores_privileged_fields(site):
    """Tạo lịch trực tiếp: status/id/next_run gửi kèm bị bỏ qua (không
    honored — id tự sinh, status enabled); PATCH {} là no-op 200; chuyển
    daily→weekly thiếu weekdays (kể cả null) → 400."""
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/schedules", headers=headers, json={
        "plan_path": "p.md", "kind": "daily", "run_at": "07:00",
        "status": "disabled", "id": "fixed-id", "next_run": 0})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["id"] != "fixed-id" and body["status"] == "enabled"
    assert body["next_run"] is not None
    noop = client.patch(f"/api/schedules/{body['id']}", headers=headers, json={})
    assert noop.status_code == 200 and noop.json()["next_run"] == body["next_run"]
    assert client.patch(f"/api/schedules/{body['id']}", headers=headers,
                        json={"kind": "weekly"}).status_code == 400
    assert client.patch(f"/api/schedules/{body['id']}", headers=headers,
                        json={"kind": "weekly", "weekdays": None}).status_code == 400
    assert client.get("/api/schedules/" + "x" * 500).status_code == 404


def test_a6_l3_prompt_stop_edges(site):
    """Biên prompt/stop: text 300k ký tự vẫn được nhận (chưa có trần đăng
    ký — xem mục còn mở trong bằng chứng); opencode_session_id rỗng chọn
    session mới nhất; stop với id surrogate → 404; stop body không phải
    object → 400."""
    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    big = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                      json={"text": "x" * 300_000})
    assert big.status_code == 200 and big.json()["accepted"] is True
    empty_id = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                           json={"text": "hi", "opencode_session_id": ""})
    assert empty_id.status_code == 200
    assert empty_id.json()["opencode_session_id"] == "oc-2"
    surrogate = client.post(f"/api/chat/sessions/{sid}/stop",
                            headers={**headers, "Content-Type": "application/json"},
                            content=b'{"opencode_session_id":"\\ud800"}')
    assert surrogate.status_code == 404, surrogate.text
    assert client.post(f"/api/chat/sessions/{sid}/stop", headers=headers,
                       json=[1]).status_code == 400


def test_a6_l3_v13_legacy_broken_sessions_still_work(tmp_path):
    """Hợp đồng V1-3 đã biết (coordinator giữ nguyên, không phải lỗi A6):
    thư mục chat legacy hỏng → info ready=false/chat_setup_failed khóa FE,
    nhưng API phiên vẫn tạo + gửi tin được vì phiên Gói 2 có thư mục riêng."""
    legacy = tmp_path / "kite-chat"
    legacy.write_text("khong phai thu muc\n", encoding="utf-8")
    site = make_a6_site(tmp_path, chat_dir=legacy)
    headers = signed_in(site)
    report = info(site)
    assert report["ready"] is False and report["reason"] == "chat_setup_failed"
    made = site["client"].post("/api/chat/sessions", headers=headers, json={})
    assert made.status_code == 200, made.text
    prompt = site["client"].post(
        f"/api/chat/sessions/{made.json()['kite_session_id']}/prompt",
        headers=headers, json={"text": "hi"})
    assert prompt.status_code == 200, prompt.text


def test_a6_l3_reports_date_edges(site):
    """Ngày báo cáo biên: 29/02 năm không nhuận → 400; 29/02 năm nhuận,
    năm 0001 và 9999 không có báo cáo → 404 (không 500)."""
    signed_in(site)
    client = site["client"]
    assert client.get("/api/chat/secretary/reports/2026-02-29").status_code == 400
    assert client.get("/api/chat/secretary/reports/2024-02-29").status_code == 404
    assert client.get("/api/chat/secretary/reports/0001-01-01").status_code == 404
    assert client.get("/api/chat/secretary/reports/9999-12-31").status_code == 404


def test_a6_l3_config_error_keeps_reads_alive(site):
    """D13: config hỏng chỉ khóa đường ghi việc mới (tạo phiên/prompt/chọn
    agent trưởng → 409 config_error); các đường đọc từ store (danh sách
    phiên, messages, context, lead-agents, d2) vẫn trả 200 dữ liệu thật
    thay vì 400 lỗi config."""
    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    corrupt_config(site)
    poll_info(site, lambda r: r["reason"] == "config_error")

    listed = client.get("/api/chat/sessions")
    assert listed.status_code == 200, listed.text
    assert [s["kite_session_id"] for s in listed.json()["sessions"]] == [sid]
    assert client.get(f"/api/chat/sessions/{sid}/messages").status_code == 200
    assert client.get(f"/api/chat/sessions/{sid}/context").status_code == 200
    agents = client.get("/api/chat/lead-agents")
    assert agents.status_code == 200, agents.text
    assert agents.json()["lead_agents"] == [] and agents.json()["ready_count"] == 0
    assert client.get(f"/api/chat/sessions/{sid}/lead-agent").status_code == 200
    d2 = client.get("/api/chat/d2/task-1")
    assert d2.status_code == 200, d2.text

    choose = client.post(f"/api/chat/sessions/{sid}/lead-agent", headers=headers,
                         json={"worker_id": "kaggle-han"})
    assert choose.status_code == 409, choose.text
    assert "cấu hình" in choose.json()["error"]
    prompt = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                         json={"text": "làm đi"})
    assert prompt.status_code == 409 and "cấu hình" in prompt.json()["error"]


# ================================================================== LƯỢT 4 (kiểm lại + tấn công tiếp)
def test_a6_l4_schedules_store_error_is_409(site, monkeypatch):
    """D14: kho lịch hỏng (StoreError) ở /api/schedules* → 409 rõ nghĩa ở mọi
    route, không 500 trần (list trước đây trả thẳng 500; create/get/patch/
    delete không bắt StoreError)."""
    from poc.kaggle_worker.store import StoreError

    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/schedules", headers=headers, json={
        "plan_path": "/tmp/ke-hoach.md", "kind": "daily", "run_at": "08:00"})
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]

    def boom(*_args, **_kwargs):
        raise StoreError("schedule store is closed (fake)")

    for method in ("list", "create", "get", "update", "delete"):
        monkeypatch.setattr(ScheduleStore, method, boom)
    assert client.get("/api/schedules").status_code == 409
    assert client.post("/api/schedules", headers=headers, json={
        "plan_path": "/tmp/ke-hoach.md", "kind": "daily",
        "run_at": "08:00"}).status_code == 409
    assert client.get(f"/api/schedules/{schedule_id}").status_code == 409
    assert client.patch(f"/api/schedules/{schedule_id}", headers=headers,
                        json={"run_at": "09:00"}).status_code == 409
    assert client.delete(f"/api/schedules/{schedule_id}",
                         headers=headers).status_code == 409


def test_a6_l4_delete_plan_schedule_list_error_keeps_file(tmp_path, monkeypatch):
    """D15: xóa plan khi kho lịch lỗi ngay ở bước liệt kê lịch → 409 và file
    còn nguyên; trước đây _plan_schedules nuốt lỗi thành [] nên file bị xóa
    để lại lịch mồ côi trỏ vào plan không còn."""
    from poc.kaggle_worker.store import StoreError

    client = _make_client(tmp_path)
    created = client.post("/api/chat/plans", json={
        "name": "giu.md", "content": "x",
        "schedule": {"weekdays": [1], "run_at": "09:00"}})
    assert created.status_code == 201, created.text

    def boom(self):
        raise StoreError("could not list schedules: disk full (fake)")

    monkeypatch.setattr(ScheduleStore, "list", boom)
    response = client.delete("/api/chat/plans/giu.md")
    assert response.status_code == 409, response.text
    assert (tmp_path / "chat-plans" / "giu.md").exists()


def test_a6_l4_plan_out_race_is_409_not_500(tmp_path, monkeypatch):
    """D15b: file plan vừa biến mất giữa ghi và đọc tóm tắt (_plan_out) ở
    create/update → 409, không 500 trần như các đường đọc đã có guard."""
    client = _make_client(tmp_path)
    created = client.post("/api/chat/plans", json={"name": "dua.md", "content": "x"})
    assert created.status_code == 201, created.text
    plan_file = tmp_path / "chat-plans" / "dua.md"
    real_read_bytes = Path.read_bytes

    def vanishing(self):
        if self == plan_file:
            raise FileNotFoundError("vừa bị xóa ở tab khác (fake)")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", vanishing)
    response = client.patch("/api/chat/plans/dua.md", json={"content": "y"})
    assert response.status_code == 409, response.text


def test_a6_l4_schedule_row_junk_degrades(site):
    """D16: hàng lịch trong DB bị sửa tay thành JSON hỏng (weekdays không phải
    danh sách số, last_run_task_ids không phải danh sách chuỗi) → danh sách
    lịch suy giảm êm (200, weekdays rỗng), không 500 TypeError."""
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/schedules", headers=headers, json={
        "plan_path": "/tmp/ke-hoach.md", "kind": "weekly",
        "weekdays": [1, 3], "run_at": "08:00"})
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]
    db_path = site["ctx"].state_dir / "scheduler.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE schedules SET weekdays = '123', "
                   "last_run_task_ids = '\"abc\"' WHERE id = ?", (schedule_id,))
    listed = client.get("/api/schedules")
    assert listed.status_code == 200, listed.text
    row = next(s for s in listed.json()["schedules"] if s["id"] == schedule_id)
    assert row["weekdays"] == [] and row["last_run_task_ids"] == []
    single = client.get(f"/api/schedules/{schedule_id}")
    assert single.status_code == 200, single.text


def test_a6_l4_opencode_session_junk_degrades(site):
    """OpenCode trả danh sách session lẫn mục hỏng kiểu (id số, mục không
    phải object, time là chuỗi/NaN, mục không id mang giờ mới nhất) →
    prompt/messages/stop vẫn 200 trên session thật, không 500 (mở rộng D7)."""
    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    site["opencode"].sessions = [
        {"id": 123}, "junk", None,
        {"id": "oc-x", "time": "junk"},
        {"id": "oc-y", "time": {"created": "abc"}},
        {"id": "oc-z", "time": {"created": float("nan")}},
        {"id": "", "time": {"created": 999}},
        {"time": {"created": 10**30}},
    ]
    site["opencode"].messages = {"oc-x": [], "oc-y": [], "oc-z": []}
    prompt = client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                         json={"text": "hi"})
    assert prompt.status_code == 200, prompt.text
    assert prompt.json()["opencode_session_id"] in {"oc-x", "oc-y", "oc-z"}
    messages = client.get(f"/api/chat/sessions/{sid}/messages")
    assert messages.status_code == 200, messages.text
    stop = client.post(f"/api/chat/sessions/{sid}/stop", headers=headers, json={})
    assert stop.status_code == 200, stop.text


def test_a6_l4_plan_dir_file_and_patch_schedule_field(site):
    """Thư mục mang tên plan .md: GET/DELETE 404, danh sách bỏ qua, tạo đè
    409 — không 500; PATCH plan kèm trường schedule → 400 (lịch sửa qua
    /api/schedules, hợp đồng trường lạ đã khóa)."""
    headers = signed_in(site)
    client = site["client"]
    plans_dir = site["path"] / "chat-plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    (plans_dir / "dirplan.md").mkdir()
    assert client.get("/api/chat/plans/dirplan.md").status_code == 404
    assert client.delete("/api/chat/plans/dirplan.md",
                         headers=headers).status_code == 404
    listed = client.get("/api/chat/plans")
    assert listed.status_code == 200, listed.text
    assert all(p["name"] != "dirplan.md" for p in listed.json()["plans"])
    assert client.post("/api/chat/plans", headers=headers, json={
        "name": "dirplan.md", "content": "x"}).status_code == 409
    made = client.post("/api/chat/plans", headers=headers,
                       json={"name": "thuong.md", "content": "x"})
    assert made.status_code == 201, made.text
    patched = client.patch("/api/chat/plans/thuong.md", headers=headers,
                           json={"schedule": None})
    assert patched.status_code == 400, patched.text


def test_a6_l4_schedules_patch_edges(site):
    """PATCH lịch: run_at 24:00 → 400; weekdays [9] → 400; trường đặc quyền
    next_run → 400; GET/DELETE id lạ → 404; plan_path surrogate → 400."""
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/schedules", headers=headers, json={
        "plan_path": "/tmp/ke-hoach.md", "kind": "weekly",
        "weekdays": [1], "run_at": "08:00"})
    assert created.status_code == 201, created.text
    schedule_id = created.json()["id"]
    assert client.patch(f"/api/schedules/{schedule_id}", headers=headers,
                        json={"run_at": "24:00"}).status_code == 400
    assert client.patch(f"/api/schedules/{schedule_id}", headers=headers,
                        json={"weekdays": [9]}).status_code == 400
    assert client.patch(f"/api/schedules/{schedule_id}", headers=headers,
                        json={"next_run": 0}).status_code == 400
    assert client.get("/api/schedules/khong-co").status_code == 404
    assert client.delete("/api/schedules/khong-co",
                         headers=headers).status_code == 404
    surrogate = client.post(
        "/api/schedules", headers={**headers, "Content-Type": "application/json"},
        content=b'{"plan_path":"\\ud800","kind":"daily","run_at":"08:00"}')
    assert surrogate.status_code == 400, surrogate.text


def test_a6_l4_session_dir_corruption_degrades(site):
    """Thư mục session hỏng kiểu lạ: opencode.json là thư mục, rồi cả thư mục
    session bị thay bằng file thường → prompt/messages/stop 409 rõ nghĩa,
    context vẫn 200 suy giảm, xóa phiên 409 — không 500 (probe Q13 lượt 4)."""
    import shutil

    headers = signed_in(site)
    client = site["client"]
    made = create_session(site, headers)
    sid = made["kite_session_id"]
    session_path = site["path"] / "chat-sessions" / sid
    oc_json = session_path / "opencode.json"
    oc_json.unlink()
    oc_json.mkdir()
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json={"text": "hi"}).status_code == 409
    assert client.get(f"/api/chat/sessions/{sid}/messages").status_code == 409
    assert client.post(f"/api/chat/sessions/{sid}/stop", headers=headers,
                       json={}).status_code == 409
    assert client.get(f"/api/chat/sessions/{sid}/context").status_code == 200
    shutil.rmtree(session_path)
    session_path.write_text("x", encoding="utf-8")
    assert client.post(f"/api/chat/sessions/{sid}/prompt", headers=headers,
                       json={"text": "hi"}).status_code == 409
    assert client.get(f"/api/chat/sessions/{sid}/context").status_code == 200
    assert client.delete(f"/api/chat/sessions/{sid}",
                         headers=headers).status_code == 409
