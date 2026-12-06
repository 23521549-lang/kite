"""Cổng chạy bench (V5-8, vòng 3): tấn công API chạy bench ở backend.

Năm ca phải trả lỗi đúng mã + lý do đúng sự thật (không 500, không chạy
lén):

(a) chưa có worker sẵn sàng (Kaggle chưa bật / gateway không đọc được /
    model không được phục vụ / worker ghim không tồn tại);
(b) bench 0 task chạy được;
(c) bench đang chạy dở — gọi chạy hai lần liên tiếp, lần hai phải bị từ
    chối kể cả khi tiến trình con của lần một chưa kịp lấy khóa;
(d) task chưa khai trục chính (chuẩn v2: bài invalid, không chạy được) —
    không được bỏ qua lặng lẽ và lý do không được nói "chưa nạp task nào"
    khi task có trên đĩa nhưng invalid;
(e) bộ ngoài chưa checkout (``pending_checkout``).

Cổng dùng chung là ``KiteOps.bench_start`` (web sets API, legacy
``POST /api/bench/run`` và chat đều đi qua nó); router bench thêm cổng
theo-bộ cho (d) để lý do nêu đúng task của bộ đang chạy.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from poc.kaggle_worker import bench, joblock
from poc.kaggle_worker.config import validate_config
from poc.kaggle_worker.mcp_server import KiteOps, KiteToolError

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import bench_store as bs  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router  # noqa: E402


# ------------------------------------------------------------------ bench_start: fixtures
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


def _alive_status(*models: str, worker_id: str = "kaggle-han") -> dict:
    return {"workers": [{"worker_id": worker_id, "alive": True, "draining": False,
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


def _release_bench_lock(tmp_path: Path) -> None:
    bench.release_lock(tmp_path / "state" / bench.LOCK_NAME)


# ------------------------------------------------------------------ (a) chưa có worker sẵn sàng
def test_bench_start_refuses_without_any_worker(tmp_path):
    """(a) Gateway không có worker nào kết nối: bench không được "bắt đầu"
    rồi chờ 4 giờ trong log — phải từ chối ngay, nêu lý do worker."""
    ops, spawned = _make_ops(tmp_path, status=lambda: {"workers": []})
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a1"))
    assert "worker" in str(excinfo.value)
    assert not spawned


def test_bench_start_refuses_when_no_alive_worker_serves_the_model(tmp_path):
    """(a) Có worker sống nhưng không phục vụ model cần đo (qwen3.6)."""
    ops, spawned = _make_ops(tmp_path, status=lambda: _alive_status("devstral"))
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a2", models="qwen3.6"))
    assert "qwen3.6" in str(excinfo.value)
    assert not spawned


def test_bench_start_refuses_unknown_model(tmp_path):
    """(a) Model không được gateway phục vụ: lỗi ngay tại cổng, không để
    tiến trình con chết trong log sau khi API đã nói "đã bắt đầu"."""
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a3", models="gpt-9"))
    assert "gpt-9" in str(excinfo.value)
    assert not spawned


def test_bench_start_refuses_unknown_worker_pin(tmp_path):
    """(a) Ghim worker không tồn tại trong cấu hình: từ chối, nêu tên worker."""
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a4", worker="kaggle-x"))
    assert "kaggle-x" in str(excinfo.value)
    assert not spawned


def test_bench_start_refuses_when_gateway_status_unreadable(tmp_path):
    """(a) Không đọc được trạng thái gateway: từ chối kèm lý do gateway,
    không chạy lén và không nổ lỗi thô."""
    def boom():
        raise RuntimeError("ConnectionRefused")

    ops, spawned = _make_ops(tmp_path, status=boom)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a5"))
    assert "gateway" in str(excinfo.value)
    assert not spawned


def test_bench_start_refuses_a_draining_worker(tmp_path):
    """(a) Worker đang draining (sắp dừng) không tính là sẵn sàng."""
    status = {"workers": [{"worker_id": "kaggle-han", "alive": True, "draining": True,
                           "models": ["qwen3.6", "devstral"]}]}
    ops, spawned = _make_ops(tmp_path, status=lambda: status)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a7"))
    assert "worker" in str(excinfo.value)
    assert not spawned


def test_bench_start_alias_model_resolves_to_its_base_worker(tmp_path):
    """Guard: đo bằng alias (qwen3.6-fast) qua được cổng khi worker phục vụ
    model gốc của alias (qwen3.6) — cổng xét model gốc như child vẫn chờ."""
    ops, spawned = _make_ops(tmp_path, status=lambda: _alive_status("qwen3.6"))
    try:
        started = asyncio.run(ops.bench_start(confirm=True, label="a8", models="qwen3.6-fast"))
        assert started["started"] is True and len(spawned) == 1
    finally:
        _release_bench_lock(tmp_path)


def test_bench_start_starts_with_a_ready_worker(tmp_path):
    """Guard: worker sẵn sàng phục vụ đủ model thì chạy như cũ."""
    ops, spawned = _make_ops(tmp_path)
    try:
        started = asyncio.run(ops.bench_start(confirm=True, label="a6"))
        assert started["started"] is True
        assert len(spawned) == 1
    finally:
        _release_bench_lock(tmp_path)


# ------------------------------------------------------------------ (c) chạy hai lần
def test_bench_start_second_run_refused_while_first_is_starting(tmp_path):
    """(c) Hai lần gọi chạy liên tiếp: lần hai bị từ chối ngay tại cổng kể
    cả khi tiến trình con của lần một chưa kịp lấy khóa bench (cửa đua
    check-then-spawn). Chỉ một tiến trình được sinh ra."""
    ops, spawned = _make_ops(tmp_path)
    try:
        first = asyncio.run(ops.bench_start(confirm=True, label="c1"))
        assert first["started"] is True
        with pytest.raises(KiteToolError, match="đang có một lần đo chạy"):
            asyncio.run(ops.bench_start(confirm=True, label="c2"))
        assert len(spawned) == 1
    finally:
        _release_bench_lock(tmp_path)


def test_bench_start_spawn_failure_releases_the_lock(tmp_path):
    """(c) Sinh tiến trình con thất bại: lỗi đúng dạng KiteToolError và
    khóa bench được nhả (không kẹt "đang chạy" ma)."""
    def bad_spawn(_cmd, _log):
        raise OSError("exec failed")

    ops, _spawned = _make_ops(tmp_path, spawn=bad_spawn)
    with pytest.raises(KiteToolError):
        asyncio.run(ops.bench_start(confirm=True, label="c3"))
    assert bench.running_bench(tmp_path / "state") is None


def test_acquire_lock_adopts_the_fd_handed_over_by_bench_start(tmp_path, monkeypatch):
    """(c) Tiến trình con nhận khóa qua fd kế thừa: ``acquire_lock`` nhận
    quyền giữ khóa (không tranh flock với chính fd của mình), ghi lại bản
    ghi bằng pid của mình, và bỏ biến môi trường bàn giao."""
    state = tmp_path / "state"
    state.mkdir(parents=True)
    lock_path = state / bench.LOCK_NAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.write(fd, json.dumps({"pid": 999999, "label": "parent", "out": "x",
                             "started": "2026-12-03 10:00"}).encode())
    os.set_inheritable(fd, True)
    monkeypatch.setenv(bench.LOCK_FD_ENV, str(fd))
    adopted = bench.acquire_lock(state, label="child", out=state / "bench" / "child")
    try:
        record = bench.running_bench(state)
        assert record is not None
        assert record["label"] == "child" and record["pid"] == os.getpid()
        assert bench.LOCK_FD_ENV not in os.environ
    finally:
        bench.release_lock(adopted)
    assert bench.running_bench(state) is None


def test_acquire_lock_ignores_a_stale_lock_fd(tmp_path, monkeypatch):
    """Guard: biến bàn giao trỏ tới fd đã đóng (stale) không làm
    ``acquire_lock`` sập — nó lấy khóa theo đường thường."""
    state = tmp_path / "state"
    state.mkdir(parents=True)
    fd = os.open(state / "scratch", os.O_RDWR | os.O_CREAT, 0o644)
    os.close(fd)
    monkeypatch.setenv(bench.LOCK_FD_ENV, str(fd))
    lock = bench.acquire_lock(state, label="fresh", out=state / "bench" / "fresh")
    try:
        assert bench.running_bench(state)["label"] == "fresh"
    finally:
        bench.release_lock(lock)


# ------------------------------------------------------------------ (d) task chưa khai trục / suites rỗng
def _write_task(root: Path, task_id: str, *, axis: str | None) -> None:
    task_dir = root / task_id
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "files" / "note.txt").write_text("dữ kiện của bài\n", encoding="utf-8")
    payload: dict = {"id": task_id, "goal": "Trả lời câu hỏi.", "kind": "scenario",
                     "language": "vi", "difficulty": "easy",
                     "timeouts": {"agent": 600, "test": 300}, "environment": {},
                     "scenario": {"prompt": "Repo này làm gì?", "expect": []}}
    if axis is not None:
        payload["axis"] = axis
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")


def test_bench_start_refuses_a_task_without_a_primary_axis(tmp_path):
    """(d) Bài trên đĩa thiếu trục chính (chuẩn v2 invalid): bench_start
    từ chối và nêu đúng bài + lỗi trục, không bỏ qua lặng lẽ trong log."""
    ops, spawned = _make_ops(tmp_path)
    _write_task(tmp_path / "state" / "bench-tasks", "bad-no-axis", axis=None)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="d1"))
    message = str(excinfo.value)
    assert "bad-no-axis" in message and "axis" in message
    assert not spawned


def test_bench_start_starts_with_a_valid_task(tmp_path):
    """Guard: bài khai trục hợp lệ không bị cổng (d) chặn oan."""
    ops, spawned = _make_ops(tmp_path)
    _write_task(tmp_path / "state" / "bench-tasks", "good-1", axis="Suy luận")
    try:
        started = asyncio.run(ops.bench_start(confirm=True, label="d2"))
        assert started["started"] is True and len(spawned) == 1
    finally:
        _release_bench_lock(tmp_path)


def test_bench_start_refuses_unknown_suites(tmp_path):
    """(b) Suites không có suite chạy được nào (tên lạ): lỗi tại cổng,
    không để tiến trình con chết sau khi đã báo "đã bắt đầu"."""
    ops, spawned = _make_ops(tmp_path)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="b1", suites="xyz"))
    assert "xyz" in str(excinfo.value)
    assert not spawned


# ------------------------------------------------------------------ bench_api: cổng theo bộ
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
        self.calls.append(("bench_start", label, suites, models, worker, bench_root))
        return {"started": confirm, "out": str(self.state_dir / "bench" / label)}


@pytest.fixture
def bench_site(tmp_path):
    ops = FakeOps(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: ops)
    app = FastAPI()
    app.include_router(create_router(ctx, lambda request: SimpleNamespace(id="han"),
                                     lambda *args: None))
    return {"client": TestClient(app), "ctx": ctx, "ops": ops, "path": tmp_path}


def _bench_start_calls(ops: FakeOps) -> list[tuple]:
    return [c for c in ops.calls if c[0] == "bench_start"]


def _write_tagged_task(state: Path, task_id: str, set_id: str, *, axis: str | None) -> None:
    task_dir = state / "bench-tasks" / task_id
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "files" / "note.txt").write_text("dữ kiện của bài\n", encoding="utf-8")
    payload: dict = {"id": task_id, "goal": "Trả lời câu hỏi.", "kind": "scenario",
                     "language": "vi", "difficulty": "easy",
                     "timeouts": {"agent": 600, "test": 300}, "environment": {},
                     "scenario": {"prompt": "Repo này làm gì?", "expect": []},
                     "bench_set": set_id}
    if axis is not None:
        payload["axis"] = axis
    (task_dir / "task.yaml").write_text(
        yaml.safe_dump(payload, allow_unicode=True), encoding="utf-8")


def _add_custom_set(state: Path, set_id: str, task_ids: list[str], *, status: str = "ready") -> None:
    store = bs.BenchStore(state / "bench-store.sqlite3")
    try:
        store.add_set(f"Bộ {set_id}", "external", len(task_ids), source="",
                      added_at="2026-12-03", set_id=set_id)
        store.set_set_detail(set_id, format="json", origin_type="file", origin_url="",
                             origin_filename="bo.json", status=status, note="",
                             task_ids=task_ids, skipped=[], created_at="2026-12-03 10:00")
    finally:
        store.close()


def test_run_refuses_set_with_a_task_missing_its_axis(bench_site):
    """(d) Bộ có 1 bài hợp lệ + 1 bài thiếu trục: chạy bị từ chối 409 nêu
    đúng bài thiếu trục; bench_start không được gọi (không đo thiếu bài
    lặng lẽ)."""
    _write_tagged_task(bench_site["path"], "ok-1", "bo-d", axis="Suy luận")
    _write_tagged_task(bench_site["path"], "bad-1", "bo-d", axis=None)
    _add_custom_set(bench_site["path"], "bo-d", ["ok-1", "bad-1"])
    response = bench_site["client"].post("/api/bench/sets/bo-d/run", json={})
    assert response.status_code == 409, response.text
    assert "bad-1" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_only_invalid_task_reason_names_the_invalid_task(bench_site):
    """(d) Bộ chỉ có bài invalid: lý do phải nói bài invalid/thiếu trục,
    không được nói "chưa nạp task nào" (task có trên đĩa)."""
    _write_tagged_task(bench_site["path"], "bad-only", "bo-d2", axis=None)
    _add_custom_set(bench_site["path"], "bo-d2", ["bad-only"])
    response = bench_site["client"].post("/api/bench/sets/bo-d2/run", json={})
    assert response.status_code == 409, response.text
    assert "bad-only" in response.text
    assert "chưa nạp task nào" not in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_kite_set_refuses_its_own_invalid_v1_task(bench_site):
    """(d) Bộ Kite: bài v1 nội bộ thiếu trục chặn lần chạy Kite (24 kịch bản
    hợp lệ không cứu được bài invalid sẽ bị bỏ qua lặng lẽ)."""
    _write_task(bench_site["path"] / "bench-tasks", "kite-bad", axis=None)
    response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "kite-bad" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_pending_checkout_refuses_and_never_starts(bench_site):
    """(e) Guard: bộ pending_checkout bị từ chối 409 kèm đường hoàn tất
    checkout, bench_start không được gọi."""
    _add_custom_set(bench_site["path"], "bo-e", [], status="pending_checkout")
    response = bench_site["client"].post("/api/bench/sets/bo-e/run", json={})
    assert response.status_code == 409, response.text
    assert "checkout" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_zero_tasks_never_calls_bench_start(bench_site):
    """(b) Guard: bộ 0 task chạy được bị từ chối 409 và bench_start không
    được gọi."""
    response = bench_site["client"].post("/api/bench/sets/terminal-bench/run", json={})
    assert response.status_code == 409, response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_worker_gate_error_from_bench_start_is_409(bench_site):
    """(a) Guard hợp đồng API: lỗi cổng worker từ bench_start hiện thành
    409 kèm lý do worker, không phải 500."""
    class NoWorkerOps(FakeOps):
        async def bench_start(self, *args, **kwargs):
            raise KiteToolError("chưa có worker sẵn sàng cho model qwen3.6: "
                                "bật notebook Kaggle rồi đo lại")

    bench_site["ctx"].ops = lambda: NoWorkerOps(bench_site["path"])
    response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "worker" in response.text


# ------------------------------------------------------------------ legacy POST /api/bench/run
def test_legacy_bench_run_gate_error_is_409_not_400(tmp_path):
    """Legacy ``POST /api/bench/run``: lỗi cổng của bench_start (bench
    đang chạy / chưa có worker) là xung đột trạng thái — 409 kèm lý do,
    không phải 400 chung chung của exception handler."""
    from tests.poc.kaggle_worker import test_web as tw

    raw = tw.raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": tw.NOW}
    store = tw.Store(tw.connect(tw.sqlite_url(tmp_path / "web.sqlite3")),
                     clock=lambda: clock["now"])
    store.migrate()
    sealer = tw.sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", tw.sec.hash_password(tw.PASSWORD), sealer.seal(tw.SECRET))

    class BusyOps(tw.FakeOps):
        async def bench_start(self, *args, **kwargs):
            raise KiteToolError("đang có một lần đo chạy (v9): chờ nó xong rồi đo tiếp")

    ops, gateway = BusyOps(), tw.FakeGateway()
    ctx = tw.WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                        gateway=gateway, clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(tw.create_app(ctx), base_url="https://testserver")
    site = {"client": client, "clock": clock}
    headers = tw.signed_in(site)
    response = client.post("/api/bench/run", headers=headers, json={"label": "v10"})
    assert response.status_code == 409, response.text
    assert "đang có một lần đo chạy" in response.text


# ------------------------------------------------------------------ V5-8b: tấn công đợt 2
# Các ca dưới đây là lỗ hở tìm được khi tấn công lại cổng chạy bench:
# task biến mất khỏi đĩa mà bộ vẫn chạy đo thiếu bài lặng lẽ, task.yaml
# lỗi mã hóa làm API 500, kho scheduler hỏng làm lỗi thô 500, ghi nhãn
# run hỏng sau khi lần đo đã khởi động. Mỗi ca phải về đúng mã + lý do thật.
def test_run_custom_set_refuses_when_a_claimed_task_folder_vanished(bench_site):
    """(d) Bộ tự thêm đã nạp 2 bài, một thư mục bài bị xóa khỏi đĩa: chạy
    phải bị từ chối 409 nêu đúng bài mất, không đo thiếu bài lặng lẽ."""
    import shutil

    _write_tagged_task(bench_site["path"], "ok-1", "bo-mat", axis="Suy luận")
    _write_tagged_task(bench_site["path"], "mat-1", "bo-mat", axis="Suy luận")
    _add_custom_set(bench_site["path"], "bo-mat", ["ok-1", "mat-1"])
    shutil.rmtree(bench_site["path"] / "bench-tasks" / "mat-1")
    response = bench_site["client"].post("/api/bench/sets/bo-mat/run", json={})
    assert response.status_code == 409, response.text
    assert "mat-1" in response.text
    assert not _bench_start_calls(bench_site["ops"])
    detail = bench_site["client"].get("/api/bench/sets/bo-mat").json()
    tasks = {t["id"]: t for t in detail["tasks"]}
    assert tasks["mat-1"]["ok"] is False and tasks["mat-1"]["errors"]


def test_run_custom_set_refuses_when_task_yaml_vanished(bench_site):
    """(d) Thư mục bài còn đó nhưng task.yaml bị xóa: bài không còn khai
    trục được nữa — chạy bị từ chối 409 nêu đúng bài, không bỏ qua."""
    _write_tagged_task(bench_site["path"], "ok-1", "bo-mat2", axis="Suy luận")
    _write_tagged_task(bench_site["path"], "mat-2", "bo-mat2", axis="Suy luận")
    _add_custom_set(bench_site["path"], "bo-mat2", ["ok-1", "mat-2"])
    (bench_site["path"] / "bench-tasks" / "mat-2" / "task.yaml").unlink()
    response = bench_site["client"].post("/api/bench/sets/bo-mat2/run", json={})
    assert response.status_code == 409, response.text
    assert "mat-2" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_refuses_broken_task_folder_without_task_yaml(bench_site):
    """(d) Bài Terminal-Bench đã nạp mất task.yaml (thư mục còn files/):
    chạy bộ Terminal-Bench bị từ chối 409 nêu thư mục hỏng, không chạy
    đo thiếu bài và không báo sai lý do "chưa nạp task nào"."""
    from poc.kaggle_worker import bench_importers as bi

    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    result = bi.import_terminal_bench(src, bench_site["path"] / "bench-tasks")
    assert result.ok
    (bench_site["path"] / "bench-tasks" / "tb-hello" / "task.yaml").unlink()
    response = bench_site["client"].post("/api/bench/sets/terminal-bench/run", json={})
    assert response.status_code == 409, response.text
    assert "tb-hello" in response.text
    assert "chưa nạp task nào" not in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_bench_start_refuses_broken_task_folder(tmp_path):
    """(d) Cổng chung bench_start: thư mục có files/ mà thiếu task.yaml là
    bài hỏng — từ chối kèm tên thư mục, không bỏ qua lặng lẽ."""
    ops, spawned = _make_ops(tmp_path)
    broken = tmp_path / "state" / "bench-tasks" / "hong-1"
    (broken / "files").mkdir(parents=True)
    (broken / "files" / "x.py").write_text("x = 1\n")
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="d9"))
    assert "hong-1" in str(excinfo.value)
    assert not spawned


def test_load_task_file_non_utf8_is_a_structured_error(tmp_path):
    """(d) task.yaml không phải UTF-8: loader trả lỗi cấu trúc (bài
    invalid), không ném UnicodeDecodeError thô lên API."""
    from poc.kaggle_worker.bench_standard import load_task_file

    task_dir = tmp_path / "bad8"
    task_dir.mkdir()
    (task_dir / "task.yaml").write_bytes(b"id: bad8\ngoal: \xff\xfe\n")
    task, errors = load_task_file(task_dir / "task.yaml")
    assert task is None and errors


def test_run_non_utf8_task_yaml_is_409_not_500(bench_site):
    """(d) task.yaml lỗi mã hóa trong bộ Kite: danh sách bộ vẫn 200 và
    chạy bị từ chối 409 nêu bài hỏng — không 500."""
    task_dir = bench_site["path"] / "bench-tasks" / "bad8"
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "tests").mkdir()
    (task_dir / "task.yaml").write_bytes(b"id: bad8\ngoal: \xff\xfe\n")
    assert bench_site["client"].get("/api/bench/sets").status_code == 200
    response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "bad8" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_discover_tasks_unreadable_root_is_a_structured_error(tmp_path, monkeypatch):
    """(d) Gốc bench-tasks không liệt kê được (lỗi quyền đọc): loader trả
    một kết quả invalid có cấu trúc thay vì ném OSError thô (API 500)."""
    from poc.kaggle_worker import bench_loader

    root = tmp_path / "bench-tasks"
    root.mkdir()
    real_iterdir = Path.iterdir

    def denied(self):
        if self == root:
            raise PermissionError("Permission denied (probe)")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", denied)
    results = bench_loader.discover_tasks(root)
    assert len(results) == 1
    assert results[0].task is None and results[0].errors


def test_bench_start_corrupt_scheduler_store_is_a_tool_error(tmp_path):
    """(c) Kho scheduler hỏng: cổng kiểm task đang chạy không đọc được —
    bench_start từ chối bằng KiteToolError kèm lý do kho, không ném
    DatabaseError thô (API 500) và không chạy lén."""
    ops, spawned = _make_ops(tmp_path)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "scheduler.sqlite3").write_bytes(b"not a sqlite db" * 8)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="c9"))
    assert "task" in str(excinfo.value)
    assert not spawned


def test_run_corrupt_scheduler_store_is_409(bench_site):
    """(c) Router: kho scheduler hỏng khi kiểm task LEASED — 409 kèm lý
    do, bench_start không được gọi, không 500."""
    corrupt = bench_site["path"] / "scheduler.sqlite3"
    corrupt.write_bytes(b"not a sqlite db" * 8)
    bench_site["ops"].db_path = corrupt
    response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 409, response.text
    assert "task" in response.text
    assert not _bench_start_calls(bench_site["ops"])


def test_run_label_record_failure_still_reports_started(bench_site, monkeypatch):
    """(c) Lần đo đã khởi động thật mà ghi nhãn vào kho bench hỏng: API
    phải nói đúng sự thật (đã bắt đầu, nhãn chưa ghi được), không trả
    500 như thể chưa chạy gì."""
    def boom(self, *args, **kwargs):
        raise RuntimeError("disk full (probe)")

    monkeypatch.setattr(bs.BenchStore, "record_run_label", boom)
    response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["started"] is True
    assert body["label_recorded"] is False
    assert _bench_start_calls(bench_site["ops"])


def test_logged_journal_failure_does_not_mask_bench_start(tmp_path):
    """(c) Ghi journal hỏng không được đổi kết quả của bench_start: lần
    đo đã sinh tiến trình thì logged vẫn trả "đã bắt đầu"; lỗi cổng vẫn
    hiện đúng KiteToolError, không bị lỗi journal che thành 500."""
    ops, spawned = _make_ops(tmp_path)

    def boom(_name, _record):
        raise OSError("journal disk full (probe)")

    ops.journal.write = boom
    try:
        started = asyncio.run(ops.logged(
            "bench_start", ops.bench_start, True, "j1", "code", "",
            "", "", 0, "", network_hosts=None, network_ack=False))
        assert started["started"] is True and len(spawned) == 1
        with pytest.raises(KiteToolError, match="đang có một lần đo chạy"):
            asyncio.run(ops.logged(
                "bench_start", ops.bench_start, True, "j2", "code", "",
                "", "", 0, "", network_hosts=None, network_ack=False))
    finally:
        _release_bench_lock(tmp_path)


def test_bench_start_draining_worker_reason_says_draining(tmp_path):
    """(a) Worker đang sống nhưng draining (ngừng nhận việc): lý do từ
    chối phải nói worker đang draining, không nói sai "chưa kết nối"."""
    ops, spawned = _make_ops(tmp_path, status=lambda: {"workers": [
        {"worker_id": "kaggle-han", "alive": True, "draining": True,
         "models": ["qwen3.6", "devstral"]}]})
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="a9"))
    assert "draining" in str(excinfo.value)
    assert not spawned


def test_run_running_lock_without_record_names_no_none(bench_site):
    """(c) Khóa bench đang bị giữ nhưng bản ghi khóa không đọc được:
    lý do 409 vẫn nói đang có lần đo chạy, không in "None" vô nghĩa."""
    state = bench_site["path"]
    lock_path = state / bench.LOCK_NAME
    handle = joblock.hold(lock_path, {"label": "x"})
    assert handle is not None
    try:
        handle.seek(0)
        handle.truncate()
        handle.write("not json")
        handle.flush()
        response = bench_site["client"].post("/api/bench/sets/kite/run", json={})
        assert response.status_code == 409, response.text
        assert "None" not in response.text
        assert not _bench_start_calls(bench_site["ops"])
    finally:
        handle.close()


def test_run_swe_zero_reason_mentions_checkout(bench_site):
    """(e) Bộ SWE-bench tích hợp chưa nạp bài nào (chưa checkout/nhập
    instance): lý do 409 nêu đường nạp bài kèm repo_checkout."""
    response = bench_site["client"].post("/api/bench/sets/swe-bench/run", json={})
    assert response.status_code == 409, response.text
    assert "repo_checkout" in response.text
    assert not _bench_start_calls(bench_site["ops"])


# ------------------------------------------------------------------ V5-8b: cửa đua Q10 + gốc bench không đọc được
def _scheduler_site(tmp_path: Path):
    """Store + scheduler với 1 worker/1 task QUEUED (mẫu test_scheduler)."""
    from poc.kaggle_worker import protocol
    from poc.kaggle_worker.scheduler import WorkerScheduler
    from poc.kaggle_worker.store import SQLiteSchedulerStore

    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    store = SQLiteSchedulerStore(state / "scheduler.sqlite3")
    store.register_owner_policy(protocol.OwnerPolicy(
        owner_id="owner-a", owner_authorized=True, policy_approved=True,
        max_concurrent_sessions=1, quota_remaining_seconds=1800,
        quota_observed_at=100.0))
    store.register_worker(protocol.WorkerProfile(
        worker_id="wk-a", owner_id="owner-a", provider_id="fake",
        roles=("coder",), model_ids=("model-a",), enabled=True,
        provider_ready=True, status_observed_at=100.0, max_concurrency=1))
    store.enqueue(protocol.ScheduledTask(
        task_id="task-a", role="coder", model_id="model-a", repo_head="abc123",
        branch="agent/task-a", payload_json='{"goal":"fix bug"}',
        estimated_gpu_seconds=90, priority=10, created_at=100.0))
    return store, WorkerScheduler(store, max_observation_age_seconds=300), state


def test_dispatch_pauses_while_bench_lock_held(tmp_path):
    """(c) Task QUEUED không được giao cho worker trong lúc bench đang
    giữ GPU: dispatch trả None và task ở lại QUEUED; bench xong (nhả
    khóa) thì dispatch chạy như cũ."""
    store, scheduler, state = _scheduler_site(tmp_path)
    lock = bench.acquire_lock(state, label="dang-do", out=state / "bench" / "dang-do")
    try:
        assert scheduler.dispatch_next("wk-a", now=110.0, lease_seconds=30) is None
        assert store.get_task_state("task-a") == "QUEUED"
    finally:
        bench.release_lock(lock)
    try:
        lease = scheduler.dispatch_next("wk-a", now=110.0, lease_seconds=30)
        assert lease is not None and lease.task_id == "task-a"
        assert store.get_task_state("task-a") == "LEASED"
    finally:
        store.close()


def test_reserve_pauses_while_bench_lock_held(tmp_path):
    """(c) Đường reserve_route của workflow cũng không được tạo lease
    trong lúc bench đang chạy: reserve trả None (task chờ), bench xong
    thì reserve được như cũ."""
    store, _scheduler, state = _scheduler_site(tmp_path)
    lock = bench.acquire_lock(state, label="dang-do", out=state / "bench" / "dang-do")
    try:
        assert store.reserve_for_task("task-a", "k1", 110.0, 30, 300) is None
        assert store.get_task_state("task-a") == "QUEUED"
    finally:
        bench.release_lock(lock)
    try:
        reservation = store.reserve_for_task("task-a", "k1", 110.0, 30, 300)
        assert reservation is not None
        assert store.get_task_state("task-a") == "LEASED"
    finally:
        store.close()


def test_bench_start_rechecks_leased_after_taking_the_lock(tmp_path):
    """(c) Cửa đua: task được giao cho worker SAU lần kiểm LEASED đầu
    tiên nhưng TRƯỚC khi bench lấy khóa — bench_start phải kiểm lại sau
    khi lấy khóa, từ chối kèm tên task, nhả khóa, không sinh tiến trình."""
    import sqlite3

    from poc.kaggle_worker import protocol
    from poc.kaggle_worker.store import SQLiteSchedulerStore

    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    db_path = state / "scheduler.sqlite3"
    with SQLiteSchedulerStore(db_path) as store:
        store.enqueue(protocol.ScheduledTask(
            task_id="race-1", role="coder", model_id="qwen3.6", repo_head="abc123",
            branch="agent/race-1", payload_json='{"goal":"Sửa lỗi đua"}',
            estimated_gpu_seconds=90, priority=10, created_at=100.0))

    def status_that_leases():
        # Worker gate chạy sau lần kiểm LEASED đầu: giao task ngay lúc này
        # để mô phỏng lease rơi vào cửa đua trước khi bench lấy khóa.
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE tasks SET state='LEASED' WHERE task_id='race-1'")
        return _alive_status("qwen3.6", "devstral")

    ops, spawned = _make_ops(tmp_path, status=status_that_leases)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="race"))
    assert "race-1" in str(excinfo.value)
    assert not spawned
    assert bench.running_bench(state) is None


def test_bench_start_unreadable_bench_root_is_a_tool_error(tmp_path, monkeypatch):
    """(d) Gốc bench-tasks không đọc/liệt kê được: bench_start từ chối
    bằng KiteToolError kèm lý do gốc bench, không ném OSError thô."""
    ops, spawned = _make_ops(tmp_path)
    root = tmp_path / "state" / "bench-tasks"
    root.mkdir(parents=True)
    real_iterdir = Path.iterdir
    real_glob = Path.glob

    def denied_iterdir(self):
        if self == root:
            raise PermissionError("Permission denied (probe)")
        return real_iterdir(self)

    def denied_glob(self, pattern, **kwargs):
        if self == root:
            raise PermissionError("Permission denied (probe)")
        return real_glob(self, pattern, **kwargs)

    monkeypatch.setattr(Path, "iterdir", denied_iterdir)
    monkeypatch.setattr(Path, "glob", denied_glob)
    with pytest.raises(KiteToolError) as excinfo:
        asyncio.run(ops.bench_start(confirm=True, label="u1"))
    assert "bench" in str(excinfo.value)
    assert not spawned


def test_run_unreadable_bench_root_reason_names_the_root(bench_site, monkeypatch):
    """(b) Router: gốc bench-tasks không liệt kê được — lý do 409 nói
    đúng gốc bench không đọc được, không nói sai "chưa nạp task nào"."""
    root = bench_site["path"] / "bench-tasks"
    root.mkdir(parents=True)
    real_iterdir = Path.iterdir

    def denied_iterdir(self):
        if self == root:
            raise PermissionError("Permission denied (probe)")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", denied_iterdir)
    response = bench_site["client"].post("/api/bench/sets/terminal-bench/run", json={})
    assert response.status_code == 409, response.text
    assert "không liệt kê được" in response.text
    assert not _bench_start_calls(bench_site["ops"])
