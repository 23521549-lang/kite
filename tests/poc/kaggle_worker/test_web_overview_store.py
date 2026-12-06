"""Trang Tổng quan — state/DB (overview_store.py): tính từ dữ liệu thật trong thư mục tạm.

Không đụng state demo hay state thật: spend.sqlite3 ghi bằng SpendStore,
gateway.jsonl ghi bằng Journal, task ghi bằng SQLiteSchedulerStore, tất cả
trong tmp_path. Số kỳ vọng tính tay từ chính dữ liệu ghi vào.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from poc.kaggle_worker.journal import Journal
from poc.kaggle_worker.protocol import ScheduledTask
from poc.kaggle_worker.spend_ledger import SpendStore
from poc.kaggle_worker.store import SQLiteSchedulerStore
from poc.kaggle_worker.web import overview_store as ov

NOW = 1_795_400_000.0  # 2026-11-23 (Monday) 03:33:20 UTC — giờ cố định
DAY = 86400
LAST_MONTH = NOW - 40 * DAY  # 2026-10-14


def _gateway_line(**fields: object) -> dict:
    line = {
        "ts": NOW,
        "at": "2026-11-23T03:33:20",
        "worker": "kaggle-han",
        "model": "qwen3.6",
        "tag": "task-1",
        "outcome": "ok",
        "run_s": 100.0,
        "queue_s": 2.0,
    }
    line.update(fields)
    return line


def _write_journal(journal_dir: Path, lines: list[dict]) -> Journal:
    journal_dir.mkdir(parents=True, exist_ok=True)
    path = journal_dir / "gateway.jsonl"
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
        encoding="utf-8",
    )
    return Journal(journal_dir)


def _spend_db(tmp_path: Path, rows: list[tuple[str, float, float]]) -> Path:
    """spend.sqlite3 thật: ghi bằng SpendStore (đường ghi của production)."""
    path = tmp_path / "spend.sqlite3"
    store = SpendStore(path)
    try:
        for worker, usd, ts in rows:
            store.add(worker, usd, ts)
    finally:
        store.close()
    return path


def _config(tmp_path: Path):
    """Config thật (load_config) với 1 Kaggle + 2 relay — hãng suy ra từ base_url."""
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from poc.kaggle_worker.config import load_config

    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "api_key_openrouter").write_text("sk-or-secret\n")
    (secrets / "api_key_deepseek").write_text("sk-ds-secret\n")
    raw["providers"].append(
        {
            "id": "openrouter",
            "adapter": "relay",
            "enabled": True,
            "model": "gpt",
            "models": [],
            "capabilities": ["coding"],
            "quota": {"gpu_seconds": 0, "concurrency": 3},
            "secrets": {"api_key": f"file:{secrets / 'api_key_openrouter'}"},
            "relay": {
                "kind": "openai",
                "base_url": "https://openrouter.ai/api/v1",
                "price": {"input": 0.25, "output": 2},
            },
        }
    )
    raw["providers"].append(
        {
            "id": "deepseek-main",
            "adapter": "relay",
            "enabled": True,
            "model": "deepseek-chat",
            "models": [],
            "capabilities": ["coding"],
            "quota": {"gpu_seconds": 0, "concurrency": 2},
            "secrets": {"api_key": f"file:{secrets / 'api_key_deepseek'}"},
            "relay": {
                "kind": "openai",
                "base_url": "https://api.deepseek.com/v1",
                "price": {"input": 0.0, "output": 0.0},
            },
        }
    )
    config_path = tmp_path / "config.yaml"
    import yaml

    config_path.write_text(
        yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    return load_config(config_path)


def _store_with_tasks(
    tmp_path: Path, states: list[tuple[str, str]]
) -> SQLiteSchedulerStore:
    """Scheduler store thật; state đặt trực tiếp bằng SQL (store chỉ ghi QUEUED
    rồi chuyển qua claim/complete — test này cần đủ state để đếm)."""
    store = SQLiteSchedulerStore(tmp_path / "scheduler.sqlite3")
    for task_id, _state in states:
        store.enqueue(
            ScheduledTask(
                task_id=task_id,
                role="coding",
                model_id=None,
                repo_head="abc",
                branch="main",
                payload_json="{}",
                estimated_gpu_seconds=60,
                priority=0,
                created_at=NOW,
            )
        )
    db = sqlite3.connect(tmp_path / "scheduler.sqlite3")
    try:
        for task_id, state in states:
            db.execute("UPDATE tasks SET state=? WHERE task_id=?", (state, task_id))
        db.commit()
    finally:
        db.close()
    return store


# ------------------------------------------------------------------ spend
def test_spend_totals_use_utc_day_and_month_from_spend_sqlite3(tmp_path):
    path = _spend_db(
        tmp_path,
        [
            ("openrouter", 1.5, NOW),  # hôm nay, tháng này
            ("deepseek-main", 2.25, NOW - 3600),  # hôm nay, tháng này
            ("openrouter", 0.5, NOW - DAY),  # hôm qua, tháng này
            ("openrouter", 9.0, LAST_MONTH),  # tháng trước: không tính
        ],
    )
    totals = ov.spend_totals(ov.read_spend_rows(path), NOW)
    assert totals == {"today_usd": 3.75, "month_usd": 4.25}


def test_read_spend_rows_missing_file_or_table_is_empty_not_an_error(tmp_path):
    assert ov.read_spend_rows(tmp_path / "nope.sqlite3") == []
    empty = tmp_path / "empty.sqlite3"
    sqlite3.connect(empty).execute("CREATE TABLE other (x TEXT)").connection.commit()
    assert ov.read_spend_rows(empty) == []


def test_read_spend_rows_skips_malformed_rows(tmp_path):
    path = tmp_path / "spend.sqlite3"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE spend (worker TEXT NOT NULL, usd REAL NOT NULL, ts REAL NOT NULL)"
    )
    db.executemany(
        "INSERT INTO spend VALUES (?, ?, ?)",
        [
            ("openrouter", 1.0, NOW),
            ("openrouter", "x", NOW),
            ("openrouter", 5.0, "not-a-time"),
        ],
    )
    db.commit()
    db.close()
    assert ov.read_spend_rows(path) == [{"worker": "openrouter", "usd": 1.0, "ts": NOW}]


def test_spend_by_brand_sums_the_real_month_per_brand(tmp_path):
    config = _config(tmp_path)
    path = _spend_db(
        tmp_path,
        [
            ("openrouter", 1.5, NOW),
            ("openrouter", 0.5, NOW - DAY),  # cùng tháng, hôm khác
            ("deepseek-main", 2.25, NOW),
            ("deepseek-main", 9.0, LAST_MONTH),  # tháng trước: không tính
            ("kaggle-han", 0.0, NOW),  # Kaggle miễn phí: không liệt kê
            ("worker-da-xoa", 0.75, NOW),  # worker không còn trong config
        ],
    )
    brands = ov.spend_by_brand(
        ov.read_spend_rows(path), ov.brands_from_config(config), NOW
    )
    assert brands == [
        {"brand": "DeepSeek", "today_usd": 2.25, "month_usd": 2.25},
        {"brand": "OpenRouter", "today_usd": 1.5, "month_usd": 2.0},
        {"brand": "Đã xóa", "today_usd": 0.75, "month_usd": 0.75},
    ]


def test_brands_come_from_config_not_from_worker_names(tmp_path):
    config = _config(tmp_path)
    brands = ov.brands_from_config(config)
    assert brands == {
        "kaggle-han": "Kaggle",
        "openrouter": "OpenRouter",
        "deepseek-main": "DeepSeek",
    }


# ------------------------------------------------------------------ tasks
def test_task_counts_running_queued_and_completed(tmp_path):
    store = _store_with_tasks(
        tmp_path,
        [
            ("t-leased", "LEASED"),
            ("t-running", "RUNNING"),
            ("t-queued", "QUEUED"),
            ("t-done", "COMPLETED"),
            ("t-failed", "FAILED"),
        ],
    )
    counts = ov.task_counts(store)
    assert counts["counts"] == {
        "LEASED": 1,
        "RUNNING": 1,
        "QUEUED": 1,
        "COMPLETED": 1,
        "FAILED": 1,
    }
    assert counts["running"] == 2 and counts["queued"] == 1
    assert counts["awaiting_approval"] is None  # không có journal/state_dir: không biết


def test_task_counts_awaiting_approval_is_completed_tasks_with_a_patch(tmp_path):
    from poc.kaggle_worker.backend import task_slug

    store = _store_with_tasks(
        tmp_path, [("t-patch", "COMPLETED"), ("t-nopatch", "COMPLETED")]
    )
    patch_dir = tmp_path / "tasks" / task_slug("t-patch")
    patch_dir.mkdir(parents=True)
    (patch_dir / "result.patch").write_text("diff --git a/x b/x\n", encoding="utf-8")
    journal = Journal(tmp_path / "journal")
    counts = ov.task_counts(store, journal=journal, state_dir=tmp_path, now=NOW)
    assert counts["awaiting_approval"] == 1


def test_task_counts_awaiting_approval_is_none_without_state_dir(tmp_path):
    """Có journal mà thiếu state_dir thì không quét được patch: không biết,
    không phải 0 — cùng luật với khi thiếu cả hai."""
    store = _store_with_tasks(tmp_path, [("t-patch", "COMPLETED")])
    journal = Journal(tmp_path / "journal")
    counts = ov.task_counts(store, journal=journal, state_dir=None, now=NOW)
    assert counts["awaiting_approval"] is None


# ------------------------------------------------------------------ Kaggle GPU quota
def test_kaggle_gpu_uses_only_the_last_7_days_of_gateway_jsonl(tmp_path):
    journal = _write_journal(
        tmp_path / "journal",
        [
            _gateway_line(run_s=100.0, ts=NOW),  # trong cửa sổ
            _gateway_line(run_s=50.0, ts=NOW - 6 * DAY),  # trong cửa sổ
            _gateway_line(run_s=9999.0, ts=NOW - 8 * DAY),  # ngoài cửa sổ: loại
            _gateway_line(run_s=10.0, worker="openrouter"),  # không phải Kaggle: loại
            {
                k: v for k, v in _gateway_line(run_s=5.0).items() if k != "ts"
            },  # không ts: vẫn tính
        ],
    )
    config = _config(tmp_path)
    quota = ov.kaggle_gpu(journal, config, NOW)
    assert quota["workers"] == [
        {
            "worker_id": "kaggle-han",
            "quota_gpu_seconds": 108000,
            "used_gpu_seconds": 155.0,
            "remaining_gpu_seconds": 107845.0,
            "pct_used": 0.1,
        }
    ]
    assert quota["total_used_gpu_seconds"] == 155.0
    assert quota["total_quota_gpu_seconds"] == 108000
    assert quota["window_seconds"] == 7 * DAY


def test_kaggle_gpu_empty_without_kaggle_workers(tmp_path):
    journal = _write_journal(tmp_path / "journal", [_gateway_line()])
    config = SimpleNamespace(providers=[])
    assert ov.kaggle_gpu(journal, config, NOW)["workers"] == []


def test_kaggle_gpu_ignores_non_numeric_run_s(tmp_path):
    """Dòng gateway có ``run_s`` không phải số (chuỗi/bool/None/list) thì bỏ
    qua, không vỡ cả trang — khác ``monitor._kaggle_used_seconds`` (cộng
    thẳng ``run_s or 0`` nên một dòng ``run_s`` chuỗi sẽ ``TypeError``)."""
    journal = _write_journal(
        tmp_path / "journal",
        [
            _gateway_line(run_s=100.0, ts=NOW),
            _gateway_line(run_s="50", ts=NOW),
            _gateway_line(run_s=True, ts=NOW),
            _gateway_line(run_s=None, ts=NOW),
            _gateway_line(run_s=[10], ts=NOW),
            _gateway_line(run_s=9999.0, ts=NOW, worker="openrouter"),
        ],
    )
    config = _config(tmp_path)
    quota = ov.kaggle_gpu(journal, config, NOW)
    assert quota["workers"][0]["used_gpu_seconds"] == 100.0
    assert quota["total_used_gpu_seconds"] == 100.0


# ------------------------------------------------------------------ events
def test_recent_events_newest_first_at_most_14(tmp_path):
    lines = [
        _gateway_line(ts=NOW - i * 60, tag=f"task-{i}", run_s=float(i))
        for i in range(16)
    ]
    journal = _write_journal(tmp_path / "journal", list(reversed(lines)))
    events = ov.recent_events(journal)
    assert len(events) == 14
    assert events[0]["tag"] == "task-0" and events[-1]["tag"] == "task-13"
    assert events[0]["worker"] == "kaggle-han" and events[0]["outcome"] == "ok"
    assert set(events[0]) == {
        "ts",
        "at",
        "worker",
        "model",
        "tag",
        "outcome",
        "run_s",
        "queue_s",
        "error",
    }


def test_recent_events_empty_without_journal():
    assert ov.recent_events(None) == []


def test_recent_events_skips_broken_jsonl_lines(tmp_path):
    """Dòng hỏng giữa file JSONL bị ``journal.read_jsonl`` bỏ qua, các dòng
    tốt vẫn đủ và đúng thứ tự mới-nhất-trước."""
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "gateway.jsonl").write_text(
        "".join(
            [
                json.dumps(_gateway_line(ts=NOW - 120, tag="task-0")) + "\n",
                "{not json\n",
                json.dumps(_gateway_line(ts=NOW - 60, tag="task-1")) + "\n",
                "[1, 2]\n",
                json.dumps(_gateway_line(ts=NOW, tag="task-2")) + "\n",
            ]
        ),
        encoding="utf-8",
    )
    events = ov.recent_events(Journal(journal_dir))
    assert [e["tag"] for e in events] == ["task-2", "task-1", "task-0"]


# ------------------------------------------------------------------ office 3D
def test_office_state_maps_gateway_status_workers(tmp_path):
    status = {
        "workers": [
            {
                "worker_id": "kaggle-han",
                "alive": True,
                "busy": True,
                "running": 1,
                "slots": 2,
                "loaded_model": "qwen3.6",
                "draining": False,
                "seconds_since_heartbeat": 3.0,
            },
            {
                "worker_id": "openrouter",
                "alive": True,
                "busy": False,
                "running": 0,
                "slots": 3,
                "loaded_model": None,
                "draining": False,
                "seconds_since_heartbeat": 1.0,
            },
            {
                "worker_id": "deepseek-main",
                "alive": True,
                "busy": False,
                "running": 0,
                "slots": 2,
                "loaded_model": None,
                "draining": True,
                "seconds_since_heartbeat": 1.0,
            },
            {
                "worker_id": "runpod",
                "alive": False,
                "busy": False,
                "running": 0,
                "slots": 1,
                "loaded_model": None,
                "draining": False,
                "seconds_since_heartbeat": None,
            },
        ],
        "queued_jobs": 2,
        "running_jobs": 1,
    }
    office = ov.office_state(status)
    assert office["gateway_up"] is True
    assert [w["state"] for w in office["workers"]] == [
        "busy",
        "idle",
        "starting",
        "off",
    ]
    assert office["queue"] == {"queued_jobs": 2, "running_jobs": 1}
    assert office["lead_agent"] == {
        "state": "busy",
        "busy": True,
        "running_jobs": 1,
        "queued_jobs": 2,
    }


def test_office_state_gateway_down_is_idle_not_invented(tmp_path):
    office = ov.office_state(None)
    assert office == {
        "gateway_up": False,
        "workers": [],
        "queue": {"queued_jobs": 0, "running_jobs": 0},
        "lead_agent": {
            "state": "idle",
            "busy": False,
            "running_jobs": 0,
            "queued_jobs": 0,
        },
    }


# ------------------------------------------------------------------ end to end
def test_build_overview_state_from_real_state_files(tmp_path):
    config = _config(tmp_path)
    spend_path = _spend_db(
        tmp_path,
        [
            ("openrouter", 1.5, NOW),
            ("deepseek-main", 2.25, NOW),
            ("openrouter", 9.0, LAST_MONTH),
        ],
    )
    journal = _write_journal(
        tmp_path / "journal",
        [
            _gateway_line(
                run_s=9999.0, ts=NOW - 8 * DAY
            ),  # dòng cũ ghi trước (thứ tự file = thời gian)
            _gateway_line(run_s=100.0, ts=NOW),
        ],
    )
    store = _store_with_tasks(
        tmp_path, [("t-leased", "LEASED"), ("t-queued", "QUEUED")]
    )
    status = {
        "workers": [
            {
                "worker_id": "kaggle-han",
                "alive": True,
                "busy": True,
                "running": 1,
                "slots": 2,
                "loaded_model": "qwen3.6",
                "draining": False,
                "seconds_since_heartbeat": 3.0,
            }
        ],
        "queued_jobs": 1,
        "running_jobs": 1,
    }
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=config,
        gateway_status=status,
        state_dir=tmp_path,
        now=NOW,
    )
    assert state["gateway_up"] is True
    assert state["spend"] == {"today_usd": 3.75, "month_usd": 3.75}
    assert state["spend_by_brand"] == [
        {"brand": "DeepSeek", "today_usd": 2.25, "month_usd": 2.25},
        {"brand": "OpenRouter", "today_usd": 1.5, "month_usd": 1.5},
    ]
    assert state["tasks"]["running"] == 1 and state["tasks"]["queued"] == 1
    assert state["tasks"]["awaiting_approval"] == 0
    assert state["kaggle_gpu"]["total_used_gpu_seconds"] == 100.0
    assert len(state["events"]) == 2 and state["events"][0]["run_s"] == 100.0
    assert state["office"]["workers"][0]["state"] == "busy"
    assert state["office"]["lead_agent"]["busy"] is True
    assert set(state["methods"]) == {
        "spend",
        "spend_by_brand",
        "tasks",
        "kaggle_gpu",
        "events",
        "office",
    }


def test_build_overview_state_falls_back_to_journal_spend_without_spend_sqlite3(
    tmp_path,
):
    """Chưa có spend.sqlite3 (gateway chưa chạy với SpendStore): chi lấy từ
    dòng spend trong journal — cùng quy ước secretary._spend_rows."""
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "spend.jsonl").write_text(
        "".join(
            json.dumps(record, ensure_ascii=False) + "\n"
            for record in [
                {"worker": "openrouter", "usd": 1.5, "ts": NOW},
                {"worker": "openrouter", "usd": 9.0, "ts": LAST_MONTH},
                {"worker": "openrouter", "usd": "x", "ts": NOW},  # hỏng: bỏ
            ]
        ),
        encoding="utf-8",
    )
    journal = Journal(journal_dir)
    store = _store_with_tasks(tmp_path, [])
    state = ov.build_overview_state(
        spend_path=tmp_path / "spend.sqlite3",  # chưa có file này
        journal=journal,
        scheduler_store=store,
        config=None,
        state_dir=tmp_path,
        now=NOW,
    )
    assert state["spend"] == {"today_usd": 1.5, "month_usd": 1.5}


def test_build_overview_state_spend_now_buckets_spend_by_the_ledger_clock(tmp_path):
    """``spend_now`` khác ``now``: chi xếp ngày/tháng theo spend_now (đồng hồ
    của SpendLedger), còn cửa sổ quota GPU vẫn theo ``now`` (đồng hồ app)."""
    spend_path = _spend_db(tmp_path, [("openrouter", 1.5, NOW)])
    journal = _write_journal(tmp_path / "journal", [_gateway_line(run_s=100.0, ts=NOW)])
    store = _store_with_tasks(tmp_path, [])
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=None,
        state_dir=tmp_path,
        now=NOW,
        spend_now=NOW - DAY,  # hôm qua: chi 1.5 USD không còn là "hôm nay"
    )
    assert state["spend"] == {"today_usd": 0.0, "month_usd": 1.5}
    # spend_by_brand cũng xếp theo spend_now: worker không còn trong config
    # (config=None) gom "Đã xóa", chi hôm qua không còn là "hôm nay".
    assert state["spend_by_brand"] == [
        {"brand": "Đã xóa", "today_usd": 0.0, "month_usd": 1.5}
    ]
    assert state["kaggle_gpu"]["total_used_gpu_seconds"] == 0.0  # không worker Kaggle


def test_build_overview_state_non_numeric_run_s_does_not_break_state(tmp_path):
    """Một dòng gateway có ``run_s`` chuỗi không làm sập cả state: trang vẫn
    dựng đủ, quota chỉ cộng dòng ``run_s`` số."""
    config = _config(tmp_path)
    spend_path = _spend_db(tmp_path, [])
    journal = _write_journal(
        tmp_path / "journal",
        [_gateway_line(run_s="bad", ts=NOW), _gateway_line(run_s=100.0, ts=NOW)],
    )
    store = _store_with_tasks(tmp_path, [])
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=config,
        state_dir=tmp_path,
        now=NOW,
    )
    assert state["kaggle_gpu"]["total_used_gpu_seconds"] == 100.0
    assert len(state["events"]) == 2


def test_build_overview_state_falls_back_to_journal_spend_when_spend_sqlite3_unreadable(
    tmp_path,
):
    """``spend.sqlite3`` có file mà hỏng (không phải SQLite): chi lấy từ
    journal thay vì hiện 0 — cùng quy ước ``secretary._read_spend_records``
    (SpendStore trước, journal sau; lỗi đọc thì dự phòng)."""
    spend_path = tmp_path / "spend.sqlite3"
    spend_path.write_bytes(b"not a sqlite file")
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "spend.jsonl").write_text(
        "".join(
            json.dumps(record, ensure_ascii=False) + "\n"
            for record in [
                {"worker": "openrouter", "usd": 1.5, "ts": NOW},
                {"worker": "openrouter", "usd": 9.0, "ts": LAST_MONTH},
            ]
        ),
        encoding="utf-8",
    )
    journal = Journal(journal_dir)
    store = _store_with_tasks(tmp_path, [])
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=None,
        state_dir=tmp_path,
        now=NOW,
    )
    assert state["spend"] == {"today_usd": 1.5, "month_usd": 1.5}


def test_build_overview_state_falls_back_to_journal_spend_when_spend_sqlite3_empty(
    tmp_path,
):
    """Store đã tạo mà chưa có dòng nào (gateway chạy với SpendStore nhưng
    chưa ghi chi): journal dự phòng, không đếm trùng — vì store rỗng nên
    dòng journal không thể trùng với dòng store đã có."""
    spend_path = _spend_db(tmp_path, [])
    journal_dir = tmp_path / "journal"
    journal_dir.mkdir(parents=True)
    (journal_dir / "spend.jsonl").write_text(
        json.dumps({"worker": "openrouter", "usd": 2.0, "ts": NOW}) + "\n",
        encoding="utf-8",
    )
    journal = Journal(journal_dir)
    store = _store_with_tasks(tmp_path, [])
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=None,
        state_dir=tmp_path,
        now=NOW,
    )
    assert state["spend"] == {"today_usd": 2.0, "month_usd": 2.0}


def test_build_overview_state_response_contains_no_secrets(tmp_path):
    """Probe rò secret: state trả về không chứa API key trong config — store
    chỉ đọc ``brand_for`` (base_url) và quota, không bao giờ chạm secret.
    Fixture ``_config`` ghi 2 secret giả (``sk-or-secret``/``sk-ds-secret``)
    vào file secret; state JSON phải không chứa chúng lẫn chuỗi ``api_key``."""
    config = _config(tmp_path)
    spend_path = _spend_db(tmp_path, [("openrouter", 1.5, NOW)])
    journal = _write_journal(tmp_path / "journal", [_gateway_line()])
    store = _store_with_tasks(tmp_path, [("t-leased", "LEASED")])
    state = ov.build_overview_state(
        spend_path=spend_path,
        journal=journal,
        scheduler_store=store,
        config=config,
        gateway_status={"workers": [], "queued_jobs": 0, "running_jobs": 0},
        state_dir=tmp_path,
        now=NOW,
    )
    payload = json.dumps(state, ensure_ascii=False)
    assert "sk-or-secret" not in payload
    assert "sk-ds-secret" not in payload
    assert "api_key" not in payload
