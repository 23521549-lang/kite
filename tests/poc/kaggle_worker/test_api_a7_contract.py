"""Lane API A7 (Pha 4 vòng 3): hợp đồng TASKS/WORKSPACE/JOURNAL + mã D2 qua API.

Chuẩn: skill kiem-thu-12-loai (API: mã đúng hợp đồng, 0 endpoint 500 cho dữ
liệu hợp lệ, 0 secret rò). Ngưỡng đăng ký: pha4/nguong-dang-ky.md. Báo cáo:
fix-ui-evidence/vong3/pha4/api-a7.md.

Phạm vi: /api/tasks* (list/detail/patch/apply/commit/rerun/cancel/pause/
resume/instruct/note/dismiss/confirm-codes), mã D2 (thiếu/sai/hết hạn/đã
dùng/không khớp → từ chối đúng mã, không đốt mã khi sai), workspace liên quan
task (queue/needs-decision/review), journal (summary/events/daily + journal
trong detail). Plans CRUD đã khóa ở A6.

Không deploy, không Temporal/sandbox thật (BLOCKED trên VM): app thật qua
make_site (auth+CSRF thật) với ops giả có ghi lỗi tiêm được cho tầng route,
và ops thật (KiteOps + store + git thật trên thư mục tạm) cho đường D2.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import confirm  # noqa: E402
from poc.kaggle_worker.backend import task_slug  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.protocol import ScheduledTask  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway  # noqa: E402
from tests.poc.kaggle_worker.test_web_settings import make_site, signed_in  # noqa: E402

LEAK_MARKER = "A7-LEAK-MARKER-9f3"
WRONG_CODE = "A7-WRONG-CODE-MARKER-77"


def _site(tmp_path):
    """make_site nhưng TestClient không re-raise 500 (để thấy mã thật)."""
    site = make_site(tmp_path)
    site["client"] = TestClient(site["client"].app, base_url="https://testserver",
                                 raise_server_exceptions=False)
    return site


def _err(response, status):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}, body
    assert isinstance(body["error"], str) and body["error"]
    return body["error"]


def _no_leak(text: str, site=None):
    assert LEAK_MARKER not in text
    assert PASSWORD not in text
    assert SECRET not in text
    if site is not None:
        assert str(site["path"]) not in text


async def _boom(*_args, **_kwargs):
    raise RuntimeError(f"boom {LEAK_MARKER} /home/hatch/noi-bo token=abc123")


# ================================================================== Mảnh 1: list/detail/patch
def test_a7_tasks_auth_gate_runs_before_body_and_method(tmp_path):
    """Chưa đăng nhập: mọi route tasks/workspace/journal → 401 kể cả sai
    phương thức, body hỏng, đường không tồn tại; ops không bị gọi."""
    site = _site(tmp_path)
    client = site["client"]
    for response in (
        client.get("/api/tasks"),
        client.get("/api/tasks/chat-1"),
        client.get("/api/tasks/chat-1/patch"),
        client.post("/api/tasks", json={}),
        client.post("/api/tasks", content=b"{hong",
                    headers={"Content-Type": "application/json"}),
        client.post("/api/tasks/chat-1/apply", json={"confirmation_code": WRONG_CODE}),
        client.post("/api/tasks/chat-1/commit", json={"message": "x"}),
        client.post("/api/tasks/chat-1/rerun"),
        client.post("/api/tasks/chat-1/cancel"),
        client.post("/api/tasks/chat-1/confirm-codes", json={}),
        client.get("/api/tasks/chat-1/apply"),          # sai phương thức
        client.delete("/api/tasks/chat-1"),              # sai phương thức
        client.get("/api/tasks/chat-1/bogus"),           # đường không tồn tại
        client.get("/api/workspace/queue"),
        client.get("/api/workspace/needs-decision"),
        client.post("/api/workspace/review/chat-1/chat", json={}),
        client.get("/api/journal/summary"),
        client.get("/api/journal/events?file=nope"),
        client.get("/api/journal/daily"),
    ):
        assert _err(response, 401) == "cần đăng nhập"
    assert site["ops"].calls == []


def test_a7_task_writes_need_csrf_and_same_origin(tmp_path):
    """Có phiên nhưng thiếu/sai CSRF hoặc Origin lạ → 403, ops không bị gọi;
    GET không cần CSRF."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    assert client.get("/api/tasks").status_code == 200
    writes = (
        ("/api/tasks", {"repo": "/home/han/app", "goal": "x"}),
        ("/api/tasks/chat-1/apply", {"confirmation_code": WRONG_CODE}),
        ("/api/tasks/chat-1/commit", {"message": "x"}),
        ("/api/tasks/chat-1/rerun", None),
        ("/api/tasks/chat-1/cancel", None),
        ("/api/tasks/chat-1/pause", None),
        ("/api/tasks/chat-1/resume", None),
        ("/api/tasks/chat-1/instruct", {"text": "x"}),
        ("/api/tasks/chat-1/note", {"verdict": "good"}),
        ("/api/tasks/chat-1/apply-error/dismiss", None),
        ("/api/tasks/chat-1/confirm-codes", {"password": PASSWORD, "code": "000000"}),
        ("/api/workspace/review/chat-1/chat", None),
    )
    for url, body in writes:
        kwargs = {"json": body} if body is not None else {}
        assert _err(client.post(url, **kwargs), 403) == "thiếu mã CSRF", url
        wrong = client.post(url, headers={"X-CSRF-Token": "sai"}, **kwargs)
        assert _err(wrong, 403) == "thiếu mã CSRF", url
        foreign = client.post(url, headers={**headers, "Origin": "https://evil.example"}, **kwargs)
        assert _err(foreign, 403) == "yêu cầu từ trang khác", url
    assert site["ops"].calls == []


def test_a7_task_list_contract_and_limit_clamp(tmp_path):
    """GET /api/tasks: schema {tasks:[...]}, limit kẹp 1..50 trước khi xuống
    ops, limit sai kiểu → 422 không echo giá trị, ops hỏng bất ngờ → 409
    (không 500, không lộ nội bộ), ops trả lạ → 409, KiteToolError → 400."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    seen_limits: list[int] = []
    original = ops.list_tasks

    async def recording(limit=10):
        seen_limits.append(limit)
        return await original(limit=limit)

    ops.list_tasks = recording
    ok = client.get("/api/tasks", headers=headers)
    assert ok.status_code == 200, ok.text
    tasks = ok.json()["tasks"]
    assert [t["task_id"] for t in tasks] == ["chat-1", "chat-0"]
    assert set(tasks[0]) >= {"task_id", "state", "task_type", "goal", "created"}
    for raw, expected in (("0", 1), ("-3", 1), ("1", 1), ("30", 30), ("50", 50), ("999", 50)):
        seen_limits.clear()
        assert client.get(f"/api/tasks?limit={raw}", headers=headers).status_code == 200
        assert seen_limits == [expected], raw
    bad = client.get("/api/tasks?limit=abc", headers=headers)
    assert bad.status_code == 422 and set(bad.json()) == {"error", "detail"}  # A10: 422 kèm tóm tắt error
    assert "abc" not in bad.text or "input" not in bad.text

    ops.list_tasks = _boom
    _no_leak(_err(client.get("/api/tasks", headers=headers), 409), site)

    async def not_a_list(limit=10):
        return {"task_id": "chat-1"}

    ops.list_tasks = not_a_list
    _err(client.get("/api/tasks", headers=headers), 409)

    async def tool_error(limit=10):
        raise KiteToolError("kho task đang khóa")

    ops.list_tasks = tool_error
    assert _err(client.get("/api/tasks", headers=headers), 400) == "kho task đang khóa"
    ops.list_tasks = original


def test_a7_task_detail_contract_and_degradation(tmp_path):
    """GET /api/tasks/{id}: đủ log/status/result/journal/origin; task không
    có → 400; status/result/log hỏng bất ngờ → 200 suy giảm kèm tên loại lỗi
    (không 500, không lộ thông điệp nội bộ); KiteToolError của status giữ
    nguyên thông điệp người dùng."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    detail = client.get("/api/tasks/chat-1", headers=headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["log"]["task_id"] == "chat-1"
    assert body["status"]["workflow"] == "COMPLETED"
    assert body["result"]["ready"] is True
    assert body["environment_id"] == "env-1" and body["chat_session_id"] == "sess-1"
    assert body["last_apply_error"]["code"] == "apply_conflict"
    assert body["confirm_codes_on_web"] is False
    journal = body["journal"]
    assert journal["task_id"] == "chat-1"
    assert set(journal) >= {"runs", "trace", "requests", "actions", "notes"}
    assert set(journal["requests"]) >= {"count", "prompt_tokens", "completion_tokens",
                                        "model_seconds", "queue_seconds", "errors", "items"}

    assert "missing" in _err(client.get("/api/tasks/missing", headers=headers), 400)

    original_status, original_result, original_log = ops.task_status, ops.task_result, ops.task_log

    ops.task_status = _boom
    degraded = client.get("/api/tasks/chat-1", headers=headers)
    assert degraded.status_code == 200, degraded.text
    _no_leak(degraded.text, site)
    assert "RuntimeError" in degraded.json()["status"]["error"]
    assert "result" not in degraded.json()          # workflow không rõ → không bịa result
    assert degraded.json()["journal"]["task_id"] == "chat-1"
    ops.task_status = original_status

    async def status_tool_error(task_id=""):
        raise KiteToolError("không tìm thấy task chat-1: Temporal không trả lời")

    ops.task_status = status_tool_error
    kept = client.get("/api/tasks/chat-1", headers=headers).json()
    assert kept["status"]["error"] == "không tìm thấy task chat-1: Temporal không trả lời"
    ops.task_status = original_status

    ops.task_result = _boom
    degraded = client.get("/api/tasks/chat-1", headers=headers)
    assert degraded.status_code == 200, degraded.text
    _no_leak(degraded.text, site)
    assert "RuntimeError" in degraded.json()["result"]["error"]
    assert degraded.json()["status"]["workflow"] == "COMPLETED"
    ops.task_result = original_result

    async def running(task_id=""):
        return {"task_id": "chat-1", "workflow": "RUNNING"}

    ops.task_status = running
    assert "result" not in client.get("/api/tasks/chat-1", headers=headers).json()
    ops.task_status = original_status

    ops.task_log = _boom
    degraded = client.get("/api/tasks/chat-1", headers=headers)
    assert degraded.status_code == 200, degraded.text
    _no_leak(degraded.text, site)
    assert "RuntimeError" in degraded.json()["log"]["error"]
    assert degraded.json()["status"]["workflow"] == "COMPLETED"
    ops.task_log = original_log


def test_a7_task_detail_journal_content_and_origin_from_store(tmp_path):
    """Journal trong detail đọc thật từ journal files + trace; origin lấy từ
    hàng scheduler store; bản ghi journal hỏng kiểu không làm 500 và số liệu
    cộng đúng phần hợp lệ."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    state = site["path"]

    db_path = state / "scheduler.sqlite3"
    store = SQLiteSchedulerStore(db_path)
    store.enqueue(ScheduledTask(task_id="chat-1", role="coding", model_id=None, repo_head="abc1234",
                                branch="main", payload_json='{"goal": "sửa lỗi"}',
                                estimated_gpu_seconds=1, priority=0, created_at=NOW,
                                chat_session_id="sess-store", environment_id="env-store",
                                main_repo="/home/han/app"))
    store.close()
    site["ops"]._store = lambda: SQLiteSchedulerStore(db_path)

    journal_dir = state / "journal"
    journal_dir.mkdir(exist_ok=True)
    (journal_dir / "gateway.jsonl").write_text("\n".join([
        json.dumps({"ts": NOW, "tag": "chat-1", "model": "m", "prompt_tokens": 10,
                    "completion_tokens": 4, "run_s": 2.5, "queue_s": 1.0, "outcome": "ok"}),
        json.dumps({"ts": NOW, "tag": "chat-1", "model": "m", "prompt_tokens": "hỏng",
                    "completion_tokens": None, "run_s": "zz", "queue_s": None,
                    "outcome": "error", "error": "worker mất kết nối"}),
        json.dumps({"ts": NOW, "tag": "task-khac", "model": "m", "prompt_tokens": 99,
                    "outcome": "ok"}),
        "{dòng json hỏng",
    ]) + "\n", encoding="utf-8")
    (journal_dir / "actions.jsonl").write_text("\n".join([
        json.dumps({"ts": NOW, "tool": "apply_result", "ok": False, "task_id": "chat-1",
                    "args": {"task_id": "chat-1"}}),
        json.dumps({"ts": NOW, "tool": "task_status", "ok": True, "args": ["không-phải-dict"]}),
    ]) + "\n", encoding="utf-8")
    (journal_dir / "tasks.jsonl").write_text(
        json.dumps({"ts": NOW, "task_id": "chat-1", "verified": True}) + "\n", encoding="utf-8")
    (journal_dir / "notes.jsonl").write_text(
        json.dumps({"ts": NOW, "task_id": "chat-1", "verdict": "good"}) + "\n", encoding="utf-8")
    trace_dir = state / "tasks" / task_slug("chat-1")
    trace_dir.mkdir(parents=True)
    (trace_dir / "trace.jsonl").write_text(
        json.dumps({"event": "step", "step": "CODING"}) + "\n", encoding="utf-8")

    detail = client.get("/api/tasks/chat-1", headers=headers)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["environment_id"] == "env-store" and body["chat_session_id"] == "sess-store"
    assert body["main_repo"] == "/home/han/app"
    journal = body["journal"]
    assert journal["requests"]["count"] == 2
    assert journal["requests"]["prompt_tokens"] == 10
    assert journal["requests"]["completion_tokens"] == 4
    assert journal["requests"]["model_seconds"] == 2.5
    assert journal["requests"]["errors"] == ["worker mất kết nối"]
    assert len(journal["runs"]) == 1 and len(journal["notes"]) == 1
    assert journal["trace"] == [{"event": "step", "step": "CODING"}]
    assert [a["tool"] for a in journal["actions"]] == ["apply_result"]


def test_a7_task_patch_contract(tmp_path, monkeypatch):
    """GET patch: text thật khi có; chưa có → 404; task không có → 400;
    resolve hỏng bất ngờ → 409; file không đọc được → 404 (không 500)."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    assert _err(client.get("/api/tasks/chat-1/patch", headers=headers), 404) == "task chưa có patch"
    assert "missing" in _err(client.get("/api/tasks/missing/patch", headers=headers), 400)

    root = site["path"] / "tasks" / task_slug("chat-1")
    root.mkdir(parents=True)
    patch_text = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    (root / "result.patch").write_text(patch_text, encoding="utf-8")
    ok = client.get("/api/tasks/chat-1/patch", headers=headers)
    assert ok.status_code == 200 and ok.text == patch_text
    assert ok.headers["content-type"].startswith("text/plain")

    real_read_text = Path.read_text

    def unreadable(self, *args, **kwargs):
        if self.name == "result.patch":
            raise PermissionError(f"denied {LEAK_MARKER}")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    _no_leak(_err(client.get("/api/tasks/chat-1/patch", headers=headers), 404), site)
    monkeypatch.undo()

    def resolve_boom(task_id):
        raise RuntimeError(f"boom {LEAK_MARKER}")

    ops.resolve = resolve_boom
    _no_leak(_err(client.get("/api/tasks/chat-1/patch", headers=headers), 409), site)


def test_a7_task_methods_and_unknown_routes(tmp_path):
    """Sai phương thức trên route thật → 405 + Allow; đường API không tồn
    tại → 404 {error} ở mọi phương thức (không 405 oan cho POST lạ)."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)

    wrong = client.get("/api/tasks/chat-1/apply", headers=headers)
    assert _err(wrong, 405) == "phương thức không được phép"
    assert "POST" in wrong.headers.get("allow", "")
    assert _err(client.put("/api/tasks", headers=headers, json={}), 405) == "phương thức không được phép"
    assert _err(client.delete("/api/tasks/chat-1", headers=headers), 405) == "phương thức không được phép"
    assert _err(client.post("/api/tasks/chat-1", headers=headers, json={}), 405) == "phương thức không được phép"
    assert _err(client.get("/api/tasks/chat-1/bogus", headers=headers), 404) == "không có API này"
    assert _err(client.post("/api/tasks/chat-1/bogus", headers=headers, json={}), 404) == "không có API này"
    assert _err(client.post("/api/bogus", headers=headers, json={}), 404) == "không có API này"
    assert _err(client.get("/api/tasks/", headers=headers), 404) == "không có API này"


# ================================================================== Mảnh 2: actions + body
def test_a7_new_task_contract(tmp_path):
    """POST /api/tasks: schema 422 (thiếu/sai kiểu/quá dài, không echo giá
    trị), ops từ chối → 400 nguyên văn, ops hỏng bất ngờ → 409 không lộ nội
    bộ; thành công → audit task_start."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    for body in ({}, {"repo": "/home/han/app"}, {"goal": "x"},
                 {"repo": 5, "goal": "x"}, {"repo": "/x", "goal": ["x"]},
                 {"repo": "/x", "goal": "y" * 20001},
                 {"repo": "/x", "goal": "ok", "ignore_uncommitted": "maybe"}):
        bad = client.post("/api/tasks", headers=headers, json=body)
        assert bad.status_code == 422, (body, bad.text)
        assert set(bad.json()) == {"error", "detail"}  # A10: 422 kèm tóm tắt error
    malformed = client.post("/api/tasks", headers={**headers, "Content-Type": "application/json"},
                            content=b"{hong")
    assert malformed.status_code == 400  # JSON hỏng cú pháp (A10)
    # Thiếu CSRF + body sai schema: validation của FastAPI chạy trước handler
    # (tiền lệ A2) — 422; body đúng schema thì CSRF 403 như mảnh 1.
    assert client.post("/api/tasks", json={}).status_code == 422

    async def refused(repo, goal, task_type="coding", model=None, continue_from="",
                      ignore_uncommitted=False):
        raise KiteToolError("goal đang trống")

    ops.start_task = refused
    assert _err(client.post("/api/tasks", headers=headers,
                            json={"repo": "/home/han/app", "goal": "   "}), 400) == "goal đang trống"
    ops.start_task = _boom
    _no_leak(_err(client.post("/api/tasks", headers=headers,
                              json={"repo": "/home/han/app", "goal": "sửa"}), 409), site)

    async def started(repo, goal, task_type="coding", model=None, continue_from="",
                      ignore_uncommitted=False):
        ops.calls.append(("start_task", repo, goal, task_type, model, continue_from,
                          ignore_uncommitted))
        return {"task_id": "chat-2", "started": True}

    ops.start_task = started
    ok = client.post("/api/tasks", headers=headers,
                     json={"repo": "/home/han/app", "goal": "sửa test", "task_type": "analysis",
                           "model": None, "continue_from": "chat-1", "ignore_uncommitted": True,
                           "khoa_la": "bị bỏ qua"})
    assert ok.status_code == 200 and ok.json()["task_id"] == "chat-2"
    assert ("start_task", "/home/han/app", "sửa test", "analysis", None, "chat-1", True) in ops.calls
    assert ("task_start", True) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]


def test_a7_apply_commit_body_matrix(tmp_path):
    """Body apply/commit: không body/{} → mã rỗng xuống ops (fail-closed ở
    ops, không 422); khóa lạ bị bỏ qua; mã sai kiểu/quá dài/JSON hỏng/body
    không phải object → 422 và giá trị gửi lên không bị echo lại."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    seen: list[tuple] = []

    async def apply_spy(task_id="", confirmation_code=""):
        seen.append(("apply", task_id, confirmation_code))
        return {"task_id": task_id, "applied": True}

    async def commit_spy(task_id, message, confirmation_code=""):
        seen.append(("commit", task_id, message, confirmation_code))
        return {"task_id": task_id, "committed": True}

    ops.apply_result, ops.commit_result = apply_spy, commit_spy

    assert client.post("/api/tasks/chat-1/apply", headers=headers).status_code == 200
    assert client.post("/api/tasks/chat-1/apply", headers=headers, json={}).status_code == 200
    assert client.post("/api/tasks/chat-1/apply", headers=headers,
                       json={"khoa_la": 1}).status_code == 200
    assert seen == [("apply", "chat-1", "")] * 3

    long_code = "A7-LONG-CODE-" + "x" * 600
    for body in ({"confirmation_code": 42}, {"confirmation_code": long_code},
                 {"confirmation_code": ["x"]}):
        bad = client.post("/api/tasks/chat-1/apply", headers=headers, json=body)
        assert bad.status_code == 422, bad.text
        assert long_code not in bad.text and "42" not in bad.text
    assert client.post("/api/tasks/chat-1/apply", headers=headers, json=[1]).status_code == 422
    assert client.post("/api/tasks/chat-1/apply",
                       headers={**headers, "Content-Type": "application/json"},
                       content=b"{hong").status_code == 400  # JSON hỏng cú pháp (A10)
    assert len(seen) == 3                       # 400/422 không chạm ops

    for body in ({}, {"message": 3}, {"message": "x" * 2001},
                 {"message": "ok", "confirmation_code": 7}):
        bad = client.post("/api/tasks/chat-1/commit", headers=headers, json=body)
        assert bad.status_code == 422, (body, bad.text)
    ok = client.post("/api/tasks/chat-1/commit", headers=headers,
                     json={"message": "Fix", "khoa_la": True})
    assert ok.status_code == 200
    assert seen[-1] == ("commit", "chat-1", "Fix", "")


def test_a7_task_action_error_mapping(tmp_path):
    """task_action: KiteToolError → 400 {error} (+ trường cấu trúc khi có,
    kiểu lạ được chuẩn hóa không thành 500); lỗi bất ngờ → 409 chỉ tên loại
    lỗi; hành động audited ghi audit fail; mã sai không lọt vào audit."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    async def conflict(task_id="", confirmation_code=""):
        err = KiteToolError("patch không áp được lên HEAD hiện tại abc12345")
        err.code = "apply_conflict"
        err.head = "abc12345"
        err.failed_files = ["a.py", "b/c.py"]
        raise err

    ops.apply_result = conflict
    response = client.post("/api/tasks/chat-1/apply", headers=headers,
                           json={"confirmation_code": WRONG_CODE})
    assert response.status_code == 400, response.text
    assert response.json() == {"error": "patch không áp được lên HEAD hiện tại abc12345",
                               "code": "apply_conflict", "head": "abc12345",
                               "failed_files": ["a.py", "b/c.py"]}
    assert WRONG_CODE not in response.text

    async def weird_conflict(task_id="", confirmation_code=""):
        err = KiteToolError("lỗi cấu trúc lạ")
        err.code = 7
        err.head = ["abc"]
        err.failed_files = 42
        raise err

    ops.apply_result = weird_conflict
    response = client.post("/api/tasks/chat-1/apply", headers=headers,
                           json={"confirmation_code": WRONG_CODE})
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["code"] == "7" and body["head"] == "['abc']" or body["head"] == "abc"
    assert isinstance(body["failed_files"], list)

    ops.apply_result = _boom
    ops.cancel_task = _boom
    ops.pause_task = _boom
    _no_leak(_err(client.post("/api/tasks/chat-1/apply", headers=headers,
                              json={"confirmation_code": WRONG_CODE}), 409), site)
    _no_leak(_err(client.post("/api/tasks/chat-1/cancel", headers=headers), 409), site)
    _no_leak(_err(client.post("/api/tasks/chat-1/pause", headers=headers), 409), site)
    audited = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("apply_result", False) in audited and ("cancel_task", False) in audited
    assert ("pause_task", False) not in audited     # pause không audited theo hợp đồng cũ
    audit_text = json.dumps(site["store"].audit_rows())
    assert WRONG_CODE not in audit_text and LEAK_MARKER not in audit_text


def test_a7_rerun_report_contract(tmp_path):
    """Rerun trả đúng {task_id} của task mới (trường fallback bị lược ở
    route); report thiếu task_id/None/sai kiểu → 400 không 500; task không
    có → 400 + audit fail."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    ok = client.post("/api/tasks/chat-1/rerun", headers=headers)
    assert ok.status_code == 200 and ok.json() == {"task_id": "chat-9"}

    async def fallback(task_id=""):
        return {"task_id": "chat-10", "fallback": True, "note": "chạy lại từ đầu"}

    ops.rerun_task = fallback
    assert client.post("/api/tasks/chat-1/rerun", headers=headers).json() == {"task_id": "chat-10"}

    for report in ({"no_task_id": True}, None, {"task_id": 42}, {"task_id": ""}, ["chat-9"]):
        async def weird(task_id="", _report=report):
            return _report

        ops.rerun_task = weird
        _err(client.post("/api/tasks/chat-1/rerun", headers=headers), 400)

    async def missing(task_id=""):
        raise KiteToolError("không có task missing")

    ops.rerun_task = missing
    assert "missing" in _err(client.post("/api/tasks/missing/rerun", headers=headers), 400)
    assert ("rerun_task", False) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]


def test_a7_instruct_note_dismiss_bodies(tmp_path):
    """instruct/note: schema 422 khi thiếu/sai kiểu/quá dài; dismiss gọi ops
    + audit; task không có → 400."""
    site = _site(tmp_path)
    client, ops = site["client"], site["ops"]
    headers = signed_in(site)

    for url, body in (("/api/tasks/chat-1/instruct", {"text": 3}),
                      ("/api/tasks/chat-1/instruct", {"text": "x" * 20001}),
                      ("/api/tasks/chat-1/note", {}),
                      ("/api/tasks/chat-1/note", {"verdict": 3}),
                      ("/api/tasks/chat-1/note", {"verdict": "good", "reason": "x" * 2001})):
        bad = client.post(url, headers=headers, json=body)
        assert bad.status_code == 422, (url, body, bad.text)

    ok = client.post("/api/tasks/chat-1/instruct", headers=headers, json={"text": "thêm test"})
    assert ok.status_code == 200
    assert ("send_instruction", "chat-1", "thêm test") in ops.calls
    ok = client.post("/api/tasks/chat-1/note", headers=headers,
                     json={"verdict": "bad", "reason": "thiếu test"})
    assert ok.status_code == 200

    dismissed = client.post("/api/tasks/chat-1/apply-error/dismiss", headers=headers)
    assert dismissed.status_code == 200 and dismissed.json() == {"ok": True, "task_id": "chat-1"}
    assert ("dismiss_apply_error", True) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert "missing" in _err(
        client.post("/api/tasks/missing/apply-error/dismiss", headers=headers), 400)


# ================================================================== Mảnh 3: mã D2 qua API (ops thật)
def _real_site(tmp_path, *, web_codes: bool = True):
    """App thật + KiteOps thật (store + git thật, Temporal giả): đường D2
    đi hết UI → route → _check_confirmation → git, như test_web e2e."""
    from tests.poc.kaggle_worker.test_mcp_server import FakeClient, finished_task, make_ops, make_repo

    repo, head = make_repo(tmp_path)
    for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    client = FakeClient()
    ops = make_ops(tmp_path, client)
    task_id = finished_task(tmp_path, client, ops, repo, head)
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    if web_codes:
        raw["web"] = {"confirm_codes": True}
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = ops.state_dir / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": time.time()}            # ops kiểm mã bằng đồng hồ thật
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    site = {"client": TestClient(create_app(ctx), base_url="https://testserver",
                                 raise_server_exceptions=False),
            "ctx": ctx, "store": store, "ops": ops, "clock": clock, "path": tmp_path,
            "repo": repo, "head": head, "task_id": task_id, "fake_client": client}
    site["headers"] = signed_in(site)
    return site


def _owner_code(site, action, task_id=None, *, clock=None):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    if clock is None:
        return owner_code(site["ops"], action, task_id or site["task_id"])
    patch = site["ops"].state_dir / "tasks" / task_slug(task_id or site["task_id"]) / "result.patch"
    return confirm.issue_code(site["ops"].state_dir, action, task_id or site["task_id"],
                              confirm.patch_sha256(patch.read_bytes()), clock=clock)


def _code_used(site, code):
    records = json.loads((site["ops"].state_dir / "confirmations.json").read_text(encoding="utf-8"))
    return records[confirm._digest(code)]["used"]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)


def test_a7_d2_missing_and_wrong_codes_reject_without_burning(tmp_path):
    """Thiếu mã / mã sai → 400 đúng thông điệp, patch không bị áp, mã thật
    không bị đốt (thử sai nhiều lần rồi mã thật vẫn áp được)."""
    site = _real_site(tmp_path)
    web, headers, repo = site["client"], site["headers"], site["repo"]
    apply_url = f"/api/tasks/{site['task_id']}/apply"
    commit_url = f"/api/tasks/{site['task_id']}/commit"

    assert "thiếu mã xác nhận" in _err(web.post(apply_url, headers=headers), 400)
    assert "thiếu mã xác nhận" in _err(web.post(apply_url, headers=headers, json={}), 400)
    # Commit kiểm "patch đã áp chưa" TRƯỚC mã (hợp đồng commit_result):
    # chưa áp thì thiếu mã cũng nhận lỗi chưa-áp, mã không bị đụng tới.
    assert "chưa được áp" in _err(
        web.post(commit_url, headers=headers, json={"message": "Fix"}), 400)
    for _ in range(3):
        wrong = web.post(apply_url, headers=headers, json={"confirmation_code": WRONG_CODE})
        assert "không đúng" in _err(wrong, 400)
        assert WRONG_CODE not in wrong.text
    assert (repo / "calc.py").read_text() == "x = 1\n"      # chưa áp gì cả

    code = _owner_code(site, "apply")
    assert _code_used(site, code) is False
    applied = web.post(apply_url, headers=headers, json={"confirmation_code": code})
    assert applied.status_code == 200 and applied.json()["applied"] is True, applied.text
    assert (repo / "calc.py").read_text() == "x = 2\n"
    assert _code_used(site, code) is True

    # Đã áp rồi thì commit thiếu/sai mã mới tới lượt kiểm mã.
    assert "thiếu mã xác nhận" in _err(
        web.post(commit_url, headers=headers, json={"message": "Fix"}), 400)
    assert "không đúng" in _err(
        web.post(commit_url, headers=headers,
                 json={"message": "Fix", "confirmation_code": WRONG_CODE}), 400)
    commit_code = _owner_code(site, "commit")
    committed = web.post(commit_url, headers=headers,
                         json={"message": "Fix calc", "confirmation_code": commit_code})
    assert committed.status_code == 200 and committed.json()["committed"] is True, committed.text


def test_a7_d2_expired_used_and_mismatched_codes(tmp_path):
    """Mã hết hạn → 400 'hết hạn'; mã đã dùng → 400 'đã được dùng'; mã apply
    đem commit (và ngược lại) → 400 'không khớp' và mã đúng việc vẫn dùng
    được sau đó; mã của task khác → 'không khớp', mã gốc không bị đốt."""
    site = _real_site(tmp_path)
    web, headers = site["client"], site["headers"]
    task_id = site["task_id"]
    apply_url = f"/api/tasks/{task_id}/apply"
    commit_url = f"/api/tasks/{task_id}/commit"

    expired = _owner_code(site, "apply", clock=lambda: time.time() - 1000)
    assert "hết hạn" in _err(
        web.post(apply_url, headers=headers, json={"confirmation_code": expired}), 400)

    apply_code = _owner_code(site, "apply")
    commit_code = _owner_code(site, "commit")
    # Mã commit đem áp: apply kiểm mã trước git → không khớp việc, mã còn nguyên.
    cross_action = web.post(apply_url, headers=headers,
                            json={"confirmation_code": commit_code})
    assert "không khớp" in _err(cross_action, 400)
    assert _code_used(site, commit_code) is False
    assert web.post(apply_url, headers=headers,
                    json={"confirmation_code": apply_code}).status_code == 200
    reused = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert "đã được dùng" in _err(reused, 400)

    # Mã apply (chưa dùng) đem commit → không khớp việc. (Mã apply đã dùng
    # ở trên đem commit sẽ nhận 'đã được dùng' trước — thứ tự kiểm của
    # check_code: đã dùng → hết hạn → không khớp.)
    apply_code2 = _owner_code(site, "apply")
    mismatch = web.post(commit_url, headers=headers,
                        json={"message": "Fix", "confirmation_code": apply_code2})
    assert "không khớp" in _err(mismatch, 400)
    assert _code_used(site, apply_code2) is False
    assert _code_used(site, commit_code) is False
    committed = web.post(commit_url, headers=headers,
                         json={"message": "Fix calc", "confirmation_code": commit_code})
    assert committed.status_code == 200 and committed.json()["committed"] is True, committed.text
    reused_commit = web.post(commit_url, headers=headers,
                             json={"message": "Fix nữa", "confirmation_code": commit_code})
    assert "đã được dùng" in _err(reused_commit, 400)

    # Mã của task này đem dùng cho task khác. Task thứ hai phải có patch
    # khác thật (repo đã ở x=2 sau commit trên): dựng như finished_task
    # nhưng đổi x=2→x=3 + file mới.
    import asyncio as _asyncio
    from poc.kaggle_worker.temporal_workflow import CodingTaskOutcome, ReviewBundle

    repo = site["repo"]
    other_id = _asyncio.run(site["ops"].start_task(str(repo), "Sửa calc tiếp"))["task_id"]
    (repo / "calc.py").write_text("x = 3\n")
    (repo / "notes2.md").write_text("hi2\n")
    _git(repo, "add", "-A")
    other_patch = _git(repo, "diff", "--cached").stdout
    _git(repo, "reset", "-q", "--hard")
    other_root = site["ops"].state_dir / "tasks" / task_slug(other_id)
    other_root.mkdir(parents=True)
    (other_root / "result.patch").write_text(other_patch)
    checkpoint = tmp_path / "checkpoint-other.json"
    checkpoint.write_text(json.dumps({"repo_path": str(repo)}))
    site["fake_client"].state[other_id] = "COMPLETED"
    site["fake_client"].outcomes[other_id] = CodingTaskOutcome(
        other_id, "READY_FOR_REVIEW", str(checkpoint),
        ReviewBundle(other_id, "lease", "kaggle-han",
                     _git(repo, "rev-parse", "HEAD").stdout.strip(), other_patch,
                     "Kite test run: PASSED", 20))
    foreign = _owner_code(site, "apply", other_id)
    cross = web.post(apply_url, headers=headers, json={"confirmation_code": foreign})
    assert "không khớp" in _err(cross, 400)
    assert _code_used(site, foreign) is False
    applied_other = web.post(f"/api/tasks/{other_id}/apply", headers=headers,
                             json={"confirmation_code": foreign})
    assert applied_other.status_code == 200, applied_other.text


def test_a7_d2_patch_changed_after_mint_rejects_then_recovers(tmp_path):
    """Patch đổi sau khi cấp mã → 400 'không khớp'; khôi phục đúng byte patch
    gốc → cùng mã đó áp được (mã buộc theo hash, không bị đốt oan)."""
    site = _real_site(tmp_path)
    web, headers = site["client"], site["headers"]
    apply_url = f"/api/tasks/{site['task_id']}/apply"
    code = _owner_code(site, "apply")

    patch_path = site["ops"].state_dir / "tasks" / task_slug(site["task_id"]) / "result.patch"
    original = patch_path.read_bytes()
    patch_path.write_bytes(original + b"\n")
    changed = web.post(apply_url, headers=headers, json={"confirmation_code": code})
    assert "không khớp" in _err(changed, 400)
    assert _code_used(site, code) is False

    patch_path.write_bytes(original)
    applied = web.post(apply_url, headers=headers, json={"confirmation_code": code})
    assert applied.status_code == 200 and applied.json()["applied"] is True, applied.text


def test_a7_d2_conflict_and_dirty_repo_do_not_burn_the_code(tmp_path):
    """Apply xung đột (HEAD đã đổi) → 400 cấu trúc apply_conflict + mã còn
    nguyên; repo bẩn → 400 + mã còn nguyên; gỡ xung đột/bẩn → cùng mã áp
    được. Commit trước khi áp → 400 'chưa được áp' + mã commit còn nguyên;
    file lạ đang staged → 400 + mã còn nguyên."""
    site = _real_site(tmp_path)
    web, headers, repo, head = site["client"], site["headers"], site["repo"], site["head"]
    apply_url = f"/api/tasks/{site['task_id']}/apply"
    commit_url = f"/api/tasks/{site['task_id']}/commit"
    apply_code = _owner_code(site, "apply")
    commit_code = _owner_code(site, "commit")

    early = web.post(commit_url, headers=headers,
                     json={"message": "Fix", "confirmation_code": commit_code})
    assert "chưa được áp" in _err(early, 400)
    assert _code_used(site, commit_code) is False

    (repo / "calc.py").write_text("x = 9\n")                # repo bẩn
    dirty = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert "đang có thay đổi chưa commit" in _err(dirty, 400)
    assert str(repo) not in dirty.text
    assert _code_used(site, apply_code) is False
    _git(repo, "checkout", "--", "calc.py")

    (repo / "calc.py").write_text("x = 3\n")                # HEAD đổi → xung đột
    _git(repo, "commit", "-qam", "move head")
    conflict = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert conflict.status_code == 400, conflict.text
    body = conflict.json()
    assert body["code"] == "apply_conflict" and body["task_id"] == site["task_id"]
    assert body["head"] and "calc.py" in body["failed_files"]
    assert _code_used(site, apply_code) is False
    # Lỗi xung đột được ghi bền vững cho trang chi tiết.
    detail = web.get(f"/api/tasks/{site['task_id']}", headers=headers).json()
    assert detail["last_apply_error"]["code"] == "apply_conflict"

    _git(repo, "reset", "-q", "--hard", head)
    applied = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert applied.status_code == 200, applied.text
    detail = web.get(f"/api/tasks/{site['task_id']}", headers=headers).json()
    assert detail["last_apply_error"] is None               # áp xong thì xóa lỗi cũ

    (repo / "other.txt").write_text("lạ\n")
    _git(repo, "add", "other.txt")
    staged = web.post(commit_url, headers=headers,
                      json={"message": "Fix", "confirmation_code": commit_code})
    assert "staged" in _err(staged, 400)
    assert _code_used(site, commit_code) is False
    _git(repo, "reset", "-q")
    (repo / "other.txt").unlink()
    committed = web.post(commit_url, headers=headers,
                         json={"message": "Fix calc", "confirmation_code": commit_code})
    assert committed.status_code == 200, committed.text


def test_a7_d2_explicit_task_required_for_apply_commit(tmp_path):
    """Apply/commit không bao giờ dùng 'task mới nhất': alias latest và mảnh
    id <4 ký tự → 400; mảnh ≥4 ký tự khớp duy nhất → áp được; message rỗng
    bị từ chối trước khi kiểm mã (mã không bị đốt)."""
    site = _real_site(tmp_path)
    web, headers = site["client"], site["headers"]
    task_id = site["task_id"]
    apply_code = _owner_code(site, "apply")

    for alias in ("latest", "last"):
        refused = web.post(f"/api/tasks/{alias}/apply", headers=headers,
                           json={"confirmation_code": apply_code})
        assert "ghi rõ task_id" in _err(refused, 400), alias
    short = web.post(f"/api/tasks/{task_id[-2:]}/apply", headers=headers,
                     json={"confirmation_code": apply_code})
    assert "ghi rõ hơn" in _err(short, 400)
    assert _code_used(site, apply_code) is False

    applied = web.post(f"/api/tasks/{task_id[-4:]}/apply", headers=headers,
                       json={"confirmation_code": apply_code})
    assert applied.status_code == 200 and applied.json()["task_id"] == task_id, applied.text

    commit_code = _owner_code(site, "commit")
    empty = web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                     json={"message": "   ", "confirmation_code": WRONG_CODE})
    assert "commit message đang trống" in _err(empty, 400)
    assert _code_used(site, commit_code) is False
    committed = web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                         json={"message": "Fix calc", "confirmation_code": commit_code})
    assert committed.status_code == 200, committed.text


def test_a7_d2_codes_never_land_in_journal_audit_or_disk(tmp_path):
    """Mã thật không xuất hiện ở journal/actions.jsonl (chỉ [redacted]),
    audit, hay confirmations.json (chỉ digest); mã sai gửi lên cũng không
    lọt vào bất kỳ bản ghi nào."""
    site = _real_site(tmp_path)
    web, headers = site["client"], site["headers"]
    apply_url = f"/api/tasks/{site['task_id']}/apply"
    code = _owner_code(site, "apply")

    web.post(apply_url, headers=headers, json={"confirmation_code": WRONG_CODE})
    assert web.post(apply_url, headers=headers,
                    json={"confirmation_code": code}).status_code == 200

    state = site["ops"].state_dir
    journal_text = (state / "journal" / "actions.jsonl").read_text(encoding="utf-8")
    assert "[redacted]" in journal_text
    assert code not in journal_text and WRONG_CODE not in journal_text
    confirmations = (state / "confirmations.json").read_text(encoding="utf-8")
    assert code not in confirmations and confirm._digest(code) in confirmations
    audit_text = json.dumps(site["store"].audit_rows())
    assert code not in audit_text and WRONG_CODE not in audit_text


def test_a7_confirm_codes_mint_contract(tmp_path):
    """Cấp mã qua web: tắt web-codes → 403; sai mật khẩu/2FA → 403; phiên
    drift → 403; task không có → 400; task chưa có patch → 409 không lộ
    đường dẫn; đúng → 200 cặp mã buộc đúng (action, task, hash), audit chỉ
    giữ patch_sha256, mã 2FA đã dùng không cấp lại được."""
    from tests.poc.kaggle_worker.test_web import code as totp

    site = _real_site(tmp_path, web_codes=False)
    web, headers, clock = site["client"], site["headers"], site["clock"]
    url = f"/api/tasks/{site['task_id']}/confirm-codes"

    def mint(password=PASSWORD, offset=1, task_id=None, extra_headers=None):
        clock["now"] += 31
        return web.post(f"/api/tasks/{task_id or site['task_id']}/confirm-codes",
                        headers={**headers, **(extra_headers or {})},
                        json={"password": password, "code": totp(clock, offset)})

    off = mint()
    assert "web-codes on" in _err(off, 403)
    assert not (site["ops"].state_dir / "confirmations.json").exists()

    # Bật web-codes như chủ máy chạy `kite tasks web-codes on`.
    config_path = site["ops"].state_dir / "config.json"
    raw = json.loads(config_path.read_text())
    raw["web"] = {"confirm_codes": True}
    config_path.write_text(json.dumps(raw))

    assert _err(mint(password="sai-mat-khau-A7"), 403) == "mật khẩu hoặc mã 2FA không đúng"
    assert _err(mint(offset=5), 403) == "mật khẩu hoặc mã 2FA không đúng"
    drifted = mint(extra_headers={"User-Agent": "TrinhDuyetKhac/1.0"})
    assert "đổi địa chỉ IP hoặc trình duyệt" in _err(drifted, 403)
    assert "missing" in _err(mint(task_id="missing"), 400)

    import asyncio
    fresh_id = asyncio.run(site["ops"].start_task(str(site["repo"]), "task chưa chạy"))["task_id"]
    no_patch = mint(task_id=fresh_id)
    message = _err(no_patch, 409)
    assert "chưa có patch kết quả" in message
    assert str(site["path"]) not in no_patch.text

    ok = mint()
    assert ok.status_code == 200, ok.text
    shown = ok.json()
    assert shown["task_id"] == site["task_id"] and shown["expires_in_minutes"] == 15
    assert shown["files"] == ["calc.py", "notes.md"] and shown["lines"] == "+2/-1"
    patch = site["ops"].state_dir / "tasks" / task_slug(site["task_id"]) / "result.patch"
    digest = confirm.patch_sha256(patch.read_bytes())
    assert shown["patch_sha256"] == digest
    confirm.check_code(site["ops"].state_dir, "apply", site["task_id"], digest, shown["apply_code"])
    confirm.check_code(site["ops"].state_dir, "commit", site["task_id"], digest, shown["commit_code"])
    assert PASSWORD not in ok.text and SECRET not in ok.text

    # Mã 2FA vừa dùng không cấp lại được (cùng cửa sổ).
    replay = web.post(url, headers=headers,
                      json={"password": PASSWORD, "code": totp(clock, 1)})
    assert replay.status_code == 403, replay.text

    rows = [r for r in site["store"].audit_rows() if r["action"] == "confirm_codes"]
    ok_rows = [r for r in rows if r["ok"]]
    assert len(ok_rows) == 1 and ok_rows[0]["detail"] == {"patch_sha256": digest}
    audit_text = json.dumps(site["store"].audit_rows())
    assert shown["apply_code"] not in audit_text and shown["commit_code"] not in audit_text

    # Cặp mã vừa cấp dùng được ngay qua API.
    applied = web.post(f"/api/tasks/{site['task_id']}/apply", headers=headers,
                       json={"confirmation_code": shown["apply_code"]})
    assert applied.status_code == 200, applied.text


def test_a7_real_ops_action_validation(tmp_path):
    """Ops thật: instruct rỗng / task đã xong → 400; note verdict lạ → 400;
    cancel gửi signal thật + ghi marker; signal hỏng → 400; dismiss xóa
    last_apply_error trong store + ghi journal note."""
    site = _real_site(tmp_path)
    web, headers, task_id = site["client"], site["headers"], site["task_id"]

    empty = web.post(f"/api/tasks/{task_id}/instruct", headers=headers, json={"text": "  "})
    assert "chỉ dẫn đang trống" in _err(empty, 400)
    done = web.post(f"/api/tasks/{task_id}/instruct", headers=headers, json={"text": "làm tiếp"})
    assert "đã kết thúc" in _err(done, 400)

    bad_note = web.post(f"/api/tasks/{task_id}/note", headers=headers, json={"verdict": "meh"})
    assert "verdict phải là" in _err(bad_note, 400)
    good_note = web.post(f"/api/tasks/{task_id}/note", headers=headers,
                         json={"verdict": "good", "reason": "đúng ý"})
    assert good_note.status_code == 200 and good_note.json()["saved"] is True

    cancelled = web.post(f"/api/tasks/{task_id}/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json()["cancelled"] is True, cancelled.text
    assert (task_id, "cancel", ()) in site["fake_client"].signals

    handle = site["fake_client"].get_workflow_handle(task_id)

    async def broken_signal(signal, *args):
        raise RuntimeError(f"temporal down {LEAK_MARKER}")

    handle.signal = broken_signal
    site["fake_client"].get_workflow_handle = lambda _id: handle
    paused = web.post(f"/api/tasks/{task_id}/pause", headers=headers)
    assert paused.status_code == 400, paused.text
    assert "không gửi được tới task" in paused.json()["error"]

    with SQLiteSchedulerStore(site["ops"].db_path) as store:
        store.set_last_apply_error(task_id, {"code": "apply_conflict", "head": "abc",
                                             "failed_files": ["calc.py"], "at": int(time.time()),
                                             "task_id": task_id})
    dismissed = web.post(f"/api/tasks/{task_id}/apply-error/dismiss", headers=headers)
    assert dismissed.status_code == 200 and dismissed.json()["ok"] is True
    with SQLiteSchedulerStore(site["ops"].db_path) as store:
        assert store.get_task(task_id)["last_apply_error"] is None
    notes = (site["ops"].state_dir / "journal" / "notes.jsonl").read_text(encoding="utf-8")
    assert "patch đã bỏ" in notes


# ================================================================== Mảnh 4: workspace
def _seed_workspace(site):
    """Scheduler store thật + patch trên đĩa cho workspace scan (app thật)."""
    state = site["path"]
    db_path = state / "scheduler.sqlite3"
    store = SQLiteSchedulerStore(db_path)
    store.enqueue(ScheduledTask(task_id="task-1", role="coding", model_id=None, repo_head="abc",
                                branch="main", payload_json='{"goal": "sửa parser"}',
                                estimated_gpu_seconds=1, priority=0, created_at=time.time() - 60))
    store.enqueue(ScheduledTask(task_id="task-2", role="coding", model_id=None, repo_head="abc",
                                branch="main", payload_json='{"goal": "task lỗi"}',
                                estimated_gpu_seconds=1, priority=0, created_at=time.time() - 120))
    store.close()
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET state='COMPLETED' WHERE task_id='task-1'")
        db.execute("UPDATE tasks SET state='FAILED', last_error='hết GPU' WHERE task_id='task-2'")
        db.commit()
    patch_dir = state / "tasks" / task_slug("task-1")
    patch_dir.mkdir(parents=True)
    (patch_dir / "result.patch").write_text(
        "diff --git a/parser.py b/parser.py\n--- a/parser.py\n+++ b/parser.py\n@@ -1 +1 @@\n-x\n+y\n",
        encoding="utf-8")
    site["ops"].db_path = db_path
    return db_path


def test_a7_workspace_queue_and_needs_decision(tmp_path):
    """Queue chỉ patch_awaiting; needs-decision đủ loại + chỉ đọc (không ghi
    notified); store chưa có → []; db hỏng → 409 không 500; journal hỏng
    kiểu → vẫn 200."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)

    assert client.get("/api/workspace/queue", headers=headers).json() == {"items": []}
    assert client.get("/api/workspace/needs-decision", headers=headers).json() == {"items": []}

    _seed_workspace(site)
    queue = client.get("/api/workspace/queue", headers=headers)
    assert queue.status_code == 200, queue.text
    items = queue.json()["items"]
    assert [i["key"] for i in items] == ["patch:task-1"]
    assert items[0]["kind"] == "patch_awaiting" and items[0]["link"] == "/tasks/task-1"
    assert items[0]["title"] == "sửa parser"

    needs = client.get("/api/workspace/needs-decision", headers=headers).json()["items"]
    kinds = {i["key"]: i["kind"] for i in needs}
    assert kinds == {"patch:task-1": "patch_awaiting", "failed:task-2": "task_failed"}
    assert not (site["path"] / "needs_decision" / "notified.json").exists()

    journal_dir = site["path"] / "journal"
    journal_dir.mkdir(exist_ok=True)
    (journal_dir / "actions.jsonl").write_text(
        json.dumps({"ts": NOW, "tool": "apply_result", "ok": True, "task_id": ["hỏng"]}) + "\n",
        encoding="utf-8")
    assert client.get("/api/workspace/queue", headers=headers).status_code == 200

    db_path = site["path"] / "scheduler.sqlite3"
    db_path.write_bytes(b"khong phai sqlite" * 10)
    _no_leak(_err(client.get("/api/workspace/queue", headers=headers), 409), site)
    _err(client.get("/api/workspace/needs-decision", headers=headers), 409)


def test_a7_workspace_review_contract(tmp_path):
    """Review: task không có/chưa có patch → 404; tạo phiên → thư mục review
    + proxy đúng allowlist; đường OpenCode bị cấm → 403; khóa lạ → 400;
    phiên của thư mục khác → 404; OpenCode sập → 502; sai phương thức → 405."""
    from tests.poc.kaggle_worker.test_goi4_workspace import OpenCodeStub
    from http.server import ThreadingHTTPServer
    import threading

    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    _seed_workspace(site)

    assert "không có task missing" in _err(
        client.post("/api/workspace/review/missing/chat", headers=headers, json={}), 404)
    assert _err(client.post("/api/workspace/review/task-2/chat", headers=headers, json={}),
                404) == "task chưa có patch để review"
    assert _err(client.get("/api/workspace/review/task-1/chat/api/session", headers=headers),
                404) == "chưa có phiên review cho task này: tạo phiên mới trước"
    assert _err(client.post("/api/workspace/queue", headers=headers, json={}), 405) == "phương thức không được phép"

    OpenCodeStub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        site["ctx"].opencode_url = f"http://127.0.0.1:{server.server_port}"
        site["ctx"].opencode_password = "oc-pass-A7"
        created = client.post("/api/workspace/review/task-1/chat", headers=headers, json={})
        assert created.status_code == 200, created.text
        review_dir = site["path"] / "review" / task_slug("task-1")
        assert (review_dir / "AGENTS.md").is_file()
        assert "task-1" in (review_dir / "AGENTS.md").read_text(encoding="utf-8")
        assert "oc-pass-A7" not in created.text
        assert ("review_chat_create", True) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]

        base = "/api/workspace/review/task-1/chat"
        listed = client.get(f"{base}/api/session", headers=headers)
        assert listed.status_code == 200, listed.text
        prompt = client.post(f"{base}/api/session/ses_1/prompt", headers=headers,
                             json={"text": "patch này ổn không?"})
        assert prompt.status_code == 200, prompt.text
        assert ("review_chat", True) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]

        assert _err(client.post(f"{base}/api/session/ses_1/shell", headers=headers, json={}),
                    403) == "web không mở đường này của OpenCode"
        assert _err(client.delete(f"{base}/api/session/ses_1", headers=headers),
                    403) == "web không mở đường này của OpenCode"
        extra = client.post(f"{base}/api/session/ses_1/prompt", headers=headers,
                            json={"text": "x", "agent": "build"})
        assert "không gửi được agent" in _err(extra, 400)
        foreign = client.post(f"{base}/api/session/ses_khac/prompt", headers=headers,
                              json={"text": "x"})
        assert _err(foreign, 404) == "phiên không thuộc thư mục review của task này"
        not_object = client.post(f"{base}/api/session/ses_1/prompt", headers=headers, json=[1])
        assert _err(not_object, 400) == "body phải là JSON object"
    finally:
        server.shutdown()

    site["ctx"].opencode_url = "http://127.0.0.1:9"
    down = client.get("/api/workspace/review/task-1/chat/api/session", headers=headers)
    assert down.status_code == 502, down.text
    assert "oc-pass-A7" not in down.text


# ================================================================== Mảnh 5: journal + quét secret
def _seed_journal(site):
    journal_dir = site["path"] / "journal"
    journal_dir.mkdir(exist_ok=True)
    day1, day2 = NOW - 2 * 86400, NOW - 86400
    at1 = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(day1))
    at2 = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(day2))
    (journal_dir / "gateway.jsonl").write_text("\n".join([
        json.dumps({"ts": day1, "at": at1, "tag": "chat-1", "model": "m1", "prompt_tokens": 10,
                    "completion_tokens": 4, "run_s": 2.0, "queue_s": 1.0, "outcome": "ok"}),
        json.dumps({"ts": day1, "at": at1, "tag": "chat", "model": "m1", "prompt_tokens": 5,
                    "completion_tokens": 1, "run_s": 1.0, "queue_s": 3.0, "outcome": "error",
                    "error": "worker mất kết nối"}),
        json.dumps({"ts": day2, "at": at2, "tag": "bench-x", "model": "m2", "prompt_tokens": 7,
                    "completion_tokens": 2, "run_s": 4.0, "queue_s": 0.5, "outcome": "ok"}),
        json.dumps({"ts": "hỏng", "at": at2, "tag": 123, "model": "m2", "prompt_tokens": "abc",
                    "outcome": "error", "error": {"x": 1}}),
        "{dòng hỏng",
    ]) + "\n", encoding="utf-8")
    (journal_dir / "tasks.jsonl").write_text("\n".join([
        json.dumps({"ts": day1, "at": at1, "task_id": "chat-1", "model": "m1", "task_type": "coding",
                    "verified": True, "seconds": 30, "fix_rounds": 1, "review": "kept",
                    "changed_files": ["a.py"]}),
        json.dumps({"ts": day2, "at": at2, "task_id": "chat-9", "model": "m2", "task_type": "coding",
                    "verified": False, "status": "error", "review": ["hỏng"]}),
    ]) + "\n", encoding="utf-8")
    (journal_dir / "actions.jsonl").write_text("\n".join([
        json.dumps({"ts": day1, "tool": "apply_result", "ok": True, "task_id": "chat-1"}),
        json.dumps({"ts": day2, "tool": ["hỏng"], "ok": False, "task_id": "chat-9"}),
    ]) + "\n", encoding="utf-8")
    (journal_dir / "notes.jsonl").write_text(
        json.dumps({"ts": day1, "task_id": "chat-1", "verdict": "good"}) + "\n", encoding="utf-8")
    (journal_dir / "spend.jsonl").write_text("\n".join([
        json.dumps({"ts": day1, "at": at1, "worker": "w1", "usd": 0.5, "prompt_tokens": 10,
                    "completion_tokens": 4}),
        json.dumps({"ts": day2, "at": at2, "worker": "w1", "usd": "abc", "prompt_tokens": "zz"}),
    ]) + "\n", encoding="utf-8")
    (journal_dir / "launches.jsonl").write_text(
        json.dumps({"ts": day1, "event": "push"}) + "\n", encoding="utf-8")
    return day1, day2, at1[:10], at2[:10]


def test_a7_journal_summary_contract(tmp_path):
    """Summary: số liệu cộng đúng trên bản ghi hợp lệ, bản ghi hỏng kiểu
    không làm 500; days<=0 → toàn bộ; days sai kiểu → 422; POST → 405."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    _seed_journal(site)

    summary = client.get("/api/journal/summary?days=7", headers=headers)
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["tasks"]["runs"] == 2
    assert body["tasks"]["applied"] == 1 and body["tasks"]["committed"] == 0
    assert body["tasks"]["user_notes"] == {"good": 1}
    assert body["gateway"]["requests"] == 3          # bản ghi ts hỏng bị loại khỏi cửa sổ
    assert body["gateway"]["by_model"]["m1"]["prompt_tokens"] == 15
    assert body["gateway"]["errors"] == {"worker mất kết nối": 1}
    assert body["spend"]["w1"]["usd"] == 0.5
    assert body["spend"]["w1"]["prompt_tokens"] == 10
    assert body["autostart"]["pushes"] == 1

    all_time = client.get("/api/journal/summary?days=0", headers=headers).json()
    assert all_time["since"] is None and all_time["gateway"]["requests"] == 4
    assert client.get("/api/journal/summary?days=abc", headers=headers).status_code == 422
    assert _err(client.post("/api/journal/summary", headers=headers, json={}),
                405) == "phương thức không được phép"


def test_a7_journal_events_contract(tmp_path):
    """Events: file lạ → 400 kèm danh sách; mới nhất trước; limit kẹp;
    before loại bản ghi ts hỏng; tag lọc theo tag/task_id/worker."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    day1, day2, _d1, _d2 = _seed_journal(site)

    bad = client.get("/api/journal/events?file=nope", headers=headers)
    assert "gateway, tasks, actions, notes, launches, spend" in _err(bad, 400)
    assert client.get("/api/journal/events?file=../gateway", headers=headers).status_code == 400

    events = client.get("/api/journal/events?file=gateway&limit=100", headers=headers).json()
    assert events["file"] == "gateway" and len(events["records"]) == 4
    assert events["records"][0]["tag"] == 123            # mới nhất (dòng cuối) trước
    limited = client.get("/api/journal/events?file=gateway&limit=0", headers=headers).json()
    assert len(limited["records"]) == 1
    limited = client.get("/api/journal/events?file=gateway&limit=9999", headers=headers).json()
    assert len(limited["records"]) == 4

    before = client.get(f"/api/journal/events?file=gateway&before={day2}", headers=headers).json()
    assert [r["tag"] for r in before["records"]] == ["chat", "chat-1"]
    tagged = client.get("/api/journal/events?file=gateway&tag=chat-1", headers=headers).json()
    assert len(tagged["records"]) == 1
    by_task = client.get("/api/journal/events?file=actions&tag=chat-9", headers=headers).json()
    assert len(by_task["records"]) == 1
    assert client.get("/api/journal/events?file=gateway&limit=abc", headers=headers).status_code == 422


def test_a7_journal_daily_and_spend_contract(tmp_path):
    """Daily: cộng theo ngày đúng, số hỏng kiểu tính 0; spend route không
    500/400 vì dòng spend hỏng."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    _day1, _day2, d1, d2 = _seed_journal(site)

    daily = client.get("/api/journal/daily?days=30", headers=headers)
    assert daily.status_code == 200, daily.text
    days = {row["day"]: row for row in daily.json()["days"]}
    assert days[d1]["requests"] == 2 and days[d1]["errors"] == 1
    assert days[d1]["prompt_tokens"] == 15 and days[d1]["gpu_seconds"] == 3.0
    assert days[d1]["tasks"] == 1 and days[d1]["tasks_ok"] == 1 and days[d1]["usd"] == 0.5
    assert days[d2]["requests"] == 1 and days[d2]["usd"] == 0.0
    assert client.get("/api/journal/daily?days=abc", headers=headers).status_code == 422
    assert client.get("/api/journal/daily?days=9999", headers=headers).status_code == 200

    spend = client.get("/api/spend?days=30", headers=headers)
    assert spend.status_code == 200, spend.text
    by_day = {row["day"]: row for row in spend.json()["days"]}
    assert by_day[d1]["usd"] == 0.5


def test_a7_no_secret_or_internal_path_in_any_task_response(tmp_path):
    """Quét toàn phạm vi: mọi response lỗi/thành công của tasks/workspace/
    journal không chứa mật khẩu, TOTP secret, token worker, CSRF, mã sai
    gửi lên, hay đường dẫn state nội bộ; 422 không echo mật khẩu/mã gửi lên."""
    site = _site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    csrf = headers["X-CSRF-Token"]
    _seed_workspace(site)
    _seed_journal(site)

    responses = [
        client.get("/api/tasks", headers=headers),
        client.get("/api/tasks/chat-1", headers=headers),
        client.get("/api/tasks/missing", headers=headers),
        client.get("/api/tasks/chat-1/patch", headers=headers),
        client.post("/api/tasks", headers=headers, json={"repo": "/x", "goal": "y"}),
        client.post("/api/tasks/chat-1/apply", headers=headers,
                    json={"confirmation_code": WRONG_CODE}),
        client.post("/api/tasks/chat-1/commit", headers=headers,
                    json={"message": "x", "confirmation_code": WRONG_CODE}),
        client.post("/api/tasks/missing/cancel", headers=headers),
        client.post("/api/tasks/chat-1/confirm-codes", headers=headers,
                    json={"password": "A7-PASSWORD-MARKER", "code": "000000"}),
        client.post("/api/tasks/chat-1/confirm-codes", headers=headers,
                    json={"password": "A7-PASSWORD-MARKER"}),          # 422 thiếu code
        client.get("/api/workspace/queue", headers=headers),
        client.get("/api/workspace/needs-decision", headers=headers),
        client.post("/api/workspace/review/missing/chat", headers=headers, json={}),
        client.get("/api/journal/summary", headers=headers),
        client.get("/api/journal/events?file=gateway", headers=headers),
        client.get("/api/journal/daily", headers=headers),
        client.get("/api/spend", headers=headers),
    ]
    for response in responses:
        assert response.status_code != 500, response.text
        text = response.text
        for marker in (PASSWORD, SECRET, csrf, WRONG_CODE, "A7-PASSWORD-MARKER",
                       "w" * 32, str(site["path"])):
            assert marker not in text, (marker, text[:300])
    audit_text = json.dumps(site["store"].audit_rows())
    for marker in (PASSWORD, SECRET, csrf, WRONG_CODE, "A7-PASSWORD-MARKER"):
        assert marker not in audit_text
