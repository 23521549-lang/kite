"""CLI `kite bench import` (F5): both importers usable from the command line,
Terminal-Bench first, SWE-bench second; a skip is reported, not silent."""

from __future__ import annotations

from pathlib import Path
import json
import shutil
import sys

import yaml


PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT))

from poc.kaggle_worker import bench_loader as bl  # noqa: E402
from poc.kaggle_worker.cli import main  # noqa: E402
from tests.poc.kaggle_worker.test_bench_importers import (  # noqa: E402
    load_swe_instance, make_sample_checkout)

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "bench"


def invoke(args, capsys):
    result = main(args)
    captured = capsys.readouterr()
    return result, captured.out, captured.err


def config_args(tmp_path: Path) -> list[str]:
    return ["--config", str(tmp_path / "config.yaml")]


def test_import_terminal_bench_cli_end_to_end(tmp_path, capsys):
    src = tmp_path / "tb-hello"
    shutil.copytree(FIXTURES_DIR / "tb-hello", src)
    code, out, err = invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["ok"] and result["task_id"] == "tb-hello" and result["source"] == "terminal-bench"
    assert not result["skipped"] and result["reason"] is None
    dest = Path(result["dest"])
    assert dest == tmp_path / "bench-tasks" / "tb-hello"
    loaded = bl.load_task_dir(dest)
    assert loaded.ok, loaded.errors
    assert loaded.task.kind == "terminal" and loaded.task.axes == ("Coding",)
    # The imported task is visible to the bench run's own discovery.
    assert [r.task.id for r in bl.discover_tasks(tmp_path / "bench-tasks") if r.task] == ["tb-hello"]


def test_import_terminal_bench_cli_second_import_skips(tmp_path, capsys):
    src = tmp_path / "tb-hello"
    shutil.copytree(FIXTURES_DIR / "tb-hello", src)
    assert invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)[0] == 0
    code, out, _ = invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)
    assert code == 1
    result = json.loads(out)
    assert result["skipped"] and "đã tồn tại" in result["reason"]


def test_import_terminal_bench_cli_task_id_override(tmp_path, capsys):
    src = tmp_path / "tb-hello"
    shutil.copytree(FIXTURES_DIR / "tb-hello", src)
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--task-id", "hello-renamed"], capsys)
    assert code == 0, err
    assert json.loads(out)["task_id"] == "hello-renamed"
    assert bl.load_task_dir(tmp_path / "bench-tasks" / "hello-renamed").ok


def test_import_swebench_cli_end_to_end(tmp_path, capsys):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    instance_file = tmp_path / "instance.json"
    instance_file.write_text(json.dumps(instance), encoding="utf-8")
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo)], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["ok"] and result["task_id"] == "sample__calc-1" and result["source"] == "swe-bench"
    assert result["axis"] == "Coding" and result["axis_source"] == "default"
    loaded = bl.load_task_dir(Path(result["dest"]))
    assert loaded.ok, loaded.errors
    assert loaded.task.kind == "repo"
    assert loaded.task.axis == "Coding" and loaded.task.axes == ("Coding",)
    assert loaded.task.timeouts == {"agent": 360.0, "test": 60.0}


def test_import_swebench_cli_missing_checkout_and_bad_json(tmp_path, capsys):
    instance_file = tmp_path / "instance.json"
    instance_file.write_text(json.dumps({"instance_id": "x__1"}), encoding="utf-8")
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(tmp_path / "no-such-repo")], capsys)
    assert code == 1 and "--repo-checkout" in err
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    repo, _ = make_sample_checkout(tmp_path)
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(bad), "--repo-checkout", str(repo)], capsys)
    assert code == 1 and "lỗi cú pháp" in err


def tb_source_with(tmp_path: Path, name: str = "tb-hello", **overrides) -> Path:
    src = tmp_path / name
    shutil.copytree(FIXTURES_DIR / "tb-hello", src)
    path = src / "task.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data.update(overrides)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return src


def test_import_terminal_bench_cli_axis_from_category_map(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="mathematics", tags=[])
    code, out, err = invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Suy luận" and result["axis_source"] == "category_map"
    loaded = bl.load_task_dir(Path(result["dest"]))
    assert loaded.ok and loaded.task.axis == "Suy luận" and loaded.task.axes == ("Suy luận",)


def test_import_terminal_bench_cli_axis_override(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="mathematics", tags=[])
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Coding"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Coding" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.axis == "Coding"


def test_import_terminal_bench_cli_axis_override_by_category(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="mathematics", tags=[])
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "mathematics=Ổn định"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Ổn định" and result["axis_source"] == "override_category"


def test_import_terminal_bench_cli_unknown_category_reports_default(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="underwater-basket-weaving", tags=[])
    code, out, err = invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Coding" and result["axis_source"] == "default"
    assert any("mặc định Coding" in w for w in result["warnings"])


def test_import_terminal_bench_cli_bad_axis_rejected(tmp_path, capsys):
    src = tb_source_with(tmp_path)
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Bogus"], capsys)
    assert code == 1 and "không hợp lệ" in err


def test_import_terminal_bench_cli_speed_needs_par(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="scripting", tags=[])
    code, out, _ = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Tốc độ"], capsys)
    assert code == 1
    result = json.loads(out)
    assert result["skipped"] and "par_seconds" in result["reason"]
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Tốc độ",
        "--par-seconds", "90"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Tốc độ" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.par_seconds == 90.0


def test_import_terminal_bench_cli_speed_map_downgrades_without_par(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="performance", tags=[])
    code, out, err = invoke(config_args(tmp_path) + ["bench", "import", "terminal-bench", str(src)], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Coding" and result["axis_source"] == "downgraded_no_par"
    assert any("hạ về Coding" in w for w in result["warnings"])


def test_import_terminal_bench_cli_cost_axis_with_usd_budget(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="machine-learning", tags=[])
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Chi phí",
        "--cost-budget-usd", "0.4"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Chi phí" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.cost_budget_usd == 0.4


def test_import_terminal_bench_cli_memory_axis_with_lesson_ref(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="scripting", tags=[])
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Trí nhớ"], capsys)
    assert code == 1
    assert json.loads(out)["skipped"] and "lesson_ref" in json.loads(out)["reason"]
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Trí nhớ",
        "--lesson-ref", "lessons/hello-world"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Trí nhớ" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.lesson_ref == "lessons/hello-world"


def test_import_terminal_bench_cli_analysis_axis_with_expected_files(tmp_path, capsys):
    src = tb_source_with(tmp_path, category="scripting", tags=[])
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Phân tích",
        "--expected-files", "out/report.txt, out/chart.png"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Phân tích"
    assert bl.load_task_dir(Path(result["dest"])).task.expected_files == (
        "out/report.txt", "out/chart.png")


def test_import_terminal_bench_cli_rejects_non_positive_par(tmp_path, capsys):
    src = tb_source_with(tmp_path)
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "terminal-bench", str(src), "--axis", "Tốc độ",
        "--par-seconds", "0"], capsys)
    assert code == 1 and "par-seconds" in err


def swe_instance_file(tmp_path: Path) -> tuple[Path, Path]:
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    instance_file = tmp_path / "instance.json"
    instance_file.write_text(json.dumps(instance), encoding="utf-8")
    return instance_file, repo


def test_import_swebench_cli_axis_override(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Suy luận"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Suy luận" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.axis == "Suy luận"


def test_import_swebench_cli_axis_override_by_repo_and_instance(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "sample/calc=Ổn định"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Ổn định" and result["axis_source"] == "override_repo"
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo),
        "--axis", "Ổn định,sample/calc=Suy luận,sample__calc-1=Coding",
        "--dest-root", str(tmp_path / "bench-tasks-2")], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Coding" and result["axis_source"] == "override_instance"


def test_import_swebench_cli_bad_axis_rejected(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Bogus"], capsys)
    assert code == 1 and "không hợp lệ" in err


def test_import_swebench_cli_speed_needs_par(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, out, _ = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Tốc độ"], capsys)
    assert code == 1
    result = json.loads(out)
    assert result["skipped"] and "par_seconds" in result["reason"]
    assert result["axis"] == "Tốc độ" and result["axis_source"] == "override"
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Tốc độ", "--par-seconds", "90"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Tốc độ" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.par_seconds == 90.0


def test_import_swebench_cli_cost_and_memory_axes(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, out, _ = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Chi phí"], capsys)
    assert code == 1
    assert "cost_budget_gpu_minutes" in json.loads(out)["reason"]
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Chi phí",
        "--cost-budget-usd", "0.4"], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Chi phí" and result["axis_source"] == "override"
    assert bl.load_task_dir(Path(result["dest"])).task.cost_budget_usd == 0.4
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Trí nhớ",
        "--lesson-ref", "lessons/calc-median",
        "--dest-root", str(tmp_path / "bench-tasks-2")], capsys)
    assert code == 0, err
    result = json.loads(out)
    assert result["axis"] == "Trí nhớ"
    assert bl.load_task_dir(Path(result["dest"])).task.lesson_ref == "lessons/calc-median"


def test_import_swebench_cli_expected_files_axis(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, out, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Đúng việc"], capsys)
    assert code == 0, err
    result = json.loads(out)
    loaded = bl.load_task_dir(Path(result["dest"]))
    assert loaded.task.axis == "Đúng việc"
    assert loaded.task.expected_files == ("calc.py",)  # from the gold patch


def test_import_swebench_cli_rejects_non_positive_par(tmp_path, capsys):
    instance_file, repo = swe_instance_file(tmp_path)
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--axis", "Tốc độ",
        "--par-seconds", "0"], capsys)
    assert code == 1 and "par-seconds" in err


def test_import_swebench_cli_rejects_non_positive_timeout(tmp_path, capsys):
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    instance_file = tmp_path / "instance.json"
    instance_file.write_text(json.dumps(instance), encoding="utf-8")
    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(instance_file),
        "--repo-checkout", str(repo), "--agent-timeout", "0"], capsys)
    assert code == 1 and "agent-timeout" in err


def test_import_cli_nonfinite_numbers_raise_config_error(tmp_path, capsys):
    """inf/NaN par/budget/timeout are refused at the CLI gate with a
    ConfigError naming the flag (exit 1, nothing imported) -- they must
    not slip past ``value <= 0`` into the importer as a bare ValueError."""
    src = tb_source_with(tmp_path, category="scripting", tags=[])
    for flag, value in (("--par-seconds", "inf"), ("--par-seconds", "nan"),
                        ("--cost-budget-usd", "inf"),
                        ("--cost-budget-gpu-minutes", "-inf")):
        code, _, err = invoke(config_args(tmp_path) + [
            "bench", "import", "terminal-bench", str(src),
            "--axis", "Tốc độ", f"{flag}={value}"], capsys)
        assert code == 1, (flag, value, err)
        assert flag in err and "hữu hạn" in err, err
    assert not (tmp_path / "bench-tasks").exists()

    code, _, err = invoke(config_args(tmp_path) + [
        "bench", "import", "swe-bench", str(tmp_path / "missing.json"),
        "--repo-checkout", str(tmp_path), "--agent-timeout", "inf"], capsys)
    assert code == 1 and "--agent-timeout" in err and "hữu hạn" in err, err
