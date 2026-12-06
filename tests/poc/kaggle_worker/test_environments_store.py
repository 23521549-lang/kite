"""DB/state lane — trang Môi trường: migration v3, vòng đời tạo bằng URL-only,
xóa kèm thư mục clone, số node codemap, trạng thái sạch/bẩn + last_sync.

Mọi test chạy trên SQLite thật trong ``tmp_path`` (web.sqlite3 riêng của test,
không đụng DB demo nào) và trên thư mục state giả trong ``tmp_path``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import sqlalchemy
import sqlalchemy.exc
from sqlalchemy import text

from poc.kaggle_worker.web import env_context
from poc.kaggle_worker.web import environments_store as envs
from poc.kaggle_worker.web.db import Store, connect, sqlite_url

STUB_GRAPH = {
    "nodes": [
        {"id": "m1", "label": "app.py", "source_file": "app.py",
         "source_location": "app.py:1", "file_type": "code"},
        {"id": "c1", "label": "Shop", "source_file": "app.py",
         "source_location": "app.py:5", "file_type": "code", "_callable_class": True},
        {"id": "f1", "label": ".checkout()", "source_file": "app.py",
         "source_location": "app.py:9", "file_type": "code"},
        # rationale + node thiếu source_file: CodeGraph không tính là symbol.
        {"id": "r1", "label": "vì sao", "source_file": "app.py",
         "source_location": "app.py:1", "file_type": "rationale"},
        {"id": "x1", "label": "mồ côi", "source_location": "app.py:1",
         "file_type": "code"},
    ],
    "links": [],
}


class FakeScheduler:
    """Scheduler store tối thiểu: chỉ 2 hàm lane DB/state đọc."""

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


@pytest.fixture
def state_dir(tmp_path):
    return tmp_path / "state"


@pytest.fixture
def store(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    engine = connect(sqlite_url(state_dir / "web.sqlite3"))
    instance = Store(engine)
    instance.migrate()
    return instance


def _version(store):
    with store.engine.connect() as conn:
        return conn.execute(text("SELECT version FROM schema_version")).scalar_one()


def _columns(store):
    with store.engine.connect() as conn:
        rows = conn.execute(text("PRAGMA table_info(repos)")).fetchall()
    return {row[1] for row in rows}


# ------------------------------------------------------------------ migration
def test_migration_applies_v3_idempotently_and_keeps_rows(store):
    repo_id = store.add_repo("praxon", "/tmp/praxon", "https://github.com/x/praxon")
    assert _version(store) == 2
    assert "status" not in _columns(store)

    assert envs.apply_environments_migration(store.engine) == 3
    assert _version(store) == 3
    assert {"status", "clone_dir"} <= _columns(store)
    row = envs.environment_row(store, repo_id)
    assert row["status"] == "ready" and row["clone_dir"] == ""
    assert row["name"] == "praxon" and row["path"] == "/tmp/praxon"

    # Chạy lại: không đổi gì, không mất dữ liệu.
    assert envs.apply_environments_migration(store.engine) == 3
    assert envs.environment_row(store, repo_id)["name"] == "praxon"


def test_migration_requires_base_schema(state_dir):
    engine = connect(sqlite_url(state_dir / "web.sqlite3"))
    with pytest.raises(RuntimeError, match="Store.migrate"):
        envs.apply_environments_migration(engine)


def test_store_migrate_resets_version_but_ensure_restores_v3(store):
    """db.py's migrate() luôn ghi SCHEMA_VERSION=2 (đọc code, không đoán):
    v3 phải được áp lại sau mỗi lần migrate() — ensure làm việc đó."""
    assert envs.apply_environments_migration(store.engine) == 3
    assert store.migrate() == 2  # migrate() trả về 2 và ghi version về 2
    assert _version(store) == 2
    assert {"status", "clone_dir"} <= _columns(store)  # cột thì vẫn còn
    assert envs.ensure_environments_schema(store.engine) == 3
    assert _version(store) == 3


def test_rollback_drops_columns_and_keeps_base_rows(store, state_dir):
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    assert envs.mark_environment_ready(store, row["id"])

    assert envs.rollback_environments_migration(store.engine) == 2
    assert _version(store) == 2
    assert "status" not in _columns(store) and "clone_dir" not in _columns(store)
    kept = [r for r in store.repo_rows() if r["id"] == row["id"]]
    assert len(kept) == 1 and kept[0]["name"] == "kite"

    with pytest.raises(RuntimeError, match="v3"):
        envs.rollback_environments_migration(store.engine)
    # Áp lại sau rollback vẫn được.
    assert envs.apply_environments_migration(store.engine) == 3


@pytest.mark.skipif(not (shutil.which("initdb") or Path("/usr/lib/postgresql/16/bin/initdb").exists()),
                    reason="no Postgres binaries on this machine")
def test_migration_v3_works_on_postgres(tmp_path):
    """Stack thật chạy web trên Postgres (KITE_WEB_DB): migration v3 phải áp
    được ở đó, không chỉ SQLite — PRAGMA là cú pháp riêng của SQLite."""
    pytest.importorskip("psycopg")
    bin_dir = Path(shutil.which("initdb")).parent if shutil.which("initdb") else Path("/usr/lib/postgresql/16/bin")
    data, sock = tmp_path / "pg", tmp_path / "sock"
    sock.mkdir()
    if os.geteuid() == 0:
        pytest.skip("initdb refuses to run as root")
    subprocess.run([str(bin_dir / "initdb"), "-D", str(data), "-U", "kite", "--auth=trust"], check=True,
                   capture_output=True)
    port = 55433
    subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-l", str(tmp_path / "pg.log"),
                    "-o", f"-p {port} -k {sock} -c listen_addresses=''", "-w", "start"],
                   check=True, capture_output=True, timeout=120)
    try:
        subprocess.run([str(bin_dir / "createdb"), "-h", str(sock), "-p", str(port), "-U", "kite", "kite_web"],
                       check=True, capture_output=True)
        store = Store(connect(f"postgresql+psycopg://kite@/kite_web?host={sock}&port={port}"))
        assert store.migrate() == 2
        assert envs.ensure_environments_schema(store.engine) == 3
        assert envs.ensure_environments_schema(store.engine) == 3  # idempotent
        cols = {c["name"] for c in sqlalchemy.inspect(store.engine).get_columns("repos")}
        assert {"status", "clone_dir"} <= cols
        assert envs.rollback_environments_migration(store.engine) == 2
        assert envs.ensure_environments_schema(store.engine) == 3
        store.engine.dispose()
    finally:
        subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"], capture_output=True)


# ------------------------------------------------------------------ validation
@pytest.mark.parametrize("name", ["praxon", "my-repo_1.2", "a"])
def test_validate_environment_name_ok(name):
    assert envs.validate_environment_name(f"  {name} ") == name


@pytest.mark.parametrize("name", ["", "  ", "a b", "a/b", "a:b", "x" * 101, None, 123])
def test_validate_environment_name_bad(name):
    with pytest.raises(ValueError):
        envs.validate_environment_name(name)


@pytest.mark.parametrize("url", [
    "https://github.com/23521549-lang/kite",
    "https://github.com/23521549-lang/kite.git",
    "git@github.com:23521549-lang/kite.git",
    "file:///tmp/sample-repo",
    "ssh://git@github.com/23521549-lang/kite.git",
])
def test_validate_clone_url_ok(url):
    assert envs.validate_clone_url(f"  {url} ") == url


@pytest.mark.parametrize("url", [
    "", "github.com/x/y", "ftp://example.com/x",
    "https://user:secret@github.com/x/y",  # credential nhúng trong URL: cấm
    "https://@github.com/x/y",
    "https://", "https://github.com",
])
def test_validate_clone_url_bad(url):
    with pytest.raises(ValueError):
        envs.validate_clone_url(url)


# ------------------------------------------------------------------ URL-only lifecycle
def test_register_pending_ready_discard(store, state_dir):
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    assert row["status"] == "pending"
    assert row["url"] == "https://github.com/x/kite"
    assert row["path"] == str(Path(row["clone_dir"]) / "repo")
    assert Path(row["clone_dir"]).parent == state_dir / "envs"
    assert Path(row["clone_dir"]).name.startswith("clone-")
    assert not Path(row["clone_dir"]).exists()  # reserve chỉ đặt tên, chưa tạo

    assert envs.mark_environment_ready(store, row["id"]) is True
    assert envs.mark_environment_ready(store, row["id"]) is False  # đã ready
    assert envs.environment_row(store, row["id"])["status"] == "ready"

    # Row đã ready thì discard từ chối (phải xóa qua execute_environment_delete).
    assert envs.discard_pending_environment(store, row["id"]) is False
    assert envs.environment_row(store, row["id"]) is not None

    other = envs.register_pending_environment(
        store, name="kite2", url="https://github.com/x/kite2", state_dir=state_dir)
    assert envs.discard_pending_environment(store, other["id"]) is True
    assert envs.environment_row(store, other["id"]) is None
    assert envs.discard_pending_environment(store, other["id"]) is False


def test_register_duplicate_name_keeps_nothing(store, state_dir):
    envs.apply_environments_migration(store.engine)
    envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        envs.register_pending_environment(
            store, name="kite", url="https://github.com/x/other", state_dir=state_dir)
    assert not list((state_dir / "envs").glob("clone-*"))


def test_register_requires_v3(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    engine = connect(sqlite_url(state_dir / "web.sqlite3"))
    fresh = Store(engine)
    fresh.migrate()
    with pytest.raises(RuntimeError, match="migration v3"):
        envs.register_pending_environment(
            fresh, name="kite", url="https://github.com/x/kite", state_dir=state_dir)


def test_row_reads_work_before_migration(state_dir):
    state_dir.mkdir(parents=True, exist_ok=True)
    engine = connect(sqlite_url(state_dir / "web.sqlite3"))
    fresh = Store(engine)
    fresh.migrate()
    repo_id = fresh.add_repo("praxon", "/tmp/praxon", "")
    row = envs.environment_row(fresh, repo_id)
    assert row["status"] == "ready" and row["clone_dir"] == ""
    assert [r["name"] for r in envs.list_environment_rows(fresh)] == ["praxon"]
    assert envs.environment_row(fresh, 9999) is None


def test_reserve_clone_dir_unique(state_dir):
    first = envs.reserve_clone_dir(state_dir)
    second = envs.reserve_clone_dir(state_dir)
    assert first != second
    assert first[1] == first[0] / "repo"


# ------------------------------------------------------------------ delete
def test_delete_path_registered_leaves_folder(store, state_dir, tmp_path):
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    (repo / "marker.txt").write_text("của chủ, đừng xóa")
    repo_id = store.add_repo("local", str(repo), "")
    envs.apply_environments_migration(store.engine)

    plan = envs.plan_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is False
    assert plan["clone_parent"] is None and plan["guards_checked"] is True
    assert plan["blocked_reasons"] == []

    report = envs.execute_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert report == {"id": str(repo_id), "name": "local",
                      "removed_clone_dir": None, "removed_pat": False}
    assert (repo / "marker.txt").read_text() == "của chủ, đừng xóa"
    assert envs.environment_row(store, repo_id) is None


def test_delete_managed_clone_removes_folder_pat_and_keeps_codemap(store, state_dir):
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    clone_parent = Path(row["clone_dir"])
    (clone_parent / "repo").mkdir(parents=True)
    (clone_parent / "repo" / "README.md").write_text("clone")
    pat_path = state_dir / "secrets" / f"github_pat_{row['id']}"
    pat_path.parent.mkdir(parents=True, exist_ok=True)
    pat_path.write_text("sealed-pat")
    codemap = state_dir / "codemap" / str(row["id"]) / "graphify-out" / "graph.json"
    codemap.parent.mkdir(parents=True, exist_ok=True)
    codemap.write_text(json.dumps(STUB_GRAPH))

    plan = envs.plan_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is True
    assert plan["clone_parent"] == str(clone_parent)

    report = envs.execute_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert report["removed_clone_dir"] == str(clone_parent)
    assert report["removed_pat"] is True
    assert not clone_parent.exists() and not pat_path.exists()
    assert envs.environment_row(store, row["id"]) is None
    assert codemap.is_file()  # codemap không bị xóa theo env


def test_delete_legacy_row_derives_clone_from_path(store, state_dir):
    """Row do app.py hiện tại tạo (path clone-* nhưng clone_dir trống)."""
    envs.apply_environments_migration(store.engine)
    parent = state_dir / "envs" / "clone-abcdef123456"
    (parent / "repo").mkdir(parents=True)
    (parent / "repo" / "README.md").write_text("clone cũ")
    repo_id = store.add_repo("legacy", str(parent / "repo"), "https://github.com/x/old")

    plan = envs.plan_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is True
    assert plan["clone_parent"] == str(parent)
    envs.execute_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert not parent.exists()


def test_delete_blocked_by_session_and_task(store, state_dir):
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    clone_parent = Path(row["clone_dir"])
    (clone_parent / "repo").mkdir(parents=True)

    busy_session = FakeScheduler(
        sessions=[{"kite_session_id": "s1", "environment_id": str(row["id"]), "status": "active"}])
    plan = envs.plan_environment_delete(store, row["id"], state_dir, busy_session)
    assert plan["blocked_reasons"] and plan["active_sessions"] == 1
    with pytest.raises(envs.EnvironmentDeleteBlocked, match="session đang mở"):
        envs.execute_environment_delete(store, row["id"], state_dir, busy_session)
    assert clone_parent.exists() and envs.environment_row(store, row["id"]) is not None

    busy_task = FakeScheduler(
        tasks=[{"task_id": "t1", "environment_id": str(row["id"]), "state": "QUEUED"}])
    with pytest.raises(envs.EnvironmentDeleteBlocked, match="task đang chạy"):
        envs.execute_environment_delete(store, row["id"], state_dir, busy_task)

    # Task đã xong + session đã archive thì không chặn.
    done = FakeScheduler(
        sessions=[{"kite_session_id": "s1", "environment_id": str(row["id"]),
                   "status": "archived"}],
        tasks=[{"task_id": "t1", "environment_id": str(row["id"]), "state": "COMPLETED"}])
    assert envs.plan_environment_delete(store, row["id"], state_dir, done)["blocked_reasons"] == []
    envs.execute_environment_delete(store, row["id"], state_dir, done)
    assert not clone_parent.exists()


def test_delete_without_scheduler_fails_closed(store, state_dir):
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    plan = envs.plan_environment_delete(store, row["id"], state_dir, None)
    assert plan["guards_checked"] is False
    with pytest.raises(envs.EnvironmentDeleteBlocked, match="thiếu scheduler store"):
        envs.execute_environment_delete(store, row["id"], state_dir, None)
    assert envs.environment_row(store, row["id"]) is not None


def test_delete_unknown_env(store, state_dir):
    with pytest.raises(LookupError):
        envs.plan_environment_delete(store, 9999, state_dir, FakeScheduler())
    with pytest.raises(LookupError):
        envs.execute_environment_delete(store, 9999, state_dir, FakeScheduler())


def test_delete_refuses_outside_path_and_symlink(store, state_dir, tmp_path):
    envs.apply_environments_migration(store.engine)
    # Thư mục tên clone-* nhưng nằm ngoài <state>/envs: không phải clone của Kite.
    outside = tmp_path / "elsewhere" / "clone-abcdef123456"
    (outside / "repo").mkdir(parents=True)
    (outside / "repo" / "keep.txt").write_text("giữ lại")
    repo_id = store.add_repo("outside", str(outside / "repo"), "")
    plan = envs.plan_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is False
    envs.execute_environment_delete(store, repo_id, state_dir, FakeScheduler())
    assert (outside / "repo" / "keep.txt").is_file()

    # Symlink trỏ ra ngoài: resolve ra khỏi <state>/envs nên không tính là managed.
    real = tmp_path / "real-repo"
    real.mkdir()
    (real / "keep.txt").write_text("giữ lại")
    link_parent = state_dir / "envs" / "clone-abcdef123457"
    link_parent.parent.mkdir(parents=True, exist_ok=True)
    link_parent.mkdir(parents=True, exist_ok=True)
    os.symlink(real, link_parent / "repo", target_is_directory=True)
    repo_id2 = store.add_repo("linked", str(link_parent / "repo"), "")
    plan2 = envs.plan_environment_delete(store, repo_id2, state_dir, FakeScheduler())
    assert plan2["will_remove_clone_dir"] is False
    envs.execute_environment_delete(store, repo_id2, state_dir, FakeScheduler())
    assert (real / "keep.txt").is_file() and os.path.islink(link_parent / "repo")


def test_delete_refuses_clone_dir_symlink_recorded_in_row(store, state_dir, tmp_path):
    """Gap-3, chiều clone_dir đã ghi trong row: chính thư mục clone là
    symlink (trỏ ra ngoài) thì plan từ chối xóa, DELETE chỉ gỡ row."""
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    target = tmp_path / "target-repo"
    target.mkdir()
    (target / "keep.txt").write_text("giữ lại")
    clone_parent = Path(row["clone_dir"])
    clone_parent.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, clone_parent, target_is_directory=True)

    plan = envs.plan_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is False
    assert plan["clone_dir_unsafe_reason"] is not None
    assert "symlink" in plan["clone_dir_unsafe_reason"]

    report = envs.execute_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert report["removed_clone_dir"] is None
    assert (target / "keep.txt").is_file() and os.path.islink(clone_parent)
    assert envs.environment_row(store, row["id"]) is None


def test_delete_refuses_symlink_repo_inside_recorded_clone_dir(store, state_dir, tmp_path):
    """Gap-3: clone_dir là thư mục thật nhưng con `repo` bên trong là
    symlink ra ngoài thì plan cũng từ chối xóa."""
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    target = tmp_path / "target-repo"
    target.mkdir()
    (target / "keep.txt").write_text("giữ lại")
    clone_parent = Path(row["clone_dir"])
    clone_parent.mkdir(parents=True)
    os.symlink(target, clone_parent / "repo", target_is_directory=True)

    plan = envs.plan_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is False
    assert plan["clone_dir_unsafe_reason"] is not None
    assert "symlink" in plan["clone_dir_unsafe_reason"]
    envs.execute_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert (target / "keep.txt").is_file() and os.path.islink(clone_parent / "repo")


def test_delete_when_clone_folder_already_gone(store, state_dir):
    """Gap-3: thư mục clone đã mất trước khi xóa thì DELETE vẫn gỡ row,
    không báo lỗi, không bịa removed_clone_dir."""
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    assert not Path(row["clone_dir"]).exists()

    plan = envs.plan_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert plan["will_remove_clone_dir"] is True  # plan không kiểm sự tồn tại
    report = envs.execute_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert report == {"id": str(row["id"]), "name": "kite",
                      "removed_clone_dir": None, "removed_pat": False}
    assert envs.environment_row(store, row["id"]) is None


# ------------------------------------------------------------------ codemap nodes
def test_codemap_node_count(state_dir):
    graph_dir = state_dir / "codemap" / "7" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text(json.dumps(STUB_GRAPH))
    assert envs.codemap_node_count(state_dir, "7") == 3

    assert envs.codemap_node_count(state_dir, "8") is None  # chưa có graph
    (state_dir / "codemap" / "9" / "graphify-out").mkdir(parents=True)
    (state_dir / "codemap" / "9" / "graphify-out" / "graph.json").write_text("{ không phải json")
    assert envs.codemap_node_count(state_dir, "9") is None
    with pytest.raises(ValueError):
        envs.codemap_node_count(state_dir, "../7")


def test_codemap_node_count_matches_context_tab(state_dir, tmp_path):
    """Số node trên thẻ và số trong tab Ngữ cảnh đọc cùng một graph.json nên
    phải bằng nhau — kiểm bằng cách gọi cả hai đường đọc thật."""
    repo = tmp_path / "repo"
    repo.mkdir()
    graph_dir = state_dir / "codemap" / "7" / "graphify-out"
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.json").write_text(json.dumps(STUB_GRAPH))
    assert envs.codemap_node_count(state_dir, "7") == 3
    status = env_context.codemap_status(state_dir, "7", str(repo))
    assert status["status"] == "ready"
    assert status["symbols"]["total"] == 3
    assert status["symbols"]["total"] == envs.codemap_node_count(state_dir, "7")

    # Graph hỏng: thẻ không có số (None, không bịa 0), tab báo failed.
    (state_dir / "codemap" / "9" / "graphify-out").mkdir(parents=True)
    (state_dir / "codemap" / "9" / "graphify-out" / "graph.json").write_text("{ không phải json")
    assert envs.codemap_node_count(state_dir, "9") is None
    broken = env_context.codemap_status(state_dir, "9", str(repo))
    assert broken["status"] == "failed" and broken["error"] is not None


# ------------------------------------------------------------------ live repo status
def _make_repo(base: Path, *, mtime: float) -> Path:
    repo = base / "repo"
    (repo / ".git").mkdir(parents=True)
    fetch_head = repo / ".git" / "FETCH_HEAD"
    fetch_head.write_text("abc1234\t\tbranch 'main' of https://github.com/x/y\n")
    os.utime(fetch_head, (mtime, mtime))
    return repo


def test_fetch_head_mtime(tmp_path):
    repo = _make_repo(tmp_path, mtime=1_700_000_000.0)
    assert envs.fetch_head_mtime(repo) == 1_700_000_000.0
    assert envs.fetch_head_mtime(tmp_path / "nope") is None
    assert envs.fetch_head_mtime(None) is None
    empty = tmp_path / "empty"
    (empty / ".git").mkdir(parents=True)
    assert envs.fetch_head_mtime(empty) is None


def test_fetch_head_mtime_follows_gitdir_file(tmp_path):
    real_git = tmp_path / "real-git"
    real_git.mkdir()
    fetch_head = real_git / "FETCH_HEAD"
    fetch_head.write_text("abc\n")
    os.utime(fetch_head, (1_700_000_100.0, 1_700_000_100.0))
    repo = tmp_path / "worktree"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {real_git}\n")
    assert envs.fetch_head_mtime(repo) == 1_700_000_100.0


def test_summarize_repo_status(tmp_path):
    repo = _make_repo(tmp_path, mtime=1_700_000_000.0)
    status = {"branch": "main", "head": "abc1234", "changes": "(không có thay đổi)",
              "recent_commits": "abc1234 sửa lỗi\ndef5678 thêm test\n"}
    out = envs.summarize_repo_status(status, repo)
    assert out == {"branch": "main", "head": "abc1234", "clean": True,
                   "last_sync": 1_700_000_000.0,
                   "recent_commits": ["abc1234 sửa lỗi", "def5678 thêm test"]}

    dirty = envs.summarize_repo_status({**status, "changes": " M a.py"}, repo)
    assert dirty["clean"] is False
    unknown = envs.summarize_repo_status({"branch": "main"}, repo)
    assert unknown["clean"] is None  # không có key changes: chưa biết, không đoán False
    assert unknown["last_sync"] == 1_700_000_000.0
    missing = envs.summarize_repo_status(None, tmp_path / "nope")
    assert missing == {"branch": None, "head": None, "clean": None,
                       "last_sync": None, "recent_commits": []}


# ------------------------------------------------------------------ counts + card
def test_environment_counts():
    scheduler = FakeScheduler(
        sessions=[
            {"kite_session_id": "s1", "environment_id": "7", "status": "active"},
            {"kite_session_id": "s2", "environment_id": "7", "status": "archived"},
            {"kite_session_id": "s3", "environment_id": "8", "status": "active"},
        ],
        tasks=[
            {"task_id": "t1", "environment_id": "7"},
            {"task_id": "t2", "environment_id": "7"},
            {"task_id": "t3", "environment_id": "8"},
        ])
    assert envs.environment_counts(scheduler, 7) == {"session_count": 1, "task_count": 2}
    assert envs.environment_counts(scheduler, "8") == {"session_count": 1, "task_count": 1}
    assert envs.environment_counts(None, 7) == {"session_count": None, "task_count": None}


def test_describe_environment(tmp_path):
    repo = _make_repo(tmp_path, mtime=1_700_000_000.0)
    row = {"id": 7, "name": "kite", "path": str(repo),
           "url": "https://github.com/x/kite", "description": "repo chính",
           "created_at": 1_700_000_000.0, "status": "ready", "clone_dir": ""}
    card = envs.describe_environment(
        row, session_count=2, task_count=5, codemap_nodes=123,
        repo_status={"branch": "main", "head": "abc1234",
                     "changes": "(không có thay đổi)", "recent_commits": ""})
    assert card["id"] == "7" and card["kind"] == "github"
    assert card["branch"] == "main" and card["clean"] is True
    assert card["last_sync"] == 1_700_000_000.0
    assert card["session_count"] == 2 and card["task_count"] == 5
    assert card["codemap_nodes"] == 123 and card["managed_clone"] is False
    assert "cost_usd" not in card and "lesson_count" not in card

    # Không có số liệu thì giữ None, không bịa 0.
    bare = envs.describe_environment(row)
    assert bare["session_count"] is None and bare["codemap_nodes"] is None
    assert bare["clean"] is None and bare["branch"] is None

    managed_row = {**row, "clone_dir": "/state/envs/clone-abcdef123456"}
    assert envs.describe_environment(managed_row)["managed_clone"] is True


# ------------------------------------------------------------------ probe: không rò PAT
def test_store_never_returns_pat_content(store, state_dir):
    """Probe rò secret: nội dung PAT (file sealed) không bao giờ xuất hiện
    trong bất kỳ dict nào store trả về — plan chỉ mang đường dẫn file."""
    envs.apply_environments_migration(store.engine)
    row = envs.register_pending_environment(
        store, name="kite", url="https://github.com/x/kite", state_dir=state_dir)
    envs.mark_environment_ready(store, row["id"])
    (Path(row["clone_dir"]) / "repo").mkdir(parents=True)
    pat_path = state_dir / "secrets" / f"github_pat_{row['id']}"
    pat_path.parent.mkdir(parents=True, exist_ok=True)
    secret = "ghp_PROBE_SECRET_9f3k7"
    pat_path.write_text(secret)

    plan = envs.plan_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert secret not in repr(plan)
    assert plan["pat_path"] == str(pat_path)  # chỉ đường dẫn, không nội dung
    card = envs.describe_environment(
        envs.environment_row(store, row["id"]), state_dir=state_dir)
    assert secret not in repr(card)
    assert secret not in repr(envs.list_environment_rows(store))
    report = envs.execute_environment_delete(store, row["id"], state_dir, FakeScheduler())
    assert secret not in repr(report) and report["removed_pat"] is True
