"""Trang Môi trường — router riêng (poc/kaggle_worker/web/environments_api.py).

Backend only; the frontend reads these routes. The router is mounted on a
standalone FastAPI app here (auth/audit are stubs — the real session, CSRF,
Origin and re-auth checks live in app.py's closures, tested elsewhere), so
these tests prove the router itself, not app.py's inline routes.
"""

from __future__ import annotations

from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi import FastAPI  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.protocol import ScheduledTask  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import environments_api  # noqa: E402
from poc.kaggle_worker.web import environments_store as env_store  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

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
    """KiteOps as the router uses it, plus a real scheduler store for the registry."""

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
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    ops = FakeOps(tmp_path)
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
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
    client = TestClient(app)
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "path": tmp_path}


@pytest.fixture
def stub_github_env(monkeypatch):
    """A stand-in for github_env: records calls, clones for real with plain git."""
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


def make_env(site, name="demo", path=None, **extra):
    body = {"name": name, "path": str(path) if path else ""}
    body.update(extra)
    response = site["client"].post("/api/environments", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def list_envs(site):
    return site["client"].get("/api/environments").json()["environments"]


# ------------------------------------------------------------------ list / detail
def test_list_starts_with_default_only(site):
    envs = list_envs(site)
    assert [e["id"] for e in envs] == ["default"]
    assert envs[0]["kind"] == "default" and envs[0]["has_pat"] is False
    assert envs[0]["managed_clone"] is False
    assert site["client"].get("/api/environments/999").status_code == 404


def test_local_env_card_and_counts(site):
    heads = make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    assert env["cloned"] is False and env["path"] == str(site["path"] / "sample")
    with site["ops"]._store() as store:
        store.create_chat_session("sess1", None, env["id"], "in env")
        store.enqueue(ScheduledTask(task_id="t-env", role="coder", model_id=None, repo_head="h",
                                    branch="b", payload_json='{"goal":"g"}', estimated_gpu_seconds=60,
                                    priority=1, created_at=100.0, environment_id=env["id"]))
    card = site["client"].get(f"/api/environments/{env['id']}").json()
    assert card["branch"] == "main" and card["head"] == heads["main"] and card["clean"] is True
    assert card["session_count"] == 1 and card["task_count"] == 1 and card["lesson_count"] == 1
    assert card["has_pat"] is False and card["managed_clone"] is False
    assert card["recent_commits"] and "init" in card["recent_commits"][0]


def test_env_card_carries_node_count(site):
    """GAP 4: the card carries node_count, so the page needs no extra
    GET .../context per card; the number agrees with the Context tab's
    symbols.total, and stays None (never a fabricated 0) without a graph
    — or with a graph that cannot be read, which must not fail the card."""
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    assert site["client"].get(f"/api/environments/{env['id']}").json()["node_count"] is None
    graph_dir = site["path"] / "codemap" / env["id"] / "graphify-out"
    graph_dir.mkdir(parents=True)
    graph = {"nodes": [
        {"id": "n1", "label": "alpha", "source_file": "a.py", "source_location": "a.py:10"},
        {"id": "n2", "label": "beta()", "source_file": "a.py", "source_location": "a.py:20"},
        {"id": "n3", "label": "Gamma", "source_file": "b.py", "source_location": "b.py:5",
         "_callable_class": True},
    ], "links": []}
    (graph_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    card = site["client"].get(f"/api/environments/{env['id']}").json()
    assert card["node_count"] == 3
    listed = [e for e in list_envs(site) if e["id"] == env["id"]][0]
    assert listed["node_count"] == 3
    context = site["client"].get(f"/api/environments/{env['id']}/context").json()
    assert context["codemap"]["symbols"]["total"] == card["node_count"]
    assert list_envs(site)[0]["node_count"] is None  # Default: no repo, no graph
    (graph_dir / "graph.json").write_text("{ không phải json", encoding="utf-8")
    assert site["client"].get(f"/api/environments/{env['id']}").json()["node_count"] is None


def test_env_card_carries_codemap_built_at(site):
    """SYN: the card carries codemap_built_at, so dropping the per-card
    GET .../context does not lose the footer's "Codemap cập nhật DD/MM".
    Same source as env_context.codemap_status: meta built_at first, then
    graph mtime; None (never a fabricated date) without a graph — or with
    a graph that cannot be read, which must not fail the card."""
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    assert site["client"].get(f"/api/environments/{env['id']}").json()["codemap_built_at"] is None
    graph_dir = site["path"] / "codemap" / env["id"] / "graphify-out"
    graph_dir.mkdir(parents=True)
    graph = {"nodes": [
        {"id": "n1", "label": "alpha", "source_file": "a.py", "source_location": "a.py:10"},
    ], "links": []}
    graph_path = graph_dir / "graph.json"
    graph_path.write_text(json.dumps(graph), encoding="utf-8")
    card = site["client"].get(f"/api/environments/{env['id']}").json()
    assert card["codemap_built_at"] == pytest.approx(graph_path.stat().st_mtime)
    listed = [e for e in list_envs(site) if e["id"] == env["id"]][0]
    assert listed["codemap_built_at"] == pytest.approx(graph_path.stat().st_mtime)
    meta_dir = site["path"] / "codemap" / env["id"]
    (meta_dir / "meta.json").write_text(json.dumps({"status": "ready", "built_at": 12345.0}),
                                         encoding="utf-8")
    assert site["client"].get(f"/api/environments/{env['id']}").json()["codemap_built_at"] == 12345.0
    assert list_envs(site)[0]["codemap_built_at"] is None  # Default: no repo, no graph
    graph_path.write_text("{ không phải json", encoding="utf-8")
    (meta_dir / "meta.json").unlink()
    assert site["client"].get(f"/api/environments/{env['id']}").json()["codemap_built_at"] is None


# ------------------------------------------------------------------ GAP 1: create by URL only
def test_create_url_only_clones_without_path(site):
    heads = make_repo(site["path"] / "sample", branch="feature-x")
    url = f"file://{site['path'] / 'sample'}"
    # No "path" key at all: the front end must not require one for a URL create.
    response = site["client"].post("/api/environments",
                                   json={"name": "cloned", "url": url, "branch": "feature-x"})
    assert response.status_code == 200, response.text
    env = response.json()
    assert env["cloned"] is True
    dest = Path(env["path"])
    assert dest == site["path"] / "envs" / dest.parent.name / "repo"
    assert dest.parent.name.startswith("clone-")
    assert (dest / ".git").is_dir() and (dest / "feat.txt").is_file()
    assert git("rev-parse", "HEAD", path=dest).stdout.strip() == heads["feature-x"]
    card = site["client"].get(f"/api/environments/{env['id']}").json()
    assert card["managed_clone"] is True and card["has_pat"] is False
    assert not (site["path"] / "secrets" / f"github_pat_{env['id']}").exists()


def test_create_validation(site):
    client = site["client"]
    assert client.post("/api/environments", json={"name": "bad name!"}).status_code == 400
    assert client.post("/api/environments", json={"name": "bad"}).status_code == 400
    assert client.post("/api/environments", json={"name": "bad", "pat": "x"}).status_code == 400
    assert client.post("/api/environments", json={"name": "bad", "branch": "main"}).status_code == 400
    url = f"file://{site['path'] / 'sample'}"
    assert client.post("/api/environments",
                       json={"name": "bad", "url": "ssh://x/y"}).status_code == 400
    assert client.post("/api/environments",
                       json={"name": "bad", "url": url, "branch": "--orphan"}).status_code == 400
    assert client.post("/api/environments",
                       json={"name": "bad", "url": "file:///outside/repo"}).status_code == 400


def test_create_with_pat_seals_it_and_never_returns_it(site, stub_github_env):
    make_repo(site["path"] / "sample")
    url = f"file://{site['path'] / 'sample'}"
    response = site["client"].post("/api/environments",
                                   json={"name": "priv", "url": url, "pat": "ghp_testpat123"})
    assert response.status_code == 200, response.text
    assert "ghp_testpat123" not in response.text
    env = response.json()
    assert stub_github_env["clone"]["url"] == url and stub_github_env["clone"]["sealer"] is True
    sealed = (site["path"] / "secrets" / f"github_pat_{env['id']}").read_text(encoding="utf-8")
    assert sealed.startswith("kite-sealed:v1:") and "ghp_testpat123" not in sealed


def test_create_failure_rolls_back_everything(site, stub_github_env):
    response = site["client"].post("/api/environments",
                                   json={"name": "boom", "url": "https://fail.example/x/y",
                                         "pat": "ghp_testpat123"})
    assert response.status_code == 400, response.text
    assert "boom" not in [e["name"] for e in list_envs(site)]
    assert list((site["path"] / "envs").glob("clone-*")) == []
    assert list((site["path"] / "secrets").glob("github_pat_*")) == []


# ------------------------------------------------------------------ GAP 2: sync a public repo without a PAT
def test_sync_public_repo_without_pat_pulls_plain_git(site):
    origin_heads = make_repo(site["path"] / "origin")
    url = f"file://{site['path'] / 'origin'}"
    env = make_env(site, name="pub", url=url)
    assert not (site["path"] / "secrets" / f"github_pat_{env['id']}").exists()
    # A new commit lands upstream after the clone.
    (site["path"] / "origin" / "v2.txt").write_text("v2\n", encoding="utf-8")
    git("add", ".", path=site["path"] / "origin")
    git("commit", "-qm", "v2", path=site["path"] / "origin")
    new_head = git("rev-parse", "HEAD", path=site["path"] / "origin").stdout.strip()
    assert new_head != origin_heads["main"]
    response = site["client"].post(f"/api/environments/{env['id']}/sync")
    assert response.status_code == 200, response.text
    assert response.json()["result"] == new_head
    dest = Path(env["path"])
    assert (dest / "v2.txt").is_file()
    assert git("rev-parse", "HEAD", path=dest).stdout.strip() == new_head


def test_sync_public_repo_without_pat_failure_is_clear_400(site):
    """GAP 2, chiều lỗi: public repo mất upstream thì sync trả 400 với
    thông báo rõ ràng — không 500, không traceback, env vẫn còn nguyên."""
    make_repo(site["path"] / "origin")
    url = f"file://{site['path'] / 'origin'}"
    env = make_env(site, name="pub", url=url)
    shutil.rmtree(site["path"] / "origin")
    response = site["client"].post(f"/api/environments/{env['id']}/sync")
    assert response.status_code == 400, response.text
    # Chữ lỗi trung thực theo loại lỗi (luật UI): upstream mất -> "Không tìm
    # thấy repo", không lộ stderr thô/đường dẫn máy ra UI.
    assert "Không tìm thấy repo" in response.text
    assert "git pull lỗi" not in response.text
    assert str(site["path"]) not in response.text
    assert "Traceback" not in response.text
    assert env["id"] in [e["id"] for e in list_envs(site)]
    assert site["client"].get(f"/api/environments/{env['id']}").status_code == 200


def test_sync_public_repo_without_pat_reclones_when_folder_gone(site):
    """GAP 2, nhánh còn lại: thư mục clone bị xóa thì sync clone lại từ
    đầu bằng git thường (không PAT), vẫn 200."""
    make_repo(site["path"] / "origin")
    url = f"file://{site['path'] / 'origin'}"
    env = make_env(site, name="pub", url=url)
    dest = Path(env["path"])
    assert (dest / "README.md").is_file()
    shutil.rmtree(dest)
    response = site["client"].post(f"/api/environments/{env['id']}/sync")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "result": "cloned"}
    assert (dest / "README.md").is_file()


def test_sync_with_pat_uses_pull_with_pat(site, stub_github_env):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    assert site["client"].post(f"/api/environments/{env['id']}/pat",
                               json={"pat": "ghp_testpat123"}).status_code == 200
    response = site["client"].post(f"/api/environments/{env['id']}/sync")
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "newhead123"
    assert stub_github_env["pull"]["sealer"] is True
    assert stub_github_env["pull"]["pat_path"].endswith(f"github_pat_{env['id']}")


def test_sync_local_and_default(site):
    make_repo(site["path"] / "sample")
    local = make_env(site, name="local", path=site["path"] / "sample")
    assert site["client"].post(f"/api/environments/{local['id']}/sync").status_code == 200
    assert site["client"].post("/api/environments/default/sync").status_code == 409


# ------------------------------------------------------------------ GAP 3: delete removes the clone folder
def test_delete_managed_clone_removes_disk_folder(site, stub_github_env):
    make_repo(site["path"] / "sample")
    url = f"file://{site['path'] / 'sample'}"
    env = make_env(site, name="priv", url=url, pat="ghp_testpat123")
    dest = Path(env["path"])
    clone_parent = dest.parent
    assert clone_parent.is_dir()
    assert (site["path"] / "secrets" / f"github_pat_{env['id']}").is_file()
    response = site["client"].delete(f"/api/environments/{env['id']}")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "clone_removed": True}
    assert env["id"] not in [e["id"] for e in list_envs(site)]
    assert not clone_parent.exists()
    assert not (site["path"] / "secrets" / f"github_pat_{env['id']}").exists()


def test_delete_local_env_never_touches_the_repo_folder(site):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    response = site["client"].delete(f"/api/environments/{env['id']}")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "clone_removed": False}
    assert (site["path"] / "sample" / ".git").is_dir()
    assert (site["path"] / "sample" / "README.md").is_file()


def test_delete_symlinked_clone_never_touches_target(site):
    """GAP 3, chiều thứ hai ở tầng router: một env trỏ vào clone qua
    symlink (resolve ra ngoài <state>/envs) thì DELETE chỉ gỡ row — thư
    mục đích và chính symlink đều còn nguyên."""
    real = site["path"] / "real-repo"
    real.mkdir()
    (real / "keep.txt").write_text("giữ lại", encoding="utf-8")
    link_parent = site["path"] / "envs" / "clone-abcdef123457"
    link_parent.mkdir(parents=True)
    os.symlink(real, link_parent / "repo", target_is_directory=True)
    repo_id = site["store"].add_repo("linked", str(link_parent / "repo"), "")
    response = site["client"].delete(f"/api/environments/{repo_id}")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "clone_removed": False}
    assert (real / "keep.txt").is_file() and os.path.islink(link_parent / "repo")
    assert str(repo_id) not in [e["id"] for e in list_envs(site)]


def test_delete_blocked_by_active_session_then_task(site):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    with site["ops"]._store() as store:
        store.create_chat_session("sess1", None, env["id"], "in env")
    response = site["client"].delete(f"/api/environments/{env['id']}")
    assert response.status_code == 409 and "session" in response.text
    with site["ops"]._store() as store:
        store.set_chat_session_status("sess1", "archived")
        store.enqueue(ScheduledTask(task_id="t-busy", role="coder", model_id=None, repo_head="h",
                                    branch="b", payload_json='{"goal":"g"}', estimated_gpu_seconds=60,
                                    priority=1, created_at=100.0, environment_id=env["id"]))
    response = site["client"].delete(f"/api/environments/{env['id']}")
    assert response.status_code == 409 and "task" in response.text
    assert site["client"].delete("/api/environments/default").status_code == 409


# ------------------------------------------------------------------ PAT set / delete
def test_pat_set_delete_round_trip(site):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    response = site["client"].post(f"/api/environments/{env['id']}/pat",
                                   json={"pat": "ghp_other"})
    assert response.status_code == 200, response.text
    assert "ghp_other" not in response.text
    assert site["client"].get(f"/api/environments/{env['id']}").json()["has_pat"] is True
    assert site["client"].delete(f"/api/environments/{env['id']}/pat").status_code == 200
    assert site["client"].get(f"/api/environments/{env['id']}").json()["has_pat"] is False
    assert site["client"].delete(f"/api/environments/{env['id']}/pat").status_code == 404
    assert site["client"].post("/api/environments/default/pat",
                               json={"pat": "x"}).status_code == 409
    local = make_env(site, name="local", path=site["path"] / "sample")
    assert site["client"].post(f"/api/environments/{local['id']}/pat",
                               json={"pat": "x"}).status_code == 409
    assert site["client"].post(f"/api/environments/{env['id']}/pat",
                               json={"pat": "  "}).status_code == 400


# ------------------------------------------------------------------ description PATCH
def test_patch_description(site):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    response = site["client"].patch(f"/api/environments/{env['id']}",
                                    json={"description": "repo mẫu"})
    assert response.status_code == 200, response.text
    assert response.json()["description"] == "repo mẫu"
    assert site["client"].get(f"/api/environments/{env['id']}").json()["description"] == "repo mẫu"
    cleared = site["client"].patch(f"/api/environments/{env['id']}", json={"description": ""})
    assert cleared.json()["description"] == ""
    assert site["client"].patch("/api/environments/default",
                                json={"description": "x"}).status_code == 409


# ------------------------------------------------------------------ context + codemap rebuild
def test_context_returns_four_parts(site):
    make_repo(site["path"] / "sample")
    (site["path"] / "sample" / "AGENTS.md").write_text("# hướng dẫn\n", encoding="utf-8")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    site["client"].patch(f"/api/environments/{env['id']}", json={"description": "mô tả repo"})
    data = site["client"].get(f"/api/environments/{env['id']}/context").json()
    assert data["description"] == "mô tả repo"
    assert data["codemap"]["status"] == "not_built"
    assert data["agents_md"]["present"] is True
    assert "demo" in data["preview"] and "mô tả repo" in data["preview"]
    default = site["client"].get("/api/environments/default/context").json()
    assert default["codemap"]["status"] == "none"
    assert default["agents_md"]["present"] is False


def test_codemap_rebuild_without_graphify_is_503(site):
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    response = site["client"].post(f"/api/environments/{env['id']}/codemap/rebuild")
    assert response.status_code == 503, response.text
    assert "graphify" in response.text
    assert site["client"].post("/api/environments/default/codemap/rebuild").status_code == 409


# ------------------------------------------------------------------ plain-git helpers
def test_plain_clone_refuses_credentials_in_url(tmp_path):
    with pytest.raises(Exception) as excinfo:
        environments_api._plain_clone("ssh://git@github.com/x/y", tmp_path / "dest")
    assert excinfo.value.status_code == 400


def test_plain_pull_refuses_non_repo(tmp_path):
    with pytest.raises(Exception) as excinfo:
        environments_api._plain_pull(str(tmp_path))
    assert excinfo.value.status_code == 400


def test_managed_clone_parent_only_matches_managed_paths(tmp_path):
    # The check now lives in environments_store (the router calls it); the
    # semantics are unchanged: only <state>/envs/clone-*/repo counts.
    from poc.kaggle_worker.web import environments_store as env_store

    state = tmp_path
    managed = state / "envs" / "clone-0123456789ab" / "repo"
    assert env_store.managed_clone_parent(state, str(managed)) == managed.parent
    assert env_store.managed_clone_parent(state, str(tmp_path / "sample")) is None
    assert env_store.managed_clone_parent(
        state, str(state / "envs" / "other" / "repo")) is None

# ------------------------------------------------------------------ rewire: router -> environments_store
def test_router_applies_v3_migration(site):
    """create_router ensures the v3 columns right after Store.migrate()."""
    from sqlalchemy import text

    with site["store"].engine.connect() as conn:
        columns = {row[1] for row in conn.execute(text("PRAGMA table_info(repos)")).fetchall()}
        version = conn.execute(text("SELECT version FROM schema_version")).scalar_one()
    assert {"status", "clone_dir"} <= columns
    assert version == env_store.ENVIRONMENTS_SCHEMA_VERSION


def test_url_clone_row_is_ready_with_clone_dir(site):
    """A URL clone registers pending in the store, then flips to ready."""
    make_repo(site["path"] / "sample")
    env = make_env(site, name="cloned", url=f"file://{site['path'] / 'sample'}")
    row = env_store.environment_row(site["store"], int(env["id"]))
    assert row is not None
    assert row["status"] == "ready"
    assert row["clone_dir"] == str(Path(env["path"]).parent)
    assert row["path"] == env["path"]


def test_create_duplicate_name_is_409_local(site):
    """A second environment with the same name is a 409, never a 500."""
    make_repo(site["path"] / "sample")
    first = make_env(site, name="demo", path=site["path"] / "sample")
    dup = site["client"].post("/api/environments",
                              json={"name": "demo", "path": str(site["path"] / "sample")})
    assert dup.status_code == 409, dup.text
    assert "đã tồn tại" in dup.text
    assert [e["id"] for e in list_envs(site)].count(first["id"]) == 1


def test_create_duplicate_name_is_409_url_clone(site):
    """Same for a URL clone: 409, no second clone folder, no orphan row."""
    make_repo(site["path"] / "sample")
    url = f"file://{site['path'] / 'sample'}"
    first = make_env(site, name="cloned", url=url)
    dup = site["client"].post("/api/environments", json={"name": "cloned", "url": url})
    assert dup.status_code == 409, dup.text
    assert [e["id"] for e in list_envs(site)].count(first["id"]) == 1
    assert len(list((site["path"] / "envs").glob("clone-*"))) == 1


def test_context_symbol_total_matches_store(site):
    """The Context tab's "Số node" (symbols.total) is the store's
    codemap_node_count over the same graph.json."""
    make_repo(site["path"] / "sample")
    env = make_env(site, name="demo", path=site["path"] / "sample")
    graph_dir = site["path"] / "codemap" / env["id"] / "graphify-out"
    graph_dir.mkdir(parents=True)
    graph = {"nodes": [
        {"id": "n1", "label": "alpha", "source_file": "a.py", "source_location": "a.py:10"},
        {"id": "n2", "label": "beta()", "source_file": "a.py", "source_location": "a.py:20"},
        {"id": "n3", "label": "Gamma", "source_file": "b.py", "source_location": "b.py:5",
         "_callable_class": True},
    ], "links": []}
    (graph_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")
    assert env_store.codemap_node_count(site["path"], env["id"]) == 3
    data = site["client"].get(f"/api/environments/{env['id']}/context").json()
    assert data["codemap"]["status"] == "ready"
    assert data["codemap"]["symbols"]["total"] == 3
