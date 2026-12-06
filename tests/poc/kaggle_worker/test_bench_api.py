"""Bench page back end (``poc/kaggle_worker/web/bench_api.py``).

Most tests run the router on its own FastAPI app with a fake ``ctx``/``ops``
(no gateway, no worker, no runner); ``test_router_is_mounted_in_real_create_app``
additionally proves the wave integration mounted it in ``create_app``
(``poc/kaggle_worker/web/app.py``). A run is therefore never executed
here; the tests assert the gates, the delegation to ``ops.bench_start``
and the recorded run index — the real runner path is "chưa kiểm trên
runner thật".
"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import bench_criteria as bc  # noqa: E402
from poc.kaggle_worker import bench_importers as bi  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import bench_store as bs  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router  # noqa: E402


class FakeOps:
    """``ctx.ops()`` as the router uses it: ``db_path``, ``bench_start``,
    ``logged`` (same shape as the ``FakeOps`` in ``test_web.py``)."""

    def __init__(self, state_dir: Path, db_path: Path | None = None):
        self.state_dir = state_dir
        self.db_path = db_path
        self.calls: list[tuple] = []

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append((tool, args, kwargs))
        return await method(*args, **kwargs)

    async def bench_start(self, confirm=False, label="", suites="code", models="",
                          repo_source="", polyglot="", polyglot_count=0, worker="",
                          network_hosts=None, network_ack=False, bench_root=""):
        self.calls.append(("bench_start", label, suites, models, worker, bench_root))
        return {"started": confirm, "out": str(self.state_dir / "bench" / label)}


@pytest.fixture
def site(tmp_path):
    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    audit_calls: list[tuple] = []
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: audit_calls.append(args)))
    return {"client": TestClient(app), "ctx": ctx, "ops": ops,
            "audit": audit_calls, "path": tmp_path}


def _sets(client):
    response = client.get("/api/bench/sets")
    assert response.status_code == 200, response.text
    return {s["id"]: s for s in response.json()["sets"]}


V1_TASKS_JSON = [
    {"id": "md-custom-1", "goal": "Viết hàm cộng hai số.", "kind": "code", "language": "vi",
     "axes": ["Coding"], "difficulty": "easy",
     "timeouts": {"agent": 600, "test": 300}, "environment": {},
     "files": {"add.py": "def add(a, b):\n    raise NotImplementedError\n"},
     "tests": {"test_add.py": "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}},
    {"id": "md-custom-2", "goal": "Trả lời câu hỏi về repo.", "kind": "scenario", "language": "vi",
     "axes": ["Suy luận"], "difficulty": "easy",
     "timeouts": {"agent": 600, "test": 300}, "environment": {},
     "scenario": {"prompt": "Repo này làm gì?", "expect": []}},
]

MD_TASKS = """# Bộ bench thử

## md-task-1

Viết hàm trừ hai số, có test đi kèm.

## md-task-2

Giải thích vì sao test này fail.

## md-task-trong

"""


# ------------------------------------------------------------------ sets list
def test_sets_list_builtin_counts(site):
    sets = _sets(site["client"])
    assert sets["kite"]["task_count"] == 24  # SCENARIOS L01-L24, counted from the code
    assert sets["kite"]["kind"] == "kite"
    assert sets["terminal-bench"]["dataset_total"] == 89
    assert sets["terminal-bench"]["imported"] == 0
    assert sets["swe-bench"]["dataset_total"] == 500
    assert sets["swe-bench"]["imported"] == 0
    assert sets["terminal-bench"]["task_count"] == 0


def test_sets_list_counts_imported_terminal_bench(site):
    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    result = bi.import_terminal_bench(src, site["path"] / "bench-tasks")
    assert result.ok
    sets = _sets(site["client"])
    assert sets["terminal-bench"]["imported"] == 1
    assert sets["terminal-bench"]["task_count"] == 1


def test_sets_report_runnable_and_run_refuses_zero_runnable(site):
    """Số task hiện cho người dùng phải là số task CHẠY ĐƯỢC thật (đã nạp
    trên đĩa), không phải cỡ danh nghĩa của bộ gốc (89/500) hay số bài
    trong file lúc nhập. ``runnable`` là số đó: Kite = kịch bản nội bộ +
    bài v1; bộ ngoài/tự thêm = bài đã nạp hợp lệ trên đĩa. Bộ có
    ``runnable == 0`` thì chạy phải bị từ chối 409 kể cả khi
    ``task_count`` đã lưu còn > 0 (task trên đĩa đã mất)."""
    sets = _sets(site["client"])
    assert sets["kite"]["runnable"] == 24  # 24 kịch bản, chưa có bài v1
    assert sets["terminal-bench"]["runnable"] == 0
    assert sets["swe-bench"]["runnable"] == 0
    response = site["client"].post("/api/bench/sets/terminal-bench/run", json={})
    assert response.status_code == 409, response.text
    # Bộ tự thêm còn task_count đã lưu = 2 nhưng không còn thư mục task
    # nào trên đĩa: runnable phải là 0 và chạy phải bị từ chối.
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.add_set("Bộ ma", "external", 2, source="",
                      added_at="2026-12-03", set_id="bo-ma")
    finally:
        store.close()
    sets = _sets(site["client"])
    assert sets["bo-ma"]["task_count"] == 2
    assert sets["bo-ma"]["runnable"] == 0
    response = site["client"].post("/api/bench/sets/bo-ma/run", json={})
    assert response.status_code == 409, response.text


def test_sets_task_count_loaded_contract(site):
    """Contract V5-2: ``task_count_loaded`` là số task THẬT chạy được ngay
    (số chính cho FE); ``source_total``/``source_name`` là thông tin bộ gốc
    danh nghĩa, tách bạch. Bộ chưa nạp task nào thì loaded == 0 dù bộ gốc
    có 89/500 bài; bench nội bộ Kite loaded đúng số kịch bản thật trong mã
    (24, L01-L24). ``runnable`` giữ làm alias tương thích của loaded."""
    sets = _sets(site["client"])
    kite = sets["kite"]
    assert kite["task_count_loaded"] == 24
    assert kite["scenario_count"] == 24
    assert kite["v1_task_count"] == 0
    assert kite["source_total"] is None and kite["source_name"] is None
    tb = sets["terminal-bench"]
    assert tb["task_count_loaded"] == 0
    assert tb["source_total"] == 89 and "Terminal-Bench" in tb["source_name"]
    swe = sets["swe-bench"]
    assert swe["task_count_loaded"] == 0
    assert swe["source_total"] == 500 and "SWE-bench" in swe["source_name"]
    for entry in sets.values():
        assert entry["runnable"] == entry["task_count_loaded"]


def test_sets_list_reports_invalid_task_count(site):
    """Pha 3 (Việc 5-A): the run gate refuses a set with an on-disk invalid
    task (409), so the set list must say so up front — ``invalid_task_count``
    mirrors the gate's own count (the set detail's not-ok tasks), letting
    the page lock the run button with the real reason instead of letting
    the owner click into a 409. A task broken on disk after import counts;
    a task skipped at import (never claimed by the set) does not."""
    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    sets = _sets(site["client"])
    assert sets[set_id]["invalid_task_count"] == 0
    assert sets["kite"]["invalid_task_count"] == 0
    task_yaml = site["path"] / "bench-tasks" / "md-custom-1" / "task.yaml"
    data = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    data["axis"] = "Trục Lạ"
    task_yaml.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    sets = _sets(site["client"])
    assert sets[set_id]["invalid_task_count"] == 1
    assert sets[set_id]["task_count_loaded"] == 1
    detail = site["client"].get(f"/api/bench/sets/{set_id}").json()
    assert detail["invalid_task_count"] == 1
    assert sum(1 for t in detail["tasks"] if not t["ok"]) == 1
    # A claimed task folder deleted from disk is invalid too (missing_file).
    import shutil

    shutil.rmtree(site["path"] / "bench-tasks" / "md-custom-2")
    sets = _sets(site["client"])
    assert sets[set_id]["invalid_task_count"] == 2
    assert sets[set_id]["task_count_loaded"] == 0


def test_sets_list_reports_broken_task_dirs(site):
    """Pha 3 (Việc 5-A): a broken task dir (files/tests without task.yaml)
    blocks every run through the global gate, so GET /api/bench/sets
    reports the broken dir names at top level for the page to show as a
    run-lock reason on every card."""
    response = site["client"].get("/api/bench/sets")
    assert response.json()["broken_task_dirs"] == []
    broken = site["path"] / "bench-tasks" / "bai-hong" / "files"
    broken.mkdir(parents=True)
    (broken / "x.txt").write_text("x", encoding="utf-8")
    response = site["client"].get("/api/bench/sets")
    assert response.json()["broken_task_dirs"] == ["bai-hong"]


def test_sets_routes_scan_disk_off_the_event_loop():
    """Pha 3 (Việc 5-A): listing sets scans every task folder on disk
    (YAML parse per task). Running that scan inside the async handler
    blocks the whole web event loop — with many task folders on disk
    even /api/health and login stall behind one sets call. The sets
    list and detail routes therefore scan in a worker thread, the
    same way the runs route already does."""
    import inspect

    from poc.kaggle_worker.web import bench_api

    source = inspect.getsource(bench_api.create_router)
    assert "asyncio.to_thread(_sets_payload" in source
    assert "asyncio.to_thread(describe_set" in source


def test_sets_scan_is_cached_until_task_folders_change(site, monkeypatch):
    """Pha 3 (Việc 5-A, L3): one sets call parses every task.yaml on
    disk (twice per task: loader + raw provenance read) — with hundreds
    of task folders that scan alone takes seconds of CPU and every
    page load repeats it. The scan result is therefore cached behind a
    cheap on-disk fingerprint (task.yaml stat + content digest +
    files/tests presence): repeat list/detail calls reuse it, and any
    task-folder change rescans."""
    from poc.kaggle_worker.web import bench_api

    real_discover = bench_api.bench_loader.discover_tasks
    calls: list[int] = []

    def counting_discover(root):
        calls.append(1)
        return real_discover(root)

    monkeypatch.setattr(bench_api.bench_loader, "discover_tasks",
                        counting_discover)
    _sets(site["client"])
    _sets(site["client"])
    site["client"].get("/api/bench/sets/kite")
    assert len(calls) == 1

    root = site["path"] / "bench-tasks" / "kite-v1-cache"
    (root / "files").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "task.yaml").write_text(yaml.safe_dump({
        "id": "kite-v1-cache", "goal": "Viết hàm cộng hai số.",
        "kind": "code", "language": "vi", "axes": ["Coding"],
        "difficulty": "easy", "timeouts": {"agent": 600, "test": 300},
        "environment": {}}, allow_unicode=True), encoding="utf-8")
    sets = _sets(site["client"])
    assert len(calls) == 2
    assert sets["kite"]["v1_task_count"] == 1


def _write_kite_v1_task(state: Path, task_id: str, goal: str = "Goal AAAA") -> Path:
    root = state / "bench-tasks" / task_id
    (root / "files").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "task.yaml").write_text(yaml.safe_dump({
        "id": task_id, "goal": goal, "kind": "code", "language": "vi",
        "axes": ["Coding"], "difficulty": "easy",
        "timeouts": {"agent": 600, "test": 300}, "environment": {}},
        allow_unicode=True), encoding="utf-8")
    return root


def test_sets_scan_sees_task_yaml_edit_with_same_size_and_mtime(site):
    """Sanity vòng 3 (cache quét bài): sửa nội dung task.yaml mà giữ
    nguyên kích thước byte và mtime (cp -p khôi phục bản sao, editor
    giữ timestamp) vẫn là thư mục bài đã đổi trên đĩa — danh sách phải
    thấy nội dung mới, không trả hàng cache cũ. Chữ ký chỉ gồm
    stat (ino/mtime/size) không phân biệt được ca này."""
    import os

    root = _write_kite_v1_task(site["path"], "kite-v1-samesize")
    detail = site["client"].get("/api/bench/sets/kite").json()
    goals = {t["id"]: t["goal"] for t in detail["tasks"]}
    assert goals["kite-v1-samesize"] == "Goal AAAA"

    task_yaml = root / "task.yaml"
    before = task_yaml.stat()
    edited = task_yaml.read_bytes().replace(b"AAAA", b"BBBB")
    assert len(edited) == before.st_size
    task_yaml.write_bytes(edited)
    os.utime(task_yaml, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert task_yaml.stat().st_mtime_ns == before.st_mtime_ns

    detail = site["client"].get("/api/bench/sets/kite").json()
    goals = {t["id"]: t["goal"] for t in detail["tasks"]}
    assert goals["kite-v1-samesize"] == "Goal BBBB"


def test_sets_scan_sees_task_folder_removed(site):
    """Sanity vòng 3 (cache quét bài): xóa thư mục bài trên đĩa thì
    lần liệt kê kế tiếp không còn bài đó (chữ ký mất một mục)."""
    import shutil

    _write_kite_v1_task(site["path"], "kite-v1-giu")
    _write_kite_v1_task(site["path"], "kite-v1-xoa")
    assert _sets(site["client"])["kite"]["v1_task_count"] == 2
    shutil.rmtree(site["path"] / "bench-tasks" / "kite-v1-xoa")
    sets = _sets(site["client"])
    assert sets["kite"]["v1_task_count"] == 1
    detail = site["client"].get("/api/bench/sets/kite").json()
    assert "kite-v1-xoa" not in {t["id"] for t in detail["tasks"]}


def test_sets_scan_invalid_count_follows_tests_and_files_dirs(site):
    """Sanity vòng 3 (cache quét bài): tính hợp lệ của bài kind=code
    phụ thuộc sự TỒN TẠI của files/ và tests/ (bench_standard chỉ
    kiểm is_dir, không đọc nội dung test). Xóa tests/ hay files/ phải
    làm invalid_task_count đổi ngay ở lần liệt kê kế tiếp; sửa nội
    dung file trong tests/ không đổi tính hợp lệ (đúng ngữ nghĩa
    validator, không phải cache cũ)."""
    import shutil

    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-cache.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    assert _sets(site["client"])[set_id]["invalid_task_count"] == 0

    task_dir = site["path"] / "bench-tasks" / "md-custom-1"
    (task_dir / "tests" / "test_add.py").write_text(
        "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 99\n",
        encoding="utf-8")
    assert _sets(site["client"])[set_id]["invalid_task_count"] == 0

    shutil.rmtree(task_dir / "tests")
    sets = _sets(site["client"])
    assert sets[set_id]["invalid_task_count"] == 1
    assert sets[set_id]["task_count_loaded"] == 1

    (task_dir / "tests").mkdir()
    assert _sets(site["client"])[set_id]["invalid_task_count"] == 0

    shutil.rmtree(task_dir / "files")
    assert _sets(site["client"])[set_id]["invalid_task_count"] == 1


def test_sets_scan_single_flight_under_concurrent_calls(site, monkeypatch):
    """Sanity vòng 3 (cache quét bài): nhiều lần gọi đồng thời khi
    cache lạnh chỉ quét đĩa đúng một lần (single-flight) và mọi
    người gọi nhận cùng một kết quả nhất quán."""
    import time as time_module

    from poc.kaggle_worker.web import bench_api

    _write_kite_v1_task(site["path"], "kite-v1-song-song")
    real_discover = bench_api.bench_loader.discover_tasks
    calls: list[int] = []

    def slow_discover(root):
        calls.append(1)
        time_module.sleep(0.2)
        return real_discover(root)

    monkeypatch.setattr(bench_api.bench_loader, "discover_tasks", slow_discover)
    root = site["path"] / "bench-tasks"
    bench_api._TASK_SCAN_CACHE.pop(str(root), None)

    barrier = threading.Barrier(4)
    results: list[list[dict]] = []

    def call() -> None:
        barrier.wait(timeout=10)
        results.append(bench_api._list_task_folders(site["path"]))

    threads = [threading.Thread(target=call) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(results) == 4
    assert len(calls) == 1
    assert all(rows == results[0] for rows in results)
    assert [row["id"] for row in results[0]] == ["kite-v1-song-song"]


def test_sets_scan_does_not_cache_disk_change_made_mid_scan(site, monkeypatch):
    """Sanity vòng 3 (cache quét bài): đĩa đổi GIỮA lúc quét thì kết
    quả của lần quét đó không được vào cache — lần gọi kế tiếp phải
    quét lại và thấy trạng thái mới, không bị hàng cache không ổn
    định che mất."""
    from poc.kaggle_worker.web import bench_api

    _write_kite_v1_task(site["path"], "kite-v1-truoc")
    real_discover = bench_api.bench_loader.discover_tasks
    calls: list[int] = []

    def discover_then_change(root):
        calls.append(1)
        rows = real_discover(root)
        if len(calls) == 1:
            _write_kite_v1_task(site["path"], "kite-v1-giua-scan")
        return rows

    monkeypatch.setattr(bench_api.bench_loader, "discover_tasks",
                        discover_then_change)
    root = site["path"] / "bench-tasks"
    bench_api._TASK_SCAN_CACHE.pop(str(root), None)

    first = bench_api._list_task_folders(site["path"])
    assert [row["id"] for row in first] == ["kite-v1-truoc"]
    second = bench_api._list_task_folders(site["path"])
    assert len(calls) == 2  # quét lại: kết quả không ổn định không vào cache
    assert {row["id"] for row in second} == {"kite-v1-truoc", "kite-v1-giua-scan"}
    third = bench_api._list_task_folders(site["path"])
    assert len(calls) == 2  # trạng thái ổn định thì cache lại được dùng
    assert third == second


def test_sets_scan_cached_rows_cannot_be_poisoned_by_caller_mutation(site):
    """Sanity vòng 3 (cache quét bài): hàng trả về từ cache phải là
    bản sao sâu — người gọi sửa list lồng nhau (axes/errors) của
    hàng mình nhận không được làm bẩn cache cho lần gọi sau."""
    from poc.kaggle_worker.web import bench_api

    _write_kite_v1_task(site["path"], "kite-v1-doc-cache")
    rows = bench_api._list_task_folders(site["path"])
    assert rows[0]["axes"] == ["Coding"]
    rows[0]["axes"].append("Trục Độc")
    rows[0]["errors"].append({"field": "x", "code": "doc", "message": "doc"})
    fresh = bench_api._list_task_folders(site["path"])
    assert fresh[0]["axes"] == ["Coding"]
    assert fresh[0]["errors"] == []


def test_delete_then_recreate_same_name_set_lists_fresh_tasks(site):
    """Sanity vòng 3 (cache quét bài × DELETE): xóa bộ tự thêm thì
    list_sets không còn bộ đó; tạo lại bộ cùng tên (cùng id bài,
    nội dung bài khác) thì hiện đúng nội dung mới — cache quét bài
    không được trả hàng của bộ đã xóa."""
    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-cache.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    assert _sets(site["client"])[set_id]["task_count_loaded"] == 2

    deleted = site["client"].delete(f"/api/bench/sets/{set_id}")
    assert deleted.status_code == 200, deleted.text
    assert set_id not in _sets(site["client"])
    assert site["client"].get(f"/api/bench/sets/{set_id}").status_code == 404

    changed = [dict(task) for task in V1_TASKS_JSON]
    changed[0] = dict(changed[0], goal="Viết hàm nhân hai số.")
    recreated = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-cache.json", json.dumps(changed),
                                           "application/json")})
    assert recreated.status_code == 201, recreated.text
    assert recreated.json()["id"] == set_id
    sets = _sets(site["client"])
    assert sets[set_id]["task_count_loaded"] == 2
    assert sets[set_id]["invalid_task_count"] == 0
    detail = site["client"].get(f"/api/bench/sets/{set_id}").json()
    goals = {t["id"]: t["goal"] for t in detail["tasks"]}
    assert goals["md-custom-1"] == "Viết hàm nhân hai số."


def test_sets_scan_sees_plain_task_yaml_edit(site):
    """Sanity vòng 3 (cache quét bài, ca a): sửa nội dung task.yaml
    theo cách thường (size và mtime đều đổi) thì lần liệt kê kế tiếp
    thấy nội dung mới ngay — cache không được giữ hàng cũ."""
    root = _write_kite_v1_task(site["path"], "kite-v1-sua-thuong")
    detail = site["client"].get("/api/bench/sets/kite").json()
    goals = {t["id"]: t["goal"] for t in detail["tasks"]}
    assert goals["kite-v1-sua-thuong"] == "Goal AAAA"

    task_yaml = root / "task.yaml"
    data = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    data["goal"] = "Goal AAAA da sua dai hon ban cu"
    task_yaml.write_text(yaml.safe_dump(data, allow_unicode=True),
                         encoding="utf-8")
    detail = site["client"].get("/api/bench/sets/kite").json()
    goals = {t["id"]: t["goal"] for t in detail["tasks"]}
    assert goals["kite-v1-sua-thuong"] == "Goal AAAA da sua dai hon ban cu"


def test_sets_scan_corrupt_and_missing_task_yaml_after_warm_cache(site):
    """Sanity vòng 3 (cache quét bài, ca c): sau khi cache đã ấm, làm
    hỏng task.yaml (YAML vỡ) phải làm invalid_task_count đổi ngay;
    xóa hẳn task.yaml (còn files/+tests/) phải làm bài biến mất khỏi
    danh sách và thư mục hiện trong broken_task_dirs; khôi phục thì
    hợp lệ lại. Không ca nào được trả hàng cache cũ hay 500."""
    import shutil

    root = _write_kite_v1_task(site["path"], "kite-v1-hong")
    assert _sets(site["client"])["kite"]["invalid_task_count"] == 0

    (root / "task.yaml").write_text("id: [unclosed\n  goal: {{",
                                    encoding="utf-8")
    sets = _sets(site["client"])
    assert sets["kite"]["invalid_task_count"] == 1
    assert sets["kite"]["v1_task_count"] == 0

    (root / "task.yaml").unlink()
    response = site["client"].get("/api/bench/sets")
    assert response.status_code == 200, response.text
    assert response.json()["broken_task_dirs"] == ["kite-v1-hong"]
    sets = {s["id"]: s for s in response.json()["sets"]}
    assert sets["kite"]["v1_task_count"] == 0

    shutil.rmtree(root)
    _write_kite_v1_task(site["path"], "kite-v1-hong")
    response = site["client"].get("/api/bench/sets")
    assert response.json()["broken_task_dirs"] == []
    sets = {s["id"]: s for s in response.json()["sets"]}
    assert sets["kite"]["invalid_task_count"] == 0
    assert sets["kite"]["v1_task_count"] == 1


def test_sets_scan_duplicate_id_appears_and_clears(site):
    """Sanity vòng 3 (cache quét bài, ca b): thêm thư mục bài thứ hai
    trùng id với bài đang có phải làm invalid_task_count đổi ngay
    (duplicate_id của loader là quan hệ giữa các thư mục, chữ ký theo
    từng thư mục phải bắt được); xóa thư mục trùng thì về hợp lệ."""
    import shutil

    _write_kite_v1_task(site["path"], "kite-v1-goc")
    assert _sets(site["client"])["kite"]["invalid_task_count"] == 0

    dup = _write_kite_v1_task(site["path"], "kite-v1-trung")
    task_yaml = dup / "task.yaml"
    data = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    data["id"] = "kite-v1-goc"
    task_yaml.write_text(yaml.safe_dump(data, allow_unicode=True),
                         encoding="utf-8")
    sets = _sets(site["client"])
    assert sets["kite"]["invalid_task_count"] == 1
    detail = site["client"].get("/api/bench/sets/kite").json()
    # Loader giữ thư mục đầu tiên theo thứ tự tên, thư mục sau nhận
    # duplicate_id và hàng của nó mang tên thư mục (task không nạp
    # được nên không có id) — đúng một hàng không ok, lỗi duplicate_id.
    not_ok = [t for t in detail["tasks"] if not t["ok"]]
    assert len(not_ok) == 1
    assert any(e["code"] == "duplicate_id" for e in not_ok[0]["errors"])

    shutil.rmtree(dup)
    assert _sets(site["client"])["kite"]["invalid_task_count"] == 0


def test_sets_scan_survives_bench_tasks_root_removed_and_recreated(site):
    """Sanity vòng 3 (cache quét bài): xóa toàn bộ gốc bench-tasks
    thì danh sách vẫn trả 200 với 0 bài v1 (không crash, không hàng
    cache cũ); tạo lại bài dưới gốc mới thì thấy ngay."""
    import shutil

    _write_kite_v1_task(site["path"], "kite-v1-truoc-xoa")
    assert _sets(site["client"])["kite"]["v1_task_count"] == 1

    shutil.rmtree(site["path"] / "bench-tasks")
    response = site["client"].get("/api/bench/sets")
    assert response.status_code == 200, response.text
    assert response.json()["broken_task_dirs"] == []
    sets = {s["id"]: s for s in response.json()["sets"]}
    assert sets["kite"]["v1_task_count"] == 0

    _write_kite_v1_task(site["path"], "kite-v1-sau-tao-lai")
    sets = _sets(site["client"])
    assert sets["kite"]["v1_task_count"] == 1
    detail = site["client"].get("/api/bench/sets/kite").json()
    assert "kite-v1-sau-tao-lai" in {t["id"] for t in detail["tasks"]}


def test_kite_loaded_counts_v1_tasks_on_disk(site):
    """Bài v1 nội bộ nạp thật trên đĩa (không provenance, không tag bộ
    khác) cộng vào loaded của Kite: 24 kịch bản + 1 bài v1 = 25, và số
    này khớp số task ``ok`` trong detail của chính bộ Kite."""
    root = site["path"] / "bench-tasks" / "kite-v1-1"
    (root / "files").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "files" / "add.py").write_text(
        "def add(a, b):\n    raise NotImplementedError\n", encoding="utf-8")
    (root / "tests" / "test_add.py").write_text(
        "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        encoding="utf-8")
    (root / "task.yaml").write_text(yaml.safe_dump({
        "id": "kite-v1-1", "goal": "Viết hàm cộng hai số.", "kind": "code",
        "language": "vi", "axes": ["Coding"], "difficulty": "easy",
        "timeouts": {"agent": 600, "test": 300}, "environment": {}},
        allow_unicode=True), encoding="utf-8")
    sets = _sets(site["client"])
    assert sets["kite"]["v1_task_count"] == 1
    assert sets["kite"]["task_count_loaded"] == 25
    detail = site["client"].get("/api/bench/sets/kite").json()
    assert detail["task_count_loaded"] == 25
    assert sum(1 for t in detail["tasks"] if t["ok"]) == 25


def test_custom_set_loaded_counts_its_imported_tasks(site):
    """Bộ tự thêm nạp task Terminal-Bench qua zip: task thuộc bộ này theo
    membership (bộ đã nạp nó — detail liệt kê nó) nên loaded của bộ phải
    là 1, không phải 0; provenance Terminal-Bench vẫn đếm nó ở bộ ngoài
    cho ngữ nghĩa chấm %. Bộ có task thật thì chạy không bị chặn 409."""
    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in sorted(src.rglob("*")):
            if path.is_file():
                archive.write(path, f"tb-hello/{path.relative_to(src)}")
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("tb.zip", buffer.getvalue(), "application/zip")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count_loaded"] == 1 and body["source_total"] == 1
    sets = _sets(site["client"])
    assert sets[body["id"]]["task_count_loaded"] == 1
    assert sets[body["id"]]["imported"] == 1
    assert sets["terminal-bench"]["task_count_loaded"] == 1
    run = site["client"].post(f"/api/bench/sets/{body['id']}/run", json={})
    assert run.status_code == 200, run.text


def test_create_response_loaded_vs_source_total(site):
    """Response tạo bộ tách bạch loaded (đã nạp chạy được) khỏi
    source_total (tổng bài trong file): nhập 2 bài, 1 bài lỗi bị bỏ qua
    thì loaded == 1, source_total == 2 — cả ở response lẫn danh sách."""
    tasks = [V1_TASKS_JSON[0],
             {**V1_TASKS_JSON[1], "axes": ["Không phải trục"]}]
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(tasks),
                                           "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count_loaded"] == 1 and body["source_total"] == 2
    assert body["task_count"] == 2 and body["imported"] == 1  # trường cũ giữ nguyên
    entry = _sets(site["client"])[body["id"]]
    assert entry["task_count_loaded"] == 1 and entry["source_total"] == 2


def test_pending_swe_loaded_zero_source_total_counts_instances(site):
    """Bộ SWE chờ checkout: chưa nạp được bài nào nên loaded == 0, còn
    source_total là số instance trong file đã nhận."""
    instance = _swe_instance()
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count_loaded"] == 0 and body["source_total"] == 1
    entry = _sets(site["client"])[body["id"]]
    assert entry["task_count_loaded"] == 0 and entry["source_total"] == 1
    assert entry["pending_count"] == 1


def test_set_detail_kite_lists_24_scenarios(site):
    response = site["client"].get("/api/bench/sets/kite")
    assert response.status_code == 200, response.text
    body = response.json()
    scenarios = [t for t in body["tasks"] if t["kind"] == "scenario"]
    assert len(scenarios) == 24
    assert scenarios[0]["id"] == "L01" and scenarios[-1]["id"] == "L24"
    # v2: every lead scenario declares exactly one primary axis.
    assert all(t["axis"] in bc.AXES and t["axes"] == [t["axis"]] for t in scenarios)
    by_id = {t["id"]: t["axis"] for t in scenarios}
    assert by_id["L01"] == "Đúng việc" and by_id["L02"] == "Phân tích"
    assert by_id["L19"] == "Suy luận" and by_id["L24"] == "Trí nhớ"


def test_set_detail_unknown_404(site):
    assert site["client"].get("/api/bench/sets/khong-co").status_code == 404


def test_set_detail_tasks_carry_goal(site):
    """Pha 2 (Việc 5): detail tasks carry each task's goal (folder tasks
    included, not only the internal scenarios) so the page's task list
    can show what a task asks instead of a bare id."""
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-goal.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert response.status_code == 201, response.text
    detail = site["client"].get(f"/api/bench/sets/{response.json()['id']}").json()
    goals = {t["id"]: t.get("goal") for t in detail["tasks"]}
    assert goals.get(V1_TASKS_JSON[0]["id"]) == V1_TASKS_JSON[0]["goal"][:200], detail


# ------------------------------------------------------------------ add a bench
def test_create_set_from_json_v1(site):
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_count"] == 2 and body["imported"] == 2
    assert body["status"] == "ready" and body["format"] == "json"
    assert body["task_ids"] == ["md-custom-1", "md-custom-2"]
    for task_id in body["task_ids"]:
        raw = yaml.safe_load(
            (site["path"] / "bench-tasks" / task_id / "task.yaml").read_text(encoding="utf-8"))
        assert raw["bench_set"] == body["id"]  # membership tag this router writes
    assert _sets(site["client"])[body["id"]]["task_count"] == 2
    assert ("bench_set_create", body["id"], True) in [
        (a[1], a[2], a[3]) for a in site["audit"]]  # audit(session, action, target, ok, ...)


def _post_named_json(client, name, tasks, filename="bo-thu.json"):
    return client.post(
        "/api/bench/sets",
        data={"name": name},
        files={"file": (filename, json.dumps(tasks), "application/json")})


def test_create_set_duplicate_name_is_409_not_silent_suffix(site):
    """Pha 3 (Việc 5-B): adding a bench whose name already exists must
    refuse with 409 naming the clash — never silently create a second
    set with the same display name under a suffixed id (two tabs adding
    the same name would otherwise produce two indistinguishable cards,
    and the owner could not tell which set a run belonged to)."""
    first = _post_named_json(site["client"], "Bo trung ten", [V1_TASKS_JSON[0]])
    assert first.status_code == 201, first.text
    second = _post_named_json(
        site["client"], "Bo trung ten",
        [{**V1_TASKS_JSON[1], "id": "md-custom-9"}])
    assert second.status_code == 409, second.text
    assert "Bo trung ten" in second.text
    sets = _sets(site["client"])
    assert [s for s in sets.values() if s["name"] == "Bo trung ten"] == [
        sets[first.json()["id"]]]
    # The first set is untouched: its task still belongs to it alone.
    detail = site["client"].get(f"/api/bench/sets/{first.json()['id']}").json()
    assert [t["id"] for t in detail["tasks"]] == ["md-custom-1"]


def test_create_set_name_clashing_with_builtin_id_is_409(site):
    """Pha 3 (Việc 5-B): a typed name whose slug is a builtin set id
    ('kite') clashes just like a duplicate custom name — 409, not a
    silent 'kite-2' set shadowing the builtin."""
    response = _post_named_json(site["client"], "kite", [V1_TASKS_JSON[0]])
    assert response.status_code == 409, response.text
    assert "kite-2" not in _sets(site["client"])


def test_create_set_blank_name_falls_back_to_filename_stem(site):
    """Pha 3 (Việc 5-B): a whitespace-only name is no name — the set id
    and display name both come from the file stem (the old code slugged
    the spaces into the id 'bench' while naming the set after the file,
    so id and name disagreed)."""
    response = _post_named_json(site["client"], "   ", [V1_TASKS_JSON[0]],
                                filename="bo-tu-file.json")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["id"] == "bo-tu-file" and body["name"] == "bo-tu-file"


def test_create_set_json_partial_invalid_task(site):
    tasks = [V1_TASKS_JSON[0],
             {**V1_TASKS_JSON[1], "axes": ["Không phải trục"]}]
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(tasks),
                                           "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["status"] == "partial"
    assert body["skipped"] and "Không phải trục" in body["skipped"][0]["reason"]


def test_create_set_from_markdown(site):
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.md", MD_TASKS, "text/markdown")})
    assert response.status_code == 201, response.text
    body = response.json()
    # Two ## sections with a body; the empty ## section is not a task.
    assert body["task_count"] == 2 and body["imported"] == 2
    assert body["task_ids"] == ["md-task-1", "md-task-2"]
    raw = yaml.safe_load((site["path"] / "bench-tasks" / "md-task-1" / "task.yaml")
                         .read_text(encoding="utf-8"))
    assert raw["kind"] == "scenario" and raw["scenario"]["prompt"].startswith("Viết hàm trừ")
    assert raw["axis"] == "Suy luận"  # primary axis declared at import time (v2)


def test_create_set_rejects_unknown_format_and_empty(site):
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo.txt", "hello", "text/plain")})
    assert response.status_code == 400
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("bo.json", "[]", "application/json")})
    assert response.status_code == 400
    response = site["client"].post("/api/bench/sets", data={"link": "", "name": "x"})
    assert response.status_code == 400


def test_create_set_from_zip_terminal_bench(site):
    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path in sorted(src.rglob("*")):
            if path.is_file():
                archive.write(path, f"tb-hello/{path.relative_to(src)}")
    response = site["client"].post(
        "/api/bench/sets", files={"file": ("tb.zip", buffer.getvalue(), "application/zip")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["task_ids"] == ["tb-hello"]
    # The task counts toward Terminal-Bench by provenance (its scoring
    # semantics) AND toward this custom set by membership (the set loaded
    # it; its detail lists it) — one task on disk, two per-set views.
    # Counting only tagged rows reported imported == 0 for the custom
    # set, contradicting its own create response and detail.
    assert _sets(site["client"])["terminal-bench"]["imported"] == 1
    assert _sets(site["client"])[body["id"]]["imported"] == 1


def _tb_zip(tasks: dict[str, dict]) -> bytes:
    """A zip of tb-hello copies; each value overrides TB task.yaml fields."""
    import yaml

    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, overrides in tasks.items():
            for path in sorted(src.rglob("*")):
                if not path.is_file():
                    continue
                data = path.read_bytes()
                if path.name == "task.yaml" and overrides:
                    doc = yaml.safe_load(data.decode("utf-8"))
                    doc.update(overrides)
                    data = yaml.safe_dump(doc, allow_unicode=True).encode("utf-8")
                archive.writestr(f"{name}/{path.relative_to(src)}", data)
    return buffer.getvalue()


def _post_tb_zip(site, tasks: dict[str, dict], **form):
    return site["client"].post(
        "/api/bench/sets",
        files={"file": ("tb.zip", _tb_zip(tasks), "application/zip")}, data=form)


def test_zip_import_report_surfaces_default_axis_warning(site):
    response = _post_tb_zip(site, {"tb-odd": {"category": "underwater-basket-weaving",
                                              "tags": ["weaving"]}})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1
    # Set-level report: the unmapped category used the Coding default,
    # named in both the flat warnings and the per-task row.
    assert any("tb-odd" in w and "mặc định Coding" in w for w in body["warnings"])
    row = body["import_report"][0]
    assert row["task_id"] == "tb-odd" and row["axis"] == "Coding"
    assert row["axis_source"] == "default" and row["warnings"]


def test_zip_import_axis_override_applies(site):
    response = _post_tb_zip(site, {"tb-reason": {"category": "scripting", "tags": []}},
                            axis="Suy luận")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["warnings"] == []
    row = body["import_report"][0]
    assert row["axis"] == "Suy luận" and row["axis_source"] == "override"
    detail = site["client"].get("/api/bench/sets/terminal-bench").json()
    task = next(t for t in detail["tasks"] if t["id"] == "tb-reason")
    assert task["axis"] == "Suy luận"


def test_zip_import_memory_override_with_lesson_ref_not_skipped(site):
    response = _post_tb_zip(site, {"tb-mem": {"category": "scripting", "tags": []}},
                            axis="Trí nhớ", lesson_ref="lessons/hello-world")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["skipped"] == []
    assert body["import_report"][0]["axis"] == "Trí nhớ"


def test_zip_import_skip_carries_axis_decision_and_reason(site):
    response = _post_tb_zip(
        site,
        {"tb-code": {"category": "scripting", "tags": []},
         "tb-math": {"category": "mathematics", "tags": []}},
        axis="mathematics=Trí nhớ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["status"] == "partial"
    skipped = body["skipped"][0]
    assert skipped["task_id"] == "tb-math" and "lesson_ref" in skipped["reason"]
    assert skipped["axis"] == "Trí nhớ" and skipped["axis_source"] == "override_category"


def _swe_instance() -> dict:
    path = Path(__file__).parent / "fixtures" / "bench" / "swe-mini-instance.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_create_set_swebench_pending_without_checkout(site):
    instance = _swe_instance()
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    # Kind + count are inferred from the file; the import itself waits for
    # a repo checkout (test_patch is a diff, not file contents).
    assert body["status"] == "pending_checkout"
    assert body["task_count"] == 1 and body["imported"] == 0


def test_create_set_swebench_axis_override(site, tmp_path):
    """The set-create form carries the SWE primary-axis override
    (chuẩn v2): per-repo text reaches the importer, and an axis
    missing its required field skips with the importer's reason."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")},
        data={"repo_checkout": str(repo), "axis": "sample/calc=Suy luận"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1, body
    detail = site["client"].get(f"/api/bench/sets/{body['id']}").json()
    tasks = [t for t in detail["tasks"] if t["id"] == "sample__calc-1"]
    assert tasks and tasks[0]["axis"] == "Suy luận", detail
    # Tốc độ without a par: the only instance skips, so the set is
    # refused with the skip reason naming par_seconds.
    instance2 = dict(instance, instance_id="sample__calc-2")
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe2.json", json.dumps(instance2), "application/json")},
        data={"repo_checkout": str(repo), "axis": "Tốc độ"})
    assert response.status_code == 400, response.text
    assert "par_seconds" in response.text
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe2.json", json.dumps(instance2), "application/json")},
        data={"repo_checkout": str(repo), "axis": "Tốc độ", "par_seconds": "90"})
    assert response.status_code == 201, response.text
    detail = site["client"].get(f"/api/bench/sets/{response.json()['id']}").json()
    tasks = [t for t in detail["tasks"] if t["id"] == "sample__calc-2"]
    assert tasks and tasks[0]["axis"] == "Tốc độ", detail
    # A bad axis is a malformed request.
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe3.json", json.dumps(instance2), "application/json")},
        data={"repo_checkout": str(repo), "axis": "Bogus"})
    assert response.status_code == 400, response.text
    # The axis fields apply to SWE JSON only: declaring one for a
    # Markdown upload is refused explicitly, never silently dropped.
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.md", "## b1\n\nĐề bài.\n", "text/markdown")},
        data={"axis": "Suy luận"})
    assert response.status_code == 400, response.text
    assert "SWE-bench" in response.text


def test_create_set_swebench_expected_files_derived_from_gold_patch(site, tmp_path):
    """Đúng việc with expected_files left empty: the importer derives
    the expected files from each instance's gold patch (the form field
    is an override, not a requirement that would overwrite every
    instance's own gold files with one typed list)."""
    import yaml

    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")},
        data={"repo_checkout": str(repo), "axis": "Đúng việc"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 1 and body["skipped"] == [], body
    assert body["import_report"][0]["axis"] == "Đúng việc"
    task_yaml = yaml.safe_load(
        (site["path"] / "bench-tasks" / "sample__calc-1" / "task.yaml").read_text(encoding="utf-8"))
    assert task_yaml["expected_files"] == ["calc.py"]
    assert "gold" in task_yaml["swe_bench"]["axis_decision"]["expected_files_source"]


def test_create_set_from_link(site, monkeypatch):
    # Server fixture bind 127.0.0.1 (loopback) — từ quyết 05/12 loopback
    # bị chặn như mọi IP nội bộ, nên ca "tải hợp lệ" này tắt điểm kiểm IP
    # để kiểm đường tải/import; cổng IP được kiểm thật ở các test
    # test_download_refuses_* / test_private_host_* bên dưới.
    _bypass_private_host_check(monkeypatch)
    payload = json.dumps(V1_TASKS_JSON).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/bo-thu.json"
        response = site["client"].post("/api/bench/sets", data={"link": url})
    finally:
        server.shutdown()
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["imported"] == 2 and body["origin"]["type"] == "link"
    assert body["origin"]["url"].startswith("http://127.0.0.1:")


def test_create_set_link_must_be_http(site):
    response = site["client"].post("/api/bench/sets", data={"link": "file:///tmp/bo.json"})
    assert response.status_code == 400


# ------------------------------------------------------------------ run: Q10 gates
def _make_leased_store(tmp_path: Path) -> Path:
    db_path = tmp_path / "scheduler.sqlite3"
    with SQLiteSchedulerStore(db_path):
        pass  # __init__ creates the schema; the row below is the leased task
    with sqlite3.connect(db_path) as db:
        db.execute(
            "INSERT INTO tasks (task_id, role, repo_head, branch, payload_json,"
            " estimated_gpu_seconds, priority, created_at, state)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            ("chat-20261129-leased", "coding", "abc1234", "main",
             json.dumps({"goal": "Sửa lỗi giỏ hàng"}), 60, 1, 1_795_400_000.0, "LEASED"))
    return db_path


def test_run_refuses_while_a_task_is_leased(site):
    site["ops"].db_path = _make_leased_store(site["path"])
    response = site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "chat-20261129-leased" in response.text
    assert "/tasks/chat-20261129-leased" in response.text
    assert not [c for c in site["ops"].calls if c[0] == "bench_start"]


def test_run_refuses_while_a_bench_run_holds_the_lock(site):
    from poc.kaggle_worker import bench

    lock = bench.acquire_lock(site["path"], label="dang-chay",
                              out=site["path"] / "bench" / "dang-chay")
    try:
        response = site["client"].post("/api/bench/sets/kite/run", json={})
        assert response.status_code == 409, response.text
        assert "dang-chay" in response.text
    finally:
        bench.release_lock(lock)


def test_run_starts_kite_with_lead_and_records_index(site):
    response = site["client"].post("/api/bench/sets/kite/run",
                                   json={"worker": "kaggle-han", "model": "qwen3.6"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["started"] is True and body["set_id"] == "kite"
    assert body["suites"] == "lead"  # the 24 scenarios ARE the kite set
    assert body["label"].startswith("kite-")
    assert ("bench_start", body["label"], "lead", "qwen3.6", "kaggle-han", "") in site["ops"].calls
    # The run is recorded in the store now, not in runs.json (the router
    # never writes that file any more).
    assert not (site["path"] / "bench" / "runs.json").exists()
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        label = store.get_run_label(body["label"])
        assert label is not None and label.set_id == "kite"
        assert label.worker == "kaggle-han" and label.model == "qwen3.6"
    finally:
        store.close()


def test_run_external_uses_speed_carrier(site):
    bi.import_terminal_bench(Path(__file__).parent / "fixtures" / "bench" / "tb-hello",
                             site["path"] / "bench-tasks")
    response = site["client"].post("/api/bench/sets/terminal-bench/run", json={})
    assert response.status_code == 200, response.text
    # v1 tasks always run; "speed" is only the cheapest old-suite carrier.
    assert response.json()["suites"] == "speed"


def test_run_unknown_set_404_and_pending_409(site):
    assert site["client"].post("/api/bench/sets/khong-co/run", json={}).status_code == 404
    site["client"].post("/api/bench/sets",
                        files={"file": ("swe.json", json.dumps(_swe_instance()),
                                        "application/json")})
    sets = _sets(site["client"])
    pending = next(s for s in sets.values() if s["status"] == "pending_checkout")
    response = site["client"].post(f"/api/bench/sets/{pending['id']}/run", json={})
    assert response.status_code == 409, response.text


# ------------------------------------------------------------------ history
def _write_results(site, folder: str, label: str, models: dict, criteria_runs=None):
    out = site["path"] / "bench" / folder
    out.mkdir(parents=True)
    data: dict = {"started": "2026-11-29 10:00", "label": label, "models": models}
    if criteria_runs is not None:
        data["criteria"] = {"criteria_version": bc.CRITERIA_VERSION, "gate_set": "gate-v1",
                            "runs": criteria_runs, "official": {}}
    (out / "results.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _counts_for(axes):
    """Counts reproducing ``axes`` as pass rates (score s = s*10 of 1000)."""
    return {a: {"passed": int(round(s * 10)), "total": 1000} for a, s in axes.items()}


def _kite_record(overall: float, worker: str = "kaggle-han", model: str = "qwen3.6"):
    """A criteria stamp built by the real ``bench_criteria`` (all eight
    axes at ``overall`` via task counts), as the driver would write it."""
    return bc.build_run_result(axis_counts=_counts_for({a: overall for a in bc.AXES}),
                               system_config={"worker": worker, "model": model,
                                              "harness": "poc/kaggle_worker/bench.py",
                                              "harness2": "poc/kaggle_worker/harness2.py"},
                               gate_set="gate-v1")


def test_history_kite_row_has_axes_and_level(site):
    record = _kite_record(60.0)
    _write_results(site, "run-kite-1", "run-kite-1",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True},
                                        {"id": "md-custom-2", "passed": False}]}},
                   criteria_runs=[record])
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "kite" and row["set_id"] == "kite"
    assert row["overall"] == 60.0 and row["level"]["level"] == 4  # 60 -> Proficient
    assert row["level"]["name_vi"] == "Thành thạo"
    assert [a["axis"] for a in row["radar"]] == list(bc.AXES)
    assert row["passed"] == 1 and row["total"] == 2 and row["percent"] == 50.0


def test_history_kite_row_insufficient_axis_shows_status_not_zero(site):
    """v2: an axis with <3 tasks is null with status insufficient/no_tasks
    in the row; the overall averages only axes with data (overall_axes)."""
    record = bc.build_run_result(
        axis_counts={"Coding": {"passed": 3, "total": 4},
                     "Trí nhớ": {"passed": 2, "total": 2}},
        system_config={"worker": "kaggle-han", "model": "qwen3.6",
                       "harness": "poc/kaggle_worker/bench.py",
                       "harness2": "poc/kaggle_worker/harness2.py"},
        gate_set="gate-v1")
    _write_results(site, "run-kite-thin", "run-kite-thin",
                   {"qwen3.6": {"lead": [{"id": "L01", "passed": True},
                                          {"id": "L02", "passed": False}]}},
                   criteria_runs=[record])
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "kite"
    assert row["axes"]["Coding"] == 75.0
    assert row["axes"]["Trí nhớ"] is None
    assert row["axes_status"]["Trí nhớ"] == "insufficient"
    assert row["axes_status"]["Suy luận"] == "no_tasks"
    assert row["axes_counts"]["Trí nhớ"] == {"passed": 2, "total": 2}
    assert row["overall"] == 75.0 and row["overall_axes"] == 1
    assert row["level"]["level"] == 4
    # Lead outcomes count toward the Kite row's raw pass count.
    assert row["passed"] == 1 and row["total"] == 2


def test_history_external_row_is_percent_only(site):
    bi.import_terminal_bench(Path(__file__).parent / "fixtures" / "bench" / "tb-hello",
                             site["path"] / "bench-tasks")
    _write_results(site, "run-tb-1", "run-tb-1",
                   {"qwen3.6": {"v1": [{"id": "tb-hello", "passed": True}]}})
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "external" and row["set_id"] == "terminal-bench"
    assert row["passed"] == 1 and row["total"] == 1 and row["percent"] == 100.0
    # The no-conversion rule, as data: no axes, no overall, no level, ever.
    assert row["axes"] is None and row["overall"] is None and row["level"] is None


def test_history_external_run_never_surfaces_the_criteria_stamp(site):
    """A run started for an external set carries a criteria stamp (the
    driver stamps every run) — the page must still show % only for it."""
    bi.import_terminal_bench(Path(__file__).parent / "fixtures" / "bench" / "tb-hello",
                             site["path"] / "bench-tasks")
    record = _kite_record(60.0)
    _write_results(site, "run-tb-2", "run-tb-2",
                   {"qwen3.6": {"v1": [{"id": "tb-hello", "passed": False}]}},
                   criteria_runs=[record])
    # The run label lives in the store now (runs.json is legacy, read
    # only by the one-time migration): this run was started for
    # terminal-bench.
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.record_run_label("run-tb-2", "terminal-bench", set_name="Terminal-Bench",
                               worker="kaggle-han", model="qwen3.6",
                               started="2026-11-29 10:00")
    finally:
        store.close()
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "external" and row["percent"] == 0.0
    assert row["axes"] is None and row["overall"] is None and row["level"] is None


def test_history_official_summary_over_gate_runs(site):
    for i, overall in enumerate((60.0, 62.0, 64.0)):
        record = bc.build_run_result(axis_counts=_counts_for({a: overall for a in bc.AXES}),
                                     system_config={"worker": "kaggle-han", "model": "qwen3.6",
                                                    "harness": "poc/kaggle_worker/bench.py",
                                                    "harness2": "poc/kaggle_worker/harness2.py"},
                                     gate_set="gate-v1")
        record["run_id"] = f"run-{i}-qwen36"
        record["started"] = "2026-11-29 10:00"
        _write_results(site, f"run-{i}", f"run-{i}", {"qwen3.6": {"v1": []}},
                       criteria_runs=[record])
    body = site["client"].get("/api/bench/runs").json()
    assert body["official"]["official"] is True  # 3 runs of the same gate set
    assert body["official"]["overall"] == 62.0
    assert len(body["runs"]) == 3


# ------------------------------------------------------------------ store rewire (WAVE 2)
def test_migrate_legacy_sets_and_runs_json_into_store(tmp_path):
    """One-time migration: a state written by the old router (sets.json +
    runs.json) shows up in the store-backed endpoints, and running the
    migration again migrates nothing (idempotent). The old files are
    left untouched."""
    from poc.kaggle_worker.web.bench_api import (
        _write_v1_task_folder, migrate_legacy_files)

    bench_dir = tmp_path / "bench"
    bench_dir.mkdir()
    (bench_dir / "sets.json").write_text(json.dumps([{
        "id": "bo-cu", "name": "Bộ cũ", "kind": "custom", "format": "json",
        "origin": {"type": "file", "filename": "bo-thu.json"},
        "task_count": 2, "imported": 2,
        "task_ids": ["md-custom-1", "md-custom-2"], "skipped": [],
        "status": "ready", "note": "", "created_at": "2026-11-28 09:00"}]),
        encoding="utf-8")
    (bench_dir / "runs.json").write_text(json.dumps([{
        "label": "run-cu", "set_id": "bo-cu", "set_name": "Bộ cũ",
        "worker": "kaggle-han", "model": "qwen3.6", "started": "2026-11-28 09:00"}]),
        encoding="utf-8")
    dest_root = tmp_path / "bench-tasks"
    for item in V1_TASKS_JSON:
        task_id, reason = _write_v1_task_folder(dest_root, item, "bo-cu")
        assert task_id is not None, reason
    _write_results({"path": tmp_path}, "run-cu", "run-cu",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True},
                                        {"id": "md-custom-2", "passed": False}]}})

    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: None))
    client = TestClient(app)

    sets = {s["id"]: s for s in client.get("/api/bench/sets").json()["sets"]}
    assert sets["bo-cu"]["task_count"] == 2
    assert sets["bo-cu"]["task_ids"] == ["md-custom-1", "md-custom-2"]
    assert sets["bo-cu"]["origin"] == {"type": "file", "filename": "bo-thu.json"}
    assert sets["bo-cu"]["format"] == "json" and sets["bo-cu"]["status"] == "ready"
    assert sets["bo-cu"]["kind"] == "custom"  # response shape unchanged
    rows = client.get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["set_id"] == "bo-cu" and row["kind"] == "external"
    assert row["passed"] == 1 and row["total"] == 2 and row["percent"] == 50.0
    assert row["axes"] is None and row["overall"] is None and row["level"] is None

    # Second read + explicit re-migration: nothing duplicated, nothing lost.
    client.get("/api/bench/sets")
    client.get("/api/bench/runs")
    store = bs.BenchStore(tmp_path / "bench-store.sqlite3")
    try:
        assert [s.id for s in store.list_sets()] == ["bo-cu"]
        assert [label.label for label in store.list_run_labels()] == ["run-cu"]
        assert migrate_legacy_files(tmp_path, store) == {"sets": 0, "labels": 0}
        assert len(store.list_sets()) == 1 and len(store.list_run_labels()) == 1
    finally:
        store.close()
    # The legacy files are still there, byte-identical (migration copies).
    assert json.loads((bench_dir / "sets.json").read_text(encoding="utf-8"))[0]["id"] == "bo-cu"


def test_kite_run_overall_is_mean_of_eight_unequal_axes(site):
    """Lock (router level): a Kite run's overall is the unweighted mean
    of the EIGHT axes — 100/0/80/100/0/50/100/50 -> 60.0 -> level 4 —
    copied from the criteria stamp, never recomputed from the pass rate."""
    axes = {"Coding": 100.0, "Phân tích": 0.0, "Suy luận": 80.0, "Tốc độ": 100.0,
            "Đúng việc": 0.0, "Chi phí": 50.0, "Ổn định": 100.0, "Trí nhớ": 50.0}
    record = bc.build_run_result(
        axis_counts=_counts_for(axes),
        system_config={"worker": "kaggle-han", "model": "qwen3.6",
                       "harness": "poc/kaggle_worker/bench.py",
                       "harness2": "poc/kaggle_worker/harness2.py"},
        gate_set="gate-v1")
    _write_results(site, "run-kite-u", "run-kite-u",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True}]}},
                   criteria_runs=[record])
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "kite" and row["set_id"] == "kite"
    assert row["overall"] == 60.0 == sum(axes.values()) / 8
    assert row["overall_axes"] == 8
    assert row["axes_counts"] == _counts_for(axes)
    assert row["axes_status"] == {a: "ok" for a in bc.AXES}
    assert row["level"]["level"] == 4 and row["level"]["name_vi"] == "Thành thạo"
    assert row["axes"] == axes


def test_per_set_attribution_ignores_other_sets_tasks_in_same_run(site):
    """Lock (per-set attribution): one offline run executes every v1 task
    (see the module docstring), but a run started for terminal-bench is
    reported with ONLY that set's own outcomes — the other set's task
    that ran in the same run, and the run's criteria stamp, are not its
    score."""
    from poc.kaggle_worker.web.bench_api import _write_v1_task_folder

    bi.import_terminal_bench(Path(__file__).parent / "fixtures" / "bench" / "tb-hello",
                             site["path"] / "bench-tasks")
    task_id, reason = _write_v1_task_folder(site["path"] / "bench-tasks",
                                            V1_TASKS_JSON[0], "bo-khac")
    assert task_id == "md-custom-1", reason
    record = _kite_record(60.0)
    _write_results(site, "run-mix", "run-mix",
                   {"qwen3.6": {"v1": [{"id": "tb-hello", "passed": True},
                                        {"id": "md-custom-1", "passed": True}]}},
                   criteria_runs=[record])
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.record_run_label("run-mix", "terminal-bench", set_name="Terminal-Bench",
                               worker="kaggle-han", model="qwen3.6",
                               started="2026-11-29 10:00")
    finally:
        store.close()
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1  # exactly the labelled set — no row for bo-khac
    row = rows[0]
    assert row["kind"] == "external" and row["set_id"] == "terminal-bench"
    assert row["passed"] == 1 and row["total"] == 1 and row["percent"] == 100.0
    assert row["tasks"] == ["tb-hello"]
    assert row["axes"] is None and row["overall"] is None and row["level"] is None


# ------------------------------------------------------------------ Dreyfus levels
def test_levels_endpoint_returns_five_dreyfus_levels_from_criteria(site):
    """Lock: the five Dreyfus levels come from bench_criteria.LEVELS —
    the page's five-box selector reads them here, never a hard-coded
    threshold in the router or (later) in the frontend."""
    body = site["client"].get("/api/bench/levels").json()
    assert body["criteria_version"] == bc.CRITERIA_VERSION == "v2"
    assert body["min_tasks_per_axis"] == 3
    assert [a["axis"] for a in body["axes"]] == list(bc.AXES)
    assert body["levels"] == [
        {"number": level.number, "name_en": level.name_en, "name_vi": level.name_vi,
         "desc_en": level.desc_en, "desc_vi": level.desc_vi,
         "low": level.low, "high": level.high} for level in bc.LEVELS]
    assert [(entry["low"], entry["high"]) for entry in body["levels"]] == [
        (0, 20), (20, 40), (40, 60), (60, 80), (80, 100)]


def test_router_is_mounted_in_real_create_app(tmp_path):
    """The wave integration mounts this router in create_app (app.py) —
    the page talks to the real app, not to a router-only app. Anonymous
    calls are closed (401); after login the bench routes answer."""
    import tests.poc.kaggle_worker.test_web as tw

    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from poc.kaggle_worker.web import security as sec

    raw = tw.raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": tw.NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(tw.PASSWORD), sealer.seal(tw.SECRET))
    ops, gateway = tw.FakeOps(), tw.FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    assert client.get("/api/bench/levels").status_code == 401
    login = client.post("/api/auth/login", json={
        "username": "han", "password": tw.PASSWORD,
        "code": sec.totp_code(tw.SECRET, int(clock["now"] // 30))})
    assert login.status_code == 200, login.text
    headers = {"X-CSRF-Token": login.json()["csrf"]}
    levels = client.get("/api/bench/levels", headers=headers)
    assert levels.status_code == 200, levels.text
    assert [entry["number"] for entry in levels.json()["levels"]] == [1, 2, 3, 4, 5]
    sets = client.get("/api/bench/sets", headers=headers)
    assert sets.status_code == 200, sets.text
    assert {s["id"] for s in sets.json()["sets"]} >= {"kite", "terminal-bench", "swe-bench"}


def test_endpoints_require_auth(tmp_path):
    """Every bench route calls auth(request): a rejected session gets 401
    on all of them, never data."""
    from fastapi import HTTPException

    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)

    def _deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    app = FastAPI()
    app.include_router(create_router(ctx, _deny, lambda *args: None))
    client = TestClient(app)
    assert client.get("/api/bench/sets").status_code == 401
    assert client.get("/api/bench/sets/kite").status_code == 401
    assert client.get("/api/bench/runs").status_code == 401
    assert client.get("/api/bench/levels").status_code == 401
    assert client.post("/api/bench/sets", data={"link": "", "name": "x"}).status_code == 401
    assert client.post("/api/bench/sets/kite/run", json={}).status_code == 401
    assert client.post("/api/bench/sets/bo-nao/checkout",
                       json={"repo_checkout": "/tmp"}).status_code == 401
    assert client.delete("/api/bench/sets/bo-nao").status_code == 401


# ------------------------------------------------------------------ secrets never leak
def test_redact_url_credentials():
    from poc.kaggle_worker.web.bench_api import _redact_url_credentials

    assert _redact_url_credentials(
        "http://alice:s3cr3t@127.0.0.1:8080/bo.json") == "http://127.0.0.1:8080/bo.json"
    assert _redact_url_credentials(
        "https://bob@files.example.com/x.zip") == "https://files.example.com/x.zip"
    assert _redact_url_credentials(
        "https://files.example.com/x.zip") == "https://files.example.com/x.zip"
    assert _redact_url_credentials(
        "http://user:pw@[2001:db8::1]:9000/x") == "http://[2001:db8::1]:9000/x"


def test_download_error_never_echoes_credentials():
    from poc.kaggle_worker.web.bench_api import _download

    with pytest.raises(ValueError) as excinfo:
        _download("ftp://bob:s3cr3t-pw@example.com/x.json")
    assert "s3cr3t-pw" not in str(excinfo.value)


def _bypass_private_host_check(monkeypatch):
    """Tắt điểm kiểm IP riêng cho đúng test gọi helper này.

    Server fixture của test bind 127.0.0.1 (loopback) — từ quyết 05/12
    loopback bị chặn như mọi IP nội bộ, nên ca "tải hợp lệ" qua server
    fixture phải tắt điểm kiểm, nếu không test sẽ kiểm nhầm cổng IP
    thay vì đường tải/import nó định kiểm. Cổng IP tự nó được kiểm thật
    ở các test test_download_refuses_* / test_private_host_* — helper
    này không dùng trong bất kỳ ca chặn nào.
    """
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api, "_refuse_private_host", lambda url: None)


def _allow_fixture_server_only(monkeypatch, port):
    """Cho qua đúng server fixture 127.0.0.1:<port>, còn lại kiểm thật.

    Dùng cho ca redirect: URL đầu phải tới được server fixture
    (loopback) để server trả redirect, nhưng đích redirect vẫn qua
    điểm kiểm thật — ca chặn không bị làm yếu.
    """
    import urllib.parse

    from poc.kaggle_worker.web import bench_api

    real_check = bench_api._refuse_private_host

    def check(url):
        parsed = urllib.parse.urlparse(url)
        if parsed.hostname == "127.0.0.1" and parsed.port == port:
            return
        real_check(url)

    monkeypatch.setattr(bench_api, "_refuse_private_host", check)


def _fake_getaddrinfo(*ips):
    """getaddrinfo giả trả đúng các IP cho trước (không chạm DNS thật)."""
    import socket

    def fake(host, port, *args, **kwargs):
        infos = []
        for ip in ips:
            if ":" in ip:
                infos.append((socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                              (ip, 0, 0, 0)))
            else:
                infos.append((socket.AF_INET, socket.SOCK_STREAM, 6, "",
                              (ip, 0)))
        return infos

    return fake


@pytest.mark.parametrize("url,needle", [
    ("http://169.254.169.254/latest/meta-data/", "169.254.169.254"),
    ("http://[fe80::1]/bench.json", "fe80::1"),
    ("http://metadata.google.internal/computeMetadata/v1/",
     "metadata.google.internal"),
    ("http://metadata.google.internal./computeMetadata/v1/",
     "metadata.google.internal"),
])
def test_download_refuses_metadata_link_local_address(url, needle):
    """Pha 3 (Việc 5-A) + quyết 05/12: the pasted-link download must
    never fetch a cloud-metadata / link-local address (169.254.0.0/16,
    fe80::/10, the GCP metadata hostname) — Kite deploys on EC2, where
    that range serves instance credentials. The refusal happens before
    any connection, with a plain reason naming the blocked address."""
    from poc.kaggle_worker.web.bench_api import _download

    with pytest.raises(ValueError) as excinfo:
        _download(url)
    message = str(excinfo.value)
    assert "nội bộ" in message
    assert needle in message


@pytest.mark.parametrize("url,expected_ip", [
    ("http://127.0.0.1:9/x.json", "127.0.0.1"),
    ("http://192.168.1.5/x.json", "192.168.1.5"),
    ("http://10.0.0.7/x.json", "10.0.0.7"),
    ("http://172.16.0.9/x.json", "172.16.0.9"),
    ("http://172.31.255.1/x.json", "172.31.255.1"),
    ("http://[::1]/x.json", "::1"),
    ("http://[fd00::1]/x.json", "fd00::1"),
    ("http://[::ffff:127.0.0.1]/x.json", "127.0.0.1"),
    ("http://[::ffff:192.168.1.5]/x.json", "192.168.1.5"),
    ("http://[::ffff:0:7f00:1]/x.json", "127.0.0.1"),
    ("http://[64:ff9b::a9fe:a9fe]/x.json", "169.254.169.254"),
    ("http://[64:ff9b:1:a9fe:a9:fe00::]/x.json", "169.254.169.254"),
    ("http://[2002:0a00:0007::1]/x.json", "10.0.0.7"),
    ("http://0.0.0.0/x.json", "0.0.0.0"),
    ("http://[::]/x.json", "::"),
])
def test_download_refuses_private_ip_literal(url, expected_ip):
    """Quyết 05/12: mọi dải IP riêng/nội bộ bị chặn khi tải bench từ
    link — RFC 1918 (10/8, 172.16/12, 192.168/16), loopback (127/8,
    ::1), unique-local (fc00::/7), unspecified và mọi dạng IPv6 nhúng
    IPv4 nội bộ (mapped, translated, NAT64, 6to4). IP literal bị chặn
    trước khi nối, lý do nêu IP bị chặn."""
    from poc.kaggle_worker.web.bench_api import _download

    with pytest.raises(ValueError) as excinfo:
        _download(url)
    message = str(excinfo.value)
    assert "nội bộ" in message
    assert expected_ip in message
    assert "công cộng" in message


@pytest.mark.parametrize("url", [
    "http://2130706433/x.json",
    "http://0x7f.1/x.json",
    "http://0177.0.0.1/x.json",
    "http://127.1/x.json",
])
def test_download_refuses_encoded_loopback_literal(url):
    """Dạng số nguyên/hex của 127.0.0.1: getaddrinfo giải về loopback
    nên bị chặn như literal thường — không lách được bằng mã hoá số."""
    from poc.kaggle_worker.web.bench_api import _download

    with pytest.raises(ValueError) as excinfo:
        _download(url)
    assert "nội bộ" in str(excinfo.value)
    assert "127.0.0.1" in str(excinfo.value)


def test_private_host_check_allows_public_ip_literal_without_dns(monkeypatch):
    """IP literal được kiểm trực tiếp, không cần DNS: literal công cộng
    (kể cả 172.32.x ngay ngoài 172.16/12 và IPv4-mapped công cộng) qua
    được, literal riêng bị chặn — cả hai không chạm getaddrinfo."""
    from poc.kaggle_worker.web import bench_api

    def no_dns(host, *args, **kwargs):
        raise AssertionError("IP literal không được qua DNS")

    monkeypatch.setattr(bench_api.socket, "getaddrinfo", no_dns)
    for url in ("http://93.184.216.34/x.json",
                "http://172.32.0.1/x.json",
                "http://[2606:4700:4700::1111]/x.json",
                "http://[::ffff:93.184.216.34]/x.json",
                "http://[64:ff9b::5db8:d822]/x.json",
                "http://[2002:5db8:d822::1]/x.json"):
        bench_api._refuse_private_host(url)  # không raise
    with pytest.raises(ValueError):
        bench_api._refuse_private_host("http://192.168.1.5/x.json")


def test_download_refuses_hostname_resolving_to_private_ip(monkeypatch):
    """Hostname giải về IP riêng (DNS rebinding cơ bản) bị chặn trước
    khi nối, lý do nêu IP đã giải."""
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api.socket, "getaddrinfo",
                        _fake_getaddrinfo("192.168.1.5"))
    with pytest.raises(ValueError) as excinfo:
        bench_api._download("http://bench.example.com/bo.json")
    assert "nội bộ" in str(excinfo.value)
    assert "192.168.1.5" in str(excinfo.value)


def test_private_host_check_refuses_when_any_resolved_ip_is_private(monkeypatch):
    """Mọi IP hostname giải về đều bị kiểm: một IP riêng trong danh
    sách (dù kèm IP công cộng) là đủ để từ chối."""
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api.socket, "getaddrinfo",
                        _fake_getaddrinfo("93.184.216.34", "10.0.0.7"))
    with pytest.raises(ValueError) as excinfo:
        bench_api._refuse_private_host("http://bench.example.com/bo.json")
    assert "10.0.0.7" in str(excinfo.value)


def test_private_host_check_allows_hostname_resolving_to_public_ip(monkeypatch):
    """Hostname giải về toàn IP công cộng qua được bước kiểm."""
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api.socket, "getaddrinfo",
                        _fake_getaddrinfo("93.184.216.34"))
    bench_api._refuse_private_host("http://bench.example.com/bo.json")


def test_download_allows_hostname_resolving_to_public_ip(monkeypatch):
    """Link công cộng hợp lệ vẫn tải được: hostname giải về IP công
    cộng, opener (mock) trả nội dung — _download trả bytes + tên file."""
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api.socket, "getaddrinfo",
                        _fake_getaddrinfo("93.184.216.34"))

    class FakeResponse:
        def __init__(self):
            self._chunks = [b'{"ok": true}', b""]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return self._chunks.pop(0)

    class FakeOpener:
        def open(self, request, timeout=None):
            return FakeResponse()

    monkeypatch.setattr(bench_api.urllib.request, "build_opener",
                        lambda *args, **kwargs: FakeOpener())
    data, filename = bench_api._download("http://bench.example.com/bo.json")
    assert data == b'{"ok": true}'
    assert filename == "bo.json"


@pytest.mark.parametrize("newurl", [
    "http://127.0.0.1:9/x.json",
    "http://192.168.1.5/x.json",
    "http://[::1]/x.json",
    "http://169.254.169.254/latest/meta-data/",
])
def test_redirect_handler_refuses_private_target(newurl):
    """Từng hop redirect qua cùng điểm kiểm như URL đầu: redirect tới
    địa chỉ nội bộ bị từ chối ngay ở handler."""
    import urllib.request

    from poc.kaggle_worker.web.bench_api import _PrivateRefusingRedirectHandler

    handler = _PrivateRefusingRedirectHandler()
    request = urllib.request.Request("http://93.184.216.34/bench.json")
    with pytest.raises(ValueError) as excinfo:
        handler.redirect_request(request, None, 302, "Found", {}, newurl)
    assert "nội bộ" in str(excinfo.value)


def test_redirect_handler_allows_public_target():
    """Redirect tới địa chỉ công cộng vẫn được đi tiếp như thường."""
    import urllib.request

    from poc.kaggle_worker.web.bench_api import _PrivateRefusingRedirectHandler

    handler = _PrivateRefusingRedirectHandler()
    request = urllib.request.Request("http://93.184.216.34/bench.json")
    new_request = handler.redirect_request(
        request, None, 302, "Found", {}, "http://93.184.216.34/other.json")
    assert new_request.full_url == "http://93.184.216.34/other.json"


@pytest.mark.parametrize("target", [
    "http://169.254.169.254/latest/meta-data/",
    "http://192.168.1.5/bo.json",
    "http://127.0.0.1:9/bo.json",
])
def test_download_refuses_redirect_to_private_address(monkeypatch, target):
    """Pha 3 (Việc 5-A) + quyết 05/12, e2e bằng server thật: link
    redirect tới địa chỉ nội bộ bị từ chối ở hop redirect, không đi
    tiếp. Chỉ đúng server fixture được cho qua (xem
    _allow_fixture_server_only) — đích redirect kiểm thật."""
    from poc.kaggle_worker.web.bench_api import _download

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        _allow_fixture_server_only(monkeypatch, server.server_address[1])
        with pytest.raises(ValueError) as excinfo:
            _download(f"http://127.0.0.1:{server.server_address[1]}/bench.json")
        assert "nội bộ" in str(excinfo.value)
    finally:
        server.shutdown()


def test_download_private_link_error_never_echoes_credentials():
    """Link nội bộ có credential nhúng: lỗi chặn nêu IP bị chặn nhưng
    không bao giờ echo mật khẩu trong link."""
    from poc.kaggle_worker.web.bench_api import _download

    with pytest.raises(ValueError) as excinfo:
        _download("http://alice:s3cr3t-pw@192.168.1.5/x.json")
    assert "s3cr3t-pw" not in str(excinfo.value)
    assert "192.168.1.5" in str(excinfo.value)


def test_create_set_from_private_link_is_refused(site):
    """Route biến từ chối IP nội bộ thành 400 với lý do rõ ràng."""
    response = site["client"].post(
        "/api/bench/sets", data={"link": "http://192.168.1.5/bo.json"})
    assert response.status_code == 400, response.text
    assert "nội bộ" in response.json()["detail"]
    assert "192.168.1.5" in response.json()["detail"]


def test_create_set_from_credentialed_link_fails_cleanly_without_leaking(
        site, monkeypatch):
    """A link with embedded credentials: the download fails (urllib drops
    such a connection), but it must fail as a clean 400 — never a raw 500
    — and the password must appear in no response."""
    # Server fixture là loopback (bị chặn từ quyết 05/12): tắt điểm kiểm
    # IP để test này tiếp tục kiểm đường tải-có-credential, không kiểm
    # nhầm cổng IP. Ca credential + IP riêng có test riêng ở trên.
    _bypass_private_host_check(monkeypatch)
    payload = json.dumps(V1_TASKS_JSON).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://alice:s3cr3t-pw@127.0.0.1:{server.server_address[1]}/bo-thu.json"
        response = site["client"].post("/api/bench/sets", data={"link": url})
    finally:
        server.shutdown()
    assert response.status_code == 400, response.text
    assert "s3cr3t-pw" not in response.text


def test_migrated_legacy_link_origin_is_redacted(tmp_path):
    """A legacy sets.json whose link origin carries a password migrates
    with the password stripped — GET /api/bench/sets never echoes it."""
    bench_dir = tmp_path / "bench"
    bench_dir.mkdir()
    (bench_dir / "sets.json").write_text(json.dumps([{
        "id": "bo-cu", "name": "Bộ cũ", "kind": "custom", "format": "json",
        "origin": {"type": "link", "url": "http://alice:s3cr3t-pw@example.com/bo.json"},
        "task_count": 0, "imported": 0, "task_ids": [], "skipped": [],
        "status": "ready", "note": "", "created_at": "2026-11-28 09:00"}]),
        encoding="utf-8")
    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: None))
    client = TestClient(app)
    sets = {s["id"]: s for s in client.get("/api/bench/sets").json()["sets"]}
    assert sets["bo-cu"]["origin"]["url"] == "http://example.com/bo.json"
    assert "s3cr3t-pw" not in client.get("/api/bench/sets").text


# ------------------------------------------------------------------ per-set detail + run
def test_set_detail_custom_lists_its_tasks(site):
    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    detail = site["client"].get(f"/api/bench/sets/{set_id}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["kind"] == "custom" and body["task_count"] == 2
    assert [t["id"] for t in body["tasks"]] == ["md-custom-1", "md-custom-2"]


def test_set_detail_marks_invalid_task_with_errors(site):
    """A task folder whose task.yaml no longer validates stays in the
    set detail with ``ok: false`` + structured errors (the page marks
    it "chưa hợp lệ — không chạy được" with the reason), and the set's
    ``runnable`` count excludes it — the task list must never present
    a broken task as runnable."""
    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    task_yaml = site["path"] / "bench-tasks" / "md-custom-1" / "task.yaml"
    raw = yaml.safe_load(task_yaml.read_text(encoding="utf-8"))
    raw["axes"] = ["Không phải trục"]
    raw.pop("axis", None)
    task_yaml.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")

    detail = site["client"].get(f"/api/bench/sets/{set_id}")
    assert detail.status_code == 200, detail.text
    tasks = {t["id"]: t for t in detail.json()["tasks"]}
    assert tasks["md-custom-1"]["ok"] is False
    assert tasks["md-custom-1"]["errors"], "invalid task must carry its validation errors"
    assert tasks["md-custom-2"]["ok"] is True
    assert _sets(site["client"])[set_id]["runnable"] == 1


def test_run_custom_set_uses_speed_carrier_and_records_label(site):
    """Lock (per-set run): a custom set runs with the cheap ``speed``
    carrier (not the 24-scenario ``lead`` carrier, which IS the Kite set)
    and the run label is recorded for exactly that set."""
    created = site["client"].post(
        "/api/bench/sets", files={"file": ("bo-thu.json", json.dumps(V1_TASKS_JSON),
                                           "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    response = site["client"].post(f"/api/bench/sets/{set_id}/run",
                                   json={"worker": "kaggle-han"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["set_id"] == set_id and body["suites"] == "speed"
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        label = store.get_run_label(body["label"])
        assert label is not None and label.set_id == set_id
    finally:
        store.close()


def test_run_without_bench_start_returns_501(site):
    site["ctx"].ops = lambda: SimpleNamespace(db_path=None)
    response = site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 501, response.text


def test_run_bench_start_kite_tool_error_returns_409(site):
    """A KiteToolError from bench_start (e.g. the gate inside it trips)
    is a 409 with the reason, not a 500."""
    from poc.kaggle_worker.mcp_server import KiteToolError

    class FailingOps(FakeOps):
        async def bench_start(self, *args, **kwargs):
            raise KiteToolError("gateway đang bận, thử lại sau")

    site["ctx"].ops = lambda: FailingOps(site["path"])
    response = site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "gateway đang bận" in response.text


def test_history_half_up_boundary_overall_20_is_level_2(site):
    """Lock (half-up at the boundary): the eight axes average 19.95,
    which rounds half-up to 20.0 -> L2. Python's round() (banker's)
    would give 19.9 -> L1, so this test pins the rounding rule."""
    axes = {"Coding": 20.0, "Phân tích": 20.0, "Suy luận": 20.0, "Tốc độ": 20.0,
            "Đúng việc": 20.0, "Chi phí": 20.0, "Ổn định": 20.0, "Trí nhớ": 19.6}
    assert sum(axes.values()) / 8 == 19.95  # the unrounded mean sits below 20
    record = bc.build_run_result(
        axis_counts=_counts_for(axes),
        system_config={"worker": "kaggle-han", "model": "qwen3.6",
                       "harness": "poc/kaggle_worker/bench.py",
                       "harness2": "poc/kaggle_worker/harness2.py"},
        gate_set="gate-v1")
    assert record["overall"] == 20.0 and record["level"]["level"] == 2
    _write_results(site, "run-half-up", "run-half-up",
                   {"qwen3.6": {"v1": []}}, criteria_runs=[record])
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert len(rows) == 1
    assert rows[0]["overall"] == 20.0 and rows[0]["level"]["level"] == 2


# ------------------------------------------------- stamp gate (b5-review R3)
def _fake_stamp(**overrides):
    """A hand-made v2 stamp claiming 100 on every axis (the R3 attack):
    no counts behind the scores unless a test adds them."""
    record = {"criteria_version": "v2", "gate_set": "gate-v1",
              "axes": {a: 100.0 for a in bc.AXES}, "axes_counts": None,
              "axes_status": None, "overall": 100.0, "overall_axes": 8,
              "level": bc.level_to_dict(bc.level_for(100.0)),
              "system_config": {"worker": "kaggle-han", "model": "qwen3.6"}}
    record.update(overrides)
    return record


def _runs_body(site):
    response = site["client"].get("/api/bench/runs")
    assert response.status_code == 200, response.text
    return response.json()


def test_history_v2_stamp_without_counts_is_refused(site):
    """R3: a v2 stamp with no axes_counts shows no scores and never
    joins the official overall — the store's anti-fabrication gate
    applies to stamps read from disk too."""
    _write_results(site, "run-fake", "run-fake",
                   {"qwen3.6": {"v1": [{"id": "a", "passed": True}]}},
                   criteria_runs=[_fake_stamp()])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["kind"] == "kite"
    assert row["overall"] is None and row["level"] is None
    assert row["axes"]["Coding"] is None and row["axes_counts"] is None
    assert "axes_counts" in row["stamp_error"]
    assert "stamp bị từ chối" in row["note"]
    assert row["passed"] == 1 and row["total"] == 1  # raw outcomes still show
    assert body["official"]["runs"] == 0
    assert body["official"]["excluded_runs"] >= 1


def test_history_v2_stamp_counts_mismatch_is_refused(site):
    """Axes claiming 100 over counts of 0/10: refused, not displayed."""
    _write_results(site, "run-fake", "run-fake", {"qwen3.6": {"v1": []}},
                   criteria_runs=[_fake_stamp(
                       axes_counts={a: {"passed": 0, "total": 10} for a in bc.AXES},
                       axes_status={a: "ok" for a in bc.AXES})])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["axes"]["Coding"] is None and row["overall"] is None
    assert "không khớp" in row["stamp_error"]
    assert body["official"]["runs"] == 0


def test_history_v2_stamp_overall_mismatch_is_refused(site):
    """Consistent counts/axes (50) under a fabricated overall (100,
    level 5): the stored overall deviates from the exact
    recomputation by far more than 0.1 — refused."""
    record = _kite_record(50.0)
    record["overall"] = 100.0
    record["level"] = bc.level_to_dict(bc.level_for(100.0))
    _write_results(site, "run-fake", "run-fake", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["overall"] is None and row["level"] is None
    assert row["stored_overall"] == 100.0  # kept as history, never displayed as score
    assert "overall" in row["stamp_error"] and "quá 0,1" in row["stamp_error"]
    assert body["official"]["runs"] == 0


def _boundary_stamp(counts, stored_overall):
    """A pre-fix stamp: counts/axes exact, stored overall (and its
    level) carrying the old float .x5-boundary rounding."""
    record = bc.build_run_result(
        axis_counts=counts,
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v1")
    record["overall"] = stored_overall
    record["level"] = bc.level_to_dict(bc.level_for(stored_overall))
    return record


def test_history_v2_stamp_rounding_deviation_accepted_with_exact_overall(site):
    """R1×R3 law: counts are the ground truth. An old stamp whose
    stored overall is 0.1 below the exact recomputation (float broke
    the .x5 boundary: (55.8+42.9)/2 = 49.35 -> exact 49.4, stored
    49.3) is accepted — the exact overall displays and feeds the
    official, the stored number stays as history."""
    counts = {"Coding": {"passed": 558, "total": 1000},
              "Suy luận": {"passed": 429, "total": 1000}}
    record = _boundary_stamp(counts, 49.3)
    assert bc.run_overall(record["axes"]) == 49.4  # the exact recomputation
    _write_results(site, "run-boundary", "run-boundary", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["stamp_error"] is None
    assert row["overall"] == 49.4
    assert row["stored_overall"] == 49.3
    assert row["level"]["level"] == 3
    assert "tính lại chính xác" in row["note"]
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 49.4


def test_history_v2_stamp_boundary_level_flip_uses_exact_overall(site):
    """The level-flip boundary: exact mean 39.95 -> 40.0 (level 3),
    stored float overall 39.9 (level 2). Accepted with the exact
    overall and its level displayed — the rounding deviation alone
    never refuses the stamp."""
    counts = {"Coding": {"passed": 0, "total": 10},
              "Phân tích": {"passed": 0, "total": 10},
              "Suy luận": {"passed": 0, "total": 10},
              "Tốc độ": {"passed": 423, "total": 1000},
              "Đúng việc": {"passed": 974, "total": 1000},
              "Chi phí": {"passed": 10, "total": 10}}
    record = _boundary_stamp(counts, 39.9)
    assert bc.run_overall(record["axes"]) == 40.0
    _write_results(site, "run-flip", "run-flip", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["stamp_error"] is None
    assert row["overall"] == 40.0 and row["level"]["level"] == 3
    assert row["stored_overall"] == 39.9
    assert body["official"]["overall"] == 40.0


def test_history_v2_stamp_deviation_beyond_rounding_is_refused(site):
    """0.2 below the exact overall is beyond float rounding error:
    refused like any other counts contradiction."""
    counts = {"Coding": {"passed": 558, "total": 1000},
              "Suy luận": {"passed": 429, "total": 1000}}
    record = _boundary_stamp(counts, 49.2)
    _write_results(site, "run-off", "run-off", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["overall"] is None and "quá 0,1" in row["stamp_error"]
    assert body["official"]["runs"] == 0


def test_history_v2_stamp_positive_rounding_deviation_accepted(site):
    """The 0.1 tolerance is symmetric: a stored overall 0.1 ABOVE the
    exact recomputation (49.5 vs exact 49.4) is accepted the same way,
    with the exact overall displayed and feeding the official."""
    counts = {"Coding": {"passed": 558, "total": 1000},
              "Suy luận": {"passed": 429, "total": 1000}}
    record = _boundary_stamp(counts, 49.5)
    _write_results(site, "run-plus", "run-plus", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["stamp_error"] is None
    assert row["overall"] == 49.4 and row["stored_overall"] == 49.5
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 49.4


def test_history_v2_stamp_overall_missing_or_excess_is_refused(site):
    """Overall presence must match the counts: counts that yield an
    overall under a stamp claiming none, and counts that yield none
    (every axis under the 3-task floor) under a stamp claiming 50, are
    both refused — the stamp contradicts its own counts."""
    counts = {"Coding": {"passed": 558, "total": 1000},
              "Suy luận": {"passed": 429, "total": 1000}}
    missing = _boundary_stamp(counts, 49.4)
    missing["overall"] = None
    missing["level"] = None
    excess = bc.build_run_result(
        axis_counts={"Coding": {"passed": 2, "total": 2}},
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v1")
    assert excess["overall"] is None
    excess["overall"] = 50.0
    excess["level"] = bc.level_to_dict(bc.level_for(50.0))
    _write_results(site, "run-missing", "run-missing", {"qwen3.6": {"v1": []}},
                   criteria_runs=[missing])
    _write_results(site, "run-excess", "run-excess", {"qwen3.6": {"v1": []}},
                   criteria_runs=[excess])
    body = _runs_body(site)
    by_folder = {r["folder"]: r for r in body["runs"]}
    for folder in ("run-missing", "run-excess"):
        assert by_folder[folder]["overall"] is None, folder
        assert "không khớp" in by_folder[folder]["stamp_error"], folder
    assert body["official"]["runs"] == 0


def test_history_v2_stamp_status_or_axes_count_mismatch_is_refused(site):
    """Derived stamp fields must agree with the counts: an axes_status
    claiming ok on a 2-task axis, and an overall_axes claiming 8 over
    2 scored axes, are each refused."""
    counts = {"Coding": {"passed": 3, "total": 4},
              "Trí nhớ": {"passed": 2, "total": 2}}
    bad_status = bc.build_run_result(
        axis_counts=counts,
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v1")
    bad_status["axes_status"] = {**bad_status["axes_status"], "Trí nhớ": "ok"}
    bad_axes_count = bc.build_run_result(
        axis_counts=counts,
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v1")
    bad_axes_count["overall_axes"] = 8
    _write_results(site, "run-badstatus", "run-badstatus", {"qwen3.6": {"v1": []}},
                   criteria_runs=[bad_status])
    _write_results(site, "run-badcount", "run-badcount", {"qwen3.6": {"v1": []}},
                   criteria_runs=[bad_axes_count])
    body = _runs_body(site)
    by_folder = {r["folder"]: r for r in body["runs"]}
    assert "axes_status" in by_folder["run-badstatus"]["stamp_error"]
    assert "overall_axes" in by_folder["run-badcount"]["stamp_error"]
    assert all(r["overall"] is None for r in by_folder.values())
    assert body["official"]["runs"] == 0


def test_history_v1_stamp_overall_kept_verbatim_not_recomputed(site):
    """A v1 stamp's stored overall stands even when the v2 mean of its
    axes would differ: 62.5 stamped over eight 80s displays 62.5 with
    its level, never a recomputed 80."""
    v1 = {"criteria_version": "v1", "gate_set": "gate-v1",
          "axes": {a: 80.0 for a in bc.AXES},
          "overall": 62.5, "level": bc.level_to_dict(bc.level_for(62.5)),
          "system_config": {"worker": "kaggle-han", "model": "qwen3.6"}}
    _write_results(site, "run-v1-625", "run-v1-625", {"qwen3.6": {"v1": []}},
                   criteria_runs=[v1])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["stamp_error"] is None
    assert row["overall"] == 62.5 and row["level"]["level"] == 4
    assert row["axes"]["Coding"] == 80.0
    assert body["official"]["runs"] == 0  # v1 never joins the v2 official


def test_history_official_requires_exact_v2_and_current_gate(site):
    """R9 locked: the official overall counts only stamps with
    criteria_version exactly "v2" AND the current gate (gate-v1).
    Missing version, unknown version, missing gate and another gate
    all stay out — the gate cases still display their own scores
    honestly, the version cases are refused as unknown."""
    good = _kite_record(60.0)
    other_gate = bc.build_run_result(
        axis_counts=_counts_for({a: 100.0 for a in bc.AXES}),
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v2")
    no_gate = _kite_record(100.0)
    del no_gate["gate_set"]
    no_version = _kite_record(100.0)
    del no_version["criteria_version"]
    bad_version = _kite_record(100.0)
    bad_version["criteria_version"] = "V2"
    cases = {"run-good": good, "run-gate2": other_gate, "run-nogate": no_gate,
             "run-noversion": no_version, "run-vupper": bad_version}
    for folder, record in cases.items():
        _write_results(site, folder, folder, {"qwen3.6": {"v1": []}},
                       criteria_runs=[record])
    body = _runs_body(site)
    by_folder = {r["folder"]: r for r in body["runs"]}
    assert by_folder["run-good"]["overall"] == 60.0
    assert by_folder["run-gate2"]["overall"] == 100.0
    assert by_folder["run-gate2"]["gate_set"] == "gate-v2"
    assert by_folder["run-nogate"]["overall"] == 100.0
    assert by_folder["run-nogate"]["gate_set"] is None
    for folder in ("run-noversion", "run-vupper"):
        assert by_folder[folder]["overall"] is None
        assert by_folder[folder]["criteria_version"] is None
    assert body["official"]["runs"] == 1
    assert body["official"]["overall"] == 60.0
    assert body["official"]["excluded_runs"] == 4


def test_history_scores_only_stamp_is_refused(site):
    """A v2 stamp minted by build_run_result(axis_scores=...) carries
    scores with no counts behind them: the read gate refuses it."""
    record = bc.build_run_result(
        axis_scores={a: 80.0 for a in bc.AXES},
        system_config={"worker": "kaggle-han", "model": "qwen3.6"},
        gate_set="gate-v1")
    assert record["axes_counts"] is None
    _write_results(site, "run-scores-only", "run-scores-only",
                   {"qwen3.6": {"v1": []}}, criteria_runs=[record])
    body = _runs_body(site)
    assert body["runs"][0]["overall"] is None
    assert "axes_counts" in body["runs"][0]["stamp_error"]
    assert body["official"]["runs"] == 0


def test_history_out_of_range_axis_refused_and_valid_run_survives(site):
    """One stamp with axis score 150 must not 500 the whole history:
    it is refused with a reason, the valid run beside it still lists
    and alone feeds the official overall."""
    _write_results(site, "run-bad", "run-bad", {"qwen3.6": {"v1": []}},
                   criteria_runs=[_fake_stamp(
                       axes={a: 150.0 for a in bc.AXES},
                       axes_counts=_counts_for({a: 100.0 for a in bc.AXES}))])
    _write_results(site, "run-good", "run-good", {"qwen3.6": {"v1": []}},
                   criteria_runs=[_kite_record(60.0)])
    body = _runs_body(site)
    by_folder = {r["folder"]: r for r in body["runs"]}
    assert by_folder["run-bad"]["overall"] is None
    assert "150" in by_folder["run-bad"]["stamp_error"]
    assert by_folder["run-good"]["overall"] == 60.0
    assert by_folder["run-good"]["stamp_error"] is None
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 60.0


def test_history_unknown_version_stamp_is_refused_as_unknown(site):
    """criteria_version "V2"/"v9"/missing is an unknown version: no
    scores, criteria_version shown as None (unknown), never averaged
    into the v2 official (b5-review R9/R10 at the stamp path)."""
    missing = _kite_record(70.0)
    del missing["criteria_version"]
    cases = {"run-vupper": _fake_stamp(criteria_version="V2",
                                       axes_counts=_counts_for({a: 100.0 for a in bc.AXES})),
             "run-v9": _fake_stamp(criteria_version="v9",
                                   axes_counts=_counts_for({a: 100.0 for a in bc.AXES})),
             "run-vmissing": missing}
    for folder, record in cases.items():
        _write_results(site, folder, folder, {"qwen3.6": {"v1": []}},
                       criteria_runs=[record])
    body = _runs_body(site)
    assert len(body["runs"]) == 3
    for row in body["runs"]:
        assert row["overall"] is None and row["level"] is None
        assert row["criteria_version"] is None
        assert "không rõ version" in row["stamp_error"]
    assert body["official"]["runs"] == 0
    assert body["official"]["excluded_runs"] == 3


def test_history_missing_gate_stamp_displays_but_stays_out_of_official(site):
    """A valid stamp with no gate_set is a networked/unknown-gate run:
    its scores display, but it never joins the gate-v1 official by
    default (b5-review R9, gate half)."""
    record = _kite_record(70.0)
    del record["gate_set"]
    _write_results(site, "run-nogate", "run-nogate", {"qwen3.6": {"v1": []}},
                   criteria_runs=[record])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["overall"] == 70.0 and row["stamp_error"] is None
    assert row["gate_set"] is None
    assert body["official"]["runs"] == 0
    assert body["official"]["excluded_runs"] == 1


def test_history_v1_stamp_keeps_its_numbers(site):
    """Stamp v1 keeps the old law: numbers verbatim, an overall of
    None stays None (never recomputed under v2), and v1 never joins
    the v2 official."""
    v1 = {"criteria_version": "v1", "gate_set": "gate-v1",
          "axes": {**{a: 80.0 for a in bc.AXES}, "Chi phí": None},
          "overall": None, "level": None,
          "system_config": {"worker": "kaggle-han", "model": "qwen3.6"}}
    _write_results(site, "run-v1", "run-v1", {"qwen3.6": {"v1": []}},
                   criteria_runs=[v1])
    body = _runs_body(site)
    row = body["runs"][0]
    assert row["criteria_version"] == "v1" and row["stamp_error"] is None
    assert row["overall"] is None  # not recomputed from the 80s
    assert row["axes"]["Coding"] == 80.0
    assert row["axes_status"]["Chi phí"] == "no_tasks"
    assert body["official"]["runs"] == 0
    # A v1 stamp with an out-of-range axis is refused, not a 500.
    _write_results(site, "run-v1-bad", "run-v1-bad", {"qwen3.6": {"v1": []}},
                   criteria_runs=[{**v1, "axes": {a: 150.0 for a in bc.AXES},
                                   "overall": 80.0}])
    body = _runs_body(site)
    bad = next(r for r in body["runs"] if r["folder"] == "run-v1-bad")
    assert bad["overall"] is None and bad["stamp_error"] is not None


def test_history_official_ignores_fabricated_stamp(site):
    """Three valid gate runs + one fabricated 100: the official
    overall is the valid runs' mean, the fake counts as excluded."""
    for i, overall in enumerate((60.0, 62.0, 64.0)):
        _write_results(site, f"run-{i}", f"run-{i}", {"qwen3.6": {"v1": []}},
                       criteria_runs=[_kite_record(overall)])
    _write_results(site, "run-fake", "run-fake", {"qwen3.6": {"v1": []}},
                   criteria_runs=[_fake_stamp()])
    body = _runs_body(site)
    assert body["official"]["official"] is True
    assert body["official"]["runs"] == 3
    assert body["official"]["overall"] == 62.0
    assert body["official"]["excluded_runs"] >= 1


def test_history_malformed_criteria_records_do_not_crash(site):
    """Junk inside the criteria block / outcomes is skipped with the
    valid stamp beside it still listing — history never 500s on one
    broken record."""
    _write_results(site, "run-junk", "run-junk",
                   {"qwen3.6": {"v1": ["junk", {"id": "a", "passed": True}],
                                "code": "not-a-list"}},
                   criteria_runs=["junk", _kite_record(55.0)])
    body = _runs_body(site)
    assert len(body["runs"]) == 1
    assert body["runs"][0]["overall"] == 55.0
    assert body["runs"][0]["passed"] == 1 and body["runs"][0]["total"] == 1


# ------------------------------------------------- pending checkout (R11)
def _post_pending_swe(site, instance, **data):
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")},
        data=data)
    assert response.status_code == 201, response.text
    return response.json()


def test_pending_swe_keeps_axis_declaration_and_checkout_applies_it(site, tmp_path):
    """R11: a SWE set imported without a checkout stores its axis
    declaration (Suy luận) and its instances; completing it with a
    checkout applies the stored declaration — the task carries
    Suy luận without anything being re-entered."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    body = _post_pending_swe(site, instance, axis="Suy luận")
    assert body["status"] == "pending_checkout"
    assert body["axis_declaration"]["axis"] == "Suy luận"
    assert body["pending_count"] == 1
    assert "Suy luận" in body["note"] and "đã lưu" in body["note"]
    set_id = body["id"]
    stored = _sets(site["client"])[set_id]
    assert stored["axis_declaration"]["axis"] == "Suy luận"
    assert stored["pending_count"] == 1
    # Still not runnable while pending.
    assert site["client"].post(f"/api/bench/sets/{set_id}/run",
                               json={}).status_code == 409

    done = site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                               json={"repo_checkout": str(repo)})
    assert done.status_code == 200, done.text
    done_body = done.json()
    assert done_body["status"] == "ready" and done_body["imported"] == 1
    assert done_body["pending_count"] == 0
    assert done_body["import_report"][0]["axis"] == "Suy luận"
    detail = site["client"].get(f"/api/bench/sets/{set_id}").json()
    tasks = [t for t in detail["tasks"] if t["id"] == "sample__calc-1"]
    assert tasks and tasks[0]["axis"] == "Suy luận", detail
    stored = _sets(site["client"])[set_id]
    assert stored["status"] == "ready" and stored["pending_count"] == 0
    assert stored["axis_declaration"]["axis"] == "Suy luận"  # kept as applied record
    # Completing twice is refused; running is no longer blocked by pending.
    assert site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                               json={"repo_checkout": str(repo)}).status_code == 409
    run = site["client"].post(f"/api/bench/sets/{set_id}/run", json={})
    assert run.status_code == 200, run.text


def test_pending_swe_checkout_applies_required_fields(site, tmp_path):
    """The stored declaration carries the axis's required fields too:
    Tốc độ declared with par_seconds=90 at import time lands on the
    task at checkout."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    body = _post_pending_swe(site, instance, axis="Tốc độ", par_seconds="90")
    assert body["axis_declaration"]["par_seconds"] == 90.0
    assert "par_seconds=90" in body["note"]
    done = site["client"].post(f"/api/bench/sets/{body['id']}/checkout",
                               json={"repo_checkout": str(repo)})
    assert done.status_code == 200, done.text
    task_yaml = yaml.safe_load(
        (site["path"] / "bench-tasks" / "sample__calc-1" / "task.yaml")
        .read_text(encoding="utf-8"))
    assert task_yaml["axis"] == "Tốc độ"
    assert task_yaml["par_seconds"] == 90


def test_checkout_refuses_bad_requests_and_keeps_pending(site, tmp_path):
    """Checkout gates: unknown set 404, non-pending set 409, missing /
    non-directory checkout 400 — and a checkout whose import yields
    nothing (Tốc độ declared without its par) is a 400 that leaves
    the set pending with its stored declaration intact."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    assert site["client"].post("/api/bench/sets/khong-co/checkout",
                               json={"repo_checkout": str(repo)}).status_code == 404
    ready = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.json", json.dumps(V1_TASKS_JSON), "application/json")})
    assert ready.status_code == 201, ready.text
    assert site["client"].post(f"/api/bench/sets/{ready.json()['id']}/checkout",
                               json={"repo_checkout": str(repo)}).status_code == 409

    body = _post_pending_swe(site, instance, axis="Tốc độ")
    set_id = body["id"]
    assert site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                               json={}).status_code == 400
    assert site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                               json={"repo_checkout": str(tmp_path / "khong-co")}
                               ).status_code == 400
    failed = site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                                 json={"repo_checkout": str(repo)})
    assert failed.status_code == 400, failed.text
    assert "par_seconds" in failed.text
    stored = _sets(site["client"])[set_id]
    assert stored["status"] == "pending_checkout"
    assert stored["pending_count"] == 1
    assert stored["axis_declaration"]["axis"] == "Tốc độ"


def test_checkout_legacy_pending_without_stored_items_409(site):
    """A pending set from before declarations/instances were stored
    cannot be completed by checkout: a clear 409 says to re-import
    with the checkout (simulated by clearing the stored items)."""
    body = _post_pending_swe(site, _swe_instance(), axis="Suy luận")
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.update_set_detail(body["id"], pending_items=[])
    finally:
        store.close()
    response = site["client"].post(f"/api/bench/sets/{body['id']}/checkout",
                                   json={"repo_checkout": str(site["path"])})
    assert response.status_code == 409, response.text
    assert "nhập lại" in response.text


def test_create_set_nonfinite_form_numbers_are_400_naming_the_field(site):
    """inf/NaN par/budget/timeout form values are a 400 naming the
    field -- ``value <= 0`` alone lets both through (inf and NaN
    comparisons are False), so the form gate checks isfinite."""
    for field, value in (("par_seconds", "inf"), ("par_seconds", "nan"),
                         ("cost_budget_usd", "inf"),
                         ("cost_budget_gpu_minutes", "-inf"),
                         ("agent_timeout", "inf"), ("test_timeout", "nan")):
        response = site["client"].post(
            "/api/bench/sets",
            files={"file": ("bo.json", "[]", "application/json")},
            data={field: value})
        assert response.status_code == 400, (field, value, response.text)
        assert field in response.json()["detail"], response.text


# ------------------------------------------------------------------ delete set (Việc 5)
def _create_v1_set(site, name="bo-xoa-thu"):
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo-xoa.json", json.dumps(V1_TASKS_JSON), "application/json")},
        data={"name": name})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_delete_custom_set_removes_set_disk_and_history(site):
    """Việc 5 (quyết Thuận 03/12): DELETE /api/bench/sets/{id} xóa bộ TỰ
    THÊM hẳn — khỏi danh sách, detail 404, thư mục bài trên đĩa mất, và
    lịch sử chạy của bộ mất theo (nhãn + thư mục kết quả + hàng runs),
    trong khi lịch sử của bộ khác giữ nguyên."""
    set_id = _create_v1_set(site)
    tasks_root = site["path"] / "bench-tasks"
    assert (tasks_root / "md-custom-1" / "task.yaml").is_file()
    assert (tasks_root / "md-custom-2" / "task.yaml").is_file()
    # Lịch sử của bộ này: nhãn lần đo + thư mục kết quả + một hàng runs đã chấm.
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.record_run_label("run-del-1", set_id, set_name="bo-xoa-thu",
                               worker="kaggle-han", model="qwen3.6",
                               started="2026-12-03 10:00")
        store.record_run(set_id, "2026-12-03", "kaggle-han", 1, 2, run_id="del-r1")
    finally:
        store.close()
    _write_results(site, "run-del-1", "run-del-1",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True},
                                        {"id": "md-custom-2", "passed": False}]}})
    # Lịch sử của Kite nội bộ phải sống sót nguyên vẹn.
    _write_results(site, "run-kite-keep", "run-kite-keep",
                   {"qwen3.6": {"lead": [{"id": "L01", "passed": True}]}},
                   criteria_runs=[_kite_record(60.0)])
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert {r["set_id"] for r in rows} == {set_id, "kite"}

    response = site["client"].delete(f"/api/bench/sets/{set_id}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True and body["id"] == set_id

    assert set_id not in _sets(site["client"])
    assert site["client"].get(f"/api/bench/sets/{set_id}").status_code == 404
    assert not (tasks_root / "md-custom-1").exists()
    assert not (tasks_root / "md-custom-2").exists()
    assert not (site["path"] / "bench" / "run-del-1").exists()
    assert (site["path"] / "bench" / "run-kite-keep" / "results.json").is_file()
    rows = site["client"].get("/api/bench/runs").json()["runs"]
    assert [r["set_id"] for r in rows] == ["kite"]
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        assert store.get_set(set_id) is None
        assert store.get_set_detail(set_id) is None
        assert store.list_runs(set_id) == []
        assert [label for label in store.list_run_labels() if label.set_id == set_id] == []
    finally:
        store.close()
    assert any(call[1] == "bench_set_delete" and call[2] == set_id
               for call in site["audit"]), site["audit"]
    # Xóa lần nữa: bộ không còn tồn tại.
    assert site["client"].delete(f"/api/bench/sets/{set_id}").status_code == 404


def test_delete_builtin_sets_409(site):
    """3 bộ có sẵn (kite, terminal-bench, swe-bench) không xóa được: 409
    nêu đúng lý do, và cả 3 vẫn còn trong danh sách + detail."""
    for set_id in ("kite", "terminal-bench", "swe-bench"):
        response = site["client"].delete(f"/api/bench/sets/{set_id}")
        assert response.status_code == 409, (set_id, response.text)
        assert "có sẵn" in response.json()["detail"]
        assert site["client"].get(f"/api/bench/sets/{set_id}").status_code == 200
    assert {"kite", "terminal-bench", "swe-bench"} <= set(_sets(site["client"]))


def test_delete_unknown_set_404(site):
    assert site["client"].delete("/api/bench/sets/khong-co-bo-nay").status_code == 404


def test_delete_while_bench_running_409(site):
    """Đang có lần đo giữ khóa bench thì không xóa được (409): lần đo
    offline thực thi mọi bài v1 trên đĩa, xóa thư mục bài giữa chừng sẽ
    đổi thứ đang đo. Khóa thả ra thì xóa được."""
    from poc.kaggle_worker import bench

    set_id = _create_v1_set(site)
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.record_run_label("dang-do-xoa", set_id, set_name="bo-xoa-thu",
                               worker="kaggle-han", model="qwen3.6",
                               started="2026-12-03 10:00")
    finally:
        store.close()
    lock = bench.acquire_lock(site["path"], label="dang-do-xoa",
                              out=site["path"] / "bench" / "dang-do-xoa")
    try:
        response = site["client"].delete(f"/api/bench/sets/{set_id}")
        assert response.status_code == 409, response.text
        assert "dang-do-xoa" in response.text
        assert set_id in _sets(site["client"])
        assert (site["path"] / "bench-tasks" / "md-custom-1").is_dir()
    finally:
        bench.release_lock(lock)
    assert site["client"].delete(f"/api/bench/sets/{set_id}").status_code == 200
    assert set_id not in _sets(site["client"])


def test_delete_holds_bench_lock_while_removing_disk(site, monkeypatch):
    """Xóa và chạy phải loại trừ nhau bằng chính khóa bench, không chỉ
    kiểm tra rồi mới xóa: trong lúc thư mục bài đang bị xóa, khóa phải
    đang được giữ (lần đo khởi động đúng khoảnh khắc đó bị BenchBusy từ
    chối thay vì nạp thiếu bài), và khóa phải thả ra sau khi xóa xong."""
    from poc.kaggle_worker import bench
    from poc.kaggle_worker.web import bench_api

    set_id = _create_v1_set(site)
    seen = {}
    real_remove = bench_api._remove_set_disk

    def _spy(state_dir, task_ids, run_folders):
        seen["holder"] = bench.running_bench(state_dir)
        try:
            bench.acquire_lock(state_dir, label="do-xen-ngang",
                               out=state_dir / "bench" / "do-xen-ngang")
            seen["busy"] = None
        except bench.BenchBusy as exc:
            seen["busy"] = str(exc)
        return real_remove(state_dir, task_ids, run_folders)

    monkeypatch.setattr(bench_api, "_remove_set_disk", _spy)
    response = site["client"].delete(f"/api/bench/sets/{set_id}")
    assert response.status_code == 200, response.text
    assert seen["holder"] is not None, "xóa đĩa mà không giữ khóa bench"
    assert set_id in str(seen["holder"].get("label") or "")
    assert seen["busy"] is not None, "lần đo xen ngang không bị từ chối"
    assert bench.running_bench(site["path"]) is None


def test_delete_set_auth_and_csrf_codes_match_other_writes(tmp_path):
    """Route xóa đi qua cùng auth() như mọi route ghi: chưa đăng nhập
    401, đã đăng nhập mà thiếu mã CSRF 403, đủ CSRF mới tới được cổng
    nghiệp vụ (bộ có sẵn → 409)."""
    import tests.poc.kaggle_worker.test_web as tw

    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from poc.kaggle_worker.web import security as sec

    raw = tw.raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": tw.NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(tw.PASSWORD), sealer.seal(tw.SECRET))
    ops, gateway = tw.FakeOps(), tw.FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    assert client.delete("/api/bench/sets/kite").status_code == 401
    login = client.post("/api/auth/login", json={
        "username": "han", "password": tw.PASSWORD,
        "code": sec.totp_code(tw.SECRET, int(clock["now"] // 30))})
    assert login.status_code == 200, login.text
    assert client.delete("/api/bench/sets/kite").status_code == 403
    headers = {"X-CSRF-Token": login.json()["csrf"]}
    assert client.delete("/api/bench/sets/kite", headers=headers).status_code == 409
    assert client.delete("/api/bench/sets/khong-co", headers=headers).status_code == 404


def test_delete_removes_renamed_task_folder_and_unlabeled_sole_history(site):
    """Xóa bộ phải sạch cả khi đĩa lệch sổ: thư mục bài bị đổi tên tay
    (tên thư mục ≠ id trong task.yaml, tag bench_set còn nguyên) vẫn bị
    xóa theo tag; thư mục kết quả không nhãn mà mọi outcome đều là bài
    của bộ này là lịch sử của bộ nên mất theo, còn thư mục kết quả lẫn
    bài của bộ khác thì giữ (không xóa lịch sử của bộ khác)."""
    set_id = _create_v1_set(site)
    tasks_root = site["path"] / "bench-tasks"
    (tasks_root / "md-custom-1").rename(tasks_root / "thu-muc-doi-ten")
    _write_results(site, "run-unlabeled-sole", "run-unlabeled-sole",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True},
                                        {"id": "md-custom-2", "passed": True}]}})
    _write_results(site, "run-unlabeled-mixed", "run-unlabeled-mixed",
                   {"qwen3.6": {"v1": [{"id": "md-custom-1", "passed": True},
                                        {"id": "bai-cua-bo-khac", "passed": False}]}})
    response = site["client"].delete(f"/api/bench/sets/{set_id}")
    assert response.status_code == 200, response.text
    assert not (tasks_root / "thu-muc-doi-ten").exists()
    assert not (tasks_root / "md-custom-2").exists()
    assert not (site["path"] / "bench" / "run-unlabeled-sole").exists()
    assert (site["path"] / "bench" / "run-unlabeled-mixed" / "results.json").is_file()


def test_delete_disk_error_409_never_leaks_server_path(site, monkeypatch):
    """A2 probe: the DELETE disk-failure 409 must not echo the raw
    OSError — ``str(exc)`` carries the absolute server path of the
    folder that failed. The detail carries the error type + strerror
    only, and the set stays intact so the delete can be retried."""
    from poc.kaggle_worker.web import bench_api

    set_id = _create_v1_set(site)

    def _boom(state_dir, task_ids, run_folders):
        raise OSError(13, "Permission denied",
                      "/home/hatch/workspace/kite/bench-tasks/md-custom-1")

    monkeypatch.setattr(bench_api, "_remove_set_disk", _boom)
    response = site["client"].delete(f"/api/bench/sets/{set_id}")
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "Permission denied" in detail
    assert "/home/hatch" not in detail and "bench-tasks" not in detail
    assert "md-custom-1" not in detail
    # Bộ còn nguyên để xóa lại được sau khi sửa lỗi đĩa.
    assert set_id in _sets(site["client"])
    assert (site["path"] / "bench-tasks" / "md-custom-1").is_dir()
    monkeypatch.undo()
    assert site["client"].delete(f"/api/bench/sets/{set_id}").status_code == 200
