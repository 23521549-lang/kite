"""Pha 4 — UNIT lane U8: tấn công Môi trường + Kiến thức (store/chunk/dedup).

Mỗi test là một đòn tấn công trong nhiệm vụ lane: trùng tên khác hoa thường,
xóa env còn task QUEUED/LEASED (đúng số đếm), clone http://, PAT rò trong
lỗi/response, pull không fast-forward, chunk file không heading/rỗng/5MB,
dedup biên 0.79/0.80/0.81, bài học chờ duyệt không vào RAG, sửa file đã
duyệt → re-chunk. Chạy trên SQLite thật + git thật trong tmp_path; không
đụng deploy.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest
import sqlalchemy.exc

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import github_env  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import environments_api  # noqa: E402
from poc.kaggle_worker.web import environments_store as envs  # noqa: E402
from poc.kaggle_worker.web import knowledge_api  # noqa: E402
from poc.kaggle_worker.web import knowledge_store as ks  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

NOW = 1_795_400_000.0
PAT_CANARY = "CANARY-PAT-u8-9f27d1"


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


def commit_file(path: Path, name: str, text: str, message: str) -> str:
    (path / name).write_text(text, encoding="utf-8")
    git("add", ".", path=path)
    git("commit", "-qm", message, path=path)
    return git("rev-parse", "HEAD", path=path).stdout.strip()


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def state_dir(tmp_path):
    return tmp_path / "state"


@pytest.fixture
def store(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    instance = Store(connect(sqlite_url(state_dir / "web.sqlite3")))
    instance.migrate()
    envs.ensure_environments_schema(instance.engine)
    return instance


class FakeScheduler:
    def __init__(self, sessions=None, tasks=None):
        self._sessions = list(sessions or [])
        self._tasks = list(tasks or [])

    def list_chat_sessions(self, *, status=None, environment_id=None):
        rows = self._sessions
        if status is not None:
            rows = [s for s in rows if s.get("status") == status]
        if environment_id is not None:
            rows = [s for s in rows if s.get("environment_id") == environment_id]
        return rows

    def list_tasks(self):
        return list(self._tasks)


class FakeOps:
    def __init__(self, tmp_path: Path):
        self.allowed_roots = [tmp_path]
        self._db_path = tmp_path / "scheduler.sqlite3"

    def _store(self):
        return SQLiteSchedulerStore(self._db_path)

    async def repo_status(self, repo):
        if "outside" in repo:
            raise KiteToolError(f"{repo} nằm ngoài các thư mục được phép")
        path = Path(repo)
        if (path / ".git").is_dir():
            status = git("status", "--short", path=path, check=False).stdout.strip()
            return {"repo": str(path),
                    "branch": git("rev-parse", "--abbrev-ref", "HEAD", path=path).stdout.strip(),
                    "head": git("rev-parse", "HEAD", path=path).stdout.strip(),
                    "changes": status or "(không có thay đổi)", "diff_stat": "",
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
    web_store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    web_store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    ops = FakeOps(tmp_path)
    ctx = WebContext(config_path, web_store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05)

    def auth(request):
        return SimpleNamespace(user=SimpleNamespace(username="han"), ip="127.0.0.1")

    def audit(session, action, target="", ok=True, detail=None):
        ctx.store.audit(session.user.username, session.ip, action, target, ok, detail)

    app = FastAPI()

    @app.exception_handler(KiteToolError)
    async def tool_error(_request, exc):
        return JSONResponse({"error": str(exc)}, status_code=400)

    app.include_router(environments_api.create_router(ctx, auth, audit))
    return {"client": TestClient(app), "ctx": ctx, "store": web_store, "ops": ops,
            "path": tmp_path, "sealer": sealer}


# ============================================================ ENV: trùng tên
def test_u8_trung_ten_khac_hoa_thuong_store_bi_chan(store, state_dir):
    envs.register_pending_environment(store, name="Praxon", url="https://github.com/x/p",
                                      state_dir=state_dir)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        envs.register_pending_environment(store, name="praxon", url="https://github.com/x/q",
                                          state_dir=state_dir)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        envs.register_pending_environment(store, name="PRAXON", url="https://github.com/x/q",
                                          state_dir=state_dir)
    assert [r["name"] for r in envs.list_environment_rows(store)] == ["Praxon"]


def test_u8_ten_default_duoc_giu_cho_moi_truong_builtin(store, state_dir):
    for name in ("Default", "default", "DEFAULT"):
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            envs.register_pending_environment(store, name=name, url="https://github.com/x/p",
                                              state_dir=state_dir)
    assert envs.list_environment_rows(store) == []


def test_u8_trung_ten_khac_hoa_thuong_api_409(site, tmp_path):
    repo = tmp_path / "repo-a"
    make_repo(repo)
    first = site["client"].post("/api/environments",
                                json={"name": "MyRepo", "path": str(repo)})
    assert first.status_code == 200, first.text
    dup = site["client"].post("/api/environments",
                              json={"name": "myrepo", "path": str(repo)})
    assert dup.status_code == 409, dup.text
    reserved = site["client"].post("/api/environments",
                                   json={"name": "default", "path": str(repo)})
    assert reserved.status_code == 409, reserved.text


def test_u8_ten_cham_va_hai_cham_bi_tu_choi(site, tmp_path):
    repo = tmp_path / "repo-b"
    make_repo(repo)
    for name in (".", ".."):
        resp = site["client"].post("/api/environments",
                                   json={"name": name, "path": str(repo)})
        assert resp.status_code == 400, (name, resp.text)


# ============================================================ ENV: xóa + guard
def test_u8_xoa_env_con_task_queued_leased_409_dung_so_dem(store, state_dir):
    repo_id = store.add_repo("busy", "/tmp/busy", "https://github.com/x/busy")
    env_id = str(repo_id)
    sched = FakeScheduler(
        sessions=[{"status": "active", "environment_id": env_id},
                  {"status": "active", "environment_id": env_id},
                  {"status": "archived", "environment_id": env_id},
                  {"status": "active", "environment_id": "999"}],
        tasks=[{"environment_id": env_id, "state": "QUEUED"},
               {"environment_id": env_id, "state": "QUEUED"},
               {"environment_id": env_id, "state": "LEASED"},
               {"environment_id": env_id, "state": "COMPLETED"},
               {"environment_id": env_id, "state": "FAILED"},
               {"environment_id": env_id, "state": "CANCELLED"},
               {"environment_id": "999", "state": "QUEUED"},
               {"environment_id": "999", "state": "LEASED"}])
    plan = envs.plan_environment_delete(store, repo_id, state_dir, sched)
    assert plan["active_sessions"] == 2
    assert plan["busy_tasks"] == 3
    assert any("2 session" in r for r in plan["blocked_reasons"])
    assert any("3 task" in r for r in plan["blocked_reasons"])
    with pytest.raises(envs.EnvironmentDeleteBlocked):
        envs.execute_environment_delete(store, repo_id, state_dir, sched)
    assert envs.environment_row(store, repo_id) is not None  # hàng còn nguyên
    # Hết việc đang chạy → xóa được.
    done = envs.execute_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert done["name"] == "busy"
    assert envs.environment_row(store, repo_id) is None


def test_u8_xoa_env_dang_pending_clone_bi_chan(store, state_dir):
    row = envs.register_pending_environment(store, name="cloning",
                                            url="https://github.com/x/c",
                                            state_dir=state_dir)
    assert row["status"] == "pending"
    with pytest.raises(envs.EnvironmentDeleteBlocked) as excinfo:
        envs.execute_environment_delete(store, int(row["id"]), state_dir, FakeScheduler())
    assert any("pending" in r or "clone" in r for r in excinfo.value.reasons)
    assert envs.environment_row(store, int(row["id"])) is not None


def test_u8_xoa_env_api_409_kem_so_dem(site, tmp_path):
    repo = tmp_path / "repo-c"
    make_repo(repo)
    created = site["client"].post("/api/environments",
                                  json={"name": "guarded", "path": str(repo)})
    env_id = created.json()["id"]
    with site["ops"]._store() as sched:
        sched.create_chat_session("s-u8", "oc-1", env_id)
    resp = site["client"].delete(f"/api/environments/{env_id}")
    assert resp.status_code == 409, resp.text
    assert "1 session" in resp.text


# ============================================================ ENV: http + credential trong URL
def test_u8_clone_http_bi_tu_choi_moi_duong(site, tmp_path):
    plain = site["client"].post("/api/environments",
                                json={"name": "httpplain", "url": "http://github.com/x/y"})
    assert plain.status_code == 400, plain.text
    with_pat = site["client"].post(
        "/api/environments",
        json={"name": "httppat", "url": "http://github.com/x/y", "pat": PAT_CANARY})
    assert with_pat.status_code == 400, with_pat.text
    assert PAT_CANARY not in with_pat.text
    assert site["store"].repo_rows() == []
    with pytest.raises(github_env.GitHubEnvError):
        github_env.clone_with_pat("http://github.com/x/y", tmp_path / "d",
                                  tmp_path / "no-pat")


def test_u8_tao_local_url_nhung_credential_bi_tu_choi(site, tmp_path):
    repo = tmp_path / "repo-d"
    make_repo(repo)
    resp = site["client"].post(
        "/api/environments",
        json={"name": "leaky", "path": str(repo),
              "url": f"https://user:{PAT_CANARY}@github.com/x/y"})
    assert resp.status_code == 400, resp.text
    assert PAT_CANARY not in resp.text
    garbage = site["client"].post(
        "/api/environments",
        json={"name": "garbage", "path": str(repo), "url": "khong-phai-url"})
    assert garbage.status_code == 400, garbage.text
    assert site["store"].repo_rows() == []


def test_u8_card_khong_lo_credential_trong_url_cu(site, tmp_path):
    # Hàng cũ (ghi trước khi có cổng kiểm URL) vẫn không được rò credential qua card.
    repo = tmp_path / "repo-e"
    make_repo(repo)
    site["store"].add_repo("legacy", str(repo), f"https://user:{PAT_CANARY}@github.com/x/y")
    listed = site["client"].get("/api/environments")
    assert listed.status_code == 200
    assert PAT_CANARY not in listed.text
    card = [e for e in listed.json()["environments"] if e["name"] == "legacy"][0]
    assert card["url"] == "https://github.com/x/y"


# ============================================================ ENV: PAT không rò
def _stub_git(tmp_path: Path, monkeypatch, script: str) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "git"
    stub.write_text(script)
    stub.chmod(0o755)
    log = tmp_path / "stub.log"
    log.write_text("")
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("KITE_STUB_LOG", str(log))
    return log


_STUB_GIT_FAIL_CLONE = """#!/bin/sh
echo "ARGV:$*" >> "$KITE_STUB_LOG"
echo "fatal: unable to access 'https://github.com/acme/demo.git/': The requested URL returned error: 403" >&2
exit 128
"""


def test_u8_clone_loi_khong_lo_pat_trong_exception(tmp_path, monkeypatch):
    log = _stub_git(tmp_path, monkeypatch, _STUB_GIT_FAIL_CLONE)
    pat = tmp_path / "github_pat_1"
    pat.write_text(PAT_CANARY + "\n")
    with pytest.raises(github_env.GitHubEnvError) as excinfo:
        github_env.clone_with_pat("https://github.com/acme/demo.git", tmp_path / "demo", pat)
    assert PAT_CANARY not in str(excinfo.value)
    assert PAT_CANARY not in log.read_text()


def test_u8_pat_khong_lo_qua_api_tao_va_doc(site, tmp_path):
    src = tmp_path / "src-repo"
    make_repo(src)
    created = site["client"].post(
        "/api/environments",
        json={"name": "patleak", "url": f"file://{src}", "pat": PAT_CANARY})
    # file:// + PAT: clone_with_pat chỉ nhận https → 400, và PAT không rò trong response.
    assert created.status_code == 400, created.text
    assert PAT_CANARY not in created.text
    assert site["store"].repo_rows() == []
    # Đường PAT hợp lệ (https, stub qua monkeypatch của test khác) đã có test khóa;
    # ở đây kiểm response đặt PAT + danh sách không chứa PAT.
    repo = tmp_path / "repo-f"
    make_repo(repo)
    env_id = site["client"].post(
        "/api/environments",
        json={"name": "patok", "path": str(repo), "url": "https://github.com/x/y"}
    ).json()["id"]
    set_resp = site["client"].post(f"/api/environments/{env_id}/pat",
                                   json={"pat": PAT_CANARY})
    assert set_resp.status_code == 200 and PAT_CANARY not in set_resp.text
    listed = site["client"].get("/api/environments")
    assert PAT_CANARY not in listed.text
    detail = site["client"].get(f"/api/environments/{env_id}")
    assert PAT_CANARY not in detail.text


# ============================================================ ENV: pull
def test_u8_pull_khong_fast_forward_loi_ro_khong_mat_du_lieu(tmp_path):
    origin = tmp_path / "origin"
    make_repo(origin)
    clone = tmp_path / "clone"
    git("clone", "-q", f"file://{origin}", str(clone))
    git("config", "user.email", "t@t", path=clone)
    git("config", "user.name", "t", path=clone)
    local_head = commit_file(clone, "local.txt", "local\n", "local commit")
    commit_file(origin, "remote.txt", "remote\n", "remote commit")
    with pytest.raises(Exception) as excinfo:
        environments_api._plain_pull(str(clone))
    assert getattr(excinfo.value, "status_code", None) == 400
    # HEAD + commit local + working tree còn nguyên.
    assert git("rev-parse", "HEAD", path=clone).stdout.strip() == local_head
    assert (clone / "local.txt").read_text() == "local\n"
    assert git("status", "--short", path=clone).stdout.strip() == ""


def test_u8_pull_with_pat_tu_choi_origin_khong_https(tmp_path):
    repo = tmp_path / "repo-g"
    make_repo(repo)
    pat = tmp_path / "github_pat_2"
    pat.write_text(PAT_CANARY + "\n")
    git("remote", "add", "origin", "http://github.com/x/y.git", path=repo)
    with pytest.raises(github_env.GitHubEnvError) as excinfo:
        github_env.pull_with_pat(repo, pat)
    # Bị từ chối ở cổng https TRƯỚC khi pull (không phải lỗi mạng tình cờ):
    assert "https" in str(excinfo.value)
    assert PAT_CANARY not in str(excinfo.value)
    git("remote", "set-url", "origin", "git@github.com:x/y.git", path=repo)
    with pytest.raises(github_env.GitHubEnvError) as excinfo:
        github_env.pull_with_pat(repo, pat)
    assert "https" in str(excinfo.value)
    git("remote", "remove", "origin", path=repo)
    with pytest.raises(github_env.GitHubEnvError):
        github_env.pull_with_pat(repo, pat)


_STUB_GIT_NONFF = """#!/bin/sh
echo "ARGV:$*" >> "$KITE_STUB_LOG"
case "$*" in
*remote*get-url*) echo "https://github.com/acme/demo.git" ;;
*rev-parse*HEAD*) echo 1111111111111111111111111111111111111111 ;;
*pull*) echo "fatal: Not possible to fast-forward, aborting." >&2; exit 1 ;;
esac
exit 0
"""


def test_u8_pull_with_pat_nonff_loi_ro_khong_lo_pat(tmp_path, monkeypatch):
    log = _stub_git(tmp_path, monkeypatch, _STUB_GIT_NONFF)
    repo = tmp_path / "repo-h"
    repo.mkdir()
    pat = tmp_path / "github_pat_3"
    pat.write_text(PAT_CANARY + "\n")
    with pytest.raises(github_env.GitHubEnvError) as excinfo:
        github_env.pull_with_pat(repo, pat)
    # Bất biến gốc: lỗi non-fast-forward phải rõ nguyên nhân cho người dùng
    # (repo trên máy đã lệch khỏi bản trên GitHub nên không đồng bộ tự động
    # được) và không lộ PAT. Không ghim chuỗi tiếng Anh "fast-forward" của
    # git thô: thông điệp sản phẩm cố ý dịch loại lỗi này sang tiếng Việt
    # (git_failure_message giữ stderr thô ở log máy, không đưa ra UI), nên
    # khẳng định theo ngữ nghĩa lệch/không-đồng-bộ + không có stderr thô.
    message = str(excinfo.value)
    assert "lệch" in message and "không đồng bộ" in message
    assert "fatal" not in message.lower()
    assert PAT_CANARY not in message
    assert PAT_CANARY not in log.read_text()


def test_u8_plain_pull_tu_choi_origin_http(tmp_path):
    origin = tmp_path / "origin2"
    make_repo(origin)
    clone = tmp_path / "clone2"
    git("clone", "-q", f"file://{origin}", str(clone))
    git("remote", "set-url", "origin", "http://github.com/x/y.git", path=clone)
    with pytest.raises(Exception) as excinfo:
        environments_api._plain_pull(str(clone))
    assert getattr(excinfo.value, "status_code", None) == 400
    # Từ chối vì scheme http ở cổng kiểm origin, không phải lỗi mạng:
    assert "http" in str(getattr(excinfo.value, "detail", "")).lower()


# ============================================================ ENV: clone hỏng rollback
def test_u8_clone_hong_rollback_sach_ke_ca_branch_sai(site, tmp_path):
    src = tmp_path / "src2"
    make_repo(src)
    bad_branch = site["client"].post(
        "/api/environments",
        json={"name": "badbranch", "url": f"file://{src}", "branch": "khong-co-branch-nay"})
    assert bad_branch.status_code == 400, bad_branch.text
    assert site["store"].repo_rows() == []
    envs_dir = site["ctx"].state_dir / "envs"
    leftovers = list(envs_dir.iterdir()) if envs_dir.is_dir() else []
    assert leftovers == []
    secrets = site["ctx"].state_dir / "secrets"
    assert not list(secrets.glob("github_pat_*"))


# ============================================================ ENV: migration v3
def test_u8_migration_v3_rollback_va_ap_lai_khong_mat_hang(tmp_path):
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    web = Store(engine)
    web.migrate()
    repo_id = web.add_repo("keepme", "/tmp/keepme", "https://github.com/x/k")
    assert envs.apply_environments_migration(engine) == 3
    assert envs.rollback_environments_migration(engine) == 2
    row = envs.environment_row(web, repo_id)
    assert row["name"] == "keepme" and row["status"] == "ready"
    assert envs.apply_environments_migration(engine) == 3
    assert envs.environment_row(web, repo_id)["name"] == "keepme"


# ============================================================ KNOWLEDGE: fixtures
def _kstore(tmp_path: Path, now: float = 1_700_000_000.0):
    clock = [now]
    engine = connect(sqlite_url(tmp_path / "web.sqlite3"))
    store = ks.KnowledgeStore(engine, clock=lambda: clock[0])
    assert store.migrate() == ks.KNOWLEDGE_SCHEMA_VERSION
    store._advance = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    return store, tmp_path / "kite", clock


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _lesson(store, root: Path, repo: str, name: str, text: str, *, approve: bool = True) -> dict:
    rel = f"Bài học/{repo}/{name}.md"
    _write(root, rel, text)
    row = store.register_file(root, rel)
    if approve:
        row = store.approve(row["id"])
    return row


# ============================================================ KNOWLEDGE: chunk
def test_u8_chunk_khong_heading_rong_va_chi_heading():
    assert ks.chunk_markdown("") == []
    assert ks.chunk_markdown("  \n\n\t\n") == []
    no_heading = ks.chunk_markdown("Đoạn một.\n\nĐoạn hai.\n")
    assert len(no_heading) == 1 and no_heading[0].heading_level == 0
    assert "Đoạn một" in no_heading[0].text and "Đoạn hai" in no_heading[0].text
    # Chỉ có H3: không mở chunk mới, nằm trong chunk mở đầu.
    h3_only = ks.chunk_markdown("### Chi tiết\n\nNội dung.\n")
    assert len(h3_only) == 1 and h3_only[0].heading_level == 0
    # File chỉ có heading: một chunk mang heading đó, không mất chữ.
    heading_only = ks.chunk_markdown("# Chỉ tiêu đề\n")
    assert len(heading_only) == 1 and heading_only[0].heading == "Chỉ tiêu đề"


def test_u8_chunk_5mb_mot_doan_van_khong_vuot_tran_khong_mat_chu():
    markers = [f"MARKER{i:05d}" for i in range(200)]
    paragraph = " ".join(f"{m} " + "x" * 24000 for m in markers)  # ~4.8MB, không đoạn văn
    assert len(paragraph) > 4_500_000
    chunks = ks.chunk_markdown("# Lớn\n\n" + paragraph + "\n")
    assert len(chunks) > 1
    assert all(len(c.text) <= ks.MAX_CHUNK_CHARS for c in chunks)
    joined = "\n".join(c.text for c in chunks)
    assert all(m in joined for m in markers)


def test_u8_chunk_5mb_nhieu_doan_qua_store(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    body = "\n\n".join(f"Đoạn {i} " + "y" * 500 for i in range(10_000))  # ~5MB
    rel = "Kiến thức/lon/file-lon.md"
    _write(root, rel, "# File lớn\n\n" + body + "\n")
    row = store.register_file(root, rel)
    chunks = store.list_chunks(row["id"])
    assert row["chunk_count"] == len(chunks) > 100
    assert all(len(c["text"]) <= ks.MAX_CHUNK_CHARS for c in chunks)
    assert "Đoạn 9999" in chunks[-1]["text"]


def test_u8_chunk_heading_trong_code_fence_khong_cat():
    md = ("# Hướng dẫn\n\nChạy lệnh:\n\n```bash\n# cài đặt gói\npip install x\n```\n\n"
          "Xong.\n\n## Phần hai\n\nNội dung hai.\n")
    chunks = ks.chunk_markdown(md)
    assert [(c.heading, c.heading_level) for c in chunks] == [("Hướng dẫn", 1), ("Phần hai", 2)]
    assert "# cài đặt gói" in chunks[0].text and "Xong." in chunks[0].text
    sections = knowledge_api.split_by_heading(md)
    assert [s["heading"] for s in sections] == ["Hướng dẫn", "Phần hai"]


# ============================================================ KNOWLEDGE: dedup biên
def _words(prefix: str, start: int, count: int) -> str:
    return " ".join(f"{prefix}{i}" for i in range(start, start + count))


def test_u8_dedup_bien_079_080_081():
    full = _words("w", 0, 100)
    assert ks.similarity(full, _words("w", 0, 79)) == pytest.approx(0.79)
    assert ks.similarity(full, _words("w", 0, 80)) == pytest.approx(0.80)
    assert ks.similarity(full, _words("w", 0, 81)) == pytest.approx(0.81)
    # Không phải tập con: 80 chung + mỗi bên 10 riêng → Jaccard vẫn 80/100.
    left = _words("w", 0, 80) + " " + _words("a", 0, 10)
    right = _words("w", 0, 80) + " " + _words("b", 0, 10)
    assert ks.similarity(left, right) == pytest.approx(0.80)


def test_u8_find_duplicates_bien_va_khong_cheo_repo(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    base = "# Bài\n\n" + _words("w", 0, 100) + "\n"
    _lesson(store, root, "repo-a", "goc", base)
    _lesson(store, root, "repo-a", "sat-079", "# Bài\n\n" + _words("w", 0, 79) + "\n")
    _lesson(store, root, "repo-a", "sat-080", "# Bài\n\n" + _words("w", 0, 80) + "\n")
    _lesson(store, root, "repo-a", "sat-081", "# Bài\n\n" + _words("w", 0, 81) + "\n")
    # Giống hệt bài gốc nhưng khác repo: không phải cặp trùng (chỉ gộp cùng repo).
    _lesson(store, root, "repo-b", "giong-het", base)
    pairs = store.find_duplicates()
    pair_paths = {(p["source_path"], p["target_path"]) for p in pairs}
    assert all("repo-b" not in s and "repo-b" not in t for s, t in pair_paths)
    sims = {round(p["similarity"], 2) for p in pairs}
    assert 0.79 not in sims
    assert 0.80 in sims and 0.81 in sims


def test_u8_merge_cheo_repo_bi_chan(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    text = "# Bài\n\nNội dung giống hệt nhau ở hai repo khác nhau.\n"
    a = _lesson(store, root, "repo-a", "bai-a", text)
    b = _lesson(store, root, "repo-b", "bai-b", text)
    with pytest.raises(ValueError, match="repo"):
        store.merge_lessons(root, a["id"], b["id"])
    assert (root / a["rel_path"]).is_file() and (root / b["rel_path"]).is_file()


# ============================================================ KNOWLEDGE: RAG gate
def test_u8_bai_cho_duyet_khong_vao_rag(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    pending = _lesson(store, root, "repo-a", "cho-duyet",
                      "# Bí mật chờ duyệt\n\nNội dung CANARYPENDING chưa duyệt.\n",
                      approve=False)
    assert pending["approval_status"] == "pending"
    assert pending["embedding_status"] == "not_embedded"
    assert all(c["embedding_status"] == "not_embedded"
               for c in store.list_chunks(pending["id"]))
    assert pending["id"] not in [r["id"] for r in store.embeddable_files()]
    with pytest.raises(ValueError):
        store.mark_embedded(pending["id"])
    state_dir = tmp_path
    assert knowledge_api.search_chunks(state_dir, store, "CANARYPENDING") == []
    assert all("CANARYPENDING" not in c["text"]
               for c in knowledge_api.list_chunks(state_dir, store))
    # Duyệt xong thì vào được RAG; từ chối thì ra lại.
    store.approve(pending["id"])
    assert knowledge_api.search_chunks(state_dir, store, "CANARYPENDING")
    store.reject(pending["id"])
    assert knowledge_api.search_chunks(state_dir, store, "CANARYPENDING") == []
    assert store.get_file(pending["id"])["embedding_status"] == "not_embedded"


def test_u8_bai_qua_ttl_chua_expire_van_khong_vao_rag(tmp_path):
    store, root, clock = _kstore(tmp_path)
    lesson = _lesson(store, root, "repo-a", "cu", "# Bài cũ\n\nNội dung CANARYOLD.\n")
    store._advance(ks.LESSON_TTL_SECONDS + 1)
    row = store.get_file(lesson["id"])
    assert row["approval_status"] == "approved"  # chưa chạy expire
    assert not store.is_embeddable(row, clock[0])
    assert lesson["id"] not in [r["id"] for r in store.embeddable_files()]
    assert knowledge_api.search_chunks(tmp_path, store, "CANARYOLD") == []


def test_u8_ttl_bien_180_ngay(tmp_path):
    store, root, clock = _kstore(tmp_path)
    lesson = _lesson(store, root, "repo-a", "bien", "# Biên\n\nNội dung biên.\n")
    store._advance(ks.LESSON_TTL_SECONDS)  # đúng 180 ngày: chưa hết hạn
    assert store.is_embeddable(store.get_file(lesson["id"]), clock[0])
    store._advance(1)  # quá 1 giây: hết hạn
    assert not store.is_embeddable(store.get_file(lesson["id"]), clock[0])
    expired = store.expire_stale_lessons()
    assert [r["id"] for r in expired] == [lesson["id"]]
    row = store.get_file(lesson["id"])
    assert row["approval_status"] == "expired"
    assert all(c["embedding_status"] == "not_embedded"
               for c in store.list_chunks(lesson["id"]))


# ============================================================ KNOWLEDGE: sửa file → re-chunk
def test_u8_sua_file_da_duyet_chunk_cu_bi_thay(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    lesson = _lesson(store, root, "repo-a", "sua", "# Bản một\n\nNội dung cũ CANARYV1.\n")
    store.mark_embedded(lesson["id"])
    before = store.list_chunks(lesson["id"])
    assert before and all(c["embedding_status"] == "embedded" for c in before)
    approved_at = store.get_file(lesson["id"])["approved_at"]
    updated = store.update_file_text(root, lesson["rel_path"],
                                     "# Bản hai\n\nNội dung mới CANARYV2.\n")
    after = store.list_chunks(lesson["id"])
    assert updated["embedding_status"] == "stale"
    assert all(c["embedding_status"] == "stale" for c in after)
    assert [c["heading"] for c in after] == ["Bản hai"]
    assert all("CANARYV1" not in c["text"] for c in after)
    assert any("CANARYV2" in c["text"] for c in after)
    # Sửa nội dung không dời mốc duyệt (TTL tính từ lúc duyệt).
    assert store.get_file(lesson["id"])["approved_at"] == approved_at
    # Sửa tay trên đĩa + sync_tree cũng re-chunk như vậy.
    _write(root, lesson["rel_path"], "# Bản ba\n\nNội dung CANARYV3.\n")
    report = store.sync_tree(root)
    assert lesson["rel_path"] in report["updated"]
    after3 = store.list_chunks(lesson["id"])
    assert [c["heading"] for c in after3] == ["Bản ba"]
    assert all("CANARYV2" not in c["text"] for c in after3)


def test_u8_sua_file_qua_ttl_khong_tu_gia_han(tmp_path):
    store, root, clock = _kstore(tmp_path)
    lesson = _lesson(store, root, "repo-a", "het-han", "# Hết hạn\n\nBản đầu.\n")
    store._advance(ks.LESSON_TTL_SECONDS + 10)
    store.update_file_text(root, lesson["rel_path"], "# Hết hạn\n\nBản sửa mới.\n")
    row = store.get_file(lesson["id"])
    assert not store.is_embeddable(row, clock[0])
    assert row["embedding_status"] == "not_embedded"
    # Duyệt lại mới sống lại, với mốc duyệt mới.
    revived = store.approve(lesson["id"])
    assert store.is_embeddable(revived, clock[0])


def test_u8_tombstone_file_tao_lai_thanh_bai_moi_cho_duyet(tmp_path):
    store, root, _clock = _kstore(tmp_path)
    text = "# Trùng\n\nNội dung trùng để gộp hai bài này lại.\n"
    source = _lesson(store, root, "repo-a", "nguon", text)
    target = _lesson(store, root, "repo-a", "dich", text)
    store.merge_lessons(root, source["id"], target["id"])
    assert store.get_file(source["id"])["active"] is False
    # Chủ máy tạo lại file ở đúng đường dẫn cũ: phải thành bài mới chờ duyệt,
    # không biến mất im lặng dưới tombstone và không tự vào RAG.
    _write(root, source["rel_path"], "# Bài mới\n\nNội dung hoàn toàn mới CANARYNEW.\n")
    store.sync_tree(root)
    revived = store.get_file(source["id"])
    assert revived["active"] is True and revived["merged_into"] is None
    assert revived["approval_status"] == "pending"
    assert not store.is_embeddable(revived)
    chunks = store.list_chunks(source["id"])
    assert any("CANARYNEW" in c["text"] for c in chunks)
    assert knowledge_api.search_chunks(tmp_path, store, "CANARYNEW") == []
