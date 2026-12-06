"""Bench criteria v2: pass-rate axes, the 3-task data threshold, overall
over the axes that have data, rounding at the boundary, Dreyfus lookup on
the exact thresholds, official overall, version separation."""

from __future__ import annotations

import pytest

from poc.kaggle_worker import bench_criteria as bc


def _axes(value: float) -> dict[str, float]:
    return {axis: value for axis in bc.AXES}


def _run(overall: float | None, version: str = bc.CRITERIA_VERSION) -> dict:
    return {"criteria_version": version, "overall": overall}


# ---------------------------------------------------------------- rounding
def test_round_score_is_half_up_not_bankers():
    # Python's round() is banker's: round(19.95, 1) == 19.9. v1 freezes half-up.
    assert bc.round_score(19.95) == 20.0
    assert bc.round_score(19.94) == 19.9
    assert bc.round_score(59.95) == 60.0
    assert bc.round_score(0.05) == 0.1


def test_round_score_rejects_non_numbers():
    for bad in (None, True, float("nan"), float("inf"), "80"):
        with pytest.raises(ValueError):
            bc.round_score(bad)


# ---------------------------------------------------------------- axis score
def test_axis_score_means_tasks_and_skips_none():
    assert bc.axis_score([80, 90]) == 85.0
    assert bc.axis_score([80, None, 90]) == 85.0
    assert bc.axis_score([]) is None
    assert bc.axis_score([None]) is None


def test_axis_score_rejects_out_of_range():
    with pytest.raises(ValueError):
        bc.axis_score([101])
    with pytest.raises(ValueError):
        bc.axis_score([-1])


# ---------------------------------------------------------------- run overall
def test_run_overall_is_unweighted_mean_of_eight():
    scores = _axes(80.0)
    scores["Coding"] = 40.0  # (40 + 7*80) / 8 = 75.0
    assert bc.run_overall(scores) == 75.0


def test_run_overall_rounds_before_level_lookup():
    # Mean 19.95 -> rounded 20.0 -> L2, not L1.
    scores = _axes(19.95)
    assert bc.run_overall(scores) == 20.0
    assert bc.level_for(bc.run_overall(scores)).number == 2


def test_run_overall_averages_axes_with_data_only():
    # v2: a missing/None axis is left out of the mean, not fatal.
    scores = _axes(80.0)
    del scores["Trí nhớ"]
    assert bc.run_overall(scores) == 80.0
    assert bc.overall_axes_count(scores) == 7
    scores = _axes(80.0)
    scores["Trí nhớ"] = None
    scores["Coding"] = 40.0  # (40 + 6*80) / 7 = 74.285.. -> 74.3
    assert bc.run_overall(scores) == 74.3
    assert bc.overall_axes_count(scores) == 7
    # No axis with data at all -> no overall.
    assert bc.run_overall({axis: None for axis in bc.AXES}) is None
    assert bc.run_overall({}) is None


def test_overall_80_60_is_70_and_insufficient_axes_do_not_move_it():
    # V5-9c regression lock (chuẩn v2 §7.2), with the standard's own
    # numbers: axes at 80 and 60 average to exactly 70 over 2 axes, and
    # adding axes below the 3-task floor (2/2 passed, 0/1 passed) must
    # not move the total — "chưa đủ dữ liệu" is excluded from the mean,
    # never averaged in as 100 or 0.
    record = bc.build_run_result(
        axis_counts={"Coding": {"passed": 4, "total": 5},
                     "Suy luận": {"passed": 3, "total": 5}},
        system_config={"worker": "w", "model": "m"})
    assert record["axes"]["Coding"] == 80.0
    assert record["axes"]["Suy luận"] == 60.0
    assert record["overall"] == 70.0 and record["overall_axes"] == 2
    assert record["level"]["level"] == 4
    with_thin = bc.build_run_result(
        axis_counts={"Coding": {"passed": 4, "total": 5},
                     "Suy luận": {"passed": 3, "total": 5},
                     "Trí nhớ": {"passed": 2, "total": 2},
                     "Tốc độ": {"passed": 0, "total": 1}},
        system_config={"worker": "w", "model": "m"})
    assert with_thin["overall"] == 70.0 and with_thin["overall_axes"] == 2
    assert with_thin["axes"]["Trí nhớ"] is None
    assert with_thin["axes_status"]["Trí nhớ"] == "insufficient"
    assert with_thin["axes"]["Tốc độ"] is None
    assert with_thin["axes_status"]["Tốc độ"] == "insufficient"


# ---------------------------------------------------------------- v2 pass rates
def test_axis_score_from_counts_is_pass_ratio_with_three_task_floor():
    assert bc.axis_score_from_counts(3, 3) == 100.0
    assert bc.axis_score_from_counts(2, 3) == 66.7
    assert bc.axis_score_from_counts(0, 5) == 0.0
    # Fewer than 3 tasks: "chưa đủ dữ liệu" (None), never 0.
    assert bc.axis_score_from_counts(2, 2) is None
    assert bc.axis_score_from_counts(0, 1) is None
    assert bc.axis_score_from_counts(0, 0) is None
    assert bc.axis_status(0) == "no_tasks"
    assert bc.axis_status(2) == "insufficient"
    assert bc.axis_status(3) == "ok"
    with pytest.raises(ValueError):
        bc.axis_score_from_counts(4, 3)


def test_scores_from_counts_derives_axes_status_and_counts():
    axes, counts, status = bc.scores_from_counts({
        "Coding": {"passed": 3, "total": 4},
        "Tốc độ": {"passed": 1, "total": 2},
    })
    assert axes["Coding"] == 75.0 and status["Coding"] == "ok"
    assert axes["Tốc độ"] is None and status["Tốc độ"] == "insufficient"
    assert axes["Trí nhớ"] is None and status["Trí nhớ"] == "no_tasks"
    assert counts["Trí nhớ"] == {"passed": 0, "total": 0}
    assert bc.overall_axes_count(axes) == 1
    with pytest.raises(ValueError):
        bc.scores_from_counts({"Không phải trục": {"passed": 1, "total": 3}})


def test_task_counts_as_passed_per_axis_rules():
    assert bc.task_counts_as_passed("Coding", True) is True
    assert bc.task_counts_as_passed("Coding", False) is False
    # Tốc độ: checker + within par; unmeasured time cannot pass.
    assert bc.task_counts_as_passed("Tốc độ", True, wall_seconds=90, par_seconds=120) is True
    assert bc.task_counts_as_passed("Tốc độ", True, wall_seconds=121, par_seconds=120) is False
    assert bc.task_counts_as_passed("Tốc độ", True, par_seconds=120) is False
    # Chi phí: checker + actual GPU minutes within the declared budget.
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=2.0,
                                    cost_budget_gpu_minutes=3.0) is True
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=3.1,
                                    cost_budget_gpu_minutes=3.0) is False
    assert bc.task_counts_as_passed("Chi phí", True, cost_budget_gpu_minutes=3.0) is False
    # Ổn định: checker + no infrastructure hit.
    assert bc.task_counts_as_passed("Ổn định", True, infra_hit=False) is True
    assert bc.task_counts_as_passed("Ổn định", True, infra_hit=True) is False
    with pytest.raises(ValueError):
        bc.task_counts_as_passed("Nhanh", True)


def test_cost_axis_usd_budget_for_paid_workers():
    # A paid (relay) worker reports USD from the spend ledger, no GPU
    # minutes: a USD-budget task passes on its USD measurement alone.
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.30,
                                    cost_budget_usd=0.50) is True
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.50,
                                    cost_budget_usd=0.50) is True
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.51,
                                    cost_budget_usd=0.50) is False
    # No measurement at all: cannot prove within budget -> fail, and the
    # detail names the missing measurement instead of inventing a cost.
    assert bc.task_counts_as_passed("Chi phí", True, cost_budget_usd=0.50) is False
    detail = bc.cost_axis_detail(cost_budget_usd=0.50)
    assert detail == {"passed": False, "graded_bases": [],
                      "missing_measurements": ["usd"],
                      "invalid_measurements": [], "invalid_budgets": []}
    # Checker fail fails even with the spend inside budget.
    assert bc.task_counts_as_passed("Chi phí", False, cost_usd=0.10,
                                    cost_budget_usd=0.50) is False
    # A USD measurement cannot grade a GPU-minutes budget (and vice versa):
    # the declared budget stays ungraded, so the task fails.
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.10,
                                    cost_budget_gpu_minutes=3.0) is False
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=1.0,
                                    cost_budget_usd=0.50) is False
    # A measured $0 (free relay worker) is a real measurement.
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.0,
                                    cost_budget_usd=0.50) is True


def test_cost_axis_both_budgets_must_hold_when_both_measured():
    both = {"cost_budget_gpu_minutes": 3.0, "cost_budget_usd": 0.50}
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=2.0,
                                    cost_usd=0.30, **both) is True
    # Either measured budget over the line fails the task.
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=3.1,
                                    cost_usd=0.30, **both) is False
    assert bc.task_counts_as_passed("Chi phí", True, cost_gpu_minutes=2.0,
                                    cost_usd=0.60, **both) is False
    detail = bc.cost_axis_detail(cost_gpu_minutes=2.0, cost_usd=0.60, **both)
    assert detail == {"passed": False, "graded_bases": ["gpu_minutes", "usd"],
                      "missing_measurements": [],
                      "invalid_measurements": [], "invalid_budgets": []}
    # Only one basis measured (paid worker, no GPU time): that budget is
    # graded, the unmeasured one is recorded as missing, not failed.
    assert bc.task_counts_as_passed("Chi phí", True, cost_usd=0.30, **both) is True
    detail = bc.cost_axis_detail(cost_usd=0.30, **both)
    assert detail == {"passed": True, "graded_bases": ["usd"],
                      "missing_measurements": ["gpu_minutes"],
                      "invalid_measurements": [], "invalid_budgets": []}
    # Garbage cost numbers fail the task and are recorded as invalid --
    # never a pass, and never an exception that would crash the stamp
    # (b5-review R8: an infinite spend line used to kill write_bench_criteria).
    for garbage in (-0.1, "0.3", True, float("inf"), float("nan")):
        detail = bc.cost_axis_detail(cost_usd=garbage, cost_budget_usd=0.50)
        assert detail["passed"] is False, garbage
        assert detail["graded_bases"] == []
        assert detail["invalid_measurements"] == ["usd"]
        assert detail["missing_measurements"] == ["usd"]
    # A broken budget declaration fails too: no measurement can prove it
    # stayed within a budget that is not a finite number.
    detail = bc.cost_axis_detail(cost_usd=0.30, cost_budget_usd=float("inf"))
    assert detail["passed"] is False and detail["invalid_budgets"] == ["usd"]


def test_overall_69_8_is_level_4():
    # The unified standard's worked example: 69.8% -> Dreyfus L4.
    record = bc.build_run_result(
        axis_counts={"Coding": {"passed": 698, "total": 1000}},
        system_config={"worker": "w", "model": "m"})
    assert record["axes"]["Coding"] == 69.8
    assert record["overall"] == 69.8
    assert record["overall_axes"] == 1
    assert record["level"]["level"] == 4
    assert record["axes_status"]["Coding"] == "ok"
    assert record["axes_status"]["Trí nhớ"] == "no_tasks"


# ---------------------------------------------------------------- Dreyfus
@pytest.mark.parametrize("score,number", [
    (0, 1), (19.9, 1), (20, 2), (20.0, 2), (39.9, 2), (40, 3),
    (59.9, 3), (60, 4), (79.9, 4), (80, 5), (99.9, 5), (100, 5),
])
def test_level_for_on_exact_boundaries(score, number):
    level = bc.level_for(score)
    assert level.number == number


def test_level_names_are_bilingual_and_match_contract():
    assert [(lv.name_en, lv.name_vi) for lv in bc.LEVELS] == [
        ("Novice", "Mới bắt đầu"),
        ("Advanced Beginner", "Mới có kinh nghiệm"),
        ("Competent", "Vững việc"),
        ("Proficient", "Thành thạo"),
        ("Expert", "Chuyên gia"),
    ]


def test_level_for_none_is_none_and_rejects_out_of_range():
    assert bc.level_for(None) is None
    with pytest.raises(ValueError):
        bc.level_for(100.1)
    with pytest.raises(ValueError):
        bc.level_for(-0.1)


def test_level_i18n_keys():
    assert bc.level_i18n_key(2) == "bench.level.2.name"
    assert bc.level_i18n_key(2, "desc") == "bench.level.2.desc"
    assert bc.LEVELS[1].i18n_name_key == "bench.level.2.name"
    with pytest.raises(ValueError):
        bc.level_i18n_key(6)
    with pytest.raises(ValueError):
        bc.level_i18n_key(1, "title")


# ---------------------------------------------------------------- official overall
def test_official_overall_needs_three_runs():
    two = bc.official_overall([_run(80.0), _run(82.0)])
    assert two["overall"] == 81.0
    assert two["official"] is False
    assert two["runs"] == 2
    three = bc.official_overall([_run(80.0), _run(82.0), _run(81.0)])
    assert three["overall"] == 81.0
    assert three["official"] is True
    assert three["runs"] == 3


def test_official_overall_rounds_then_looks_up_level():
    # Mean of 19.9, 20.0, 20.0 = 19.966.. -> 20.0 -> L2.
    summary = bc.official_overall([_run(19.9), _run(20.0), _run(20.0)])
    assert summary["overall"] == 20.0
    assert summary["level"]["level"] == 2
    assert summary["official"] is True


def test_official_overall_empty():
    summary = bc.official_overall([])
    assert summary["overall"] is None
    assert summary["official"] is False
    assert summary["level"] is None
    assert summary["level_unstable"] is False


def test_level_unstable_when_runs_straddle_a_threshold():
    stable = bc.official_overall([_run(81.0), _run(82.0), _run(83.0)])
    assert stable["level_unstable"] is False
    straddling = bc.official_overall([_run(79.9), _run(80.0), _run(80.1)])
    assert straddling["level_unstable"] is True
    # Same level on both sides of the mean is not enough: one run in L4 is enough.
    assert bc.official_overall([_run(80.0), _run(80.0), _run(79.9)])["level_unstable"] is True


def test_runs_of_another_version_are_never_averaged_in():
    # A v1 run never mixes into the v2 official (and vice versa).
    summary = bc.official_overall([_run(80.0), _run(82.0), _run(100.0, version="v1")])
    assert summary["overall"] == 81.0
    assert summary["runs"] == 2
    assert summary["excluded_runs"] == 1
    assert summary["official"] is False  # only 2 runs of the current version


def test_runs_of_another_gate_set_are_never_averaged_in():
    runs = [{**_run(80.0), "gate_set": "gate-v1"},
            {**_run(82.0), "gate_set": "gate-v1"},
            {**_run(100.0), "gate_set": "gate-v2"}]
    summary = bc.official_overall(runs, gate_set="gate-v1")
    assert summary["overall"] == 81.0
    assert summary["runs"] == 2
    assert summary["excluded_runs"] == 1
    annotated, _ = bc.annotate_runs(runs, gate_set="gate-v1")
    assert annotated[2]["level_unstable"] is None


def test_runs_with_no_overall_do_not_count():
    summary = bc.official_overall([_run(80.0), _run(82.0), _run(None)])
    assert summary["overall"] == 81.0
    assert summary["runs"] == 2
    assert summary["official"] is False


def test_official_missing_version_or_gate_never_matches():
    """Exact-match scope (b5-review R9, root fix): a run with no
    ``criteria_version`` -- or, when a gate set is named, no
    ``gate_set`` / another gate / an unknown version spelling -- is
    excluded, never averaged in by default. The old
    ``run.get(key, wanted)`` default counted every keyless record as
    belonging to the set under review."""
    good = [{**_run(80.0), "gate_set": "gate-v1"},
            {**_run(82.0), "gate_set": "gate-v1"},
            {**_run(81.0), "gate_set": "gate-v1"}]
    keyless = [{"overall": 100.0, "gate_set": "gate-v1"},          # no version
                {"criteria_version": "v2", "overall": 100.0},      # no gate
                {**_run(100.0), "gate_set": None},                 # gate None
                {**_run(100.0), "gate_set": "gate-v2"},            # other gate
                {**_run(100.0, version="V2"), "gate_set": "gate-v1"},
                {**_run(100.0, version="v9"), "gate_set": "gate-v1"}]
    summary = bc.official_overall(good + keyless, gate_set="gate-v1")
    assert summary["overall"] == 81.0
    assert summary["runs"] == 3 and summary["official"] is True
    assert summary["excluded_runs"] == len(keyless)
    # Version exactness holds with no gate filter named either.
    summary = bc.official_overall([_run(80.0), {"overall": 100.0}])
    assert summary["overall"] == 80.0 and summary["runs"] == 1
    assert summary["excluded_runs"] == 1
    # annotate_runs shares the scope: keyless runs stay out of the
    # stability judgement (level_unstable None), good runs are stamped.
    annotated, _ = bc.annotate_runs(good + keyless, gate_set="gate-v1")
    assert all(r["level_unstable"] is False for r in annotated[:3])
    assert all(r["level_unstable"] is None for r in annotated[3:])


def test_official_broken_overall_is_excluded_not_fatal():
    """A matching run whose overall is not a finite score in [0, 100]
    (a fabricated 150, a string, inf) -- or an entry that is not a run
    record at all -- is excluded, never averaged and never a crash:
    records reach the summary from stamps on disk."""
    runs = [{**_run(80.0), "gate_set": "gate-v1"},
            {**_run(150.0), "gate_set": "gate-v1"},
            {**_run("80"), "gate_set": "gate-v1"},
            {**_run(float("inf")), "gate_set": "gate-v1"},
            "not-a-record"]
    summary = bc.official_overall(runs, gate_set="gate-v1")
    assert summary["overall"] == 80.0 and summary["runs"] == 1
    assert summary["excluded_runs"] == 4
    annotated, _ = bc.annotate_runs(runs, gate_set="gate-v1")
    assert len(annotated) == 4  # the non-record entry carries nothing to stamp
    assert annotated[0]["level_unstable"] is False
    assert all(r["level_unstable"] is None for r in annotated[1:])


def test_write_bench_criteria_previous_keyless_stamps_stay_out_of_official(tmp_path):
    """Direct caller check (cli ``previous``): previous stamps read
    from disk that lack ``criteria_version`` -- or carry a fabricated
    overall of 150 under v2/gate-v1 -- neither crash the stamp writer
    nor join the official summary it writes; the new run stamps
    normally and alone feeds the official."""
    import json

    from poc.kaggle_worker.cli import write_bench_criteria

    state = tmp_path / "state"
    previous = state / "bench" / "prev"
    previous.mkdir(parents=True)
    (previous / "results.json").write_text(json.dumps({
        "started": "2026-12-01 09:00", "label": "prev",
        "models": {"qwen3.6": {"v1": []}},
        "criteria": {"runs": [
            # Real stamp shape (run_id present) but the version key is gone.
            {"run_id": "prev-noversion", "gate_set": "gate-v1", "overall": 100.0,
             "system_config": {"model": "qwen3.6"}},
            {"run_id": "prev-fake150", "criteria_version": "v2",
             "gate_set": "gate-v1", "overall": 150.0,
             "system_config": {"model": "qwen3.6"}},
        ]}}), encoding="utf-8")
    out = state / "bench" / "run-new"
    out.mkdir(parents=True)
    results = {"started": "2026-12-02 09:00", "models": {"qwen3.6": {"v1": [
        {"id": f"c{i}", "kind": "code", "axis": "Coding", "passed": True}
        for i in (1, 2, 3)]}}}
    criteria = write_bench_criteria(results, out, state_dir=state,
                                    network={"mode": "offline", "hosts": []},
                                    gate_set="gate-v1")
    record = criteria["runs"][0]
    assert record["criteria_version"] == "v2" and record["overall"] == 100.0
    assert record["level_unstable"] is False  # the new run is in scope
    assert criteria["official"]["runs"] == 1  # only the new run counts
    assert criteria["official"]["overall"] == 100.0
    assert criteria["official"]["excluded_runs"] == 2
    assert criteria["official"]["official"] is False


# ---------------------------------------------------------------- stamp + record
def test_make_run_stamp_offline_by_default():
    stamp = bc.make_run_stamp(system_config={"worker": "kaggle-han", "model": "qwen3.6",
                                             "harness": "bench.py", "harness2": "harness2.py"})
    assert stamp["criteria_version"] == "v2"
    assert stamp["system_config"]["model"] == "qwen3.6"
    assert stamp["network"] == {"mode": "offline", "hosts": []}


def test_make_run_stamp_network_allowlist():
    stamp = bc.make_run_stamp(system_config={"worker": "w", "model": "m"},
                              network={"mode": "allowlist", "hosts": ["api.example.com"]})
    assert stamp["network"] == {"mode": "allowlist", "hosts": ["api.example.com"]}
    with pytest.raises(ValueError):
        bc.make_run_stamp(system_config={}, network={"mode": "bridge", "hosts": []})
    with pytest.raises(ValueError):
        bc.make_run_stamp(system_config=[], network=None)


def test_build_run_result_shape():
    counts = {axis: {"passed": 7, "total": 10} for axis in bc.AXES}
    record = bc.build_run_result(axis_counts=counts,
                                 system_config={"worker": "w", "model": "m"})
    assert record["criteria_version"] == "v2"
    assert record["gate_set"] == "gate-v1"
    assert record["overall"] == 70.0
    assert record["overall_axes"] == 8
    assert record["axes_counts"] == counts
    assert record["axes_status"] == {axis: "ok" for axis in bc.AXES}
    assert record["level"]["level"] == 4
    assert record["level"]["name_vi"] == "Thành thạo"
    assert record["level_unstable"] is None  # only meaningful across runs
    assert set(record["axes"]) == set(bc.AXES)
    assert record["network"]["mode"] == "offline"
    # Scores that disagree with their counts are refused, and a stamp
    # needs counts or scores -- never neither.
    with pytest.raises(ValueError):
        bc.build_run_result(axis_counts=counts, axis_scores=_axes(71.0),
                            system_config={"worker": "w", "model": "m"})
    with pytest.raises(ValueError):
        bc.build_run_result(system_config={"worker": "w", "model": "m"})


def test_annotate_runs_fills_unstable_flag():
    runs = [_run(79.9), _run(80.0), _run(80.1)]
    annotated, summary = bc.annotate_runs(runs)
    assert summary["level_unstable"] is True
    assert all(r["level_unstable"] is True for r in annotated)
    other = [_run(90.0, version="v1")]
    annotated, _ = bc.annotate_runs([_run(80.0), _run(81.0), _run(82.0), *other])
    assert annotated[-1]["level_unstable"] is None


def test_radar_data_keeps_axis_order_and_none():
    scores = _axes(50.0)
    scores["Trí nhớ"] = None
    radar = bc.radar_data(scores)
    assert [row["axis"] for row in radar] == list(bc.AXES)
    assert [row["key"] for row in radar] == [bc.AXIS_KEYS[a] for a in bc.AXES]
    assert radar[-1] == {"axis": "Trí nhớ", "key": "tri-nho", "score": None}
    assert radar[0]["score"] == 50.0


# ---------------------------------------------------------------- R1 exact totals
def test_run_overall_exact_half_up_at_level_boundaries():
    # b5-review R1: the float mean destroyed exact .x5 boundaries before
    # rounding and flipped Dreyfus levels. Each combo below is reachable
    # pass rates (42.3 = 11/26, 97.4 = 37/38, 62.2 = 23/37, 97.5 = 39/40).
    scores = {"Coding": 0.0, "Phân tích": 0.0, "Suy luận": 0.0,
              "Tốc độ": 42.3, "Đúng việc": 97.4, "Chi phí": 100.0}
    assert bc.run_overall(scores) == 40.0  # exact mean 39.95, not 39.9
    assert bc.level_for(bc.run_overall(scores)).number == 3
    scores = {"Coding": 0.0, "Phân tích": 0.0, "Suy luận": 62.2,
              "Tốc độ": 97.5, "Đúng việc": 100.0, "Chi phí": 100.0}
    assert bc.run_overall(scores) == 60.0  # exact mean 59.95, not 59.9
    assert bc.level_for(bc.run_overall(scores)).number == 4
    # (55.8 + 42.9) / 2 is 49.349999999999994 in float; exact is 49.35.
    assert bc.run_overall({"Coding": 55.8, "Suy luận": 42.9}) == 49.4
    # The counts path (what the run driver stamps) agrees.
    record = bc.build_run_result(
        axis_counts={"Coding": {"passed": 0, "total": 3},
                     "Phân tích": {"passed": 0, "total": 3},
                     "Suy luận": {"passed": 0, "total": 3},
                     "Tốc độ": {"passed": 11, "total": 26},
                     "Đúng việc": {"passed": 37, "total": 38},
                     "Chi phí": {"passed": 3, "total": 3}},
        system_config={"worker": "w", "model": "m"})
    assert record["overall"] == 40.0 and record["level"]["level"] == 3
    # The official mean is exact too.
    summary = bc.official_overall([_run(55.8), _run(42.9)])
    assert summary["overall"] == 49.4
    summary = bc.official_overall([_run(39.9), _run(40.0), _run(40.0)])
    assert summary["overall"] == 40.0 and summary["level"]["level"] == 3


def test_run_overall_two_axis_sweep_matches_decimal():
    # Every 2-axis pair of reachable pass rates (<= 30 tasks/axis) must
    # equal the exact Decimal mean of the two one-decimal scores.
    from decimal import Decimal, ROUND_HALF_UP
    from fractions import Fraction

    def exact(fr: Fraction) -> float:
        return float((Decimal(fr.numerator) / Decimal(fr.denominator))
                     .quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

    reachable = sorted({bc.axis_score_from_counts(p, t)
                        for t in range(3, 31) for p in range(t + 1)})
    for a in reachable:
        for b in reachable:
            want = exact(Fraction(int(round(a * 10)) + int(round(b * 10)), 20))
            assert bc.run_overall({"Coding": a, "Suy luận": b}) == want, (a, b)


def test_axis_score_from_counts_matches_decimal():
    from decimal import Decimal, ROUND_HALF_UP
    for total in range(3, 120):
        for passed in range(total + 1):
            want = float((Decimal(100 * passed) / Decimal(total))
                         .quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
            assert bc.axis_score_from_counts(passed, total) == want, (passed, total)


# ---------------------------------------------------------------- broken measurements
def test_speed_broken_measurements_fail_without_crashing():
    # b5-review R8: negative/bool wall used to PASS, a string wall
    # crashed the stamp, an infinite par passed everything.
    for wall in (-5, True, "abc", float("inf"), float("nan")):
        assert bc.task_counts_as_passed(
            "Tốc độ", True, wall_seconds=wall, par_seconds=100) is False, wall
        detail = bc.speed_axis_detail(wall_seconds=wall, par_seconds=100)
        assert detail["passed"] is False
        assert detail["invalid_measurements"] == ["wall_seconds"]
    for par in (0, -1, True, "100", float("inf"), float("nan")):
        assert bc.task_counts_as_passed(
            "Tốc độ", True, wall_seconds=10, par_seconds=par) is False, par
        detail = bc.speed_axis_detail(wall_seconds=10, par_seconds=par)
        assert detail["invalid_measurements"] == ["par_seconds"]
    # Missing is not broken, but still cannot prove the par was met.
    detail = bc.speed_axis_detail(par_seconds=100)
    assert detail == {"passed": False, "invalid_measurements": [],
                      "missing_measurements": ["wall_seconds"]}
    assert bc.speed_axis_detail(wall_seconds=0, par_seconds=100)["passed"] is True


def test_cost_broken_measurements_fail_without_crashing():
    for garbage in (float("inf"), float("nan"), -1.0, "5", True):
        assert bc.task_counts_as_passed(
            "Chi phí", True, cost_gpu_minutes=garbage,
            cost_budget_gpu_minutes=5.0) is False, garbage
        assert bc.task_counts_as_passed(
            "Chi phí", True, cost_usd=garbage,
            cost_budget_usd=0.50) is False, garbage
    # One basis broken, the other really graded within budget: the
    # broken basis is recorded invalid+missing, the graded one decides
    # (same by-design rule as an unmeasured basis).
    detail = bc.cost_axis_detail(cost_gpu_minutes=float("inf"), cost_usd=0.30,
                                 cost_budget_gpu_minutes=3.0, cost_budget_usd=0.50)
    assert detail["passed"] is True
    assert detail["invalid_measurements"] == ["gpu_minutes"]
    assert detail["missing_measurements"] == ["gpu_minutes"]


def test_stability_unknown_infra_signal_fails_closed():
    assert bc.task_counts_as_passed("Ổn định", True, infra_hit=False) is True
    assert bc.task_counts_as_passed("Ổn định", True, infra_hit=True) is False
    for unknown in (None, 0, "no", []):
        assert bc.task_counts_as_passed(
            "Ổn định", True, infra_hit=unknown) is False, unknown


# ---------------------------------------------------------------- boundaries (b5-test)
def test_axis_conditions_hold_at_exact_equality():
    # "Within par / within budget" includes the boundary itself: a task
    # finishing exactly at its par or spending exactly its budget passes
    # its axis condition (the rules are <=, never <).
    assert bc.task_counts_as_passed(
        "Tốc độ", True, wall_seconds=120, par_seconds=120) is True
    assert bc.task_counts_as_passed(
        "Tốc độ", True, wall_seconds=120.1, par_seconds=120) is False
    assert bc.task_counts_as_passed(
        "Chi phí", True, cost_gpu_minutes=3.0, cost_budget_gpu_minutes=3.0) is True
    assert bc.task_counts_as_passed(
        "Chi phí", True, cost_gpu_minutes=3.1, cost_budget_gpu_minutes=3.0) is False
    # Equality never rescues a checker failure, on any conditioned axis.
    assert bc.task_counts_as_passed(
        "Tốc độ", False, wall_seconds=120, par_seconds=120) is False
    assert bc.task_counts_as_passed(
        "Chi phí", False, cost_gpu_minutes=3.0, cost_budget_gpu_minutes=3.0) is False
    assert bc.task_counts_as_passed("Ổn định", False, infra_hit=False) is False


def test_run_overall_exact_half_up_at_20_and_80_boundaries():
    # The two Dreyfus boundaries the R1 regression did not pin: exact
    # means of 19.95 and 79.95 must round half-up across the boundary.
    assert bc.run_overall({"Coding": 19.9, "Suy luận": 20.0}) == 20.0
    assert bc.level_for(bc.run_overall({"Coding": 19.9, "Suy luận": 20.0})).number == 2
    assert bc.run_overall({"Coding": 79.9, "Suy luận": 80.0}) == 80.0
    assert bc.level_for(bc.run_overall({"Coding": 79.9, "Suy luận": 80.0})).number == 5
    # Just under the .x5 midpoint stays below the boundary.
    assert bc.run_overall({"Coding": 19.9, "Suy luận": 19.9}) == 19.9
    assert bc.level_for(bc.run_overall({"Coding": 19.9, "Suy luận": 19.9})).number == 1
    # The official mean crosses the same boundaries exactly.
    summary = bc.official_overall([_run(79.9), _run(80.0), _run(80.0)])
    assert summary["overall"] == 80.0 and summary["level"]["level"] == 5


def test_build_run_result_overall_axes_counts_only_axes_with_data():
    # N/8: the overall averages exactly the N axes that have data, and
    # overall_axes reports that N — including N=3 and the N=0 case where
    # no axis reaches the 3-task floor (no overall, no level, axes None
    # rather than fabricated zeros).
    record = bc.build_run_result(
        axis_counts={"Coding": {"passed": 3, "total": 3},
                     "Suy luận": {"passed": 1, "total": 4},
                     "Tốc độ": {"passed": 2, "total": 5},
                     "Trí nhớ": {"passed": 2, "total": 2}},
        system_config={"worker": "w", "model": "m"})
    assert record["overall_axes"] == 3
    assert record["overall"] == 55.0  # (100 + 25 + 40) / 3
    assert record["axes"]["Trí nhớ"] is None
    assert record["axes_status"]["Trí nhớ"] == "insufficient"
    empty = bc.build_run_result(
        axis_counts={"Coding": {"passed": 2, "total": 2}},
        system_config={"worker": "w", "model": "m"})
    assert empty["overall"] is None and empty["overall_axes"] == 0
    assert empty["level"] is None
    assert all(score is None for score in empty["axes"].values())
    assert empty["axes_status"]["Coding"] == "insufficient"
    assert empty["axes_status"]["Trí nhớ"] == "no_tasks"
