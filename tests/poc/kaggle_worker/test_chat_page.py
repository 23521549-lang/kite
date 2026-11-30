"""Trang Chat (lane TEST): hợp đồng HTTP mà trang Chat đọc/ghi.

Phạm vi: session chat (tạo/list/chuyển 1 chiều Default -> repo, 409 khi chuyển
sai), chọn Agent trưởng theo tên worker (danh sách workers + chuyển agent qua
proxy OpenCode), kế hoạch .md + đặt lịch (schedules), tab Báo cáo (secretary
reports), D2 apply/commit nhận mã xác nhận, và trang /chat được phục vụ như
SPA. Chỉ dùng SQLite tạm + TestClient trong tmp_path: không đụng DB thật/demo.

Các kiểm tra trình duyệt (cột lịch sử + composer + khung phải 2 tab Kế hoạch /
Báo cáo, không có ô Tìm phiên, không có top bar) nằm ở test_chat_page_e2e.py.
Mục cuối file này kiểm tra router chat mới (chat_api.py) đã được mount vào
create_app chưa — gọi qua đúng create_app, không gọi router trực tiếp như
test_chat_api.py của lane CODE.

Ghi chú về "Agent trưởng theo tên worker": base này chưa có endpoint BE nào
ánh xạ tên worker -> agent trưởng (đó là việc của FE: đọc GET /api/workers rồi
chuyển agent qua proxy). Hai nửa BE kiểm được ở đây là: (a) GET /api/workers
liệt kê từng worker theo tên/id, (b) POST /api/opencode/api/session/{id}/agent
chuyển tiếp đúng tên agent được chọn tới OpenCode.
"""

from __future__ import annotations

from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import secretary as secrep  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "MFRGGZDFMZTWQ2LK"          # test-only TOTP secret (base32), not a real credential
PASSWORD = "Correct horse battery staple 7"
NOW = 1_795_400_000.0


def git(*args, path: Path | None = None, check: bool = True):
    return subprocess.run(["git", *(["-C", str(path)] if path else []), *args],
                          capture_output=True, text=True, check=check)


def make_repo(path: Path) -> str:
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git("config", "user.email", "t@t", path=path)
    git("config", "user.name", "t", path=path)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    git("add", ".", path=path)
    git("commit", "-qm", "init", path=path)
    return git("rev-parse", "HEAD", path=path).stdout.strip()


class FakeOps:
    """KiteOps as the routes use it, plus a real scheduler store for the registry.

    apply/commit ghi lại đúng mã xác nhận nhận được: thiếu mã thì rớt
    fail-closed như ops thật (mcp_server.apply_result/commit_result kiểm mã
    trước khi chạm repo).
    """

    def __init__(self, tmp_path: Path):
        self.calls: list[tuple] = []
        self.allowed_roots = [tmp_path]
        self._db_path = tmp_path / "scheduler.sqlite3"

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append(("logged", tool))
        return await method(*args, **kwargs)

    def resolve(self, task_id):
        return task_id or "chat-1"

    async def list_tasks(self, limit=10):
        return []

    async def task_log(self, task_id="", limit=80):
        return {"task_id": task_id, "progress": []}

    async def task_status(self, task_id=""):
        return {"task_id": task_id, "workflow": "COMPLETED"}

    async def task_result(self, task_id=""):
        return {"task_id": task_id, "ready": True}

    async def rerun_task(self, task_id):
        self.calls.append(("rerun_task", task_id))
        return {"task_id": "task-new", "reran_from": task_id}

    async def apply_result(self, task_id="", confirmation_code=""):
        self.calls.append(("apply_result", task_id, confirmation_code))
        if not confirmation_code:
            raise KiteToolError("thiếu mã xác nhận")
        return {"task_id": task_id, "applied": True}

    async def commit_result(self, task_id="", message="", confirmation_code=""):
        self.calls.append(("commit_result", task_id, message, confirmation_code))
        if not message.strip():
            raise KiteToolError("commit message đang trống")
        if not confirmation_code:
            raise KiteToolError("thiếu mã xác nhận")
        return {"task_id": task_id, "committed": True, "head": "abc1234"}

    async def repo_status(self, repo):
        path = Path(repo)
        if (path / ".git").is_dir():
            return {"repo": str(path),
                    "branch": git("rev-parse", "--abbrev-ref", "HEAD", path=path).stdout.strip(),
                    "head": git("rev-parse", "HEAD", path=path).stdout.strip(),
                    "changes": "(không có thay đổi)", "diff_stat": "",
                    "recent_commits": git("log", "-8", "--oneline", path=path).stdout.strip(),
                    "kite_yml": None}
        return {"repo": repo, "clean": True}

    async def memory_show(self, repo=""):
        return {"chat": [], "repo": repo, "lessons": []}


class FakeGateway:
    async def __call__(self, method, path, body):
        return {"ok": True}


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
    ops, gateway = FakeOps(tmp_path), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "clock": clock,
            "path": tmp_path, "config": config_path}


def signed_in(site):
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post("/api/auth/login",
                                   json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def make_env(site, headers, name="demo", path=None, **extra):
    body = {"name": name, "path": str(path) if path else ""}
    body.update(extra)
    response = site["client"].post("/api/environments", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def make_session(site, headers, **body):
    response = site["client"].post("/api/chat/sessions", json=body, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------ sessions: tạo mới
def test_create_session_rejects_bad_kind(site):
    headers = signed_in(site)
    response = site["client"].post("/api/chat/sessions", json={"kind": "nope"}, headers=headers)
    assert response.status_code == 400, response.text
    assert "kind" in response.text


def test_create_session_unknown_environment_is_404(site):
    headers = signed_in(site)
    response = site["client"].post("/api/chat/sessions", json={"environment_id": "999"},
                                   headers=headers)
    assert response.status_code == 404, response.text


def test_create_session_directly_in_repo_env(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers, environment_id=env["id"], title="trong repo")
    assert created["environment_id"] == env["id"] and created["title"] == "trong repo"
    assert created["status"] == "active"
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [s["kite_session_id"] for s in listed] == [created["kite_session_id"]]


def test_create_session_title_too_long_is_422(site):
    headers = signed_in(site)
    response = site["client"].post("/api/chat/sessions", json={"title": "x" * 201},
                                   headers=headers)
    assert response.status_code == 422, response.text


def test_chat_session_endpoints_require_login(site):
    assert site["client"].get("/api/chat/sessions").status_code == 401
    assert site["client"].post("/api/chat/sessions", json={}).status_code == 401
    assert site["client"].post("/api/chat/sessions/abc123/move",
                               json={"to_env": "default"}).status_code == 401
    assert site["client"].get("/api/secretary/reports").status_code == 401
    assert site["client"].post("/api/schedules", json={}).status_code == 401


# ------------------------------------------------------------------ sessions: chuyển 1 chiều
def test_move_unknown_or_malformed_session(site):
    headers = signed_in(site)
    assert site["client"].post("/api/chat/sessions/nope/move", json={"to_env": "default"},
                               headers=headers).status_code == 404
    assert site["client"].post("/api/chat/sessions/bad%20id!/move", json={"to_env": "default"},
                               headers=headers).status_code == 400
    assert site["client"].get("/api/chat/sessions/nope/moves", headers=headers).status_code == 404


def test_move_repo_to_repo_is_409(site):
    headers = signed_in(site)
    make_repo(site["path"] / "repo-a")
    make_repo(site["path"] / "repo-b")
    env_a = make_env(site, headers, name="a", path=site["path"] / "repo-a")
    env_b = make_env(site, headers, name="b", path=site["path"] / "repo-b")
    created = make_session(site, headers, environment_id=env_a["id"])
    base = f"/api/chat/sessions/{created['kite_session_id']}"
    assert site["client"].post(f"{base}/move", json={"to_env": env_b["id"]},
                               headers=headers).status_code == 409
    assert site["client"].post(f"{base}/move", json={"to_env": "default"},
                               headers=headers).status_code == 409
    assert site["client"].get(f"{base}/moves", headers=headers).json()["moves"] == []


def test_move_archived_session_is_409(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers)
    base = f"/api/chat/sessions/{created['kite_session_id']}"
    assert site["client"].post(f"{base}/archive", headers=headers).status_code == 200
    assert site["client"].post(f"{base}/move", json={"to_env": env["id"]},
                               headers=headers).status_code == 409


def test_list_keeps_archived_session_with_its_status(site):
    headers = signed_in(site)
    created = make_session(site, headers, title="xong")
    site["client"].post(f"/api/chat/sessions/{created['kite_session_id']}/archive",
                        headers=headers)
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [(s["kite_session_id"], s["status"]) for s in listed] == [
        (created["kite_session_id"], "archived")]


def test_chat_info_reports_opencode_unreachable_without_a_server(site):
    headers = signed_in(site)
    info = site["client"].get("/api/chat/info", headers=headers).json()
    assert info["ready"] is False                       # chưa có thư mục chat
    # Không nối được: error là tên lớp lỗi kết nối (app.py chat_info), không phải None.
    assert info["opencode"] == {"reachable": False, "version": None,
                                "error": "ClientConnectorError"}


# ------------------------------------------------------------------ Agent trưởng theo tên worker
def test_workers_list_names_each_worker(site):
    headers = signed_in(site)
    response = site["client"].get("/api/workers", headers=headers)
    assert response.status_code == 200, response.text
    rows = response.json()["workers"]
    assert any(row["id"] == "kaggle-han" for row in rows)
    for row in rows:
        assert "id" in row and "label" in row and "models" in row


class OpenCodeStubChat(BaseHTTPRequestHandler):
    """OpenCode 2's server, as far as picking the lead agent uses it."""

    seen: list = []

    def _answer(self, status, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        self.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        return body

    def do_GET(self):
        self._record()
        if self.path == "/api/info":
            return self._answer(200, {"version": "2.4.0", "urls": ["http://127.0.0.1"]})
        if self.path == "/api/agent":
            return self._answer(200, {"data": [{"id": "general", "name": "general"},
                                               {"id": "kaggle-han", "name": "kaggle-han"}]})
        return self._answer(200, {"data": []})

    def do_POST(self):
        body = self._record()
        if self.path == "/api/session/ses_1/agent":
            return self._answer(200, {"data": {"id": "ses_1",
                                               "agent": json.loads(body or "{}").get("agent")}})
        return self._answer(200, {"data": {}})

    def log_message(self, *args):
        pass


@pytest.fixture
def opencode(site, tmp_path):
    OpenCodeStubChat.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStubChat)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    (chat / "opencode.json").write_text("{}")
    site["ctx"].chat_dir = chat
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", "oc-pass")
    yield {"seen": OpenCodeStubChat.seen, "chat": chat}
    server.shutdown()


def test_lead_agent_list_names_agents_by_name(site, opencode):
    headers = signed_in(site)
    listed = site["client"].get("/api/opencode/api/agent", headers=headers)
    assert listed.status_code == 200, listed.text
    names = [agent["name"] for agent in listed.json()["data"]]
    assert "kaggle-han" in names                       # chọn Agent trưởng theo tên worker


def test_lead_agent_switch_by_worker_name_forwards_to_opencode(site, opencode):
    headers = signed_in(site)
    switched = site["client"].post("/api/opencode/api/session/ses_1/agent",
                                   headers=headers, json={"agent": "kaggle-han"})
    assert switched.status_code == 200, switched.text
    assert switched.json()["data"]["agent"] == "kaggle-han"
    method, path, authorization, body = opencode["seen"][-1]
    assert (method, path) == ("POST", "/api/session/ses_1/agent")
    assert authorization.startswith("Basic ")
    assert json.loads(body) == {"agent": "kaggle-han"}


def test_lead_agent_switch_rejects_extra_fields_and_requires_login(site, opencode):
    headers = signed_in(site)
    url = "/api/opencode/api/session/ses_1/agent"
    assert site["client"].post(url, headers=headers,
                               json={"agent": "kaggle-han", "model": "qwen3.6"}).status_code == 400
    # Ghi có session nhưng không có CSRF thì 403 (như test_web.py).
    assert site["client"].post(url, json={"agent": "kaggle-han"}).status_code == 403
    # TestClient giữ cookie sau khi đăng nhập: xóa cookie mới là "không đăng nhập".
    site["client"].cookies.clear()
    assert site["client"].post(url, json={"agent": "kaggle-han"}).status_code == 401
    assert site["client"].get("/api/opencode/api/agent").status_code == 401


# ------------------------------------------------------------------ kế hoạch .md + đặt lịch
def test_plan_md_and_weekly_schedule_round_trip(site):
    headers = signed_in(site)
    plans = site["path"] / "plans"
    plans.mkdir()
    plan = plans / "ke-hoach-tuan.md"
    plan.write_text("# Kế hoạch tuần\n\n- Sửa parser\n", encoding="utf-8")
    created = site["client"].post("/api/schedules", headers=headers,
                                  json={"plan_path": str(plan), "kind": "weekly",
                                        "run_at": "08:30", "weekdays": [1, 3, 5]})
    assert created.status_code == 201, created.text
    assert created.json()["plan_path"] == str(plan)
    assert created.json()["kind"] == "weekly" and created.json()["weekdays"] == [1, 3, 5]
    assert created.json()["status"] == "enabled"
    schedule_id = created.json()["id"]
    listed = site["client"].get("/api/schedules", headers=headers).json()["schedules"]
    assert [s["id"] for s in listed] == [schedule_id]
    assert site["client"].get(f"/api/schedules/{schedule_id}", headers=headers).status_code == 200
    disabled = site["client"].patch(f"/api/schedules/{schedule_id}", headers=headers,
                                    json={"status": "disabled"})
    assert disabled.status_code == 200 and disabled.json()["status"] == "disabled"
    assert site["client"].delete(f"/api/schedules/{schedule_id}", headers=headers).status_code == 200
    assert site["client"].get(f"/api/schedules/{schedule_id}", headers=headers).status_code == 404
    assert plan.read_text(encoding="utf-8").startswith("# Kế hoạch tuần")   # lịch chỉ trỏ tới file


def test_schedule_booking_validation(site):
    headers = signed_in(site)
    base = {"plan_path": "plans/ke-hoach-tuan.md", "kind": "weekly", "run_at": "08:30",
            "weekdays": [1]}
    for body in ({k: v for k, v in base.items() if k != "plan_path"},
                 {**base, "kind": "banana"},
                 {**base, "weekdays": []},
                 {**base, "run_at": "25:00"},
                 {**base, "kind": "daily"}):                       # weekdays chỉ dùng cho weekly
        assert site["client"].post("/api/schedules", headers=headers, json=body).status_code == 400, body
    assert site["client"].get("/api/schedules/nope", headers=headers).status_code == 404
    assert site["client"].patch("/api/schedules/nope", headers=headers,
                                json={"status": "enabled"}).status_code == 404


# ------------------------------------------------------------------ tab Báo cáo (secretary reports)
def test_secretary_reports_http_round_trip(site):
    headers = signed_in(site)
    secrep.save_report(site["ctx"].state_dir, date(2026, 11, 26),
                       "# Báo cáo ngày 26/11\n\n- 2 task xong.\n")
    listed = site["client"].get("/api/secretary/reports", headers=headers).json()["reports"]
    assert [r["date"] for r in listed] == ["2026-11-26"]
    got = site["client"].get("/api/secretary/reports/2026-11-26", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["markdown"].startswith("# Báo cáo ngày 26/11")
    assert site["client"].get("/api/secretary/reports/26-11-2026",
                              headers=headers).status_code == 400
    assert site["client"].get("/api/secretary/reports/2026-11-25",
                              headers=headers).status_code == 404


# ------------------------------------------------------------------ D2 apply/commit nhận mã xác nhận
def test_apply_without_code_is_refused_and_code_reaches_ops(site):
    headers = signed_in(site)
    refused = site["client"].post("/api/tasks/chat-1/apply", headers=headers)
    assert refused.status_code == 400, refused.text
    assert "thiếu mã xác nhận" in refused.text
    assert ("apply_result", "chat-1", "") in site["ops"].calls
    done = site["client"].post("/api/tasks/chat-1/apply", headers=headers,
                               json={"confirmation_code": "ma-apply-1"})
    assert done.status_code == 200, done.text
    assert done.json() == {"task_id": "chat-1", "applied": True}
    assert ("apply_result", "chat-1", "ma-apply-1") in site["ops"].calls


def test_commit_without_code_is_refused_and_code_reaches_ops(site):
    headers = signed_in(site)
    refused = site["client"].post("/api/tasks/chat-1/commit", headers=headers,
                                  json={"message": "Sửa parser", "confirmation_code": ""})
    assert refused.status_code == 400, refused.text
    assert "thiếu mã xác nhận" in refused.text
    assert ("commit_result", "chat-1", "Sửa parser", "") in site["ops"].calls
    done = site["client"].post("/api/tasks/chat-1/commit", headers=headers,
                               json={"message": "Sửa parser", "confirmation_code": "ma-commit-1"})
    assert done.status_code == 200, done.text
    assert done.json()["committed"] is True
    assert ("commit_result", "chat-1", "Sửa parser", "ma-commit-1") in site["ops"].calls


def test_commit_empty_message_is_refused_before_the_code(site):
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/chat-1/commit", headers=headers,
                                   json={"message": "   ", "confirmation_code": "ma-commit-1"})
    assert response.status_code == 400, response.text
    assert "commit message đang trống" in response.text


def test_confirm_codes_endpoint_is_off_by_default(site):
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/chat-1/confirm-codes", headers=headers,
                                   json={"password": PASSWORD, "code": "123456"})
    assert response.status_code == 403, response.text
    assert "web-codes" in response.text


# ------------------------------------------------------------------ router chat mới đã mount vào app chưa?
# Router riêng poc/kaggle_worker/web/chat_api.py (lane CODE) định nghĩa đúng
# hợp đồng mà Chat.api.ts mô tả (lead-agent theo tên worker, plans .md +
# context 3 tầng). Nó chỉ có hiệu lực với trang Chat khi create_app mount nó
# (app.include_router). Bốn test này gọi qua đúng create_app (TestClient),
# không gọi router trực tiếp như test_chat_api.py của lane CODE.
def test_chat_router_lead_agents_is_mounted(site):
    headers = signed_in(site)
    response = site["client"].get("/api/chat/lead-agents", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [a["worker_id"] for a in body["lead_agents"]] == ["kaggle-han"]
    assert body["lead_agents"][0]["name"] == "kaggle-han"
    assert body["lead_agents"][0]["ready"] is False  # FakeGateway không heartbeat


def test_chat_router_lead_agent_roundtrip_is_mounted(site):
    headers = signed_in(site)
    sid = make_session(site, headers)["kite_session_id"]
    base = f"/api/chat/sessions/{sid}/lead-agent"
    assert site["client"].get(base, headers=headers).json()["worker_id"] is None
    chosen = site["client"].post(base, headers=headers, json={"worker_id": "kaggle-han"})
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["worker_id"] == "kaggle-han"
    assert chosen.json()["ready"] is False
    assert chosen.json()["label"]  # D4: label không bao giờ None khi worker tồn tại
    assert "chưa ready" in (chosen.json()["note"] or "")
    got = site["client"].get(base, headers=headers).json()
    assert got["worker_id"] == "kaggle-han" and got["ready"] is False
    assert got["label"] == chosen.json()["label"]  # GET và POST trả cùng label
    assert site["client"].post(base, headers=headers,
                               json={"worker_id": "nope"}).status_code == 404
    assert site["client"].delete(base, headers=headers).json()["cleared"] is True
    assert site["client"].get(base, headers=headers).json()["worker_id"] is None


def test_chat_router_plans_crud_with_schedule_is_mounted(site):
    headers = signed_in(site)
    assert site["client"].get("/api/chat/plans", headers=headers).json() == {"plans": []}
    created = site["client"].post("/api/chat/plans", headers=headers,
                                  json={"name": "don-inbox.md", "content": "# Dọn inbox\n",
                                        "schedule": {"weekdays": [6, 7], "run_at": "09:00"}})
    assert created.status_code == 201, created.text
    assert created.json()["name"] == "don-inbox.md"
    assert created.json()["schedule"] is not None
    assert created.json()["schedule"]["kind"] == "weekly"
    got = site["client"].get("/api/chat/plans/don-inbox.md", headers=headers)
    assert got.status_code == 200 and got.json()["content"] == "# Dọn inbox\n"
    listed = site["client"].get("/api/chat/plans", headers=headers).json()["plans"]
    assert [p["name"] for p in listed] == ["don-inbox.md"]
    assert site["client"].post("/api/chat/plans", headers=headers,
                               json={"name": "don-inbox.md", "content": "x"}).status_code == 409
    assert site["client"].post("/api/chat/plans", headers=headers,
                               json={"name": "../x.md", "content": "x"}).status_code == 400
    assert site["client"].delete("/api/chat/plans/don-inbox.md", headers=headers).status_code == 200
    assert site["client"].get("/api/chat/plans/don-inbox.md", headers=headers).status_code == 404


def test_chat_router_context_shape_is_mounted(site):
    headers = signed_in(site)
    sid = make_session(site, headers)["kite_session_id"]
    response = site["client"].get(f"/api/chat/sessions/{sid}/context", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kite_session_id"] == sid and body["token_cap"] == 32000
    # Shape chuẩn (wave 2): FE đọc tiers/total_tokens; layers và
    # total_tokens_estimate chỉ là alias tương thích, cùng giá trị.
    assert [tier["key"] for tier in body["tiers"]] == ["repo", "session", "task"]
    assert [tier["name"] for tier in body["tiers"]] == ["repo", "session", "task"]
    assert body["tiers"] == body["layers"]
    assert body["total_tokens"] == body["total_tokens_estimate"]
    assert body["over_cap"] is False
    assert isinstance(body["total_tokens"], int)
def test_chat_page_served_as_spa(site):
    response = site["client"].get("/chat")
    assert response.status_code == 200, response.text
    assert "text/html" in response.headers["content-type"]
    dist = PROJECT_ROOT / "web" / "dist"
    if (dist / "index.html").is_file():
        assert 'id="root"' in response.text        # build mới nhất mount đúng app
