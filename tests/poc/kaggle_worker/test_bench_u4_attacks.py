"""Pha 4 UNIT U4 — tấn công Bench: đếm task, cổng chạy, chuẩn v2, importer.

Bổ sung cho test_bench_run_gate / test_bench_importer_attacks /
test_bench_criteria (đã khóa phần lớn): lane này tấn công các lỗ chưa khóa —
đếm 4 chiều create==list==disk==detail sau import từng phần và hỏng giữa
chừng, hai start đồng thời thật, khóa-lấy-trước-spawn, biên điểm/Dreyfus qua
đường build_run_result, % bộ ngoài ở biên .x5, bomb zip theo hằng số thật,
YAML phình anchor, JSON lồng sâu.

Chuẩn Bench v2 (Thuận duyệt 02/12): mỗi task 1 trục chính khai trước; trục =
tỉ lệ đạt; trục <3 task "chưa đủ dữ liệu"; tổng = trung bình trục có dữ
liệu; Dreyfus chia đều 20 điểm; kết quả ngoài chỉ % + đúng/tổng.
"""

from __future__ import annotations

import asyncio
import io
import json
import stat
import zipfile
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from poc.kaggle_worker import bench, bench_criteria as bc
from poc.kaggle_worker.config import validate_config
from poc.kaggle_worker.mcp_server import KiteOps, KiteToolError

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import bench_api  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "bench"


# --------------------------------------------------------------------- fixtures
class FakeOps:
    def __init__(self, state_dir: Path):
        self.state_dir = state_dir
        self.db_path = None
        self.calls: list[tuple] = []

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append((tool, args, kwargs))
        return await method(*args, **kwargs)

    async def bench_start(self, confirm=False, label="", suites="code", models="",
                          repo_source="", polyglot="", polyglot_count=0, worker="",
                          network_hosts=None, network_ack=False, bench_root=""):
        self.calls.append(("bench_start", label, suites, models, worker))
        return {"started": confirm, "out": str(self.state_dir / "bench" / label)}


@pytest.fixture
def site(tmp_path):
    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: None))
    return {"client": TestClient(app, raise_server_exceptions=False),
            "ops": ops, "path": tmp_path}


def _sets(site) -> dict:
    response = site["client"].get("/api/bench/sets")
    assert response.status_code == 200, response.text
    return {s["id"]: s for s in response.json()["sets"]}


def _detail(site, set_id: str) -> dict:
    response = site["client"].get(f"/api/bench/sets/{set_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _disk_task_ids(state: Path) -> list[str]:
    root = state / "bench-tasks"
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir())


def _assert_loaded_matches_detail(site, set_id: str) -> dict:
    """Bất biến đếm: task_count_loaded của list == số task ok trong detail."""
    entry = _sets(site)[set_id]
    detail = _detail(site, set_id)
    ok_ids = sorted(t["id"] for t in detail["tasks"] if t["ok"])
    assert entry["task_count_loaded"] == len(ok_ids), (entry, detail["tasks"])
    assert entry["runnable"] == entry["task_count_loaded"]
    return detail


def _v1_task(task_id: str = "bai-1", **overrides) -> dict:
    task = {"id": task_id, "goal": "Viết hàm cộng hai số.", "kind": "code",
            "language": "vi", "axis": "Coding", "difficulty": "easy",
            "timeouts": {"agent": 600, "test": 300}, "environment": {},
            "files": {"add.py": "def add(a, b):\n    raise NotImplementedError\n"},
            "tests": {"test_add.py": "from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"}}
    task.update(overrides)
    return task


def _zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def _post_zip(site, entries, filename="bo.zip"):
    return site["client"].post(
        "/api/bench/sets",
        files={"file": (filename, _zip_bytes(entries), "application/zip")})


def _v1_zip_entries(folder: str, task: dict) -> list[tuple[str, bytes]]:
    return [
        (f"{folder}/task.yaml", yaml.safe_dump(task, allow_unicode=True).encode("utf-8")),
        (f"{folder}/files/add.py", b"def add(a, b):\n    return a + b\n"),
        (f"{folder}/tests/test_add.py",
         b"from add import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"),
    ]


def _tb_entries(name: str) -> list[tuple[str, bytes]]:
    src = FIXTURES / "tb-hello"
    return [(f"{name}/{path.relative_to(src)}", path.read_bytes())
            for path in sorted(src.rglob("*")) if path.is_file()]


def _write_disk_task(state: Path, task_id: str, payload: dict) -> None:
    task_dir = state / "bench-tasks" / task_id
    (task_dir / "files").mkdir(parents=True, exist_ok=True)
    (task_dir / "files" / "note.txt").write_text("dữ kiện\n", encoding="utf-8")
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")


def _scenario_payload(task_id: str, **overrides) -> dict:
    payload = {"id": task_id, "goal": "Trả lời câu hỏi.", "kind": "scenario",
               "language": "vi", "axis": "Suy luận", "difficulty": "easy",
               "timeouts": {"agent": 600, "test": 300}, "environment": {},
               "scenario": {"prompt": "Repo này làm gì?", "expect": []}}
    payload.update(overrides)
    return payload


# ============================================================ điểm chuẩn v2
def test_one_axis_with_data_radar_dot_and_overall():
    """Một trục đủ dữ liệu: radar đúng 1 chấm (7 trục còn lại null), tổng =
    điểm trục đó, overall_axes=1."""
    result = bc.build_run_result(
        axis_counts={"Coding": {"passed": 2, "total": 3}},
        system_config={"worker": "w", "model": "m"})
    assert result["axes"]["Coding"] == 66.7
    assert result["overall"] == 66.7
    assert result["overall_axes"] == 1
    assert result["level"]["level"] == 4  # 66,7 ∈ [60,80)
    radar = bc.radar_data(result["axes"])
    scored = [r for r in radar if r["score"] is not None]
    assert [r["axis"] for r in scored] == ["Coding"]
    assert result["axes_status"]["Coding"] == "ok"
    assert result["axes_status"]["Trí nhớ"] == "no_tasks"


def test_axis_with_a_single_passed_task_is_insufficient_not_scored():
    """Trục có đúng 1 task đạt: KHÔNG có điểm (chưa đủ dữ liệu), radar null,
    tổng loại trục đó ra — 1 task đạt không biến thành 100%."""
    axes, _counts, status = bc.scores_from_counts(
        {"Coding": {"passed": 1, "total": 1},
         "Suy luận": {"passed": 3, "total": 3}})
    assert axes["Coding"] is None
    assert status["Coding"] == "insufficient"
    assert bc.run_overall(axes) == 100.0  # chỉ Suy luận vào trung bình
    assert bc.overall_axes_count(axes) == 1
    radar = {r["axis"]: r["score"] for r in bc.radar_data(axes)}
    assert radar["Coding"] is None and radar["Suy luận"] == 100.0
    # Chỉ trục 1-task thì không có tổng nào cả.
    only = bc.scores_from_counts({"Coding": {"passed": 1, "total": 1}})[0]
    assert bc.run_overall(only) is None
    assert bc.level_for(bc.run_overall(only)) is None


def test_axis_exactly_three_tasks_boundary():
    """Biên đúng 3 task: 0/3 là điểm 0 THẬT (status ok), 1/3=33,3, 2/3=66,7;
    2 task dù đạt cả 2 vẫn chưa đủ dữ liệu."""
    assert bc.axis_score_from_counts(0, 3) == 0.0
    assert bc.axis_status(3) == "ok"
    assert bc.axis_score_from_counts(1, 3) == 33.3
    assert bc.axis_score_from_counts(2, 3) == 66.7
    assert bc.axis_score_from_counts(3, 3) == 100.0
    assert bc.axis_score_from_counts(2, 2) is None
    assert bc.axis_status(2) == "insufficient"
    # Điểm 0 thật vẫn vào trung bình tổng (khác hẳn trục thiếu dữ liệu).
    axes = bc.scores_from_counts({"Coding": {"passed": 0, "total": 3},
                                  "Suy luận": {"passed": 3, "total": 3}})[0]
    assert bc.run_overall(axes) == 50.0


@pytest.mark.parametrize("counts,expected_overall,expected_level", [
    # Biên Dreyfus qua tỉ lệ đạt thật: 3/15=20,0 → L2; 3/16=18,8 → L1.
    ({"Coding": {"passed": 3, "total": 15}}, 20.0, 2),
    ({"Coding": {"passed": 3, "total": 16}}, 18.8, 1),
    ({"Coding": {"passed": 2, "total": 5}}, 40.0, 3),
    ({"Coding": {"passed": 3, "total": 5}}, 60.0, 4),
    ({"Coding": {"passed": 4, "total": 5}}, 80.0, 5),
    ({"Coding": {"passed": 79, "total": 100}}, 79.0, 4),
    ({"Coding": {"passed": 5, "total": 5}}, 100.0, 5),
])
def test_dreyfus_boundaries_from_real_counts(counts, expected_overall, expected_level):
    result = bc.build_run_result(axis_counts=counts, system_config={"worker": "w"})
    assert result["overall"] == expected_overall
    assert result["level"]["level"] == expected_level


@pytest.mark.parametrize("scores,expected", [
    ({"Coding": 39.9, "Suy luận": 40.0}, (40.0, 3)),   # 39,95 nửa-lên → 40,0 → L3
    ({"Coding": 59.9, "Suy luận": 60.0}, (60.0, 4)),   # 59,95 → 60,0 → L4
    ({"Coding": 19.9, "Suy luận": 19.9}, (19.9, 1)),   # dưới biên giữ L1
    ({"Coding": 79.9, "Suy luận": 79.9}, (79.9, 4)),   # dưới biên giữ L4
])
def test_dreyfus_boundary_through_mean_rounding(scores, expected):
    """Tổng làm tròn nửa-lên TRƯỚC khi tra bậc: trung bình chạm biên .x5
    phải lên bậc cao hơn, không kẹt bậc dưới vì float."""
    overall = bc.run_overall(scores)
    assert (overall, bc.level_for(overall).number) == expected


def test_external_row_only_percent_and_counts():
    """Kết quả ngoài: chỉ % + đúng/tổng — axes/overall/level luôn None,
    kể cả khi mọi task đạt."""
    outcomes = [{"id": f"t{i}", "passed": i < 3} for i in range(4)]
    row = bench_api._external_row("f", "lbl", "2026-12-03", "m", "w",
                                  "terminal-bench", {}, outcomes)
    assert row["passed"] == 3 and row["total"] == 4 and row["percent"] == 75.0
    assert row["axes"] is None and row["overall"] is None and row["level"] is None
    assert row["axes_counts"] is None and row["axes_status"] is None
    assert row["failed"] == ["t3"]


def test_wilson_percent_exact_at_half_boundaries():
    """% phải nửa-lên chính xác ở mọi biên .x5 (m/2000): so với Fraction —
    đường float chia-trước-làm-tròn-sau không được lệch 0,1 ở bất kỳ biên."""
    for m in range(1, 2000, 2):
        for passed, total in ((m, 2000), (2 * m, 4000)):
            percent, _ci = bench_api._wilson_percent(passed, total)
            exact = bc._round_fraction_1dp(Fraction(100 * passed, total))
            assert percent == exact, (passed, total, percent, exact)
    assert bench_api._wilson_percent(0, 0) == (None, None)
    assert bench_api._wilson_percent(0, 5)[0] == 0.0


# ============================================================ đếm task 4 chiều
def test_partial_import_four_way_counts(site):
    """Import từng phần (2 v1 tốt + 1 v1 thiếu trục + 1 TB tốt): create ==
    list == disk == detail; bài TB đếm ở cả bộ tự thêm (membership) lẫn bộ
    Terminal-Bench có sẵn (provenance) — cùng 1 thư mục trên đĩa."""
    bad = _v1_task("bai-thieu-truc")
    del bad["axis"]
    entries = (_v1_zip_entries("bai-1", _v1_task("bai-1"))
               + _v1_zip_entries("bai-2", _v1_task("bai-2"))
               + _v1_zip_entries("bai-thieu-truc", bad)
               + _tb_entries("tb-hello"))
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "partial"
    assert sorted(body["task_ids"]) == ["bai-1", "bai-2", "tb-hello"]
    assert body["task_count_loaded"] == 3 and body["source_total"] == 4
    assert [s["task_id"] for s in body["skipped"]] == ["bai-thieu-truc"]

    entry = _sets(site)[body["id"]]
    assert entry["task_count_loaded"] == 3 == body["task_count_loaded"]
    assert entry["source_total"] == 4
    detail = _assert_loaded_matches_detail(site, body["id"])
    assert sorted(t["id"] for t in detail["tasks"] if t["ok"]) == sorted(body["task_ids"])
    assert _disk_task_ids(site["path"]) == ["bai-1", "bai-2", "tb-hello"]
    # Bài TB đồng thời thuộc bộ Terminal-Bench có sẵn.
    _assert_loaded_matches_detail(site, "terminal-bench")
    assert _sets(site)["terminal-bench"]["task_count_loaded"] == 1
    _assert_loaded_matches_detail(site, "kite")
    _assert_loaded_matches_detail(site, "swe-bench")


def test_counts_stay_consistent_after_folder_deleted_and_tag_added(site):
    """Sau import: xóa 1 thư mục → loaded giảm đúng 1 và detail hiện bài
    hỏng (không biến mất lặng lẽ); thêm tay 1 thư mục mang tag → loaded
    tăng đúng 1. Bất biến list==detail-ok giữ ở mọi bước."""
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1"))
                         + _v1_zip_entries("bai-2", _v1_task("bai-2")))
    assert response.status_code == 201, response.text
    set_id = response.json()["id"]
    _assert_loaded_matches_detail(site, set_id)

    import shutil
    shutil.rmtree(site["path"] / "bench-tasks" / "bai-2")
    detail = _assert_loaded_matches_detail(site, set_id)
    assert _sets(site)[set_id]["task_count_loaded"] == 1
    broken = [t for t in detail["tasks"] if not t["ok"]]
    assert [t["id"] for t in broken] == ["bai-2"]
    assert broken[0]["errors"][0]["code"] == "missing_file"

    _write_disk_task(site["path"], "bai-tay",
                     _scenario_payload("bai-tay", bench_set=set_id))
    detail = _assert_loaded_matches_detail(site, set_id)
    assert _sets(site)[set_id]["task_count_loaded"] == 2
    assert "bai-tay" in [t["id"] for t in detail["tasks"] if t["ok"]]


def test_mid_import_unexpected_failure_skips_not_500_no_orphan(site, monkeypatch):
    """Hỏng giữa chừng: importer TB ném lỗi bất ngờ ở bài thứ hai — bài đó
    bị skip có lý do (không 500), bài đầu nhập thật và đếm 4 chiều khớp;
    không thư mục mồ côi nào ở lại ngoài sổ."""
    from poc.kaggle_worker import bench_importers as bi

    real_import = bi.import_terminal_bench
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("đĩa chớp tắt giữa chừng")
        return real_import(*args, **kwargs)

    monkeypatch.setattr(bi, "import_terminal_bench", flaky)
    response = _post_zip(site, _tb_entries("tb-a") + _tb_entries("tb-b"))
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["tb-a"]
    assert body["status"] == "partial"
    assert [s["task_id"] for s in body["skipped"]] == ["tb-b"]
    assert "đĩa chớp tắt" in body["skipped"][0]["reason"]
    _assert_loaded_matches_detail(site, body["id"])
    assert _disk_task_ids(site["path"]) == ["tb-a"]
    assert _sets(site)["terminal-bench"]["task_count_loaded"] == 1


def test_store_failure_mid_create_leaves_no_orphan_tasks(site, monkeypatch):
    """Ghi kho hỏng sau khi đã ghi thư mục bài: create lỗi nhưng đĩa phải
    sạch — thư mục mang tag của một bộ không tồn tại sẽ chạy lén trong lần
    bench sau mà danh sách không hề hiện."""
    from poc.kaggle_worker.web import bench_store as bs

    def boom(self, *args, **kwargs):
        raise RuntimeError("kho bench hỏng")

    monkeypatch.setattr(bs.BenchStore, "add_set", boom)
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert response.status_code == 500
    assert _disk_task_ids(site["path"]) == []
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}


# ============================================================ cổng chạy
def _raw_config(tmp_path: Path) -> dict:
    return {
        "schema_version": 1,
        "temporal": {"endpoint": "127.0.0.1:7233", "task_queue": "kite-coding-tasks"},
        "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
        "harness2": {"checkout": "/tmp/h2", "cli": "/tmp/h2/cli"},
        "providers": [{
            "id": "kaggle-han", "adapter": "pull", "enabled": True, "owner": "han",
            "model": "qwen3.6", "models": ["devstral"], "capabilities": ["coding"],
            "quota": {"gpu_seconds": 108000, "concurrency": 1},
            "secrets": {"worker_token": f"file:{tmp_path / 'token'}"},
        }],
        "gateway": {"aliases": {"qwen3.6-fast": {"model": "qwen3.6", "params": {}}}},
    }


class _FakeClient:
    async def start_workflow(self, *_args, **_kwargs):
        raise AssertionError("no task should start here")


def _alive_status(*models: str, worker_id: str = "kaggle-han", draining: bool = False) -> dict:
    return {"workers": [{"worker_id": worker_id, "alive": True, "draining": draining,
                         "models": list(models)}]}


def _make_ops(tmp_path: Path, status=None, spawn=None):
    spawned: list[list[str]] = []

    async def connect(_endpoint):
        return _FakeClient()

    ops = KiteOps(validate_config(_raw_config(tmp_path)),
                  db_path=tmp_path / "state" / "scheduler.sqlite3",
                  state_dir=tmp_path / "state", allowed_roots=[tmp_path], connect=connect,
                  gateway_status=status if status is not None else (lambda: _alive_status("qwen3.6", "devstral")),
                  spawn=spawn if spawn is not None else (lambda cmd, log: spawned.append(cmd)))
    return ops, spawned


def _release_lock(tmp_path: Path) -> None:
    bench.release_lock(tmp_path / "state" / bench.LOCK_NAME)


def test_two_concurrent_starts_only_one_spawns(tmp_path):
    """Hai bench_start chạy ĐỒNG THỜI (cùng vòng lặp sự kiện, cổng worker
    nhường quyền giữa chừng): đúng một lần đo được sinh tiến trình, lần kia
    bị từ chối vì khóa — không có cửa sổ check-then-spawn."""
    ops, spawned = _make_ops(tmp_path)
    real_status = ops.worker_status

    async def slow_status():
        await asyncio.sleep(0.05)
        return await real_status()

    ops.worker_status = slow_status

    async def both():
        return await asyncio.gather(
            ops.bench_start(confirm=True, label="race-1"),
            ops.bench_start(confirm=True, label="race-2"),
            return_exceptions=True)

    try:
        results = asyncio.run(both())
        started = [r for r in results if isinstance(r, dict) and r.get("started")]
        refused = [r for r in results if isinstance(r, KiteToolError)]
        assert len(started) == 1, results
        assert len(refused) == 1 and "đang có một lần đo chạy" in str(refused[0])
        assert len(spawned) == 1
    finally:
        _release_lock(tmp_path)


def test_lock_is_held_before_spawn(tmp_path):
    """Khóa bench phải được lấy TRƯỚC khi sinh tiến trình con: tại thời
    điểm spawn, running_bench đã thấy lần đo này giữ khóa."""
    observed: dict = {}

    def spawn(cmd, log):
        observed["holder"] = bench.running_bench(tmp_path / "state")

    ops, _spawned = _make_ops(tmp_path, spawn=spawn)
    try:
        result = asyncio.run(ops.bench_start(confirm=True, label="lock-first"))
        assert result["started"] is True
        assert observed["holder"] is not None
        assert observed["holder"]["label"] == "lock-first"
    finally:
        _release_lock(tmp_path)


def test_confirm_false_takes_no_lock_and_spawns_nothing(tmp_path):
    """confirm=False chỉ hỏi xác nhận: không lấy khóa, không spawn — và
    lần confirm=True ngay sau vẫn chạy được (khóa không bị giữ oan)."""
    ops, spawned = _make_ops(tmp_path)
    try:
        asked = asyncio.run(ops.bench_start(confirm=False, label="ask-1"))
        assert asked.get("confirm_needed") is True
        assert not spawned
        assert bench.running_bench(tmp_path / "state") is None
        started = asyncio.run(ops.bench_start(confirm=True, label="ask-1"))
        assert started["started"] is True and len(spawned) == 1
    finally:
        _release_lock(tmp_path)


def test_pinned_worker_alive_but_not_serving_model_reason_names_pin(tmp_path):
    """Ghim worker đang sống nhưng không phục vụ model cần đo: lý do nêu
    đúng worker ghim + model, không spawn."""
    ops, spawned = _make_ops(tmp_path, status=lambda: _alive_status("devstral"))
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="pin-1",
                                    models="qwen3.6", worker="kaggle-han"))
    message = str(excinfo.value)
    assert "kaggle-han" in message and "qwen3.6" in message
    assert not spawned


def test_suites_empty_and_mixed_unknown_refused(tmp_path):
    """Suites rỗng và suites trộn tên lạ đều bị từ chối tại cổng, nêu tên
    lạ; không spawn."""
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError):
        asyncio.run(ops.bench_start(confirm=True, label="s-empty", suites=""))
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="s-mixed", suites="speed,xyz"))
    assert "xyz" in str(excinfo.value)
    assert not spawned


def test_run_route_leased_task_is_409(site, monkeypatch):
    """Route chạy: đang có task LEASED giữ worker → 409 nêu task, bench_start
    không được gọi."""
    monkeypatch.setattr(bench_api, "_leased_tasks", lambda ctx: [
        {"task_id": "t-123", "title": "sửa giỏ hàng", "link": "/tasks/t-123"}])
    response = site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "t-123" in response.json()["detail"]
    assert not [c for c in site["ops"].calls if c[0] == "bench_start"]


def test_run_route_running_bench_is_409(site):
    """Route chạy: khóa bench đang bị một lần đo khác giữ → 409 nêu nhãn
    lần đo, bench_start không được gọi."""
    lock = bench.acquire_lock(site["path"], label="dang-do", out=site["path"] / "bench" / "dang-do")
    try:
        response = site["client"].post("/api/bench/sets/kite/run", json={})
        assert response.status_code == 409, response.text
        assert "dang-do" in response.json()["detail"]
        assert not [c for c in site["ops"].calls if c[0] == "bench_start"]
    finally:
        bench.release_lock(lock)


@pytest.mark.parametrize("payload,field_hint", [
    ({"axis": "Trục lạ"}, "axis"),
    ({"axis": "Tốc độ"}, "par_seconds"),
    ({"axis": "Chi phí"}, "cost_budget"),
    ({"axis": "Phân tích"}, "expected_files"),
    ({"axis": "Trí nhớ"}, "lesson_ref"),
])
def test_run_route_task_invalid_axis_fields_blocked_named(site, payload, field_hint):
    """Bài khai trục lạ hoặc thiếu trường bắt buộc của trục: chạy bị chặn
    409 nêu tên bài + trường thiếu (chuẩn v2), không đo thiếu bài lặng lẽ."""
    task = _scenario_payload("bai-hong", bench_set="bo-x")
    task.pop("axis", None)
    task.update(payload)
    _write_disk_task(site["path"], "bai-hong", task)
    from poc.kaggle_worker.web import bench_store as bs
    store = bs.BenchStore(site["path"] / "bench-store.sqlite3")
    try:
        store.add_set("Bộ X", "external", 1, source="", added_at="2026-12-03", set_id="bo-x")
        store.set_set_detail("bo-x", format="json", origin_type="file", origin_url="",
                             origin_filename="bo.json", status="ready", note="",
                             task_ids=["bai-hong"], skipped=[],
                             created_at="2026-12-03 10:00")
    finally:
        store.close()
    response = site["client"].post("/api/bench/sets/bo-x/run", json={})
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert "bai-hong" in detail and field_hint in detail
    assert not [c for c in site["ops"].calls if c[0] == "bench_start"]


# ============================================================ importer attacks
def _assert_refused_clean(site, response, status=400):
    assert response.status_code == status, response.text
    assert _disk_task_ids(site["path"]) == []
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}


@pytest.mark.parametrize("evil", [
    "../evil.txt", "..\\evil.txt", "/abs.txt", "C:\\evil.txt",
    "a/../../evil.txt", "bai-1/../../evil.txt",
])
def test_zip_traversal_variants_refused_clean(site, evil):
    """Traversal mọi dạng dấu phân cách/absolute/drive: 400, không ghi gì
    ra đĩa, không đăng ký bộ."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [(evil, b"pwned")]
    _assert_refused_clean(site, _post_zip(site, entries))
    assert not (site["path"] / "evil.txt").exists()
    assert not (site["path"].parent / "evil.txt").exists()


def test_zip_duplicate_after_normalization_refused(site):
    """Hai mục chuẩn hóa về cùng đường dẫn (a//b và a/b): từ chối cả file —
    không rõ bản nào là bản thật."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-1/files//add.py", b"ban hai\n")]
    _assert_refused_clean(site, _post_zip(site, entries))


def test_zip_dir_and_file_same_path_refused_clean(site):
    """Mục thư mục và mục file cùng đường dẫn: 400 sạch, không nửa vời."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-1/files/", b""), ("bai-1/files", b"file de len thu muc")]
    _assert_refused_clean(site, _post_zip(site, entries))


def test_zip_real_member_count_cap(site):
    """Bomb theo hằng số thật: 5001 mục (> MAX_ZIP_MEMBERS=5000) → 400."""
    entries = [(f"f{i}.txt", b"x") for i in range(bench_api.MAX_ZIP_MEMBERS + 1)]
    response = _post_zip(site, entries)
    _assert_refused_clean(site, response)
    assert str(bench_api.MAX_ZIP_MEMBERS) in response.json()["detail"]


def test_zip_real_member_size_cap(site):
    """Một mục giải nén > 50MB (MAX_ZIP_MEMBER_BYTES thật) → 400, không
    giải nén ra đĩa."""
    big = b"\0" * (bench_api.MAX_ZIP_MEMBER_BYTES + 1)
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [("bai-1/files/big.bin", big)]
    _assert_refused_clean(site, _post_zip(site, entries))


def test_zip_real_total_size_cap(site):
    """Tổng giải nén > 200MB (5 mục × 41MB) → 400 trước khi ghi."""
    chunk = b"\0" * (41 * 1024 * 1024)
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        (f"bai-1/files/big{i}.bin", chunk) for i in range(5)]
    _assert_refused_clean(site, _post_zip(site, entries))


def test_zip_task_yaml_non_utf8_skips_with_reason_not_500(site):
    """task.yaml không phải UTF-8: bài đó skip có lý do; bài tốt trong cùng
    zip vẫn nhập (201 partial), không 500."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-loi/task.yaml", b"\xff\xfe\x00khong-phai-utf8"),
        ("bai-loi/files/x.txt", b"x")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"]
    assert [s["task_id"] for s in body["skipped"]] == ["bai-loi"]
    assert "task.yaml" in body["skipped"][0]["reason"]
    _assert_loaded_matches_detail(site, body["id"])


def test_zip_task_yaml_anchor_bomb_skips_with_reason(site):
    """YAML anchor-bomb (alias phình theo cấp số nhân): bị chặn khi đọc với
    lý do rõ, không phình bộ nhớ/treo; bài tốt vẫn nhập."""
    bomb_lines = ["id: bai-bom", "goal: x", "kind: scenario"]
    bomb_lines.append('a: &a ["x","x","x","x","x","x","x","x"]')
    prev = "a"
    for name in "bcdefg":
        bomb_lines.append(f"{name}: &{name} [*{prev},*{prev},*{prev},*{prev},"
                          f"*{prev},*{prev},*{prev},*{prev}]")
        prev = name
    bomb = ("\n".join(bomb_lines) + "\n").encode("utf-8")
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-bom/task.yaml", bomb), ("bai-bom/files/x.txt", b"x")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"]
    skipped = {s["task_id"]: s["reason"] for s in body["skipped"]}
    assert "bai-bom" in skipped
    assert "phình" in skipped["bai-bom"] or "quá lớn" in skipped["bai-bom"] \
        or "giới hạn" in skipped["bai-bom"]


def test_json_deeply_nested_is_400_not_500(site):
    """JSON lồng sâu vượt giới hạn đệ quy của bộ đọc C (≥20.000 tầng):
    400 có lý do, không 500 vì RecursionError lọt ra."""
    payload = "[" * 30000 + "]" * 30000
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.json", payload, "application/json")})
    _assert_refused_clean(site, response)


def test_task_yaml_on_disk_anchor_bomb_does_not_hang_set_list(site):
    """task.yaml anchor-bomb đã nằm trên đĩa: GET /sets trả 200 nhanh, bài
    đó hiện invalid có lý do — không treo/phình khi liệt kê."""
    bomb_lines = ['a: &a ["x","x","x","x","x","x","x","x"]']
    prev = "a"
    for name in "bcdefg":
        bomb_lines.append(f"{name}: &{name} [*{prev},*{prev},*{prev},*{prev},"
                          f"*{prev},*{prev},*{prev},*{prev}]")
        prev = name
    task_dir = site["path"] / "bench-tasks" / "bai-bom"
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "task.yaml").write_text("\n".join(bomb_lines) + "\n", encoding="utf-8")
    response = site["client"].get("/api/bench/sets/kite")
    assert response.status_code == 200, response.text
    rows = {t["id"]: t for t in response.json()["tasks"]}
    assert rows["bai-bom"]["ok"] is False
    assert rows["bai-bom"]["errors"]


# ============================================================ U4 phần 2: lỗ còn hở
# Lane tiếp nối tấn công các lỗ chưa khóa sau khi kiểm chứng lại phần 1:
# biên Dreyfus .95 tại 20/80 qua trung bình, trục nhỏ toàn trượt, cổng
# label-trùng/nguồn-thiếu/confirm=False, hỏng giữa chừng ở importer
# TB/SWE (lỗi phi-OSError sau khi tạo thư mục đích), đua tạo thư mục
# đích, ghi kho hỏng ở set_set_detail/checkout, đếm sau hỏng trên đĩa,
# nhập lại cùng id, JSON/YAML/zip biến thể còn thiếu.


# ------------------------------------------------------------ điểm phần 2
@pytest.mark.parametrize("scores,expected", [
    ({"Coding": 19.9, "Suy luận": 20.0}, (20.0, 2)),   # 19,95 nửa-lên → 20,0 → L2
    ({"Coding": 79.9, "Suy luận": 80.0}, (80.0, 5)),   # 79,95 → 80,0 → L5
    ({"Coding": 39.9, "Suy luận": 39.9}, (39.9, 2)),   # dưới biên giữ L2
    ({"Coding": 59.9, "Suy luận": 59.9}, (59.9, 3)),   # dưới biên giữ L3
    ({"Coding": 79.9, "Suy luận": 79.9, "Trí nhớ": 79.9,
      "Tốc độ": 80.1}, (80.0, 5)),                      # trung bình 4 trục 79,95 → L5
])
def test_dreyfus_mean_rounding_at_20_and_80_boundaries(scores, expected):
    """Biên Dreyfus 20/80 qua làm tròn trung bình: .95 phải lên bậc cao
    hơn ở cả hai biên còn thiếu của phần 1 (đã có 40/60)."""
    overall = bc.run_overall(scores)
    assert (overall, bc.level_for(overall).number) == expected


def test_only_axis_zero_of_three_is_real_zero_overall():
    """Trục duy nhất 0/3: tổng là 0,0 THẬT (L1, radar có chấm ở tâm),
    không phải None như trục chưa đủ dữ liệu."""
    result = bc.build_run_result(
        axis_counts={"Coding": {"passed": 0, "total": 3}},
        system_config={"worker": "w", "model": "m"})
    assert result["axes"]["Coding"] == 0.0
    assert result["overall"] == 0.0
    assert result["overall_axes"] == 1
    assert result["level"]["level"] == 1
    radar = {r["axis"]: r["score"] for r in bc.radar_data(result["axes"])}
    assert radar["Coding"] == 0.0


def test_failed_small_axis_is_insufficient_not_zero():
    """Trục nhỏ toàn trượt (0/1, 0/2) và 1/2: chưa đủ dữ liệu (None),
    không biến thành điểm 0 vào trung bình."""
    assert bc.axis_score_from_counts(0, 1) is None
    assert bc.axis_score_from_counts(0, 2) is None
    assert bc.axis_score_from_counts(1, 2) is None
    assert bc.axis_status(1) == "insufficient"
    assert bc.axis_status(2) == "insufficient"
    axes = bc.scores_from_counts({"Coding": {"passed": 0, "total": 2},
                                  "Suy luận": {"passed": 0, "total": 1}})[0]
    assert bc.run_overall(axes) is None
    assert bc.level_for(bc.run_overall(axes)) is None


def test_all_eight_axes_scored_overall_is_exact_mean():
    """Đủ 8 trục có dữ liệu: tổng = trung bình đúng 8 trục, radar đủ
    8 chấm theo thứ tự trục."""
    counts = {axis: {"passed": passed, "total": 10}
              for axis, passed in zip(bc.AXES, (1, 2, 3, 4, 5, 6, 7, 8))}
    result = bc.build_run_result(axis_counts=counts, system_config={"worker": "w"})
    assert result["overall"] == 45.0
    assert result["overall_axes"] == 8
    assert result["level"]["level"] == 3
    radar = bc.radar_data(result["axes"])
    assert [r["axis"] for r in radar] == list(bc.AXES)
    assert all(r["score"] is not None for r in radar)


# --------------------------------------------------------- cổng chạy phần 2
def test_bench_start_label_reuse_refused_and_lock_released(tmp_path):
    """Label đã có thư mục kết quả: từ chối nêu label, không spawn, và
    khóa được nhả (label khác chạy ngay sau được)."""
    ops, spawned = _make_ops(tmp_path)
    (tmp_path / "state" / "bench" / "reuse-1").mkdir(parents=True)
    try:
        with pytest.raises(KiteToolError) as excinfo:
            asyncio.run(ops.bench_start(confirm=True, label="reuse-1"))
        assert "reuse-1" in str(excinfo.value) and "đã có" in str(excinfo.value)
        assert not spawned
        assert bench.running_bench(tmp_path / "state") is None
        started = asyncio.run(ops.bench_start(confirm=True, label="reuse-2"))
        assert started["started"] is True and len(spawned) == 1
    finally:
        _release_lock(tmp_path)


def test_bench_start_missing_repo_source_and_polyglot_refused(tmp_path):
    """repo_source/polyglot trỏ tới thư mục không tồn tại: từ chối nêu
    đường dẫn, không lấy khóa, không spawn."""
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="src-1",
                                    repo_source=str(tmp_path / "khong-co-repo")))
    assert "khong-co-repo" in str(excinfo.value)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="src-2",
                                    polyglot=str(tmp_path / "khong-co-polyglot")))
    assert "khong-co-polyglot" in str(excinfo.value)
    assert not spawned
    assert bench.running_bench(tmp_path / "state") is None


def test_confirm_false_still_refused_by_invalid_task_gate(tmp_path):
    """confirm=False không bỏ qua cổng: bài thiếu trục trên đĩa vẫn bị
    từ chối nêu tên bài (không trả confirm_needed), không khóa/spawn."""
    payload = _scenario_payload("bai-hong")
    del payload["axis"]
    _write_disk_task(tmp_path / "state", "bai-hong", payload)
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=False, label="cf-1"))
    assert "bai-hong" in str(excinfo.value)
    assert not spawned
    assert bench.running_bench(tmp_path / "state") is None


def test_run_route_bench_start_race_loser_is_409(site):
    """Đua ở route: bench_start thua khóa (KiteToolError) → 409 đúng lý
    do của lần đo đang chạy, không 500."""
    async def busy(*_args, **_kwargs):
        raise KiteToolError(
            "đang có một lần đo chạy (race-1, từ 2026-12-03 10:00): "
            "chờ nó xong rồi đo tiếp")

    site["ops"].bench_start = busy
    response = site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "race-1" in response.json()["detail"]


# ------------------------------------------------------------- đếm phần 2
def test_counts_after_task_yaml_corrupted_on_disk(site):
    """task.yaml trên đĩa bị hỏng cú pháp sau import: loaded giảm đúng
    1, detail hiện bài hỏng có lỗi, chạy bị chặn 409 nêu tên bài."""
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1"))
                         + _v1_zip_entries("bai-2", _v1_task("bai-2")))
    assert response.status_code == 201, response.text
    set_id = response.json()["id"]
    (site["path"] / "bench-tasks" / "bai-2" / "task.yaml").write_text(
        "id: [chua-dong\naxis: Coding\n", encoding="utf-8")
    detail = _assert_loaded_matches_detail(site, set_id)
    assert _sets(site)[set_id]["task_count_loaded"] == 1
    broken = [t for t in detail["tasks"] if not t["ok"]]
    assert [t["id"] for t in broken] == ["bai-2"] and broken[0]["errors"]
    run = site["client"].post(f"/api/bench/sets/{set_id}/run", json={})
    assert run.status_code == 409, run.text
    assert "bai-2" in run.json()["detail"]
    assert not [c for c in site["ops"].calls if c[0] == "bench_start"]


def test_reimport_same_id_into_second_set_never_overwrites(site):
    """Nhập lại cùng id vào bộ thứ hai: không ghi đè bài cũ (goal giữ
    nguyên), bộ chỉ chứa id trùng bị từ chối 400 nêu lý do, bộ trộn
    id trùng + id mới nhập phần mới và đếm khớp cả hai bộ."""
    first = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert first.status_code == 201, first.text
    set_a = first.json()["id"]

    dup_only = _post_zip(site, _v1_zip_entries(
        "bai-1", _v1_task("bai-1", goal="Mục tiêu khác hẳn.")), filename="bo-2.zip")
    assert dup_only.status_code == 400, dup_only.text
    assert "đã tồn tại" in dup_only.json()["detail"]
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench", set_a}
    on_disk = yaml.safe_load(
        (site["path"] / "bench-tasks" / "bai-1" / "task.yaml")
        .read_text(encoding="utf-8"))
    assert on_disk["goal"] == "Viết hàm cộng hai số."

    mixed = _post_zip(site, _v1_zip_entries(
        "bai-1", _v1_task("bai-1", goal="Mục tiêu khác hẳn."))
        + _v1_zip_entries("bai-3", _v1_task("bai-3")), filename="bo-3.zip")
    assert mixed.status_code == 201, mixed.text
    body = mixed.json()
    assert body["task_ids"] == ["bai-3"] and body["status"] == "partial"
    assert [s["task_id"] for s in body["skipped"]] == ["bai-1"]
    _assert_loaded_matches_detail(site, set_a)
    _assert_loaded_matches_detail(site, body["id"])
    assert _sets(site)[set_a]["task_count_loaded"] == 1
    assert _sets(site)[body["id"]]["task_count_loaded"] == 1
    assert _disk_task_ids(site["path"]) == ["bai-1", "bai-3"]


# ------------------------------------------- hỏng giữa chừng / mồ côi phần 2
def test_tb_importer_unexpected_error_after_dest_created_cleans_up(site, monkeypatch):
    """Importer TB ném lỗi phi-OSError SAU khi đã tạo thư mục đích và
    ghi task.yaml: thư mục nửa vời phải bị dọn (không mồ côi hợp lệ
    chạy lén trong bộ Terminal-Bench), và nhập lại sau đó thành công."""
    from poc.kaggle_worker import bench_importers as bi

    real_copy = bi._copy_file
    calls = {"n": 0}

    def flaky_copy(src, dest):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("ổ đĩa chớp giữa lúc chép")
        return real_copy(src, dest)

    monkeypatch.setattr(bi, "_copy_file", flaky_copy)
    response = _post_zip(site, _tb_entries("tb-hello"))
    assert response.status_code == 400, response.text
    assert _disk_task_ids(site["path"]) == []
    assert _sets(site)["terminal-bench"]["task_count_loaded"] == 0
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}

    monkeypatch.setattr(bi, "_copy_file", real_copy)
    retry = _post_zip(site, _tb_entries("tb-hello"))
    assert retry.status_code == 201, retry.text
    assert retry.json()["task_ids"] == ["tb-hello"]
    _assert_loaded_matches_detail(site, retry.json()["id"])


def test_swe_importer_unexpected_error_mid_import_cleans_and_retries(site, tmp_path, monkeypatch):
    """Importer SWE ném lỗi phi-OSError giữa chừng (instance 2, sau khi
    thư mục đích đã tạo): instance đó skip có lý do, đĩa không còn
    thư mục mồ côi chặn lần nhập lại, đếm 4 chiều khớp."""
    from poc.kaggle_worker import bench_importers as bi
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    inst1 = load_swe_instance(tmp_path, base_commit=sha)
    inst2 = dict(inst1, instance_id="sample__calc-2")
    real_materialize = bi._materialize_test_patch

    def flaky_materialize(*, repo_checkout, base_commit, test_patch, dest_tests_dir):
        if Path(dest_tests_dir).parent.name == "sample__calc-2":
            raise RuntimeError("git worktree chớp giữa chừng")
        return real_materialize(repo_checkout=repo_checkout,
                                base_commit=base_commit, test_patch=test_patch,
                                dest_tests_dir=dest_tests_dir)

    monkeypatch.setattr(bi, "_materialize_test_patch", flaky_materialize)
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps([inst1, inst2]), "application/json")},
        data={"repo_checkout": str(repo)})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["sample__calc-1"] and body["status"] == "partial"
    assert [s["task_id"] for s in body["skipped"]] == ["sample__calc-2"]
    assert "git worktree chớp" in body["skipped"][0]["reason"]
    assert body["task_count_loaded"] == 1
    _assert_loaded_matches_detail(site, body["id"])
    assert _disk_task_ids(site["path"]) == ["sample__calc-1"]
    assert _sets(site)["swe-bench"]["task_count_loaded"] == 1

    monkeypatch.setattr(bi, "_materialize_test_patch", real_materialize)
    retry = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe2.json", json.dumps([inst2]), "application/json")},
        data={"repo_checkout": str(repo)})
    assert retry.status_code == 201, retry.text
    assert retry.json()["task_ids"] == ["sample__calc-2"]
    assert _disk_task_ids(site["path"]) == ["sample__calc-1", "sample__calc-2"]


def test_store_detail_failure_leaves_no_orphan_set(site, monkeypatch):
    """add_set xong nhưng set_set_detail hỏng: create lỗi và KHÔNG để
    lại bộ rỗng mồ côi trong kho; nhập lại cùng file sau đó thành công."""
    from poc.kaggle_worker.web import bench_store as bs

    state = {"fail": True}
    real_detail = bs.BenchStore.set_set_detail

    def flaky_detail(self, *args, **kwargs):
        if state["fail"]:
            raise RuntimeError("ghi detail hỏng")
        return real_detail(self, *args, **kwargs)

    monkeypatch.setattr(bs.BenchStore, "set_set_detail", flaky_detail)
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert response.status_code == 500
    assert _disk_task_ids(site["path"]) == []
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}

    state["fail"] = False
    retry = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert retry.status_code == 201, retry.text
    _assert_loaded_matches_detail(site, retry.json()["id"])


def test_checkout_store_failure_keeps_pending_and_retry_works(site, tmp_path, monkeypatch):
    """Checkout: ghi kho hỏng sau khi đã nhập thư mục bài → đĩa sạch,
    bộ vẫn pending_checkout nguyên instance, checkout lại thành công."""
    from poc.kaggle_worker.web import bench_store as bs
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    created = site["client"].post(
        "/api/bench/sets",
        files={"file": ("swe.json", json.dumps(instance), "application/json")})
    assert created.status_code == 201, created.text
    set_id = created.json()["id"]
    assert created.json()["status"] == "pending_checkout"

    state = {"fail": True}
    real_update = bs.BenchStore.update_set_detail

    def flaky_update(self, *args, **kwargs):
        if state["fail"]:
            raise RuntimeError("cập nhật detail hỏng")
        return real_update(self, *args, **kwargs)

    monkeypatch.setattr(bs.BenchStore, "update_set_detail", flaky_update)
    failed = site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                                 json={"repo_checkout": str(repo)})
    assert failed.status_code == 500
    assert _disk_task_ids(site["path"]) == []
    entry = _sets(site)[set_id]
    assert entry["status"] == "pending_checkout" and entry["pending_count"] == 1

    state["fail"] = False
    done = site["client"].post(f"/api/bench/sets/{set_id}/checkout",
                               json={"repo_checkout": str(repo)})
    assert done.status_code == 200, done.text
    assert done.json()["task_ids"] == ["sample__calc-1"]
    _assert_loaded_matches_detail(site, set_id)


def test_tb_dest_race_does_not_delete_winners_folder(tmp_path, monkeypatch):
    """Đua tạo thư mục đích TB: thư mục xuất hiện giữa kiểm tra và
    mkdir (FileExistsError) — lần nhập thua phải skip mà KHÔNG xóa
    thư mục của lần nhập thắng."""
    from poc.kaggle_worker import bench_importers as bi

    real_check = bi._check_dest

    def racing_check(dest_root, task_id):
        dest = real_check(dest_root, task_id)
        dest.mkdir(parents=True)
        (dest / "sentinel.txt").write_text("của lần nhập thắng", encoding="utf-8")
        return dest

    monkeypatch.setattr(bi, "_check_dest", racing_check)
    result = bi.import_terminal_bench(FIXTURES / "tb-hello", tmp_path / "dest-root",
                                      task_id="tb-hello")
    assert result.skipped and result.dest is None
    sentinel = tmp_path / "dest-root" / "tb-hello" / "sentinel.txt"
    assert sentinel.read_text(encoding="utf-8") == "của lần nhập thắng"


def test_v1_write_dest_race_does_not_delete_winners_folder(tmp_path, monkeypatch):
    """Đua tạo thư mục đích v1 (JSON/MD): mkdir thua FileExistsError
    thì skip 'đã tồn tại', không rmtree thư mục của lần nhập thắng."""
    real_mkdir = Path.mkdir
    state = {"done": False}

    def racing_mkdir(self, parents=False, exist_ok=False):
        if self.name == "bai-dua" and not state["done"]:
            state["done"] = True
            real_mkdir(self, parents=True, exist_ok=True)
            (self / "sentinel.txt").write_text("của lần nhập thắng", encoding="utf-8")
            raise FileExistsError("đã có thư mục")
        return real_mkdir(self, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    task_id, reason = bench_api._write_v1_task_folder(
        tmp_path, _v1_task("bai-dua"), "bo-x")
    assert task_id is None
    assert "đã tồn tại" in (reason or "")
    sentinel = tmp_path / "bai-dua" / "sentinel.txt"
    assert sentinel.read_text(encoding="utf-8") == "của lần nhập thắng"


def test_zip_v1_copytree_race_does_not_delete_winners_folder(site, monkeypatch):
    """Đua copytree v1 trong zip: đích xuất hiện trước copytree
    (FileExistsError) — skip không xóa thư mục của lần nhập thắng."""
    def racing_copytree(_src, dst, *args, **kwargs):
        dest = Path(dst)
        dest.mkdir(parents=True)
        (dest / "sentinel.txt").write_text("của lần nhập thắng", encoding="utf-8")
        raise FileExistsError("đã có thư mục")

    monkeypatch.setattr(bench_api.shutil, "copytree", racing_copytree)
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert response.status_code == 400, response.text
    sentinel = site["path"] / "bench-tasks" / "bai-1" / "sentinel.txt"
    assert sentinel.read_text(encoding="utf-8") == "của lần nhập thắng"
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}


# ------------------------------------------------------ importer phần 2
def test_json_v1_malformed_field_types_skip_with_reasons(site):
    """JSON v1 với trường sai kiểu (axis là list, timeouts là chuỗi,
    scenario không phải mapping, files chứa số): từng bài skip có lý
    do, bài tốt nhập, không 500, đếm khớp."""
    good = _v1_task("bai-1")
    bad_axis = {"id": "bai-loi-1", "goal": "g", "kind": "code",
                "axis": ["Coding"], "timeouts": "x", "environment": "y"}
    bad_scenario = {"id": "bai-loi-2", "goal": "g", "kind": "scenario",
                    "axis": "Suy luận", "scenario": "khong-phai-dict",
                    "timeouts": {"agent": 600, "test": 300}, "environment": {}}
    bad_files = _v1_task("bai-loi-3", files={"a.py": 42})
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.json", json.dumps([good, bad_axis, bad_scenario, bad_files]),
                        "application/json")})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"] and body["status"] == "partial"
    skipped = {s["task_id"]: s["reason"] for s in body["skipped"]}
    assert set(skipped) == {"bai-loi-1", "bai-loi-2", "bai-loi-3"}
    assert all(skipped.values())
    _assert_loaded_matches_detail(site, body["id"])
    assert _disk_task_ids(site["path"]) == ["bai-1"]


def test_jsonl_deep_line_is_400_not_500(site):
    """JSONL có một dòng lồng sâu vượt giới hạn đệ quy: 400 sạch,
    không 500, không đăng ký bộ."""
    payload = '{"instance_id": "x-1"}\n' + "[" * 30000 + "]" * 30000
    response = site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.jsonl", payload, "application/json")})
    _assert_refused_clean(site, response)


def test_zip_yaml_deep_nesting_skips_with_reason(site):
    """task.yaml lồng nhau 2000 tầng: skip có lý do lồng sâu, bài tốt
    trong cùng zip vẫn nhập, không treo/500."""
    lines = ["id: bai-sau", "goal: x", "kind: scenario", "axis: Suy luận", "sau:"]
    lines += ["  " * (i + 1) + "a:" for i in range(2000)]
    lines.append("  " * 2001 + "a: 1")
    deep = ("\n".join(lines) + "\n").encode("utf-8")
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-sau/task.yaml", deep), ("bai-sau/files/x.txt", b"x")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"]
    skipped = {s["task_id"]: s["reason"] for s in body["skipped"]}
    assert "bai-sau" in skipped and "task.yaml" in skipped["bai-sau"]


def test_zip_yaml_flat_over_node_cap_skips_with_reason(site):
    """task.yaml phẳng nhưng vượt trần nút (40000 khóa): skip có lý
    do giới hạn, không phình bộ nhớ, bài tốt vẫn nhập."""
    lines = ["id: bai-phang", "goal: x", "kind: scenario", "axis: Suy luận"]
    lines += [f"k{i}: {i}" for i in range(40000)]
    flat = ("\n".join(lines) + "\n").encode("utf-8")
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-phang/task.yaml", flat), ("bai-phang/files/x.txt", b"x")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"]
    skipped = {s["task_id"]: s["reason"] for s in body["skipped"]}
    assert "bai-phang" in skipped
    assert "giới hạn" in skipped["bai-phang"] or "phình" in skipped["bai-phang"]


def test_zip_empty_and_comment_only_task_yaml_skip_with_reason(site):
    """task.yaml rỗng / chỉ comment: skip có lý do (không phải bài
    TB/v1), bài tốt vẫn nhập."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [
        ("bai-rong/task.yaml", b""), ("bai-rong/files/x.txt", b"x"),
        ("bai-comment/task.yaml", b"# chi comment\n"),
        ("bai-comment/files/x.txt", b"x")]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["task_ids"] == ["bai-1"]
    skipped = {s["task_id"]: s["reason"] for s in body["skipped"]}
    assert set(skipped) == {"bai-rong", "bai-comment"}
    assert all(skipped.values())


def _zip_with_special(entries, special_name: str, external_attr: int, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, blob in entries:
            archive.writestr(name, blob)
        info = zipfile.ZipInfo(special_name)
        info.external_attr = external_attr
        archive.writestr(info, data)
    return buffer.getvalue()


def _post_raw_zip(site, payload: bytes):
    return site["client"].post(
        "/api/bench/sets",
        files={"file": ("bo.zip", payload, "application/zip")})


@pytest.mark.parametrize("special_name", ["bai-1", "bai-1/files/"])
def test_zip_symlink_folder_and_dir_variants_refused(site, special_name):
    """Symlink ở vị trí thư mục bài / mục thư mục: vẫn 400 sạch —
    symlink không được biến thành đường dẫn ghi ra ngoài."""
    payload = _zip_with_special(
        _v1_zip_entries("bai-1", _v1_task("bai-1")),
        special_name, 0o120777 << 16, b"/etc")
    response = _post_raw_zip(site, payload)
    assert response.status_code == 400, response.text
    assert "symlink" in response.json()["detail"]
    assert _disk_task_ids(site["path"]) == []
    assert set(_sets(site)) == {"kite", "terminal-bench", "swe-bench"}


def test_zip_fifo_mode_member_becomes_regular_file(site):
    """Mục zip khai mode FIFO: giải nén thành file thường chứa đúng
    nội dung (không tạo FIFO gây treo, không tạo device node)."""
    payload = _zip_with_special(
        _v1_zip_entries("bai-1", _v1_task("bai-1")),
        "bai-1/files/pipe", 0o010777 << 16, b"noi dung ong")
    response = _post_raw_zip(site, payload)
    assert response.status_code == 201, response.text
    pipe = site["path"] / "bench-tasks" / "bai-1" / "files" / "pipe"
    assert stat.S_ISREG(pipe.stat().st_mode)
    assert pipe.read_bytes() == b"noi dung ong"


@pytest.mark.parametrize("conflict", [
    [("bai-1/files", b"x"), ("bai-1/files/", b"")],
    [("bai-1/files", b"x"), ("bai-1/files/add.py", b"y")],
    [("bai-1/files/add.py", b"y"), ("bai-1/files", b"x")],
])
def test_zip_file_dir_conflicts_both_orders_refused(site, conflict):
    """File và thư mục giành cùng đường dẫn (mọi thứ tự, kể cả file
    làm thư mục cha): 400 sạch, không nửa vời."""
    base = [("bai-1/task.yaml",
             yaml.safe_dump(_v1_task("bai-1"), allow_unicode=True).encode("utf-8")),
            ("bai-1/tests/test_add.py", b"def test_add():\n    assert True\n")]
    _assert_refused_clean(site, _post_zip(site, base + conflict))


def test_zip_backslash_and_dot_prefix_names_import(site):
    """Tên mục dùng backslash (zip tạo trên Windows) và tiền tố ./ :
    chuẩn hóa thành đường dẫn thường và nhập đúng, đếm khớp."""
    yaml1 = yaml.safe_dump(_v1_task("bai-1"), allow_unicode=True).encode("utf-8")
    yaml2 = yaml.safe_dump(_v1_task("bai-2"), allow_unicode=True).encode("utf-8")
    entries = [
        ("bai-1\\task.yaml", yaml1),
        ("bai-1\\files\\add.py", b"def add(a, b):\n    return a + b\n"),
        ("bai-1\\tests\\test_add.py", b"def test_add():\n    assert True\n"),
        ("./bai-2/task.yaml", yaml2),
        ("./bai-2/files/add.py", b"def add(a, b):\n    return a + b\n"),
        ("./bai-2/tests/test_add.py", b"def test_add():\n    assert True\n"),
    ]
    response = _post_zip(site, entries)
    assert response.status_code == 201, response.text
    assert sorted(response.json()["task_ids"]) == ["bai-1", "bai-2"]
    _assert_loaded_matches_detail(site, response.json()["id"])
    assert _disk_task_ids(site["path"]) == ["bai-1", "bai-2"]


@pytest.mark.parametrize("evil", [".", "C:evil.txt", "bai-1\\..\\..\\evil.txt"])
def test_zip_dot_and_drive_relative_entries_refused(site, evil):
    """Mục '.' / drive-relative 'C:evil' / traversal bằng backslash
    lồng trong thư mục bài: 400 sạch."""
    entries = _v1_zip_entries("bai-1", _v1_task("bai-1")) + [(evil, b"pwned")]
    _assert_refused_clean(site, _post_zip(site, entries))
    assert not (site["path"] / "evil.txt").exists()


def test_create_store_race_loser_gets_409_and_winner_set_survives(site, monkeypatch):
    """Đua tạo bộ cùng tên: lần tạo thắng ghi hàng kho chen giữa kiểm
    tra tên và add_set của lần thua — lần thua nhận 409 trùng tên,
    hàng bộ của lần thắng nguyên vẹn, thư mục bài của lần thua được
    dọn (không xóa bộ của người khác khi dọn lỗi)."""
    import sqlite3

    from poc.kaggle_worker.web import bench_store as bs

    real_add = bs.BenchStore.add_set

    def racing_add(self, name, kind, task_count, source="", added_at="", set_id=None):
        real_add(self, name, kind, task_count, source=source,
                 added_at=added_at, set_id=set_id)
        raise sqlite3.IntegrityError("UNIQUE constraint failed: bench_sets.id")

    monkeypatch.setattr(bs.BenchStore, "add_set", racing_add)
    response = _post_zip(site, _v1_zip_entries("bai-1", _v1_task("bai-1")))
    assert response.status_code == 409, response.text
    assert "đã có bộ bench" in response.json()["detail"]
    assert "bo" in _sets(site)
    assert _disk_task_ids(site["path"]) == []
