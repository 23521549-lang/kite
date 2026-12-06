"""Dispatch by v1 kind (worker (b)): each kind takes its existing path, and a
kind with no runnable path fails with an explicit error — never silently."""

from __future__ import annotations

from pathlib import Path

import yaml

from poc.kaggle_worker import bench
from poc.kaggle_worker import bench_loader as bl
from poc.kaggle_worker.bench_standard import BenchTask


def write_task(root: Path, task_id: str, data: dict, *, files=None, tests=None,
               solution=None) -> Path:
    task_dir = root / task_id
    task_dir.mkdir(parents=True, exist_ok=True)
    (task_dir / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    if files is not None:
        (task_dir / "files").mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            target = task_dir / "files" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    if tests is not None:
        (task_dir / "tests").mkdir(parents=True, exist_ok=True)
        for name, content in tests.items():
            target = task_dir / "tests" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    if solution is not None:
        for name, content in solution.items():
            (task_dir / f"solution.{name}").write_text(content, encoding="utf-8")
    return task_dir


def base_data(**overrides) -> dict:
    data = {
        "id": "t1",
        "goal": "Sửa hàm mean để test qua.",
        "kind": "code",
        "language": "vi",
        "axes": ["Coding"],
        "difficulty": "dễ",
        "timeouts": {"setup": 600, "test": 300},
        "environment": {},
    }
    data.update(overrides)
    return data


def code_task_dir(tmp_path: Path, task_id: str = "t1-code", kind: str = "code") -> Path:
    return write_task(
        tmp_path, task_id, base_data(id=task_id, kind=kind),
        files={"stats.py": "def mean(v): return 0\n"},
        tests={"test_stats.py": "def test_mean(): pass\n"},
        solution={"stats.py": "def mean(v): return 1\n"})


def passing_run() -> dict:
    """A run dict as a successful code run reports it (verified + hidden ok)."""
    return {"verified": True, "hidden_exit_code": 0, "changed_files": [],
            "agent_status": "ok", "wall_seconds": 12.5}


def fake_post(final: str):
    calls = []

    def post(body: dict) -> dict:
        calls.append(body)
        return {"choices": [{"message": {"content": final, "tool_calls": []}}]}

    post.calls = calls  # type: ignore[attr-defined]
    return post


# ---------------------------------------------------------------- conversions
def test_task_to_code_task_reads_files_tests_solution(tmp_path):
    task_dir = code_task_dir(tmp_path)
    task = bl.load_task_or_raise(task_dir)
    code_task = bench.task_to_code_task(task, task_dir)
    assert isinstance(code_task, bench.CodeTask)
    assert code_task.files == {"stats.py": "def mean(v): return 0\n"}
    assert code_task.hidden == {"test_stats.py": "def test_mean(): pass\n"}
    assert code_task.solution == {"stats.py": "def mean(v): return 1\n"}


def test_task_to_scenario_mirrors_block(tmp_path):
    task_dir = write_task(tmp_path, "s1", base_data(
        id="s1", kind="scenario", axes=["Suy luận"],
        scenario={"prompt": "Giao task đi", "expect": ["start_task"],
                  "category": "giao việc", "must": ["chat-bench-0001"],
                  "forbid": ["bash"]}), files={})
    task = bl.load_task_or_raise(task_dir)
    scenario = bench.task_to_scenario(task)
    assert isinstance(scenario, bench.Scenario)
    assert (scenario.id, scenario.category, scenario.prompt) == ("s1", "giao việc", "Giao task đi")
    assert scenario.expect == {"start_task"} and scenario.forbid == {"bash"}
    assert scenario.must == ["chat-bench-0001"]


def test_task_to_repo_task_uses_base_and_mirrored_tests(tmp_path):
    task_dir = write_task(tmp_path, "r1", base_data(
        id="r1", kind="repo", repo="sample/calc", base_commit="abc1234"),
        tests={"tests/test_median.py": "def test_median(): pass\n"})
    task = bl.load_task_or_raise(task_dir)
    repo_task = bench.task_to_repo_task(task, task_dir)
    assert isinstance(repo_task, bench.RepoTask)
    assert repo_task.base == "abc1234"
    assert repo_task.hidden == ("tests/test_median.py",)
    # fix is the documented placeholder (v1 has no fix SHA); hidden tests
    # come from the folder, never from `git show fix:`.
    assert repo_task.fix == "abc1234"


# ---------------------------------------------------------------- dispatch
def test_dispatch_code_goes_through_run_code_and_score_code(tmp_path):
    task_dir = code_task_dir(tmp_path)
    task = bl.load_task_or_raise(task_dir)
    seen = {}

    def run_code(code_task, model, out):
        seen["task"] = code_task
        seen["model"] = model
        return passing_run()

    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert isinstance(seen["task"], bench.CodeTask) and seen["model"] == "m1"
    assert outcome["passed"] is True and outcome["id"] == "t1-code"
    assert outcome["kind"] == "code" and outcome["axes"] == ["Coding"]
    assert outcome["axis"] == "Coding"  # v2: the ONE primary axis


def test_lead_scenarios_declare_one_primary_axis_each():
    """v2: every built-in lead scenario carries exactly one primary axis,
    declared in code before any run; its outcome carries that axis."""
    from poc.kaggle_worker import bench_criteria as bc

    assert len(bench.SCENARIOS) == 24
    assert set(bench.LEAD_SCENARIO_AXES) == {s.id for s in bench.SCENARIOS}
    for scenario in bench.SCENARIOS:
        assert scenario.axis == bench.LEAD_SCENARIO_AXES[scenario.id]
        assert scenario.axis in bc.AXES
    outcome = bench.score_scenario(bench.SCENARIOS[0], [], "Đã giao task chat-bench-0001.")
    assert outcome["axis"] == bench.SCENARIOS[0].axis == "Đúng việc"
    assert outcome["axes"] == ["Đúng việc"]
    assert outcome["wall_seconds"] == outcome["seconds"]


def test_dispatch_migrated_task_outcome_records_migration(tmp_path):
    task_dir = write_task(
        tmp_path, "t1-mig", base_data(id="t1-mig", axes=["Coding", "Tốc độ"],
                                      par_seconds=100),
        files={"stats.py": "def mean(v): return 0\n"},
        tests={"test_stats.py": "def test_mean(): pass\n"},
        solution={"stats.py": "def mean(v): return 1\n"})
    task = bl.load_task_or_raise(task_dir)
    assert task.axis == "Coding" and task.migrated_from_axes == ("Coding", "Tốc độ")
    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[],
                                     run_code=lambda ct, m, out: passing_run(),
                                     out=tmp_path / "out", log=lambda line: None)
    assert outcome["axis"] == "Coding" and outcome["axes"] == ["Coding"]
    assert outcome["migrated_from_axes"] == ["Coding", "Tốc độ"]


def test_dispatch_terminal_uses_the_code_path(tmp_path):
    task_dir = code_task_dir(tmp_path, task_id="t1-term", kind="terminal")
    task = bl.load_task_or_raise(task_dir)
    seen = {}

    def run_code(code_task, model, out):
        seen["task"] = code_task
        return passing_run()

    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert isinstance(seen["task"], bench.CodeTask)
    assert outcome["passed"] is True and outcome["kind"] == "terminal"


def test_dispatch_repo_goes_through_repo_task(tmp_path):
    task_dir = write_task(tmp_path, "r1", base_data(
        id="r1", kind="repo", repo="sample/calc", base_commit="abc1234"),
        tests={"tests/test_median.py": "def test_median(): pass\n"})
    task = bl.load_task_or_raise(task_dir)
    seen = {}

    def run_code(repo_task, model, out):
        seen["task"] = repo_task
        return passing_run()

    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert isinstance(seen["task"], bench.RepoTask)
    assert seen["task"].hidden == ("tests/test_median.py",)
    assert outcome["passed"] is True
    # The folder's hidden tests ride along for the caller to inject.
    assert outcome["hidden_files"] == {"tests/test_median.py": "def test_median(): pass\n"}


def test_dispatch_scenario_runs_the_real_lead_with_scripted_results(tmp_path):
    task_dir = write_task(tmp_path, "s1", base_data(
        id="s1", kind="scenario", axes=["Suy luận"],
        scenario={"prompt": "Trả lời hello.", "expect": [],
                  "must": ["hello"]}), files={})
    task = bl.load_task_or_raise(task_dir)
    post = fake_post("Xin chào, kết quả là hello")

    def run_code(*args):
        raise AssertionError("scenario must not call run_code")

    outcome = bench.dispatch_v1_task(task, model="m1", post=post,
                                     system="Hệ thống", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert len(post.calls) == 1  # the real lead was called once
    assert outcome["passed"] is True
    assert outcome["score"] == 1.0 and outcome["score_100"] == 100.0


def test_dispatch_qa_fails_explicitly_without_calling_any_runner(tmp_path):
    task_dir = write_task(tmp_path, "q1", base_data(id="q1", kind="qa"), files={})
    task = bl.load_task_or_raise(task_dir)

    def run_code(*args):
        raise AssertionError("qa must not call run_code")

    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert outcome["passed"] is False
    assert "Q9-phụ" in outcome["error"] and "qa" in outcome["error"]


def test_dispatch_unknown_kind_fails_explicitly(tmp_path):
    task = BenchTask(id="x1", goal="g", kind="bogus", language="vi", axes=("Coding",),
                     difficulty="dễ", timeouts={"test": 60}, environment={})
    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=lambda *a: {},
                                     out=tmp_path / "out", task_dir=tmp_path,
                                     log=lambda line: None)
    assert outcome["passed"] is False and "bogus" in outcome["error"]


def test_dispatch_code_without_run_code_fails_explicitly(tmp_path):
    task = bl.load_task_or_raise(code_task_dir(tmp_path))
    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=None,
                                     out=tmp_path / "out", log=lambda line: None)
    assert outcome["passed"] is False and "run_code" in outcome["error"]


def test_dispatch_code_without_task_dir_fails_explicitly(tmp_path):
    task = BenchTask(id="t1", goal="g", kind="code", language="vi", axes=("Coding",),
                     difficulty="dễ", timeouts={"test": 60}, environment={})
    assert task.source_path is None
    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[],
                                     run_code=lambda *a: passing_run(),
                                     out=tmp_path / "out", log=lambda line: None)
    assert outcome["passed"] is False and "source_path" in outcome["error"]


def test_dispatch_runner_exception_becomes_failed_outcome(tmp_path):
    task = bl.load_task_or_raise(code_task_dir(tmp_path))

    def run_code(*args):
        raise RuntimeError("worker mất")

    outcome = bench.dispatch_v1_task(task, model="m1", post=fake_post(""),
                                     system="", tools=[], run_code=run_code,
                                     out=tmp_path / "out", log=lambda line: None)
    assert outcome["passed"] is False and outcome["error"] == "worker mất"


# ---------------------------------------------------------------- run_bench
def test_run_bench_with_v1_tasks_and_without(tmp_path):
    code_task = bl.load_task_or_raise(code_task_dir(tmp_path))
    scenario_task = bl.load_task_or_raise(write_task(
        tmp_path, "s1", base_data(id="s1", kind="scenario", axes=["Suy luận"],
                                  scenario={"prompt": "Trả lời hello.", "expect": [],
                                            "must": ["hello"]}), files={}))
    post = fake_post("Xin chào, kết quả là hello")
    out = tmp_path / "bench-out"
    results = bench.run_bench(
        models=["m1"], suites=[], post=post, out=out, system="", tools=[],
        run_code=lambda task, model, out_dir: passing_run(),
        v1_tasks=[code_task, scenario_task], log=lambda line: None)
    entries = results["models"]["m1"]["v1"]
    assert [e["id"] for e in entries] == ["t1-code", "s1"]
    assert all(e["passed"] for e in entries)
    assert (out / "results.json").is_file()

    # Old callers (no v1_tasks) see exactly the old behaviour: no "v1" key.
    out2 = tmp_path / "bench-out2"
    results2 = bench.run_bench(models=["m1"], suites=[], post=post, out=out2,
                               system="", tools=[], log=lambda line: None)
    assert "v1" not in results2["models"]["m1"]


# ---------------------------------------------------------------- driver vote identity (R4)
def _stamp(tmp_path: Path, entry: dict, v1_tasks: dict, *, name: str = "out") -> dict:
    """One stamped criteria record from the real driver."""
    from poc.kaggle_worker.cli import write_bench_criteria

    out = tmp_path / name
    out.mkdir(parents=True, exist_ok=True)
    criteria = write_bench_criteria(
        {"started": "2026-12-02", "models": {"m": entry}}, out,
        state_dir=tmp_path / "state", network={"mode": "offline", "hosts": []},
        gate_set="gate-v1", v1_tasks=v1_tasks)
    return criteria["runs"][0]


def _loaded_task(tmp_path: Path, task_id: str, axes: list, **extra):
    task_dir = write_task(tmp_path, task_id, base_data(id=task_id, axes=axes, **extra),
                          files={}, tests={})
    return bl.load_task_or_raise(task_dir)


def _unscored(record: dict) -> list:
    return [(row["suite"], row["task_id"], row["reason"])
            for row in record["unscored_outcomes"]]


def test_driver_code_outcome_never_borrows_v1_axis_on_id_collision(tmp_path):
    """R4: a v1 task reusing the old code suite's id ``C1-bugfix`` must
    not let the code outcome vote as a second Coding task."""
    task = _loaded_task(tmp_path, "C1-bugfix", ["Coding"])
    record = _stamp(tmp_path, {
        "code": [{"id": "C1-bugfix", "passed": True, "task_id": "run-code"}],
        "v1": [{"id": "C1-bugfix", "axis": "Coding", "passed": False,
                "task_id": "run-v1"}],
        "lead": []}, {"C1-bugfix": task})
    assert record["axes_counts"]["Coding"] == {"passed": 0, "total": 1}
    assert [(row["task_id"], row["suite"], row["passed"]) for row in record["tasks"]] == [
        ("C1-bugfix", "v1", False)]
    assert _unscored(record) == [("code", "C1-bugfix", "code_suite_declares_no_axis")]


def test_driver_code_suite_outcome_with_axis_still_never_votes(tmp_path):
    """The code suite declares no axis, so even an outcome carrying one
    is recorded unscored instead of voting."""
    record = _stamp(tmp_path, {
        "code": [{"id": "C9-x", "axis": "Coding", "passed": True}],
        "v1": [], "lead": []}, {})
    assert record["tasks"] == []
    assert all(score is None for score in record["axes"].values())
    assert _unscored(record) == [("code", "C9-x", "code_suite_declares_no_axis")]


def test_driver_lead_registry_id_wins_cross_suite_collision(tmp_path):
    """R4: v1 task ``L05`` (Coding) + lead scenario L05 (Phân tích) is
    ONE vote, on the registry axis; the v1 outcome is recorded as the
    collision loser. Without a lead outcome the v1 task votes its own
    axis normally."""
    task = _loaded_task(tmp_path, "L05", ["Coding"])
    record = _stamp(tmp_path, {
        "code": [],
        "v1": [{"id": "L05", "axis": "Coding", "passed": True, "task_id": "run-v1"}],
        "lead": [{"id": "L05", "axis": "Phân tích", "passed": True, "seconds": 3}]},
        {"L05": task})
    assert [(row["task_id"], row["suite"], row["axis"]) for row in record["tasks"]] == [
        ("L05", "lead", "Phân tích")]
    assert record["axes_counts"]["Phân tích"] == {"passed": 1, "total": 1}
    assert record["axes_counts"]["Coding"] == {"passed": 0, "total": 0}
    assert _unscored(record) == [("v1", "L05", "id_collision_cross_suite")]

    alone = _stamp(tmp_path, {
        "code": [],
        "v1": [{"id": "L05", "axis": "Coding", "passed": True, "task_id": "run-v1"}],
        "lead": []}, {"L05": task}, name="out-alone")
    assert [(row["suite"], row["axis"]) for row in alone["tasks"]] == [("v1", "Coding")]
    assert alone["unscored_outcomes"] == []


def test_driver_duplicate_outcome_counts_the_task_once(tmp_path):
    """R4: 2 tasks + 1 duplicate outcome stays below the <3-task floor
    (insufficient, never 100); with 3 tasks the FIRST valid vote wins
    over a later duplicate carrying the opposite result."""
    tasks = {tid: _loaded_task(tmp_path, tid, ["Coding"]) for tid in ("a", "b", "c")}
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "a", "axis": "Coding", "passed": True},
        {"id": "b", "axis": "Coding", "passed": True},
        {"id": "a", "axis": "Coding", "passed": True}]}, tasks)
    assert record["axes_counts"]["Coding"] == {"passed": 2, "total": 2}
    assert record["axes"]["Coding"] is None
    assert record["axes_status"]["Coding"] == "insufficient"
    assert _unscored(record) == [("v1", "a", "duplicate_outcome")]

    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "a", "axis": "Coding", "passed": True},
        {"id": "b", "axis": "Coding", "passed": True},
        {"id": "c", "axis": "Coding", "passed": False},
        {"id": "a", "axis": "Coding", "passed": False}]}, tasks, name="out2")
    assert record["axes_counts"]["Coding"] == {"passed": 2, "total": 3}
    assert record["axes"]["Coding"] == 66.7


def test_driver_task_axis_wins_and_unmatched_outcome_is_recorded(tmp_path):
    """The task's declared axis wins over the outcome's (the mismatch
    is recorded on the task row); an outcome matching no task of the
    scored set does not vote and is recorded unscored."""
    task = _loaded_task(tmp_path, "t1", ["Coding"])
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "t1", "axis": "Suy luận", "passed": True},
        {"id": "ghost", "axis": "Suy luận", "passed": True}]}, {"t1": task})
    assert record["axes_counts"]["Coding"] == {"passed": 1, "total": 1}
    assert record["axes_counts"]["Suy luận"] == {"passed": 0, "total": 0}
    row = record["tasks"][0]
    assert row["axis"] == "Coding"
    assert row["outcome_axis"] == "Suy luận" and row["axis_mismatch"] is True
    assert _unscored(record) == [("v1", "ghost", "unmatched_task")]


def test_driver_v1_outcome_never_borrows_lead_axis_or_bare_legacy_axes(tmp_path):
    """A v1 outcome named like a lead scenario gets no axis from the
    lead registry, and a bare legacy ``axes`` list without a recorded
    migration is not a v2 vote; a migrated declaration votes its
    primary axis only, with the migration recorded."""
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"passed": True},
        {"id": "L05", "passed": True},
        {"id": "old", "axes": ["Coding", "Tốc độ"], "passed": True}]}, {})
    assert record["tasks"] == []
    assert _unscored(record) == [("v1", None, "missing_task_id"),
                                 ("v1", "L05", "no_declared_axis"),
                                 ("v1", "old", "legacy_axes_not_migrated")]

    task = _loaded_task(tmp_path, "mig", ["Coding", "Tốc độ"], par_seconds=100)
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "mig", "passed": True, "wall_seconds": 10}]},
        {"mig": task}, name="out-mig")
    assert record["axes_counts"]["Coding"] == {"passed": 1, "total": 1}
    assert record["axes_counts"]["Tốc độ"] == {"passed": 0, "total": 0}
    assert record["tasks"][0]["axis"] == "Coding"
    assert record["tasks"][0]["migrated_from_axes"] == ["Coding", "Tốc độ"]


def test_driver_broken_measurements_fail_tasks_but_stamp_survives(tmp_path):
    """R8 at the driver: a string/infinite wall, infinite gpu_seconds, an
    infinite spend line and an infinite outcome cost fail their tasks
    (checker alone never passes a conditioned axis) and the stamp still
    serializes as strict JSON — no Infinity token reaches results.json."""
    import json
    import math

    from poc.kaggle_worker.journal import Journal

    journal = Journal(tmp_path / "state" / "journal")
    journal.write("spend", {"tag": "run-co2", "usd": math.inf, "worker": "relay-x"})
    tasks = {
        "sp1": _loaded_task(tmp_path, "sp1", ["Tốc độ"], par_seconds=100),
        "sp2": _loaded_task(tmp_path, "sp2", ["Tốc độ"], par_seconds=100),
        "sp3": _loaded_task(tmp_path, "sp3", ["Tốc độ"], par_seconds=100),
        "co1": _loaded_task(tmp_path, "co1", ["Chi phí"], cost_budget_gpu_minutes=3.0),
        "co2": _loaded_task(tmp_path, "co2", ["Chi phí"], cost_budget_usd=0.5),
        "co3": _loaded_task(tmp_path, "co3", ["Chi phí"], cost_budget_usd=0.5),
    }
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "sp1", "passed": True, "wall_seconds": "abc"},
        {"id": "sp2", "passed": True, "wall_seconds": math.inf},
        {"id": "sp3", "passed": True, "wall_seconds": -5},
        {"id": "co1", "passed": True, "gpu_seconds": math.inf},
        {"id": "co2", "passed": True, "task_id": "run-co2"},
        {"id": "co3", "passed": True, "cost_usd": math.inf},
    ]}, tasks)
    assert record["axes_counts"]["Tốc độ"] == {"passed": 0, "total": 3}
    assert record["axes_counts"]["Chi phí"] == {"passed": 0, "total": 3}
    assert record["axes"]["Tốc độ"] == 0.0 and record["axes"]["Chi phí"] == 0.0
    by_id = {row["task_id"]: row for row in record["tasks"]}
    assert all(row["passed"] is False and row["checker_passed"] is True
               for row in by_id.values())
    # Broken measurements are recorded as missing, never as numbers.
    assert by_id["co1"]["cost_gpu_minutes"] is None
    assert by_id["co1"]["cost_missing_measurements"] == ["gpu_minutes"]
    assert by_id["co2"]["cost_usd"] is None
    assert by_id["co3"]["cost_usd"] is None
    assert by_id["sp2"]["wall_seconds"] is None
    json.dumps(record, allow_nan=False)  # strict JSON: no Infinity/NaN token


def test_driver_journal_infra_hit_fails_stability(tmp_path):
    """Ổn định reads the gateway journal: an infra error under the
    task's run tag (or its ``-r`` rerun tag) fails the task even when
    the outcome itself carries no infra fields; an unrelated tag and a
    clean ``ok`` record do not."""
    from poc.kaggle_worker.journal import Journal

    journal = Journal(tmp_path / "state" / "journal")
    journal.write("gateway", {"tag": "run-o1", "outcome": "error",
                              "error": "worker stopped responding"})
    journal.write("gateway", {"tag": "run-o2-r", "outcome": "error",
                              "error": "no worker took the request in time"})
    journal.write("gateway", {"tag": "run-o3", "outcome": "ok", "run_s": 3.0})
    journal.write("gateway", {"tag": "someone-else", "outcome": "error",
                              "error": "worker stopped responding"})
    tasks = {tid: _loaded_task(tmp_path, tid, ["Ổn định"]) for tid in ("o1", "o2", "o3")}
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "o1", "passed": True, "task_id": "run-o1"},
        {"id": "o2", "passed": True, "task_id": "run-o2"},
        {"id": "o3", "passed": True, "task_id": "run-o3"},
    ]}, tasks)
    assert record["axes_counts"]["Ổn định"] == {"passed": 1, "total": 3}
    by_id = {row["task_id"]: row for row in record["tasks"]}
    assert by_id["o1"]["passed"] is False and by_id["o1"]["infra_hit"] is True
    assert by_id["o2"]["passed"] is False and by_id["o2"]["infra_hit"] is True
    assert by_id["o3"]["passed"] is True and by_id["o3"]["infra_hit"] is False
    assert all(row["infra_checked"] is True for row in by_id.values())


def test_driver_spend_helper_lines_count_toward_task_usd(tmp_path):
    """Chi phí USD attribution sums the task's own spend lines and its
    ``-b`` best-of-N helper lines (the ledger's per-task split), so a
    helper charge can push the task over its USD budget."""
    from poc.kaggle_worker.journal import Journal

    journal = Journal(tmp_path / "state" / "journal")
    journal.write("spend", {"tag": "run-c1", "usd": 0.30, "worker": "relay-x"})
    journal.write("spend", {"tag": "run-c1-b1", "usd": 0.25, "worker": "relay-x"})
    journal.write("spend", {"tag": "run-c2", "usd": 0.30, "worker": "relay-x"})
    tasks = {tid: _loaded_task(tmp_path, tid, ["Chi phí"], cost_budget_usd=0.5)
             for tid in ("c1", "c2", "c3")}
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "c1", "passed": True, "task_id": "run-c1"},
        {"id": "c2", "passed": True, "task_id": "run-c2"},
        {"id": "c3", "passed": True, "task_id": "run-c3"},
    ]}, tasks)
    assert record["axes_counts"]["Chi phí"] == {"passed": 1, "total": 3}
    by_id = {row["task_id"]: row for row in record["tasks"]}
    assert by_id["c1"]["cost_usd"] == 0.55 and by_id["c1"]["passed"] is False
    assert by_id["c2"]["cost_usd"] == 0.30 and by_id["c2"]["passed"] is True
    assert by_id["c3"]["cost_usd"] is None and by_id["c3"]["passed"] is False


def test_driver_infra_rerun_outcome_still_fails_stability(tmp_path):
    """The infra ``-r`` rerun keeps its own rule under dedupe: the
    rerun's single outcome votes, and its infra signal fails Ổn định."""
    tasks = {tid: _loaded_task(tmp_path, tid, ["Ổn định"]) for tid in ("o1", "o2", "o3")}
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "o1", "axis": "Ổn định", "passed": True,
         "infra_rerun": {"errors": ["worker lost"], "lost_seconds": 42}},
        {"id": "o2", "axis": "Ổn định", "passed": True},
        {"id": "o3", "axis": "Ổn định", "passed": True}]}, tasks)
    assert record["axes_counts"]["Ổn định"] == {"passed": 2, "total": 3}
    by_id = {row["task_id"]: row for row in record["tasks"]}
    assert by_id["o1"]["passed"] is False and by_id["o1"]["infra_hit"] is True


# ------------------------------------------------- stamp hardening (b5-syn)
def _seed_journal(tmp_path: Path, name: str, rows: list) -> None:
    import json as _json

    journal_dir = tmp_path / "state" / "journal"
    journal_dir.mkdir(parents=True, exist_ok=True)
    (journal_dir / f"{name}.jsonl").write_text(
        "\n".join(_json.dumps(row) for row in rows) + "\n", encoding="utf-8")


def test_driver_helper_tag_infra_fails_stability(tmp_path):
    """R14: a best-of-N helper (``-bN``) is part of the task's own
    attempt, not a retry -- an infra failure in a helper gateway call
    fails Ổn định for the task, exactly like the task's own tag and
    its ``-r`` rerun. Another task's helper tag never leaks in."""
    tasks = {tid: _loaded_task(tmp_path, tid, ["Ổn định"]) for tid in ("o1", "o2", "o3")}
    _seed_journal(tmp_path, "gateway", [
        {"tag": "run-o1-b2", "outcome": "error",
         "error": "worker stopped in the middle of the answer"},
        {"tag": "run-o2-b2", "outcome": "ok", "error": ""},
        {"tag": "run-o99-b2", "outcome": "error",
         "error": "worker stopped in the middle of the answer"},
        {"tag": "run-o3-t2", "outcome": "error",
         "error": "worker stopped in the middle of the answer"},
    ])
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": tid, "axis": "Ổn định", "passed": True, "task_id": f"run-{tid}"}
        for tid in ("o1", "o2", "o3")]}, tasks)
    by_id = {row["task_id"]: row for row in record["tasks"]}
    assert by_id["o1"]["infra_hit"] is True and by_id["o1"]["passed"] is False
    assert by_id["o2"]["infra_hit"] is False and by_id["o2"]["passed"] is True
    assert by_id["o3"]["infra_hit"] is True and by_id["o3"]["passed"] is False
    assert record["axes_counts"]["Ổn định"] == {"passed": 1, "total": 3}


def test_driver_stamp_records_invalid_measurements_and_cleans_nonfinite(tmp_path):
    """Broken measurements fail their axis condition, are named in the
    stamp's ``invalid_measurements``/``invalid_budgets``, and the stamp
    carries cleaned finite values or None -- never inf/NaN tokens."""
    import json as _json
    import math as _math

    speed = _loaded_task(tmp_path, "s1", ["Tốc độ"], par_seconds=100)
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "s1", "axis": "Tốc độ", "passed": True,
         "wall_seconds": _math.inf, "task_id": "run-s1"}]}, {"s1": speed})
    row = record["tasks"][0]
    assert row["passed"] is False
    assert row["wall_seconds"] is None and row["par_seconds"] == 100.0
    assert row["invalid_measurements"] == ["wall_seconds"]
    assert row["invalid_budgets"] == []

    cost = _loaded_task(tmp_path, "c1", ["Chi phí"], cost_budget_gpu_minutes=5)
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "c1", "axis": "Chi phí", "passed": True,
         "gpu_seconds": _math.inf, "task_id": "run-c1"}]}, {"c1": cost},
        name="out-cost")
    row = record["tasks"][0]
    assert row["passed"] is False
    assert row["cost_gpu_minutes"] is None
    assert row["invalid_measurements"] == ["cost_gpu_minutes"]
    assert row["cost_missing_measurements"] == ["gpu_minutes"]

    # An outcome-fallback budget that is inf is a broken declaration:
    # it fails the task and is named, even with a graded USD basis.
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "c9", "axis": "Chi phí", "passed": True, "task_id": "run-c9",
         "cost_usd": 0.5, "cost_budget_usd": 1.0,
         "cost_budget_gpu_minutes": _math.inf}]}, {}, name="out-budget")
    row = record["tasks"][0]
    assert row["passed"] is False
    assert row["cost_budget_gpu_minutes"] is None
    assert row["invalid_budgets"] == ["cost_budget_gpu_minutes"]

    # The whole criteria block serializes as strict JSON.
    _json.dumps(record, allow_nan=False)


def test_driver_spend_inf_is_invalid_measurement_not_crash(tmp_path):
    """An inf spend-journal line is a broken USD measurement: the task
    fails Chi phí and the stamp names ``cost_usd`` invalid."""
    import math as _math

    cost = _loaded_task(tmp_path, "c1", ["Chi phí"], cost_budget_usd=1.0)
    _seed_journal(tmp_path, "spend", [{"tag": "run-c1", "usd": _math.inf}])
    record = _stamp(tmp_path, {"code": [], "lead": [], "v1": [
        {"id": "c1", "axis": "Chi phí", "passed": True, "task_id": "run-c1"}]},
        {"c1": cost})
    row = record["tasks"][0]
    assert row["passed"] is False and row["cost_usd"] is None
    assert row["invalid_measurements"] == ["cost_usd"]


def test_driver_previous_junk_shapes_are_skipped_not_fatal(tmp_path, capsys):
    """Previous stamps with junk shapes (results.json not a mapping, a
    run entry without run_id, a criteria block of the wrong shape) are
    skipped with a warning; the new stamp is written and its official
    counts only the valid previous runs."""
    import json as _json

    from poc.kaggle_worker.cli import write_bench_criteria

    bench_dir = tmp_path / "state" / "bench"
    (bench_dir / "junk-list").mkdir(parents=True)
    (bench_dir / "junk-list" / "results.json").write_text("[1, 2, 3]", encoding="utf-8")
    (bench_dir / "junk-runs").mkdir(parents=True)
    (bench_dir / "junk-runs" / "results.json").write_text(_json.dumps(
        {"criteria": {"runs": [{"overall": 100.0}, "junk", 42]}}), encoding="utf-8")
    (bench_dir / "junk-criteria").mkdir(parents=True)
    (bench_dir / "junk-criteria" / "results.json").write_text(_json.dumps(
        {"criteria": ["not", "a", "mapping"]}), encoding="utf-8")
    (bench_dir / "good").mkdir(parents=True)
    (bench_dir / "good" / "results.json").write_text(_json.dumps(
        {"criteria": {"runs": [{"run_id": "good-m", "criteria_version": "v2",
                                "gate_set": "gate-v1", "overall": 60.0}]}}),
        encoding="utf-8")

    out = tmp_path / "out"
    out.mkdir()
    criteria = write_bench_criteria(
        {"started": "2026-12-02", "models": {"m": {"code": [], "lead": [], "v1": [
            {"id": "a", "axis": "Coding", "passed": True},
            {"id": "b", "axis": "Coding", "passed": True},
            {"id": "c", "axis": "Coding", "passed": True}]}}},
        out, state_dir=tmp_path / "state",
        network={"mode": "offline", "hosts": []}, gate_set="gate-v1", v1_tasks={})
    assert [run["overall"] for run in criteria["runs"]] == [100.0]
    # Only the one valid previous run joins the new run in the official.
    assert criteria["official"]["runs"] == 2
    assert criteria["official"]["overall"] == 80.0
    err = capsys.readouterr().err
    assert "không phải mapping" in err and "thiếu run_id" in err
