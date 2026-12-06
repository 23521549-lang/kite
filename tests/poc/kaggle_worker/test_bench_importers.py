"""Importer Terminal-Bench (worker (b)): the field map holds, tests are kept
verbatim, and anything unmappable is skipped with an explicit reason."""

from __future__ import annotations

from pathlib import Path
import json
import shutil
import subprocess
import sys

import pytest
import yaml

from poc.kaggle_worker import bench_importers as bi
from poc.kaggle_worker import bench_loader as bl

FIXTURES = Path(__file__).parent / "fixtures" / "bench"


def copy_tb_source(tmp_path: Path, name: str = "tb-hello") -> Path:
    src = tmp_path / name
    shutil.copytree(FIXTURES / "tb-hello", src)
    return src


# ---------------------------------------------------------------- SWE-bench
def _git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check,
                          capture_output=True, text=True)


def make_sample_checkout(tmp_path: Path) -> tuple[Path, str]:
    """A tiny git repo at its base commit: calc.py with mean() only, plus a
    passing test for mean. Returns (repo path, base SHA)."""
    repo = tmp_path / "sample-calc"
    repo.mkdir()
    (repo / "calc.py").write_text(
        "def mean(values):\n    return sum(values) / len(values)\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import mean\n\n\ndef test_mean():\n    assert mean([2, 4]) == 3\n",
        encoding="utf-8")
    _git("init", "-q", cwd=repo)
    _git("-c", "user.name=kite-bench", "-c", "user.email=bench@kite.local",
         "add", "-A", cwd=repo)
    _git("-c", "user.name=kite-bench", "-c", "user.email=bench@kite.local",
         "commit", "-qm", "base: mean only", cwd=repo)
    sha = _git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    return repo, sha


def load_swe_instance(tmp_path: Path, *, base_commit: str) -> dict:
    instance = json.loads((FIXTURES / "swe-mini-instance.json").read_text(encoding="utf-8"))
    instance["base_commit"] = base_commit
    return instance


def test_diff_files_and_is_test_path():
    patch = ("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
             "diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n")
    assert bi._diff_files(patch) == ["calc.py", "tests/test_x.py"]
    assert bi._diff_files("diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n") == []
    assert bi._is_test_path("tests/test_x.py") and bi._is_test_path("pkg/test_util.py")
    assert bi._is_test_path("pkg/foo_test.py") and not bi._is_test_path("calc.py")


def test_swebench_to_task_data_maps_fields():
    instance = {"instance_id": "sample__calc-1", "repo": "sample/calc",
                "base_commit": "abc1234", "problem_statement": " Add median. ",
                "FAIL_TO_PASS": ["tests/test_median.py::test_median"], "PASS_TO_PASS": []}
    data = bi.swebench_to_task_data(instance, timeouts={"setup": 600, "test": 300},
                                    expected_files=["calc.py"])
    assert data["id"] == "sample__calc-1" and data["kind"] == "repo"
    assert data["goal"] == "Add median." and data["language"] == "en"
    # Chuẩn v2: ONE primary axis, Coding by default (the checker is the
    # FAIL_TO_PASS tests of a code fix); ``axes:`` is never written.
    # The gold patch's non-test files stay as expected_files metadata.
    assert data["axis"] == "Coding" and "axes" not in data
    assert data["expected_files"] == ["calc.py"]
    assert data["repo"] == "sample/calc" and data["base_commit"] == "abc1234"
    assert data["difficulty"] == bi.SWE_DIFFICULTY_UNRATED
    assert data["swe_bench"]["FAIL_TO_PASS"] == ["tests/test_median.py::test_median"]
    assert data["swe_bench"]["axis_decision"] == {"axis": "Coding", "source": "default"}
    no_files = bi.swebench_to_task_data(instance, timeouts={"setup": 600},
                                        expected_files=[])
    assert no_files["axis"] == "Coding" and "expected_files" not in no_files


def test_import_swebench_sample_maps_fields(tmp_path):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=repo)
    assert result.ok, result.reason
    assert result.task_id == "sample__calc-1" and result.source == "swe-bench"
    assert result.axis == "Coding" and result.axis_source == "default"
    assert any("environment trống" in w for w in result.warnings)
    task, errors = bl.load_task_file(result.dest / "task.yaml")
    assert errors == [] and task is not None
    assert task.kind == "repo" and task.language == "en"
    assert task.repo == "sample/calc" and task.base_commit == sha
    assert task.axis == "Coding" and task.axes == ("Coding",)
    assert task.expected_files == ("calc.py",)
    assert task.difficulty == bi.SWE_DIFFICULTY_UNRATED
    assert task.timeouts == {"setup": 600, "test": 300}
    assert task.environment == {}
    # tests/ mirrors the repo tree for kind=repo: the hidden test paths
    # ARE repo-relative paths (what RepoTask.hidden carries).
    hidden = (result.dest / "tests" / "tests" / "test_median.py").read_text(encoding="utf-8")
    assert "def test_median" in hidden and "median([3, 1, 2])" in hidden
    raw = yaml.safe_load((result.dest / "task.yaml").read_text(encoding="utf-8"))
    assert raw["axis"] == "Coding" and "axes" not in raw
    assert raw["swe_bench"]["axis_decision"] == {"axis": "Coding", "source": "default"}
    assert raw["swe_bench"]["FAIL_TO_PASS"] == ["tests/test_median.py::test_median"]
    assert (result.dest / "swe_bench_patch.diff").read_text(encoding="utf-8") == instance["patch"]
    assert (result.dest / "swe_bench_test_patch.diff").read_text(encoding="utf-8") == instance["test_patch"]


def test_imported_swebench_sample_passes_with_gold_patch(tmp_path):
    """The sample is real: base + test patch fails, base + test patch +
    gold patch passes."""
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=repo)
    assert result.ok, result.reason
    work = tmp_path / "work"
    shutil.copytree(repo, work)
    _git("checkout", "-q", sha, cwd=work)
    for name in ("swe_bench_test_patch.diff", "swe_bench_patch.diff"):
        patch_file = tmp_path / name
        patch_file.write_text((result.dest / name).read_text(encoding="utf-8"), encoding="utf-8")
        _git("apply", str(patch_file), cwd=work)
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"],
                         cwd=work, capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def test_import_swebench_skips_without_checkout(tmp_path):
    instance = load_swe_instance(tmp_path, base_commit="abc1234")
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=None)
    assert result.skipped and "checkout" in result.reason


def test_import_swebench_skips_missing_field(tmp_path):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    del instance["problem_statement"]
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=repo)
    assert result.skipped and "problem_statement" in result.reason


def test_import_swebench_skips_unappliable_test_patch(tmp_path):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    instance["test_patch"] = instance["test_patch"].replace("test_median", "test_nope")
    # The patch still applies (new file with another name) — corrupt it instead.
    instance["test_patch"] = "this is not a patch\n"
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=repo)
    assert result.skipped
    assert "test_patch" in result.reason


def test_import_swebench_requires_timeouts_from_caller(tmp_path):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    with pytest.raises(ValueError, match="timeouts"):
        bi.import_swebench(instance, tmp_path / "out", timeouts={}, repo_checkout=repo)
    with pytest.raises(ValueError, match="timeouts"):
        bi.import_swebench(instance, tmp_path / "out",
                           timeouts={"test": -1}, repo_checkout=repo)


def test_import_swebench_test_only_patch_defaults_to_coding(tmp_path):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    instance["patch"] = ("diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
                         "--- a/tests/test_calc.py\n+++ b/tests/test_calc.py\n"
                         "@@ -1,4 +1,5 @@\n from calc import mean\n+\n \n \n def test_mean():\n")
    result = bi.import_swebench(instance, tmp_path / "out",
                                timeouts={"setup": 600, "test": 300}, repo_checkout=repo)
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "default"
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Coding" and task.axes == ("Coding",)
    assert task.expected_files is None
    assert any("không có expected_files từ gold patch" in w for w in result.warnings)
    src = copy_tb_source(tmp_path)
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.ok, result.reason
    assert result.task_id == "tb-hello"
    assert result.source == "terminal-bench"
    task, errors = bl.load_task_file(result.dest / "task.yaml")
    assert errors == [] and task is not None
    # Field map (see bench_importers module docstring):
    assert task.kind == "terminal"
    assert task.language == "en"
    assert task.goal.startswith("Create a file named answer.txt")
    assert task.axes == ("Coding",)
    assert task.difficulty == "easy"
    assert task.timeouts == {"agent": 120, "test": 60}
    assert task.environment == {"dockerfile": "Dockerfile"}
    raw = yaml.safe_load((result.dest / "task.yaml").read_text(encoding="utf-8"))
    assert raw["terminal_bench"]["category"] == "scripting"
    assert raw["terminal_bench"]["parser_name"] == "pytest"
    assert raw["terminal_bench"]["tags"] == ["scripting", "files"]


# ---------------------------------------------------------------- SWE primary axis (chuẩn v2)
TEST_ONLY_PATCH = ("diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
                   "--- a/tests/test_calc.py\n+++ b/tests/test_calc.py\n"
                   "@@ -1,4 +1,5 @@\n from calc import mean\n+\n \n \n def test_mean():\n")


def import_swe_variant(tmp_path: Path, out: str = "out", *, patch: str | None = None,
                       instance_id: str | None = None, **kwargs):
    """Import the sample SWE instance (fresh checkout under ``out``'s
    sibling) with the given importer keyword arguments."""
    base = tmp_path / f"src-{out}"
    base.mkdir()
    repo, sha = make_sample_checkout(base)
    instance = load_swe_instance(base, base_commit=sha)
    if patch is not None:
        instance["patch"] = patch
    if instance_id is not None:
        instance["instance_id"] = instance_id
    return bi.import_swebench(instance, tmp_path / out,
                              timeouts={"setup": 600, "test": 300},
                              repo_checkout=repo, **kwargs)


def test_swe_axis_override_global_wins_over_default(tmp_path):
    result = import_swe_variant(tmp_path, axis="Suy luận")
    assert result.ok, result.reason
    assert result.axis == "Suy luận" and result.axis_source == "override"
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Suy luận" and task.axes == ("Suy luận",)
    raw = raw_task_yaml(result)
    assert raw["axis"] == "Suy luận" and "axes" not in raw
    assert raw["swe_bench"]["axis_decision"] == {"axis": "Suy luận", "source": "override"}
    # The gold patch's files stay as metadata under any axis.
    assert task.expected_files == ("calc.py",)


def test_swe_axis_override_by_repo(tmp_path):
    result = import_swe_variant(tmp_path, axis_by_repo={"Sample/Calc": "Ổn định"})
    assert result.ok, result.reason
    assert result.axis == "Ổn định" and result.axis_source == "override_repo"
    assert raw_task_yaml(result)["swe_bench"]["axis_decision"] == {
        "axis": "Ổn định", "source": "override_repo", "mapped_from": "sample/calc"}
    result = import_swe_variant(tmp_path, "out2", axis_by_repo={"other/repo": "Ổn định"})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "default"


def test_swe_axis_override_precedence_instance_repo_global(tmp_path):
    result = import_swe_variant(
        tmp_path, axis="Ổn định",
        axis_by_repo={"sample/calc": "Suy luận"},
        axis_by_instance={"sample__calc-1": "Coding"})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "override_instance"
    assert raw_task_yaml(result)["swe_bench"]["axis_decision"]["mapped_from"] == "sample__calc-1"
    result = import_swe_variant(tmp_path, "out2", axis="Ổn định",
                                axis_by_repo={"sample/calc": "Suy luận"})
    assert result.ok, result.reason
    assert result.axis == "Suy luận" and result.axis_source == "override_repo"


def test_swe_override_speed_needs_par(tmp_path):
    result = import_swe_variant(tmp_path, axis="Tốc độ")
    assert result.skipped and "par_seconds" in result.reason
    assert result.axis == "Tốc độ" and result.axis_source == "override"
    result = import_swe_variant(tmp_path, "out2", axis="Tốc độ", par_seconds=90)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Tốc độ" and task.par_seconds == 90.0
    decision = raw_task_yaml(result)["swe_bench"]["axis_decision"]
    assert decision["par_source"] == "tham số par_seconds khi nhập"


def test_swe_override_cost_needs_budget(tmp_path):
    result = import_swe_variant(tmp_path, axis="Chi phí")
    assert result.skipped and "cost_budget_gpu_minutes" in result.reason
    assert "cost_budget_usd" in result.reason
    result = import_swe_variant(tmp_path, "out2", axis="Chi phí", cost_budget_gpu_minutes=2.5)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Chi phí" and task.cost_budget_gpu_minutes == 2.5
    result = import_swe_variant(tmp_path, "out3", axis="Chi phí", cost_budget_usd=0.4)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Chi phí" and task.cost_budget_usd == 0.4
    assert task.cost_budget_gpu_minutes is None
    decision = raw_task_yaml(result)["swe_bench"]["axis_decision"]
    assert decision["budget_sources"] == {
        "cost_budget_usd": "tham số cost_budget_usd khi nhập"}


@pytest.mark.parametrize("axis", ["Đúng việc", "Phân tích"])
def test_swe_override_expected_files_axes_use_gold_patch(tmp_path, axis):
    result = import_swe_variant(tmp_path, axis=axis)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == axis and task.expected_files == ("calc.py",)
    decision = raw_task_yaml(result)["swe_bench"]["axis_decision"]
    assert decision["expected_files_source"] == "gold patch (file không phải test)"


def test_swe_override_expected_files_axis_test_only_patch(tmp_path):
    result = import_swe_variant(tmp_path, patch=TEST_ONLY_PATCH, axis="Đúng việc")
    assert result.skipped and "expected_files" in result.reason
    assert "task.yaml" in result.reason  # the skip names the manual fix path
    result = import_swe_variant(tmp_path, "out2", patch=TEST_ONLY_PATCH,
                                axis="Đúng việc", expected_files=["calc.py"])
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Đúng việc" and task.expected_files == ("calc.py",)
    decision = raw_task_yaml(result)["swe_bench"]["axis_decision"]
    assert decision["expected_files_source"] == "tham số expected_files khi nhập"


def test_swe_override_memory_needs_lesson_ref(tmp_path):
    result = import_swe_variant(tmp_path, axis="Trí nhớ")
    assert result.skipped and "lesson_ref" in result.reason
    assert "task.yaml" in result.reason
    result = import_swe_variant(tmp_path, "out2", axis="Trí nhớ",
                                lesson_ref="lessons/calc-median")
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Trí nhớ" and task.lesson_ref == "lessons/calc-median"


def test_swe_invalid_override_raises(tmp_path):
    base = tmp_path / "src"
    base.mkdir()
    repo, sha = make_sample_checkout(base)
    instance = load_swe_instance(base, base_commit=sha)

    def attempt(**kwargs):
        return bi.import_swebench(instance, tmp_path / "out",
                                  timeouts={"test": 60}, repo_checkout=repo, **kwargs)

    with pytest.raises(ValueError, match="không hợp lệ"):
        attempt(axis="Bogus")
    with pytest.raises(ValueError, match="không hợp lệ"):
        attempt(axis_by_repo={"sample/calc": "Bogus"})
    with pytest.raises(ValueError, match="không hợp lệ"):
        attempt(axis_by_instance={"sample__calc-1": "Bogus"})
    with pytest.raises(ValueError, match="par_seconds"):
        attempt(axis="Tốc độ", par_seconds=-1)
    with pytest.raises(ValueError, match="cost_budget_gpu_minutes"):
        attempt(axis="Chi phí", cost_budget_gpu_minutes=0)
    with pytest.raises(ValueError, match="cost_budget_usd"):
        attempt(axis="Chi phí", cost_budget_usd=-1)
    with pytest.raises(ValueError, match="expected_files"):
        attempt(axis="Đúng việc", expected_files=[""])
    with pytest.raises(ValueError, match="lesson_ref"):
        attempt(axis="Trí nhớ", lesson_ref="  ")


def test_swe_par_param_kept_for_default_axis(tmp_path):
    result = import_swe_variant(tmp_path, par_seconds=30)
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "default"
    assert raw_task_yaml(result)["par_seconds"] == 30.0


def test_parse_swe_axis_override_forms():
    assert bi.parse_swe_axis_override(None) == (None, {}, {})
    assert bi.parse_swe_axis_override("  ") == (None, {}, {})
    assert bi.parse_swe_axis_override("Suy luận") == ("Suy luận", {}, {})
    assert bi.parse_swe_axis_override("django/django=Suy luận") == (
        None, {"django/django": "Suy luận"}, {})
    assert bi.parse_swe_axis_override("Django/Django = Suy luận") == (
        None, {"django/django": "Suy luận"}, {})
    assert bi.parse_swe_axis_override("django__django-12345=Coding") == (
        None, {}, {"django__django-12345": "Coding"})
    assert bi.parse_swe_axis_override(
        "Ổn định, django/django=Suy luận, django__django-1=Coding") == (
        "Ổn định", {"django/django": "Suy luận"}, {"django__django-1": "Coding"})
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.parse_swe_axis_override("Bogus")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.parse_swe_axis_override("django/django=Bogus")
    with pytest.raises(ValueError, match="hai lần"):
        bi.parse_swe_axis_override("django/django=Coding,django/django=Suy luận")
    with pytest.raises(ValueError, match="hai lần"):
        bi.parse_swe_axis_override("a__1=Coding,a__1=Suy luận")
    with pytest.raises(ValueError, match="hai trục toàn cục"):
        bi.parse_swe_axis_override("Coding,Suy luận")
    with pytest.raises(ValueError, match="rỗng"):
        bi.parse_swe_axis_override("Coding,")


def test_resolve_swe_axis_precedence():
    assert bi.resolve_swe_axis("sample/calc", "sample__calc-1") == ("Coding", "default", None)
    assert bi.resolve_swe_axis("sample/calc", "sample__calc-1", axis="Suy luận") == (
        "Suy luận", "override", None)
    assert bi.resolve_swe_axis("Sample/Calc", "sample__calc-1", axis="Ổn định",
                               axis_by_repo={"sample/calc": "Suy luận"}) == (
        "Suy luận", "override_repo", "sample/calc")
    assert bi.resolve_swe_axis("sample/calc", "sample__calc-1", axis="Ổn định",
                               axis_by_repo={"sample/calc": "Suy luận"},
                               axis_by_instance={"sample__calc-1": "Coding"}) == (
        "Coding", "override_instance", "sample__calc-1")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.resolve_swe_axis("sample/calc", "x__1", axis="Bogus")


def test_imported_swe_tasks_stamp_v2_axes_counts(tmp_path):
    """Item 3 proof: import a SWE sample set -> every task carries an
    axis -> a mock run through the real driver stamps v2 axes_counts
    with the right Coding count."""
    from poc.kaggle_worker.cli import write_bench_criteria

    dest_root = tmp_path / "bench-tasks"
    base = tmp_path / "src"
    base.mkdir()
    repo, sha = make_sample_checkout(base)
    for i in (1, 2, 3):
        instance = load_swe_instance(base, base_commit=sha)
        instance["instance_id"] = f"sample__calc-{i}"
        result = bi.import_swebench(instance, dest_root,
                                    timeouts={"setup": 600, "test": 300},
                                    repo_checkout=repo)
        assert result.ok, result.reason
        assert result.axis == "Coding" and result.axis_source == "default"
    instance = load_swe_instance(base, base_commit=sha)
    instance["instance_id"] = "sample__calc-4"
    result = bi.import_swebench(instance, dest_root,
                                timeouts={"setup": 600, "test": 300},
                                repo_checkout=repo, axis="Suy luận")
    assert result.ok, result.reason
    loaded = [r for r in bl.discover_tasks(dest_root) if r.task]
    assert len(loaded) == 4
    assert all(r.task.axis for r in loaded)  # no task without a primary axis
    v1_tasks = {r.task.id: r.task for r in loaded}
    outcomes = [
        {"id": "sample__calc-1", "passed": True, "wall_seconds": 10},
        {"id": "sample__calc-2", "passed": True, "wall_seconds": 10},
        {"id": "sample__calc-3", "passed": False, "wall_seconds": 10},
        {"id": "sample__calc-4", "passed": True, "wall_seconds": 10},
    ]
    out = tmp_path / "run1"
    out.mkdir()
    criteria = write_bench_criteria(
        {"models": {"mock-model": {"v1": outcomes}}}, out,
        state_dir=tmp_path, network=None, gate_set="gate-v1", v1_tasks=v1_tasks)
    record = criteria["runs"][0]
    assert record["criteria_version"] == "v2"
    assert record["axes_counts"]["Coding"] == {"passed": 2, "total": 3}
    assert record["axes"]["Coding"] == 66.7
    assert record["axes_status"]["Coding"] == "ok"
    assert record["axes_counts"]["Suy luận"] == {"passed": 1, "total": 1}
    assert record["axes"]["Suy luận"] is None
    assert record["axes_status"]["Suy luận"] == "insufficient"
    assert record["overall"] == 66.7 and record["overall_axes"] == 1
    by_id = {t["task_id"]: t for t in record["tasks"]}
    assert by_id["sample__calc-1"]["axis"] == "Coding"
    assert by_id["sample__calc-3"]["checker_passed"] is False
    assert by_id["sample__calc-4"]["axis"] == "Suy luận"


def test_import_tb_keeps_tests_verbatim_and_dockerfile(tmp_path):
    src = copy_tb_source(tmp_path)
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.ok, result.reason
    dest = result.dest
    assert (dest / "tests" / "test_outputs.py").read_text(encoding="utf-8") == \
        (src / "tests" / "test_outputs.py").read_text(encoding="utf-8")
    assert (dest / "Dockerfile").read_text(encoding="utf-8") == \
        (src / "Dockerfile").read_text(encoding="utf-8")
    assert (dest / "run-tests.sh").read_text(encoding="utf-8") == \
        (src / "run-tests.sh").read_text(encoding="utf-8")
    # files/ exists but is EMPTY: the TB starting state lives in the image.
    assert (dest / "files").is_dir() and not any((dest / "files").iterdir())
    # solution.sh is a script, not a file patch: kept as reference only.
    assert (dest / "tb-solution" / "solution.sh").read_text(encoding="utf-8") == \
        (src / "solution.sh").read_text(encoding="utf-8")
    assert not list(dest.glob("solution.*"))


def test_imported_tb_task_passes_with_reference_solution(tmp_path):
    """The sample is real: solve.sh makes the hidden tests pass."""
    import subprocess
    src = copy_tb_source(tmp_path)
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.ok, result.reason
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["sh", str(src / "solution.sh")], cwd=work, check=True)
    run = subprocess.run([sys.executable, "-m", "pytest", "-q",
                          str(result.dest / "tests" / "test_outputs.py")],
                         cwd=work, capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def test_import_tb_uses_tb_timeout_defaults_with_warning(tmp_path):
    src = copy_tb_source(tmp_path)
    data = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8"))
    del data["max_agent_timeout_sec"]
    del data["max_test_timeout_sec"]
    (src / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.timeouts == {"agent": bi.TB_DEFAULT_AGENT_TIMEOUT_SEC,
                             "test": bi.TB_DEFAULT_TEST_TIMEOUT_SEC}
    assert any("mặc định của Terminal-Bench" in w for w in result.warnings)


def test_import_tb_task_id_override(tmp_path):
    src = copy_tb_source(tmp_path)
    result = bi.import_terminal_bench(src, tmp_path / "out", task_id="my-tb-task")
    assert result.ok, result.reason
    assert result.task_id == "my-tb-task"
    assert (tmp_path / "out" / "my-tb-task").is_dir()


# ---------------------------------------------------------------- skips
def test_import_tb_skips_when_not_a_tb_task(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    result = bi.import_terminal_bench(empty, tmp_path / "out")
    assert result.skipped and result.task_id == "empty"
    assert "task.yaml" in result.reason


def test_import_tb_skips_without_instruction(tmp_path):
    src = copy_tb_source(tmp_path)
    data = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8"))
    del data["instruction"]
    (src / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped
    assert "instruction" in result.reason


def test_import_tb_skips_non_pytest_parser(tmp_path):
    src = copy_tb_source(tmp_path)
    data = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8"))
    data["parser_name"] = "swebench"
    (src / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped
    assert "swebench" in result.reason and "pytest" in result.reason


def test_import_tb_skips_without_tests_or_dockerfile(tmp_path):
    src = copy_tb_source(tmp_path)
    shutil.rmtree(src / "tests")
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped and "tests/" in result.reason

    src = copy_tb_source(tmp_path, "tb-hello2")
    (src / "Dockerfile").unlink()
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped and "Dockerfile" in result.reason


def test_import_tb_skips_bad_timeout(tmp_path):
    src = copy_tb_source(tmp_path)
    data = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8"))
    data["max_test_timeout_sec"] = -5
    (src / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    result = bi.import_terminal_bench(src, tmp_path / "out")
    assert result.skipped and "max_test_timeout_sec" in result.reason


def test_import_tb_skips_existing_dest(tmp_path):
    src = copy_tb_source(tmp_path)
    first = bi.import_terminal_bench(src, tmp_path / "out")
    assert first.ok, first.reason
    second = bi.import_terminal_bench(src, tmp_path / "out")
    assert second.skipped and "đã có thư mục trên đĩa" in second.reason


# ---------------------------------------------------------------- TB primary axis (chuẩn v2)
DELETE = object()


def make_tb_variant(tmp_path: Path, name: str, **overrides) -> Path:
    """A tb-hello copy whose task.yaml carries the given TB metadata
    (``DELETE`` removes a key)."""
    src = copy_tb_source(tmp_path, name)
    path = src / "task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key, value in overrides.items():
        if value is DELETE:
            data.pop(key, None)
        else:
            data[key] = value
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return src


def import_variant(tmp_path: Path, name: str = "tb-variant", out: str = "out", **kwargs):
    overrides = kwargs.pop("overrides", {})
    src = make_tb_variant(tmp_path, name, **overrides)
    return bi.import_terminal_bench(src, tmp_path / out, **kwargs)


def raw_task_yaml(result) -> dict:
    return yaml.safe_load((result.dest / "task.yaml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("category,expected", [
    ("software-engineering", "Coding"),
    ("scripting", "Coding"),
    ("debugging", "Coding"),
    ("data-science", "Coding"),
    ("data-processing", "Coding"),
    ("machine-learning", "Coding"),
    ("model-training", "Coding"),
    ("system-administration", "Coding"),
    ("file-operations", "Coding"),
    ("mathematics", "Suy luận"),
    ("scientific-computing", "Suy luận"),
    ("security", "Suy luận"),
    ("games", "Suy luận"),
])
def test_tb_category_axis_map(tmp_path, category, expected):
    result = import_variant(tmp_path, overrides={"category": category, "tags": []})
    assert result.ok, result.reason
    assert result.axis == expected and result.axis_source == "category_map"
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == expected and task.axes == (expected,)
    raw = raw_task_yaml(result)
    assert raw["axis"] == expected and "axes" not in raw
    assert raw["terminal_bench"]["axis_decision"] == {
        "axis": expected, "source": "category_map", "mapped_from": category}


@pytest.mark.parametrize("category", ["Software_Engineering", " DATA-SCIENCE ", "machine_learning"])
def test_tb_category_normalization(tmp_path, category):
    result = import_variant(tmp_path, overrides={"category": category, "tags": []})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "category_map"


def test_tb_unknown_category_defaults_to_coding_with_report(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "underwater-basket-weaving",
                                                 "tags": ["weaving"]})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "default"
    assert any("tb-variant" in w and "mặc định Coding" in w for w in result.warnings)
    raw = raw_task_yaml(result)
    assert raw["axis"] == "Coding" and "axes" not in raw
    assert raw["terminal_bench"]["axis_decision"]["source"] == "default"


def test_tb_missing_category_defaults_to_coding(tmp_path):
    result = import_variant(tmp_path, overrides={"category": DELETE, "tags": DELETE})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "default"
    assert any("mặc định Coding" in w for w in result.warnings)


def test_tb_tag_map_when_category_unmapped(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "misc-thing",
                                                 "tags": ["mathematics", "files"]})
    assert result.ok, result.reason
    assert result.axis == "Suy luận" and result.axis_source == "tag_map"
    result = import_variant(tmp_path, "tb-variant2", "out2",
                            overrides={"category": "misc-thing", "tags": ["coding"]})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "tag_map"


def test_tb_category_beats_tag(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "mathematics",
                                                 "tags": ["coding", "performance"]})
    assert result.ok, result.reason
    assert result.axis == "Suy luận" and result.axis_source == "category_map"


def test_tb_speed_category_with_expert_estimate_gets_par(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "performance", "tags": [],
                                                 "expert_time_estimate_min": 2})
    assert result.ok, result.reason
    assert result.axis == "Tốc độ" and result.axis_source == "category_map"
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Tốc độ" and task.par_seconds == 120.0
    raw = raw_task_yaml(result)
    assert raw["par_seconds"] == 120.0
    assert raw["terminal_bench"]["axis_decision"]["par_source"] == "expert_time_estimate_min × 60"


def test_tb_speed_par_from_explicit_tb_field(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "optimization", "tags": [],
                                                 "par_time_sec": 45})
    assert result.ok, result.reason
    assert bl.load_task_or_raise(result.dest).par_seconds == 45.0


def test_tb_speed_without_par_downgrades_to_coding(tmp_path):
    # max_agent_timeout_sec (120 in the fixture) is a cap, not a par:
    # without an expert estimate the mapped Tốc độ task downgrades.
    result = import_variant(tmp_path, overrides={"category": "performance", "tags": []})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "downgraded_no_par"
    assert any("hạ về Coding" in w and "Tốc độ" in w for w in result.warnings)
    raw = raw_task_yaml(result)
    assert raw["axis"] == "Coding" and "par_seconds" not in raw
    assert raw["terminal_bench"]["axis_decision"]["source"] == "downgraded_no_par"


def test_tb_non_finite_expert_estimate_never_becomes_par(tmp_path):
    # b5-review R2: expert_time_estimate_min: .inf used to produce
    # par_seconds: inf (Tốc độ always passed). A broken estimate is not
    # a par: the table-mapped task downgrades with the field named, and
    # no .inf reaches task.yaml (provenance included).
    import math
    result = import_variant(tmp_path, overrides={
        "category": "performance", "tags": [],
        "expert_time_estimate_min": math.inf})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "downgraded_no_par"
    assert any("expert_time_estimate_min" in w and "hạ về Coding" in w
               for w in result.warnings)
    raw_text = (result.dest / "task.yaml").read_text(encoding="utf-8")
    assert ".inf" not in raw_text and ".nan" not in raw_text
    raw = raw_task_yaml(result)
    assert "par_seconds" not in raw
    assert "expert_time_estimate_min" not in raw["terminal_bench"]
    # An explicit Tốc độ override on the same broken source skips with
    # the broken field named instead of importing an infinite par.
    result = import_variant(tmp_path, "tb-variant2", "out2", overrides={
        "category": "scripting", "tags": [],
        "expert_time_estimate_min": math.nan}, axis="Tốc độ")
    assert result.skipped
    assert "expert_time_estimate_min" in result.reason
    assert "par_seconds" in result.reason


def test_tb_non_finite_import_parameters_raise(tmp_path):
    import math
    src = make_tb_variant(tmp_path, "tb-nf", category="scripting", tags=[])
    with pytest.raises(ValueError, match="par_seconds"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Tốc độ",
                                 par_seconds=math.inf)
    with pytest.raises(ValueError, match="cost_budget_usd"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Chi phí",
                                 cost_budget_usd=math.nan)
    with pytest.raises(ValueError, match="cost_budget_gpu_minutes"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Chi phí",
                                 cost_budget_gpu_minutes=math.inf)


def test_tb_non_finite_timeout_skips(tmp_path):
    import math
    result = import_variant(tmp_path, overrides={
        "category": "scripting", "tags": [],
        "max_agent_timeout_sec": math.inf})
    assert result.skipped and "max_agent_timeout_sec" in result.reason


def test_tb_non_finite_budget_field_skips_cost_axis(tmp_path):
    import math
    result = import_variant(tmp_path, overrides={
        "category": "scripting", "tags": [],
        "cost_budget_usd": math.inf}, axis="Chi phí")
    assert result.skipped
    assert "cost_budget_usd" in result.reason


def test_swe_non_finite_parameters_raise(tmp_path):
    import math
    with pytest.raises(ValueError, match="timeouts"):
        bi.import_swebench({"repo": "sample/calc", "instance_id": "sample__calc-1"},
                           tmp_path / "out0",
                           timeouts={"agent": math.inf, "test": 30})
    with pytest.raises(ValueError, match="par_seconds"):
        import_swe_variant(tmp_path, "out1", axis="Tốc độ", par_seconds=math.nan)
    with pytest.raises(ValueError, match="cost_budget_usd"):
        import_swe_variant(tmp_path, "out2", axis="Chi phí", cost_budget_usd=math.inf)


def test_tb_speed_tag_without_par_downgrades_to_coding(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "misc-thing",
                                                 "tags": ["performance"]})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "downgraded_no_par"


def test_tb_axis_override_wins_over_map(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "mathematics", "tags": []},
                            axis="Coding")
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "override"
    assert raw_task_yaml(result)["axis"] == "Coding"


def test_tb_axis_override_by_category(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "mathematics", "tags": []},
                            axis_by_category={"mathematics": "Coding"})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "override_category"
    result = import_variant(tmp_path, "tb-variant2", "out2",
                            overrides={"category": "mathematics", "tags": []},
                            axis_by_category={"debugging": "Coding"})
    assert result.ok, result.reason
    assert result.axis == "Suy luận" and result.axis_source == "category_map"


def test_tb_axis_override_category_beats_global(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "mathematics", "tags": []},
                            axis="Ổn định", axis_by_category={"mathematics": "Coding"})
    assert result.ok, result.reason
    assert result.axis == "Coding" and result.axis_source == "override_category"


def test_tb_override_speed_without_par_skips(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            axis="Tốc độ")
    assert result.skipped and "par_seconds" in result.reason
    assert result.axis == "Tốc độ" and result.axis_source == "override"


def test_tb_override_speed_with_par_param_or_expert_estimate(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            axis="Tốc độ", par_seconds=90)
    assert result.ok, result.reason
    assert bl.load_task_or_raise(result.dest).par_seconds == 90.0
    result = import_variant(tmp_path, "tb-variant2", "out2",
                            overrides={"category": "scripting", "tags": [],
                                       "expert_time_estimate_min": 1.5},
                            axis="Tốc độ")
    assert result.ok, result.reason
    assert bl.load_task_or_raise(result.dest).par_seconds == 90.0


def test_tb_override_cost_needs_budget(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "machine-learning", "tags": []},
                            axis="Chi phí")
    assert result.skipped and "cost_budget_gpu_minutes" in result.reason
    assert "cost_budget_usd" in result.reason
    result = import_variant(tmp_path, "tb-variant2", "out2",
                            overrides={"category": "machine-learning", "tags": []},
                            axis="Chi phí", cost_budget_gpu_minutes=2.5)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Chi phí" and task.cost_budget_gpu_minutes == 2.5
    result = import_variant(tmp_path, "tb-variant3", "out3",
                            overrides={"category": "machine-learning", "tags": []},
                            axis="Chi phí", cost_budget_usd=0.4)
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Chi phí" and task.cost_budget_usd == 0.4
    assert task.cost_budget_gpu_minutes is None


@pytest.mark.parametrize("axis,field", [("Phân tích", "expected_files"),
                                        ("Đúng việc", "expected_files"),
                                        ("Trí nhớ", "lesson_ref")])
def test_tb_override_axis_without_required_field_skips(tmp_path, axis, field):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []}, axis=axis)
    assert result.skipped and field in result.reason
    # The skip names the way out: supply the field at import.
    assert "cấp khi nhập" in result.reason


@pytest.mark.parametrize("axis", ["Phân tích", "Đúng việc"])
def test_tb_override_expected_files_param_imports(tmp_path, axis):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            axis=axis, expected_files=["out/report.txt"])
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == axis and task.expected_files == ("out/report.txt",)
    raw = raw_task_yaml(result)
    assert raw["terminal_bench"]["axis_decision"]["expected_files_source"] == (
        "tham số expected_files khi nhập")


def test_tb_override_memory_with_lesson_ref_param_imports(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            axis="Trí nhớ", lesson_ref="lessons/hello-world")
    assert result.ok, result.reason
    task = bl.load_task_or_raise(result.dest)
    assert task.axis == "Trí nhớ" and task.lesson_ref == "lessons/hello-world"
    raw = raw_task_yaml(result)
    assert raw["terminal_bench"]["axis_decision"]["lesson_source"] == (
        "tham số lesson_ref khi nhập")


def test_tb_expected_files_lesson_params_kept_for_other_axis(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            expected_files=["a.txt"], lesson_ref="lessons/a")
    assert result.ok, result.reason
    assert result.axis == "Coding"
    raw = raw_task_yaml(result)
    assert raw["expected_files"] == ["a.txt"] and raw["lesson_ref"] == "lessons/a"


def test_tb_malformed_expected_files_lesson_ref_raise(tmp_path):
    src = make_tb_variant(tmp_path, "tb-variant")
    with pytest.raises(ValueError, match="expected_files"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Đúng việc", expected_files=[""])
    with pytest.raises(ValueError, match="expected_files"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Đúng việc", expected_files=[])
    with pytest.raises(ValueError, match="lesson_ref"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Trí nhớ", lesson_ref="  ")


@pytest.mark.parametrize("axis", ["Suy luận", "Ổn định", "Coding"])
def test_tb_override_fieldless_axes_import(tmp_path, axis):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []}, axis=axis)
    assert result.ok, result.reason
    assert bl.load_task_or_raise(result.dest).axis == axis


def test_tb_invalid_override_raises(tmp_path):
    src = make_tb_variant(tmp_path, "tb-variant")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Bogus")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.import_terminal_bench(src, tmp_path / "out", axis_by_category={"x": "Bogus"})
    with pytest.raises(ValueError, match="par_seconds"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Tốc độ", par_seconds=-1)
    with pytest.raises(ValueError, match="cost_budget_gpu_minutes"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Chi phí", cost_budget_gpu_minutes=0)
    with pytest.raises(ValueError, match="cost_budget_usd"):
        bi.import_terminal_bench(src, tmp_path / "out", axis="Chi phí", cost_budget_usd=-1)


def test_tb_par_param_kept_for_other_axis(tmp_path):
    result = import_variant(tmp_path, overrides={"category": "scripting", "tags": []},
                            par_seconds=30)
    assert result.ok, result.reason
    assert result.axis == "Coding"
    assert raw_task_yaml(result)["par_seconds"] == 30.0


def test_parse_axis_override_forms():
    assert bi.parse_axis_override(None) == (None, {})
    assert bi.parse_axis_override("  ") == (None, {})
    assert bi.parse_axis_override("Suy luận") == ("Suy luận", {})
    assert bi.parse_axis_override("debugging=Coding") == (None, {"debugging": "Coding"})
    assert bi.parse_axis_override("Coding, mathematics = Suy luận") == (
        "Coding", {"mathematics": "Suy luận"})
    assert bi.parse_axis_override("Software_Engineering=Coding") == (
        None, {"software-engineering": "Coding"})
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.parse_axis_override("Bogus")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.parse_axis_override("debugging=Bogus")
    with pytest.raises(ValueError, match="hai lần"):
        bi.parse_axis_override("debugging=Coding,debugging=Suy luận")
    with pytest.raises(ValueError, match="hai trục toàn cục"):
        bi.parse_axis_override("Coding,Suy luận")
    with pytest.raises(ValueError, match="rỗng"):
        bi.parse_axis_override("Coding,")


def test_resolve_tb_axis_alias_entries_and_first_tag_wins():
    # Alias spellings in the tables (ml/math/speed...) resolve like their
    # long forms, tags normalize like categories, and the FIRST matching
    # tag in declared order decides — tag order is part of the decision.
    assert bi.resolve_tb_axis("ml", []) == ("Coding", "category_map", "ml")
    assert bi.resolve_tb_axis("math", []) == ("Suy luận", "category_map", "math")
    assert bi.resolve_tb_axis("performance-optimization", []) == (
        "Tốc độ", "category_map", "performance-optimization")
    assert bi.resolve_tb_axis("speed", []) == ("Tốc độ", "category_map", "speed")
    assert bi.resolve_tb_axis("nope", ["algorithm"]) == ("Suy luận", "tag_map", "algorithm")
    assert bi.resolve_tb_axis("nope", ["cryptography"]) == ("Suy luận", "tag_map", "cryptography")
    assert bi.resolve_tb_axis("nope", ["efficiency"]) == ("Tốc độ", "tag_map", "efficiency")
    assert bi.resolve_tb_axis("nope", ["Machine_Learning"]) == ("Coding", "tag_map", "machine-learning")
    assert bi.resolve_tb_axis("nope", ["coding", "chess"]) == ("Coding", "tag_map", "coding")
    assert bi.resolve_tb_axis("nope", ["chess", "coding"]) == ("Suy luận", "tag_map", "chess")
    # A lone string tags counts as that one tag (b5-syn, closing the
    # review's silent-drop hole); other junk never crashes the resolver.
    assert bi.resolve_tb_axis("nope", "chess") == ("Suy luận", "tag_map", "chess")
    assert bi.resolve_tb_axis("nope", 42) == ("Coding", "default", "nope")
    assert bi.resolve_tb_axis("nope", [42, None, "chess"]) == ("Suy luận", "tag_map", "chess")


def test_resolve_tb_axis_precedence():
    assert bi.resolve_tb_axis("mathematics", ["coding"]) == ("Suy luận", "category_map", "mathematics")
    assert bi.resolve_tb_axis("nope", ["files", "chess"]) == ("Suy luận", "tag_map", "chess")
    assert bi.resolve_tb_axis("nope", []) == ("Coding", "default", "nope")
    assert bi.resolve_tb_axis(None, None) == ("Coding", "default", None)
    assert bi.resolve_tb_axis("mathematics", [], axis="Coding",
                              axis_by_category={"mathematics": "Ổn định"}) == (
        "Ổn định", "override_category", "mathematics")
    with pytest.raises(ValueError, match="không hợp lệ"):
        bi.resolve_tb_axis("x", [], axis="Bogus")


def test_imported_tb_tasks_stamp_v2_axes_counts(tmp_path):
    """Item 3 proof: import a TB sample set -> every task carries an
    axis -> a mock run through the real driver stamps v2 axes_counts."""
    from poc.kaggle_worker.cli import write_bench_criteria

    dest_root = tmp_path / "bench-tasks"
    for i in (1, 2, 3):
        src = make_tb_variant(tmp_path, f"tb-math-{i}", category="mathematics", tags=[])
        result = bi.import_terminal_bench(src, dest_root)
        assert result.ok, result.reason
    src = make_tb_variant(tmp_path, "tb-speed-1", category="performance", tags=[],
                          expert_time_estimate_min=2)
    assert bi.import_terminal_bench(src, dest_root).ok
    loaded = [r for r in bl.discover_tasks(dest_root) if r.task]
    assert len(loaded) == 4
    assert all(r.task.axis for r in loaded)  # no task without a primary axis
    v1_tasks = {r.task.id: r.task for r in loaded}
    outcomes = [
        {"id": "tb-math-1", "passed": True, "wall_seconds": 10},
        {"id": "tb-math-2", "passed": True, "wall_seconds": 10},
        {"id": "tb-math-3", "passed": False, "wall_seconds": 10},
        # Checker passes but 200s > par 120s: not a Tốc độ pass.
        {"id": "tb-speed-1", "passed": True, "wall_seconds": 200},
    ]
    out = tmp_path / "run1"
    out.mkdir()
    criteria = write_bench_criteria(
        {"models": {"mock-model": {"v1": outcomes}}}, out,
        state_dir=tmp_path, network=None, gate_set="gate-v1", v1_tasks=v1_tasks)
    record = criteria["runs"][0]
    assert record["criteria_version"] == "v2"
    assert record["axes_counts"]["Suy luận"] == {"passed": 2, "total": 3}
    assert record["axes"]["Suy luận"] == 66.7
    assert record["axes_status"]["Suy luận"] == "ok"
    assert record["axes_counts"]["Tốc độ"] == {"passed": 0, "total": 1}
    assert record["axes"]["Tốc độ"] is None
    assert record["axes_status"]["Tốc độ"] == "insufficient"
    assert record["overall"] == 66.7 and record["overall_axes"] == 1
    by_id = {t["task_id"]: t for t in record["tasks"]}
    assert by_id["tb-speed-1"]["axis"] == "Tốc độ"
    assert by_id["tb-speed-1"]["checker_passed"] is True
    assert by_id["tb-speed-1"]["passed"] is False
    assert by_id["tb-speed-1"]["par_seconds"] == 120.0


# ---------------------------------------------------------------- instance input (F5: CLI + web share this)
def test_parse_swebench_instances_single_object_array_and_jsonl():
    one = json.dumps({"instance_id": "a__1", "repo": "x/y"})
    assert bi.parse_swebench_instances(one) == [{"instance_id": "a__1", "repo": "x/y"}]
    assert bi.parse_swebench_instances(f"[{one}, {json.dumps({'instance_id': 'b__2'})}]")[1]["instance_id"] == "b__2"
    assert bi.parse_swebench_instances(one + "\n" + json.dumps({"instance_id": "b__2"}) + "\n")[0]["instance_id"] == "a__1"


def test_parse_swebench_instances_rejects_bad_input():
    with pytest.raises(ValueError, match="trống"):
        bi.parse_swebench_instances("   ")
    with pytest.raises(ValueError, match="lỗi cú pháp"):
        bi.parse_swebench_instances("not json at all")
    with pytest.raises(ValueError, match="JSON object"):
        bi.parse_swebench_instances(json.dumps(["a", "b"]))


def test_pick_swebench_instance_rules():
    only = [{"instance_id": "a__1"}]
    assert bi.pick_swebench_instance(only)["instance_id"] == "a__1"
    two = only + [{"instance_id": "b__2"}]
    assert bi.pick_swebench_instance(two, "b__2")["instance_id"] == "b__2"
    with pytest.raises(ValueError, match="--instance-id"):
        bi.pick_swebench_instance(two)
    with pytest.raises(ValueError, match="không có instance 'zzz'"):
        bi.pick_swebench_instance(two, "zzz")
    with pytest.raises(ValueError, match="không có instance"):
        bi.pick_swebench_instance([])


def test_load_swebench_instance_file_picks_by_id(tmp_path):
    path = tmp_path / "instances.jsonl"
    path.write_text(json.dumps({"instance_id": "a__1"}) + "\n" + json.dumps({"instance_id": "b__2"}) + "\n",
                    encoding="utf-8")
    assert bi.load_swebench_instance_file(path, "b__2")["instance_id"] == "b__2"
    with pytest.raises(ValueError, match="không đọc được file instance"):
        bi.load_swebench_instance_file(tmp_path / "no-such.json")


def test_tb_string_tags_counts_as_one_tag(tmp_path):
    """``tags: performance`` (a lone string, not a YAML list) still maps
    through TB_TAG_AXIS instead of silently falling to the Coding
    default; a non-list non-string tags shape warns and maps nothing."""
    result = import_variant(tmp_path, overrides={
        "category": "mystery", "tags": "performance",
        "expert_time_estimate_min": 5})
    assert result.ok and result.axis == "Tốc độ" and result.axis_source == "tag_map"
    loaded = bl.load_task_dir(result.dest)
    assert loaded.ok and loaded.task.par_seconds == 300.0

    result = import_variant(tmp_path, "tb-variant2", "out2", overrides={
        "category": "mystery", "tags": 42})
    assert result.ok and result.axis == "Coding" and result.axis_source == "default"
    assert any("tags" in w and "không dùng khi gán trục" in w for w in result.warnings)
