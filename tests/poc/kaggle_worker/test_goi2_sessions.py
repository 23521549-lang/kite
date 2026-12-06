"""Gói 2 (worker (a)): chat sessions per environment, environments (register + clone),
and the origin stamp on task detail. Backend only; the frontend reads these routes."""

from __future__ import annotations

from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import signal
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

from poc.kaggle_worker.mcp_server import ApplyConflictError, KiteToolError  # noqa: E402
from poc.kaggle_worker.protocol import ScheduledTask  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore, StoreError  # noqa: E402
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


def make_repo(path: Path, *, branch: str | None = None) -> dict[str, str]:
    """A sample repo with a commit on main and, optionally, a second branch."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    git("config", "user.email", "t@t", path=path)
    git("config", "user.name", "t", path=path)
    (path / "README.md").write_text("hi\n", encoding="utf-8")
    git("add", ".", path=path)
    git("commit", "-qm", "init", path=path)
    heads = {"main": git("rev-parse", "HEAD", path=path).stdout.strip()}
    if branch:
        git("checkout", "-qb", branch, path=path)
        (path / "feat.txt").write_text("f\n", encoding="utf-8")
        git("add", ".", path=path)
        git("commit", "-qm", "feat", path=path)
        heads[branch] = git("rev-parse", "HEAD", path=path).stdout.strip()
        git("checkout", "-q", "main", path=path)
    return heads


class FakeOps:
    """KiteOps as the routes use it, plus a real scheduler store for the registry."""

    def __init__(self, tmp_path: Path):
        self.calls: list[tuple] = []
        self.allowed_roots = [tmp_path]
        self._db_path = tmp_path / "scheduler.sqlite3"

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append(("logged", tool))
        return await method(*args, **kwargs)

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
        raise ApplyConflictError(task_id, "deadbeef", ["a.py"], "patch failed: a.py")

    async def repo_status(self, repo):
        if "outside" in repo:
            raise KiteToolError(f"{repo} nằm ngoài các thư mục được phép")
        path = Path(repo)
        if (path / ".git").is_dir():
            status = git("status", "--short", path=path, check=False).stdout.strip()
            return {"repo": str(path), "branch": git("rev-parse", "--abbrev-ref", "HEAD", path=path).stdout.strip(),
                    "head": git("rev-parse", "HEAD", path=path).stdout.strip(),
                    "changes": status or "(không có thay đổi)", "diff_stat": "",
                    "recent_commits": git("log", "-8", "--oneline", path=path).stdout.strip(),
                    "kite_yml": None}
        return {"repo": repo, "clean": True}

    async def memory_show(self, repo=""):
        return {"chat": [], "repo": repo, "lessons": ["1. test lesson"] if repo else []}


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


# ------------------------------------------------------------------ store registry
def test_registry_create_read_move_archive_keeps_row(tmp_path):
    store = SQLiteSchedulerStore(tmp_path / "s.sqlite3")
    try:
        row = store.create_chat_session("abc123", None, "default", "hello", kind="chat")
        assert row["status"] == "active" and row["kind"] == "chat" and row["environment_id"] == "default"
        assert row["opencode_session_id"] is None
        move = store.record_session_move("abc123", "default", "repo-x", "picker", note="t")
        assert move["trigger"] == "picker" and move["from_env"] == "default" and move["to_env"] == "repo-x"
        assert store.get_chat_session("abc123")["environment_id"] == "repo-x"
        assert len(store.list_session_moves("abc123")) == 1
        assert len(store.list_chat_sessions(environment_id="repo-x")) == 1
        store.set_chat_session_status("abc123", "deleted")
        kept = store.get_chat_session("abc123")
        assert kept is not None and kept["status"] == "deleted"   # row kept, only status changed
        assert store.list_session_moves("abc123")[0]["note"] == "t"
        with pytest.raises(ValueError):
            store.create_chat_session("bad", None, "default", None, kind="nope")
        with pytest.raises(ValueError):
            store.record_session_move("abc123", "a", "b", "other")
    finally:
        store.close()


def test_list_chat_sessions_newest_first_even_when_timestamps_tie(
    tmp_path, monkeypatch
):
    """Lịch sử Chat xếp phiên mới nhất lên đầu. ``created_at``/``updated_at``
    là INTEGER giây nên hai phiên tạo (và được ghi mapping OpenCode) trong
    cùng một giây sẽ hòa cả hai mốc — thứ tự khi hòa phải là phiên chèn sau
    đứng trước, không phải phiên cũ đứng đầu (lỗi làm
    ``test_chat_delete_session_via_ui_hard_deletes_everywhere`` xóa nhầm
    phiên A: hàng đầu lịch sử là A dù B mới tạo và đang mở). Phiên được cập
    nhật sau (updated_at lớn hơn) vẫn nhảy lên đầu."""
    import time as real_time
    from types import SimpleNamespace

    from poc.kaggle_worker import store as store_mod

    clock = [1000]
    monkeypatch.setattr(store_mod, "time", SimpleNamespace(
        time=lambda: clock[0], sleep=real_time.sleep,
        monotonic=real_time.monotonic, time_ns=real_time.time_ns))
    store = SQLiteSchedulerStore(tmp_path / "s.sqlite3")
    try:
        for sid in ("sess-a", "sess-b", "sess-c"):
            store.create_chat_session(sid, None, "default", sid, kind="chat")
        listed = [s["kite_session_id"] for s in store.list_chat_sessions()]
        assert listed == ["sess-c", "sess-b", "sess-a"], listed
        # Cập nhật A ở giây sau: A nhảy lên đầu, B/C hòa nhau giữ thứ tự chèn.
        clock[0] = 1005
        store.set_chat_session_opencode_id("sess-a", "ses_a")
        listed = [s["kite_session_id"] for s in store.list_chat_sessions()]
        assert listed == ["sess-a", "sess-c", "sess-b"], listed
        # D tạo sau B/C nhưng trước mốc cập nhật của A: updated thắng created.
        clock[0] = 1003
        store.create_chat_session("sess-d", None, "default", "sess-d", kind="chat")
        listed = [s["kite_session_id"] for s in store.list_chat_sessions()]
        assert listed == ["sess-a", "sess-d", "sess-c", "sess-b"], listed
    finally:
        store.close()


def test_set_chat_session_opencode_id_maps_a_real_opencode_session(tmp_path):
    """F1 (lane chat-f1f2): a Kite session starts with opencode_session_id NULL;
    recording the real OpenCode id (``ses_...``) is what lets the Chat tab talk
    to OpenCode at all — the Kite uuid is not a valid OpenCode sessionID."""
    store = SQLiteSchedulerStore(tmp_path / "s.sqlite3")
    try:
        store.create_chat_session("abc123", None, "default", "hello", kind="chat")
        assert store.get_chat_session("abc123")["opencode_session_id"] is None
        mapped = store.set_chat_session_opencode_id("abc123", "ses_abc")
        assert mapped["opencode_session_id"] == "ses_abc"
        assert store.get_chat_session("abc123")["opencode_session_id"] == "ses_abc"
        # A second mapping replaces the first (newest OpenCode session wins).
        assert store.set_chat_session_opencode_id("abc123", "ses_def")["opencode_session_id"] == "ses_def"
        with pytest.raises(StoreError):
            store.set_chat_session_opencode_id("nope", "ses_x")
    finally:
        store.close()


def test_clear_chat_session_opencode_id_drops_the_mapping(tmp_path):
    """s3b-fix: after the OpenCode session is deleted, the Kite row must stop
    pointing at it — a dangling id keeps the Chat tab offering "Xóa phiên
    OpenCode" for a session that no longer exists."""
    store = SQLiteSchedulerStore(tmp_path / "s.sqlite3")
    try:
        store.create_chat_session("abc123", None, "default", "hello", kind="chat")
        store.create_chat_session("def456", None, "default", "other", kind="chat")
        store.set_chat_session_opencode_id("abc123", "ses_abc")
        store.set_chat_session_opencode_id("def456", "ses_def")
        assert store.clear_chat_session_opencode_id("ses_abc") == 1
        assert store.get_chat_session("abc123")["opencode_session_id"] is None
        # The other row's mapping is untouched, and clearing again is a no-op
        # (a legacy OpenCode-only session has no Kite row to clear).
        assert store.get_chat_session("def456")["opencode_session_id"] == "ses_def"
        assert store.clear_chat_session_opencode_id("ses_abc") == 0
        assert store.clear_chat_session_opencode_id("ses_missing") == 0
    finally:
        store.close()


def test_task_origin_columns_survive_reopen(tmp_path):
    path = tmp_path / "s.sqlite3"
    task = ScheduledTask(task_id="t1", role="coder", model_id=None, repo_head="h", branch="b",
                         payload_json='{"goal":"g"}', estimated_gpu_seconds=60, priority=1,
                         created_at=100.0, chat_session_id="abc123", environment_id="repo-x",
                         main_repo="/r")
    first = SQLiteSchedulerStore(path)
    first.enqueue(task)
    first.enqueue(task)                       # re-enqueue with the same content is a no-op
    first.close()
    reopened = SQLiteSchedulerStore(path)
    try:
        got = reopened.get_task("t1")
        assert got["chat_session_id"] == "abc123" and got["environment_id"] == "repo-x"
        assert got["main_repo"] == "/r" and got["last_apply_error"] is None
        old = ScheduledTask(task_id="t0", role="coder", model_id=None, repo_head="h", branch="b",
                            payload_json='{"goal":"g"}', estimated_gpu_seconds=60, priority=1,
                            created_at=99.0)
        reopened.enqueue(old)
        assert reopened.get_task("t0")["chat_session_id"] is None   # old task: unknown origin
    finally:
        reopened.close()


# ------------------------------------------------------------------ chat sessions
def test_create_session_writes_uuid_dir_and_mcp_command(site):
    headers = signed_in(site)
    created = make_session(site, headers, title="hello")
    kite_id = created["kite_session_id"]
    assert len(kite_id) == 32 and all(c in "0123456789abcdef" for c in kite_id)
    assert created["opencode_session_id"] is None
    directory = Path(created["directory"])
    assert directory == site["path"] / "chat-sessions" / kite_id
    assert (directory / "AGENTS.md").is_file()
    command = json.loads((directory / "opencode.json").read_text(encoding="utf-8"))["mcp"]["kite"]["command"]
    assert "--session-id" in command and kite_id in command
    assert command[command.index("--chat-dir") + 1] == str(directory)
    assert (directory / ".git").is_dir()
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [s["kite_session_id"] for s in listed] == [kite_id]
    assert listed[0]["environment_id"] == "default" and listed[0]["title"] == "hello"


class _OpenCodeCreateStub(BaseHTTPRequestHandler):
    """OpenCode 2 as far as creating one session goes: POST /api/session mints
    a real ``ses_...`` id (verified against OpenCode 2.4.3, lane chat-f1f2)."""

    seen: list = []

    def _answer(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        self.seen.append((self.command, self.path, body))
        self._answer(200, {"data": {"id": "ses_2", "time": {"created": 1, "updated": 1}}})

    def log_message(self, *args):
        pass


@pytest.fixture
def opencode_create_stub(site):
    _OpenCodeCreateStub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenCodeCreateStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", "oc-pass")
    yield {"seen": _OpenCodeCreateStub.seen}
    server.shutdown()


def test_proxy_creating_an_opencode_session_maps_it_to_the_kite_session(site, opencode_create_stub):
    """F1 (lane chat-f1f2): POST /api/opencode/api/session with a kite_session_id
    creates the OpenCode session in that Kite session's folder — and the created
    ``ses_...`` id must be recorded on the Kite row, or the Chat tab keeps
    calling OpenCode with the Kite uuid and gets 400 'Expected a string
    starting with "ses"'. Verified live against OpenCode 2.4.3: a bare
    ``ses_<uuid>`` id is NOT enough either (404 SessionNotFoundError) — only
    a session OpenCode really created loads messages."""
    headers = signed_in(site)
    created = make_session(site, headers, title="hello")
    kite_id = created["kite_session_id"]
    assert created["opencode_session_id"] is None
    made = site["client"].post("/api/opencode/api/session",
                               json={"kite_session_id": kite_id}, headers=headers)
    assert made.status_code == 200, made.text
    assert made.json()["data"]["id"] == "ses_2"
    assert json.loads(opencode_create_stub["seen"][0][2])["location"] == {
        "directory": str(site["path"] / "chat-sessions" / kite_id)}
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [s["kite_session_id"] for s in listed] == [kite_id]
    assert listed[0]["opencode_session_id"] == "ses_2"
    # An unknown Kite session still 404s instead of creating anything.
    assert site["client"].post("/api/opencode/api/session",
                               json={"kite_session_id": "nope"}, headers=headers).status_code == 404


class _OpenCodeDeleteStub(BaseHTTPRequestHandler):
    """OpenCode as far as deleting one session goes: the status per session id
    is scripted (default 200), so a test can drive ok / 500 / 404."""

    statuses: dict = {}
    seen: list = []

    def do_DELETE(self):
        self.seen.append((self.command, self.path))
        status = self.statuses.get(self.path.rsplit("/", 1)[-1], 200)
        body = json.dumps({"data": status < 300}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def opencode_delete_stub(site):
    _OpenCodeDeleteStub.statuses = {}
    _OpenCodeDeleteStub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenCodeDeleteStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", "oc-pass")
    yield {"statuses": _OpenCodeDeleteStub.statuses, "seen": _OpenCodeDeleteStub.seen}
    server.shutdown()


def test_proxy_deleting_an_opencode_session_unmaps_the_kite_row(site, opencode_delete_stub):
    """s3b-fix: DELETE /api/opencode/api/session/{id} must drop the mapping on
    the Kite row when OpenCode deleted the session (2xx) or reports it already
    gone (404) — otherwise the Chat tab keeps offering "Xóa phiên OpenCode"
    for a session that no longer exists. An OpenCode failure (5xx) keeps the
    id: the session may still be there."""
    headers = signed_in(site)
    created = make_session(site, headers, title="hello")
    kite_id = created["kite_session_id"]
    store = site["ops"]._store()

    def listed_id():
        listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
        assert [s["kite_session_id"] for s in listed] == [kite_id]  # Kite row survives
        return listed[0]["opencode_session_id"]

    # OpenCode deletes it: mapping dropped.
    store.set_chat_session_opencode_id(kite_id, "ses_ok")
    gone = site["client"].delete("/api/opencode/api/session/ses_ok", headers=headers)
    assert gone.status_code == 200, gone.text
    assert listed_id() is None

    # OpenCode fails: mapping kept, failure passed through untouched.
    store.set_chat_session_opencode_id(kite_id, "ses_bad")
    opencode_delete_stub["statuses"]["ses_bad"] = 500
    failed = site["client"].delete("/api/opencode/api/session/ses_bad", headers=headers)
    assert failed.status_code == 500, failed.text
    assert listed_id() == "ses_bad"

    # OpenCode says the session is already gone: mapping dropped, 404 passed through.
    store.set_chat_session_opencode_id(kite_id, "ses_gone")
    opencode_delete_stub["statuses"]["ses_gone"] = 404
    missing = site["client"].delete("/api/opencode/api/session/ses_gone", headers=headers)
    assert missing.status_code == 404, missing.text
    assert listed_id() is None

    # A legacy OpenCode-only session (no Kite row) deletes cleanly too.
    legacy = site["client"].delete("/api/opencode/api/session/ses_legacy", headers=headers)
    assert legacy.status_code == 200, legacy.text
    assert listed_id() is None
    assert [path for _method, path in opencode_delete_stub["seen"]] == [
        "/api/session/ses_ok", "/api/session/ses_bad",
        "/api/session/ses_gone", "/api/session/ses_legacy"]


def test_move_rules_one_way_default_to_repo(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    base = f"/api/chat/sessions/{sid}"
    assert site["client"].post(f"{base}/move", json={"to_env": "999"}, headers=headers).status_code == 404
    assert site["client"].post(f"{base}/move", json={"to_env": "default"}, headers=headers).status_code == 409
    moved = site["client"].post(f"{base}/move", json={"to_env": env["id"]}, headers=headers)
    assert moved.status_code == 200, moved.text
    assert moved.json()["environment_id"] == env["id"]
    moves = site["client"].get(f"{base}/moves", headers=headers).json()["moves"]
    assert len(moves) == 1 and moves[0]["from_env"] == "default" and moves[0]["to_env"] == env["id"]
    assert moves[0]["trigger"] == "picker"
    assert site["client"].post(f"{base}/move", json={"to_env": "default"}, headers=headers).status_code == 409
    site["client"].post(f"{base}/archive", headers=headers)
    assert site["client"].post(f"{base}/move", json={"to_env": env["id"]}, headers=headers).status_code == 409


def _enqueue_stamped_task(site, task_id, sid, *, terminal=False):
    """Một task gắn phiên ``sid`` trong scheduler DB của site; ``terminal``
    thì hủy ngay (CANCELLED) để phiên xóa được."""
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        store.enqueue(ScheduledTask(
            task_id, "coder", "model-a", "abc123", f"agent/{task_id}",
            '{"goal":"fix"}', 60, 1, NOW, chat_session_id=sid))
        if terminal:
            store.cancel(task_id, NOW)
        return store.get_task(task_id)
    finally:
        store.close()


def test_delete_session_hard_deletes_row_and_directory(site):
    """3d: DELETE phiên Kite là xóa cứng — hàng DB biến mất (GET không còn
    trả), thư mục phiên trên đĩa biến mất, xóa lại/đọc moves đều 404."""
    headers = signed_in(site)
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    directory = Path(created["directory"])
    assert directory.is_dir() and (directory / "opencode.json").is_file()
    response = site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["deleted"] is True and body["kite_session_id"] == sid
    assert body["directory_removed"] is True
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert listed == []
    assert not directory.exists()
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        assert store.get_chat_session(sid) is None
    finally:
        store.close()
    assert site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 404
    assert site["client"].delete("/api/chat/sessions/nope", headers=headers).status_code == 404
    assert site["client"].get(f"/api/chat/sessions/{sid}/moves", headers=headers).status_code == 404
    assert site["client"].get("/api/chat/sessions/nope/moves", headers=headers).status_code == 404


def test_delete_session_unlinks_tasks_but_keeps_them(site):
    """3d: task đã tạo từ phiên không vỡ khi phiên bị xóa cứng — hàng task,
    trạng thái và payload giữ nguyên, chỉ liên kết chat_session_id được gỡ."""
    headers = signed_in(site)
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    before = _enqueue_stamped_task(site, "task-del-1", sid, terminal=True)
    assert before["chat_session_id"] == sid and before["state"] == "CANCELLED"
    response = site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["tasks_unlinked"] == 1
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        task = store.get_task("task-del-1")
        assert task is not None
        assert task["chat_session_id"] is None
        assert task["state"] == "CANCELLED" and task["payload_json"] == '{"goal":"fix"}'
        assert [t["task_id"] for t in store.list_tasks()] == ["task-del-1"]
    finally:
        store.close()


def test_delete_session_with_active_task_is_409(site):
    """3d: phiên còn task chưa kết thúc (QUEUED/LEASED) thì không xóa cứng
    được — 409, hàng và thư mục còn nguyên; task kết thúc xong mới xóa được."""
    headers = signed_in(site)
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    directory = Path(created["directory"])
    _enqueue_stamped_task(site, "task-del-2", sid)
    response = site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert response.status_code == 409, response.text
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [(s["kite_session_id"], s["status"]) for s in listed] == [(sid, "active")]
    assert directory.is_dir()
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        store.cancel("task-del-2", NOW)
    finally:
        store.close()
    assert site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 200
    assert site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"] == []
    assert not directory.exists()


def test_delete_session_removes_its_repo_copy(site):
    """3d: bản sao repo của phiên (<state>/envs/<env>/sessions/<id>/) cũng bị
    xóa theo phiên, không để lại clone mồ côi."""
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers, environment_id=env["id"])
    sid = created["kite_session_id"]
    copy_dir = site["path"] / "envs" / str(env["id"]) / "sessions" / sid
    (copy_dir / "work").mkdir(parents=True)
    (copy_dir / "work" / "file.txt").write_text("x\n", encoding="utf-8")
    response = site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["copy_removed"] is True
    assert not copy_dir.exists()


def test_store_delete_chat_session_removes_related_rows(tmp_path):
    """3d (store): delete_chat_session xóa hàng phiên + moves + lead +
    snapshot ngữ cảnh + hàng session_copies trong một transaction, gỡ liên
    kết task, và báo lỗi khi phiên không tồn tại."""
    import sqlite3

    from poc.kaggle_worker.web.chat_store import ChatStore

    db_path = tmp_path / "s.sqlite3"
    store = SQLiteSchedulerStore(db_path)
    chat = ChatStore(db_path)
    try:
        store.create_chat_session("sess-del", None, "default", "hello", kind="chat")
        store.record_session_move("sess-del", "default", "repo-x", "picker", note="t")
        store.enqueue(ScheduledTask(
            "task-del-3", "coder", "model-a", "abc123", "agent/task-del-3",
            '{"goal":"fix"}', 60, 1, NOW, chat_session_id="sess-del"))
        store.cancel("task-del-3", NOW)
        raw = sqlite3.connect(db_path)
        try:
            raw.execute(
                "INSERT INTO chat_session_lead (kite_session_id, worker_id, model_id, set_at, updated_at) "
                "VALUES ('sess-del', 'w1', NULL, 1.0, 1.0)")
            raw.execute(
                "INSERT INTO chat_context_snapshots (kite_session_id, measured_at, repo_tokens, "
                "session_tokens, task_tokens, total_tokens, cap_tokens, repo_has_file, "
                "session_has_data, task_count, method) VALUES ('sess-del', 1.0, 0, 0, 0, 0, 32000, 0, 0, 0, 'm')")
            raw.execute(
                "INSERT INTO session_copies (session_id, env_id, copy_path, base_head, created_at, state) "
                "VALUES ('sess-del', 'repo-x', '/x/work', 'abc', 1, 'active')")
            raw.commit()
        finally:
            raw.close()
        deleted = store.delete_chat_session("sess-del")
        assert deleted["kite_session_id"] == "sess-del" and deleted["tasks_unlinked"] == 1
        assert store.get_chat_session("sess-del") is None
        assert store.list_session_moves("sess-del") == []
        assert store.list_chat_sessions() == []
        task = store.get_task("task-del-3")
        assert task is not None and task["chat_session_id"] is None
        raw = sqlite3.connect(db_path)
        try:
            for table, column in (("chat_session_lead", "kite_session_id"),
                                  ("chat_context_snapshots", "kite_session_id"),
                                  ("session_copies", "session_id")):
                count = raw.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE {column} = 'sess-del'").fetchone()[0]
                assert count == 0, table
        finally:
            raw.close()
        with pytest.raises(StoreError, match="does not exist"):
            store.delete_chat_session("sess-del")
    finally:
        chat.close()
        store.close()


def test_delete_session_leaves_other_sessions_untouched(site):
    """3d: xóa cứng một phiên không đụng phiên khác — phiên còn lại vẫn
    trong GET, thư mục còn, task của nó vẫn gắn đúng phiên."""
    headers = signed_in(site)
    gone = make_session(site, headers, title="gone")
    kept = make_session(site, headers, title="kept")
    kept_dir = Path(kept["directory"])
    _enqueue_stamped_task(site, "task-keep-1", kept["kite_session_id"], terminal=True)
    response = site["client"].delete(
        f"/api/chat/sessions/{gone['kite_session_id']}", headers=headers)
    assert response.status_code == 200, response.text
    listed = site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"]
    assert [(s["kite_session_id"], s["status"]) for s in listed] == [
        (kept["kite_session_id"], "active")]
    assert kept_dir.is_dir() and (kept_dir / "opencode.json").is_file()
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        task = store.get_task("task-keep-1")
        assert task is not None and task["chat_session_id"] == kept["kite_session_id"]
    finally:
        store.close()


def test_legacy_soft_deleted_row_is_hidden_and_hard_deletable(site):
    """3d: row bị xóa mềm trước 3d (status "deleted", row còn trong DB)
    không hiện trong GET sessions nữa; DELETE lên nó dọn cứng luôn (200),
    xóa lại thì 404."""
    headers = signed_in(site)
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    directory = Path(created["directory"])
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        store.set_chat_session_status(sid, "deleted")   # trạng thái DB cũ trước 3d
    finally:
        store.close()
    assert site["client"].get("/api/chat/sessions", headers=headers).json()["sessions"] == []
    assert site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 200
    assert not directory.exists()
    store = SQLiteSchedulerStore(site["path"] / "scheduler.sqlite3")
    try:
        assert store.get_chat_session(sid) is None
    finally:
        store.close()
    assert site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 404


def test_tenth_open_session_warns_many_sessions(site):
    headers = signed_in(site)
    for n in range(10):
        created = make_session(site, headers, title=f"s{n}")
        if n < 9:
            assert "warning" not in created, created
        else:
            assert created["warning"] == "many_sessions"


def test_rerun_calls_ops_rerun_task(site):
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/task-old/rerun", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json() == {"task_id": "task-new"}


def test_apply_conflict_maps_to_structured_400(site):
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/task-old/apply", headers=headers)
    assert response.status_code == 400, response.text
    body = response.json()
    assert body["code"] == "apply_conflict" and body["head"] == "deadbeef"
    assert body["failed_files"] == ["a.py"] and body["task_id"] == "task-old"


# ------------------------------------------------------------------ environments
@pytest.fixture
def stub_github_env(monkeypatch):
    """A stand-in for worker (b)'s github_env: records calls, clones for real with plain git."""
    import types

    calls: dict = {}
    module = types.ModuleType("poc.kaggle_worker.github_env")

    class GitHubEnvError(RuntimeError):
        pass

    def clone_with_pat(url, dest, pat_path, sealer=None):
        calls["clone"] = {"url": url, "dest": str(dest), "pat_path": str(pat_path),
                          "sealer": sealer is not None}
        if "fail" in url:
            raise GitHubEnvError("clone boom")
        done = subprocess.run(["git", "clone", "--quiet", url, str(dest)],
                              capture_output=True, text=True)
        if done.returncode != 0:
            raise GitHubEnvError("Không tìm thấy repo — kiểm tra lại URL và quyền truy cập.")
        return Path(dest)

    def pull_with_pat(repo_path, pat_path, sealer=None):
        calls["pull"] = {"repo_path": str(repo_path), "pat_path": str(pat_path),
                         "sealer": sealer is not None}
        return "newhead123"

    def git_failure_message(output, action):
        # Mirror of github_env.git_failure_message (output: str, action: str):
        # classify raw git output into an honest VN message by error kind;
        # never echo the output itself (paths/URLs, and never a PAT).
        text = (output or "").lower()
        if any(s in text for s in ("repository not found", "not found", "does not exist",
                                    "couldn't find remote ref", "no such",
                                    "could not read from remote",
                                    "does not appear to be a git repository")):
            return "Không tìm thấy repo — kiểm tra lại URL và quyền truy cập."
        if any(s in text for s in ("authentication failed", "permission denied", "403", "401",
                                    "invalid username or password", "could not read username")):
            return "Không truy cập được repo — kiểm tra lại PAT và quyền của PAT."
        if any(s in text for s in ("could not resolve host", "connection", "timed out",
                                    "network is unreachable", "failed to connect")):
            return "Không kết nối được tới máy chủ Git — kiểm tra mạng rồi thử lại."
        if any(s in text for s in ("not possible to fast-forward", "divergent",
                                    "non-fast-forward", "would be overwritten")):
            return "Repo trên máy đã lệch khỏi bản trên GitHub nên không đồng bộ tự động được."
        if action == "clone":
            return "Không clone được repo — kiểm tra lại URL rồi thử lại."
        if action == "pull":
            return "Không đồng bộ được repo — thử lại sau."
        if action == "fetch":
            return "Không kiểm tra được bản mới — kiểm tra mạng rồi thử lại."
        return "Không chạy được thao tác Git — thử lại sau."

    module.GitHubEnvError = GitHubEnvError
    module.clone_with_pat = clone_with_pat
    module.pull_with_pat = pull_with_pat
    module.git_failure_message = git_failure_message
    monkeypatch.setitem(sys.modules, "poc.kaggle_worker.github_env", module)
    return calls


def test_add_environment_local_path(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    assert env["cloned"] is False and env["path"] == str(site["path"] / "sample")
    listed = site["client"].get("/api/environments", headers=headers).json()["environments"]
    assert [e["id"] for e in listed] == ["default", env["id"]]
    assert listed[1]["kind"] == "github" and listed[1]["url"] == "https://github.com/x/y"


def test_add_environment_clone_file_url_and_branch(site):
    headers = signed_in(site)
    heads = make_repo(site["path"] / "sample", branch="feature-x")
    url = f"file://{site['path'] / 'sample'}"
    env = make_env(site, headers, name="cloned", url=url, branch="feature-x")
    assert env["cloned"] is True
    dest = Path(env["path"])
    assert dest == site["path"] / "envs" / dest.parent.name / "repo"
    assert (dest / ".git").is_dir() and (dest / "feat.txt").is_file()
    assert git("rev-parse", "HEAD", path=dest).stdout.strip() == heads["feature-x"]
    assert git("rev-parse", "--abbrev-ref", "HEAD", path=dest).stdout.strip() == "feature-x"
    assert site["client"].post("/api/environments", json={"name": "bad", "url": "ssh://x/y"},
                               headers=headers).status_code == 400
    # A local repository only from the folders a path may be added from; no option-like branch.
    outside = site["client"].post("/api/environments", json={"name": "bad", "url": "file:///outside/repo"},
                                  headers=headers)
    assert outside.status_code == 400 and "ngoài" in outside.text
    assert site["client"].post("/api/environments", json={"name": "bad", "url": url, "branch": "--orphan"},
                               headers=headers).status_code == 400
    assert site["client"].post("/api/environments", json={"name": "bad"},
                               headers=headers).status_code == 400
    assert site["client"].post("/api/environments", json={"name": "bad", "pat": "x"},
                               headers=headers).status_code == 400
    assert site["client"].post("/api/environments", json={"name": "bad", "branch": "main"},
                               headers=headers).status_code == 400


def test_add_environment_clone_with_pat_seals_it(site, stub_github_env):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    url = f"file://{site['path'] / 'sample'}"
    response = site["client"].post("/api/environments",
                                   json={"name": "priv", "url": url, "pat": "ghp_testpat123"},
                                   headers=headers)
    assert response.status_code == 200, response.text
    assert "ghp_testpat123" not in response.text
    env = response.json()
    assert stub_github_env["clone"]["url"] == url and stub_github_env["clone"]["sealer"] is True
    sealed = (site["path"] / "secrets" / f"github_pat_{env['id']}").read_text(encoding="utf-8")
    assert sealed.startswith("kite-sealed:v1:") and "ghp_testpat123" not in sealed
    assert site["client"].post(f"/api/environments/{env['id']}/pat",
                               json={"pat": "ghp_other"}, headers=headers).status_code == 200
    assert site["client"].delete(f"/api/environments/{env['id']}/pat", headers=headers).status_code == 200
    assert site["client"].delete(f"/api/environments/{env['id']}/pat", headers=headers).status_code == 404


def test_add_environment_clone_failure_leaves_nothing(site, stub_github_env):
    headers = signed_in(site)
    response = site["client"].post("/api/environments",
                                   json={"name": "boom", "url": "https://fail.example/x/y"},
                                   headers=headers)
    assert response.status_code == 400, response.text
    assert "boom" not in [e["name"] for e in
                          site["client"].get("/api/environments", headers=headers).json()["environments"]]
    assert list((site["path"] / "envs").glob("clone-*")) == []
    assert list((site["path"] / "secrets").glob("github_pat_*")) == []


def test_environments_card_and_detail(site):
    headers = signed_in(site)
    heads = make_repo(site["path"] / "sample")
    fetch_head = site["path"] / "sample" / ".git" / "FETCH_HEAD"
    fetch_head.write_text(heads["main"] + "\n", encoding="utf-8")
    os.utime(fetch_head, (1_700_000_000.0, 1_700_000_000.0))
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    make_session(site, headers, environment_id=env["id"], title="in env")
    with site["ops"]._store() as store:
        store.enqueue(ScheduledTask(task_id="t-env", role="coder", model_id=None, repo_head="h",
                                    branch="b", payload_json='{"goal":"g"}', estimated_gpu_seconds=60,
                                    priority=1, created_at=100.0, environment_id=env["id"]))
    # Spend tagged to t-env: 0.5 this month (NOW is 2026-11-23 UTC), 2.0 last
    # month. The card's cost_usd is the all-time lower bound (2.5) while
    # spend_month_usd is the current-UTC-month slice (0.5) the card displays.
    journal_dir = site["path"] / "journal"
    journal_dir.mkdir(parents=True, exist_ok=True)
    with (journal_dir / "spend.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"ts": NOW, "tag": "t-env", "usd": 0.5, "worker": "w"}) + "\n")
        stream.write(json.dumps({"ts": NOW - 40 * 86400, "tag": "t-env", "usd": 2.0,
                                 "worker": "w"}) + "\n")
    cards = site["client"].get("/api/environments", headers=headers).json()["environments"]
    card = next(e for e in cards if e["id"] == env["id"])
    assert card["branch"] == "main" and card["head"] == heads["main"] and card["clean"] is True
    assert card["last_sync"] == 1_700_000_000.0
    assert card["session_count"] == 1 and card["task_count"] == 1 and card["lesson_count"] == 1
    # cost_usd is the all-time lower bound (0.5 this month + 2.0 last month);
    # spend_month_usd is only the current-UTC-month slice the card displays.
    assert card["cost_usd"] == 2.5 and card["spend_month_usd"] == 0.5
    assert card["recent_commits"] and "init" in card["recent_commits"][0]
    default = next(e for e in cards if e["id"] == "default")
    assert default["branch"] is None and default["session_count"] == 0
    detail = site["client"].get(f"/api/environments/{env['id']}", headers=headers).json()
    assert detail["id"] == env["id"] and detail["recent_commits"] == card["recent_commits"]
    assert site["client"].get("/api/environments/999", headers=headers).status_code == 404


def test_sync_uses_sealed_pat(site, stub_github_env):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    # Gap 2 (router Môi trường mới): chưa có file PAT thì sync dùng git pull
    # thường — trên repo stub không có upstream nên rớt 400. Đặt PAT trước
    # để đi nhánh pull_with_pat như test này muốn kiểm (như test_environments_page).
    assert site["client"].post(f"/api/environments/{env['id']}/pat",
                               json={"pat": "ghp_testpat123"}, headers=headers).status_code == 200
    response = site["client"].post(f"/api/environments/{env['id']}/sync", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "newhead123"
    assert stub_github_env["pull"]["sealer"] is True
    assert stub_github_env["pull"]["pat_path"].endswith(f"github_pat_{env['id']}")
    local = make_env(site, headers, name="local", path=site["path"] / "sample")
    assert site["client"].post(f"/api/environments/{local['id']}/sync", headers=headers).status_code == 200
    assert site["client"].post("/api/environments/default/sync", headers=headers).status_code == 409


def test_env_delete_blocked_by_active_session(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers, environment_id=env["id"])
    assert site["client"].delete(f"/api/environments/{env['id']}", headers=headers).status_code == 409
    site["client"].post(f"/api/chat/sessions/{created['kite_session_id']}/archive", headers=headers)
    assert site["client"].delete(f"/api/environments/{env['id']}", headers=headers).status_code == 200
    assert site["client"].delete("/api/environments/default", headers=headers).status_code == 409


# ------------------------------------------------------------------ task detail
def test_task_detail_carries_origin_fields(site):
    headers = signed_in(site)
    with site["ops"]._store() as store:
        store.enqueue(ScheduledTask(task_id="t-detail", role="coder", model_id=None, repo_head="h",
                                    branch="b", payload_json='{"goal":"g"}', estimated_gpu_seconds=60,
                                    priority=1, created_at=100.0, chat_session_id="sess1",
                                    environment_id="env1", main_repo="/main"))
    detail = site["client"].get("/api/tasks/t-detail", headers=headers).json()
    assert detail["chat_session_id"] == "sess1" and detail["environment_id"] == "env1"
    assert detail["main_repo"] == "/main" and detail["last_apply_error"] is None
    missing = site["client"].get("/api/tasks/nope", headers=headers).json()
    assert missing["chat_session_id"] is None and missing["last_apply_error"] is None


# ------------------------------------------------------------------ apply-error column + repo -> env lookup
def test_last_apply_error_column_round_trips(tmp_path):
    import sqlite3

    path = tmp_path / "s.sqlite3"
    store = SQLiteSchedulerStore(path)
    try:
        cols = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(tasks)").fetchall()}
        assert "last_apply_error" in cols
        store.enqueue(ScheduledTask(task_id="t1", role="coder", model_id=None, repo_head="h",
                                    branch="b", payload_json='{"goal":"g"}', estimated_gpu_seconds=60,
                                    priority=1, created_at=100.0))
        db = sqlite3.connect(path)
        db.execute("UPDATE tasks SET last_apply_error=? WHERE task_id=?",
                   ('{"code": "apply_conflict", "head": "abc", "failed_files": ["a.py"]}', "t1"))
        db.commit()
        db.close()
        assert json.loads(store.get_task("t1")["last_apply_error"])["code"] == "apply_conflict"
    finally:
        store.close()


def test_environment_for_repo(tmp_path):
    repo1 = tmp_path / "repo1"
    repo2 = tmp_path / "repo2"
    make_repo(repo1)
    make_repo(repo2)
    git("remote", "add", "origin", "git@github.com:owner/sample.git", path=repo2)
    web_store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    web_store.migrate()
    id1 = web_store.add_repo("r1", str(repo1), "")
    id2 = web_store.add_repo("gh", str(repo2), "https://github.com/owner/sample")
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    try:
        assert store.environment_for_repo(str(repo1)) == str(id1)                    # path match
        assert store.environment_for_repo(str(repo2)) == str(id2)                    # origin, ssh -> https
        assert store.environment_for_repo("https://github.com/owner/sample") == str(id2)
        assert store.environment_for_repo("https://github.com/owner/sample.git") == str(id2)
        assert store.environment_for_repo(str(tmp_path / "nope")) is None
        assert store.environment_for_repo("") is None
    finally:
        store.close()
    bare = SQLiteSchedulerStore(tmp_path / "elsewhere" / "s.sqlite3")
    try:
        assert bare.environment_for_repo(str(repo1)) is None     # no web.sqlite3 sibling
    finally:
        bare.close()


def test_first_task_of_locked_session_refuses_wrong_repo(tmp_path):
    from tests.poc.kaggle_worker.test_goi2_copies import (
        FakeClient,
        make_ops,
        make_repo as make_repo_b,
        seed_contract_schema,
        seed_session,
    )

    repo1, _head1 = make_repo_b(tmp_path, "repo1")
    repo2, _head2 = make_repo_b(tmp_path, "repo2")
    state = tmp_path / "state"
    db_path = state / "scheduler.sqlite3"
    seed_contract_schema(db_path)
    web_store = Store(connect(sqlite_url(state / "web.sqlite3")), clock=lambda: NOW)
    web_store.migrate()
    id1 = web_store.add_repo("r1", str(repo1), "")
    web_store.add_repo("r2", str(repo2), "")
    seed_session(db_path, "sess1", environment_id=str(id1))
    ops = make_ops(tmp_path, FakeClient(), session_id="sess1", roots=[tmp_path])
    with pytest.raises(KiteToolError, match="không đổi repo"):
        ops._resolve_task_repo(str(repo2), task_id="t1", session_id="sess1")
    copy, _head, main_repo, env_id = ops._resolve_task_repo(str(repo1), task_id="t2",
                                                            session_id="sess1")
    assert env_id == str(id1) and main_repo == repo1
    assert copy != repo1 and (copy / "calc.py").is_file()


def test_cli_mcp_serve_session_id_reaches_kiteops():
    import inspect

    from poc.kaggle_worker.cli import _parser
    from poc.kaggle_worker.mcp_server import KiteOps

    args = _parser().parse_args(["--config", "/tmp/x.yaml", "mcp", "serve", "--session-id", "abc"])
    assert args.session_id == "abc"
    assert "session_id" in inspect.signature(KiteOps.__init__).parameters


# ------------------------------------------------------------------ web teardown (review (c) 5b)

def _dummy_mcp_process(config_path: Path, session_id: str):
    """A real process whose argv matches `stale_chat_processes` for this config+session:
    `kite --config <resolved> mcp serve --session-id <id>` (here `python -c` sleeps
    instead of serving, but the argv shape is what the teardown matches on)."""
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)",
         "--config", str(config_path.resolve()), "mcp", "serve", "--session-id", session_id],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _wait_dead(proc, timeout: float = 5.0) -> bool:
    try:
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False


def test_delete_session_stops_its_mcp_process(site):
    headers = signed_in(site)
    created = make_session(site, headers)
    sid = created["kite_session_id"]
    proc = _dummy_mcp_process(site["config"], sid)
    try:
        assert site["client"].delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 200
        assert _wait_dead(proc), "process MCP của session đã xóa vẫn còn sống"
        assert proc.returncode == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def test_archive_session_stops_only_its_own_mcp_process(site):
    headers = signed_in(site)
    sid = make_session(site, headers)["kite_session_id"]
    other = make_session(site, headers)["kite_session_id"]
    mine = _dummy_mcp_process(site["config"], sid)
    theirs = _dummy_mcp_process(site["config"], other)
    try:
        response = site["client"].post(f"/api/chat/sessions/{sid}/archive", headers=headers)
        assert response.status_code == 200, response.text
        assert _wait_dead(mine), "process MCP của session đã lưu trữ vẫn còn sống"
        assert mine.returncode == -signal.SIGTERM
        assert theirs.poll() is None, "process của session khác bị giết oan"
    finally:
        for proc in (mine, theirs):
            if proc.poll() is None:
                proc.kill()
            proc.wait()


def test_scheduler_engine_registers_mcp_sweep(site, monkeypatch):
    from poc.kaggle_worker.web.scheduler_wiring import _mcp_sweep_job, build_engine

    engine = build_engine(site["ctx"])
    assert engine._jobs["mcp_sweep"].interval_seconds == 300

    calls: list[tuple] = []
    monkeypatch.setattr("poc.kaggle_worker.web.scheduler_wiring.sweep_stale_mcp_processes",
                        lambda *args: calls.append(args))
    _mcp_sweep_job(site["ctx"])()
    assert calls == [(site["ctx"].state_dir, site["ctx"].config_path)]


def test_web_startup_sweeps_orphaned_mcp_processes(site, monkeypatch):
    from poc.kaggle_worker.web import app as appmod

    calls: list[tuple] = []
    monkeypatch.setattr(appmod, "sweep_stale_mcp_processes", lambda *args: calls.append(args))
    with TestClient(create_app(site["ctx"], start_scheduler=True), base_url="https://testserver"):
        pass
    assert calls == [(site["ctx"].state_dir, site["ctx"].config_path)]
