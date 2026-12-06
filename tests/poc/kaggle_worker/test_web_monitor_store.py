"""Monitor store (trang Giám sát): health history, per-worker cost, thresholds, alert history.

Everything runs on data in ``tmp_path`` — a real ``SpendStore`` (``spend.sqlite3``) and a
real ``Journal`` — never on demo or production state. Cost helpers are cross-checked
against the code that already computes the same numbers: ``SpendLedger.spent``,
``RelaySpec.cost``, ``monitor._kaggle_used_seconds`` and ``monitor._runpod_hours_month``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from poc.kaggle_worker.journal import Journal, iso
from poc.kaggle_worker.relay import RelaySpec, SpendLedger
from poc.kaggle_worker.spend_ledger import SpendStore
from poc.kaggle_worker.web import monitor as monitor_mod
from poc.kaggle_worker.web import monitor_store as ms

NOW = 1_795_400_000.0                    # 2026-11-23 (Monday), UTC — the frozen clock
LAST_MONTH = NOW - 40 * 86400
EIGHT_DAYS_AGO = NOW - 8 * 86400


@pytest.fixture
def store(tmp_path):
    s = ms.MonitorStore(ms.monitor_db_path(tmp_path))
    yield s
    s.close()


def _spend_store(tmp_path: Path) -> SpendStore:
    """A real spend.sqlite3 with settled rows for three workers (relay / Kaggle / RunPod)."""
    path = tmp_path / "spend.sqlite3"
    spend = SpendStore(path)
    spend.add("openrouter", 0.5, NOW)
    spend.add("openrouter", 1.5, NOW - 86400)          # yesterday, same month
    spend.add("openrouter", 10.0, LAST_MONTH)          # last month: not in the totals
    spend.add("runpod", 1.975, NOW)
    spend.add("runpod", 0.5, NOW - 86400)
    spend.add("kaggle-han", 0.0, NOW)                 # Kaggle costs nothing; the row proves it
    return spend


def _journal(tmp_path: Path) -> Journal:
    """A real journal: gateway request lines + pod spend lines, as the gateway writes them."""
    journal = Journal(tmp_path / "journal")
    journal.write("gateway", {"worker": "kaggle-han", "run_s": 3600.0, "ts": NOW,
                              "prompt_tokens": 0, "completion_tokens": 0})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": 1800.0, "ts": NOW})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": 9999.0, "ts": EIGHT_DAYS_AGO})
    journal.write("gateway", {"worker": "openrouter", "run_s": 12.0, "ts": NOW,
                              "prompt_tokens": 1_000_000, "completion_tokens": 500_000,
                              "cached_tokens": 200_000})
    journal.write("gateway", {"worker": "openrouter", "run_s": 3.0, "ts": NOW,
                              "prompt_tokens": 100_000, "completion_tokens": 0,
                              "cached_tokens": 0})
    journal.write("spend", {"worker": "runpod", "kind": "pod", "hours": 2.5,
                            "price_hour": 0.79, "usd": 1.975, "ts": NOW})
    journal.write("spend", {"worker": "runpod", "kind": "pod", "hours": 1.5,
                            "price_hour": 0.79, "usd": 1.185, "ts": NOW - 86400})
    journal.write("spend", {"worker": "runpod", "kind": "pod", "hours": 3.0,
                            "price_hour": 0.79, "usd": 2.37, "ts": LAST_MONTH})
    journal.write("spend", {"worker": "runpod", "usd": 0.5, "ts": NOW})  # relay charge, not pod hours
    return journal


# ------------------------------------------------------------------ paths + schema
def test_db_lives_beside_the_spend_ledger_not_inside_it(tmp_path):
    assert ms.monitor_db_path(tmp_path) == tmp_path / "monitor" / "monitor.sqlite3"
    assert ms.monitor_db_path(tmp_path) != tmp_path / "spend.sqlite3"


def test_schema_is_idempotent_and_state_survives_reopen(tmp_path):
    first = ms.MonitorStore(ms.monitor_db_path(tmp_path))
    first.record_health("gateway", ok=True, latency_ms=42.0, ts=NOW)
    first.close()
    second = ms.MonitorStore(ms.monitor_db_path(tmp_path))   # same file, CREATE IF NOT EXISTS
    assert second.latest_health("gateway")["latency_ms"] == 42.0
    second.close()


# ------------------------------------------------------------------ relay: settled USD
def test_relay_settled_usd_matches_the_spend_ledger(tmp_path):
    spend = _spend_store(tmp_path)
    records = spend.records()
    ledger = SpendLedger(records, clock=lambda: NOW)
    assert ms.relay_cost_from_spend(records, "openrouter", NOW) == {
        "today_usd": 0.5, "month_usd": 2.0}
    assert ledger.spent("openrouter", NOW) == (0.5, 2.0)      # the ledger agrees, same source
    assert ms.relay_cost_from_spend(records, "runpod", NOW) == {
        "today_usd": 1.975, "month_usd": 2.475}
    assert ms.relay_cost_from_spend(records, "nobody", NOW) == {
        "today_usd": 0.0, "month_usd": 0.0}
    spend.close()


def test_relay_settled_usd_skips_bad_rows():
    records = [{"worker": "w", "usd": 1.0, "ts": NOW},
               {"worker": "w", "usd": "not-a-number", "ts": NOW},
               {"worker": "w", "usd": 2.0, "ts": "not-a-time"},
               {"worker": "other", "usd": 9.0, "ts": NOW}]
    assert ms.relay_cost_from_spend(records, "w", NOW) == {"today_usd": 1.0, "month_usd": 1.0}


# ------------------------------------------------------------------ relay: per token
def test_relay_token_cost_matches_relay_spec_cost(tmp_path):
    journal = _journal(tmp_path)
    records = journal.read("gateway")
    got = ms.relay_token_cost(records, "openrouter", price_in=0.25, price_out=2.0)
    # 1.1M prompt (200k cached) + 500k completion, priced exactly like RelaySpec.cost.
    spec = RelaySpec(worker_id="openrouter", kind="openai", base_url="https://x.test",
                     api_key=None, models=("gpt",), price_in=0.25, price_out=2.0)
    expected = spec.cost({"prompt_tokens": 1_100_000, "completion_tokens": 500_000,
                          "prompt_tokens_details": {"cached_tokens": 200_000}})
    assert got["prompt_tokens"] == 1_100_000
    assert got["completion_tokens"] == 500_000
    assert got["cached_tokens"] == 200_000
    assert got["cost_usd"] == round(expected, 4) == 1.275
    assert "estimate" in got["source"] and "spend.sqlite3" in got["source"]


def test_relay_token_cost_cached_price_and_window(tmp_path):
    journal = _journal(tmp_path)
    records = journal.read("gateway")
    cached = ms.relay_token_cost(records, "openrouter", price_in=1.0, price_out=2.0,
                                 price_cached=0.1)
    assert cached["cost_usd"] == round((900_000 * 1.0 + 200_000 * 0.1 + 500_000 * 2.0) / 1e6, 4)
    assert ms.relay_token_cost(records, "openrouter", price_in=1.0, price_out=2.0,
                               since=NOW + 1)["prompt_tokens"] == 0
    assert ms.relay_token_cost(records, "kaggle-han", price_in=1.0, price_out=2.0)[
        "cost_usd"] == 0.0


# ------------------------------------------------------------------ Kaggle + RunPod
def test_kaggle_usage_seven_day_window_boundary():
    """Biên cửa sổ 7 ngày lăn: chạy đúng 7 ngày trước vẫn tính, 7 ngày + 1 giây trước
    thì không (cùng biên ``ts < since`` của monitor._kaggle_used_seconds); record
    không có ts dùng được thì tính (luật Kaggle: đếm chứ không bỏ lặng)."""
    records = [
        {"worker": "kaggle-han", "run_s": 3600.0, "ts": NOW - 7 * 86400},       # đúng biên: tính
        {"worker": "kaggle-han", "run_s": 9999.0, "ts": NOW - 7 * 86400 - 1},   # quá biên 1s: bỏ
        {"worker": "kaggle-han", "run_s": 100.0},                               # không ts: tính
        {"worker": "kaggle-han", "run_s": 50.0, "ts": "không-phải-số"},         # không ts: tính
        {"worker": "other", "run_s": 777.0, "ts": NOW},                         # worker khác: bỏ
    ]
    got = ms.kaggle_usage(records, "kaggle-han", 108000, NOW)
    assert got["used_gpu_seconds"] == 3750.0
    assert got["remaining_gpu_seconds"] == 104250.0
    assert got["pct_used"] == 3.5


def test_kaggle_usage_matches_monitor_helper(tmp_path):
    journal = _journal(tmp_path)
    records = journal.read("gateway")
    got = ms.kaggle_usage(records, "kaggle-han", 108000, NOW)
    assert got == {"quota_gpu_seconds": 108000, "used_gpu_seconds": 5400.0,
                   "remaining_gpu_seconds": 102600.0, "pct_used": 5.0, "used_source": "journal"}
    assert monitor_mod._kaggle_used_seconds(journal, "kaggle-han", NOW - 7 * 86400) == 5400.0
    assert ms.kaggle_usage(records, "kaggle-han", 0, NOW)["pct_used"] is None


def test_kaggle_run_s_non_numeric_skipped(tmp_path):
    """Hồi quy (giam-sat-rev FIX-3): ``run_s`` chuỗi/list/dict/bool từng vỡ
    ``TypeError`` ở ``monitor._kaggle_used_seconds`` (``run_s or 0`` cộng thẳng)
    và ở ``monitor_store.kaggle_usage`` (cùng mẫu lỗi, rev phát hiện ở store).
    Nay cả hai bỏ qua dòng hỏng kiểu, chỉ cộng ``run_s`` số — cùng luật
    ``overview_store._kaggle_used_seconds`` (tong-quan-db)."""
    journal = _journal(tmp_path)
    journal.write("gateway", {"worker": "kaggle-han", "run_s": "3600", "ts": NOW})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": [1800], "ts": NOW})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": {"s": 60}, "ts": NOW})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": True, "ts": NOW})
    journal.write("gateway", {"worker": "kaggle-han", "run_s": None, "ts": NOW})
    assert monitor_mod._kaggle_used_seconds(journal, "kaggle-han", NOW - 7 * 86400) == 5400.0
    records = journal.read("gateway")
    assert ms.kaggle_usage(records, "kaggle-han", 108000, NOW)["used_gpu_seconds"] == 5400.0


def test_runpod_cost_drops_records_without_a_usable_timestamp(tmp_path):
    """Hồi quy: runpod_cost từng cộng cả record pod không có ts (luật "đếm" của Kaggle),
    trong khi monitor._runpod_hours_month bỏ nó (journal.read since → ts mặc định 0).
    Nay store theo đúng monitor.py: không có ts dùng được thì bỏ."""
    spend = _spend_store(tmp_path)
    records = [
        {"worker": "runpod", "kind": "pod", "hours": 2.5, "ts": NOW},
        {"worker": "runpod", "kind": "pod", "hours": 1.5},                       # không ts: bỏ
        {"worker": "runpod", "kind": "pod", "hours": 3.0, "ts": "không-phải-số"},  # bỏ
        {"worker": "runpod", "kind": "pod", "hours": 9.0, "ts": LAST_MONTH},      # tháng trước: bỏ
    ]
    got = ms.runpod_cost(records, spend.records(), "runpod", price_hour=0.79, now=NOW)
    assert got["running_hours_month"] == 2.5
    assert got["estimated_usd"] == round(2.5 * 0.79, 4)
    spend.close()
    # Cùng luật ở monitor.py, trên journal thật có một dòng pod viết tay không có ts:
    journal = Journal(tmp_path / "journal2")
    journal.write("spend", {"worker": "runpod", "kind": "pod", "hours": 2.5, "ts": NOW})
    path = tmp_path / "journal2" / "spend.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"worker": "runpod", "kind": "pod", "hours": 1.5},
                            ensure_ascii=False) + "\n")
    assert monitor_mod._runpod_hours_month(
        journal, "runpod", monitor_mod._month_start_utc(NOW)) == 2.5
    assert ms.runpod_cost(journal.read("spend"), [], "runpod",
                          price_hour=0.79, now=NOW)["running_hours_month"] == 2.5


def test_runpod_hours_and_cost_match_monitor_helper(tmp_path):
    journal = _journal(tmp_path)
    spend = _spend_store(tmp_path)
    got = ms.runpod_cost(journal.read("spend"), spend.records(), "runpod",
                         price_hour=0.79, now=NOW)
    assert got["running_hours_month"] == 4.0
    assert got["cost_month_usd"] == 2.475                 # settled USD from spend.sqlite3
    assert got["cost_today_usd"] == 1.975
    assert got["estimated_usd"] == round(4.0 * 0.79, 4)   # hours x price_hour, alongside
    assert monitor_mod._runpod_hours_month(journal, "runpod", NOW - 30 * 86400) == 4.0
    assert ms.runpod_cost(journal.read("spend"), spend.records(), "runpod",
                          price_hour=None, now=NOW)["estimated_usd"] is None
    spend.close()


def test_worker_cost_combines_the_three_sections(tmp_path):
    journal = _journal(tmp_path)
    spend = _spend_store(tmp_path)
    kaggle = ms.worker_cost("kaggle-han", "kaggle", spend_records=spend.records(),
                            journal_gateway=journal.read("gateway"),
                            journal_spend=journal.read("spend"),
                            quota_gpu_seconds=108000, now=NOW)
    assert kaggle["spend"] == {"today_usd": 0.0, "month_usd": 0.0}
    assert kaggle["kaggle"]["pct_used"] == 5.0 and kaggle["runpod"] is None
    pod = ms.worker_cost("runpod", "runpod", spend_records=spend.records(),
                         journal_gateway=journal.read("gateway"),
                         journal_spend=journal.read("spend"),
                         pod_price_hour=0.79, now=NOW)
    assert pod["runpod"]["running_hours_month"] == 4.0 and pod["kaggle"] is None
    assert pod["relay"]["tokens"]["prompt_tokens"] == 0
    spend.close()


def test_worker_cost_relay_kind_has_no_kaggle_or_runpod_section(tmp_path):
    journal = _journal(tmp_path)
    spend = _spend_store(tmp_path)
    relay = ms.worker_cost("openrouter", "openai", spend_records=spend.records(),
                           journal_gateway=journal.read("gateway"),
                           journal_spend=journal.read("spend"),
                           price_in=0.25, price_out=2.0, now=NOW)
    assert relay["spend"] == {"today_usd": 0.5, "month_usd": 2.0}
    assert relay["relay"]["tokens"]["prompt_tokens"] == 1_100_000
    assert relay["kaggle"] is None and relay["runpod"] is None
    spend.close()


# ------------------------------------------------------------------ health history
def test_record_health_replay_is_ignored_not_duplicated(store):
    assert store.record_health("gateway", ok=True, latency_ms=42.0, ts=NOW) is True
    assert store.record_health("gateway", ok=False, latency_ms=999.0, ts=NOW) is False
    history = store.health_history("gateway")
    assert len(history) == 1 and history[0]["ok"] is True and history[0]["latency_ms"] == 42.0
    assert history[0]["at"] == iso(NOW)  # local time, as journal.iso writes it


def test_health_history_since_and_limit_keep_newest(store):
    for i in range(5):
        store.record_health("gateway", ok=True, latency_ms=float(10 + i), ts=NOW - 40 + i * 10)
    assert [h["ts"] for h in store.health_history("gateway", limit=2)] == [NOW - 10, NOW]
    assert [h["ts"] for h in store.health_history("gateway", since=NOW - 15)] == [NOW - 10, NOW]
    assert store.health_history("gateway", since=NOW + 1) == []


def test_record_health_default_status_follows_ok(store):
    store.record_health("gateway", ok=True, latency_ms=12.0, ts=NOW)
    store.record_health("web", ok=False, ts=NOW)
    assert store.latest_health("gateway")["status"] == "ok"
    assert store.latest_health("web")["status"] == "lỗi"
    assert store.latest_health("web")["latency_ms"] is None
    store.record_health("gateway", ok=False, latency_ms=99.0, status="cảnh báo", ts=NOW + 1)
    assert store.latest_health("gateway")["status"] == "cảnh báo"


def test_health_history_is_oldest_first_and_latest_is_newest(store):
    for ts, ok, ms_value in ((NOW - 20, True, 40.0), (NOW - 10, False, None),
                             (NOW, True, 55.0)):
        store.record_health("gateway", ok=ok, latency_ms=ms_value, ts=ts,
                            detail="down" if not ok else None)
    history = store.health_history("gateway")
    assert [h["ts"] for h in history] == [NOW - 20, NOW - 10, NOW]
    assert history[1]["latency_ms"] is None and history[1]["detail"] == "down"
    assert store.latest_health("gateway")["ts"] == NOW
    assert {h["service"] for h in store.latest_health()} == {"gateway"}


def test_health_summary_uptime_and_latency(store):
    for ts, ok, ms_value in ((NOW - 30, True, 40.0), (NOW - 20, True, 60.0),
                             (NOW - 10, False, None), (NOW, True, 50.0)):
        store.record_health("worker:kaggle-han", ok=ok, latency_ms=ms_value, ts=ts)
    summary = store.health_summary("worker:kaggle-han")
    assert summary == {"service": "worker:kaggle-han", "checks": 4, "ok": 3, "failed": 1,
                       "uptime_pct": 75.0, "avg_latency_ms": 50.0, "max_latency_ms": 60.0,
                       "last_ts": NOW, "last_ok": True}
    assert store.health_summary("worker:kaggle-han", since=NOW - 15)["checks"] == 2
    assert store.health_summary("nobody")["uptime_pct"] is None


def test_health_rows_older_than_30_days_are_pruned(store):
    store.record_health("gateway", ok=True, latency_ms=10.0, ts=NOW - 31 * 86400)
    store.record_health("gateway", ok=True, latency_ms=20.0, ts=NOW)
    assert [h["latency_ms"] for h in store.health_history("gateway")] == [20.0]


def test_record_health_rejects_bad_input(store):
    with pytest.raises(ValueError, match="service không được"):
        store.record_health("  ", ok=True)
    with pytest.raises(ValueError, match="latency_ms"):
        store.record_health("gateway", ok=True, latency_ms=-1.0)
    with pytest.raises(ValueError, match="latency_ms"):
        store.record_health("gateway", ok=True, latency_ms=float("nan"))


# ------------------------------------------------------------------ thresholds
def test_set_threshold_is_an_upsert_on_scope_target_metric(store):
    first = store.set_threshold("worker", "openrouter", "cost_day_pct", 80.0,
                                formula="chi ngày / trần ngày * 100, UTC, từ spend.sqlite3")
    again = store.set_threshold("worker", "openrouter", "cost_day_pct", 80.0,
                                formula="chi ngày / trần ngày * 100, UTC, từ spend.sqlite3")
    assert first["id"] == again["id"]
    assert len(store.list_thresholds()) == 1
    changed = store.set_threshold("worker", "openrouter", "cost_day_pct", 90.0,
                                  operator=">", window_seconds=86400.0, formula="như trên")
    assert changed["id"] == first["id"] and changed["threshold"] == 90.0
    assert changed["operator"] == ">" and changed["window_seconds"] == 86400.0
    assert store.get_threshold("worker", "openrouter", "cost_day_pct") == changed
    assert store.get_threshold("worker", "openrouter", "cost_month_pct") is None


def test_thresholds_filter_by_scope_target_and_enabled(store):
    store.set_threshold("worker", "openrouter", "cost_day_pct", 80.0, formula="x")
    store.set_threshold("service", "gateway", "latency_ms", 2000.0, formula="ms vòng gateway /status")
    store.set_threshold("service", "gateway", "uptime_pct", 99.0, formula="ok / checks * 100, 24h",
                        enabled=False)
    assert len(store.list_thresholds(scope="service")) == 2
    assert len(store.list_thresholds(target="gateway", enabled_only=True)) == 1
    assert store.delete_threshold("service", "gateway", "uptime_pct") is True
    assert store.delete_threshold("service", "gateway", "uptime_pct") is False


def test_set_threshold_rejects_bad_input(store):
    bad = [
        (("other", "w", "cost_day_pct", 80.0), "scope"),
        (("worker", " ", "cost_day_pct", 80.0), "target"),
        (("worker", "w", "latency_ms", 80.0), "metric của worker"),
        (("service", "gateway", "cost_day_pct", 80.0), "metric của service"),
        (("worker", "w", "cost_day_pct", -1.0), "threshold"),
        (("worker", "w", "cost_day_pct", float("inf")), "threshold"),
        (("worker", "w", "cost_day_pct", 80.0), "operator"),
    ]
    for args, fragment in bad[:-1]:
        with pytest.raises(ValueError, match=fragment):
            store.set_threshold(*args)
    with pytest.raises(ValueError, match="operator"):
        store.set_threshold("worker", "w", "cost_day_pct", 80.0, operator="!=")
    with pytest.raises(ValueError, match="window_seconds"):
        store.set_threshold("worker", "w", "cost_day_pct", 80.0, window_seconds=0)


def test_breached_only_on_a_real_value(store):
    row = store.set_threshold("worker", "openrouter", "cost_day_pct", 80.0, formula="x")
    assert ms.breached(row, 80.0) is True and ms.breached(row, 79.9) is False
    assert ms.breached(row, None) is False and ms.breached(row, float("nan")) is False
    strict = store.set_threshold("worker", "openrouter", "cost_month_pct", 80.0,
                                 operator=">", formula="x")
    assert ms.breached(strict, 80.0) is False and ms.breached(strict, 80.1) is True
    assert ms.breached({"threshold": "x"}, 99.0) is False
    assert ms.breached({"threshold": 10.0, "operator": "!="}, 99.0) is False


# ------------------------------------------------------------------ alert history
def test_record_alert_and_filters(store):
    first = store.record_alert(worker_id="openrouter", metric="cost_day_pct", level="warning",
                               value=85.0, threshold=80.0,
                               message="Worker openrouter: chi phí ngày 85.0% đã vượt ngưỡng 80.0%.",
                               ts=NOW)
    assert first is not None and first["at"] == iso(NOW)  # local time, as journal.iso writes it
    assert first["worker_id"] == "openrouter" and first["service"] is None
    assert first["level"] == "warning" and first["value"] == 85.0
    # Same firing replayed: ignored, not a second row.
    assert store.record_alert(worker_id="openrouter", metric="cost_day_pct", level="warning",
                              value=85.0, threshold=80.0, message="lặp lại", ts=NOW) is None
    store.record_alert(service="gateway", metric="latency_ms", level="critical",
                       value=5000.0, threshold=2000.0, message="gateway chậm 5000 ms", ts=NOW + 10)
    history = store.alert_history()
    assert [h["metric"] for h in history] == ["latency_ms", "cost_day_pct"]  # newest first
    assert len(store.alert_history(worker_id="openrouter")) == 1
    assert len(store.alert_history(service="gateway")) == 1
    assert len(store.alert_history(level="warning")) == 1
    assert len(store.alert_history(since=NOW + 1)) == 1


def test_alert_history_keeps_only_the_newest_rows(store, monkeypatch):
    monkeypatch.setattr(ms, "MAX_ALERT_HISTORY", 5)
    for i in range(7):
        store.record_alert(worker_id="w", metric="cost_day_pct", level="info",
                           value=float(i), message=f"lần {i}", ts=NOW + i)
    history = store.alert_history()
    assert len(history) == 5 and [h["value"] for h in history] == [6.0, 5.0, 4.0, 3.0, 2.0]


def test_record_alert_rejects_bad_input(store):
    with pytest.raises(ValueError, match="level"):
        store.record_alert(worker_id="w", metric="cost_day_pct", level="loud", message="x")
    with pytest.raises(ValueError, match="worker_id hoặc service"):
        store.record_alert(metric="cost_day_pct", level="info", message="x")
    with pytest.raises(ValueError, match="message"):
        store.record_alert(worker_id="w", metric="cost_day_pct", level="info", message="  ")
    with pytest.raises(ValueError, match="value"):
        store.record_alert(worker_id="w", metric="cost_day_pct", level="info",
                           value=float("nan"), message="x")
