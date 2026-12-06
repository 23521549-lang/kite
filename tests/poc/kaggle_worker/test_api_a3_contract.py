"""API lane A3 (Pha 4, vòng 3): hợp đồng endpoint Môi trường + Chat sessions +
Kiến thức + Connect + Cài đặt + Tổng quan.

Khóa ở tầng app thật (TestClient trên ``create_app``): schema + kiểu, 401 chưa
đăng nhập, CSRF 403 cho route ghi, body sai/thiếu/sai kiểu → 400/409 (422 với
lệch schema pydantic; JSON hỏng cú pháp → 400 ``json_invalid`` theo hợp đồng
A10), trùng tên môi
trường → 409, không rò PAT/api_key/token/mật khẩu/URL ntfy trong response và
audit, upload file lạ (exe, 0 byte, tên ../, zip-slip) bị từ chối an toàn,
cổng Bật của Connect từ chối đúng luật quét (chưa quét/fail/wait → 400; pass —
kể cả pass kèm finding medium/low — mới bật được, theo ``decide_verdict``),
settings re-auth sai → 403 và không tiêu mã khi mật khẩu mới yếu.

Ngưỡng đã đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò; mã đúng hợp đồng.
"""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import memory  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import knowledge as know  # noqa: E402
from poc.kaggle_worker.web import knowledge_store as ks  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import FakeGateway, NOW, PASSWORD, SECRET, signed_in  # noqa: E402

PAT = "ghp_a3patsecret0123456789abcdef"
MCP_TOKEN = "a3-mcp-token-secret-0123456789"
PLATFORM_KEY = "a3-platform-key-secret-0123456789"
RELAY_KEY = "sk-a3-relay-secret-0123456789abcdef"
NTFY_TOPIC = "a3-secret-topic-98765"
NTFY_URL = f"https://ntfy.sh/{NTFY_TOPIC}"
NEW_PASSWORD = "mat-khau-moi-a3-456"


# ------------------------------------------------------------------ fixtures
def git(*args, path: Path | None = None, check: bool = True):
    return subprocess.run(["git", *(["-C", str(path)] if path else []), *args],
                          capture_output=True, text=True, check=check)


def make_repo(path: Path, *, branch: str | None = None) -> dict[str, str]:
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


class A3Ops:
    """KiteOps như các route A3 dùng: scheduler store thật + repo_status git thật."""

    def __init__(self, tmp_path: Path):
        self.calls: list[tuple] = []
        self.allowed_roots = [tmp_path]
        self._db_path = tmp_path / "scheduler.sqlite3"
        self.db_path = self._db_path
        self.tasks: list = [
            {"task_id": "chat-1", "state": "LEASED", "task_type": "coding",
             "goal": "sửa lỗi", "created": "x"},
            {"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding",
             "goal": "cũ", "created": "x"},
        ]
        self.list_tasks_error: Exception | None = None
        self.memory_error: Exception | None = None

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append(("logged", tool))
        return await method(*args, **kwargs)

    async def list_tasks(self, limit=10):
        if self.list_tasks_error is not None:
            raise self.list_tasks_error
        return list(self.tasks)[:limit]

    async def repo_status(self, repo):
        if "outside" in str(repo):
            raise KiteToolError(f"{repo} nằm ngoài các thư mục được phép")
        path = Path(repo)
        if not (path / ".git").is_dir():
            raise KiteToolError(f"{repo} không phải repo Git có ít nhất một commit")
        status = git("status", "--short", path=path, check=False).stdout.strip()
        return {"repo": str(path),
                "branch": git("rev-parse", "--abbrev-ref", "HEAD", path=path).stdout.strip(),
                "head": git("rev-parse", "HEAD", path=path).stdout.strip(),
                "changes": status or "(không có thay đổi)", "diff_stat": "",
                "recent_commits": git("log", "-8", "--oneline", path=path).stdout.strip(),
                "kite_yml": None}

    async def memory_show(self, repo=""):
        if self.memory_error is not None:
            raise self.memory_error
        return {"chat": ["1. trả lời bằng tiếng Việt"], "repo": repo,
                "lessons": ["1. test lesson"] if repo else []}


@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    (secrets / "api_key_a3-relay").write_text(RELAY_KEY + "\n")
    raw["providers"].append({
        "id": "a3-relay", "adapter": "relay", "enabled": True, "model": "gpt-a3",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {"api_key": f"file:{secrets / 'api_key_a3-relay'}"},
        "relay": {"kind": "openai", "base_url": "https://api.example.test/v1",
                  "price": {"input": 1.0, "output": 2.0},
                  "caps": {"daily_usd": 5, "monthly_usd": 50}},
    })
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = A3Ops(tmp_path), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}


def _fresh_client(site):
    return TestClient(site["client"].app, base_url="https://testserver",
                      raise_server_exceptions=False)


def _code(site, secret: str = SECRET) -> str:
    """Mã TOTP tươi: tiến đồng hồ qua một cửa sổ 30s để mã chưa bị tiêu."""
    site["clock"]["now"] += 31
    return sec.totp_now(secret, site["clock"]["now"])


def _audit_text(site) -> str:
    return json.dumps(site["store"].audit_rows())


def _make_local_env(site, headers, name="demo", repo_name="repo-demo") -> dict:
    repo = site["path"] / repo_name
    make_repo(repo)
    response = site["client"].post("/api/environments", headers=headers,
                                   json={"name": name, "path": str(repo)})
    assert response.status_code == 200, response.text
    return {**response.json(), "repo": repo}


def _make_github_env(site, headers, name="gh-demo", repo_name="repo-gh") -> dict:
    repo = site["path"] / repo_name
    make_repo(repo, branch="feat")
    response = site["client"].post("/api/environments", headers=headers,
                                   json={"name": name, "url": f"file://{repo}"})
    assert response.status_code == 200, response.text
    return {**response.json(), "repo": repo}


def _upload_doc(site, headers, filename="tai-lieu.md", data=None, **form):
    if data is None:
        data = "# Tiêu đề A3\n\nNội dung tài liệu kiểm thử hợp đồng.\n".encode()
    return site["client"].post(
        "/api/knowledge", headers=headers,
        files={"file": (filename, io.BytesIO(data), "application/octet-stream")}, data=form)


def _tree_upload(site, headers, filename="tai-lieu.md", data=None):
    if data is None:
        data = "# Chủ đề A3\n\nĐoạn mở đầu đủ dài cho tài liệu.\n\n## Mục một\n\nNội dung mục một.\n".encode()
    return site["client"].post(
        "/api/knowledge-tree/upload", headers=headers,
        files=[("files", (filename, io.BytesIO(data), "application/octet-stream"))])


def _add_mcp(site, headers, **overrides) -> dict:
    body = {"name": "MCP A3", "kind": "remote",
            "config": {"url": "https://mcp.example.test/mcp"}}
    body.update(overrides)
    response = site["client"].post("/api/connect/mcp", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _add_skill(site, headers, name="Skill A3") -> dict:
    skill_dir = site["path"] / "skill-src"
    skill_dir.mkdir(exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# Skill A3\n\nLàm việc kiểm thử.\n", encoding="utf-8")
    response = site["client"].post("/api/connect/skills", headers=headers,
                                   json={"name": name, "path": str(skill_dir)})
    assert response.status_code == 200, response.text
    return response.json()


def _stamp_scan(site, collection: str, tool_id: str, verdict: str, findings=None) -> None:
    """Ghi một lần quét đạt/không đạt thẳng vào registry (như engine.scan_tool ghi)."""
    from poc.kaggle_worker import connect as engine

    def stamp(registry):
        tool = engine.find_tool(registry, collection, tool_id)
        assert tool is not None
        tool["last_scan"] = {"verdict": verdict, "findings": findings or [],
                             "scanner": "a3-stub", "scanner_version": "1.0",
                             "scanned_at": engine.utcnow_iso()}
        tool["scan_fingerprint"] = engine.config_fingerprint(tool)

    engine.update_registry(site["path"], stamp)


def _no_scanner_binaries(monkeypatch) -> None:
    """Ép môi trường không-scanner một cách tường minh: đường tìm binary của
    scanner (``shutil.which`` trong engine) trả vắng mặt cho skillshield/argus/
    npx, nên lần quét thật phải fail-closed trên mọi máy — kể cả máy đã cài
    scanner thật (venv kite có skillshield 1.3.0). Binary khác giữ nguyên."""
    from poc.kaggle_worker import connect as engine

    real_which = engine.shutil.which

    def fake_which(name, *args, **kwargs):
        if name in ("skillshield", "argus", "npx"):
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(engine.shutil, "which", fake_which)


def _fake_pair_scanner(monkeypatch, *, flagged: bool) -> None:
    """Thay cặp scanner mặc định bằng cặp adapter thật chạy trên runner giả
    lập: scanner-có-mặt xác định, không phụ thuộc binary/npx của máy test.
    ``flagged`` cho skillshield gắn cờ critical; ngược lại cả hai sạch."""
    from poc.kaggle_worker import connect as engine

    def shield_runner(command, timeout):
        assert command[0] == "skillshield"
        if flagged:
            payload = {"results": [{"skill": "SKILL.md", "risk_level": "CRITICAL",
                                    "findings": [{"id": "SG-A3", "name": "A3 flag",
                                                  "severity": "critical",
                                                  "description": "mẫu độc giả lập"}]}],
                       "unscanned": []}
            return 1, json.dumps(payload), ""
        payload = {"results": [{"skill": "SKILL.md", "risk_level": "SAFE",
                                "findings": []}], "unscanned": []}
        return 0, json.dumps(payload), ""

    def argus_runner(command, timeout):
        payload = {"findings": [], "tool": {"version": engine.ARGUS_VERSION}}
        return 0, json.dumps(payload), ""

    pair = engine.SkillPairScanner(
        shield=engine.SkillShieldScanner(runner=shield_runner),
        argus=engine.ArgusScanner(runner=argus_runner))
    monkeypatch.setitem(engine.SKILL_SCANNERS, engine.DEFAULT_SKILL_SCANNER, pair)


# ================================================================== AUTH SWEEP
READ_ROUTES = [
    "/api/environments", "/api/environments/default", "/api/environments/default/context",
    "/api/chat/sessions", "/api/chat/sessions/abc123/moves",
    "/api/knowledge", "/api/knowledge/doc-a3", "/api/knowledge/doc-a3/markdown",
    "/api/knowledge-tree", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md",
    "/api/knowledge-tree/lessons/pending", "/api/knowledge-tree/lessons",
    "/api/knowledge-tree/lessons/duplicates", "/api/knowledge-tree/embeddable",
    "/api/knowledge-tree/search?q=x", "/api/knowledge-tree/chunks",
    "/api/connect/inventory", "/api/connect/platforms", "/api/connect/mcp/tool-a3",
    "/api/connect/skills/tool-a3", "/api/connect/mcp/tool-a3/scan",
    "/api/connect/skills/tool-a3/scan", "/api/connect/platforms/custom",
    "/api/connect/platforms/platform-a3",
    "/api/settings", "/api/settings/security", "/api/settings/notifications",
    "/api/settings/backup", "/api/settings/limits",
    "/api/overview", "/api/overview/cards", "/api/overview/gpu-quota",
    "/api/overview/spend-by-brand", "/api/overview/activity",
    "/api/overview/recent-tasks", "/api/overview/recent-events",
    "/api/overview/office", "/api/overview/summary",
]

WRITE_ROUTES = [
    ("post", "/api/environments"), ("post", "/api/environments/default/sync"),
    ("delete", "/api/environments/default"), ("post", "/api/environments/default/pat"),
    ("delete", "/api/environments/default/pat"), ("patch", "/api/environments/default"),
    ("post", "/api/environments/default/codemap/rebuild"),
    ("post", "/api/chat/sessions"), ("post", "/api/chat/sessions/abc123/move"),
    ("post", "/api/chat/sessions/abc123/archive"), ("delete", "/api/chat/sessions/abc123"),
    ("post", "/api/knowledge"), ("delete", "/api/knowledge/doc-a3"),
    ("post", "/api/knowledge/doc-a3/reconvert"),
    ("put", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md"),
    ("post", "/api/knowledge-tree/upload"), ("put", "/api/knowledge-tree/lessons/entry-a3"),
    ("post", "/api/knowledge-tree/lessons/entry-a3/approve"),
    ("post", "/api/knowledge-tree/lessons/entry-a3/reject"),
    ("post", "/api/knowledge-tree/lessons/merge"), ("post", "/api/knowledge-tree/lessons/expire"),
    ("post", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md/mark-embedded"),
    ("post", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md/mark-embedding-failed"),
    ("post", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md/approve"),
    ("post", "/api/knowledge-tree/files/Ki%E1%BA%BFn%20th%E1%BB%A9c/x/y.md/reject"),
    ("post", "/api/connect/mcp"), ("post", "/api/connect/skills"),
    ("post", "/api/connect/mcp/tool-a3/scan"), ("post", "/api/connect/mcp/tool-a3/test"),
    ("post", "/api/connect/mcp/tool-a3/enable"), ("post", "/api/connect/mcp/tool-a3/disable"),
    ("delete", "/api/connect/mcp/tool-a3"),
    ("post", "/api/connect/skills/tool-a3/scan"), ("post", "/api/connect/skills/tool-a3/test"),
    ("post", "/api/connect/skills/tool-a3/enable"), ("post", "/api/connect/skills/tool-a3/disable"),
    ("delete", "/api/connect/skills/tool-a3"),
    ("put", "/api/connect/mcp/tool-a3"), ("put", "/api/connect/skills/tool-a3"),
    ("post", "/api/connect/skills/upload"), ("post", "/api/connect/platforms"),
    ("put", "/api/connect/platforms/platform-a3"), ("delete", "/api/connect/platforms/platform-a3"),
    ("post", "/api/connect/platforms/platform-a3/enable"),
    ("post", "/api/connect/platforms/platform-a3/disable"),
    ("post", "/api/connect/platforms/platform-a3/test"),
    ("post", "/api/settings/ntfy/test"), ("post", "/api/settings/recovery-codes"),
    ("put", "/api/settings/notifications"), ("put", "/api/settings/limits"),
    ("post", "/api/auth/password"), ("post", "/api/auth/totp/begin"),
    ("post", "/api/auth/totp/confirm"), ("post", "/api/auth/totp/cancel"),
]


def test_a3_all_scope_routes_need_session_then_csrf(site):
    """Mọi route trong phạm vi A3: chưa đăng nhập → 401; có phiên mà route ghi
    thiếu CSRF → 403; CSRF sai → 403; Origin lạ → 403; route đọc không cần CSRF."""
    anon = _fresh_client(site)
    for path in READ_ROUTES:
        response = anon.get(path)
        assert response.status_code == 401, (path, response.text)
        assert response.json() == {"error": "cần đăng nhập"}, path
    for method, path in WRITE_ROUTES:
        response = anon.request(method.upper(), path, json={})
        assert response.status_code == 401, (method, path, response.text)

    headers = signed_in(site)
    client = site["client"]
    # Body hợp lệ theo schema cho từng route pydantic: FastAPI kiểm schema
    # trước khi handler gọi auth(), nên body {} sẽ 422 trước cả CSRF — quét
    # CSRF phải gửi body qua được schema để chạm tới cổng CSRF.
    valid_bodies = {
        ("post", "/api/environments"): {"json": {"name": "a3-csrf", "path": "/tmp"}},
        ("post", "/api/environments/default/pat"): {"json": {"pat": "x"}},
        ("post", "/api/chat/sessions/abc123/move"): {"json": {"to_env": "default"}},
        ("post", "/api/knowledge"): {"files": {"file": ("x.md", io.BytesIO(b"# x\n"),
                                                        "text/markdown")}},
        ("post", "/api/knowledge-tree/upload"): {
            "files": [("files", ("x.md", io.BytesIO(b"# x\n"), "text/markdown"))]},
        ("post", "/api/connect/mcp"): {"json": {"name": "x", "kind": "remote",
                                                "config": {"url": "https://x.example"}}},
        ("post", "/api/connect/skills"): {"json": {"name": "x", "path": "/tmp"}},
        ("post", "/api/connect/skills/upload"): {
            "files": {"file": ("x.md", io.BytesIO(b"# x\n"), "text/markdown")}},
        ("post", "/api/connect/platforms"): {
            "json": {"name": "x", "api_url": "https://x.example"}},
        ("post", "/api/auth/password"): {
            "json": {"current": "x", "new": "y", "code": "123456"}},
        ("post", "/api/auth/totp/begin"): {"json": {"password": "x", "code": "123456"}},
        ("post", "/api/auth/totp/confirm"): {"json": {"code": "123456"}},
    }
    for method, path in WRITE_ROUTES:
        kwargs = valid_bodies.get((method, path), {"json": {}})
        response = client.request(method.upper(), path, **kwargs)
        assert response.status_code == 403, (method, path, response.text)
    # CSRF sai + Origin lạ: body phải qua schema trước (FastAPI kiểm schema
    # trước handler), nên dùng body hợp lệ để chạm tới cổng CSRF/Origin.
    env_body = {"name": "a3-csrf", "path": "/tmp"}
    assert client.post("/api/environments", headers={"X-CSRF-Token": "sai"},
                       json=env_body).status_code == 403
    evil = client.post("/api/environments",
                       headers={**headers, "Origin": "https://evil.example"}, json=env_body)
    assert evil.status_code == 403 and "trang khác" in evil.json()["error"]
    # Route đọc chỉ cần phiên.
    assert client.get("/api/environments").status_code == 200
    assert headers  # fixture thật sự đã đăng nhập


def test_a3_unknown_api_and_wrong_methods(site):
    headers = signed_in(site)
    client = site["client"]
    missing = client.get("/api/khong-co-route-nay")
    assert missing.status_code == 404 and missing.json() == {"error": "không có API này"}
    anon = _fresh_client(site)
    assert anon.get("/api/khong-co-route-nay").status_code == 401
    # Sai phương thức trên route có thật → 405 (không rơi vào catch-all SPA).
    for method, path in (("put", "/api/environments"), ("post", "/api/overview/cards"),
                         ("delete", "/api/knowledge-tree"), ("patch", "/api/settings/limits"),
                         ("put", "/api/chat/sessions")):
        response = client.request(method.upper(), path, headers=headers, json={})
        assert response.status_code == 405, (method, path, response.text)


# ================================================================== ENVIRONMENTS
def test_env_list_and_detail_schema(site):
    headers = signed_in(site)
    client = site["client"]
    listed = client.get("/api/environments")
    assert listed.status_code == 200, listed.text
    envs = listed.json()["environments"]
    assert [e["id"] for e in envs] == ["default"]
    card = envs[0]
    assert card["name"] == "Default" and card["kind"] == "default"
    assert card["has_pat"] is False and card["managed_clone"] is False
    assert card["recent_commits"] == []
    for field in ("branch", "head", "clean", "last_sync", "session_count", "task_count",
                  "cost_usd", "spend_month_usd", "lesson_count", "node_count",
                  "codemap_built_at", "description"):
        assert field in card, field
    assert card["session_count"] == 0 and card["task_count"] == 0

    made = _make_local_env(site, headers)
    detail = client.get(f"/api/environments/{made['id']}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["name"] == "demo" and body["kind"] == "local"
    assert body["branch"] == "main" and isinstance(body["head"], str) and body["head"]
    assert body["clean"] is True and body["recent_commits"]
    assert body["lesson_count"] == 1 and body["has_pat"] is False
    assert PAT not in detail.text and "secrets/" not in detail.text

    assert client.get("/api/environments/khong-co").status_code == 404
    assert client.get("/api/environments/%2E%2E%2Fsecret").status_code in (400, 404)


@pytest.mark.parametrize("body", [
    {},
    {"name": ""},
    {"name": "   "},
    {"name": "ten co dau cach", "path": "/tmp/x"},
    {"name": "tên-việt", "path": "/tmp/x"},
    {"name": "-bat-dau-bang-gach", "path": "/tmp/x"},
    {"name": "a" * 101, "path": "/tmp/x"},
    {"name": "ok-name"},
    {"name": "ok-name", "path": ""},
    {"name": "ok-name", "path": "/khong/co/repo/nay"},
    {"name": "ok-name", "path": "/tmp/outside-repo"},
    {"name": "ok-name", "branch": "main", "path": "/tmp/x"},
    {"name": "ok-name", "pat": PAT, "path": "/tmp/x"},
    {"name": "ok-name", "url": "https://github.com/x/y", "branch": "--upload-pack=touch"},
    {"name": "ok-name", "url": "https://github.com/x/y", "branch": "co dau cach"},
    {"name": "ok-name", "url": "ftp://example.test/repo"},
    {"name": "ok-name", "url": "https://user:pass@github.com/x/y"},
    {"name": "ok-name", "url": "https://github.com"},
    {"name": "ok-name", "url": "file:///khong/co/repo"},
    {"name": 123, "path": "/tmp/x"},
    {"name": "ok-name", "path": 123},
    {"name": "ok-name", "url": ["https://github.com/x/y"]},
    {"name": "ok-name", "url": "https://github.com/x/y", "pat": 12345},
])
def test_env_create_bad_bodies_never_500(site, body):
    headers = signed_in(site)
    response = site["client"].post("/api/environments", headers=headers, json=body)
    assert response.status_code in (400, 422), (body, response.text)
    assert response.status_code != 500
    names = {e["name"] for e in site["client"].get("/api/environments").json()["environments"]}
    assert "ok-name" not in names
    assert PAT not in response.text


def test_env_create_body_must_be_json_object(site):
    headers = signed_in(site)
    client = site["client"]
    bad = client.post("/api/environments", headers={**headers, "Content-Type": "application/json"},
                      content=b"{hong")
    # JSON hỏng cú pháp → 400 json_invalid (hợp đồng A10); sai schema → 422.
    assert bad.status_code == 400, bad.text
    assert bad.json()["detail"][0]["type"] == "json_invalid"
    listed = client.post("/api/environments", headers=headers, json=["khong-phai-object"])
    assert listed.status_code == 422, listed.text
    # 422 không echo input (body chứa PAT cũng không rò).
    leaky = client.post("/api/environments", headers=headers,
                        json={"name": "ok-name", "pat": PAT, "path": 123})
    assert leaky.status_code == 422 and PAT not in leaky.text


def test_env_create_duplicate_and_reserved_names_are_409(site):
    headers = signed_in(site)
    client = site["client"]
    _make_local_env(site, headers, name="trung-ten", repo_name="repo-trung")
    repo2 = site["path"] / "repo-trung-2"
    make_repo(repo2)
    again = client.post("/api/environments", headers=headers,
                        json={"name": "trung-ten", "path": str(repo2)})
    assert again.status_code == 409, again.text
    assert "đã tồn tại" in again.json()["error"]
    # Tên của môi trường dựng sẵn là tên đã dùng: trùng tên → 409, không tạo
    # thêm một thẻ "Default" thứ hai không phân biệt được.
    reserved = client.post("/api/environments", headers=headers,
                           json={"name": "Default", "path": str(repo2)})
    assert reserved.status_code == 409, reserved.text
    reserved_lower = client.post("/api/environments", headers=headers,
                                 json={"name": "default", "path": str(repo2)})
    assert reserved_lower.status_code == 409, reserved_lower.text
    names = [e["name"] for e in client.get("/api/environments").json()["environments"]]
    assert names.count("Default") == 1 and "default" not in names


def test_env_clone_by_url_branch_and_rollback(site):
    headers = signed_in(site)
    client = site["client"]
    made = _make_github_env(site, headers)
    assert made["cloned"] is True
    card = client.get(f"/api/environments/{made['id']}").json()
    assert card["kind"] == "github" and card["managed_clone"] is True
    assert card["branch"] == "main"

    repo = site["path"] / "repo-branch"
    heads = make_repo(repo, branch="feat")
    on_feat = client.post("/api/environments", headers=headers,
                          json={"name": "tren-feat", "url": f"file://{repo}", "branch": "feat"})
    assert on_feat.status_code == 200, on_feat.text
    feat_card = client.get(f"/api/environments/{on_feat.json()['id']}").json()
    assert feat_card["branch"] == "feat" and feat_card["head"] == heads["feat"]

    # Branch không tồn tại: 400 và rollback sạch (không hàng, không thư mục).
    before = {e["name"] for e in client.get("/api/environments").json()["environments"]}
    bad = client.post("/api/environments", headers=headers,
                      json={"name": "branch-hong", "url": f"file://{repo}",
                            "branch": "khong-co-branch-nay"})
    assert bad.status_code == 400, bad.text
    after = {e["name"] for e in client.get("/api/environments").json()["environments"]}
    assert after == before
    clones = list((site["path"] / "envs").glob("clone-*")) if (site["path"] / "envs").exists() else []
    assert len(clones) == 2


def test_env_pat_lifecycle_never_leaks(site):
    headers = signed_in(site)
    client = site["client"]
    local = _make_local_env(site, headers, name="local-pat", repo_name="repo-local-pat")
    gh = _make_github_env(site, headers, name="gh-pat", repo_name="repo-gh-pat")

    # Chỉ repo GitHub mới dùng PAT; Default/local → 409; môi trường lạ → 404.
    assert client.post("/api/environments/default/pat", headers=headers,
                       json={"pat": PAT}).status_code == 409
    assert client.post(f"/api/environments/{local['id']}/pat", headers=headers,
                       json={"pat": PAT}).status_code == 409
    assert client.post("/api/environments/khong-co/pat", headers=headers,
                       json={"pat": PAT}).status_code == 404
    assert client.post(f"/api/environments/{gh['id']}/pat", headers=headers,
                       json={"pat": "   "}).status_code == 400
    assert client.post(f"/api/environments/{gh['id']}/pat", headers=headers,
                       json={"pat": 123}).status_code == 422
    assert client.post(f"/api/environments/{gh['id']}/pat", headers=headers,
                       json={}).status_code == 422

    set_pat = client.post(f"/api/environments/{gh['id']}/pat", headers=headers,
                          json={"pat": PAT})
    assert set_pat.status_code == 200 and set_pat.json() == {"ok": True}
    assert PAT not in set_pat.text
    card = client.get(f"/api/environments/{gh['id']}").json()
    assert card["has_pat"] is True and PAT not in json.dumps(card)
    pat_file = site["path"] / "secrets" / f"github_pat_{gh['id']}"
    assert pat_file.is_file() and PAT not in pat_file.read_text(encoding="utf-8")
    assert PAT not in _audit_text(site)

    removed = client.delete(f"/api/environments/{gh['id']}/pat", headers=headers)
    assert removed.status_code == 200 and not pat_file.exists()
    assert client.delete(f"/api/environments/{gh['id']}/pat",
                         headers=headers).status_code == 404
    assert client.delete("/api/environments/khong-co/pat", headers=headers).status_code == 404


def test_env_patch_description_contract(site):
    headers = signed_in(site)
    client = site["client"]
    made = _make_local_env(site, headers, name="mo-ta", repo_name="repo-mo-ta")
    env_id = made["id"]
    patched = client.patch(f"/api/environments/{env_id}", headers=headers,
                           json={"description": "  Repo kiểm thử A3  "})
    assert patched.status_code == 200, patched.text
    assert patched.json()["description"] == "Repo kiểm thử A3"
    cleared = client.patch(f"/api/environments/{env_id}", headers=headers,
                           json={"description": ""})
    assert cleared.status_code == 200 and cleared.json()["description"] == ""
    assert client.patch("/api/environments/default", headers=headers,
                        json={"description": "x"}).status_code == 409
    assert client.patch("/api/environments/khong-co", headers=headers,
                        json={"description": "x"}).status_code == 404
    assert client.patch(f"/api/environments/{env_id}", headers=headers,
                        json={"description": 123}).status_code == 422
    assert client.patch(f"/api/environments/{env_id}", headers=headers,
                        json={"description": "x" * 2001}).status_code == 422
    # Trường lạ bị bỏ qua (pydantic), mô tả giữ nguyên khi body rỗng.
    noop = client.patch(f"/api/environments/{env_id}", headers=headers, json={"la": 1})
    assert noop.status_code == 200 and noop.json()["description"] == ""


def test_env_sync_and_delete_contract(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/environments/default/sync", headers=headers).status_code == 409
    assert client.post("/api/environments/khong-co/sync", headers=headers).status_code == 404
    assert client.delete("/api/environments/default", headers=headers).status_code == 409
    assert client.delete("/api/environments/khong-co", headers=headers).status_code == 404

    local = _make_local_env(site, headers, name="sync-local", repo_name="repo-sync-local")
    synced = client.post(f"/api/environments/{local['id']}/sync", headers=headers)
    assert synced.status_code == 200, synced.text
    assert synced.json()["branch"] == "main"

    gh = _make_github_env(site, headers, name="sync-gh", repo_name="repo-sync-gh")
    # Repo nguồn có commit mới: sync kéo về (plain git, không PAT).
    (gh["repo"] / "moi.txt").write_text("mới\n", encoding="utf-8")
    git("add", ".", path=gh["repo"])
    git("commit", "-qm", "them file", path=gh["repo"])
    new_head = git("rev-parse", "HEAD", path=gh["repo"]).stdout.strip()
    synced_gh = client.post(f"/api/environments/{gh['id']}/sync", headers=headers)
    assert synced_gh.status_code == 200, synced_gh.text
    assert synced_gh.json()["result"] == new_head

    # Xóa môi trường local không chạm thư mục repo của chủ.
    removed = client.delete(f"/api/environments/{local['id']}", headers=headers)
    assert removed.status_code == 200 and removed.json()["clone_removed"] is False
    assert (local["repo"] / "README.md").is_file()
    assert client.delete(f"/api/environments/{local['id']}", headers=headers).status_code == 404

    # Xóa môi trường clone gỡ cả thư mục clone quản lý.
    clone_dir = Path(gh["path"]).parent
    assert clone_dir.is_dir()
    removed_gh = client.delete(f"/api/environments/{gh['id']}", headers=headers)
    assert removed_gh.status_code == 200 and removed_gh.json()["clone_removed"] is True
    assert not clone_dir.exists()


def test_env_sync_corrupt_pat_is_400_not_500(site):
    headers = signed_in(site)
    client = site["client"]
    gh = _make_github_env(site, headers, name="pat-hong", repo_name="repo-pat-hong")
    assert client.post(f"/api/environments/{gh['id']}/pat", headers=headers,
                       json={"pat": PAT}).status_code == 200
    import base64

    from poc.kaggle_worker.web.workers import SEALED_PREFIX

    pat_file = site["path"] / "secrets" / f"github_pat_{gh['id']}"
    pat_file.write_text(SEALED_PREFIX + base64.b64encode(b"\x00" * 40).decode(),
                        encoding="utf-8")
    synced = client.post(f"/api/environments/{gh['id']}/sync", headers=headers)
    assert synced.status_code == 400, synced.text
    assert PAT not in synced.text


def test_env_context_and_codemap_contract(site):
    headers = signed_in(site)
    client = site["client"]
    made = _make_local_env(site, headers, name="ngu-canh", repo_name="repo-ngu-canh")
    (made["repo"] / "AGENTS.md").write_text("# Quy ước A3\n", encoding="utf-8")
    context = client.get(f"/api/environments/{made['id']}/context")
    assert context.status_code == 200, context.text
    body = context.json()
    assert body["env_id"] == made["id"]
    assert set(body) == {"env_id", "description", "codemap", "agents_md", "preview"}
    assert body["agents_md"]["present"] is True
    assert "Quy ước A3" in body["agents_md"]["content"]
    assert isinstance(body["codemap"], dict) and isinstance(body["preview"], str)

    default_ctx = client.get("/api/environments/default/context")
    assert default_ctx.status_code == 200, default_ctx.text
    assert client.get("/api/environments/khong-co/context").status_code == 404

    rebuild = client.post(f"/api/environments/{made['id']}/codemap/rebuild", headers=headers)
    assert rebuild.status_code in (200, 409, 503), rebuild.text  # graphify có/không tùy máy
    assert client.post("/api/environments/default/codemap/rebuild",
                       headers=headers).status_code == 409
    assert client.post("/api/environments/khong-co/codemap/rebuild",
                       headers=headers).status_code == 404


def test_env_list_degrades_when_sources_fail(site):
    headers = signed_in(site)
    client = site["client"]
    _make_local_env(site, headers, name="suy-giam", repo_name="repo-suy-giam")
    site["ops"].memory_error = RuntimeError("memory hỏng")
    listed = client.get("/api/environments")
    assert listed.status_code == 200, listed.text
    card = next(e for e in listed.json()["environments"] if e["name"] == "suy-giam")
    assert card["lesson_count"] is None and card["branch"] == "main"


# ================================================================== CHAT SESSIONS
def _create_session(site, headers, **body) -> dict:
    response = site["client"].post("/api/chat/sessions", headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_sessions_create_list_move_archive_delete(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/chat/sessions").json() == {"sessions": []}

    created = _create_session(site, headers, title="Phiên A3")
    sid = created["kite_session_id"]
    assert created["environment_id"] == "default" and created["status"] == "active"
    assert created["kind"] == "chat" and created["title"] == "Phiên A3"
    assert Path(created["directory"]).is_dir()

    listed = client.get("/api/chat/sessions").json()["sessions"]
    assert [s["kite_session_id"] for s in listed] == [sid]

    env = _make_local_env(site, headers, name="dich-den", repo_name="repo-dich-den")
    moved = client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                        json={"to_env": env["id"]})
    assert moved.status_code == 200, moved.text
    assert moved.json()["environment_id"] == env["id"]
    moves = client.get(f"/api/chat/sessions/{sid}/moves")
    assert moves.status_code == 200 and len(moves.json()["moves"]) == 1
    # Đã ở repo thì không đổi môi trường nữa (một chiều).
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": "default"}).status_code == 409

    archived = client.post(f"/api/chat/sessions/{sid}/archive", headers=headers)
    assert archived.status_code == 200 and archived.json()["status"] == "archived"
    again = client.post(f"/api/chat/sessions/{sid}/archive", headers=headers)
    assert again.status_code == 200 and again.json()["status"] == "archived"
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": env["id"]}).status_code == 409

    deleted = client.delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True and deleted.json()["directory_removed"] is True
    assert not Path(created["directory"]).exists()
    assert client.get("/api/chat/sessions").json() == {"sessions": []}
    assert client.delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 404
    assert client.get(f"/api/chat/sessions/{sid}/moves").status_code == 404


def test_sessions_create_validation_and_ready_gate(site):
    headers = signed_in(site)
    client = site["client"]
    for body, expected in (
            ({"kind": "la"}, 400), ({"kind": "CHAT"}, 400), ({"kind": 123}, 422),
            ({"environment_id": "khong-co"}, 404), ({"environment_id": 123}, 422),
            ({"title": 123}, 422), ({"title": "x" * 201}, 422)):
        response = client.post("/api/chat/sessions", headers=headers, json=body)
        assert response.status_code == expected, (body, response.text)
    bad_json = client.post("/api/chat/sessions",
                           headers={**headers, "Content-Type": "application/json"},
                           content=b"{hong")
    # JSON hỏng cú pháp → 400 json_invalid (hợp đồng A10); sai schema → 422.
    assert bad_json.status_code == 400
    assert bad_json.json()["detail"][0]["type"] == "json_invalid"
    assert client.post("/api/chat/sessions", headers=headers, json=[1]).status_code == 422

    # Gateway sập: cổng sẵn sàng trả 409 đúng lý do, không tạo phiên mồ côi.
    site["gateway"].down = True
    blocked = client.post("/api/chat/sessions", headers=headers, json={})
    assert blocked.status_code == 409 and "gateway" in blocked.json()["error"]
    assert client.get("/api/chat/sessions").json() == {"sessions": []}
    site["gateway"].down = False

    # Tạo thẳng vào môi trường repo khi sẵn sàng.
    env = _make_local_env(site, headers, name="phien-repo", repo_name="repo-phien-repo")
    made = _create_session(site, headers, environment_id=env["id"], kind="review")
    assert made["environment_id"] == env["id"] and made["kind"] == "review"


def test_sessions_id_and_unknown_contract(site):
    headers = signed_in(site)
    client = site["client"]
    for bad_id in ("co.dau.cham", "co%20khoang%20trang", "x" * 81):
        assert client.get(f"/api/chat/sessions/{bad_id}/moves").status_code == 400, bad_id
        assert client.post(f"/api/chat/sessions/{bad_id}/archive",
                           headers=headers).status_code == 400, bad_id
        assert client.delete(f"/api/chat/sessions/{bad_id}",
                             headers=headers).status_code == 400, bad_id
    unknown = "a" * 32
    assert client.get(f"/api/chat/sessions/{unknown}/moves").status_code == 404
    assert client.post(f"/api/chat/sessions/{unknown}/archive",
                       headers=headers).status_code == 404
    assert client.delete(f"/api/chat/sessions/{unknown}", headers=headers).status_code == 404
    assert client.post(f"/api/chat/sessions/{unknown}/move", headers=headers,
                       json={"to_env": "default"}).status_code == 404
    # to_env lạ → 404 môi trường; to_env thiếu/sai kiểu → 422.
    assert client.post(f"/api/chat/sessions/{unknown}/move", headers=headers,
                       json={"to_env": "khong-co"}).status_code == 404
    assert client.post(f"/api/chat/sessions/{unknown}/move", headers=headers,
                       json={}).status_code == 422
    assert client.post(f"/api/chat/sessions/{unknown}/move", headers=headers,
                       json={"to_env": 123}).status_code == 422

    created = _create_session(site, headers)
    sid = created["kite_session_id"]
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": "default"}).status_code == 409
    assert client.post(f"/api/chat/sessions/{sid}/move", headers=headers,
                       json={"to_env": ""}).status_code == 404


def test_sessions_deleted_row_is_gone_not_resurrected(site):
    """Hàng session đã xóa mềm (status deleted, dữ liệu trước 3d): archive/moves
    phải 404 như không tồn tại — archive không được hồi sinh nó thành archived."""
    headers = signed_in(site)
    client = site["client"]
    created = _create_session(site, headers)
    sid = created["kite_session_id"]
    with site["ops"]._store() as store:
        store.set_chat_session_status(sid, "deleted")
    assert client.get("/api/chat/sessions").json() == {"sessions": []}
    assert client.post(f"/api/chat/sessions/{sid}/archive", headers=headers).status_code == 404
    assert client.get(f"/api/chat/sessions/{sid}/moves").status_code == 404
    with site["ops"]._store() as store:
        assert store.get_chat_session(sid)["status"] == "deleted"
    # Xóa cứng hàng đã xóa mềm vẫn dọn được.
    assert client.delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 200


def test_sessions_delete_busy_is_409(site):
    headers = signed_in(site)
    client = site["client"]
    created = _create_session(site, headers)
    sid = created["kite_session_id"]
    db_path = site["path"] / "scheduler.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks (task_id, role, repo_head, branch, payload_json,"
            " estimated_gpu_seconds, priority, created_at, state, chat_session_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("a3-busy", "coding", "abc1234", "main", json.dumps({"goal": "x"}),
             60, 1, NOW, "LEASED", sid))
    refused = client.delete(f"/api/chat/sessions/{sid}", headers=headers)
    assert refused.status_code == 409 and "task" in refused.json()["error"]
    assert Path(created["directory"]).is_dir()
    with sqlite3.connect(db_path) as db:
        db.execute("DELETE FROM tasks WHERE task_id='a3-busy'")
    assert client.delete(f"/api/chat/sessions/{sid}", headers=headers).status_code == 200


def test_sessions_many_open_warning(site):
    headers = signed_in(site)
    last = None
    for _ in range(10):
        last = _create_session(site, headers)
    assert last.get("warning") == "many_sessions"
    assert len(site["client"].get("/api/chat/sessions").json()["sessions"]) == 10


# ================================================================== KNOWLEDGE DOCS
def test_knowledge_upload_happy_schema_and_reads(site):
    headers = signed_in(site)
    client = site["client"]
    created = _upload_doc(site, headers, tags="a3, hop-dong")
    assert created.status_code == 201, created.text
    meta = created.json()
    assert meta["filename"] == "tai-lieu.md" and meta["scope"] == "global"
    assert meta["status"] == "ready" and meta["converter"] == "passthrough"
    assert meta["tags"] == ["a3", "hop-dong"] and meta["environment_id"] is None
    assert isinstance(meta["size_bytes"], int) and meta["size_bytes"] > 0
    doc_id = meta["doc_id"]

    listed = client.get("/api/knowledge").json()["documents"]
    assert [d["doc_id"] for d in listed] == [doc_id]
    assert client.get("/api/knowledge", params={"tag": "a3"}).json()["documents"]
    assert client.get("/api/knowledge", params={"tag": "khong-co"}).json()["documents"] == []
    assert client.get("/api/knowledge", params={"scope": "environment"}).json()["documents"] == []
    assert client.get("/api/knowledge", params={"scope": "la"}).json()["documents"] == []

    got = client.get(f"/api/knowledge/{doc_id}")
    assert got.status_code == 200 and got.json()["doc_id"] == doc_id
    markdown = client.get(f"/api/knowledge/{doc_id}/markdown")
    assert markdown.status_code == 200 and "Tiêu đề A3" in markdown.text
    assert "text/plain" in markdown.headers["content-type"]

    deleted = client.delete(f"/api/knowledge/{doc_id}", headers=headers)
    assert deleted.status_code == 200 and deleted.json() == {"ok": True, "doc_id": doc_id}
    assert client.get(f"/api/knowledge/{doc_id}").status_code == 404
    assert client.delete(f"/api/knowledge/{doc_id}", headers=headers).status_code == 404


def test_knowledge_upload_scope_environment_contract(site):
    headers = signed_in(site)
    client = site["client"]
    env = _make_local_env(site, headers, name="kt-env", repo_name="repo-kt-env")
    made = _upload_doc(site, headers, scope="environment", environment_id=env["id"])
    assert made.status_code == 201, made.text
    assert made.json()["environment_id"] == env["id"]
    by_env = client.get("/api/knowledge", params={"environment_id": env["id"]}).json()
    assert [d["doc_id"] for d in by_env["documents"]] == [made.json()["doc_id"]]

    assert _upload_doc(site, headers, scope="environment").status_code == 400
    assert _upload_doc(site, headers, scope="environment",
                       environment_id="  ").status_code == 400
    assert _upload_doc(site, headers, scope="la").status_code == 400
    # environment_id không tồn tại: 404, không lưu tài liệu mồ côi gắn vào môi
    # trường ma.
    ghost = _upload_doc(site, headers, scope="environment", environment_id="999999")
    assert ghost.status_code == 404, ghost.text
    docs = client.get("/api/knowledge").json()["documents"]
    assert all(d["environment_id"] != "999999" for d in docs)


@pytest.mark.parametrize("filename,data", [
    ("virus.exe", b"MZ\x90\x00\x03\x00\x00\x00"),
    ("tai-lieu.md.exe", b"MZ\x90\x00"),
    ("khong-duoi", b"noi dung"),
    ("rong.md", b""),
    ("rong.txt", b""),
    ("trang.md", b"   \n\n\t \n"),
    ("hong.pdf", b"khong phai pdf"),
    ("hong.docx", b"khong phai zip"),
    ("binary.md", b"\xff\xfe\x00\x01khong utf8"),
])
def test_knowledge_upload_strange_files_refused_safely(site, filename, data):
    headers = signed_in(site)
    response = _upload_doc(site, headers, filename=filename, data=data)
    assert response.status_code == 400, (filename, response.text)
    assert isinstance(response.json().get("error"), str) and response.json()["error"]
    # Không tài liệu nào được lưu từ file lạ.
    assert site["client"].get("/api/knowledge").json()["documents"] == []
    knowledge_root = site["path"] / "knowledge"
    leftovers = [p for p in knowledge_root.iterdir() if p.is_dir()] if knowledge_root.exists() else []
    assert leftovers == []
    # Tên file rỗng: từ chối (400 từ ingest hoặc 422 từ form), không 500.
    empty_name = _upload_doc(site, headers, filename="", data=b"noi dung")
    assert empty_name.status_code in (400, 422), empty_name.text


def test_knowledge_upload_traversal_name_and_oversize(site):
    headers = signed_in(site)
    client = site["client"]
    # Tên ../ bị cắt thành tên trần, lưu an toàn trong thư mục doc_id.
    made = _upload_doc(site, headers, filename="../../evil.md")
    assert made.status_code == 201, made.text
    assert made.json()["filename"] == "evil.md"
    assert not (site["path"] / "evil.md").exists()
    assert not (site["path"].parent / "evil.md").exists()

    big = _upload_doc(site, headers, filename="to.md",
                      data=b"x" * (know.MAX_FILE_BYTES + 1))
    assert big.status_code == 413, big.text

    # Thiếu file → 422 chuẩn form; không 500.
    no_file = client.post("/api/knowledge", headers=headers, data={"scope": "global"})
    assert no_file.status_code == 422


def test_knowledge_doc_id_traversal_and_corrupt_store(site):
    headers = signed_in(site)
    client = site["client"]
    made = _upload_doc(site, headers)
    doc_id = made.json()["doc_id"]
    # httpx chuẩn hóa "..%2F..%2F" thành đường dẫn khác trước khi tới server,
    # nên dùng id traversal còn nằm trong một segment (backslash, "....") để
    # chạm tới handler; traversal thật "../../" kiểm ở tầng hàm bên dưới.
    for bad_id in ("..%5C..%5Cconfig", "%2e%2e%2e%2e", "khong-co", doc_id + "x", "a" * 64):
        assert client.get(f"/api/knowledge/{bad_id}").status_code == 404, bad_id
        assert client.get(f"/api/knowledge/{bad_id}/markdown").status_code == 404, bad_id
        assert client.delete(f"/api/knowledge/{bad_id}", headers=headers).status_code == 404
        assert client.post(f"/api/knowledge/{bad_id}/reconvert",
                           headers=headers).status_code == 404
    from poc.kaggle_worker.web import knowledge as know

    for bad_id in ("../../config", "..\\..\\config", "/etc/passwd"):
        with pytest.raises(FileNotFoundError):
            know.get_document(site["path"], bad_id)
        with pytest.raises(FileNotFoundError):
            know.delete_document(site["path"], bad_id)

    # meta.json hỏng: GET một tài liệu → 400 rõ ràng; danh sách bỏ qua nó.
    doc_dir = site["path"] / "knowledge" / doc_id
    (doc_dir / "meta.json").write_text("{hong", encoding="utf-8")
    corrupt = client.get(f"/api/knowledge/{doc_id}")
    assert corrupt.status_code == 400 and "hỏng" in corrupt.json()["error"]
    assert client.get("/api/knowledge").json()["documents"] == []

    # converted.md hỏng (không UTF-8): 400 thông điệp rõ, không dump codec.
    meta = {"doc_id": doc_id, "filename": "x.md", "scope": "global", "status": "ready"}
    (doc_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (doc_dir / "converted.md").write_bytes(b"\xff\xfe binary")
    broken = client.get(f"/api/knowledge/{doc_id}/markdown")
    assert broken.status_code == 400, broken.text
    assert "codec" not in broken.text and "can't decode" not in broken.text


def test_knowledge_delete_oserror_is_409_not_500(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    made = _upload_doc(site, headers)
    doc_id = made.json()["doc_id"]
    # Test chạy dưới root nên chmod không chặn được rmtree: giả lập lỗi đĩa
    # ở tầng hàm — route phải đổi thành 409 để thử lại, không 500.
    from poc.kaggle_worker.web import knowledge as know

    def _boom(state_dir, target_id):
        raise OSError("đĩa lỗi giả lập")

    monkeypatch.setattr(know, "delete_document", _boom)
    refused = client.delete(f"/api/knowledge/{doc_id}", headers=headers)
    assert refused.status_code == 409, refused.text
    monkeypatch.undo()
    assert client.delete(f"/api/knowledge/{doc_id}", headers=headers).status_code == 200


def test_knowledge_reconvert_contract(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    made = _upload_doc(site, headers)
    doc_id = made.json()["doc_id"]

    from poc.kaggle_worker.web import docling_job

    monkeypatch.setattr(docling_job, "is_converting", lambda *_a, **_k: True)
    assert client.post(f"/api/knowledge/{doc_id}/reconvert",
                       headers=headers).status_code == 409
    monkeypatch.setattr(docling_job, "is_converting", lambda *_a, **_k: False)
    monkeypatch.setattr(docling_job, "request_reconvert",
                        lambda *_a, **_k: {"doc_id": doc_id, "status": "converting"})
    started = client.post(f"/api/knowledge/{doc_id}/reconvert", headers=headers)
    assert started.status_code == 200 and started.json()["status"] == "converting"

    def refuse(*_a, **_k):
        raise ValueError("tài liệu không cần chuyển đổi lại")

    monkeypatch.setattr(docling_job, "request_reconvert", refuse)
    assert client.post(f"/api/knowledge/{doc_id}/reconvert",
                       headers=headers).status_code == 409


# ================================================================== KNOWLEDGE TREE
def test_tree_empty_and_upload_split_schema(site):
    headers = signed_in(site)
    client = site["client"]
    tree = client.get("/api/knowledge-tree")
    assert tree.status_code == 200, tree.text
    assert tree.json()["name"] == "kite" and tree.json()["note"] == "chưa có dữ liệu thật"
    assert client.get("/api/knowledge-tree/lessons").json()["repos"] == []
    pending = client.get("/api/knowledge-tree/lessons/pending").json()
    assert pending["lessons"] == [] and pending["files"] == [] and pending["groups"] == []

    uploaded = _tree_upload(site, headers)
    assert uploaded.status_code == 201, uploaded.text
    result = uploaded.json()["results"][0]
    assert result["ok"] is True and result["status"] == "ready"
    assert result["files"] and all(f.endswith(".md") for f in result["files"])
    assert result["chunks"]["chunks"] >= 1

    tree = client.get("/api/knowledge-tree").json()
    assert "note" not in tree
    chunks = client.get("/api/knowledge-tree/chunks").json()["chunks"]
    assert chunks and all(c["tier"] == "knowledge" for c in chunks)
    assert all(set(c) == {"file", "repo", "tier", "approval", "heading", "level",
                          "text", "chunk_index"} for c in chunks)
    embeddable = client.get("/api/knowledge-tree/embeddable").json()["files"]
    assert embeddable and all(f["approval_status"] == "approved" for f in embeddable)


def test_tree_upload_strange_files_per_file_refusal(site):
    headers = signed_in(site)
    client = site["client"]
    mixed = client.post("/api/knowledge-tree/upload", headers=headers, files=[
        ("files", ("tot.md", io.BytesIO("# Tốt\n\nNội dung tốt đủ dài.\n".encode()),
                   "text/markdown")),
        ("files", ("virus.exe", io.BytesIO(b"MZ\x90\x00"), "application/octet-stream")),
        ("files", ("rong.md", io.BytesIO(b""), "text/markdown")),
        ("files", ("trang.md", io.BytesIO(b"  \n\n"), "text/markdown")),
        ("files", ("../../evil.md", io.BytesIO("# Evil\n\nNội dung.\n".encode()),
                   "text/markdown")),
    ])
    assert mixed.status_code == 201, mixed.text
    by_name = {r["filename"]: r for r in mixed.json()["results"]}
    assert by_name["tot.md"]["ok"] is True
    assert by_name["virus.exe"]["ok"] is False and by_name["virus.exe"]["error"]
    assert by_name["rong.md"]["ok"] is False
    assert by_name["trang.md"]["ok"] is False
    # Tên ../ được cắt an toàn: file vào cây dưới slug, không thoát ra ngoài.
    assert by_name["../../evil.md"]["ok"] is True
    assert all(".." not in f for f in by_name["../../evil.md"]["files"])
    assert not (site["path"] / "evil.md").exists()

    oversize = client.post("/api/knowledge-tree/upload", headers=headers, files=[
        ("files", ("to.md", io.BytesIO(b"x" * (know.MAX_FILE_BYTES + 1)), "text/markdown"))])
    assert oversize.status_code == 201
    assert oversize.json()["results"][0]["ok"] is False
    assert "20 MB" in oversize.json()["results"][0]["error"]

    no_files = client.post("/api/knowledge-tree/upload", headers=headers, data={})
    assert no_files.status_code == 422


def test_tree_file_read_save_contract(site):
    headers = signed_in(site)
    client = site["client"]
    uploaded = _tree_upload(site, headers)
    rel = uploaded.json()["results"][0]["files"][0]
    from urllib.parse import quote

    url = f"/api/knowledge-tree/files/{quote(rel)}"
    read = client.get(url)
    assert read.status_code == 200 and "Chủ đề A3" in read.text

    saved = client.put(url, headers=headers, json={"content": "# Mới\n\nNội dung mới.\n"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["ok"] is True and saved.json()["chunk_count"] >= 1
    assert "Nội dung mới" in client.get(url).text

    # Đường dẫn thoát cây / sai gốc / không .md → 400; file lạ hợp lệ → 404.
    # safe="": mã hóa cả "/" để httpx không chuẩn hóa ".." trước khi tới server.
    for bad_rel, expected in (
            ("../config.json", 400), ("Kiến thức/../../x.md", 400),
            ("/etc/passwd.md", 400), ("Gốc lạ/x/y.md", 400),
            ("Kiến thức/x/y.txt", 400), ("Kiến thức/x/khong-co.md", 404)):
        response = client.get(f"/api/knowledge-tree/files/{quote(bad_rel, safe='')}")
        assert response.status_code == expected, (bad_rel, response.text)
    assert client.put(f"/api/knowledge-tree/files/{quote('Kiến thức/x/khong-co.md')}",
                      headers=headers, json={"content": "x"}).status_code == 404

    # Body sai: không JSON / không object / content sai kiểu → 400, file không đổi.
    before = client.get(url).text
    assert client.put(url, headers={**headers, "Content-Type": "application/json"},
                      content=b"{hong").status_code == 400
    assert client.put(url, headers=headers, json=["x"]).status_code == 400
    assert client.put(url, headers=headers, json={"content": 123}).status_code == 400
    assert client.put(url, headers=headers, json={}).status_code == 400
    assert client.get(url).text == before

    # Content quá trần 20 MB → 413 như upload, không ghi.
    huge = client.put(url, headers=headers,
                      json={"content": "x" * (know.MAX_FILE_BYTES + 1)})
    assert huge.status_code == 413, huge.text
    assert client.get(url).text == before


def test_tree_file_non_utf8_and_approval_flow(site):
    headers = signed_in(site)
    client = site["client"]
    from urllib.parse import quote

    # File .md nhị phân đặt tay vào cây: đọc → 400 rõ ràng, không 500/dump codec.
    root = ks.default_root(site["path"])
    target = root / "Kiến thức" / "thu-cong" / "binary.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xfe\x00 binary")
    rel = "Kiến thức/thu-cong/binary.md"
    read = client.get(f"/api/knowledge-tree/files/{quote(rel)}")
    assert read.status_code == 400, read.text
    assert "codec" not in read.text

    # File đặt tay (pending): không vào cây/chunks; duyệt qua endpoint file thì vào.
    good = root / "Bài học" / "repo-a3" / "bai-1.md"
    good.parent.mkdir(parents=True, exist_ok=True)
    good.write_text("# Bài học A3\n\nNội dung bài học chờ duyệt.\n", encoding="utf-8")
    rel_good = "Bài học/repo-a3/bai-1.md"
    pending = client.get("/api/knowledge-tree/lessons/pending").json()
    assert any(f["rel_path"] == rel_good for f in pending["files"])
    # Chunks của riêng file bài học: chưa duyệt thì chưa có chunk nào.
    assert client.get("/api/knowledge-tree/chunks",
                      params={"file": rel_good}).json()["chunks"] == []

    approved = client.post(f"/api/knowledge-tree/files/{quote(rel_good)}/approve",
                           headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["file"]["approval_status"] == "approved"
    assert client.get("/api/knowledge-tree/chunks",
                      params={"file": rel_good}).json()["chunks"]

    marked = client.post(f"/api/knowledge-tree/files/{quote(rel_good)}/mark-embedded",
                         headers=headers)
    assert marked.status_code == 200 and marked.json()["file"]["embedding_status"] == "embedded"
    failed = client.post(f"/api/knowledge-tree/files/{quote(rel_good)}/mark-embedding-failed",
                         headers=headers)
    assert failed.status_code == 200

    rejected = client.post(f"/api/knowledge-tree/files/{quote(rel_good)}/reject",
                           headers=headers)
    assert rejected.status_code == 200
    assert rejected.json()["file"]["approval_status"] == "rejected"
    # File bị từ chối mất chunks của nó (file nhị phân tầng Kiến thức có
    # chunk riêng, không thuộc phạm vi assert này).
    assert client.get("/api/knowledge-tree/chunks",
                      params={"file": rel_good}).json()["chunks"] == []

    unknown = quote("Kiến thức/x/khong-co.md")
    for suffix in ("approve", "reject", "mark-embedded", "mark-embedding-failed"):
        assert client.post(f"/api/knowledge-tree/files/{unknown}/{suffix}",
                           headers=headers).status_code == 404, suffix
    traversal = quote("../x.md", safe="")
    assert client.post(f"/api/knowledge-tree/files/{traversal}/approve",
                       headers=headers).status_code == 400


def test_tree_lessons_edit_approve_reject_contract(site):
    headers = signed_in(site)
    client = site["client"]
    entry = memory.propose_lesson(site["path"], str(site["path"] / "repo-x"), "task-a3",
                                  "Bài học gốc A3")
    entry_id = entry["id"]

    pending = client.get("/api/knowledge-tree/lessons/pending").json()
    assert [e["id"] for e in pending["lessons"]] == [entry_id]
    assert pending["groups"] and pending["groups"][0]["lessons"][0]["id"] == entry_id

    # Sửa nháp: body sai → 400; id lạ → 404; sửa đúng → approve ghi bản đã sửa.
    assert client.put(f"/api/knowledge-tree/lessons/{entry_id}", headers=headers,
                      json={"text": "  "}).status_code == 400
    assert client.put(f"/api/knowledge-tree/lessons/{entry_id}", headers=headers,
                      json={"text": 123}).status_code == 400
    assert client.put("/api/knowledge-tree/lessons/khong-co", headers=headers,
                      json={"text": "x"}).status_code == 404
    edited = client.put(f"/api/knowledge-tree/lessons/{entry_id}", headers=headers,
                        json={"text": "Bài học đã sửa A3"})
    assert edited.status_code == 200 and edited.json()["lesson"]["text"] == "Bài học đã sửa A3"

    # Approve với body rác: 400 và không duyệt gì cả.
    assert client.post(f"/api/knowledge-tree/lessons/{entry_id}/approve",
                       headers={**headers, "Content-Type": "application/json"},
                       content=b"{hong").status_code == 400
    assert client.post(f"/api/knowledge-tree/lessons/{entry_id}/approve",
                       headers=headers, json=["x"]).status_code == 400
    assert client.post(f"/api/knowledge-tree/lessons/{entry_id}/approve",
                       headers=headers, json={"text": ""}).status_code == 400
    assert [e["id"] for e in
            client.get("/api/knowledge-tree/lessons/pending").json()["lessons"]] == [entry_id]

    approved = client.post(f"/api/knowledge-tree/lessons/{entry_id}/approve",
                           headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["file"].endswith(f"{entry_id}.md")
    lessons = client.get("/api/knowledge-tree/lessons").json()["repos"]
    assert lessons and "Bài học đã sửa A3" in lessons[0]["lessons"][0]
    assert client.post(f"/api/knowledge-tree/lessons/{entry_id}/approve",
                       headers=headers, json={}).status_code == 404

    second = memory.propose_lesson(site["path"], str(site["path"] / "repo-x"), "task-a3",
                                   "Bài học sẽ bị từ chối")
    rejected = client.post(f"/api/knowledge-tree/lessons/{second['id']}/reject",
                           headers=headers)
    assert rejected.status_code == 200
    assert client.post(f"/api/knowledge-tree/lessons/{second['id']}/reject",
                       headers=headers).status_code == 404
    assert client.get("/api/knowledge-tree/lessons/pending").json()["lessons"] == []


def test_tree_merge_duplicates_expire_contract(site):
    headers = signed_in(site)
    client = site["client"]

    def approve_lesson(text):
        entry = memory.propose_lesson(site["path"], str(site["path"] / "repo-gop"),
                                      "task-a3", text)
        response = client.post(f"/api/knowledge-tree/lessons/{entry['id']}/approve",
                               headers=headers, json={})
        assert response.status_code == 200, response.text
        return response.json()["tree_file"]["id"]

    first = approve_lesson("Luôn chạy kiểm thử trước khi giao việc cho worker")
    second = approve_lesson("Luôn chạy kiểm thử trước khi giao việc cho worker nhé")

    duplicates = client.get("/api/knowledge-tree/lessons/duplicates")
    assert duplicates.status_code == 200
    assert duplicates.json()["threshold"] == ks.DUPLICATE_SIMILARITY
    assert duplicates.json()["duplicates"]

    # Body merge sai kiểu/thiếu → 400; id lạ → 404; tự gộp → 400.
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={}).status_code == 400
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={"source_id": str(first), "target_id": second}).status_code == 400
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={"source_id": True, "target_id": second}).status_code == 400
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={"source_id": 999999, "target_id": second}).status_code == 404
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={"source_id": first, "target_id": first}).status_code == 400

    merged = client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                         json={"source_id": second, "target_id": first})
    assert merged.status_code == 200, merged.text
    assert merged.json()["target"]["id"] == first
    # Gộp lại nguồn đã gộp → 400 (tombstone không gộp tiếp).
    assert client.post("/api/knowledge-tree/lessons/merge", headers=headers,
                       json={"source_id": second, "target_id": first}).status_code == 400

    expired = client.post("/api/knowledge-tree/lessons/expire", headers=headers)
    assert expired.status_code == 200 and expired.json()["count"] == 0


def test_tree_search_and_chunks_contract(site):
    headers = signed_in(site)
    client = site["client"]
    _tree_upload(site, headers, data=(
        "# Bảo mật\n\nMật khẩu phải đủ dài và khó đoán.\n\n"
        "## Token\n\nToken worker chỉ hiện một lần.\n").encode())

    assert client.get("/api/knowledge-tree/search").status_code == 400
    assert client.get("/api/knowledge-tree/search", params={"q": "  "}).status_code == 400
    found = client.get("/api/knowledge-tree/search", params={"q": "mat khau"})
    assert found.status_code == 200 and found.json()["results"]
    assert "keyword" in found.json()["retrieval"]
    none = client.get("/api/knowledge-tree/search", params={"q": "khong-co-tu-nay"})
    assert none.status_code == 200 and none.json()["results"] == []
    assert none.json()["note"] == "chưa có dữ liệu thật"

    # limit âm/0 không cắt lát âm: kẹp về [1,100]; limit sai kiểu → 422.
    negative = client.get("/api/knowledge-tree/search", params={"q": "token", "limit": -5})
    assert negative.status_code == 200 and len(negative.json()["results"]) == 1
    zero = client.get("/api/knowledge-tree/search", params={"q": "token", "limit": 0})
    assert zero.status_code == 200 and len(zero.json()["results"]) == 1
    assert client.get("/api/knowledge-tree/search",
                      params={"q": "token", "limit": "abc"}).status_code == 422

    chunks = client.get("/api/knowledge-tree/chunks").json()["chunks"]
    one_file = client.get("/api/knowledge-tree/chunks",
                          params={"file": chunks[0]["file"]}).json()["chunks"]
    assert one_file and all(c["file"] == chunks[0]["file"] for c in one_file)
    ghost = client.get("/api/knowledge-tree/chunks", params={"file": "../config.json"})
    assert ghost.status_code == 200 and ghost.json()["chunks"] == []


# ================================================================== CONNECT
def test_connect_inventory_schema_and_empty_state(site):
    signed_in(site)
    client = site["client"]
    inventory = client.get("/api/connect/inventory")
    assert inventory.status_code == 200, inventory.text
    body = inventory.json()
    assert body["mcp"] == [] and body["skills"] == []
    assert [p["id"] for p in body["platforms"]] == ["github", "ntfy", "drive", "docs"]
    assert all(p["status"] in ("configured", "not_configured") for p in body["platforms"])
    platforms = client.get("/api/connect/platforms")
    assert platforms.status_code == 200 and platforms.json() == body["platforms"]
    assert client.get("/api/connect/platforms/custom").json() == []
    for marker in (MCP_TOKEN, PLATFORM_KEY, RELAY_KEY, "KGAT_secret", "secrets/"):
        assert marker not in inventory.text


def test_connect_add_mcp_happy_and_secret_never_leaks(site):
    headers = signed_in(site)
    client = site["client"]
    made = _add_mcp(site, headers, auth_secret=MCP_TOKEN)
    assert made["kind"] == "remote" and made["enabled"] is False
    assert made["has_auth"] is True and made["status"] == "pending_scan"
    assert made["url"] == "https://mcp.example.test/mcp"
    assert MCP_TOKEN not in json.dumps(made)
    tool_id = made["id"]

    got = client.get(f"/api/connect/mcp/{tool_id}")
    assert got.status_code == 200 and MCP_TOKEN not in got.text
    assert MCP_TOKEN not in client.get("/api/connect/inventory").text
    assert MCP_TOKEN not in _audit_text(site)
    registry_text = (site["path"] / "connect" / "tools.json").read_text(encoding="utf-8")
    assert MCP_TOKEN not in registry_text
    assert client.get("/api/connect/mcp/khong-co").status_code == 404

    # auth_secret chỉ cho remote; khoảng trắng toàn bộ không phải token.
    assert client.post("/api/connect/mcp", headers=headers, json={
        "name": "Local token", "kind": "local",
        "config": {"command": ["python3", "s.py"]},
        "auth_secret": MCP_TOKEN}).status_code == 400
    assert client.post("/api/connect/mcp", headers=headers, json={
        "name": "Token trắng", "kind": "remote",
        "config": {"url": "https://mcp.example.test/mcp"},
        "auth_secret": "   "}).status_code == 400


@pytest.mark.parametrize("body", [
    {},
    {"name": "  ", "kind": "remote", "config": {"url": "https://mcp.example.test/mcp"}},
    {"name": "x" * 81, "kind": "remote", "config": {"url": "https://mcp.example.test/mcp"}},
    {"name": "A3", "kind": "la", "config": {}},
    {"name": "A3", "kind": "LOCAL", "config": {"command": ["python3"]}},
    {"name": "A3", "kind": "local", "config": {}},
    {"name": "A3", "kind": "local", "config": {"command": "python3 s.py"}},
    {"name": "A3", "kind": "local", "config": {"command": []}},
    {"name": "A3", "kind": "local", "config": {"command": ["python3", ""]}},
    {"name": "A3", "kind": "local", "config": {"command": ["python3", 123]}},
    {"name": "A3", "kind": "local", "config": {"command": ["python3"], "path": "/etc"}},
    {"name": "A3", "kind": "local", "config": {"command": ["python3"], "path": 123}},
    {"name": "A3", "kind": "local", "config": {"command": ["python3"], "path": "/khong/co"}},
    {"name": "A3", "kind": "remote", "config": {"url": "http://mcp.example.test/mcp"}},
    {"name": "A3", "kind": "remote", "config": {"url": "https://"}},
    {"name": "A3", "kind": "remote", "config": {"url": "https://user:pass@mcp.example.test/mcp"}},
    {"name": "A3", "kind": "remote", "config": {"url": "https://mcp .example.test/mcp"}},
    {"name": "A3", "kind": "remote", "config": {"url": 123}},
    {"name": "A3", "kind": "package", "config": {"package": "pkg", "version": "latest"}},
    {"name": "A3", "kind": "package", "config": {"package": "pkg", "version": "^1.2.3"}},
    {"name": "A3", "kind": "package", "config": {"package": 123, "version": "1.2.3"}},
    {"name": "A3", "kind": "package", "config": {"package": "pkg", "version": 123}},
    {"name": "A3", "kind": "package",
     "config": {"package": "pkg", "version": "1.2.3", "registry": "https://registry.la.example"}},
    {"name": "A3", "kind": "package",
     "config": {"package": "pkg", "version": "1.2.3", "ecosystem": 123}},
    {"name": "A3", "kind": "remote", "config": {"url": "https://mcp.example.test/mcp"},
     "auth_secret": 12345},
    {"name": 123, "kind": "remote", "config": {"url": "https://mcp.example.test/mcp"}},
    {"name": "A3", "kind": "remote", "config": ["khong-phai-object"]},
])
def test_connect_add_mcp_bad_bodies_are_400_never_500(site, body):
    headers = signed_in(site)
    response = site["client"].post("/api/connect/mcp", headers=headers, json=body)
    assert response.status_code in (400, 422), (body, response.text)
    assert site["client"].get("/api/connect/inventory").json()["mcp"] == []


def test_connect_config_secret_keys_never_leak(site):
    """config tự do chứa khóa bí mật (api_key, headers.Authorization, lồng sâu):
    response không bao giờ chứa giá trị — chỉ cờ/khóa tên được phép ra ngoài."""
    headers = signed_in(site)
    client = site["client"]
    made = _add_mcp(site, headers, config={
        "url": "https://mcp.example.test/mcp",
        "api_key": "sk-a3-config-secret",
        "password": "a3-config-password",
        "headers": {"Authorization": "Bearer a3-header-secret", "X-Ok": "gia-tri-thuong"},
        "nested": {"token": "a3-nested-token", "note": "ghi chu thuong"},
    })
    for marker in ("sk-a3-config-secret", "a3-config-password", "a3-header-secret",
                   "a3-nested-token"):
        assert marker not in json.dumps(made), marker
        assert marker not in client.get(f"/api/connect/mcp/{made['id']}").text
        assert marker not in client.get("/api/connect/inventory").text
    # Giá trị thường vẫn đọc được (không cắt quá tay).
    assert made["config"]["headers"]["X-Ok"] == "gia-tri-thuong"
    assert made["config"]["nested"]["note"] == "ghi chu thuong"


def test_connect_add_skill_and_scan_gate(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    for body in ({}, {"name": " ", "path": "/tmp"}, {"name": "A3", "path": ""},
                 {"name": "A3", "path": "/etc"}, {"name": "A3", "path": "/khong/co"},
                 {"name": "A3", "path": 123}, {"name": "A3"}):
        response = client.post("/api/connect/skills", headers=headers, json=body)
        assert response.status_code in (400, 422), (body, response.text)

    skill = _add_skill(site, headers)
    assert skill["status"] == "pending_scan" and skill["enabled"] is False
    assert client.get(f"/api/connect/skills/{skill['id']}").status_code == 200
    assert client.get("/api/connect/skills/khong-co").status_code == 404

    # Chưa quét: bật bị từ chối 400 đúng luật; chưa có báo cáo quét → 404.
    refused = client.post(f"/api/connect/skills/{skill['id']}/enable", headers=headers)
    assert refused.status_code == 400 and "chưa quét đạt" in refused.json()["error"]
    assert client.get(f"/api/connect/skills/{skill['id']}/scan").status_code == 404
    assert client.post("/api/connect/skills/khong-co/scan", headers=headers).status_code == 404
    assert client.post("/api/connect/skills/khong-co/enable", headers=headers).status_code == 404

    # Môi trường không-scanner (ép tường minh, độc lập máy test): quét thật
    # fail-closed với finding skill-scanner-missing, vẫn không bật được.
    with monkeypatch.context() as no_scanner:
        _no_scanner_binaries(no_scanner)
        scanned = client.post(f"/api/connect/skills/{skill['id']}/scan", headers=headers)
        assert scanned.status_code == 200, scanned.text
        assert scanned.json()["verdict"] == "fail"
        assert "skill-scanner-missing" in [f["rule"] for f in scanned.json()["findings"]]
        assert client.post(f"/api/connect/skills/{skill['id']}/enable",
                           headers=headers).status_code == 400
        latest = client.get(f"/api/connect/skills/{skill['id']}/scan")
        assert latest.status_code == 200 and latest.json()["verdict"] == "fail"

    # Scanner có mặt và gắn cờ critical: verdict fail, cổng Bật vẫn đóng.
    _fake_pair_scanner(monkeypatch, flagged=True)
    flagged_scan = client.post(f"/api/connect/skills/{skill['id']}/scan", headers=headers)
    assert flagged_scan.status_code == 200, flagged_scan.text
    assert flagged_scan.json()["verdict"] == "fail"
    assert flagged_scan.json()["scanner"] == "skillshield+argus"
    assert "SG-A3" in [f["rule"] for f in flagged_scan.json()["findings"]]
    assert client.post(f"/api/connect/skills/{skill['id']}/enable",
                       headers=headers).status_code == 400

    # Scanner có mặt và sạch: verdict pass của đúng cặp scanner đã chạy,
    # bật được.
    _fake_pair_scanner(monkeypatch, flagged=False)
    clean_scan = client.post(f"/api/connect/skills/{skill['id']}/scan", headers=headers)
    assert clean_scan.status_code == 200, clean_scan.text
    assert clean_scan.json()["verdict"] == "pass"
    assert clean_scan.json()["scanner"] == "skillshield+argus"
    assert clean_scan.json()["findings"] == []
    enabled = client.post(f"/api/connect/skills/{skill['id']}/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True

    # Skill không có tools/list: test trả ok:false có lý do, không 500.
    probed = client.post(f"/api/connect/skills/{skill['id']}/test", headers=headers)
    assert probed.status_code == 200 and probed.json()["ok"] is False


def test_connect_enable_gate_verdict_matrix(site):
    """Luật Bật: chưa quét/fail/wait → 400; pass (kể cả kèm finding medium/low —
    cảnh báo không chặn theo decide_verdict) → 200; mã đổi sau quét → 400."""
    headers = signed_in(site)
    client = site["client"]
    mcp = _add_mcp(site, headers)
    mid = mcp["id"]
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 400

    _stamp_scan(site, "mcp", mid, "fail",
                [{"rule": "r1", "severity": "high", "message": "nguy hiem"}])
    refused = client.post(f"/api/connect/mcp/{mid}/enable", headers=headers)
    assert refused.status_code == 400 and "fail" in refused.json()["error"]

    _stamp_scan(site, "mcp", mid, "wait")
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 400

    _stamp_scan(site, "mcp", mid, "pass",
                [{"rule": "r2", "severity": "medium", "message": "canh bao"}])
    enabled = client.post(f"/api/connect/mcp/{mid}/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True and enabled.json()["status"] == "enabled"
    # Bật lại khi đã bật: idempotent 200.
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 200

    disabled = client.post(f"/api/connect/mcp/{mid}/disable", headers=headers)
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert client.post(f"/api/connect/mcp/{mid}/disable", headers=headers).status_code == 200
    assert client.post("/api/connect/mcp/khong-co/disable", headers=headers).status_code == 404

    # Đổi mã chạy qua PUT: lần quét hết hiệu lực, cổng Bật đóng lại.
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 200
    updated = client.put(f"/api/connect/mcp/{mid}", headers=headers,
                         json={"config": {"url": "https://mcp.example.test/mcp-v2"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["enabled"] is False and updated.json()["last_scan"] is None
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 400

    # Chỉ đổi tên: giữ lần quét + trạng thái bật.
    _stamp_scan(site, "mcp", mid, "pass")
    assert client.post(f"/api/connect/mcp/{mid}/enable", headers=headers).status_code == 200
    renamed = client.put(f"/api/connect/mcp/{mid}", headers=headers,
                         json={"name": "MCP đổi tên"})
    assert renamed.status_code == 200 and renamed.json()["enabled"] is True
    assert renamed.json()["last_scan"]["verdict"] == "pass"


def test_connect_update_contracts(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.put("/api/connect/mcp/khong-co", headers=headers,
                      json={"name": "x"}).status_code == 404
    assert client.put("/api/connect/skills/khong-co", headers=headers,
                      json={"name": "x"}).status_code == 404

    mcp = _add_mcp(site, headers, auth_secret=MCP_TOKEN)
    mid = mcp["id"]
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"name": "  "}).status_code == 400
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"kind": "la"}).status_code == 400
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"config": {"url": "http://mcp.example.test/mcp"}}).status_code == 400
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"config": {"url": "https://user:pass@mcp.example.test/mcp"}}
                      ).status_code == 400
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"auth_secret": "   "}).status_code == 400
    assert client.put(f"/api/connect/mcp/{mid}", headers=headers,
                      json={"name": 123}).status_code == 422

    # Đổi host remote mà không gửi token mới: token cũ bị gỡ (không mang sang host lạ).
    moved = client.put(f"/api/connect/mcp/{mid}", headers=headers,
                       json={"config": {"url": "https://host-khac.example.test/mcp"}})
    assert moved.status_code == 200 and moved.json()["has_auth"] is False
    assert MCP_TOKEN not in moved.text

    skill = _add_skill(site, headers)
    sid = skill["id"]
    assert client.put(f"/api/connect/skills/{sid}", headers=headers,
                      json={"path": "/etc"}).status_code == 400
    assert client.put(f"/api/connect/skills/{sid}", headers=headers,
                      json={"path": ""}).status_code == 400
    renamed = client.put(f"/api/connect/skills/{sid}", headers=headers,
                         json={"name": "Skill mới"})
    assert renamed.status_code == 200 and renamed.json()["name"] == "Skill mới"


def test_connect_test_route_failures_are_ok_false(site):
    headers = signed_in(site)
    client = site["client"]
    # MCP local lệnh không tồn tại: ok:false, không 500.
    local = client.post("/api/connect/mcp", headers=headers, json={
        "name": "Local hỏng", "kind": "local",
        "config": {"command": ["/khong/co/binary-a3"]}})
    assert local.status_code == 200, local.text
    probed = client.post(f"/api/connect/mcp/{local.json()['id']}/test", headers=headers)
    assert probed.status_code == 200 and probed.json()["ok"] is False
    assert probed.json()["error"]

    # Remote với file token niêm phong hỏng: ok:false, không 500, không lộ token.
    remote = _add_mcp(site, headers, auth_secret=MCP_TOKEN)
    import base64

    from poc.kaggle_worker import connect as engine
    from poc.kaggle_worker.web.workers import SEALED_PREFIX

    secret_file = engine.secret_path(site["path"], remote["id"])
    secret_file.write_text(SEALED_PREFIX + base64.b64encode(b"\x00" * 40).decode(),
                           encoding="utf-8")
    probed = client.post(f"/api/connect/mcp/{remote['id']}/test", headers=headers)
    assert probed.status_code == 200, probed.text
    assert probed.json()["ok"] is False and MCP_TOKEN not in probed.text
    assert client.post("/api/connect/mcp/khong-co/test", headers=headers).status_code == 404


def test_connect_delete_contract(site):
    headers = signed_in(site)
    client = site["client"]
    mcp = _add_mcp(site, headers, auth_secret=MCP_TOKEN)
    from poc.kaggle_worker import connect as engine

    secret_file = engine.secret_path(site["path"], mcp["id"])
    assert secret_file.is_file()
    deleted = client.delete(f"/api/connect/mcp/{mcp['id']}", headers=headers)
    assert deleted.status_code == 200 and deleted.json() == {"deleted": mcp["id"]}
    assert not secret_file.exists()
    assert client.get(f"/api/connect/mcp/{mcp['id']}").status_code == 404
    assert client.delete(f"/api/connect/mcp/{mcp['id']}", headers=headers).status_code == 404

    skill = _add_skill(site, headers)
    assert client.delete(f"/api/connect/skills/{skill['id']}",
                         headers=headers).status_code == 200
    assert client.get("/api/connect/inventory").json()["skills"] == []


def test_connect_registry_corrupt_is_400_without_path(site):
    headers = signed_in(site)
    client = site["client"]
    _add_mcp(site, headers)
    registry = site["path"] / "connect" / "tools.json"
    registry.write_text("{hong-json", encoding="utf-8")
    response = client.get("/api/connect/inventory")
    assert response.status_code == 400, response.text
    assert str(site["path"]) not in response.text


# ---------------------------------------------------------- skill upload
def _skill_zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_connect_skill_upload_md_and_zip(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    md = b"---\nname: Skill Upload A3\ndescription: Mo ta A3\nversion: 1.2.3\n---\n# Skill\n\nNoi dung.\n"
    # Upload quét ngay lúc thêm trong môi trường không-scanner (ép tường
    # minh): fail-closed skill-scanner-missing trên mọi máy, không bật được.
    with monkeypatch.context() as no_scanner:
        _no_scanner_binaries(no_scanner)
        uploaded = client.post("/api/connect/skills/upload", headers=headers,
                               files={"file": ("skill.md", io.BytesIO(md), "text/markdown")})
        assert uploaded.status_code == 200, uploaded.text
        body = uploaded.json()
        assert body["tool"]["name"] == "Skill Upload A3"
        assert body["tool"]["enabled"] is False
        assert body["scan"]["verdict"] == "fail"
        assert "skill-scanner-missing" in [f["rule"] for f in body["scan"]["findings"]]
        assert client.post(f"/api/connect/skills/{body['tool']['id']}/enable",
                           headers=headers).status_code == 400

        zipped = _skill_zip({"SKILL.md": b"# Skill Zip A3\n\nNoi dung zip.\n",
                             "phu.txt": b"phu"})
        uploaded_zip = client.post("/api/connect/skills/upload", headers=headers,
                                   files={"file": ("skill.zip", io.BytesIO(zipped),
                                                   "application/zip")})
        assert uploaded_zip.status_code == 200, uploaded_zip.text
        assert uploaded_zip.json()["tool"]["name"] == "Skill Zip A3"

    # Scanner có mặt và sạch: quét lại pass của đúng cặp scanner, bật được.
    _fake_pair_scanner(monkeypatch, flagged=False)
    rescanned = client.post(f"/api/connect/skills/{body['tool']['id']}/scan", headers=headers)
    assert rescanned.status_code == 200, rescanned.text
    assert rescanned.json()["verdict"] == "pass"
    assert rescanned.json()["scanner"] == "skillshield+argus"
    assert client.post(f"/api/connect/skills/{body['tool']['id']}/enable",
                       headers=headers).status_code == 200


@pytest.mark.parametrize("filename,data", [
    ("skill.exe", b"MZ\x90\x00"),
    ("skill.txt", b"# Skill\n"),
    ("skill.md", b""),
    ("skill.md", b"   \n\n"),
    ("skill.md", b"\xff\xfe khong utf8"),
    ("skill.zip", b"khong phai zip"),
    ("skill.zip", _skill_zip({})),
    ("skill.zip", _skill_zip({"khong-co-md.txt": b"x"})),
    ("skill.zip", _skill_zip({"SKILL.md": b"  \n"})),
    ("skill.zip", _skill_zip({"../thoat.md": b"# Thoat\n", "SKILL.md": b"# Skill\n"})),
    ("skill.zip", _skill_zip({"/tuyet-doi.md": b"# X\n", "SKILL.md": b"# Skill\n"})),
])
def test_connect_skill_upload_strange_files_refused(site, filename, data):
    headers = signed_in(site)
    response = site["client"].post(
        "/api/connect/skills/upload", headers=headers,
        files={"file": (filename, io.BytesIO(data), "application/octet-stream")})
    assert response.status_code == 400, (filename, response.text)
    assert site["client"].get("/api/connect/inventory").json()["skills"] == []
    skills_dir = site["path"] / "connect" / "skills"
    leftovers = list(skills_dir.iterdir()) if skills_dir.exists() else []
    assert leftovers == [], leftovers
    assert not (site["path"] / "thoat.md").exists()


def test_connect_skill_upload_corrupt_zip_member_is_400(site):
    headers = signed_in(site)
    client = site["client"]
    # Zip có header hợp lệ nhưng dữ liệu member hỏng (CRC/deflate): 400, không 500.
    good = _skill_zip({"SKILL.md": b"# Skill Hong\n\n" + b"x" * 200})
    corrupted = bytearray(good)
    for offset in range(45, 65):
        corrupted[offset] ^= 0xFF
    response = client.post("/api/connect/skills/upload", headers=headers,
                           files={"file": ("hong.zip", io.BytesIO(bytes(corrupted)),
                                           "application/zip")})
    assert response.status_code == 400, response.text

    # Zip quá nhiều file / file quá lớn: 400.
    many = _skill_zip({f"f{i}.md": b"# x\n" for i in range(201)})
    assert client.post("/api/connect/skills/upload", headers=headers,
                       files={"file": ("nhieu.zip", io.BytesIO(many),
                                       "application/zip")}).status_code == 400
    big_md = b"# To\n\n" + b"x" * (11 * 1024 * 1024)
    assert client.post("/api/connect/skills/upload", headers=headers,
                       files={"file": ("to.md", io.BytesIO(big_md),
                                       "text/markdown")}).status_code == 400
    assert client.post("/api/connect/skills/upload", headers=headers,
                       data={}).status_code == 422


# ---------------------------------------------------------- platforms
def test_connect_platform_crud_and_key_secrecy(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    # api_url https nhưng máy chủ test là http: probe qua monkeypatch giữ nguyên
    # luật https của route mà không cần TLS thật.
    from poc.kaggle_worker.web import connect_api

    monkeypatch.setattr(connect_api, "_probe_api_url",
                        lambda url, **_k: {"ok": True, "status": 200, "ms": 3})

    created = client.post("/api/connect/platforms", headers=headers, json={
        "name": "Platform A3", "api_url": "https://api.example.test/v1",
        "api_key": PLATFORM_KEY})
    assert created.status_code == 200, created.text
    platform = created.json()
    pid = platform["id"]
    assert platform["status"] == "configured" and "api_key" not in platform
    assert PLATFORM_KEY not in created.text
    assert PLATFORM_KEY not in client.get(f"/api/connect/platforms/{pid}").text
    assert PLATFORM_KEY not in client.get("/api/connect/platforms/custom").text
    assert PLATFORM_KEY not in client.get("/api/connect/inventory").text
    assert PLATFORM_KEY not in _audit_text(site)
    key_file = site["path"] / "secrets" / f"connect_platform_{pid}"
    assert key_file.is_file() and PLATFORM_KEY not in key_file.read_text(encoding="utf-8")

    enabled = client.post(f"/api/connect/platforms/{pid}/enable", headers=headers)
    assert enabled.status_code == 200 and enabled.json()["enabled"] is True
    tested = client.post(f"/api/connect/platforms/{pid}/test", headers=headers)
    assert tested.status_code == 200 and tested.json()["ok"] is True
    assert tested.json()["url"] == "https://api.example.test/v1"
    assert PLATFORM_KEY not in tested.text
    disabled = client.post(f"/api/connect/platforms/{pid}/disable", headers=headers)
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False

    updated = client.put(f"/api/connect/platforms/{pid}", headers=headers,
                         json={"api_url": "https://api2.example.test/v2"})
    assert updated.status_code == 200 and updated.json()["status"] == "configured"
    assert key_file.is_file()

    deleted = client.delete(f"/api/connect/platforms/{pid}", headers=headers)
    assert deleted.status_code == 200 and deleted.json() == {"deleted": pid}
    assert not key_file.exists()
    assert client.get(f"/api/connect/platforms/{pid}").status_code == 404
    assert client.delete(f"/api/connect/platforms/{pid}", headers=headers).status_code == 404


@pytest.mark.parametrize("body", [
    {},
    {"name": "  ", "api_url": "https://api.example.test"},
    {"name": "A3", "api_url": "http://api.example.test"},
    {"name": "A3", "api_url": "https://"},
    {"name": "A3", "api_url": "https://user:pass@api.example.test"},
    {"name": "A3", "api_url": "https://api .example.test"},
    {"name": "A3", "api_url": "https://[::1"},
    {"name": "A3", "api_url": 123},
    {"name": "A3", "api_url": "https://api.example.test", "api_key": "   "},
    {"name": "A3", "api_url": "https://api.example.test", "api_key": 123},
    {"name": 123, "api_url": "https://api.example.test"},
])
def test_connect_platform_bad_bodies_are_400(site, body):
    headers = signed_in(site)
    response = site["client"].post("/api/connect/platforms", headers=headers, json=body)
    assert response.status_code in (400, 422), (body, response.text)
    assert site["client"].get("/api/connect/platforms/custom").json() == []


def test_connect_platform_catalogue_contract(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    from poc.kaggle_worker.web import connect_api

    monkeypatch.setattr(connect_api, "_probe_api_url",
                        lambda url, **_k: {"ok": True, "status": 200, "ms": 1})
    github = client.get("/api/connect/platforms/github")
    assert github.status_code == 200 and github.json()["id"] == "github"
    # Catalogue không sửa/xóa ở đây: 400 kể cả khi chưa có row runtime nào.
    assert client.put("/api/connect/platforms/github", headers=headers,
                      json={"name": "GitHub 2"}).status_code == 400
    assert client.delete("/api/connect/platforms/github", headers=headers).status_code == 400
    assert client.put("/api/connect/platforms/khong-co", headers=headers,
                      json={"name": "x"}).status_code == 404
    assert client.delete("/api/connect/platforms/khong-co", headers=headers).status_code == 404
    assert client.post("/api/connect/platforms/khong-co/enable",
                       headers=headers).status_code == 404
    assert client.post("/api/connect/platforms/khong-co/test",
                       headers=headers).status_code == 404

    tested = client.post("/api/connect/platforms/github/test", headers=headers)
    assert tested.status_code == 200 and tested.json()["url"] == "https://api.github.com"
    # ntfy chưa cấu hình: test → 400 có lý do.
    ntfy = client.post("/api/connect/platforms/ntfy/test", headers=headers)
    assert ntfy.status_code == 400 and "ntfy" in ntfy.json()["error"]


def test_connect_platform_probe_unreachable_is_ok_false(site):
    headers = signed_in(site)
    client = site["client"]
    created = client.post("/api/connect/platforms", headers=headers, json={
        "name": "Không tới được", "api_url": "https://127.0.0.1:1/v1"})
    assert created.status_code == 200, created.text
    tested = client.post(f"/api/connect/platforms/{created.json()['id']}/test",
                         headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is False and tested.json()["error"]


# ================================================================== SETTINGS + AUTH
def test_settings_overview_and_security_schema(site):
    signed_in(site)
    client = site["client"]
    settings = client.get("/api/settings")
    assert settings.status_code == 200, settings.text
    body = settings.json()
    assert body["ntfy"] is False
    assert set(body["gateway"]) == {"host", "port", "public_url"}
    assert body["chat_preferences"] == ["1. trả lời bằng tiếng Việt"]
    assert isinstance(body["version"], dict) and "commit" in body["version"]
    for marker in (RELAY_KEY, "KGAT_secret", PASSWORD, SECRET):
        assert marker not in settings.text

    security = client.get("/api/settings/security")
    assert security.status_code == 200
    assert security.json() == {"totp_enabled": True, "totp_rotation_pending": False,
                               "recovery_codes_left": 0}
    assert SECRET not in security.text

    notifications = client.get("/api/settings/notifications")
    assert notifications.status_code == 200
    assert notifications.json() == {"enabled": False, "near_cap_pct": 80.0}


def test_settings_password_change_contract(site):
    headers = signed_in(site)
    client = site["client"]
    # Sai re-auth (mật khẩu hoặc mã) → 403; thiếu trường → 422.
    wrong_pw = client.post("/api/auth/password", headers=headers, json={
        "current": "sai-mat-khau", "new": NEW_PASSWORD, "code": _code(site)})
    assert wrong_pw.status_code == 403, wrong_pw.text
    wrong_code = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": "000000"})
    assert wrong_code.status_code == 403
    assert client.post("/api/auth/password", headers=headers,
                       json={"current": PASSWORD}).status_code == 422
    assert client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": 123456}).status_code == 422

    # Mật khẩu mới yếu → 400 TRƯỚC khi tiêu mã 2FA: thử lại cùng mã với mật
    # khẩu đạt phải thành công (mã chưa bị đốt bởi lần 400).
    code = _code(site)
    weak = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "ngan", "code": code})
    assert weak.status_code == 400, weak.text
    changed = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": code})
    assert changed.status_code == 200, changed.text
    assert changed.json()["ok"] is True
    assert NEW_PASSWORD not in changed.text and NEW_PASSWORD not in _audit_text(site)

    # Mã vừa dùng không dùng lại được; mật khẩu cũ không còn hiệu lực.
    replay = client.post("/api/auth/password", headers=headers, json={
        "current": NEW_PASSWORD, "new": "mat-khau-khac-789", "code": code})
    assert replay.status_code == 403
    old_pw = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "mat-khau-khac-789", "code": _code(site)})
    assert old_pw.status_code == 403


def test_settings_totp_rotation_contract(site):
    headers = signed_in(site)
    client = site["client"]
    # Confirm khi chưa begin → 400. Cancel khi không có gì chờ → 200 idempotent.
    assert client.post("/api/auth/totp/confirm", headers=headers,
                       json={"code": "123456"}).status_code == 400
    cancelled = client.post("/api/auth/totp/cancel", headers=headers)
    assert cancelled.status_code == 200 and cancelled.json()["cancelled"] is False

    # Begin cần re-auth đúng.
    assert client.post("/api/auth/totp/begin", headers=headers, json={
        "password": "sai", "code": _code(site)}).status_code == 403
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    assert begun.status_code == 200, begun.text
    new_secret = begun.json()["secret"]
    assert begun.json()["uri"].startswith("otpauth://")
    assert new_secret not in _audit_text(site)
    assert client.get("/api/settings/security").json()["totp_rotation_pending"] is True
    # Secret đang chờ không bao giờ trả lại ở route đọc.
    assert new_secret not in client.get("/api/settings/security").text

    # Mã của khóa cũ không confirm được khóa mới; mã sai → 400, vẫn đang chờ.
    assert client.post("/api/auth/totp/confirm", headers=headers,
                       json={"code": _code(site)}).status_code == 400
    confirmed = client.post("/api/auth/totp/confirm", headers=headers,
                            json={"code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirmed.status_code == 200, confirmed.text
    codes = confirmed.json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert client.get("/api/settings/security").json()["recovery_codes_left"] == 10
    assert client.post("/api/auth/totp/confirm", headers=headers,
                       json={"code": "123456"}).status_code == 400
    for code_value in codes:
        assert code_value not in _audit_text(site)

    # Cancel giữa vòng: secret đã hiện không confirm được nữa.
    begun2 = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site, new_secret)})
    assert begun2.status_code == 200, begun2.text
    secret2 = begun2.json()["secret"]
    assert client.post("/api/auth/totp/cancel", headers=headers).json()["cancelled"] is True
    assert client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(secret2, site["clock"]["now"])}).status_code == 400


def test_settings_recovery_codes_contract(site):
    headers = signed_in(site)
    client = site["client"]
    for body, expected in (({}, 400), ({"password": PASSWORD}, 400),
                           ({"password": 123, "code": "123456"}, 400),
                           ({"password": PASSWORD, "code": 123456}, 400),
                           ({"password": "sai", "code": _code(site)}, 403),
                           ({"password": PASSWORD, "code": "000000"}, 403)):
        response = client.post("/api/settings/recovery-codes", headers=headers, json=body)
        assert response.status_code == expected, (body, response.text)
    bad_json = client.post("/api/settings/recovery-codes",
                           headers={**headers, "Content-Type": "application/json"},
                           content=b"{hong")
    assert bad_json.status_code == 400

    code = _code(site)
    made = client.post("/api/settings/recovery-codes", headers=headers,
                       json={"password": PASSWORD, "code": code})
    assert made.status_code == 200, made.text
    assert made.json()["count"] == 10 and len(made.json()["recovery_codes"]) == 10
    # Mã 2FA vừa tiêu không dùng lại được cho lần sinh mã tiếp theo.
    replay = client.post("/api/settings/recovery-codes", headers=headers,
                         json={"password": PASSWORD, "code": code})
    assert replay.status_code == 403
    # Mã khôi phục không thay được mã 2FA ở re-auth.
    recovery = made.json()["recovery_codes"][0]
    assert client.post("/api/settings/recovery-codes", headers=headers,
                       json={"password": PASSWORD, "code": recovery}).status_code == 403


def test_settings_notifications_contract(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/settings/ntfy/test", headers=headers).status_code == 400

    for body in ({}, {"enabled": "true"}, {"enabled": 1},
                 {"enabled": True, "la": 1},
                 {"enabled": True, "near_cap_pct": "80"},
                 {"enabled": True, "near_cap_pct": True},
                 {"enabled": True, "near_cap_pct": 101},
                 {"enabled": True, "near_cap_pct": -1},
                 {"enabled": True, "near_cap_pct": None},
                 {"enabled": True, "url": 123},
                 {"enabled": True, "url": ["https://ntfy.sh/x"]},
                 {"enabled": True, "url": "khong-phai-url"},
                 {"enabled": True, "url": "https://ntfy.sh/"},
                 {"enabled": True}):
        response = client.put("/api/settings/notifications", headers=headers, json=body)
        assert response.status_code == 400, (body, response.text)

    enabled = client.put("/api/settings/notifications", headers=headers,
                         json={"enabled": True, "url": NTFY_URL, "near_cap_pct": 0})
    assert enabled.status_code == 200, enabled.text
    assert enabled.json() == {"enabled": True, "near_cap_pct": 0.0,
                              "backup": enabled.json()["backup"]}
    assert NTFY_TOPIC not in enabled.text and NTFY_TOPIC not in _audit_text(site)
    status = client.get("/api/settings/notifications").json()
    assert status == {"enabled": True, "near_cap_pct": 0.0}
    assert NTFY_TOPIC not in client.get("/api/settings/notifications").text
    assert client.get("/api/settings").json()["ntfy"] is True

    # Lưu ngưỡng mới không gửi URL: dùng lại URL đã niêm phong.
    resaved = client.put("/api/settings/notifications", headers=headers,
                         json={"enabled": True, "near_cap_pct": 55})
    assert resaved.status_code == 200 and resaved.json()["near_cap_pct"] == 55.0
    # url sai kiểu khi đã có URL lưu: 400, không lặng lẽ dùng lại URL cũ.
    assert client.put("/api/settings/notifications", headers=headers,
                      json={"enabled": True, "url": 123}).status_code == 400
    assert client.put("/api/settings/notifications", headers=headers,
                      json={"enabled": True, "url": ["https://ntfy.sh/x"]}).status_code == 400

    disabled = client.put("/api/settings/notifications", headers=headers,
                          json={"enabled": False})
    assert disabled.status_code == 200 and disabled.json()["enabled"] is False
    assert client.get("/api/settings/notifications").json() == {
        "enabled": False, "near_cap_pct": 55.0}
    assert client.post("/api/settings/ntfy/test", headers=headers).status_code == 400


def test_settings_ntfy_test_unreachable_is_502(site, monkeypatch):
    headers = signed_in(site)
    client = site["client"]
    assert client.put("/api/settings/notifications", headers=headers,
                      json={"enabled": True, "url": NTFY_URL}).status_code == 200

    from poc.kaggle_worker import notify

    def boom(*_a, **_k):
        raise OSError("connection refused")

    monkeypatch.setattr(notify, "send", boom)
    failed = client.post("/api/settings/ntfy/test", headers=headers)
    assert failed.status_code == 502, failed.text
    assert NTFY_TOPIC not in failed.text

    monkeypatch.setattr(notify, "send", lambda *_a, **_k: None)
    sent = client.post("/api/settings/ntfy/test", headers=headers)
    assert sent.status_code == 200 and sent.json() == {"sent": True}


def test_settings_backup_is_redacted(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.put("/api/settings/notifications", headers=headers,
                      json={"enabled": True, "url": NTFY_URL}).status_code == 200
    backup = client.get("/api/settings/backup")
    assert backup.status_code == 200, backup.text
    assert "attachment" in backup.headers["content-disposition"]
    payload = backup.json()
    assert payload["notify"] == {"configured": True, "near_cap_pct": 80.0}
    relay = next(p for p in payload["providers"] if p["id"] == "a3-relay")
    assert relay["secrets"] == {"api_key": "<reference-redacted>"}
    for marker in (RELAY_KEY, "KGAT_secret", NTFY_TOPIC, PASSWORD, SECRET,
                   "api_key_a3-relay", "worker_token_kaggle-han"):
        assert marker not in backup.text, marker


def test_settings_limits_contract(site):
    headers = signed_in(site)
    client = site["client"]
    listed = client.get("/api/settings/limits")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    rows = {r["id"]: r for r in body["providers"]}
    assert rows["a3-relay"]["relay"] is True and rows["a3-relay"]["daily_usd"] == 5.0
    assert rows["kaggle-han"]["kaggle"] is True
    assert rows["kaggle-han"]["kaggle_quota_hours"] == 30.0
    assert body["system"] == {"daily_usd": None, "monthly_usd": None,
                              "kaggle_quota_hours": None, "warn_pct": 80.0, "corrupt": False}
    assert body["progress"]["spend_month_usd"] == 0.0
    assert body["progress"]["at_warn"] is False

    for body_bad in ({}, {"providers": []}, {"providers": "x"}, {"la": 1},
                     {"system": []}, {"providers": [{"id": "khong-co"}]},
                     {"providers": [{"id": 123}]},
                     {"providers": [{"id": "a3-relay", "la": 1}]},
                     {"providers": [{"id": "kaggle-han", "daily_usd": 5}]},
                     {"providers": [{"id": "a3-relay", "kaggle_quota_hours": 10}]},
                     {"providers": [{"id": "a3-relay", "daily_usd": -1}]},
                     {"providers": [{"id": "a3-relay", "daily_usd": "5"}]},
                     {"providers": [{"id": "a3-relay", "daily_usd": True}]},
                     {"providers": [{"id": "kaggle-han", "kaggle_quota_hours": 0}]},
                     {"providers": [{"id": "kaggle-han", "kaggle_quota_hours": 169}]},
                     {"providers": [{"id": "kaggle-han", "kaggle_quota_hours": None}]},
                     {"system": {"la": 1}}, {"system": {"daily_usd": -5}},
                     {"system": {"warn_pct": 101}}, {"system": {"kaggle_quota_hours": 0}}):
        response = client.put("/api/settings/limits", headers=headers, json=body_bad)
        assert response.status_code == 400, (body_bad, response.text)

    updated = client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a3-relay", "daily_usd": 9, "monthly_usd": None},
                      {"id": "kaggle-han", "kaggle_quota_hours": 45}],
        "system": {"monthly_usd": 100, "warn_pct": 0}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["system"]["monthly_usd"] == 100.0
    assert updated.json()["system"]["warn_pct"] == 0.0
    rows = {r["id"]: r for r in client.get("/api/settings/limits").json()["providers"]}
    assert rows["a3-relay"]["daily_usd"] == 9.0 and rows["a3-relay"]["monthly_usd"] is None
    assert rows["kaggle-han"]["kaggle_quota_hours"] == 45.0
    # warn_pct=0 với chi 0: không cảnh báo (chưa chi gì).
    progress = client.get("/api/settings/limits").json()["progress"]
    assert progress["at_warn"] is False

    # system rỗng = không đổi gì, vẫn 200; warn_pct null = về mặc định 80.
    noop = client.put("/api/settings/limits", headers=headers, json={"system": {}})
    assert noop.status_code == 200
    reset = client.put("/api/settings/limits", headers=headers,
                       json={"system": {"warn_pct": None}})
    assert reset.json()["system"]["warn_pct"] == 80.0

    # File system hỏng: GET đọc mặc định + corrupt=true; lưu sửa lại được.
    (site["path"] / "settings-limits.json").write_text("{hong", encoding="utf-8")
    corrupt = client.get("/api/settings/limits").json()
    assert corrupt["system"]["corrupt"] is True and corrupt["system"]["warn_pct"] == 80.0
    repaired = client.put("/api/settings/limits", headers=headers,
                          json={"system": {"daily_usd": 3}})
    assert repaired.status_code == 200 and repaired.json()["system"]["corrupt"] is False


def test_needs_decision_near_cap_zero_warns_only_with_spend():
    """near_cap_pct=0 hợp lệ đầu-cuối: cảnh báo khi đã chi >0, không cảnh báo
    khi chi = 0 (ngưỡng 0 = cảnh báo ngay khi có chi)."""
    from poc.kaggle_worker.needs_decision import scan_needs_decision

    class Ledger:
        def __init__(self, amount):
            self.amount = amount

        def spent(self, _worker, _now):
            return (self.amount, self.amount)

    caps = {"w1": {"daily_usd": 10.0, "monthly_usd": 100.0}}

    class Store:
        def list_tasks(self):
            return []

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        quiet = scan_needs_decision(Store(), None, Path(tmp), Ledger(0.0),
                                    near_cap_pct=0, caps=caps)
        assert [i for i in quiet if i["kind"] == "quota_near"] == []
        warned = scan_needs_decision(Store(), None, Path(tmp), Ledger(0.5),
                                     near_cap_pct=0, caps=caps)
        assert [i for i in warned if i["kind"] == "quota_near"]


# ================================================================== OVERVIEW
def test_overview_root_schema_and_secret_free(site):
    signed_in(site)
    client = site["client"]
    overview = client.get("/api/overview")
    assert overview.status_code == 200, overview.text
    body = overview.json()
    assert body["gateway_up"] is True and body["gateway_reachable"] is True
    # Gateway giả chỉ nạp kaggle-han: relay bật trong config mà gateway chưa
    # nạp → restart_needed đúng nghĩa pending.
    assert body["restart_needed"] is True
    assert body["queued_jobs"] == 2 and body["running_jobs"] == 1
    assert isinstance(body["queued_jobs"], int) and isinstance(body["running_jobs"], int)
    assert body["tasks"]["counts"] == {"LEASED": 1, "COMPLETED": 1}
    assert len(body["tasks"]["recent"]) == 2
    assert body["spend"]["today_usd"] == 0.0 and body["spend"]["month_usd"] == 0.0
    assert body["gpu_quota"] is None
    worker_ids = {w["id"] for w in body["workers"]}
    assert worker_ids == {"kaggle-han", "a3-relay"}
    for marker in (RELAY_KEY, "KGAT_secret", "secrets/", PASSWORD, SECRET):
        assert marker not in overview.text, marker


def test_overview_degrades_on_gateway_and_task_failures(site):
    signed_in(site)
    client = site["client"]
    site["gateway"].down = True
    overview = client.get("/api/overview")
    assert overview.status_code == 200 and overview.json()["gateway_up"] is False
    assert overview.json()["queued_jobs"] == 0
    site["gateway"].down = False

    # list_tasks lỗi: overview suy giảm như /cards (200, tasks rỗng), không 500.
    site["ops"].list_tasks_error = RuntimeError("scheduler hỏng")
    overview = client.get("/api/overview")
    assert overview.status_code == 200, overview.text
    assert overview.json()["tasks"] == {"counts": {}, "recent": []}
    site["ops"].list_tasks_error = None

    # Hàng task lạ hình dạng không làm sập đếm.
    site["ops"].tasks = [{"task_id": "x", "state": "QUEUED"}, "rac", {"task_id": "y"}, 42]
    overview = client.get("/api/overview")
    assert overview.status_code == 200, overview.text
    assert overview.json()["tasks"]["counts"] == {"QUEUED": 1}
    cards = client.get("/api/overview/cards")
    assert cards.status_code == 200 and cards.json()["queued_tasks"] == 1


def test_overview_cards_and_gpu_quota_schema(site):
    signed_in(site)
    client = site["client"]
    cards = client.get("/api/overview/cards")
    assert cards.status_code == 200, cards.text
    body = cards.json()
    assert body["running_tasks"] == 1 and body["queued_tasks"] == 0
    assert body["spend_today_usd"] == 0.0 and body["spend_month_usd"] == 0.0
    assert body["pending_approval"] == 0 and body["note"] is None

    quota = client.get("/api/overview/gpu-quota")
    assert quota.status_code == 200, quota.text
    qbody = quota.json()
    assert qbody["window_seconds"] == 7 * 86400
    assert qbody["total_seconds"] == 108000.0
    assert qbody["used_seconds"] == 0.0 and qbody["remaining_seconds"] == 108000.0
    assert qbody["kaggle_cli"] is None and qbody["note"]
    assert [w["worker_id"] for w in qbody["workers"]] == ["kaggle-han"]
    for marker in (RELAY_KEY, "KGAT_secret", "secrets/"):
        assert marker not in quota.text and marker not in cards.text

    # Anh em: schema cơ bản + limit kẹp.
    brands = client.get("/api/overview/spend-by-brand").json()
    assert isinstance(brands["brands"], list) and brands["brands"]
    assert all(set(b) == {"brand", "today_usd", "month_usd", "workers"}
               for b in brands["brands"])
    recent = client.get("/api/overview/recent-tasks", params={"limit": -3}).json()
    assert len(recent["tasks"]) == 1
    assert client.get("/api/overview/recent-tasks",
                      params={"limit": "abc"}).status_code == 422
    events = client.get("/api/overview/recent-events", params={"limit": 999}).json()
    assert isinstance(events["events"], list)
    summary = client.get("/api/overview/summary")
    assert summary.status_code == 200
    assert summary.json()["cards"]["running_tasks"] == 1
    assert summary.json()["gpu_quota"]["total_seconds"] == 108000.0


def test_overview_config_corrupt_degrades(site):
    signed_in(site)
    client = site["client"]
    site["config"].write_text("{hong-json", encoding="utf-8")
    cards = client.get("/api/overview/cards")
    assert cards.status_code == 200, cards.text
    assert isinstance(cards.json()["running_tasks"], int)
    quota = client.get("/api/overview/gpu-quota")
    assert quota.status_code == 200, quota.text
    assert quota.json()["total_seconds"] is None and quota.json()["note"]
    brands = client.get("/api/overview/spend-by-brand")
    assert brands.status_code == 200 and brands.json()["note"]
    # /api/overview gốc: config hỏng là lỗi cấu hình chủ sửa được → 400 rõ ràng.
    root = client.get("/api/overview")
    assert root.status_code == 400 and root.json()["error"]


# ================================================================== SECRET SWEEP
def test_a3_no_secret_leaks_across_scope(site):
    """Một lượt đi qua mọi nhóm: không marker bí mật nào xuất hiện trong bất kỳ
    response hay audit nào (trừ các ngoại lệ đã ghi: TOTP secret lúc begin,
    recovery codes lúc sinh — kiểm riêng ở test settings)."""
    headers = signed_in(site)
    client = site["client"]
    env = _make_github_env(site, headers, name="quet-bi-mat", repo_name="repo-quet")
    assert client.post(f"/api/environments/{env['id']}/pat", headers=headers,
                       json={"pat": PAT}).status_code == 200
    mcp = _add_mcp(site, headers, auth_secret=MCP_TOKEN)
    assert client.post("/api/connect/platforms", headers=headers, json={
        "name": "Quét", "api_url": "https://api.example.test",
        "api_key": PLATFORM_KEY}).status_code == 200
    assert client.put("/api/settings/notifications", headers=headers,
                      json={"enabled": True, "url": NTFY_URL}).status_code == 200
    _upload_doc(site, headers)
    _tree_upload(site, headers)
    _create_session(site, headers)

    markers = (PAT, MCP_TOKEN, PLATFORM_KEY, RELAY_KEY, "KGAT_secret", NTFY_TOPIC,
               PASSWORD, SECRET, "w" * 32)
    paths = ["/api/environments", f"/api/environments/{env['id']}",
             f"/api/environments/{env['id']}/context", "/api/chat/sessions",
             "/api/knowledge", "/api/knowledge-tree", "/api/knowledge-tree/chunks",
             "/api/knowledge-tree/lessons/pending", "/api/connect/inventory",
             "/api/connect/platforms", "/api/connect/platforms/custom",
             f"/api/connect/mcp/{mcp['id']}", "/api/settings", "/api/settings/security",
             "/api/settings/notifications", "/api/settings/backup", "/api/settings/limits",
             "/api/overview", "/api/overview/cards", "/api/overview/gpu-quota",
             "/api/overview/summary", "/api/overview/office", "/api/audit"]
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)
        for marker in markers:
            assert marker not in response.text, (path, marker)
    audit_text = _audit_text(site)
    for marker in markers:
        assert marker not in audit_text, marker
