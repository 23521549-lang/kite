"""Trang Môi trường (lane TEST): endpoint /api/environments qua TestClient.

Phạm vi: list / detail / create (path + URL-only) / delete / sync / PAT /
context / codemap-rebuild, guard xóa khi còn session/task đang chạy, và
rollback khi clone lỗi (không còn row, thư mục clone, hay file PAT).

Dùng SQLite tạm + TestClient trên fixture ``site`` của test_goi2_sessions
(không đụng DB thật/demo). Mọi test chạy lại được từ đầu, không phụ thuộc
state bẩn. Không sửa code sản phẩm, không sửa file test chung.
"""

from __future__ import annotations

from pathlib import Path
import json
import subprocess
import sys
import time
import types

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, WorkerProfile  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from tests.poc.kaggle_worker.test_goi2_sessions import (  # noqa: E402
    FakeGateway,
    FakeOps,
    git,
    make_env,
    make_repo,
    make_session,
    signed_in,
)
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "MFRGGZDFMZTWQ2LK"          # test-only TOTP secret (base32), not a real credential
PASSWORD = "Correct horse battery staple 7"


@pytest.fixture
def site(tmp_path):
    """Bản sao fixture ``site`` của test_goi2_sessions: SQLite tạm + TestClient,
    không đụng DB thật/demo. (Fixture của module khác không import được.)"""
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

NOW = 1_795_400_000.0
PAT = "ghp_testpat1234567890"


@pytest.fixture
def stub_github_env(monkeypatch):
    """Stand-in cho worker (b)'s github_env (theo mẫu test_goi2_sessions),
    thêm cờ fail_pull để sync lỗi có kiểm soát."""
    calls: dict = {"fail_pull": False}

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
        if calls["fail_pull"]:
            raise GitHubEnvError("pull boom")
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


def _env_ids(client, headers):
    return [e["id"] for e in client.get("/api/environments", headers=headers).json()["environments"]]


def _enqueue_task(site, env_id, task_id="t-env-1"):
    with site["ops"]._store() as store:
        store.enqueue(ScheduledTask(task_id, "coder", None, "h", "b",
                                    json.dumps({"goal": "g"}), 60, 1, time.time(),
                                    environment_id=env_id))
    return task_id


# ------------------------------------------------------------------ auth
def test_env_endpoints_require_login(site):
    client = site["client"]
    assert client.get("/api/environments").status_code == 401
    assert client.get("/api/environments/1").status_code == 401
    assert client.get("/api/environments/1/context").status_code == 401
    assert client.post("/api/environments", json={"name": "x", "path": "/r"}).status_code == 401
    assert client.post("/api/environments/1/sync").status_code == 401
    assert client.post("/api/environments/1/pat", json={"pat": "x"}).status_code == 401
    assert client.delete("/api/environments/1/pat").status_code == 401
    assert client.delete("/api/environments/1").status_code == 401
    assert client.patch("/api/environments/1", json={"description": "x"}).status_code == 401
    assert client.post("/api/environments/1/codemap/rebuild").status_code == 401


def test_env_write_without_csrf_is_403_but_reads_work(site):
    headers = signed_in(site)
    client = site["client"]
    # Cookie đăng nhập đã lưu trong TestClient; chỉ thiếu header CSRF.
    assert client.post("/api/environments", json={"name": "x", "path": "/r"}).status_code == 403
    assert client.get("/api/environments", headers=headers).status_code == 200


# ------------------------------------------------------------------ list / detail
def test_list_starts_with_default_only(site):
    headers = signed_in(site)
    envs = site["client"].get("/api/environments", headers=headers).json()["environments"]
    assert [e["id"] for e in envs] == ["default"]
    default = envs[0]
    assert default["name"] == "Default" and default["kind"] == "default"
    assert default["path"] == "" and default["branch"] is None
    assert default["session_count"] == 0 and default["task_count"] == 0


def test_detail_404_unknown_and_card_fields(site):
    headers = signed_in(site)
    assert site["client"].get("/api/environments/999", headers=headers).status_code == 404
    heads = make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    detail = site["client"].get(f"/api/environments/{env['id']}", headers=headers).json()
    assert detail["id"] == env["id"] and detail["branch"] == "main"
    assert detail["head"] == heads["main"] and detail["clean"] is True
    assert detail["kind"] == "local"


def test_list_and_detail_never_leak_pat(site, stub_github_env):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    url = f"file://{site['path'] / 'sample'}"
    r = site["client"].post("/api/environments",
                            json={"name": "priv", "url": url, "pat": PAT}, headers=headers)
    assert r.status_code == 200, r.text
    assert PAT not in r.text
    listing = site["client"].get("/api/environments", headers=headers)
    assert PAT not in listing.text
    detail = site["client"].get(f"/api/environments/{r.json()['id']}", headers=headers)
    assert PAT not in detail.text


# ------------------------------------------------------------------ create: local path
def test_create_local_path_validation(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    good = str(site["path"] / "sample")
    # Tên chỉ gồm chữ, số, '.', '_', '-'.
    assert client.post("/api/environments", json={"name": "bad name!", "path": good},
                       headers=headers).status_code == 400
    # Branch chỉ dùng khi clone từ URL; PAT cũng vậy; cần path hoặc URL.
    assert client.post("/api/environments", json={"name": "a", "path": good, "branch": "main"},
                       headers=headers).status_code == 400
    assert client.post("/api/environments", json={"name": "a", "path": good, "pat": "x"},
                       headers=headers).status_code == 400
    assert client.post("/api/environments", json={"name": "a"}, headers=headers).status_code == 400
    assert client.post("/api/environments", json={"name": "a", "url": "https://x/y",
                                                  "branch": "--orphan"}, headers=headers).status_code == 400
    # Ngoài thư mục được phép (FakeOps chỉ cho tmp_path).
    assert client.post("/api/environments", json={"name": "a", "path": "/outside/repo"},
                       headers=headers).status_code == 400
    # Tạo được: trùng tên là xung đột trạng thái 409 (environments_api.py),
    # không tạo row thứ hai.
    first = make_env(site, headers, name="demo", path=good)
    dup = client.post("/api/environments", json={"name": "demo", "path": good}, headers=headers)
    assert dup.status_code == 409, dup.text
    assert _env_ids(client, headers).count(first["id"]) == 1


def test_create_repo_duplicate_name_is_409(site):
    """Route cũ POST /api/repos (app.py, không qua router Môi trường):
    trùng tên repo phải trả 409, không 500 IntegrityError."""
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    good = str(site["path"] / "sample")
    first = client.post("/api/repos", json={"name": "demo", "path": good}, headers=headers)
    assert first.status_code == 200, first.text
    dup = client.post("/api/repos", json={"name": "demo", "path": good}, headers=headers)
    assert dup.status_code == 409, dup.text


def test_create_repo_case_variant_and_credential_url_are_refused(site):
    """U8: POST /api/repos dùng cùng cổng với trang Môi trường — trùng tên
    khác hoa thường là 409, URL nhúng credential là 400, và GET /api/repos
    không bao giờ trả credential trong URL."""
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    good = str(site["path"] / "sample")
    first = client.post("/api/repos", json={"name": "Demo", "path": good}, headers=headers)
    assert first.status_code == 200, first.text
    variant = client.post("/api/repos", json={"name": "demo", "path": good}, headers=headers)
    assert variant.status_code == 409, variant.text
    leaky = client.post("/api/repos", headers=headers,
                        json={"name": "leaky", "path": good,
                              "url": "https://user:CANARYU8@github.com/x/y"})
    assert leaky.status_code == 400, leaky.text
    assert "CANARYU8" not in leaky.text
    listed = client.get("/api/repos", headers=headers)
    assert "CANARYU8" not in listed.text


def test_create_local_path_with_url_keeps_github_kind(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    assert env["cloned"] is False
    assert env["path"] == str(site["path"] / "sample")
    card = next(e for e in site["client"].get("/api/environments", headers=headers)
                .json()["environments"] if e["id"] == env["id"])
    assert card["kind"] == "github" and card["url"] == "https://github.com/x/y"


# ------------------------------------------------------------------ create: URL-only
def test_create_url_only_clones_file_repo(site):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="cloned", url=f"file://{site['path'] / 'sample'}")
    assert env["cloned"] is True
    dest = Path(env["path"])
    assert dest.parent.parent == site["path"] / "envs"
    assert (dest / ".git").is_dir() and (dest / "README.md").is_file()
    assert env["id"] in _env_ids(site["client"], headers)


def test_create_url_only_with_branch_checks_out_branch(site):
    headers = signed_in(site)
    heads = make_repo(site["path"] / "sample", branch="feature-x")
    env = make_env(site, headers, name="cloned", url=f"file://{site['path'] / 'sample'}",
                   branch="feature-x")
    dest = Path(env["path"])
    assert (dest / "feat.txt").is_file()
    assert git("rev-parse", "HEAD", path=dest).stdout.strip() == heads["feature-x"]


def test_create_url_only_rejects_bad_scheme_and_userinfo(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    assert client.post("/api/environments",
                       json={"name": "a", "url": "ssh://git@github.com/x/y"},
                       headers=headers).status_code == 400
    assert client.post("/api/environments",
                       json={"name": "b", "url": "https://user:pass@github.com/x/y"},
                       headers=headers).status_code == 400
    assert client.post("/api/environments",
                       json={"name": "c", "url": f"file://{site['path'] / 'sample'}",
                             "branch": "no-such-branch"},
                       headers=headers).status_code == 400
    # Cả ba lần lỗi đều không để lại row nào.
    assert _env_ids(client, headers) == ["default"]


def test_create_branch_checkout_failure_rolls_back(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    r = client.post("/api/environments",
                    json={"name": "badbranch", "url": f"file://{site['path'] / 'sample'}",
                          "branch": "no-such-branch"}, headers=headers)
    assert r.status_code == 400, r.text
    assert "badbranch" not in [e["name"] for e in
                               client.get("/api/environments", headers=headers)
                               .json()["environments"]]
    assert list((site["path"] / "envs").glob("clone-*")) == []
    assert list((site["path"] / "secrets").glob("github_pat_*")) == []


def test_create_clone_failure_with_pat_rolls_back(site, stub_github_env):
    headers = signed_in(site)
    client = site["client"]
    r = client.post("/api/environments",
                    json={"name": "boom", "url": "https://fail.example/x/y", "pat": PAT},
                    headers=headers)
    assert r.status_code == 400, r.text
    assert PAT not in r.text
    assert "boom" not in [e["name"] for e in
                          client.get("/api/environments", headers=headers)
                          .json()["environments"]]
    assert list((site["path"] / "envs").glob("clone-*")) == []
    assert list((site["path"] / "secrets").glob("github_pat_*")) == []


def test_create_clone_with_pat_seals_it_at_rest(site, stub_github_env):
    headers = signed_in(site)
    make_repo(site["path"] / "sample")
    r = site["client"].post("/api/environments",
                            json={"name": "priv", "url": f"file://{site['path'] / 'sample'}",
                                  "pat": PAT}, headers=headers)
    assert r.status_code == 200, r.text
    env_id = r.json()["id"]
    assert stub_github_env["clone"]["sealer"] is True
    sealed = (site["path"] / "secrets" / f"github_pat_{env_id}").read_text(encoding="utf-8")
    assert sealed.startswith("kite-sealed:v1:") and PAT not in sealed


# ------------------------------------------------------------------ delete guards
def test_delete_blocked_by_active_session_then_allowed_after_archive(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    created = make_session(site, headers, environment_id=env["id"])
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 409
    assert env["id"] in _env_ids(client, headers)  # row còn nguyên sau 409
    client.post(f"/api/chat/sessions/{created['kite_session_id']}/archive", headers=headers)
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 200
    assert env["id"] not in _env_ids(client, headers)


def test_delete_blocked_by_queued_task(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    _enqueue_task(site, env["id"], "t-queued")
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 409
    assert env["id"] in _env_ids(client, headers)
    with site["ops"]._store() as store:
        store.cancel("t-queued", time.time())
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 200


def test_delete_blocked_by_leased_task(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    _enqueue_task(site, env["id"], "t-leased")
    with site["ops"]._store() as store:
        store.register_owner_policy(OwnerPolicy("han", True, True, 2, 36000, time.time()))
        store.register_worker(WorkerProfile("kaggle-han", "han", "kaggle-han", ("coder",),
                                            ("qwen3.6", "devstral"), True, True, time.time(), 1,
                                            capabilities=("coding",), loaded_model="qwen3.6"))
        lease = store.claim_next("kaggle-han", time.time(), 900, 3600)
    assert lease is not None and lease.task_id == "t-leased"
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 409
    assert env["id"] in _env_ids(client, headers)
    with site["ops"]._store() as store:
        store.cancel("t-leased", time.time())
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 200


def test_delete_default_and_unknown(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.delete("/api/environments/default", headers=headers).status_code == 409
    assert client.delete("/api/environments/999", headers=headers).status_code == 404


def test_delete_removes_pat_file(site, stub_github_env):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    r = client.post("/api/environments",
                    json={"name": "priv", "url": f"file://{site['path'] / 'sample'}",
                          "pat": PAT}, headers=headers)
    env_id = r.json()["id"]
    pat_path = site["path"] / "secrets" / f"github_pat_{env_id}"
    assert pat_path.is_file()
    assert client.delete(f"/api/environments/{env_id}", headers=headers).status_code == 200
    assert not pat_path.exists()


# ------------------------------------------------------------------ sync
def test_sync_local_repo_returns_status_and_guards(site):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="local", path=site["path"] / "sample")
    r = client.post(f"/api/environments/{env['id']}/sync", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["branch"] == "main"
    assert client.post("/api/environments/default/sync", headers=headers).status_code == 409
    assert client.post("/api/environments/999/sync", headers=headers).status_code == 404


def test_sync_github_url_uses_sealed_pat(site, stub_github_env):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    # Gap 2 (wave 2): sync chỉ gọi pull_with_pat khi file PAT thật sự tồn tại —
    # env tạo bằng path local + url không tự có PAT, nên đặt PAT trước rồi mới sync.
    assert client.post(f"/api/environments/{env['id']}/pat", json={"pat": PAT},
                       headers=headers).status_code == 200
    r = client.post(f"/api/environments/{env['id']}/sync", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "newhead123"
    assert stub_github_env["pull"]["sealer"] is True
    assert stub_github_env["pull"]["pat_path"].endswith(f"github_pat_{env['id']}")


def test_sync_failure_is_400_and_keeps_env(site, stub_github_env):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample",
                   url="https://github.com/x/y")
    # Như test trên: không có file PAT thì sync đi plain pull, không qua stub —
    # đặt PAT trước để lỗi "pull boom" của stub mới là lỗi được kiểm.
    assert client.post(f"/api/environments/{env['id']}/pat", json={"pat": PAT},
                       headers=headers).status_code == 200
    stub_github_env["fail_pull"] = True
    r = client.post(f"/api/environments/{env['id']}/sync", headers=headers)
    assert r.status_code == 400, r.text
    assert "pull boom" in r.text
    assert env["id"] in _env_ids(client, headers)


# ------------------------------------------------------------------ PAT
def test_pat_guards_and_round_trip(site, stub_github_env):
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    gh = make_env(site, headers, name="gh", path=site["path"] / "sample",
                  url="https://github.com/x/y")
    local = make_env(site, headers, name="local", path=site["path"] / "sample")
    # Chỉ repo GitHub mới dùng PAT; PAT trống bị từ chối.
    assert client.post("/api/environments/default/pat", json={"pat": PAT},
                       headers=headers).status_code == 409
    assert client.post(f"/api/environments/{local['id']}/pat", json={"pat": PAT},
                       headers=headers).status_code == 409
    assert client.post(f"/api/environments/{gh['id']}/pat", json={"pat": "  "},
                       headers=headers).status_code == 400
    assert client.post("/api/environments/999/pat", json={"pat": PAT},
                       headers=headers).status_code == 404
    # Đặt → ghi đè → xóa → xóa nữa là 404; file seal không lộ PAT.
    assert client.post(f"/api/environments/{gh['id']}/pat", json={"pat": PAT},
                       headers=headers).status_code == 200
    pat_path = site["path"] / "secrets" / f"github_pat_{gh['id']}"
    assert pat_path.is_file() and PAT not in pat_path.read_text(encoding="utf-8")
    assert client.post(f"/api/environments/{gh['id']}/pat", json={"pat": "ghp_other"},
                       headers=headers).status_code == 200
    assert client.delete(f"/api/environments/{gh['id']}/pat", headers=headers).status_code == 200
    assert not pat_path.exists()
    assert client.delete(f"/api/environments/{gh['id']}/pat", headers=headers).status_code == 404
    # Env local chưa từng có PAT: xóa cũng 404.
    assert client.delete(f"/api/environments/{local['id']}/pat", headers=headers).status_code == 404


# ------------------------------------------------------------------ context / codemap
def test_context_unknown_404_and_default_has_no_codemap(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/environments/999/context", headers=headers).status_code == 404
    r = client.get("/api/environments/default/context", headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["codemap"]["status"] == "none"
    assert r.json()["env_id"] == "default"


def test_context_returns_description_agents_and_preview(site):
    headers = signed_in(site)
    client = site["client"]
    repo = site["path"] / "demo-repo"
    make_repo(repo)
    (repo / "AGENTS.md").write_text("# Quy uoc\nKhong commit truc tiep.\n", encoding="utf-8")
    git("add", ".", path=repo)
    git("commit", "-qm", "add agents", path=repo)
    env = make_env(site, headers, name="demo", path=str(repo))
    client.patch(f"/api/environments/{env['id']}", json={"description": "Repo demo"},
                 headers=headers)
    r = client.get(f"/api/environments/{env['id']}/context", headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["description"] == "Repo demo"
    assert data["agents_md"]["present"] is True
    assert "Quy uoc" in data["agents_md"]["content"]
    assert "Repo demo" in data["preview"]
    assert data["codemap"]["status"] in ("not_built", "unavailable")


def test_codemap_rebuild_guards(site, monkeypatch):
    from poc.kaggle_worker import codemap as codemap_mod  # noqa: PLC0415

    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    assert client.post("/api/environments/999/codemap/rebuild", headers=headers).status_code == 404
    assert client.post("/api/environments/default/codemap/rebuild",
                       headers=headers).status_code == 409
    monkeypatch.setattr(codemap_mod, "graphify_cli", lambda: None)
    r = client.post(f"/api/environments/{env['id']}/codemap/rebuild", headers=headers)
    assert r.status_code == 503, r.text


# ------------------------------------------------------------------ e2e tối thiểu qua TestClient (thay cho browser)
def test_environment_journey_via_api(site):
    """Hành trình người dùng ở mức API — bản thay thế tối thiểu cho e2e
    trình duyệt (xem test_environments_e2e.py, chạy khi có Playwright):
    đăng nhập → thấy Default → tạo môi trường → mở chi tiết → mở tab Ngữ
    cảnh → xóa môi trường."""
    headers = signed_in(site)
    client = site["client"]
    make_repo(site["path"] / "sample")
    envs = client.get("/api/environments", headers=headers).json()["environments"]
    assert [e["name"] for e in envs] == ["Default"]
    env = make_env(site, headers, name="demo", path=site["path"] / "sample")
    assert env["id"] in _env_ids(client, headers)
    detail = client.get(f"/api/environments/{env['id']}", headers=headers)
    assert detail.status_code == 200 and detail.json()["branch"] == "main"
    context = client.get(f"/api/environments/{env['id']}/context", headers=headers)
    assert context.status_code == 200 and context.json()["env_id"] == env["id"]
    assert client.delete(f"/api/environments/{env['id']}", headers=headers).status_code == 200
    assert _env_ids(client, headers) == ["default"]
