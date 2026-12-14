"""``kite bench``: run the bench suites, write their criteria, apply results to routing.

Split out of ``cli.py``; ``cli`` imports it only when the bench command runs."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import math
from pathlib import Path
import re
import sys
import time
from collections.abc import Callable
from typing import Any

from .config import ConfigError, gateway_models, sandbox_settings_from_config
from .journal import Journal, task_usage
from .store import SQLiteSchedulerStore

from .cli import _db_path, _emit, _load_operator_config, _save_config


def v1_hidden_test_files(task, v1_tasks: dict) -> dict[str, str] | None:
    """Hidden tests of a v1 repo task, read from its task folder -- or ``None``.

    The contents are the same ones worker (b)'s dispatch exposes as
    ``outcome["hidden_files"]``: the task folder's ``tests/``. They must be injected
    from there, NOT through ``bench.hidden_files(task, source)``: that helper runs
    ``git show <fix>:<path>``, and a v1 RepoTask's ``fix`` is only a placeholder equal
    to ``base_commit`` (see the dispatch caveat in ``bench.py``), so any test file the
    real fix added does not exist at that commit and ``git show`` fails. A v1 code /
    terminal task needs no special case (its hidden tests already ride in
    ``CodeTask.hidden``), and every non-v1 task keeps the old ``bench.hidden_files``
    path -- hence ``None`` here means "not a v1 repo task, use the old path".
    """
    from . import bench
    from .bench_loader import read_dir_files, task_dir_of

    if not isinstance(task, bench.RepoTask):
        return None
    bench_task = v1_tasks.get(task.id)
    if bench_task is None or bench_task.kind != "repo":
        return None
    task_dir = task_dir_of(bench_task)
    if task_dir is None:
        return None
    return read_dir_files(task_dir / "tests")


def write_bench_criteria(results: dict, out: Path, *, state_dir: Path, network: dict,
                         gate_set: str | None, bench_root=None, worker: str = "",
                         v1_tasks: dict | None = None) -> dict:
    """Stamp the v2 criteria block into this run's ``results.json``.

    One record per model, all through ``bench_criteria`` (never recomputed
    by hand): each task votes pass/fail on its ONE primary axis, an axis
    score is the pass rate of its tasks, an axis with fewer than 3 tasks
    is ``None`` ("chưa đủ dữ liệu"), and the overall is the mean of the
    axes that have data (``overall_axes`` says how many). A vote's
    identity is ``(suite, task_id)``: an outcome votes only for a task
    of its OWN suite that declared an axis before the run -- a v1
    outcome for a task in ``v1_tasks`` (the set being scored; the
    task's axis wins over the outcome's, a legacy ``axes`` declaration
    votes only through its recorded migration), a lead outcome for a
    scenario in the code-declared registry. The old code suite declares
    no axis, so its outcomes never vote and never borrow another
    suite's axis through a colliding id. One task, one vote:
    duplicates keep the first valid vote (lead registry ids win a
    cross-suite collision) and counts count tasks, never outcomes.
    Every outcome that does not vote is recorded in the stamp's
    ``unscored_outcomes`` with its reason.
    Per-axis pass rules: Tốc độ also needs ``wall_seconds <= par_seconds``,
    Chi phí also needs every declared budget the worker measured to be
    within budget -- GPU minutes from the outcome's ``gpu_seconds``, USD
    from the relay spend journal lines tagged with the task's run id
    (the per-task split of the spend ledger; the outcome's ``usd`` is
    the fallback when the journal has no line for the task) -- with at
    least one budget really graded, so a worker reporting no cost
    measurement fails Chi phí and the stamp records the missing
    measurement (``cost_missing_measurements``; a measurement or budget
    that is present but broken -- inf/NaN/negative/not a number -- is
    named in ``invalid_measurements``/``invalid_budgets`` and the stamp
    carries cleaned finite values or ``None``, never inf/NaN), Ổn định
    also needs no infrastructure error/rerun in the task's own
    execution (gateway journal tags: the task's tag, its ``-r`` rerun,
    its ``-t2`` second try, its ``-bN`` best-of-N helpers -- plus
    outcome infra fields).
    Outcomes with no
    primary axis (old code suite) contribute nothing; an all-``None``
    record is still stamped. Previous runs' stamps are read for the
    official summary only -- v1 stamps keep their v1 numbers and never mix
    into the v2 official (version separation in ``bench_criteria``).
    A networked run is stamped with ``gate_set=None``, so the official
    summary never mixes it into the gate set. Returns the ``criteria`` dict.
    """
    import math

    from . import bench, bench_criteria as bc, bench_stats

    v1_tasks = v1_tasks or {}
    previous: list[dict] = []
    bench_dir = Path(state_dir) / "bench"
    if bench_dir.is_dir():
        for path in sorted(bench_dir.glob("*/results.json")):
            if path.parent.resolve() == Path(out).resolve():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            # Junk shapes are skipped with a warning, never a crash
            # (same hardening as bench_api.criteria_records): a
            # results.json that is not a mapping, a criteria block that
            # is not a mapping, a runs value that is not a list, or a
            # run entry without a run_id simply contributes no previous
            # run to the official summary.
            if not isinstance(data, dict):
                print(f"cảnh báo: bỏ qua {path}: results.json không phải mapping",
                      file=sys.stderr)
                continue
            criteria_block = data.get("criteria")
            runs = criteria_block.get("runs") if isinstance(criteria_block, dict) else None
            if not isinstance(runs, list):
                continue
            for run in runs:
                if isinstance(run, dict) and isinstance(run.get("run_id"), str) \
                        and run["run_id"]:
                    previous.append(run)
                else:
                    print(f"cảnh báo: bỏ qua một run trong {path}: "
                          "không phải mapping hoặc thiếu run_id", file=sys.stderr)
    journal = Journal(Path(state_dir) / "journal")

    def own_gateway_tag(tag, task_run_id):
        """Whether a gateway journal tag belongs to this task run's own
        execution: the task's tag, its infra rerun ``-r``, its second
        try ``-t2``, and its best-of-N helpers ``-bN`` (sub-calls of
        the task's own attempt, not retries -- an infra failure in a
        helper is still the task's own infra failure, so it fails
        Ổn định; the rerun's helpers ``-r-bN`` count the same way).
        Another task's tag never matches: helper suffixes must be
        digits, so a neighbouring run id cannot leak in by prefix."""
        if not isinstance(tag, str):
            return False
        if tag in (task_run_id, f"{task_run_id}-r", f"{task_run_id}-t2"):
            return True
        for prefix in (f"{task_run_id}-b", f"{task_run_id}-r-b"):
            if tag.startswith(prefix) and tag[len(prefix):].isdigit():
                return True
        return False

    def infra_hit(task_run_id):
        if not task_run_id:
            return False
        records = [r for r in journal.read("gateway")
                   if own_gateway_tag(r.get("tag"), task_run_id)]
        return bool(bench.infra_errors(records))

    # The relay spend ledger's per-task split: every settled charge is a
    # journal ``spend`` line carrying the request tag (the task's run id,
    # plus ``-b`` best-of-N helpers -- the same convention task_usage
    # sums by). The durable SQLite ledger keeps worker/day totals only,
    # so the tagged journal lines are what attribute USD to one task.
    spend_by_tag: dict[str, list[float]] = {}
    spend_invalid_tags: set[str] = set()
    for spend_record in journal.read("spend"):
        tag, usd = spend_record.get("tag"), spend_record.get("usd")
        if not isinstance(tag, str):
            continue
        if isinstance(usd, (int, float)) and not isinstance(usd, bool) \
                and math.isfinite(usd) and usd >= 0:
            spend_by_tag.setdefault(tag, []).append(float(usd))
        elif usd is not None:
            # A spend line naming the task with an unusable amount
            # (inf/NaN/negative/not a number) is a broken measurement,
            # recorded as invalid in the stamp -- never summed, never
            # a crash, never a silent $0.
            spend_invalid_tags.add(tag)

    def spend_usd(task_run_id):
        """USD the spend journal attributes to one task run, or None when
        no spend line names it (a GPU worker writes none: no USD
        measurement, which is not the same as a measured $0)."""
        if not task_run_id:
            return None
        amounts = [usd for tag, values in spend_by_tag.items()
                   if tag == task_run_id or tag.startswith(f"{task_run_id}-b")
                   for usd in values]
        return round(sum(amounts), 6) if amounts else None

    def outcome_cost_usd(outcome):
        """The task's measured USD: the spend journal first (source of
        truth), else the outcome's own USD. ``task_usage`` writes
        ``usd: 0.0`` for a run with no spend lines (Kaggle), so a bare
        outcome ``usd`` only counts as a measurement when positive; an
        explicit ``cost_usd`` counts even at 0 (a free relay worker
        really did measure $0)."""
        measured = spend_usd(outcome.get("task_id"))
        if measured is not None:
            return measured
        raw = outcome.get("cost_usd", outcome.get("usd"))
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) \
                and math.isfinite(raw) and raw >= 0 \
                and ("cost_usd" in outcome or raw > 0):
            return round(float(raw), 6)
        return None

    def cost_usd_detail_input(outcome, measured_usd):
        """What the criteria sees for USD: the measured value, or an
        invalid marker when a measurement was reported but unusable
        (a spend line with an inf/NaN amount, an outcome ``cost_usd``
        that is not a finite non-negative number), so the stamp records
        ``cost_usd`` as an invalid measurement instead of a plain
        missing one. The Kaggle ``usd: 0.0`` convention (no spend lines)
        stays missing, not invalid."""
        if measured_usd is not None:
            return measured_usd
        task_run_id = outcome.get("task_id")
        if task_run_id and any(tag == task_run_id or tag.startswith(f"{task_run_id}-b")
                               for tag in spend_invalid_tags):
            return math.inf
        if "cost_usd" in outcome:
            raw = outcome.get("cost_usd")
            if raw is not None and not (isinstance(raw, (int, float))
                                        and not isinstance(raw, bool)
                                        and math.isfinite(raw) and raw >= 0):
                return math.inf
        return None

    def clean_number(value):
        """A stamp-safe number: a finite non-bool number as a float,
        else ``None``. The stamp never carries inf/NaN (not strict
        JSON) or a non-number where a measurement belongs; the broken
        field is named in ``invalid_measurements`` instead."""
        if isinstance(value, (int, float)) and not isinstance(value, bool) \
                and math.isfinite(value):
            return float(value)
        return None

    def median(values):
        values = sorted(values)
        if not values:
            return None
        middle = len(values) // 2
        return round(values[middle] if len(values) % 2
                     else (values[middle - 1] + values[middle]) / 2, 1)

    records = []
    for model, entry in (results.get("models") or {}).items():
        task_records = []
        counts: dict[str, dict[str, int]] = {axis: {"passed": 0, "total": 0} for axis in bc.AXES}
        votes: dict[str, list[float]] = {axis: [] for axis in bc.AXES}
        gpu_minutes: list[float] = []
        # Resolve every outcome's vote by (suite, task_id) BEFORE any
        # counting: the axis comes from the outcome's own suite only --
        # a v1 outcome from its task in ``v1_tasks`` (the task's axis
        # wins; the outcome's differing axis is recorded, not obeyed),
        # a lead outcome from the code-declared scenario registry, a
        # code-suite outcome from nowhere (that suite declares no axis,
        # so it can never borrow a v1 task's axis through a colliding
        # id like ``C1-bugfix``, and a v1 outcome can never borrow a
        # lead scenario's axis through ``L05``). An outcome matching no
        # task of its suite does not vote; it is recorded in the
        # stamp's ``unscored_outcomes``. When no scored set was handed
        # in (``v1_tasks`` empty), a v1 outcome's own axis -- set by
        # the dispatch from its task before the run -- is the
        # declaration; a bare legacy ``axes`` list without a recorded
        # migration never becomes a v2 vote on its own.
        suite_outcomes = [(suite, outcome)
                          for suite in ("code", "v1", "lead")
                          for outcome in (entry.get(suite) or [])]
        resolved = []   # (suite, outcome, axis, bench_task, migrated, outcome_axis_mismatch)
        unscored: list[tuple[int, dict]] = []
        for order, (suite, outcome) in enumerate(suite_outcomes):
            task_id = outcome.get("id")
            outcome_axis = outcome.get("axis")
            bench_task = None
            migrated: list = []
            axis = None
            reason = None
            if not isinstance(task_id, str) or not task_id:
                reason = "missing_task_id"
            elif suite == "code":
                reason = "code_suite_declares_no_axis"
            elif suite == "lead":
                axis = bench.LEAD_SCENARIO_AXES.get(str(task_id))
                if axis is None:
                    reason = "unmatched_task"
            elif task_id in v1_tasks:
                bench_task = v1_tasks[task_id]
                axis = bench_task.axis
                migrated = list(bench_task.migrated_from_axes)
                if axis not in bc.AXES:
                    axis, reason = None, "unknown_axis"
            elif v1_tasks:
                reason = "unmatched_task"
            elif outcome_axis in bc.AXES:
                axis = outcome_axis
                raw_migrated = outcome.get("migrated_from_axes")
                migrated = (list(raw_migrated)
                            if isinstance(raw_migrated, (list, tuple)) else [])
            elif outcome_axis:
                reason = "unknown_axis"
            elif outcome.get("axes"):
                reason = "legacy_axes_not_migrated"
            else:
                reason = "no_declared_axis"
            if reason is not None:
                unscored.append((order, {"suite": suite, "task_id": task_id,
                                         "reason": reason}))
                continue
            mismatch = outcome_axis if outcome_axis and outcome_axis != axis else None
            resolved.append((order, suite, outcome, axis, bench_task, migrated, mismatch))
        # One task, one vote: the FIRST valid vote for a task id wins,
        # except that a lead registry id (L01-L24, reserved in code for
        # the gate scenarios) wins a cross-suite collision over a v1
        # task reusing the id. Later duplicates are recorded, never
        # counted, so the <3-task floor counts tasks, not outcomes.
        # (The infra ``-r`` rerun keeps its own rule: kite_run returns
        # only the rerun's outcome, whose infra signal fails Ổn định.)
        priority = {"lead": 0, "v1": 1, "code": 2}
        winners: dict = {}
        for index, item in enumerate(resolved):
            task_id = item[2].get("id")
            current = winners.get(task_id)
            if current is None or priority[item[1]] < priority[resolved[current][1]]:
                winners[task_id] = index
        winning = set(winners.values())
        for index, item in enumerate(resolved):
            if index in winning:
                continue
            winner_suite = resolved[winners[item[2].get("id")]][1]
            unscored.append((item[0], {
                "suite": item[1], "task_id": item[2].get("id"),
                "reason": ("duplicate_outcome" if winner_suite == item[1]
                           else "id_collision_cross_suite")}))
        unscored_outcomes = [entry_ for _, entry_ in sorted(unscored)]
        for index, (order, suite, outcome, axis, bench_task, migrated, mismatch) in enumerate(resolved):
            if index not in winning:
                continue
            task_id = outcome.get("id")
            checker_passed = bool(outcome.get("passed"))
            wall = outcome.get("wall_seconds")
            if wall is None:
                wall = outcome.get("seconds")
            par = bench_task.par_seconds if bench_task else outcome.get("par_seconds")
            gpu_seconds = outcome.get("gpu_seconds")
            # What the criteria grades for GPU minutes: the rounded
            # minutes of a real measurement; a broken one (inf/NaN/
            # negative/not a number) passes through so the detail names
            # it invalid instead of the driver silently calling it
            # missing. gpu_seconds 0/absent stays missing (a GPU worker
            # that measured nothing), as before.
            if isinstance(gpu_seconds, (int, float)) and not isinstance(gpu_seconds, bool):
                gpu_detail_input = (round(gpu_seconds / 60, 1) if gpu_seconds > 0
                                    and math.isfinite(gpu_seconds)
                                    else (gpu_seconds / 60 if gpu_seconds != 0 else None))
            elif gpu_seconds is None:
                gpu_detail_input = None
            else:
                gpu_detail_input = gpu_seconds
            cost_gpu_minutes = (gpu_detail_input
                                if isinstance(gpu_detail_input, (int, float))
                                and math.isfinite(gpu_detail_input) and gpu_detail_input > 0
                                else None)
            # Budgets go to the criteria RAW (BenchTask budgets are
            # validator-checked finite; an outcome-fallback budget that
            # is inf/NaN/negative is a broken declaration the criteria
            # fails and names in invalid_budgets -- cleaning it to None
            # here would let the other basis pass the task quietly).
            # The stamp carries the cleaned finite value or None.
            budget = (bench_task.cost_budget_gpu_minutes if bench_task
                      else outcome.get("cost_budget_gpu_minutes"))
            cost_usd = outcome_cost_usd(outcome)
            budget_usd = (bench_task.cost_budget_usd if bench_task
                          else outcome.get("cost_budget_usd"))
            cost_detail = bc.cost_axis_detail(
                cost_gpu_minutes=gpu_detail_input, cost_budget_gpu_minutes=budget,
                cost_usd=cost_usd_detail_input(outcome, cost_usd),
                cost_budget_usd=budget_usd)
            speed_detail = bc.speed_axis_detail(wall_seconds=wall, par_seconds=par)
            # Broken fields, named for the stamp: speed fields by name,
            # cost bases by their stamp field names. Measurements and
            # budgets stay separate lists, mirroring the criteria detail.
            cost_field = {bc.COST_BASIS_GPU_MINUTES: "cost_gpu_minutes",
                          bc.COST_BASIS_USD: "cost_usd"}
            budget_field = {bc.COST_BASIS_GPU_MINUTES: "cost_budget_gpu_minutes",
                            bc.COST_BASIS_USD: "cost_budget_usd"}
            invalid_measurements = (
                list(speed_detail["invalid_measurements"])
                + [cost_field[basis] for basis in cost_detail["invalid_measurements"]])
            invalid_budgets = [budget_field[basis]
                               for basis in cost_detail["invalid_budgets"]]
            # Ổn định signal: the gateway journal for this task's run id,
            # plus infra fields the outcome itself carries. Lead scenarios
            # have no journal tag, so for them only the outcome fields can
            # speak (recorded per task as ``infra_checked``).
            hit = bool(outcome.get("infra_rerun") or outcome.get("infra_errors")
                       or infra_hit(outcome.get("task_id")))
            axis_passed = bc.task_counts_as_passed(
                axis, checker_passed, wall_seconds=wall, par_seconds=par,
                cost_gpu_minutes=gpu_detail_input,
                cost_budget_gpu_minutes=budget,
                cost_usd=cost_usd_detail_input(outcome, cost_usd),
                cost_budget_usd=budget_usd, infra_hit=hit)
            counts[axis]["total"] += 1
            counts[axis]["passed"] += 1 if axis_passed else 0
            votes[axis].append(100.0 if axis_passed else 0.0)
            if cost_gpu_minutes is not None:
                gpu_minutes.append(cost_gpu_minutes)
            raw_score = clean_number(outcome.get("score_100"))
            common = raw_score if raw_score is not None else (100.0 if checker_passed else 0.0)
            task_record = {"task_id": task_id, "suite": suite,
                           "axis": axis, "axes": [axis],
                           "passed": axis_passed, "checker_passed": checker_passed,
                           "score": common,
                           # Stamp values are cleaned finite numbers or
                           # None (never inf/NaN); a broken field is
                           # named in invalid_measurements/invalid_budgets.
                           "wall_seconds": clean_number(wall),
                           "par_seconds": clean_number(par),
                           "cost_gpu_minutes": cost_gpu_minutes,
                           "cost_budget_gpu_minutes": clean_number(budget),
                           "cost_usd": cost_usd,
                           "cost_budget_usd": clean_number(budget_usd),
                           # Which declared budgets were really graded, and
                           # which had no measurement: a Chi phí task with
                           # no graded basis failed for missing measurement,
                           # recorded here instead of a fabricated cost.
                           "cost_graded_bases": cost_detail["graded_bases"],
                           "cost_missing_measurements": cost_detail["missing_measurements"],
                           "invalid_measurements": invalid_measurements,
                           "invalid_budgets": invalid_budgets,
                           "infra_hit": hit,
                           "infra_checked": bool(outcome.get("task_id")
                                                 or outcome.get("infra_rerun")
                                                 or outcome.get("infra_errors"))}
            if migrated:
                task_record["migrated_from_axes"] = migrated
            if mismatch is not None:
                # The task's declared axis won; the outcome's differing
                # axis is kept on the record instead of obeyed.
                task_record["outcome_axis"] = mismatch
                task_record["axis_mismatch"] = True
            task_records.append(task_record)
        # Standard error of each axis over its 0/100 votes: how far one
        # run's axis score is from noise.
        axis_errors = {axis: bench_stats.mean_se(votes[axis])[1] for axis in bc.AXES}
        cost_basis = median(gpu_minutes)
        record = bc.build_run_result(
            axis_counts=counts,
            system_config={"worker": worker, "model": model,
                           "harness": "src/kite/bench.py",
                           "harness2": "src/kite/harness2.py"},
            network=network, gate_set=gate_set)
        record["run_id"] = f"{Path(out).name}-{re.sub(r'[^a-z0-9]+', '-', model.lower()).strip('-')}"
        record["started"] = results.get("started")
        record["tasks"] = task_records
        record["unscored_outcomes"] = unscored_outcomes
        record["cost_basis_gpu_minutes_median"] = cost_basis
        record["axes_se"] = {axis: None if se is None else bc.round_score(se) for axis, se in axis_errors.items()}
        records.append(record)
    # The official summary is for this run's gate set (a networked run,
    # gate_set=None, still reports the gate-v1 official it does not join).
    annotated, official = bc.annotate_runs(previous + records,
                                           gate_set=gate_set or "gate-v1")
    new_ids = {r["run_id"] for r in records}
    criteria = {"criteria_version": bc.CRITERIA_VERSION, "gate_set": gate_set,
                "runs": [r for r in annotated if r.get("run_id") in new_ids],
                "official": official}
    results["criteria"] = criteria
    (Path(out) / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
    return criteria


def check_no_leased_tasks(db_path: Path) -> list[dict]:
    """The direct ``kite bench run`` path's forward gate: refuse while a task holds the worker.

    ``bench_start`` (chat/web) checks the same condition through ``leased_tasks``; the CLI
    never goes through ``bench_start``, so it checks here, before taking the bench lock.
    Returns the (empty) leased list when the run may start. A missing store file means no
    task ever ran, so there is nothing leased.
    """
    from .mcp_server import leased_tasks, leased_tasks_text

    if not Path(db_path).exists():
        return []
    try:
        with SQLiteSchedulerStore(Path(db_path)) as store:
            leased = leased_tasks(store)
    except Exception as exc:
        # Fail closed with the true reason (mirrors bench_start): an
        # unreadable scheduler store cannot prove no task holds the GPU.
        raise ConfigError(
            f"chưa chạy bench được: không đọc được trạng thái task đang chạy "
            f"({exc}); kiểm tra kho scheduler rồi chạy `kite bench run` lại") from exc
    if leased:
        raise ConfigError(
            f"đang có task chạy ({leased_tasks_text(leased)}): bench giữ GPU nên không đo cùng lúc được. "
            "Chờ task xong hoặc hủy rồi chạy `kite bench run` lại.")
    return leased


def _bench_command(args: argparse.Namespace) -> int:
    from . import bench
    from . import sandbox as sbx
    from .mcp_server import KiteOps, build_server, chat_files

    if args.bench_command == "history":
        # Runs written with --out somewhere else (~/bench-repo-v5) count too: the home folder is read.
        roots = [args.root.expanduser()] if args.root else [args.config.parent / "bench", Path.home()]
        text, rows = bench.history(roots)
        if args.json:
            _emit({"roots": [str(r) for r in roots], "runs": rows})
        else:
            print(text if rows else f"Chưa có lần đo nào trong {', '.join(str(r) for r in roots)}.")
        return 0
    if args.bench_command == "compare":
        try:
            text, result = bench.compare(args.a, args.vs, model_a=args.model_a,
                                         model_b=args.model_b or args.model_a, metric=args.metric)
        except (OSError, ValueError) as exc:
            raise ConfigError(f"bench compare: {exc}") from exc
        if args.json:
            _emit(result)
        else:
            print(text)
        return 0
    if args.bench_command == "import":
        # No operator config or gateway needed: the importers validate the
        # produced task against the bench standard themselves, and a skip
        # (source not expressible) is a reported outcome, not a crash.
        from . import bench_importers as bi

        dest_root = args.dest_root.expanduser() if args.dest_root else args.config.parent / "bench-tasks"
        if args.import_source == "terminal-bench":
            for name, value in (("par-seconds", args.par_seconds),
                                ("cost-budget-gpu-minutes", args.cost_budget_gpu_minutes),
                                ("cost-budget-usd", args.cost_budget_usd)):
                if value is not None and not (math.isfinite(value) and value > 0):
                    raise ConfigError(f"--{name} phải là số dương hữu hạn")
            axis, axis_by_category = bi.parse_axis_override(args.axis)
            expected_files = None
            if args.expected_files is not None:
                expected_files = [p.strip() for p in args.expected_files.split(",") if p.strip()]
                if not expected_files:
                    raise ConfigError("--expected-files phải có ít nhất một đường dẫn")
            result = bi.import_terminal_bench(
                args.src.expanduser(), dest_root, task_id=args.task_id,
                axis=axis, axis_by_category=axis_by_category or None,
                par_seconds=args.par_seconds,
                cost_budget_gpu_minutes=args.cost_budget_gpu_minutes,
                cost_budget_usd=args.cost_budget_usd,
                expected_files=expected_files,
                lesson_ref=(args.lesson_ref.strip()
                            if args.lesson_ref and args.lesson_ref.strip() else None))
        else:
            for name, value in (("agent-timeout", args.agent_timeout), ("test-timeout", args.test_timeout)):
                if not (math.isfinite(value) and value > 0):
                    raise ConfigError(f"--{name} phải là số giây dương hữu hạn")
            for name, value in (("par-seconds", args.par_seconds),
                                ("cost-budget-gpu-minutes", args.cost_budget_gpu_minutes),
                                ("cost-budget-usd", args.cost_budget_usd)):
                if value is not None and not (math.isfinite(value) and value > 0):
                    raise ConfigError(f"--{name} phải là số dương hữu hạn")
            checkout = args.repo_checkout.expanduser()
            if not checkout.is_dir():
                raise ConfigError(f"--repo-checkout {checkout} không phải thư mục")
            axis, axis_by_repo, axis_by_instance = bi.parse_swe_axis_override(args.axis)
            expected_files = None
            if args.expected_files is not None:
                expected_files = [p.strip() for p in args.expected_files.split(",") if p.strip()]
                if not expected_files:
                    raise ConfigError("--expected-files phải có ít nhất một đường dẫn")
            instance = bi.load_swebench_instance_file(args.instance_file.expanduser(), args.instance_id)
            result = bi.import_swebench(instance, dest_root,
                                        timeouts={"agent": args.agent_timeout, "test": args.test_timeout},
                                        repo_checkout=checkout,
                                        axis=axis,
                                        axis_by_repo=axis_by_repo or None,
                                        axis_by_instance=axis_by_instance or None,
                                        par_seconds=args.par_seconds,
                                        cost_budget_gpu_minutes=args.cost_budget_gpu_minutes,
                                        cost_budget_usd=args.cost_budget_usd,
                                        expected_files=expected_files,
                                        lesson_ref=(args.lesson_ref.strip()
                                                    if args.lesson_ref and args.lesson_ref.strip()
                                                    else None))
        _emit({"ok": result.ok, "task_id": result.task_id,
               "dest": str(result.dest) if result.dest else None, "source": result.source,
               "skipped": result.skipped, "reason": result.reason, "warnings": list(result.warnings),
               "axis": result.axis, "axis_source": result.axis_source})
        return 0 if result.ok else 1
    config = _load_operator_config(args)
    if args.bench_command == "apply":
        import yaml

        models = bench.merge_results(args.results)
        suggestion = bench.suggest(models, aliases=set(config.gateway.aliases))
        updated = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        decisions = bench.apply_suggestion(updated, suggestion, models, force=args.force)
        result = {"suggestion": suggestion, "decisions": decisions, "written": False}
        if args.write:
            backup = _save_config(args.config, updated)
            result.update(written=True, backup=str(backup),
                          next="kite provider sync; sudo systemctl restart kite-gateway kite-workflow-worker")
        _emit(result)
        return 0
    served = gateway_models(config)
    models = [m.strip() for m in args.models.split(",") if m.strip()] or \
        [m for m in served if m not in config.gateway.aliases]
    unknown = [m for m in models if m not in served]
    if unknown:
        raise ConfigError(f"model not served by the gateway: {', '.join(unknown)} (served: {', '.join(served)})")
    suites = [s.strip() for s in args.suites.split(",") if s.strip()]
    if not suites or set(suites) - {"speed", "lead", "code"}:
        raise ConfigError("--suites takes speed, lead, code")
    only = {x.strip() for x in args.only.split(",") if x.strip()}
    scenarios = [s for s in bench.SCENARIOS if not only or s.id in only]
    source = args.repo_source.expanduser().resolve() if args.repo_source else None
    if source is not None and not (source / ".git").exists():
        raise ConfigError(f"--repo-source {source} is not a Git clone")
    polyglot = args.polyglot.expanduser().resolve() if args.polyglot else None
    if polyglot is not None and source is not None:
        raise ConfigError("--polyglot and --repo-source pick different code suites: use one")
    if args.polyglot_count < 0:
        raise ConfigError("--polyglot-count must be 0 (all) or more")
    if polyglot is not None:
        try:
            pool = bench.polyglot_tasks(polyglot)
        except FileNotFoundError as exc:
            raise ConfigError(str(exc)) from exc
    else:
        pool = bench.REPO_TASKS if source is not None else bench.CODE_TASKS
    code_tasks = [t for t in pool if not only or t.id in only]
    if polyglot is not None and args.polyglot_count:
        code_tasks = code_tasks[:args.polyglot_count]
    # Validated v1 tasks (worker (b)'s loader): the run's own suite, next to the old
    # speed/lead/code suites. The bench root defaults to <state>/bench-tasks; an invalid
    # task folder is warned about and skipped (the loader reports it per file instead of
    # crashing the list); a missing root simply means no v1 tasks yet.
    bench_root = args.bench_root.expanduser() if args.bench_root else args.config.parent / "bench-tasks"
    v1_by_id: dict[str, Any] = {}
    if bench_root.is_dir():
        from . import bench_loader

        for loaded in bench_loader.discover_tasks(bench_root):
            if loaded.task is not None:
                v1_by_id[loaded.task.id] = loaded.task
            else:
                print(f"cảnh báo: bỏ bài bench ở {loaded.task_dir}: "
                      f"{'; '.join(e.message for e in loaded.errors)}", file=sys.stderr)
        if v1_by_id:
            print(f"v1: {len(v1_by_id)} bài từ {bench_root}", file=sys.stderr)
    # The egress proxy (if any) lives for the whole run; kite_run_once reads its URL here.
    proxy_holder: dict[str, str] = {}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = (args.out or args.config.parent / "bench" / stamp).expanduser().resolve()
    post = bench.gateway_post(f"http://{config.gateway.host}:{config.gateway.port}/v1/chat/completions",
                              timeout=config.gateway.job_timeout_seconds + 60, worker=args.worker or None)
    ops = KiteOps(config, db_path=_db_path(args), state_dir=args.config.parent, allowed_roots=[Path.home()])
    tools = bench.lead_tools(asyncio.run(build_server(ops).list_tools()))
    system = chat_files(config, lead_model=models[0], kite_command=["kite"], allowed_roots=[Path.home()])["AGENTS.md"]
    run_code = None
    if "code" in suites or v1_by_id:
        settings = sandbox_settings_from_config(config, state_dir=args.config.parent)
        if args.no_harness:
            settings = dataclasses.replace(settings, fix_rounds=0, self_review=False, code_map=False,
                                           quick_tests=False, fast_path=False)
        else:
            if args.no_code_map:
                settings = dataclasses.replace(settings, code_map=False)
            if args.no_fast_path:
                settings = dataclasses.replace(settings, fast_path=False)
        if args.temperature is not None:
            settings = dataclasses.replace(settings, temperature=args.temperature)
        if args.engine:
            settings = dataclasses.replace(settings, engine=args.engine)

        status_url = f"http://{config.gateway.host}:{config.gateway.port}/status"
        bench_journal = Journal(args.config.parent / "journal")

        def kite_run(task, model, repo, goal, task_id, out_dir):
            """One attempt; run again once if it failed because of the machines (no worker, a worker that
            stopped, a KV cache shared with another request), after waiting for a worker."""
            run, result = kite_run_once(task, model, repo, goal, task_id, out_dir)
            if result.get("hidden_exit_code") == 0:
                return run, result
            errors = bench.infra_errors([r for r in bench_journal.read("gateway")
                                         if r.get("tag") == task_id or str(r.get("tag") or "").startswith(f"{task_id}-b")])
            if not errors:
                return run, result
            log(f"[{task_id}] lỗi hạ tầng, không tính lần này: {errors[0]}")
            base = config.gateway.aliases.get(model, {}).get("model", model)
            if not bench.wait_for_worker(status_url, base, log=log):
                result["infra_errors"] = errors[:3]
                return run, result
            run, again = kite_run_once(task, model, repo, goal, f"{task_id}-r", out_dir)
            again["infra_rerun"] = {"errors": errors[:3], "lost_seconds": result.get("wall_seconds")}
            return run, again

        def kite_run_once(task, model, repo, goal, task_id, out_dir):
            started = time.monotonic()
            run = sbx.run_task(settings, repo=repo, goal=goal, model=model, models=served,
                               state_dir=out_dir / "runs", task_id=task_id, with_context=not args.no_harness,
                               log=lambda line: print(line, file=sys.stderr), worker_pin=args.worker or None,
                               deps_cache=args.config.parent / "deps-cache" if settings.deps_cache else None,
                               egress_proxy_url=proxy_holder.get("url", ""))
            result = run.to_dict()
            result["wall_seconds"] = round(time.monotonic() - started, 1)
            # Model time and tokens of this run, from the gateway's journal on this machine.
            result.update(task_usage(Journal(args.config.parent / "journal"), task_id))
            if isinstance(task, bench.RepoTask):
                result["reference_lines"] = bench.reference_lines(task, source)
            # Hidden tests: written only now, run like Kite's own tests (no network, same deps). The
            # polyglot exercises are scored like Aider: their tests run whatever state Kite ended in.
            polyglot_task = isinstance(task, bench.PolyglotTask)
            ran = run.agent_status == "ok" or (polyglot_task and run.agent_status != "skipped")
            if ran:
                # A v1 repo task's hidden tests come from its task folder (the same contents
                # dispatch exposes as outcome["hidden_files"]) -- see v1_hidden_test_files:
                # bench.hidden_files(task, source) would run `git show <fix>:<path>` with
                # fix == base_commit (placeholder) and fail on test files the fix added.
                files = v1_hidden_test_files(task, v1_by_id)
                if files is None:
                    files = bench.hidden_files(task, source)
            else:
                files = {}
            if files:
                workspace = Path(run.workspace)
                for rel, content in files.items():
                    (workspace / rel).parent.mkdir(parents=True, exist_ok=True)
                    (workspace / rel).write_text(content, encoding="utf-8")
                name = sbx.container_name("hidden", task_id)
                timeout = bench.POLYGLOT_TEST_TIMEOUT if polyglot_task else max(settings.test_timeout_seconds, 1200)
                result["hidden_exit_code"], output = sbx._run_step(
                    settings, sbx.default_runner, name=name, timeout=timeout,
                    args=sbx.docker_run_args(settings, name=name, workspace=workspace, network="none",
                                             deps=workspace.parent / "deps")
                    + ["sh", "-c", bench.hidden_command(task)])
                result["hidden_output_tail"] = sbx._tail(output)
                if polyglot_task:   # the second try sees the whole output, as Aider's does
                    result["hidden_output"] = sbx.clean_output(output)[:bench.POLYGLOT_RETRY_CHARS]
            return run, result

        def run_code(task, model, out_dir):
            slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-")
            if isinstance(task, bench.PolyglotTask):
                repo = bench.make_polyglot_fixture(task, out_dir / "repos" / f"{slug}-{stamp}")
            elif isinstance(task, bench.RepoTask):
                repo = bench.make_repo_fixture(task, source, out_dir / "repos" / f"{slug}-{stamp}")
            else:
                repo = bench.make_fixture(task, out_dir / "repos" / f"{slug}-{stamp}")
            task_id = f"bench-{slug}-{task.id.lower()}-{stamp[-6:]}"
            if isinstance(task, bench.PolyglotTask):
                # Aider's protocol: a second try from where the first left the files, told the test errors.
                def attempt(goal, attempt_id):
                    run, result = kite_run(task, model, repo, goal, attempt_id, out_dir)
                    return Path(run.workspace), result

                return bench.run_polyglot(task, repo, task_id, attempt, log=lambda line: log(f"[{model}] {line}"))
            return kite_run(task, model, repo, task.goal, task_id, out_dir)[1]

    log = lambda line: print(line, file=sys.stderr, flush=True)
    harness_settings = sandbox_settings_from_config(config, state_dir=args.config.parent)
    map_on = harness_settings.code_map and not args.no_code_map
    if map_on and sbx.codemap.graphify_cli() is None:
        log("cảnh báo: không thấy lệnh graphify (pip install graphifyy) - chạy không có bản đồ code")
        map_on = False
    harness = "tắt (không vòng sửa, không rà soát, không ngữ cảnh repo)" if args.no_harness else \
        (f"bật ({harness_settings.fix_rounds} vòng sửa, rà soát {'bật' if harness_settings.self_review else 'tắt'}, "
         f"có ngữ cảnh repo, bản đồ code graphify {'bật' if map_on else 'tắt'}, đường nhanh "
         f"{'bật' if harness_settings.fast_path and not args.no_fast_path else 'tắt'}"
         f"{'' if args.temperature is None else f', temperature {args.temperature}'}"
         f"{f', engine {args.engine}' if args.engine else ''})")
    # Network approval for the direct path (same rule as bench_start): hosts only with
    # the owner's ack, and only hosts declared in task.yaml when a declaration exists.
    from .mcp_server import check_network_request, declared_network_hosts

    declared = declared_network_hosts(args.config.parent, args.bench_root)
    try:
        network_stamp = check_network_request(
            state_dir=args.config.parent,
            hosts=[h.strip() for h in args.network_hosts.split(",") if h.strip()],
            ack=args.network_ack, bench_root=args.bench_root, declared=declared)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    gate_set = None if network_stamp["mode"] == "allowlist" else args.gate_set
    # Forward gate, same rule as bench_start: no bench while a task holds the worker. The child
    # run re-checks nothing else -- this is the check, before the lock is taken.
    check_no_leased_tasks(_db_path(args))
    try:
        lock = bench.acquire_lock(args.config.parent, label=args.label or out.name, out=out)
    except bench.BenchBusy as exc:
        raise ConfigError(str(exc)) from exc
    # Re-check after taking the lock (same race closure as bench_start):
    # a task leased between the check above and the lock must still
    # refuse the run; the lease side holds a shared lock across its
    # commit, so any lease that beat us to the lock is visible now.
    try:
        check_no_leased_tasks(_db_path(args))
    except ConfigError:
        bench.release_lock(lock)
        raise
    log(f"bench -> {out} | models {models} | suites {suites} | {len(scenarios)} kịch bản, {len(code_tasks)} task code"
        f" | harness {harness}")
    proxy = None
    if network_stamp["mode"] == "allowlist":
        from . import egress_proxy

        try:
            proxy = egress_proxy.start_egress_proxy(
                state_dir=args.config.parent, settings=harness_settings,
                hosts=network_stamp["hosts"], run_id=stamp, runner=sbx.default_runner)
        except egress_proxy.EgressProxyError as exc:
            bench.release_lock(lock)
            raise ConfigError(str(exc)) from exc
        proxy_holder["url"] = proxy.proxy_url
        Journal(args.config.parent / "journal").write("actions", {
            "tool": "bench_egress_start", "label": args.label or out.name,
            "hosts": list(network_stamp["hosts"]), "declared": declared,
            "proxy": proxy.name, "log": str(proxy.log_path)})
        log(f"egress proxy {proxy.name} cho phép: {', '.join(network_stamp['hosts'])} (log: {proxy.log_path})")
    try:
        _bench_wait_for_workers(config, models, log)
        results = bench.run_bench(models=models, suites=suites, post=post, out=out, system=system, tools=tools,
                                  run_code=run_code, scenarios=scenarios, code_tasks=code_tasks, log=log,
                                  meta={"harness": harness, **({"label": args.label} if args.label else {})},
                                  v1_tasks=sorted(v1_by_id.values(), key=lambda t: t.id))
        try:
            write_bench_criteria(results, out, state_dir=args.config.parent, network=network_stamp,
                                 gate_set=gate_set, bench_root=bench_root, worker=args.worker or "",
                                 v1_tasks=v1_by_id)
        except Exception as exc:      # the run itself is done; a missing criteria stamp must not
            log(f"cảnh báo: không đóng dấu criteria cho {out}: {exc}")  # lose its results.json
    finally:
        if proxy is not None:
            proxy.stop()
            Journal(args.config.parent / "journal").write("actions", {
                "tool": "bench_egress_stop", "label": args.label or out.name,
                "hosts": list(network_stamp["hosts"]), "proxy": proxy.name, "log": str(proxy.log_path)})
        bench.release_lock(lock)
    _emit({"out": str(out), "report": str(out / "README.md"),
           "summary": {m: bench.summarize(entry) for m, entry in results["models"].items()}})
    return 0


def _bench_wait_for_workers(config, models: list[str], log: Callable[[str], None]) -> None:
    """A bench run never starts a Kaggle notebook (only the chat does, see gateway.starts_a_worker):
    with no worker up it says how to start one and waits, up to 4 hours."""
    from . import bench
    from .launcher import kaggle_url

    status_url = f"http://{config.gateway.host}:{config.gateway.port}/status"
    pages = [kaggle_url(p.launch.kernel) for p in config.providers
             if p.adapter == "pull" and p.enabled and p.launch is not None]
    for model in dict.fromkeys(config.gateway.aliases.get(m, {}).get("model", m) for m in models):
        note = (f"chưa có worker cho {model}: bench không tự bật Kaggle. Bật notebook "
                + (f"(mở {pages[0]} rồi bấm Save Version) " if pages else "")
                + "hoặc chạy `kite worker start <worker>`; bench chờ worker tối đa 4 giờ rồi chạy")
        if not bench.wait_for_worker(status_url, model, log=log, note=note):
            raise ConfigError(f"không có worker cho {model} sau 4 giờ: bench dừng")
