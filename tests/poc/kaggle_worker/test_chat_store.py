"""Lane DB/state — trang Chat: bảng mới của chat_store.py (lead worker,
snapshot ngữ cảnh 3 tầng, migration/rollback) + các view chỉ-đọc (kế hoạch
.md, báo cáo thư ký). Kiểm chứng bằng SQLite thật + file thật trong thư
mục tạm; không đụng DB demo nào, không sửa store.py / db.py."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, WorkerProfile  # noqa: E402
from poc.kaggle_worker.schedules import ScheduleStore  # noqa: E402
from poc.kaggle_worker.secretary import save_report  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore, StoreError  # noqa: E402
from poc.kaggle_worker.web.chat_store import (  # noqa: E402
    CONTEXT_CAP_TOKENS, ChatStore, list_chat_plans, list_secretary_reports,
    load_secretary_report, measure_context, migrate, rollback,
)

NOW = 1_795_400_000.0


def _owner(**changes):
    data = dict(owner_id="owner-a", owner_authorized=True, policy_approved=True,
                max_concurrent_sessions=2, quota_remaining_seconds=900,
                quota_observed_at=100.0)
    data.update(changes)
    return OwnerPolicy(**data)


def _worker(**changes):
    data = dict(worker_id="worker-a", owner_id="owner-a", provider_id="fake",
                roles=("coder",), model_ids=("model-a", "model-b"), enabled=True,
                provider_ready=True, status_observed_at=100.0, max_concurrency=1)
    data.update(changes)
    return WorkerProfile(**data)


def _task(**changes):
    data = dict(task_id="task-a", role="coder", model_id="model-a",
                repo_head="abc123", branch="agent/task-a",
                payload_json='{"goal":"fix"}', estimated_gpu_seconds=60,
                priority=1, created_at=100.0, chat_session_id="sess-1",
                environment_id="default", main_repo="kite")
    data.update(changes)
    return ScheduledTask(**data)


@pytest.fixture
def db_path(tmp_path):
    """Scheduler SQLite thật, đã có owner + worker + 1 session chat active."""
    path = tmp_path / "scheduler.sqlite3"
    store = SQLiteSchedulerStore(path)
    store.register_owner_policy(_owner())
    store.register_worker(_worker())
    store.create_chat_session("sess-1", None, "default", "Test", kind="chat")
    store.close()
    return path


@pytest.fixture
def chat(tmp_path, db_path):
    store = ChatStore(db_path, clock=lambda: NOW)
    yield store
    store.close()


def _tables(db_path):
    db = sqlite3.connect(db_path)
    try:
        return {row[0] for row in
                db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    finally:
        db.close()


# ------------------------------------------------------------------ migration
def test_migrate_creates_only_new_tables_and_is_idempotent(db_path, chat):
    assert migrate(db_path) == 1
    assert {"chat_session_lead", "chat_context_snapshots",
            "chat_store_meta"} <= _tables(db_path)
    # Dữ liệu cũ không mất khi migrate lại.
    chat.set_lead_worker("sess-1", "worker-a", "model-a")
    assert migrate(db_path) == 1
    assert chat.get_lead_worker("sess-1")["worker_id"] == "worker-a"
    # Các bảng cũ còn nguyên, row session cũ không mất.
    db = sqlite3.connect(db_path)
    try:
        assert db.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 1
    finally:
        db.close()


def test_rollback_drops_only_chat_tables_and_keeps_old_rows(db_path, chat):
    chat.set_lead_worker("sess-1", "worker-a")
    chat.record_context_snapshot("sess-1")
    dropped = rollback(db_path)
    assert dropped == ["chat_session_lead", "chat_context_snapshots", "chat_store_meta"]
    tables = _tables(db_path)
    assert not ({"chat_session_lead", "chat_context_snapshots",
                 "chat_store_meta"} & tables)
    db = sqlite3.connect(db_path)
    try:
        assert db.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM workers").fetchone()[0] == 1
    finally:
        db.close()
    # Migrate lại sau rollback dựng lại bảng trống (lead cũ đã mất theo thiết kế).
    assert migrate(db_path) == 1
    assert ChatStore(db_path).get_lead_worker("sess-1") is None


# ------------------------------------------------------------------ lead worker
def test_set_and_get_lead_worker(chat):
    lead = chat.set_lead_worker("sess-1", "worker-a", "model-b")
    assert lead == {"kite_session_id": "sess-1", "worker_id": "worker-a",
                    "model_id": "model-b", "set_at": NOW, "updated_at": NOW}
    assert chat.get_lead_worker("sess-1") == lead
    assert chat.get_lead_worker("sess-unknown") is None


def test_lead_worker_without_model_and_overwrite_keeps_first_set_at(chat):
    assert chat.set_lead_worker("sess-1", "worker-a")["model_id"] is None
    again = chat.set_lead_worker("sess-1", "worker-a", "model-a")
    assert again["set_at"] == NOW and again["model_id"] == "model-a"


def test_lead_worker_rejects_unknown_session_worker_model(chat, db_path):
    with pytest.raises(StoreError):
        chat.set_lead_worker("no-such-session", "worker-a")
    with pytest.raises(StoreError):
        chat.set_lead_worker("sess-1", "no-such-worker")
    with pytest.raises(StoreError):
        chat.set_lead_worker("sess-1", "worker-a", "model-khong-co")
    store = SQLiteSchedulerStore(db_path)
    store.register_worker(_worker(worker_id="worker-off", enabled=False))
    store.close()
    with pytest.raises(StoreError):
        chat.set_lead_worker("sess-1", "worker-off")


def test_lead_worker_rejects_archived_session(db_path, chat):
    store = SQLiteSchedulerStore(db_path)
    store.set_chat_session_status("sess-1", "archived")
    store.close()
    with pytest.raises(StoreError):
        chat.set_lead_worker("sess-1", "worker-a")


def test_clear_lead_worker_only_touches_lead_row(chat):
    assert chat.clear_lead_worker("sess-1") is False
    chat.set_lead_worker("sess-1", "worker-a")
    assert chat.clear_lead_worker("sess-1") is True
    assert chat.get_lead_worker("sess-1") is None
    assert chat.clear_lead_worker("sess-1") is False


# ------------------------------------------------------------------ ngữ cảnh 3 tầng
def test_measure_context_empty_says_no_real_data():
    result = measure_context()
    assert result["total_tokens"] == 0
    assert result["cap_tokens"] == CONTEXT_CAP_TOKENS
    assert result["has_real_data"] is False
    assert result["over_cap"] is False
    assert result["share"] == {"repo": 0.0, "session": 0.0, "task": 0.0}
    assert "not a model tokenizer" in result["method"]


def test_measure_context_three_tiers_and_cap(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".kite.md").write_text("x" * 400, encoding="utf-8")  # 100 token ước lượng
    session_dir = tmp_path / "chat-sessions" / "sess-1"
    session_dir.mkdir(parents=True)
    (session_dir / "notes.md").write_text("y" * 40, encoding="utf-8")  # 10 token
    (session_dir / "opencode.json").write_text("{}", encoding="utf-8")  # 1 token (2 ký tự)
    result = measure_context(repo_path=repo, session_dir=session_dir,
                             task_payloads=["z" * 8, "w" * 8])  # 2 + 2 token
    assert result["repo_tokens"] == 100 and result["repo_has_file"] is True
    assert result["session_tokens"] == 11 and result["session_files"] == 2
    assert result["task_tokens"] == 4 and result["task_count"] == 2
    assert result["total_tokens"] == 115
    assert result["has_real_data"] is True and result["over_cap"] is False
    assert result["share"]["repo"] == pytest.approx(100 / 115)


def test_measure_context_over_cap_and_missing_kite_md(tmp_path):
    result = measure_context(task_payloads=["q" * (CONTEXT_CAP_TOKENS * 4 + 4)])
    assert result["repo_tokens"] == 0 and result["repo_has_file"] is False
    assert result["over_cap"] is True
    assert result["total_tokens"] == CONTEXT_CAP_TOKENS + 1


def test_record_snapshot_reads_tasks_from_db_and_keeps_history(db_path, chat, tmp_path):
    store = SQLiteSchedulerStore(db_path)
    payload = '{"goal":"' + "p" * 28 + '"}'  # 39 ký tự -> 10 token ước lượng
    store.enqueue(_task(payload_json=payload))  # gắn sess-1
    store.enqueue(_task(task_id="task-b", payload_json=payload))
    store.close()
    first = chat.record_context_snapshot("sess-1", now=NOW)
    assert first["task_tokens"] == 20 and first["task_count"] == 2
    assert first["has_real_data"] is True
    second = chat.record_context_snapshot("sess-1", task_payloads=[], now=NOW + 60)
    assert second["task_tokens"] == 0 and second["task_count"] == 0
    assert second["id"] != first["id"]
    latest = chat.latest_context_snapshot("sess-1")
    assert latest is not None and latest["id"] == second["id"]
    assert [row["id"] for row in chat.list_context_snapshots("sess-1")] == [
        second["id"], first["id"]]
    assert chat.latest_context_snapshot("sess-unknown") is None


def test_record_snapshot_rejects_unknown_session(chat):
    with pytest.raises(StoreError):
        chat.record_context_snapshot("no-such-session")


# ------------------------------------------------------------------ kế hoạch .md
def test_list_chat_plans_joins_schedule_with_real_file(tmp_path, db_path):
    state_dir = tmp_path / "state"
    (state_dir / "plans").mkdir(parents=True)
    (state_dir / "plans" / "a.md").write_text("# Kế hoạch A\n", encoding="utf-8")
    schedules = ScheduleStore(db_path)
    weekly = schedules.create(plan_path="plans/a.md", kind="weekly", run_at="09:00",
                              weekdays=(1, 3), now=NOW)
    missing = schedules.create(plan_path="plans/khong-co.md", kind="daily",
                               run_at="00:30", now=NOW)
    plans = list_chat_plans(schedules, state_dir=state_dir)
    schedules.close()
    by_id = {plan["id"]: plan for plan in plans}
    assert by_id[weekly.id]["kind"] == "weekly"
    assert by_id[weekly.id]["weekdays"] == [1, 3]
    assert by_id[weekly.id]["run_at"] == "09:00"
    assert by_id[weekly.id]["last_run"] is None
    assert by_id[weekly.id]["plan_file"]["exists"] is True
    assert by_id[weekly.id]["plan_file"]["size"] == len("# Kế hoạch A\n".encode("utf-8"))
    assert by_id[missing.id]["plan_file"]["exists"] is False
    assert by_id[missing.id]["plan_file"]["size"] is None


# ------------------------------------------------------------------ báo cáo thư ký
def test_secretary_reports_read_from_real_files(tmp_path):
    state_dir = tmp_path / "state"
    assert list_secretary_reports(state_dir) == []
    assert load_secretary_report(state_dir, "2026-11-28") is None
    save_report(state_dir, date(2026, 11, 28), "# Báo cáo 28/11\n\nViệc xong: 2.\n")
    save_report(state_dir, date(2026, 11, 27), "# Báo cáo 27/11\n")
    reports = list_secretary_reports(state_dir)
    assert [report["date"] for report in reports] == ["2026-11-28", "2026-11-27"]
    assert "Báo cáo 28/11" in load_secretary_report(state_dir, "2026-11-28")
    assert load_secretary_report(state_dir, "2026-11-30") is None
    assert load_secretary_report(state_dir, "khong-phai-ngay") is None


# ------------------------------------------------------------------ hợp đồng với router (lane chat-db, REDO-100)
def test_lead_worker_error_messages_match_router_sync_contract(chat, db_path):
    """Router (``chat_api.py``) rẽ nhánh theo đúng chữ trong StoreError:
    chỉ ``"is not registered"`` mới kích hoạt đồng bộ config -> store rồi
    thử lại đúng 1 lần; các lỗi khác đi thẳng tới ``_lead_error``
    (404/409). Store phải giữ nguyên đúng các chuỗi này."""
    with pytest.raises(StoreError, match="does not exist"):
        chat.set_lead_worker("no-such-session", "worker-a")
    with pytest.raises(StoreError, match="is not registered"):
        chat.set_lead_worker("sess-1", "no-such-worker")
    store = SQLiteSchedulerStore(db_path)
    store.register_worker(_worker(worker_id="worker-off", enabled=False))
    store.close()
    with pytest.raises(StoreError, match="is disabled"):
        chat.set_lead_worker("sess-1", "worker-off")
    store = SQLiteSchedulerStore(db_path)
    store.set_chat_session_status("sess-1", "archived")
    store.close()
    with pytest.raises(StoreError, match="is archived, not active"):
        chat.set_lead_worker("sess-1", "worker-a")


def test_recorded_snapshot_shape_tiers_total_cap_and_share(db_path, chat, tmp_path):
    """Snapshot ghi ra có đủ shape 3 tầng + tổng + trần để router/FE đối
    chiếu: ``total == repo + session + task``, ``share`` cộng lại bằng 1,
    ``method`` ghi rõ không phải tokenizer thật."""
    store = SQLiteSchedulerStore(db_path)
    store.enqueue(_task(payload_json='{"goal":"' + "p" * 28 + '"}'))  # 39 ký tự -> 10 token
    store.close()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".kite.md").write_text("x" * 400, encoding="utf-8")  # 100 token ước lượng
    recorded = chat.record_context_snapshot("sess-1", repo_path=repo, now=NOW)
    for key in ("repo_tokens", "session_tokens", "task_tokens", "total_tokens",
                "cap_tokens", "has_real_data", "method", "share", "over_cap"):
        assert key in recorded, key
    assert recorded["repo_tokens"] == 100 and recorded["task_tokens"] == 10
    assert recorded["total_tokens"] == (recorded["repo_tokens"]
                                        + recorded["session_tokens"]
                                        + recorded["task_tokens"])
    assert recorded["cap_tokens"] == CONTEXT_CAP_TOKENS
    assert recorded["over_cap"] is False
    assert recorded["share"]["repo"] == pytest.approx(100 / recorded["total_tokens"])
    assert sum(recorded["share"].values()) == pytest.approx(1.0)
    assert "not a model tokenizer" in recorded["method"]
    # Đọc lại qua latest_context_snapshot: cùng shape (tầng + tổng + trần).
    latest = chat.latest_context_snapshot("sess-1")
    assert latest is not None
    assert latest["total_tokens"] == recorded["total_tokens"]
    assert latest["cap_tokens"] == CONTEXT_CAP_TOKENS
    assert latest["has_real_data"] is True


def test_list_chat_plans_read_has_no_side_effects(tmp_path, db_path):
    """Đường đọc kế hoạch của store: không tạo file, không đổi mtime, không
    đổi row lịch — đối tác store của test router
    ``test_plan_read_endpoints_have_no_side_effects``."""
    state_dir = tmp_path / "state"
    (state_dir / "plans").mkdir(parents=True)
    plan = state_dir / "plans" / "a.md"
    plan.write_text("# Kế hoạch A\n", encoding="utf-8")
    schedules = ScheduleStore(db_path)
    schedules.create(plan_path="plans/a.md", kind="weekly", run_at="09:00",
                     weekdays=(1, 3), now=NOW)
    schedules.create(plan_path="plans/khong-co.md", kind="daily", run_at="00:30", now=NOW)
    before_mtime = plan.stat().st_mtime_ns
    before = [schedule.to_dict() for schedule in schedules.list()]
    first = list_chat_plans(schedules, state_dir=state_dir)
    second = list_chat_plans(schedules, state_dir=state_dir)
    after = [schedule.to_dict() for schedule in schedules.list()]
    schedules.close()
    assert first == second
    assert after == before
    assert plan.stat().st_mtime_ns == before_mtime
    assert sorted(p.name for p in (state_dir / "plans").iterdir()) == ["a.md"]
    assert not (state_dir / "plans" / "khong-co.md").exists()


def test_context_snapshot_and_lead_store_no_secret_text(db_path, chat):
    """Snapshot chỉ lưu số đếm token + cờ, không lưu nội dung payload; bảng
    lead chỉ lưu id — secret gieo trong payload task không được xuất hiện ở
    bất kỳ đâu trong hai bảng của store (cũng như trong dict trả về)."""
    secret = "SECRET-PLANTED-7f3a9c1e5b"
    store = SQLiteSchedulerStore(db_path)
    store.enqueue(_task(payload_json='{"goal":"dùng key ' + secret + '"}'))
    store.close()
    chat.record_context_snapshot("sess-1", now=NOW)
    chat.set_lead_worker("sess-1", "worker-a", "model-a")
    db = sqlite3.connect(db_path)
    try:
        dump = "\n".join(
            str(row) for table in ("chat_context_snapshots", "chat_session_lead")
            for row in db.execute(f"SELECT * FROM {table}").fetchall())
    finally:
        db.close()
    assert secret not in dump
    assert secret not in str(chat.get_lead_worker("sess-1"))
    assert secret not in str(chat.latest_context_snapshot("sess-1"))
