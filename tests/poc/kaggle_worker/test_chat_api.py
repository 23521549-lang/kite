"""Trang Chat (lane BE): router riêng poc/kaggle_worker/web/chat_api.py.

Covers the new Chat-page back end only: lead-agent choice (worker by NAME +
ready), the 3-tier session context vs the 32.000-token cap, the kite-session
scoped OpenCode wrappers (history / prompt / stop), .md plan CRUD + weekly
schedule, the read-only D2 status, and the secretary-report aliases.
Routes that already live in app.py (session registry, move, /api/opencode/*,
/api/workers, /api/schedules, /api/secretary/*, task apply/commit) are NOT
duplicated here — the last test guards that.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import confirm  # noqa: E402
from poc.kaggle_worker.backend import task_slug  # noqa: E402
from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, WorkerProfile  # noqa: E402
from poc.kaggle_worker.schedules import ScheduleStore  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web.chat_api import create_router  # noqa: E402
from poc.kaggle_worker.web.chat_store import ChatStore  # noqa: E402

SID = "sess-abc123"
ENV = "env-1"

WORKER_ROWS = [
    {"id": "kaggle-qwen", "label": "Kaggle Qwen", "type": "kaggle", "brand": "Kaggle",
     "models": ["qwen3.6-fast"], "enabled": True, "alive": True, "in_gateway": True,
     "busy": False, "loaded_model": "qwen3.6-fast", "draining": False,
     "seconds_since_heartbeat": 3.0},
    {"id": "deepseek-api", "label": "DeepSeek", "type": "openai", "brand": "DeepSeek",
     "models": ["deepseek-chat"], "enabled": True, "alive": True, "in_gateway": True,
     "busy": True, "loaded_model": "deepseek-chat", "draining": True,
     "seconds_since_heartbeat": 5.0},
    {"id": "off-worker", "label": "Off", "type": "openai", "brand": "Custom",
     "models": [], "enabled": False, "alive": False, "in_gateway": False,
     "busy": False, "loaded_model": None, "draining": False,
     "seconds_since_heartbeat": None},
]


class FakeOps:
    def __init__(self, tmp_path: Path):
        self._db_path = tmp_path / "scheduler.sqlite3"

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    def resolve(self, task_id: str) -> str:
        if task_id == "missing":
            raise ValueError("không có task missing")
        return task_id


class FakeOpenCode:
    """Canned OpenCode server: two sessions in the folder, one with a message."""

    def __init__(self, *, sessions: list[dict] | None = None, fail_list: bool = False):
        self.sessions = sessions if sessions is not None else [
            {"id": "oc-1", "time": {"created": 100}},
            {"id": "oc-2", "time": {"created": 200}}]
        self.fail_list = fail_list
        self.calls: list[tuple] = []

    async def __call__(self, method: str, path: str, *, json_body=None, params=None):
        self.calls.append((method, path))
        if method == "GET" and path == "api/session":
            if self.fail_list:
                return 500, {}
            return 200, {"data": self.sessions}
        if method == "GET" and path == "api/session/oc-1/message":
            return 200, {"data": [{"role": "assistant", "text": "xin chào"}]}
        if method == "GET" and path.endswith("/message"):
            return 200, {"data": []}
        if method == "POST" and path == "api/session":
            return 201, {"data": {"id": "oc-new"}}
        if method == "POST" and path.endswith("/prompt"):
            return 200, {}
        if method == "POST" and path.endswith("/interrupt"):
            return 200, {}
        return 404, {}


def _make_client(tmp_path: Path, *, worker_rows=None, opencode=None,
                 environment_id: str = ENV, web_codes: bool = True,
                 with_session_dir: bool = True, gateway_up: bool = True,
                 base: Path | None = None):
    """A TestClient serving only the chat router, over a real scheduler store.

    ``base`` lets one test build two independent sites under the same tmp_path
    (a second client on the same base reuses the session row as-is).
    """
    root = base if base is not None else tmp_path
    root.mkdir(parents=True, exist_ok=True)
    store = SQLiteSchedulerStore(root / "scheduler.sqlite3")
    try:
        store.create_chat_session(SID, None, environment_id, "chat demo", kind="chat")
    except Exception:  # noqa: BLE001 - a second client on the same tmp_path reuses the row
        pass
    # The lead-agent choice is stored in the chat_session_lead table, which
    # only accepts workers registered in this same scheduler file — so the
    # fake gateway rows are registered here, with their enabled/models
    # (the owner first: the workers table has a foreign key on it).
    store.register_owner_policy(OwnerPolicy(
        owner_id="owner-a", owner_authorized=True, policy_approved=True,
        max_concurrent_sessions=2, quota_remaining_seconds=900,
        quota_observed_at=100.0))
    for row in (worker_rows if worker_rows is not None else WORKER_ROWS):
        store.register_worker(WorkerProfile(
            worker_id=str(row["id"]), owner_id="owner-a", provider_id="fake",
            roles=("coder",),
            # WorkerProfile needs a non-empty model tuple; a row with no
            # models gets a placeholder (the router never asks the store
            # about a model here — it only chooses by worker).
            model_ids=tuple(row.get("models") or ["model-x"]),
            enabled=bool(row.get("enabled", True)), provider_ready=True,
            status_observed_at=100.0, max_concurrency=1))
    store.close()
    repo = root / "repo"
    repo.mkdir(exist_ok=True)
    if not (repo / ".kite.md").exists():
        (repo / ".kite.md").write_text("# Repo\n" + "x" * 400, encoding="utf-8")
    if with_session_dir:
        chat_dir = root / "chat-sessions" / SID
        chat_dir.mkdir(parents=True, exist_ok=True)
        (chat_dir / "opencode.json").write_text("{}", encoding="utf-8")
        (chat_dir / "AGENTS.md").write_text("làm việc bằng tiếng Việt\n", encoding="utf-8")
    ops = FakeOps(root)
    ctx = SimpleNamespace(
        state_dir=root, config_path=root / "config.yaml",
        store=SimpleNamespace(repo_rows=lambda: [
            {"id": ENV, "name": "Repo", "path": str(repo), "url": "", "description": ""}]),
        config=lambda: SimpleNamespace(web_confirm_codes=web_codes),
        ops=lambda: ops, ledger=lambda: None, gateway=None,
        opencode=lambda: ("http://127.0.0.1:4096", "pw"), http_factory=None)
    audited: list[tuple] = []

    def audit(session, action, target, ok=True, detail=None):
        audited.append((action, target, ok))

    async def worker_source():
        return gateway_up, list(worker_rows if worker_rows is not None else WORKER_ROWS)

    app = FastAPI()
    app.include_router(create_router(
        ctx, lambda request: SimpleNamespace(username="owner"), audit,
        store_factory=lambda: SQLiteSchedulerStore(root / "scheduler.sqlite3"),
        worker_source=worker_source, opencode_call=opencode,
        schedule_store=ScheduleStore(root / "scheduler.sqlite3")))
    return TestClient(app, raise_server_exceptions=False)


# ------------------------------------------------------------------ lead agent
def test_lead_agents_ready_by_name_and_gateway_down(tmp_path):
    client = _make_client(tmp_path)
    body = client.get("/api/chat/lead-agents").json()
    assert body["gateway_up"] is True and body["ready_count"] == 1
    names = [a["name"] for a in body["lead_agents"]]
    assert names == ["kaggle-qwen", "deepseek-api"]  # ready first; disabled worker skipped
    assert "off-worker" not in names
    by_id = {a["worker_id"]: a for a in body["lead_agents"]}
    assert by_id["kaggle-qwen"]["ready"] is True
    assert by_id["kaggle-qwen"]["label"] == "Kaggle Qwen"
    assert by_id["deepseek-api"]["ready"] is False  # draining: not ready

    # Gateway down: nobody is ready, and no status is fabricated.
    down = _make_client(tmp_path, gateway_up=False)
    down_body = down.get("/api/chat/lead-agents").json()
    assert down_body["gateway_up"] is False and down_body["ready_count"] == 0
    assert all(a["ready"] is False for a in down_body["lead_agents"])


def test_lead_agent_label_falls_back_to_worker_id(tmp_path):
    """D4: label không bao giờ None khi worker đã chọn còn tồn tại.

    Worker không có label (label None / thiếu key) thì cả ba chỗ trả label
    đều dùng worker_id: danh sách lead-agents, POST chọn, GET lựa chọn.
    """
    rows = [{"id": "plain-worker", "type": "openai", "brand": "Custom",
             "models": [], "enabled": True, "alive": True, "in_gateway": True,
             "busy": False, "loaded_model": None, "draining": False,
             "seconds_since_heartbeat": 1.0}]
    client = _make_client(tmp_path, worker_rows=rows)
    listed = client.get("/api/chat/lead-agents").json()["lead_agents"]
    assert [a["label"] for a in listed] == ["plain-worker"]
    chosen = client.post(f"/api/chat/sessions/{SID}/lead-agent",
                         json={"worker_id": "plain-worker"}).json()
    assert chosen["label"] == "plain-worker"
    got = client.get(f"/api/chat/sessions/{SID}/lead-agent").json()
    assert got["worker_id"] == "plain-worker" and got["label"] == "plain-worker"


def test_lead_agent_set_get_clear_roundtrip(tmp_path):
    client = _make_client(tmp_path)
    assert client.get(f"/api/chat/sessions/{SID}/lead-agent").json()["worker_id"] is None
    resp = client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "kaggle-qwen"})
    assert resp.status_code == 200
    assert resp.json()["worker_name"] == "kaggle-qwen" and resp.json()["ready"] is True
    # The choice lives in the chat_session_lead table now, not in a
    # lead-agent.json file in the session folder.
    chat_store = ChatStore(tmp_path / "scheduler.sqlite3")
    try:
        assert chat_store.get_lead_worker(SID)["worker_id"] == "kaggle-qwen"
    finally:
        chat_store.close()
    assert not (tmp_path / "chat-sessions" / SID / "lead-agent.json").exists()
    got = client.get(f"/api/chat/sessions/{SID}/lead-agent").json()
    assert got["worker_id"] == "kaggle-qwen" and got["label"] == "Kaggle Qwen"
    assert client.delete(f"/api/chat/sessions/{SID}/lead-agent").json()["cleared"] is True
    assert client.get(f"/api/chat/sessions/{SID}/lead-agent").json()["worker_id"] is None


def test_lead_agent_rejects_unknown_disabled_and_archived(tmp_path):
    client = _make_client(tmp_path)
    assert client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "nope"}).status_code == 404
    assert client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "off-worker"}).status_code == 409
    assert client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "  "}).status_code == 400
    assert client.get("/api/chat/sessions/nope/lead-agent").status_code == 404
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    store.set_chat_session_status(SID, "archived")
    store.close()
    assert client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "kaggle-qwen"}).status_code == 409


def test_lead_agent_not_ready_choice_is_allowed_with_warning(tmp_path):
    client = _make_client(tmp_path)
    resp = client.post(f"/api/chat/sessions/{SID}/lead-agent",
                       json={"worker_id": "deepseek-api"})
    assert resp.status_code == 200 and resp.json()["ready"] is False
    assert "chưa ready" in (resp.json()["note"] or "")


# ------------------------------------------------------------------ context
def _enqueue_task(tmp_path, task_id="task-1"):
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    store.enqueue(ScheduledTask(
        task_id=task_id, role="coder", model_id=None, repo_head="h", branch="b",
        payload_json='{"goal": "sửa lỗi đăng nhập"}', estimated_gpu_seconds=60,
        priority=1, created_at=100.0, chat_session_id=SID, environment_id=ENV,
        main_repo=str(tmp_path / "repo")))
    store.close()


def test_context_three_tiers_tokens_and_cap(tmp_path):
    _enqueue_task(tmp_path)
    client = _make_client(tmp_path)
    body = client.get(f"/api/chat/sessions/{SID}/context").json()
    assert body["token_cap"] == 32000 and body["over_cap"] is False
    assert body["distillation"]["available"] is False
    assert "chưa có trong code thật" in body["distillation"]["note"]
    # Shape chuẩn (wave 2): FE đọc tiers/total_tokens; layers và
    # total_tokens_estimate chỉ là alias tương thích, cùng giá trị.
    assert body["tiers"] == body["layers"]
    assert body["total_tokens"] == body["total_tokens_estimate"]
    assert [tier["key"] for tier in body["tiers"]] == ["repo", "session", "task"]
    assert [tier["label"] for tier in body["tiers"]] == ["Repo (.kite.md)", "Session", "Task"]
    tiers = {layer["name"]: layer for layer in body["tiers"]}
    assert tiers["repo"]["present"] is True
    assert tiers["repo"]["chars"] == len("# Repo\n" + "x" * 400)
    assert tiers["repo"]["tokens"] == tiers["repo"]["chars"] // 4
    assert tiers["session"]["present"] is True
    assert tiers["task"]["present"] is True
    assert tiers["task"]["tasks"][0]["task_id"] == "task-1"
    assert tiers["task"]["tasks"][0]["goal"] == "sửa lỗi đăng nhập"
    assert body["total_tokens"] == sum(l["tokens"] for l in body["tiers"])
    assert body["total_tokens_estimate"] == body["total_tokens"]
    assert "ước tính" in body["token_note"]
    # detail: tầng có dữ liệu thì None, tầng trống thì ghi rõ lý do.
    assert tiers["repo"]["detail"] is None and tiers["session"]["detail"] is None
    assert tiers["task"]["detail"] is None


def test_context_default_env_has_no_repo_tier(tmp_path):
    client = _make_client(tmp_path, environment_id="default")
    tiers = {l["name"]: l for l in
             client.get(f"/api/chat/sessions/{SID}/context").json()["tiers"]}
    assert tiers["repo"]["present"] is False and "Default" in (tiers["repo"]["note"] or "")
    assert tiers["task"]["present"] is False  # no task enqueued: no fabricated data
    assert client.get("/api/chat/sessions/nope/context").status_code == 404


def test_context_missing_kite_md_says_so(tmp_path):
    client = _make_client(tmp_path)
    (tmp_path / "repo" / ".kite.md").unlink()
    tiers = {l["name"]: l for l in
             client.get(f"/api/chat/sessions/{SID}/context").json()["tiers"]}
    assert tiers["repo"]["present"] is False
    assert "chưa có dữ liệu thật" in (tiers["repo"]["note"] or "")


# ------------------------------------------------------------------ OpenCode wrappers
def test_messages_lists_only_this_folders_sessions(tmp_path):
    client = _make_client(tmp_path, opencode=FakeOpenCode())
    body = client.get(f"/api/chat/sessions/{SID}/messages").json()
    assert body["message_count"] == 1
    assert [s["opencode_session_id"] for s in body["sessions"]] == ["oc-1", "oc-2"]
    assert body["sessions"][0]["messages"][0]["text"] == "xin chào"


def test_messages_no_chat_dir_is_409_and_opencode_down_is_502(tmp_path):
    client = _make_client(tmp_path, opencode=FakeOpenCode(), with_session_dir=False)
    assert client.get(f"/api/chat/sessions/{SID}/messages").status_code == 409
    client2 = _make_client(tmp_path, opencode=FakeOpenCode(fail_list=True))
    assert client2.get(f"/api/chat/sessions/{SID}/messages").status_code == 502


def test_prompt_uses_newest_session_and_creates_when_none(tmp_path):
    oc = FakeOpenCode()
    client = _make_client(tmp_path, opencode=oc)
    resp = client.post(f"/api/chat/sessions/{SID}/prompt", json={"text": "làm đi"})
    assert resp.status_code == 200
    assert resp.json()["opencode_session_id"] == "oc-2"  # newest by time.created
    assert ("POST", "api/session/oc-2/prompt") in oc.calls
    assert client.post(f"/api/chat/sessions/{SID}/prompt", json={"text": "  "}).status_code == 400
    assert client.post(f"/api/chat/sessions/{SID}/prompt",
                       json={"text": "x", "opencode_session_id": "oc-1"}).json()["opencode_session_id"] == "oc-1"
    assert client.post(f"/api/chat/sessions/{SID}/prompt",
                       json={"text": "x", "opencode_session_id": "oc-other"}).status_code == 404

    oc_empty = FakeOpenCode(sessions=[])
    client2 = _make_client(tmp_path, opencode=oc_empty)
    resp2 = client2.post(f"/api/chat/sessions/{SID}/prompt", json={"text": "bắt đầu"})
    assert resp2.status_code == 200 and resp2.json()["opencode_session_id"] == "oc-new"


def test_stop_interrupts_and_404_when_no_session(tmp_path):
    client = _make_client(tmp_path, opencode=FakeOpenCode())
    resp = client.post(f"/api/chat/sessions/{SID}/stop", json={})
    assert resp.status_code == 200 and resp.json()["stopped"] is True
    assert resp.json()["opencode_session_id"] == "oc-2"
    client2 = _make_client(tmp_path, opencode=FakeOpenCode(sessions=[]))
    assert client2.post(f"/api/chat/sessions/{SID}/stop", json={}).status_code == 404


# ------------------------------------------------------------------ plans
def test_plan_crud_and_schedule_link(tmp_path):
    client = _make_client(tmp_path)
    assert client.get("/api/chat/plans").json() == {"plans": []}
    resp = client.post("/api/chat/plans", json={
        "name": "ke-hoach.md", "content": "# Kế hoạch\n",
        "schedule": {"weekdays": [1, 3, 5], "run_at": "09:00"}})
    assert resp.status_code == 201
    assert resp.json()["name"] == "ke-hoach.md"
    assert resp.json()["schedule"]["kind"] == "weekly"
    assert resp.json()["schedule"]["weekdays"] == [1, 3, 5]
    assert resp.json()["schedule"]["next_run"] is not None
    assert (tmp_path / "chat-plans" / "ke-hoach.md").read_text(encoding="utf-8") == "# Kế hoạch\n"
    got = client.get("/api/chat/plans/ke-hoach.md").json()
    assert got["content"] == "# Kế hoạch\n" and len(got["schedules"]) == 1
    assert [p["name"] for p in client.get("/api/chat/plans").json()["plans"]] == ["ke-hoach.md"]
    patched = client.patch("/api/chat/plans/ke-hoach.md",
                           json={"content": "# Kế hoạch mới\n"})
    assert patched.status_code == 200 and patched.json()["content"] == "# Kế hoạch mới\n"
    assert client.patch("/api/chat/plans/ke-hoach.md",
                        json={"content": "x", "name": "y"}).status_code == 400
    deleted = client.delete("/api/chat/plans/ke-hoach.md").json()
    assert deleted["deleted"] is True and deleted["schedules_deleted"] == 1
    assert not (tmp_path / "chat-plans" / "ke-hoach.md").exists()
    assert ScheduleStore(tmp_path / "scheduler.sqlite3").list() == []
    assert client.get("/api/chat/plans/ke-hoach.md").status_code == 404


def test_plan_rejects_traversal_duplicate_and_bad_schedule(tmp_path):
    client = _make_client(tmp_path)
    assert client.post("/api/chat/plans",
                       json={"name": "../x.md", "content": "x"}).status_code == 400
    assert client.post("/api/chat/plans",
                       json={"name": "noext", "content": "x"}).status_code == 400
    assert client.post("/api/chat/plans",
                       json={"name": "a.md", "content": "x"}).status_code == 201
    assert client.post("/api/chat/plans",
                       json={"name": "a.md", "content": "y"}).status_code == 409
    assert client.post("/api/chat/plans", json={
        "name": "b.md", "content": "x",
        "schedule": {"weekdays": [], "run_at": "09:00"}}).status_code == 400
    assert client.post("/api/chat/plans", json={
        "name": "b.md", "content": "x",
        "schedule": {"weekdays": [1], "run_at": "25:00"}}).status_code == 400
    assert not (tmp_path / "chat-plans" / "b.md").exists()  # failed schedule: no file left


# ------------------------------------------------------------------ D2 + secretary
def test_d2_status_with_and_without_patch(tmp_path):
    patch_dir = tmp_path / "tasks" / task_slug("task-1")
    patch_dir.mkdir(parents=True)
    patch = patch_dir / "result.patch"
    patch.write_bytes(b"diff --git a/x b/x\n+new\n")
    client = _make_client(tmp_path)
    body = client.get("/api/chat/d2/task-1").json()
    assert body["patch_present"] is True
    assert body["patch_sha256"] == confirm.patch_sha256(patch.read_bytes())
    assert body["code_ttl_minutes"] == 15 and body["web_confirm_codes"] is True
    assert body["apply_endpoint"] == "/api/tasks/task-1/apply"
    assert body["commit_endpoint"] == "/api/tasks/task-1/commit"
    body2 = client.get("/api/chat/d2/task-2").json()
    assert body2["patch_present"] is False and body2["patch_sha256"] is None
    assert "chưa có dữ liệu thật" in (body2["note"] or "")
    assert client.get("/api/chat/d2/missing").status_code == 404


def test_secretary_aliases(tmp_path):
    from poc.kaggle_worker import secretary as sec
    from datetime import date

    sec.save_report(tmp_path, date(2026, 11, 29), "# Báo cáo ngày 29/11/2026\n\nNội dung.\n")
    client = _make_client(tmp_path)
    assert client.get("/api/chat/secretary/reports").json() == {
        "reports": [{"date": "2026-11-29", "title": "Báo cáo ngày 29/11/2026"}]}
    got = client.get("/api/chat/secretary/reports/2026-11-29").json()
    assert got["date"] == "2026-11-29" and "Nội dung." in got["markdown"]
    assert client.get("/api/chat/secretary/reports/29-11-2026").status_code == 400
    assert client.get("/api/chat/secretary/reports/2026-11-28").status_code == 404


def test_router_does_not_duplicate_app_py_session_routes():
    """Move/archive/delete and the OpenCode proxy already live in app.py."""
    from poc.kaggle_worker.web.chat_api import create_router as build

    router = build(SimpleNamespace(state_dir="/tmp/x"), lambda r: None, lambda *a: None)
    paths = {(route.path, tuple(route.methods or ())) for route in router.routes}
    for path, _ in paths:
        assert "/move" not in path and "/archive" not in path, path
    assert not any(path == "/api/chat/sessions/{kite_session_id}"
                   and "DELETE" in methods for path, methods in paths)
    assert all(path.startswith("/api/chat/") for path, _ in paths)
