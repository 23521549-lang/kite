"""Tests for the Bench page store (``poc/kaggle_worker/web/bench_store.py``).

The store is verified against a real SQLite file in a temp dir — never the
demo state and never the web's shared tables. Every test opens its own
``BenchStore`` on ``tmp_path``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from poc.kaggle_worker.web import bench_store as bs

AXES_80 = {"Coding": 80.0, "Phân tích": 80.0, "Suy luận": 80.0, "Tốc độ": 80.0,
           "Đúng việc": 80.0, "Chi phí": 80.0, "Ổn định": 80.0, "Trí nhớ": 80.0}
AXES_20 = {axis: 20.0 for axis in AXES_80}
AXES_60 = {axis: 60.0 for axis in AXES_80}


def _counts(axes):
    """Task counts whose pass rates reproduce ``axes`` exactly (v2 store
    requires counts consistent with the scores): a numeric score s is
    s*10 passes out of 1000; a None score is 1 of 2 (insufficient)."""
    return {axis: ({"passed": int(round(score * 10)), "total": 1000}
                   if score is not None else {"passed": 1, "total": 2})
            for axis, score in axes.items()}


@pytest.fixture
def store(tmp_path):
    store = bs.BenchStore(tmp_path / "bench-store.sqlite3")
    yield store
    store.close()


def _kite_set(store, set_id="kite-gate-v1"):
    return store.add_set("Kite gate v1", "kite", 12, source="bench-tasks/",
                         added_at="2026-11-29", set_id=set_id)


def _ext_set(store, set_id="terminal-bench"):
    return store.add_set("Terminal-Bench", "external", 40,
                         source="https://github.com/laude-ai/terminal-bench",
                         added_at="2026-11-29", set_id=set_id)


# ------------------------------------------------------------------ Dreyfus
def test_dreyfus_thresholds_are_even_20_point_steps():
    levels = bs.dreyfus_levels()
    assert [(level["number"], level["low"], level["high"]) for level in levels] == [
        (1, 0, 20), (2, 20, 40), (3, 40, 60), (4, 60, 80), (5, 80, 100)]
    assert [(level["name_en"], level["name_vi"]) for level in levels] == [
        ("Novice", "Mới bắt đầu"), ("Advanced Beginner", "Mới có kinh nghiệm"),
        ("Competent", "Vững việc"), ("Proficient", "Thành thạo"), ("Expert", "Chuyên gia")]


def test_level_for_overall_boundary_belongs_to_higher_level():
    assert bs.level_for_overall(20.0)["level"] == 2
    assert bs.level_for_overall(80.0)["level"] == 5
    assert bs.level_for_overall(100.0)["level"] == 5
    assert bs.level_for_overall(19.9)["level"] == 1
    assert bs.level_for_overall(None) is None


# ------------------------------------------------------------------ migrate / sets
def test_migrate_is_idempotent_and_schema_version_is_3(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    first = bs.BenchStore(path)
    assert first.migrate() == 3
    assert first.migrate() == 3
    first.close()
    second = bs.BenchStore(path)  # reopening the same file keeps the data + version
    assert second.migrate() == 3
    second.close()


def test_default_path(tmp_path):
    assert bs.BenchStore.default_path(tmp_path) == tmp_path / "bench-store.sqlite3"


def test_add_set_fields_and_slug_id(store):
    bench_set = store.add_set("Terminal-Bench", "external", 40,
                              source="https://example.invalid/tb", added_at="2026-11-29")
    assert bench_set.id == "terminal-bench"
    assert bench_set.to_dict() == {"id": "terminal-bench", "name": "Terminal-Bench",
                                   "kind": "external", "task_count": 40,
                                   "source": "https://example.invalid/tb",
                                   "added_at": "2026-11-29"}
    assert store.get_set("terminal-bench") == bench_set
    assert store.get_set("nope") is None
    assert [s.id for s in store.list_sets()] == ["terminal-bench"]


def test_add_set_is_idempotent_first_write_wins(store):
    first = _kite_set(store)
    again = store.add_set("Tên khác", "kite", 99, source="khác",
                          added_at="2026-11-30", set_id="kite-gate-v1")
    assert again == first
    assert len(store.list_sets()) == 1
    assert store.get_set("kite-gate-v1").name == "Kite gate v1"


def test_add_set_validation(store):
    with pytest.raises(ValueError, match="loại bộ bench"):
        store.add_set("X", "unknown-kind", 1, added_at="2026-11-29")
    with pytest.raises(ValueError, match="task_count"):
        store.add_set("X", "kite", -1, added_at="2026-11-29")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        store.add_set("X", "kite", 1, added_at="29/11/2026")
    with pytest.raises(ValueError, match="rỗng"):
        store.add_set("   ", "kite", 1, added_at="2026-11-29")


def test_update_set_changes_fields_but_not_kind(store):
    _kite_set(store)
    updated = store.update_set("kite-gate-v1", task_count=13, source="bench-tasks/v2")
    assert updated.task_count == 13 and updated.source == "bench-tasks/v2"
    assert updated.kind == "kite"
    with pytest.raises(ValueError, match="không có bộ bench"):
        store.update_set("nope", task_count=1)


# ------------------------------------------------------------------ runs
def test_record_external_run_pct_only_no_axes_no_level(store):
    _ext_set(store)
    run = store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                           30, 40, run_id="run-tb-1")
    assert run.pct == 75.0
    assert run.axes is None and run.overall is None and run.level is None
    assert run.to_dict()["level_detail"] is None
    assert store.get_run("run-tb-1") == run


def test_record_run_pct_rounds_half_up_to_one_decimal(store):
    _ext_set(store)
    assert store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                            1, 3, run_id="r1").pct == 33.3
    assert store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                            2, 3, run_id="r2").pct == 66.7


def test_record_kite_run_derives_overall_and_dreyfus(store):
    _kite_set(store)
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="run-kite-1", axes=AXES_80, axes_counts=_counts(AXES_80))
    assert run.overall == 80.0
    assert run.level == 5
    assert run.to_dict()["level_detail"]["name_vi"] == "Chuyên gia"
    assert run.to_dict()["level_detail"]["range"] == [80, 100]
    assert run.pct == 75.0  # pct (đúng/tổng) is NOT the overall (trung bình 8 trục)


def test_record_kite_run_boundary_overall_20_is_level_2(store):
    _kite_set(store)
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           2, 10, run_id="run-kite-20", axes=AXES_20, axes_counts=_counts(AXES_20))
    assert run.overall == 20.0 and run.level == 2


def test_record_run_is_idempotent_by_run_id(store):
    _ext_set(store)
    first = store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                             30, 40, run_id="run-dup")
    again = store.record_run("terminal-bench", "2026-11-30", "kaggle-khac",
                             1, 40, run_id="run-dup")
    assert again == first
    assert len(store.list_runs("terminal-bench")) == 1
    assert store.get_run("run-dup").worker == "kaggle-han"


def test_record_run_validation(store):
    _kite_set(store)
    _ext_set(store)
    with pytest.raises(ValueError, match="không có bộ bench"):
        store.record_run("nope", "2026-11-29", "kaggle-han", 1, 2)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        store.record_run("kite-gate-v1", "2026-13-01", "kaggle-han", 1, 2, axes=AXES_80, axes_counts=_counts(AXES_80))
    with pytest.raises(ValueError, match="worker"):
        store.record_run("kite-gate-v1", "2026-11-29", "  ", 1, 2, axes=AXES_80, axes_counts=_counts(AXES_80))
    with pytest.raises(ValueError, match="total"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 0, 0, axes=AXES_80, axes_counts=_counts(AXES_80))
    with pytest.raises(ValueError, match="correct"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 5, 4, axes=AXES_80, axes_counts=_counts(AXES_80))
    with pytest.raises(ValueError, match="thiếu trục"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         axes={"Coding": 80.0})
    with pytest.raises(ValueError, match="trục không thuộc 8 trục chuẩn"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         axes={**AXES_80, "Sáng tạo": 80.0})
    with pytest.raises(ValueError, match="bộ ngoài"):
        store.record_run("terminal-bench", "2026-11-29", "kaggle-han", 1, 2, axes=AXES_80, axes_counts=_counts(AXES_80))


def test_list_runs_orders_oldest_first_and_filters_by_set(store):
    _kite_set(store)
    _ext_set(store)
    store.record_run("terminal-bench", "2026-11-28", "kaggle-han", 1, 2, run_id="e1")
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    store.record_run("terminal-bench", "2026-11-27", "kaggle-han", 1, 2, run_id="e0")
    assert [r.id for r in store.list_runs()] == ["e0", "e1", "k1"]
    assert [r.id for r in store.list_runs("terminal-bench")] == ["e0", "e1"]


# ------------------------------------------------------------------ summary
def test_summary_external_has_no_official_or_levels(store):
    _ext_set(store)
    store.record_run("terminal-bench", "2026-11-29", "kaggle-han", 30, 40, run_id="e1")
    store.record_run("terminal-bench", "2026-11-30", "kaggle-han", 20, 40, run_id="e2")
    summary = store.summary_for_set("terminal-bench")
    assert summary["runs"] == 2
    assert summary["mean_pct"] == 62.5
    assert summary["official"] is None and summary["levels"] is None


def test_summary_kite_official_needs_three_runs(store):
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    store.record_run("kite-gate-v1", "2026-11-30", "kaggle-han", 1, 2,
                     run_id="k2", axes=AXES_60, axes_counts=_counts(AXES_60))
    summary = store.summary_for_set("kite-gate-v1")
    assert summary["official"]["official"] is False  # only 2 runs < MIN_OFFICIAL_RUNS (3)
    assert summary["official"]["overall"] == 60.0
    assert summary["official"]["level"]["level"] == 4
    assert len(summary["levels"]) == 5
    store.record_run("kite-gate-v1", "2026-12-01", "kaggle-han", 1, 2,
                     run_id="k3", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert store.summary_for_set("kite-gate-v1")["official"]["official"] is True


def test_summary_kite_level_unstable_when_runs_straddle_threshold(store):
    _kite_set(store)
    for run_id, axes in (("k1", AXES_60), ("k2", AXES_60), ("k3", AXES_80)):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         run_id=run_id, axes=axes, axes_counts=_counts(axes))
    official = store.summary_for_set("kite-gate-v1")["official"]
    assert official["level_unstable"] is True  # 60.0 is L4, 80.0 is L5
    assert official["overall"] == 66.7


def test_summary_unknown_set(store):
    with pytest.raises(ValueError, match="không có bộ bench"):
        store.summary_for_set("nope")


# ------------------------------------------------------------------ delete
def test_delete_run_and_delete_set_cascades_runs(store):
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert store.delete_run("nope") is False
    assert store.delete_run("k1") is True
    assert store.list_runs("kite-gate-v1") == []
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k2", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert store.delete_set("kite-gate-v1") is True
    assert store.list_sets() == [] and store.list_runs() == []


def test_delete_set_also_deletes_its_run_labels(store):
    """Việc 5: xóa bộ thì lịch sử chạy của bộ mất theo — nhãn lần đo
    (bench_run_labels, không FK nên cascade không tự xóa) phải mất cùng
    bộ, còn nhãn của bộ khác (kể cả bộ có sẵn không có hàng lưu) giữ nguyên."""
    _ext_set(store)
    store.record_run_label("run-xoa-1", "terminal-bench", set_name="Terminal-Bench")
    store.record_run_label("run-giu-1", "kite", set_name="Kite (nội bộ)")
    assert store.delete_set("terminal-bench") is True
    assert [label.label for label in store.list_run_labels()] == ["run-giu-1"]
    # Bộ có sẵn không có hàng lưu: delete_set trả False và không đụng nhãn của nó.
    assert store.delete_set("kite") is False
    assert [label.label for label in store.list_run_labels()] == ["run-giu-1"]
    assert store.delete_set("khong-co") is False


# ------------------------------------------------------------------ snapshot
def test_snapshot_restore_round_trip(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _kite_set(store)
    _ext_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k1", axes=AXES_80, axes_counts=_counts(AXES_80))
    store.record_run("terminal-bench", "2026-11-29", "kaggle-han", 30, 40, run_id="e1")
    data = store.snapshot()
    store.close()

    other = bs.BenchStore(tmp_path / "restored.sqlite3")
    restored = other.restore_snapshot(data)
    # A snapshot carries no created_ts, so runs that share a ran_at come
    # back ordered by id instead of insertion order — compare as sets.
    assert sorted(restored["sets"], key=lambda s: s["id"]) == sorted(data["sets"], key=lambda s: s["id"])
    assert sorted(restored["runs"], key=lambda r: r["id"]) == sorted(data["runs"], key=lambda r: r["id"])
    assert other.get_run("k1").overall == 80.0
    assert other.get_run("k1").level == 5
    assert other.get_run("e1").overall is None
    other.close()


def test_restore_snapshot_bad_payload_leaves_data_untouched(store):
    _ext_set(store)
    store.record_run("terminal-bench", "2026-11-29", "kaggle-han", 30, 40, run_id="e1")
    before = store.snapshot()
    bad = {"schema_version": 1,
           "sets": [before["sets"][0]],
           "runs": [{"id": "bad", "set_id": "terminal-bench", "ran_at": "2026-11-29",
                     "worker": "kaggle-han", "correct": 99, "total": 40, "pct": 0,
                     "axes": None, "overall": None, "level": None,
                     "criteria_version": "v1"}]}
    with pytest.raises(ValueError, match="correct"):
        store.restore_snapshot(bad)
    assert store.snapshot() == before  # rollback: nothing changed


def test_restore_snapshot_rejects_wrong_schema_and_external_with_axes(store):
    with pytest.raises(ValueError, match="schema"):
        store.restore_snapshot({"schema_version": 99, "sets": [], "runs": []})
    _ext_set(store)
    with pytest.raises(ValueError, match="bộ ngoài"):
        store.restore_snapshot({"schema_version": 1,
                                "sets": [_ext_set(store).to_dict()],
                                "runs": [{"id": "x", "set_id": "terminal-bench",
                                          "ran_at": "2026-11-29", "worker": "kaggle-han",
                                          "correct": 1, "total": 2, "pct": 50.0,
                                          "axes": AXES_80, "overall": 80.0, "level": 5,
                                          "criteria_version": "v1"}]})


# ------------------------------------------------------------------ backup / restore
def test_backup_restore_file_round_trip_and_undo(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k1", axes=AXES_80, axes_counts=_counts(AXES_80))
    backup = store.backup()
    assert backup.is_file() and backup != path
    store.delete_run("k1")
    assert store.list_runs() == []
    pre_restore = store.restore(backup)
    assert [r.id for r in store.list_runs()] == ["k1"]  # the run is back
    assert pre_restore.is_file()
    # Undo the restore with the pre-restore backup: the run is gone again.
    store.restore(pre_restore)
    assert store.list_runs() == []
    store.close()


def test_restore_rejects_missing_and_corrupt_backup(store, tmp_path):
    with pytest.raises(ValueError, match="không có file backup"):
        store.restore(tmp_path / "nope.sqlite3")
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_text("không phải sqlite", encoding="utf-8")
    with pytest.raises(Exception, match="(?i)file is not a database|database disk image"):
        store.restore(corrupt)
    assert store.list_sets() == []  # failed restore changed nothing


def test_record_kite_run_overall_is_mean_of_eight_unequal_axes(store):
    """Lock: overall Kite = trung bình không trọng số của các trục có dữ
    liệu (không đều nhau) — 100/0/80/100/0/50/100/50 -> 60.0 -> level 4."""
    _kite_set(store)
    axes = {"Coding": 100.0, "Phân tích": 0.0, "Suy luận": 80.0, "Tốc độ": 100.0,
            "Đúng việc": 0.0, "Chi phí": 50.0, "Ổn định": 100.0, "Trí nhớ": 50.0}
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="run-unequal", axes=axes, axes_counts=_counts(axes))
    assert run.overall == 60.0
    assert run.overall == sum(axes.values()) / len(axes)
    assert run.level == 4
    assert run.overall_axes == 8


def test_record_kite_run_insufficient_axis_is_none_not_zero(store):
    """v2: an axis with <3 tasks stores None + status, and the overall
    averages only the axes that have data (overall_axes records how many)."""
    _kite_set(store)
    axes = dict(AXES_80)
    axes["Trí nhớ"] = None
    counts = _counts(axes)
    counts["Trí nhớ"] = {"passed": 2, "total": 2}  # 100% but only 2 tasks
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="k-partial", axes=axes, axes_counts=counts)
    assert run.axes["Trí nhớ"] is None
    assert run.axes_status["Trí nhớ"] == "insufficient"
    assert run.axes_status["Coding"] == "ok"
    assert run.overall == 80.0 and run.overall_axes == 7
    assert run.to_dict()["axes_counts"]["Trí nhớ"] == {"passed": 2, "total": 2}
    # The stored row reads back identically.
    assert store.get_run("k-partial") == run


def test_record_kite_run_v2_requires_consistent_counts(store):
    _kite_set(store)
    # No counts at all on a v2 run: refused (a score needs tasks behind it).
    with pytest.raises(ValueError, match="axes_counts"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-nocounts", axes=AXES_80)
    # Counts that do not reproduce the scores: refused.
    bad = _counts(AXES_80)
    bad["Coding"] = {"passed": 1, "total": 3}
    with pytest.raises(ValueError, match="không khớp"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-badcounts", axes=AXES_80, axes_counts=bad)
    # A score on an axis with <3 tasks: refused.
    bad2 = _counts(AXES_80)
    bad2["Coding"] = {"passed": 2, "total": 2}
    with pytest.raises(ValueError, match="không khớp"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-thin", axes=AXES_80, axes_counts=bad2)
    # An explicitly-v1 run keeps its historical numbers without counts.
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="k-v1", axes=AXES_80, criteria_version="v1")
    assert run.overall == 80.0 and run.axes_counts is None
    assert run.axes_status["Coding"] == "ok"


def test_record_run_rejects_out_of_range_and_broken_axis_scores(store):
    """The store's anti-fabrication gate at record time: an axis score
    outside [0, 100] (a fabricated 150), a non-finite score, a bool, and
    counts with passed > total are all refused — for v2 and for the
    counts-free v1 path alike."""
    _kite_set(store)
    axes_150 = {**AXES_80, "Coding": 150.0}
    with pytest.raises(ValueError, match=r"\[0, 100\]"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-150", axes=axes_150,
                         axes_counts=_counts(AXES_80))
    with pytest.raises(ValueError, match=r"\[0, 100\]"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-150v1", axes=axes_150,
                         criteria_version="v1")
    for bad_score in (float("inf"), float("nan"), True, "80"):
        with pytest.raises(ValueError, match="hữu hạn"):
            store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                             9, 12, run_id="k-badscore",
                             axes={**AXES_80, "Coding": bad_score},
                             axes_counts=_counts(AXES_80))
    bad_counts = _counts(AXES_80)
    bad_counts["Coding"] = {"passed": 11, "total": 10}
    with pytest.raises(ValueError, match="axes_counts"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                         9, 12, run_id="k-overcount", axes=AXES_80,
                         axes_counts=bad_counts)
    # None of the refused runs entered the store.
    assert store.list_runs("kite-gate-v1") == []


# ------------------------------------------------------------------ run labels
def test_run_label_is_idempotent_first_write_wins(store):
    """A run label records which set a started run belongs to; starting
    the same label again never re-attributes it to another set."""
    first = store.record_run_label("run-tb-2", "terminal-bench", set_name="Terminal-Bench",
                                   worker="kaggle-han", model="qwen3.6",
                                   started="2026-11-29 10:00")
    again = store.record_run_label("run-tb-2", "kite-gate-v1", set_name="Kite gate v1",
                                   worker="kaggle-khac", model="khac",
                                   started="2026-11-30 10:00")
    assert again == first
    assert store.get_run_label("run-tb-2").set_id == "terminal-bench"
    assert store.get_run_label("nope") is None
    assert [label.label for label in store.list_run_labels()] == ["run-tb-2"]


def test_run_label_may_name_a_builtin_set_not_stored(store):
    """Labels may point at the computed built-in sets (kite /
    terminal-bench / swe-bench), which are not stored rows — no FK."""
    label = store.record_run_label("kite-20261129-1000", "kite", set_name="Kite (nội bộ)",
                                   worker="kaggle-han", started="2026-11-29 10:00")
    assert label.to_dict() == {"label": "kite-20261129-1000", "set_id": "kite",
                               "set_name": "Kite (nội bộ)", "worker": "kaggle-han",
                               "model": "", "started": "2026-11-29 10:00"}
    with pytest.raises(ValueError, match="không được rỗng"):
        store.record_run_label("  ", "kite")
    with pytest.raises(ValueError, match="không được rỗng"):
        store.record_run_label("x", "  ")


# ------------------------------------------------------------------ set details
def test_set_detail_round_trip_and_first_write_wins(store):
    _ext_set(store, set_id="bo-cu")
    detail = store.set_set_detail("bo-cu", format="json", origin_type="file",
                                  origin_filename="bo.json", status="partial",
                                  note="1 bài lỗi", task_ids=["a", "b"],
                                  skipped=[{"task_id": "c", "reason": "lỗi"}],
                                  created_at="2026-11-28 09:00")
    assert detail.to_dict()["task_ids"] == ["a", "b"]
    assert detail.to_dict()["skipped"] == [{"task_id": "c", "reason": "lỗi"}]
    again = store.set_set_detail("bo-cu", format="zip", status="ready", task_ids=["z"])
    assert again == detail  # first write wins
    assert store.get_set_detail("bo-cu").format == "json"
    assert store.get_set_detail("nope") is None
    with pytest.raises(ValueError, match="không có bộ bench"):
        store.set_set_detail("nope", format="json")
    with pytest.raises(ValueError, match="status"):
        store.set_set_detail("bo-cu", status="lạ")


def test_snapshot_restore_keeps_labels_and_details(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _ext_set(store, set_id="bo-cu")
    store.set_set_detail("bo-cu", format="json", origin_type="link",
                         origin_url="http://127.0.0.1/bo.json", origin_filename="bo.json",
                         created_at="2026-11-28 09:00", task_ids=["a"])
    store.record_run_label("run-cu", "bo-cu", set_name="Bộ cũ", worker="kaggle-han",
                           started="2026-11-28 09:00")
    data = store.snapshot()
    assert [label["label"] for label in data["labels"]] == ["run-cu"]
    assert [d["set_id"] for d in data["set_details"]] == ["bo-cu"]
    store.close()

    other = bs.BenchStore(tmp_path / "restored.sqlite3")
    other.restore_snapshot(data)
    assert other.get_run_label("run-cu").set_id == "bo-cu"
    assert other.get_set_detail("bo-cu").origin_url == "http://127.0.0.1/bo.json"
    # An old snapshot without labels/details restores with both empty.
    other.restore_snapshot({"schema_version": 1, "sets": [], "runs": []})
    assert other.list_run_labels() == []
    assert other.get_set_detail("bo-cu") is None
    other.close()


def test_store_survives_reopen_with_data(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k1", axes=AXES_80, axes_counts=_counts(AXES_80))
    store.close()
    reopened = bs.BenchStore(path)
    assert reopened.get_run("k1").overall == 80.0
    assert reopened.get_set("kite-gate-v1").task_count == 12
    reopened.close()
    assert Path(str(path) + "-wal").exists() or True  # WAL file may or may not linger


# ------------------------------------------------------------------ gate_set
def test_record_kite_run_defaults_to_gate_v1(store):
    _kite_set(store)
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert run.gate_set == "gate-v1"
    assert run.to_dict()["gate_set"] == "gate-v1"


def test_record_kite_run_networked_gate_none(store):
    """A networked run (gate_set=None) is stored as such — it never joins
    an official overall, like cli.py stamps gate_set=None for allowlist runs."""
    _kite_set(store)
    run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                           9, 12, run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60), gate_set=None)
    assert run.gate_set is None


def test_record_run_gate_validation(store):
    _kite_set(store)
    with pytest.raises(ValueError, match="gate_set"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         run_id="x", axes=AXES_60, axes_counts=_counts(AXES_60), gate_set="   ")
    with pytest.raises(ValueError, match="gate_set"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         run_id="x", axes=AXES_60, axes_counts=_counts(AXES_60), gate_set=123)


def test_record_external_run_gate_is_always_none(store):
    """A gate set is meaningless for an external run — even an explicit
    gate-v1 is stored as None, like the API's external history rows."""
    _ext_set(store)
    run = store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                           30, 40, run_id="e1", gate_set="gate-v1")
    assert run.gate_set is None
    assert run.to_dict()["gate_set"] is None


def test_summary_official_only_counts_gate_v1_runs(store):
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k2", axes=AXES_60, axes_counts=_counts(AXES_60))
    # A networked run (gate None) + a run of another gate set: both are
    # counted in excluded_runs, never averaged in.
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k3", axes=AXES_80, axes_counts=_counts(AXES_80), gate_set=None)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k4", axes=AXES_80, axes_counts=_counts(AXES_80), gate_set="gate-v2")
    official = store.summary_for_set("kite-gate-v1")["official"]
    assert official["official"] is False  # only 2 gate-v1 runs < 3
    assert official["runs"] == 2
    assert official["excluded_runs"] == 2
    assert official["overall"] == 60.0
    # A third gate-v1 run makes it official — the other two stay excluded.
    store.record_run("kite-gate-v1", "2026-11-30", "kaggle-han", 1, 2,
                     run_id="k5", axes=AXES_60, axes_counts=_counts(AXES_60))
    official = store.summary_for_set("kite-gate-v1")["official"]
    assert official["official"] is True
    assert official["runs"] == 3 and official["excluded_runs"] == 2
    assert official["overall"] == 60.0


def test_summary_official_excludes_other_criteria_version(store):
    _kite_set(store)
    for run_id in ("k1", "k2"):
        store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                         run_id=run_id, axes=AXES_60, axes_counts=_counts(AXES_60))
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 1, 2,
                     run_id="k3", axes=AXES_80, criteria_version="v1")
    official = store.summary_for_set("kite-gate-v1")["official"]
    assert official["official"] is False
    assert official["runs"] == 2 and official["excluded_runs"] == 1
    assert official["overall"] == 60.0


def test_snapshot_restore_keeps_gate_set(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k1", axes=AXES_60, axes_counts=_counts(AXES_60))
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k2", axes=AXES_80, axes_counts=_counts(AXES_80), gate_set=None)
    data = store.snapshot()
    store.close()
    other = bs.BenchStore(tmp_path / "restored.sqlite3")
    other.restore_snapshot(data)
    assert other.get_run("k1").gate_set == "gate-v1"
    assert other.get_run("k2").gate_set is None
    other.close()


def test_restore_snapshot_old_run_without_gate_defaults_to_gate_v1(store):
    """A snapshot written before gate tracking (no gate_set key) restores
    a Kite run as a gate-v1 run, so its official summary is unchanged."""
    _kite_set(store)
    data = {"schema_version": 1,
            "sets": [store.get_set("kite-gate-v1").to_dict()],
            "runs": [{"id": "k1", "set_id": "kite-gate-v1", "ran_at": "2026-11-29",
                      "worker": "kaggle-han", "correct": 9, "total": 12, "pct": 75.0,
                      "axes": AXES_60, "overall": 60.0, "level": 4,
                      "criteria_version": "v1"}]}
    store.restore_snapshot(data)
    assert store.get_run("k1").gate_set == "gate-v1"


def test_restore_snapshot_rejects_external_run_with_gate(store):
    _ext_set(store)
    with pytest.raises(ValueError, match="bộ ngoài"):
        store.restore_snapshot({"schema_version": 1,
                                "sets": [_ext_set(store).to_dict()],
                                "runs": [{"id": "x", "set_id": "terminal-bench",
                                          "ran_at": "2026-11-29", "worker": "kaggle-han",
                                          "correct": 1, "total": 2, "pct": 50.0,
                                          "axes": None, "overall": None, "level": None,
                                          "criteria_version": "v1", "gate_set": "gate-v1"}]})


def test_migrate_adds_gate_column_to_file_without_it(tmp_path):
    """A store file written by the pre-gate schema (no gate_set column)
    opens fine: migrate() adds the column, old runs read back with
    gate_set None, and new runs record their gate."""
    import sqlite3
    path = tmp_path / "bench-store.sqlite3"
    old_schema = bs._SCHEMA.replace("    gate_set TEXT,\n", "")
    assert "gate_set" not in old_schema
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("INSERT INTO bench_sets (id, name, kind, task_count, source, added_at,"
                 " created_ts) VALUES ('kite-gate-v1', 'Kite gate v1', 'kite', 12, '',"
                 " '2026-11-29', 0)")
    conn.execute("INSERT INTO bench_runs (id, set_id, ran_at, worker, correct, total,"
                 " pct, axes_json, overall, level, criteria_version, created_ts)"
                 " VALUES ('k-old', 'kite-gate-v1', '2026-11-29', 'kaggle-han', 9, 12,"
                 " 75.0, NULL, NULL, NULL, 'v1', 0)")
    conn.commit()
    conn.close()
    store = bs.BenchStore(path)  # migrate() adds the column
    assert store.get_run("k-old").gate_set is None  # unknown gate: never official
    assert store.summary_for_set("kite-gate-v1")["official"]["runs"] == 0
    run = store.record_run("kite-gate-v1", "2026-11-30", "kaggle-han", 9, 12,
                           run_id="k-new", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert run.gate_set == "gate-v1"
    store.close()
    reopened = bs.BenchStore(path)
    assert reopened.get_run("k-new").gate_set == "gate-v1"
    reopened.close()


def test_migrate_v1_file_gains_counts_column_and_keeps_v1_numbers(tmp_path):
    """A schema-v1 store file (no axes_counts_json) migrates in place:
    the column is added, the v1 run keeps its exact numbers with counts
    None, and a new v2 run records counts."""
    import json
    import sqlite3
    path = tmp_path / "bench-store.sqlite3"
    old_schema = bs._SCHEMA.replace("    axes_counts_json TEXT,\n", "")
    assert "axes_counts_json" not in old_schema
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("PRAGMA user_version=1")
    conn.execute("INSERT INTO bench_sets (id, name, kind, task_count, source, added_at,"
                 " created_ts) VALUES ('kite-gate-v1', 'Kite gate v1', 'kite', 12, '',"
                 " '2026-11-29', 0)")
    conn.execute("INSERT INTO bench_runs (id, set_id, ran_at, worker, correct, total,"
                 " pct, axes_json, overall, level, criteria_version, gate_set, created_ts)"
                 " VALUES ('k-v1', 'kite-gate-v1', '2026-11-29', 'kaggle-han', 9, 12,"
                 " 75.0, ?, 80.0, 5, 'v1', 'gate-v1', 0)",
                 (json.dumps(AXES_80),))
    conn.commit()
    conn.close()
    store = bs.BenchStore(path)
    assert store.migrate() == 3
    old = store.get_run("k-v1")
    assert old.overall == 80.0 and old.level == 5 and old.axes == AXES_80
    assert old.axes_counts is None and old.criteria_version == "v1"
    new = store.record_run("kite-gate-v1", "2026-11-30", "kaggle-han", 9, 12,
                           run_id="k-v2", axes=AXES_60, axes_counts=_counts(AXES_60))
    assert new.axes_counts == _counts(AXES_60)
    # The v1 run never joins the v2 official.
    official = store.summary_for_set("kite-gate-v1")["official"]
    assert official["runs"] == 1 and official["excluded_runs"] == 1
    store.close()


# ------------------------------------------------------------------ version gate
def test_record_run_rejects_unknown_criteria_versions(store):
    """Only "v1"/"v2" (exact spelling) are versions: "V2"/"v9"/blank/
    padded/non-string are refused, never recorded as v2 without counts
    (b5-review R10)."""
    _kite_set(store)
    for bad in ("V2", "v9", "", " v2", "v2 ", None, 2):
        with pytest.raises(ValueError, match="criteria_version"):
            store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                             9, 12, run_id=f"k-bad-{bad!r}", axes=AXES_80,
                             criteria_version=bad)
    assert store.list_runs() == []


def test_stored_unknown_version_run_is_refused_on_read(tmp_path):
    """A run row written around the gate (raw SQL, criteria_version
    "v9") is refused when read back — never presented as a v2 score.
    A scored v2 row without counts is refused the same way."""
    import json
    import sqlite3

    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _kite_set(store)
    store.close()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO bench_runs (id, set_id, ran_at, worker, correct, total,"
        " pct, axes_json, axes_counts_json, overall, level, criteria_version,"
        " gate_set, created_ts) VALUES ('k-v9', 'kite-gate-v1', '2026-11-29',"
        " 'kaggle-han', 9, 12, 75.0, ?, NULL, 80.0, 5, 'v9', 'gate-v1', 0)",
        (json.dumps(AXES_80),))
    conn.execute(
        "INSERT INTO bench_runs (id, set_id, ran_at, worker, correct, total,"
        " pct, axes_json, axes_counts_json, overall, level, criteria_version,"
        " gate_set, created_ts) VALUES ('k-v2-nocounts', 'kite-gate-v1',"
        " '2026-11-29', 'kaggle-han', 9, 12, 75.0, ?, NULL, 80.0, 5, 'v2',"
        " 'gate-v1', 0)",
        (json.dumps(AXES_80),))
    conn.commit()
    conn.close()
    reopened = bs.BenchStore(path)
    with pytest.raises(ValueError, match="criteria_version"):
        reopened.get_run("k-v9")
    with pytest.raises(ValueError, match="axes_counts"):
        reopened.get_run("k-v2-nocounts")
    reopened.close()


def test_restore_snapshot_rejects_unknown_and_missing_versions(store):
    """A snapshot run's version faces the whitelist: unknown is
    refused, and a schema>=2 snapshot missing the version is refused
    (missing is never read as the current version). Only a schema-v1
    snapshot may omit it — its runs restore as v1."""
    _kite_set(store)
    store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han", 9, 12,
                     run_id="k-keep", axes=AXES_80, axes_counts=_counts(AXES_80))
    base_run = {"id": "k1", "set_id": "kite-gate-v1", "ran_at": "2026-11-29",
                "worker": "kaggle-han", "correct": 9, "total": 12, "pct": 75.0,
                "axes": AXES_60, "axes_counts": _counts(AXES_60),
                "overall": 60.0, "level": 4, "gate_set": "gate-v1"}
    sets = [store.get_set("kite-gate-v1").to_dict()]
    for schema, run in ((2, {**base_run, "criteria_version": "V2"}),
                        (2, dict(base_run)),
                        (3, {**base_run, "criteria_version": "v9"})):
        with pytest.raises(ValueError, match="criteria_version"):
            store.restore_snapshot({"schema_version": schema, "sets": sets,
                                    "runs": [run]})
        # All-or-nothing: the refused restore left the old data intact.
        assert store.get_run("k-keep") is not None
    store.restore_snapshot({"schema_version": 1, "sets": sets,
                            "runs": [{**base_run, "axes_counts": None}]})
    restored = store.get_run("k1")
    assert restored.criteria_version == "v1" and restored.axes_counts is None


# ------------------------------------------------- axis declaration / pending
_DECLARATION = {"axis": "Suy luận", "par_seconds": None,
                "cost_budget_gpu_minutes": None, "cost_budget_usd": None,
                "expected_files": [], "lesson_ref": None,
                "agent_timeout": 360.0, "test_timeout": 60.0}
_PENDING_ITEM = {"instance_id": "sample__calc-1", "repo": "sample/calc",
                 "base_commit": "abc1234", "problem_statement": "Add median."}


def test_set_detail_keeps_axis_declaration_and_pending_items(store):
    """A pending set's detail stores the import-time axis declaration
    and its not-yet-imported instances; completing it replaces the
    status/task ids and clears the pending items while the stored
    declaration stays as the record of what was applied."""
    _ext_set(store, set_id="swe-cho")
    detail = store.set_set_detail(
        "swe-cho", format="json", origin_type="file", origin_filename="swe.json",
        status="pending_checkout", note="chờ checkout",
        skipped=[{"task_id": "sample__calc-1", "reason": "chưa có repo_checkout"}],
        created_at="2026-12-02 05:30", axis_declaration=_DECLARATION,
        pending_items=[_PENDING_ITEM])
    assert detail.axis_declaration == _DECLARATION
    assert list(detail.pending_items) == [_PENDING_ITEM]
    assert detail.to_dict()["axis_declaration"]["axis"] == "Suy luận"
    assert detail.to_dict()["pending_items"][0]["instance_id"] == "sample__calc-1"
    # First write still wins for set_set_detail.
    again = store.set_set_detail("swe-cho", status="ready", axis_declaration={})
    assert again == detail
    done = store.update_set_detail(
        "swe-cho", status="ready", note="", task_ids=["sample__calc-1"],
        skipped=[], pending_items=[])
    assert done.status == "ready" and done.task_ids == ("sample__calc-1",)
    assert done.pending_items == ()
    assert done.axis_declaration == _DECLARATION  # kept as the applied record
    with pytest.raises(ValueError, match="chưa có chi tiết"):
        store.update_set_detail("khong-co", status="ready")
    with pytest.raises(ValueError, match="axis_declaration"):
        store.update_set_detail("swe-cho", axis_declaration="Suy luận")
    with pytest.raises(ValueError, match="pending_items"):
        store.update_set_detail("swe-cho", pending_items=["sample__calc-1"])


def test_snapshot_restore_keeps_declaration_and_pending_items(tmp_path):
    path = tmp_path / "bench-store.sqlite3"
    store = bs.BenchStore(path)
    _ext_set(store, set_id="swe-cho")
    store.set_set_detail("swe-cho", format="json", status="pending_checkout",
                         axis_declaration=_DECLARATION,
                         pending_items=[_PENDING_ITEM],
                         created_at="2026-12-02 05:30")
    data = store.snapshot()
    assert data["schema_version"] == 3
    store.close()
    other = bs.BenchStore(tmp_path / "restored.sqlite3")
    other.restore_snapshot(data)
    detail = other.get_set_detail("swe-cho")
    assert detail.axis_declaration == _DECLARATION
    assert list(detail.pending_items) == [_PENDING_ITEM]
    # A pre-v3 snapshot detail (no declaration/pending keys) restores
    # with both empty.
    legacy = {"schema_version": 2, "sets": data["sets"], "runs": [],
              "labels": [], "set_details": [{
                  "set_id": "swe-cho", "format": "json", "origin_type": "file",
                  "origin_url": "", "origin_filename": "swe.json",
                  "status": "ready", "note": "", "task_ids": ["a"],
                  "skipped": [], "created_at": "2026-12-02 05:30"}]}
    other.restore_snapshot(legacy)
    detail = other.get_set_detail("swe-cho")
    assert detail.axis_declaration == {} and detail.pending_items == ()
    other.close()


def test_migrate_v2_file_gains_detail_columns(tmp_path):
    """A schema-v2 store file (no axis_declaration/pending_items
    columns) migrates in place: the columns are added, existing
    details read back with empty declaration/pending, and new
    declarations record."""
    import sqlite3

    path = tmp_path / "bench-store.sqlite3"
    old_schema = bs._SCHEMA.replace(
        ",\n    axis_declaration_json TEXT NOT NULL DEFAULT '{}',"
        "\n    pending_items_json TEXT NOT NULL DEFAULT '[]'", "")
    assert "axis_declaration_json" not in old_schema
    conn = sqlite3.connect(path)
    conn.executescript(old_schema)
    conn.execute("PRAGMA user_version=2")
    conn.execute("INSERT INTO bench_sets (id, name, kind, task_count, source,"
                 " added_at, created_ts) VALUES ('bo-cu', 'Bộ cũ', 'external',"
                 " 1, '', '2026-12-02', 0)")
    conn.execute("INSERT INTO bench_set_details (set_id, format, origin_type,"
                 " origin_url, origin_filename, status, note, task_ids_json,"
                 " skipped_json, created_at) VALUES ('bo-cu', 'json', 'file',"
                 " '', 'bo.json', 'ready', '', '[\"a\"]', '[]',"
                 " '2026-12-02 05:30')")
    conn.commit()
    conn.close()
    store = bs.BenchStore(path)
    assert store.migrate() == 3
    detail = store.get_set_detail("bo-cu")
    assert detail.task_ids == ("a",)
    assert detail.axis_declaration == {} and detail.pending_items == ()
    updated = store.update_set_detail("bo-cu", axis_declaration=_DECLARATION)
    assert updated.axis_declaration == _DECLARATION
    store.close()
