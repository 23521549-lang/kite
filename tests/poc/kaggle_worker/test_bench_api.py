"""Bench page back end (``poc/kaggle_worker/web/bench_api.py``).

The router is tested on its own FastAPI app (``create_app`` does not mount
it yet — the wave integration does that), with a fake ``ctx``/``ops``:
no gateway, no worker, no runner. A run is therefore never executed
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


def test_set_detail_kite_lists_24_scenarios(site):
    response = site["client"].get("/api/bench/sets/kite")
    assert response.status_code == 200, response.text
    body = response.json()
    scenarios = [t for t in body["tasks"] if t["kind"] == "scenario"]
    assert len(scenarios) == 24
    assert scenarios[0]["id"] == "L01" and scenarios[-1]["id"] == "L24"


def test_set_detail_unknown_404(site):
    assert site["client"].get("/api/bench/sets/khong-co").status_code == 404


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
    # Provenance wins: the task counts toward Terminal-Bench even though
    # it arrived in this custom set's zip.
    assert _sets(site["client"])["terminal-bench"]["imported"] == 1
    assert _sets(site["client"])[body["id"]]["imported"] == 0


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


def test_create_set_from_link(site):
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
        data["criteria"] = {"criteria_version": "v1", "gate_set": "gate-v1",
                            "runs": criteria_runs, "official": {}}
    (out / "results.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _kite_record(overall: float, worker: str = "kaggle-han", model: str = "qwen3.6"):
    """A criteria stamp built by the real ``bench_criteria`` (all eight
    axes at ``overall``), as the driver would write it."""
    return bc.build_run_result(axis_scores={a: overall for a in bc.AXES},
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
        record = bc.build_run_result(axis_scores={a: overall for a in bc.AXES},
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
        axis_scores=axes,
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
