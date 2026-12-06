"""Bench criteria v2: the eight axes, the Dreyfus scale and the overall score.

Pure functions only -- no I/O, no imports from the rest of Kite. The loader/
importers and the Bench page / run driver use exactly these names, so a
change here is a contract change: see ``docs/bench-standard-v1.md`` section 7
(changing a threshold, the formula or a required field means a new criteria
version, never a silent edit). v2 is that new version; v1 stamps keep their
v1 numbers and are never recomputed under v2.

Rules frozen in v2 (chuẩn thống nhất, Thuận duyệt 02/12/2026):

* Eight axes, each scored 0-100. Every task declares exactly ONE primary
  axis (``axis``) before it runs. One axis in one run = the pass rate of
  the tasks whose primary axis it is: ``100 * passed / total``.
* An axis with fewer than ``MIN_TASKS_PER_AXIS`` tasks has NO score
  (``None``, status ``"insufficient"`` / ``"no_tasks"``) -- "chưa đủ dữ
  liệu", never 0.
* Overall of one run = the unweighted mean of the axes that HAVE data,
  rounded to one decimal place (half-up) BEFORE looking up the level;
  the stamp records ``overall_axes`` (how many axes the mean covers).
* A task counts as passed for its primary axis when its checker passes;
  Tốc độ additionally requires ``wall_seconds <= par_seconds``, Chi phí
  additionally requires every declared budget the worker actually
  measured to be within budget (GPU minutes for a GPU worker, USD from
  the relay spend ledger for a paid worker) with at least one budget
  really graded, Ổn định additionally requires no infrastructure
  error / rerun.
* Dreyfus, five levels, even 20-point steps, bilingual names (unchanged
  from v1: 69.8 -> L4).
* Official overall = the mean of the runs with the same criteria version,
  at least ``MIN_OFFICIAL_RUNS`` runs; fewer runs means "not official yet".
* ``level_unstable`` when the runs used for the official overall do not all
  sit in the same Dreyfus level (they straddle a threshold).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
import math
from typing import Any, Iterable, Mapping

# Criteria version. Bump this (``v2`` ...) whenever a threshold, the overall
# formula or a required task field changes; runs are only ever averaged with
# runs of the same version.
CRITERIA_VERSION = "v2"

# The eight axes, in radar order. These exact strings are the axis names in
# ``task.yaml`` (``axis: <one axis>`` in v2; legacy ``axes: [...]`` migrates
# to its first element) and the keys of per-run axis scores in
# ``results.json``.
AXES: tuple[str, ...] = (
    "Coding",
    "Phân tích",
    "Suy luận",
    "Tốc độ",
    "Đúng việc",
    "Chi phí",
    "Ổn định",
    "Trí nhớ",
)

# Stable ASCII keys for the axes (radar data, the frontend). The Vietnamese
# names above stay the canonical names; these keys are only identifiers.
AXIS_KEYS: dict[str, str] = {
    "Coding": "coding",
    "Phân tích": "phan-tich",
    "Suy luận": "suy-luan",
    "Tốc độ": "toc-do",
    "Đúng việc": "dung-viec",
    "Chi phí": "chi-phi",
    "Ổn định": "on-dinh",
    "Trí nhớ": "tri-nho",
}

MIN_SCORE = 0.0
MAX_SCORE = 100.0
# One decimal place, half-up (``Decimal`` -- Python's ``round`` is banker's
# rounding, so 19.95 would round to 19.9 instead of 20.0 and land one level
# below the threshold it sits on).
ROUND_DIGITS = 1
# Even Dreyfus steps: 0-<20, 20-<40, 40-<60, 60-<80, 80-100.
LEVEL_STEP = 20
LEVEL_COUNT = 5
# Runs of the same criteria version needed before the overall is official.
MIN_OFFICIAL_RUNS = 3
# Tasks (by primary axis) an axis needs in one run before it gets a score.
# Below this the axis is "chưa đủ dữ liệu" (score None), never 0.
MIN_TASKS_PER_AXIS = 3
# Axis data states recorded in every v2 stamp (``axes_status``).
AXIS_STATUS_OK = "ok"
AXIS_STATUS_INSUFFICIENT = "insufficient"
AXIS_STATUS_NO_TASKS = "no_tasks"
# The two cost bases a Chi phí task can declare a budget in (stamp field
# values for ``cost_graded_bases`` / ``cost_missing_measurements``): GPU
# minutes for a GPU (Kaggle) worker, USD from the relay spend ledger for
# a paid worker. A task declares at least one; grading uses whichever
# bases the worker actually measured.
COST_BASIS_GPU_MINUTES = "gpu_minutes"
COST_BASIS_USD = "usd"
COST_BASES: tuple[str, ...] = (COST_BASIS_GPU_MINUTES, COST_BASIS_USD)


@dataclass(frozen=True)
class Level:
    """One Dreyfus level. ``low`` is inclusive, ``high`` is exclusive, except
    the last level, which includes 100."""

    number: int  # 1..5
    name_en: str
    name_vi: str
    desc_en: str
    desc_vi: str
    low: float
    high: float

    @property
    def i18n_name_key(self) -> str:
        return f"bench.level.{self.number}.name"

    @property
    def i18n_desc_key(self) -> str:
        return f"bench.level.{self.number}.desc"


LEVELS: tuple[Level, ...] = (
    Level(1, "Novice", "Mới bắt đầu",
          "Needs step-by-step guidance; succeeds only on familiar, guided work.",
          "Cần hướng dẫn từng bước; chỉ làm được việc quen thuộc, có người dẫn.",
          0, 20),
    Level(2, "Advanced Beginner", "Mới có kinh nghiệm",
          "Handles routine work alone; still needs help when the situation changes.",
          "Tự làm được việc thường gặp; vẫn cần giúp khi tình huống thay đổi.",
          20, 40),
    Level(3, "Competent", "Vững việc",
          "Plans and finishes standard work end to end; spots the usual problems.",
          "Tự lập kế hoạch và làm xong việc chuẩn từ đầu tới cuối; thấy được lỗi thường gặp.",
          40, 60),
    Level(4, "Proficient", "Thành thạo",
          "Sees the whole situation, prioritises well and adapts when it changes.",
          "Nhìn được toàn cảnh, biết ưu tiên và ứng biến khi tình huống thay đổi.",
          60, 80),
    Level(5, "Expert", "Chuyên gia",
          "Acts on intuition built from deep experience; handles the hardest cases.",
          "Làm theo trực giác từ kinh nghiệm sâu; xử lý được ca khó nhất.",
          80, 100),
)


def level_i18n_key(number: int, field: str = "name") -> str:
    """The frontend i18n key for a level, e.g. ``bench.level.2.name``."""
    if number not in range(1, LEVEL_COUNT + 1):
        raise ValueError(f"level must be 1..{LEVEL_COUNT}, got {number!r}")
    if field not in ("name", "desc"):
        raise ValueError(f"level i18n field must be 'name' or 'desc', got {field!r}")
    return f"bench.level.{number}.{field}"


def level_to_dict(level: Level | None) -> dict[str, Any] | None:
    """A level as plain JSON data (what goes into ``results.json``)."""
    if level is None:
        return None
    return {"level": level.number, "name_en": level.name_en, "name_vi": level.name_vi,
            "name_i18n_key": level.i18n_name_key, "desc_i18n_key": level.i18n_desc_key,
            "range": [level.low, level.high]}


def _round_fraction_1dp(value: Fraction) -> float:
    """Round an exact rational to one decimal place, half-up (away from
    zero at the half), with integer arithmetic only -- no float ever
    touches the value, so an exact ``x.x5`` boundary cannot be lost to
    binary representation error before the rounding (b5-review R1)."""
    sign = -1 if value < 0 else 1
    scaled = abs(value) * 10
    quotient, remainder = divmod(scaled.numerator, scaled.denominator)
    if 2 * remainder >= scaled.denominator:
        quotient += 1
    return float(Decimal(sign * quotient).scaleb(-1))


def _fraction_of_number(value: int | float) -> Fraction:
    """The exact decimal a finite int/float stands for: ``Decimal(str(v))``
    is the shortest decimal that round-trips to ``v`` (``42.3`` -> ``423/10``),
    so axis scores and run overalls -- one-decimal values by construction --
    enter the mean as exact tenths, never as binary approximations."""
    return Fraction(Decimal(str(value)))


def _exact_mean_1dp(values: list[float]) -> float:
    """Mean of checked scores, computed exactly and rounded half-up to
    one decimal place ONCE, at the end (see :func:`_round_fraction_1dp`).

    The float pipeline this replaces (``sum(values) / len(values)`` then
    round) destroyed exact ``.x5`` boundaries before rounding:
    ``(55.8 + 42.9) / 2 == 49.349999999999994`` rounds to 49.3 instead of
    49.4, and a 39.95 mean landed at 39.9 -- one Dreyfus level low."""
    total = sum((_fraction_of_number(v) for v in values), Fraction(0))
    return _round_fraction_1dp(total / len(values))


def round_score(value: float) -> float:
    """Round to one decimal place, half-up (see ``ROUND_DIGITS``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"score must be a finite number, got {value!r}")
    return _round_fraction_1dp(_fraction_of_number(value))


def _check_score(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{field} must be a finite number, got {value!r}")
    if not MIN_SCORE <= value <= MAX_SCORE:
        raise ValueError(f"{field} must be within [{MIN_SCORE}, {MAX_SCORE}], got {value!r}")
    return float(value)


def axis_score(scores: Iterable[float | None]) -> float | None:
    """Legacy v1 helper: the mean of per-task 0-100 scores.

    Kept so v1-era callers/tests keep working; v2 scoring does NOT use it
    (v2 axis scores are pass rates -- see :func:`axis_score_from_counts`).
    ``None`` entries are skipped; ``None`` when nothing usable remains.
    """
    usable = [_check_score(s, "task score") for s in scores if s is not None]
    if not usable:
        return None
    return _exact_mean_1dp(usable)


def _check_count(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer, got {value!r}")
    return value


def axis_status(total: int) -> str:
    """The data state of one axis with ``total`` primary-axis tasks."""
    total = _check_count(total, "axis task total")
    if total == 0:
        return AXIS_STATUS_NO_TASKS
    if total < MIN_TASKS_PER_AXIS:
        return AXIS_STATUS_INSUFFICIENT
    return AXIS_STATUS_OK


def axis_score_from_counts(passed: int, total: int) -> float | None:
    """One axis in one run (v2): the pass rate of its primary-axis tasks.

    ``100 * passed / total``, rounded half-up to one decimal. ``None``
    when ``total < MIN_TASKS_PER_AXIS`` -- not enough data is not a 0.
    """
    passed = _check_count(passed, "axis passed count")
    total = _check_count(total, "axis task total")
    if passed > total:
        raise ValueError(f"axis passed count {passed} exceeds total {total}")
    if total < MIN_TASKS_PER_AXIS:
        return None
    # Exact fraction, rounded once: 100 * passed / total as a float can
    # sit a hair below an exact .x5 boundary for large totals.
    return _round_fraction_1dp(Fraction(100 * passed, total))


def _normalize_axis_count(axis: str, raw: Any) -> dict[str, int]:
    if isinstance(raw, Mapping):
        passed, total = raw.get("passed"), raw.get("total")
    elif isinstance(raw, (tuple, list)) and len(raw) == 2:
        passed, total = raw
    else:
        raise ValueError(f"axis count for {axis!r} must be {{'passed', 'total'}}, got {raw!r}")
    passed = _check_count(passed, f"axis {axis!r} passed count")
    total = _check_count(total, f"axis {axis!r} task total")
    if passed > total:
        raise ValueError(f"axis {axis!r} passed count {passed} exceeds total {total}")
    return {"passed": passed, "total": total}


def scores_from_counts(axis_counts: Mapping[str, Any]) -> tuple[dict[str, float | None],
                                                                 dict[str, dict[str, int]],
                                                                 dict[str, str]]:
    """``(axes, axes_counts, axes_status)`` for one run from per-axis counts.

    Every one of the eight axes appears in all three maps; an axis missing
    from ``axis_counts`` counts as ``{"passed": 0, "total": 0}``. Unknown
    axis keys are an error -- a count for a non-axis must never silently
    vanish or invent a ninth axis.
    """
    if not isinstance(axis_counts, Mapping):
        raise ValueError(f"axis_counts must be a mapping, got {type(axis_counts).__name__}")
    unknown = [axis for axis in axis_counts if axis not in AXES]
    if unknown:
        raise ValueError(f"axis_counts has unknown axes: {unknown!r} (axes: {list(AXES)})")
    counts = {axis: _normalize_axis_count(axis, axis_counts.get(axis, {"passed": 0, "total": 0}))
              for axis in AXES}
    axes = {axis: axis_score_from_counts(counts[axis]["passed"], counts[axis]["total"]) for axis in AXES}
    status = {axis: axis_status(counts[axis]["total"]) for axis in AXES}
    return axes, counts, status


def axes_status_for(axis_counts: Mapping[str, Any]) -> dict[str, str]:
    """Per-axis data status from counts (see :func:`scores_from_counts`)."""
    return scores_from_counts(axis_counts)[2]


def overall_axes_count(axis_scores: Mapping[str, float | None]) -> int:
    """How many axes carry a score -- the ``overall_axes`` of a stamp."""
    return sum(1 for axis in AXES if axis_scores.get(axis) is not None)


def _measurement(value: Any, *, positive: bool = False) -> tuple[str, float | None]:
    """Classify one runtime measurement/declaration for grading:
    ``("ok", float)`` for a finite number in range (``>= 0``, or ``> 0``
    with ``positive``), ``("missing", None)`` for ``None`` (not reported),
    ``("invalid", None)`` for anything present but unusable -- a bool, a
    string, NaN/inf, a negative time/cost, a non-positive par. Grading
    never raises on a broken measurement (b5-review R8): the task simply
    fails its axis condition and the detail records the broken field, so
    one malformed outcome cannot crash the whole stamp."""
    if value is None:
        return ("missing", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value):
        return ("invalid", None)
    if value < 0 or (positive and value == 0):
        return ("invalid", None)
    return ("ok", float(value))


def speed_axis_detail(*, wall_seconds: float | None = None,
                      par_seconds: float | None = None) -> dict[str, Any]:
    """The Tốc độ verdict for one task, with what was wrong with the
    measurement. ``passed`` only when the wall time is a real measurement
    (finite, ``>= 0``, not a bool) at or under a real par (finite,
    ``> 0``): an unmeasured or broken time cannot prove the par was met,
    and an infinite par proves nothing either. Returns
    ``{"passed": bool, "invalid_measurements": [...],
    "missing_measurements": [...]}`` (field names) so the stamp can
    record exactly which measurement was broken or absent."""
    invalid: list[str] = []
    missing: list[str] = []
    wall_state, wall = _measurement(wall_seconds)
    par_state, par = _measurement(par_seconds, positive=True)
    for field, state in (("wall_seconds", wall_state), ("par_seconds", par_state)):
        if state == "invalid":
            invalid.append(field)
        elif state == "missing":
            missing.append(field)
    passed = wall is not None and par is not None and wall <= par
    return {"passed": passed, "invalid_measurements": invalid,
            "missing_measurements": missing}


def cost_axis_detail(*, cost_gpu_minutes: float | None = None,
                     cost_budget_gpu_minutes: float | None = None,
                     cost_usd: float | None = None,
                     cost_budget_usd: float | None = None) -> dict[str, Any]:
    """The Chi phí verdict for one task, with what was actually graded.

    A Chi phí task declares at least one budget (GPU minutes and/or USD).
    Every declared budget the worker reported a measurement for must not
    be exceeded, and at least one declared budget must really be graded:
    a GPU worker reports GPU minutes, a paid (relay) worker reports USD
    from the spend ledger, and a worker that reports neither measurement
    cannot prove it stayed in budget -- that is a fail, never a pass by
    default. Returns ``{"passed": bool, "graded_bases": [...],
    "missing_measurements": [...], "invalid_measurements": [...],
    "invalid_budgets": [...]}`` (bases from :data:`COST_BASES`) so the
    stamp can record exactly which budgets were graded, which declared
    budgets had no usable measurement, and which measurements/budgets
    were broken (present but not a finite non-negative number -- an
    infinite GPU time or spend line is a broken measurement, never a
    crash and never a pass; it counts as missing for grading and is
    named in ``invalid_measurements``). A declared budget that is itself
    broken (``invalid_budgets``) fails the task: no measurement can
    prove it stayed within a budget that is not a number. A measurement
    for a basis with no declared budget is not graded (it proves nothing
    about a budget the task never set).
    """
    pairs = ((COST_BASIS_GPU_MINUTES, cost_gpu_minutes, cost_budget_gpu_minutes),
             (COST_BASIS_USD, cost_usd, cost_budget_usd))
    graded: list[str] = []
    missing: list[str] = []
    invalid_measurements: list[str] = []
    invalid_budgets: list[str] = []
    within = True
    for basis, measured, budget in pairs:
        if budget is None:
            continue
        budget_state, budget_value = _measurement(budget)
        if budget_state != "ok":
            invalid_budgets.append(basis)
            continue
        measured_state, measured_value = _measurement(measured)
        if measured_state == "missing":
            missing.append(basis)
            continue
        if measured_state == "invalid":
            missing.append(basis)
            invalid_measurements.append(basis)
            continue
        graded.append(basis)
        if measured_value > budget_value:
            within = False
    return {"passed": bool(graded) and within and not invalid_budgets,
            "graded_bases": graded, "missing_measurements": missing,
            "invalid_measurements": invalid_measurements,
            "invalid_budgets": invalid_budgets}


def task_counts_as_passed(axis: str, checker_passed: bool, *,
                          wall_seconds: float | None = None,
                          par_seconds: float | None = None,
                          cost_gpu_minutes: float | None = None,
                          cost_budget_gpu_minutes: float | None = None,
                          cost_usd: float | None = None,
                          cost_budget_usd: float | None = None,
                          infra_hit: bool = False) -> bool:
    """Whether one task counts as passed for its primary axis (v2).

    Base rule: the task's checker passed. Per-axis additions:

    * ``Tốc độ``: also ``wall_seconds <= par_seconds`` with both a real
      measurement/declaration -- see :func:`speed_axis_detail` (an
      unmeasured, negative, boolean or non-finite time, or a broken par,
      cannot prove the par was met and never crashes the grading).
    * ``Chi phí``: also every declared budget the worker measured is
      within budget, with at least one budget really graded -- see
      :func:`cost_axis_detail` (GPU minutes and/or USD).
    * ``Ổn định``: also no infrastructure error / rerun hit the task;
      only an explicit ``infra_hit is False`` proves that -- an unknown
      or non-boolean infra signal fails closed.
    """
    if axis not in AXES:
        raise ValueError(f"unknown axis {axis!r} (axes: {list(AXES)})")
    if not checker_passed:
        return False
    if axis == "Tốc độ":
        return speed_axis_detail(wall_seconds=wall_seconds,
                                 par_seconds=par_seconds)["passed"]
    if axis == "Chi phí":
        return cost_axis_detail(
            cost_gpu_minutes=cost_gpu_minutes,
            cost_budget_gpu_minutes=cost_budget_gpu_minutes,
            cost_usd=cost_usd, cost_budget_usd=cost_budget_usd)["passed"]
    if axis == "Ổn định":
        return infra_hit is False
    return True


def run_overall(axis_scores: Mapping[str, float | None]) -> float | None:
    """Overall of one run (v2): the unweighted mean of the axes that HAVE
    data, rounded to one decimal place. ``None`` only when no axis has a
    score. Pair with :func:`overall_axes_count` so a mean over fewer than
    eight axes is always labelled as such."""
    values = []
    for axis in AXES:
        score = axis_scores.get(axis)
        if score is None:
            continue
        values.append(_check_score(score, f"axis score {axis!r}"))
    if not values:
        return None
    return _exact_mean_1dp(values)


def level_for(overall: float | None) -> Level | None:
    """The Dreyfus level for an (already rounded) overall. ``None`` in,
    ``None`` out. A score of exactly 100 is Expert (the last band is closed
    on both ends); a score on a boundary belongs to the higher level."""
    if overall is None:
        return None
    score = _check_score(overall, "overall")
    for level in LEVELS:
        if level.low <= score < level.high or (level.number == LEVEL_COUNT and score == MAX_SCORE):
            return level
    raise AssertionError(f"unreachable: score {score} matches no Dreyfus level")  # pragma: no cover


def radar_data(axis_scores: Mapping[str, float | None]) -> list[dict[str, Any]]:
    """Axis scores in radar order for the Bench page (``RadarChart``).

    One entry per axis: ``{"axis": <Vietnamese name>, "key": <ascii key>,
    "score": <0-100 or None>}``. Unscored axes keep ``score: None`` so the
    chart can show the gap instead of silently plotting zero.
    """
    out = []
    for axis in AXES:
        score = axis_scores.get(axis)
        if score is not None:
            score = _check_score(score, f"axis score {axis!r}")
        out.append({"axis": axis, "key": AXIS_KEYS[axis], "score": score})
    return out


def make_run_stamp(*, system_config: Mapping[str, Any],
                   network: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The stamp every run carries: criteria version + system config + network.

    ``system_config`` describes the system under test (recommended keys:
    ``worker``, ``model``, ``harness``, ``harness2`` -- the worker/model that
    ran plus the harness versions that drove it). ``network`` is ``None`` for
    an offline run, else ``{"mode": "allowlist", "hosts": [...]}`` with the
    hosts the owner approved for that run.
    """
    if not isinstance(system_config, Mapping):
        raise ValueError(f"system_config must be a mapping, got {type(system_config).__name__}")
    stamp: dict[str, Any] = {"criteria_version": CRITERIA_VERSION,
                             "system_config": dict(system_config)}
    if network is None:
        stamp["network"] = {"mode": "offline", "hosts": []}
    else:
        if not isinstance(network, Mapping):
            raise ValueError(f"network must be a mapping or None, got {type(network).__name__}")
        mode = network.get("mode", "allowlist")
        if mode not in ("offline", "allowlist"):
            raise ValueError(f"network mode must be 'offline' or 'allowlist', got {mode!r}")
        hosts = network.get("hosts", [])
        if not isinstance(hosts, list) or any(not isinstance(h, str) for h in hosts):
            raise ValueError(f"network hosts must be a list of strings, got {hosts!r}")
        stamp["network"] = {"mode": mode, "hosts": list(hosts)}
    return stamp


def build_run_result(*, axis_scores: Mapping[str, float | None] | None = None,
                     axis_counts: Mapping[str, Any] | None = None,
                     system_config: Mapping[str, Any],
                     network: Mapping[str, Any] | None = None,
                     gate_set: str = "gate-v1") -> dict[str, Any]:
    """One run's result record (the per-run shape in ``results.json``).

    Pass ``axis_counts`` (``{axis: {"passed": p, "total": t}}``) and the
    axis scores are derived from the counts -- the v2 path the run driver
    uses. ``axis_scores`` alone stays accepted for callers that already
    hold scores; when both are given they must agree exactly, so a stamp
    can never carry a score its counts do not back. The record always
    carries ``overall_axes``; ``axes_counts``/``axes_status`` are the
    per-axis counts and data states (``None`` only on the scores-only
    legacy path, where counts are genuinely unknown).

    ``level_unstable`` is ``None`` here: it is only meaningful across runs,
    so ``annotate_runs`` fills it in once the runs are grouped (see below).
    ``gate_set`` names the fixed gate task set this run used (``gate-v1``);
    official overalls only ever mix runs of the same gate set AND the same
    criteria version, so v1 and v2 runs never average together.
    """
    if axis_counts is not None:
        axes, counts, status = scores_from_counts(axis_counts)
        if axis_scores is not None:
            for axis in AXES:
                given = axis_scores.get(axis)
                if given is not None:
                    given = _check_score(given, f"axis score {axis!r}")
                if given != axes[axis]:
                    raise ValueError(
                        f"axis score for {axis!r} ({given!r}) does not match its counts "
                        f"{counts[axis]!r} (pass rate {axes[axis]!r})")
        axes_counts_out: dict[str, Any] | None = counts
        axes_status_out: dict[str, str] | None = status
    elif axis_scores is not None:
        axes = {axis: (None if axis_scores.get(axis) is None
                       else _check_score(axis_scores[axis], f"axis score {axis!r}"))
                for axis in AXES}
        axes_counts_out = None
        axes_status_out = None
    else:
        raise ValueError("build_run_result needs axis_counts (v2) or axis_scores")
    overall = run_overall(axes)
    record = {"criteria_version": CRITERIA_VERSION,
              "gate_set": gate_set,
              "axes": axes,
              "axes_counts": axes_counts_out,
              "axes_status": axes_status_out,
              "overall": overall,
              "overall_axes": overall_axes_count(axes),
              "level": level_to_dict(level_for(overall)),
              "level_unstable": None,
              **make_run_stamp(system_config=system_config, network=network)}
    return record


def _is_valid_overall(value: Any) -> bool:
    """True when ``value`` is a usable run overall: a finite score in
    [0, 100] (``None`` -- no axis reached the data floor -- is not)."""
    try:
        _check_score(value, "run overall")
    except ValueError:
        return False
    return True


def official_overall(runs: Iterable[Mapping[str, Any]],
                     *, criteria_version: str = CRITERIA_VERSION,
                     gate_set: str | None = None) -> dict[str, Any]:
    """The official overall over a set of runs.

    Only runs whose ``criteria_version`` matches EXACTLY are averaged --
    a run from another version, and a run with no ``criteria_version``
    at all (missing is not a match), are counted in ``excluded_runs``
    and never mixed in. When ``gate_set`` is given, only runs of that
    exact gate set are averaged (a run of another gate set measured a
    different task list, so its overall is not comparable; a run with
    no ``gate_set`` never joins a named gate by default); pass it
    whenever the runs carry one. A run whose ``overall`` is not a
    finite score in [0, 100] (or an entry that is not a run record at
    all) is likewise excluded, never averaged and never fatal: run
    records reach here from stamps on disk, so one broken record must
    not crash the summary. A matching run with ``overall`` still
    ``None`` (no axis reached the data floor) simply does not count
    yet. The mean is rounded to one decimal place (half-up) before
    the level is looked up. ``official`` is true only with at least
    ``MIN_OFFICIAL_RUNS`` matching runs; with fewer, the overall is
    still reported (so the page can show progress) but must be
    displayed as "not official yet". ``level_unstable`` is true when
    the matching runs do not all sit in the same Dreyfus level.
    """
    matching: list[float] = []
    excluded = 0
    for run in runs:
        if not isinstance(run, Mapping):
            excluded += 1
            continue
        if run.get("criteria_version") != criteria_version:
            excluded += 1
            continue
        if gate_set is not None and run.get("gate_set") != gate_set:
            excluded += 1
            continue
        overall = run.get("overall")
        if overall is None:
            continue
        if not _is_valid_overall(overall):
            excluded += 1
            continue
        matching.append(_check_score(overall, "run overall"))
    overall = _exact_mean_1dp(matching) if matching else None
    levels = {level_for(score).number for score in matching}
    return {"criteria_version": criteria_version,
            "gate_set": gate_set,
            "overall": overall,
            "official": len(matching) >= MIN_OFFICIAL_RUNS,
            "runs": len(matching),
            "excluded_runs": excluded,
            "level": level_to_dict(level_for(overall)),
            "level_unstable": len(levels) > 1}


def annotate_runs(runs: Iterable[Mapping[str, Any]],
                  *, criteria_version: str = CRITERIA_VERSION,
                  gate_set: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Stamp ``level_unstable`` onto each run record and return the official
    summary alongside: ``(annotated_runs, official_overall(...))``.

    Runs from another criteria version -- or with no
    ``criteria_version`` at all (missing is not a match) -- and, when
    ``gate_set`` is given, runs of another gate set or with no gate
    set, keep ``level_unstable: None``: they do not take part in this
    version's stability judgement (the same exact-match scope as
    :func:`official_overall`, including its refusal of an ``overall``
    that is not a finite score in [0, 100]). Entries that are not run
    records at all are dropped: they carry nothing to stamp.
    """
    runs = list(runs)
    summary = official_overall(runs, criteria_version=criteria_version, gate_set=gate_set)
    annotated = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        copy = dict(run)
        in_scope = (run.get("criteria_version") == criteria_version
                    and (gate_set is None or run.get("gate_set") == gate_set)
                    and _is_valid_overall(run.get("overall")))
        copy["level_unstable"] = summary["level_unstable"] if in_scope else None
        annotated.append(copy)
    return annotated, summary
