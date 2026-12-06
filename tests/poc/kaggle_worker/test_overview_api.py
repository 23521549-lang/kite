"""The Overview page's back end (poc/kaggle_worker/web/overview_api.py): the four
stat cards, spend by brand, Kaggle GPU quota, activity, recent tasks/events, the
3D office, and the one-call summary — all read from the real sources (config,
spend ledger, gateway status, gateway.jsonl, scheduler store, knowledge docs,
Connect registry), never invented."""

from __future__ import annotations

import datetime
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from poc.kaggle_worker.backend import task_slug
from poc.kaggle_worker.config import load_config
from poc.kaggle_worker.journal import Journal
from poc.kaggle_worker.protocol import OwnerPolicy, ScheduledTask, WorkerProfile
from poc.kaggle_worker.relay import SpendLedger
from poc.kaggle_worker.store import SQLiteSchedulerStore
from poc.kaggle_worker.web.overview_api import create_router

from tests.poc.kaggle_worker.test_launcher import raw_config


class FakeOps:
    def __init__(self, tasks, db_path=None):
        self._tasks = tasks
        self.db_path = db_path

    async def list_tasks(self, limit=10):
        return self._tasks[:max(1, min(limit, 50))]


class FakeGateway:
    def __init__(self, down=False):
        self.down = down

    async def __call__(self, method, path, body):
        if self.down:
            raise ConnectionError("gateway down")
        return {"workers": [{"worker_id": "kaggle-han", "alive": True, "busy": True, "running": 1, "slots": 2,
                             "loaded_model": "qwen3.6", "version": "abc", "switch": {"on": True, "auto": True},
                             "launch": {"state": "alive"}}],
                "queued_jobs": 2, "running_jobs": 1}


class FakeCtx:
    """WebContext as the router uses it (config/ops/ledger/journal/gateway/clock/quota)."""

    def __init__(self, *, state_dir, config_path, ops, ledger, gateway, clock, quota, chat_dir):
        self.state_dir = Path(state_dir)
        self.config_path = Path(config_path)
        self._ops, self._ledger, self._gateway = ops, ledger, gateway
        self._clock, self.quota, self.chat_dir = clock, quota, chat_dir

    def config(self):
        return load_config(self.config_path)

    def ops(self):
        return self._ops

    def ledger(self):
        return self._ledger

    def journal(self):
        return Journal(self.state_dir / "journal")

    async def gateway(self, method, path, body):
        return await self._gateway(method, path, body)

    def clock(self):
        return self._clock()


def _auth(request):
    return SimpleNamespace(user="han")


def _tasks():
    return [{"task_id": "task-leased", "state": "LEASED", "task_type": "coding", "goal": "sửa giỏ hàng",
             "created": "x"},
            {"task_id": "task-running", "state": "RUNNING", "task_type": "coding", "goal": "việc chạy tay",
             "created": "x"},
            {"task_id": "task-queued", "state": "QUEUED", "task_type": "coding", "goal": "việc đang chờ",
             "created": "x"},
            {"task_id": "task-done", "state": "COMPLETED", "task_type": "coding", "goal": "việc đã xong",
             "created": "x"}]


@pytest.fixture
def site(tmp_path):
    now = time.time()
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})))
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir()
    (journal_dir / "gateway.jsonl").write_text("\n".join(json.dumps(record) for record in [
        {"ts": now - 3600, "at": "x", "tag": "task-leased", "model": "qwen3.6", "worker": "kaggle-han",
         "outcome": "ok", "run_s": 1200.0, "queue_s": 5.0},
        {"ts": now - 100, "at": "x", "tag": "task-running", "model": "qwen3.6", "worker": "kaggle-han",
         "outcome": "ok", "run_s": 600.0, "queue_s": 1.0},
        {"ts": now - 8 * 86400, "at": "x", "tag": "old", "model": "qwen3.6", "worker": "kaggle-han",
         "outcome": "ok", "run_s": 9999.0, "queue_s": 0.0},
        {"ts": now - 50, "at": "x", "tag": "other", "model": "deepseek", "worker": "deepseek-main",
         "outcome": "error", "run_s": 500.0, "queue_s": 2.0, "error": "hết quota"},
    ]) + "\n")
    spend_records = [{"worker": "kaggle-han", "usd": 0.5, "ts": now},
                     {"worker": "kaggle-han", "usd": 7.0, "ts": now - 40 * 86400}]
    (journal_dir / "spend.jsonl").write_text("\n".join(json.dumps(r) for r in spend_records) + "\n")
    trace_dir = tmp_path / "tasks" / task_slug("task-leased")
    trace_dir.mkdir(parents=True)
    (trace_dir / "trace.jsonl").write_text(
        json.dumps({"event": "run_start", "worker": "kaggle-han", "ts": now - 60}) + "\n"
        + json.dumps({"event": "step_start", "step": "setup/agent", "ts": now - 30}) + "\n")
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir()
    (chat_dir / "opencode.json").write_text('{"model": "kite/qwen"}\n', encoding="utf-8")
    doc_dir = tmp_path / "knowledge" / "doc-1"
    doc_dir.mkdir(parents=True)
    (doc_dir / "meta.json").write_text(json.dumps({"doc_id": "doc-1", "status": "ready",
                                                   "converted_at": "2026-11-29T00:00:00"}))
    connect_dir = tmp_path / "connect"
    connect_dir.mkdir()
    (connect_dir / "tools.json").write_text(json.dumps(
        {"mcp": [{"id": "m1", "name": "MCP một"}], "skills": [], "platforms": [{"id": "github"}]}))

    async def quota():
        return {"kaggle-han": {"status": "ok", "detail": "còn 10.00h / 30.00h"}}

    ctx = FakeCtx(state_dir=tmp_path, config_path=config_path, ops=FakeOps(_tasks()),
                  ledger=SpendLedger(spend_records, clock=lambda: now), gateway=FakeGateway(),
                  clock=lambda: now, quota=quota, chat_dir=chat_dir)
    app = FastAPI()
    app.include_router(create_router(ctx, _auth))
    return {"client": TestClient(app), "ctx": ctx, "now": now, "path": tmp_path}


def test_cards_count_running_and_spend_from_the_ledger(site):
    cards = site["client"].get("/api/overview/cards").json()
    assert cards["running_tasks"] == 2          # LEASED + RUNNING; QUEUED waits, COMPLETED is done
    assert cards["queued_tasks"] == 1           # the one QUEUED task, from the same ops list
    assert cards["pending_approval"] == 0
    assert cards["spend_today_usd"] == 0.5 and cards["spend_month_usd"] == 0.5
    assert cards["note"] is None
    assert isinstance(cards["running_tasks"], int) and isinstance(cards["queued_tasks"], int)
    assert isinstance(cards["spend_today_usd"], float) and isinstance(cards["spend_month_usd"], float)


def test_pending_approval_counts_a_completed_task_with_an_unapplied_patch(site):
    db_path = site["path"] / "scheduler.sqlite3"
    store = SQLiteSchedulerStore(db_path)
    store.register_owner_policy(OwnerPolicy(owner_id="owner-a", owner_authorized=True, policy_approved=True,
                                            max_concurrent_sessions=1, quota_remaining_seconds=900,
                                            quota_observed_at=100.0))
    store.register_worker(WorkerProfile(worker_id="worker-a", owner_id="owner-a", provider_id="fake",
                                        roles=("coder",), model_ids=("model-a",), enabled=True,
                                        provider_ready=True, status_observed_at=100.0, max_concurrency=1))
    store.enqueue(ScheduledTask(task_id="task-1", role="coder", model_id="model-a", repo_head="abc",
                                branch="agent/task-1", payload_json=json.dumps({"goal": "sửa parser"}),
                                estimated_gpu_seconds=60, priority=1, created_at=time.time() - 100))
    store.close()
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET state='COMPLETED' WHERE task_id='task-1'")
        db.commit()
    patch_dir = site["path"] / "tasks" / task_slug("task-1")
    patch_dir.mkdir(parents=True)
    (patch_dir / "result.patch").write_text("diff --git a/p.py b/p.py\n", encoding="utf-8")
    site["ctx"]._ops.db_path = db_path
    assert site["client"].get("/api/overview/cards").json()["pending_approval"] == 1


def test_spend_by_brand_groups_the_ledger_month_by_brand(site):
    body = site["client"].get("/api/overview/spend-by-brand").json()
    assert body["brands"] == [{"brand": "Kaggle", "today_usd": 0.5, "month_usd": 0.5,
                               "workers": ["kaggle-han"]}]
    assert body["note"] is None


def test_gpu_quota_counts_only_kaggle_run_seconds_inside_7_days(site):
    quota = site["client"].get("/api/overview/gpu-quota").json()
    assert quota["used_seconds"] == 1800.0     # 1200 + 600; the 8-day-old 9999s and the other worker excluded
    assert quota["total_seconds"] == 108000 and quota["remaining_seconds"] == 106200.0
    assert quota["window_seconds"] == 7 * 86400
    assert quota["kaggle_cli"] == {"kaggle-han": {"status": "ok", "detail": "còn 10.00h / 30.00h"}}
    assert quota["note"] is None


def test_gpu_quota_without_the_kaggle_cli_says_so_instead_of_inventing_it(site):
    site["ctx"].quota = None
    quota = site["client"].get("/api/overview/gpu-quota").json()
    assert quota["used_seconds"] == 1800.0 and quota["kaggle_cli"] is None
    assert "chưa có dữ liệu thật" in quota["note"]


def test_activity_shows_the_step_and_worker_from_the_trace(site):
    activity = site["client"].get("/api/overview/activity").json()["activity"]
    assert [a["task_id"] for a in activity] == ["task-leased", "task-running", "task-queued"]
    leased = activity[0]
    assert leased["worker"] == "kaggle-han" and leased["step"] == "setup/agent"


def test_recent_tasks_and_events_come_from_ops_and_the_gateway_journal(site):
    tasks = site["client"].get("/api/overview/recent-tasks").json()["tasks"]
    assert [t["task_id"] for t in tasks] == ["task-leased", "task-running", "task-queued", "task-done"]
    assert len(site["client"].get("/api/overview/recent-tasks?limit=2").json()["tasks"]) == 2
    events = site["client"].get("/api/overview/recent-events").json()["events"]
    assert len(events) == 4 and events[0]["worker"] == "deepseek-main" and events[0]["outcome"] == "error"
    assert events[0]["error"] == "hết quota" and events[1]["run_s"] == 9999.0 and events[2]["run_s"] == 600.0


def test_office_has_workers_lead_agent_knowledge_tools_and_queue(site):
    office = site["client"].get("/api/overview/office").json()
    worker = office["workers"][0]
    assert worker["id"] == "kaggle-han" and worker["alive"] and worker["busy"] and worker["brand"] == "Kaggle"
    assert worker["current_task"]["task_id"] == "task-leased"
    assert office["lead_agent"]["busy_tasks"] == 3 and office["lead_agent"]["chat_ready"] is True
    assert office["lead_agent"]["current_task"]["task_id"] == "task-leased"
    assert office["knowledge"]["documents"] == 1 and office["knowledge"]["by_status"] == {"ready": 1}
    assert office["tools"] == {"mcp": 1, "skills": 0, "platforms": 1}
    assert office["queue"] == {"queued_jobs": 2, "running_jobs": 1, "gateway_up": True}


def test_summary_agrees_with_the_granular_endpoints(site):
    client = site["client"]
    summary = client.get("/api/overview/summary").json()
    assert summary["gateway_up"] is True
    assert summary["cards"] == client.get("/api/overview/cards").json()
    assert summary["spend_by_brand"] == client.get("/api/overview/spend-by-brand").json()["brands"]
    assert summary["gpu_quota"] == client.get("/api/overview/gpu-quota").json()
    assert summary["activity"] == client.get("/api/overview/activity").json()["activity"]
    assert [t["task_id"] for t in summary["recent_tasks"]] == ["task-leased", "task-running", "task-queued",
                                                               "task-done"]
    assert len(summary["recent_events"]) == 4
    assert summary["office"]["workers"][0]["id"] == "kaggle-han"


def test_a_denied_session_gets_401(site):
    def deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    app = FastAPI()
    app.include_router(create_router(site["ctx"], deny))
    assert TestClient(app).get("/api/overview/summary").status_code == 401


def test_gateway_down_still_serves_cards_and_marks_the_office_down(site):
    site["ctx"]._gateway = FakeGateway(down=True)
    assert site["client"].get("/api/overview/cards").json()["running_tasks"] == 2
    office = site["client"].get("/api/overview/office").json()
    assert office["queue"] == {"queued_jobs": None, "running_jobs": None, "gateway_up": False}
    assert office["workers"][0]["alive"] is False


def test_no_kaggle_provider_means_no_gpu_quota_number(site):
    site["ctx"].config = lambda: SimpleNamespace(providers=[])
    quota = site["client"].get("/api/overview/gpu-quota").json()
    assert quota["used_seconds"] is None and quota["total_seconds"] is None
    assert "chưa có dữ liệu thật" in quota["note"]


def test_spend_sqlite3_wins_over_journal_spend_lines(site):
    """The store's source: with a spend.sqlite3 present the router reads it,
    not the journal's spend lines (the fixture journal still says 0.5 today)."""
    from poc.kaggle_worker.spend_ledger import SpendStore

    store = SpendStore(site["path"] / "spend.sqlite3")
    try:
        store.add("kaggle-han", 3.0, site["now"])
    finally:
        store.close()
    cards = site["client"].get("/api/overview/cards").json()
    assert cards["spend_today_usd"] == 3.0 and cards["spend_month_usd"] == 3.0
    brands = site["client"].get("/api/overview/spend-by-brand").json()["brands"]
    assert brands == [{"brand": "Kaggle", "today_usd": 3.0, "month_usd": 3.0,
                       "workers": ["kaggle-han"]}]


def test_spend_by_brand_groups_a_deleted_worker_under_da_xoa(site):
    """Spend của worker đã xóa khỏi config vẫn hiện, gom vào "Đã xóa" — tổng
    theo hãng vẫn khớp tổng tháng, không lặng lẽ mất tiền (store đã làm vậy;
    ở đây kiểm qua router + summary)."""
    now = site["now"]
    with open(site["path"] / "journal" / "spend.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"worker": "worker-da-xoa", "usd": 0.25, "ts": now}) + "\n")
    brands = site["client"].get("/api/overview/spend-by-brand").json()["brands"]
    assert brands == [
        {"brand": "Kaggle", "today_usd": 0.5, "month_usd": 0.5, "workers": ["kaggle-han"]},
        {"brand": "Đã xóa", "today_usd": 0.25, "month_usd": 0.25, "workers": []},
    ]
    cards = site["client"].get("/api/overview/cards").json()
    assert cards["spend_today_usd"] == 0.75 and cards["spend_month_usd"] == 0.75
    summary = site["client"].get("/api/overview/summary").json()
    assert summary["spend_by_brand"] == brands


def test_pending_approval_is_null_not_zero_when_the_scan_cannot_run(site):
    """Không đọc được journal thì chờ duyệt là null (không biết), kèm ghi chú —
    router không bịa 0. Các số lấy từ ops vẫn trả (running/queued)."""
    def _boom():
        raise RuntimeError("journal không đọc được")

    site["ctx"].journal = _boom
    cards = site["client"].get("/api/overview/cards").json()
    assert cards["pending_approval"] is None
    assert cards["note"] is not None and "chưa có dữ liệu thật" in cards["note"]
    assert cards["running_tasks"] == 2 and cards["queued_tasks"] == 1


def test_spend_is_bucketed_by_the_ledger_clock_not_the_app_clock(site):
    """Đồng hồ sổ chi khác đồng hồ app: chi xếp ngày/tháng theo sổ chi
    (``SpendLedger.clock``), không theo ``ctx.clock()``. Đổi ledger clock về
    hôm qua (UTC) thì "hôm nay" đổi theo, tháng tính theo tháng của mốc sổ chi."""
    now = site["now"]
    ledger_now = now - 86400
    site["ctx"]._ledger = SpendLedger(
        [{"worker": "kaggle-han", "usd": 0.5, "ts": now},
         {"worker": "kaggle-han", "usd": 7.0, "ts": now - 40 * 86400}],
        clock=lambda: ledger_now,
    )

    def _ymd(ts):
        moment = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
        return moment.year, moment.month, moment.day

    today = _ymd(ledger_now)
    expected_today = sum(usd for usd, ts in ((0.5, now), (7.0, now - 40 * 86400))
                         if _ymd(ts) == today)
    expected_month = sum(usd for usd, ts in ((0.5, now), (7.0, now - 40 * 86400))
                         if _ymd(ts)[:2] == today[:2])
    cards = site["client"].get("/api/overview/cards").json()
    assert cards["spend_today_usd"] == round(expected_today, 4)
    assert cards["spend_month_usd"] == round(expected_month, 4)
    by_brand = {row["brand"]: row
                for row in site["client"].get("/api/overview/spend-by-brand").json()["brands"]}
    assert by_brand["Kaggle"]["month_usd"] == round(expected_month, 4)


def test_all_eight_endpoints_require_auth(site):
    """Mọi endpoint read-only đều qua ``auth(request)``: session chưa đăng nhập
    thì 401, không endpoint nào lọt."""
    def deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    app = FastAPI()
    app.include_router(create_router(site["ctx"], deny))
    client = TestClient(app)
    for path in ("/api/overview/cards", "/api/overview/spend-by-brand",
                 "/api/overview/gpu-quota", "/api/overview/activity",
                 "/api/overview/recent-tasks", "/api/overview/recent-events",
                 "/api/overview/office", "/api/overview/summary"):
        assert client.get(path).status_code == 401, path


def test_no_endpoint_leaks_a_secret(site):
    """Probe rò secret: token worker + Kaggle API token trong secrets của
    fixture không được xuất hiện trong bất kỳ response nào của 8 endpoint,
    cả dưới dạng giá trị lẫn tên khóa nhạy cảm."""
    secrets = ["w" * 32, "KGAT_secret"]
    forbidden_keys = {"api_key", "api-key", "secret", "password",
                      "worker_token", "kaggle_api_token"}
    paths = ["/api/overview/cards", "/api/overview/spend-by-brand",
             "/api/overview/gpu-quota", "/api/overview/activity",
             "/api/overview/recent-tasks", "/api/overview/recent-events",
             "/api/overview/office", "/api/overview/summary"]

    def _keys(obj):
        if isinstance(obj, dict):
            for key, value in obj.items():
                yield key
                yield from _keys(value)
        elif isinstance(obj, list):
            for value in obj:
                yield from _keys(value)

    client = site["client"]
    for path in paths:
        body = client.get(path)
        assert body.status_code == 200, path
        for secret in secrets:
            assert secret not in body.text, f"secret rò qua {path}"
        found = {key for key in _keys(body.json()) if str(key).lower() in forbidden_keys}
        assert not found, f"khóa nhạy cảm {found} qua {path}"
