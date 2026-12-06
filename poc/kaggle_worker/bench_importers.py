"""Import external bench tasks into Kite task folders (worker (b) — Gói 7).

Two importers, one per source. Both write a task folder that the bench
validator (``bench_standard``) accepts, and both **skip with an explicit
reason** when the source cannot be expressed — nothing is silently
dropped, nothing is silently invented. Every skip is an ``ImportResult``
with ``skipped=True`` and a ``reason`` naming the missing requirement.

Field maps (the contract — tests assert each line of these tables):

Terminal-Bench (``import_terminal_bench``; source layout verified against
the Terminal-Bench task docs, 2026-11-25: ``task.yaml`` + ``Dockerfile`` +
``run-tests.sh`` + ``tests/test_outputs.py`` + ``solution.sh``)::

    TB directory name            -> Kite ``id`` (the TB id IS the dir name)
    TB ``instruction``           -> Kite ``goal``
    TB ``difficulty``            -> Kite ``difficulty`` (verbatim; missing -> "unknown")
    TB ``max_agent_timeout_sec`` -> Kite ``timeouts.agent``
    TB ``max_test_timeout_sec``  -> Kite ``timeouts.test``
    TB ``Dockerfile``            -> copied verbatim; Kite ``environment.dockerfile``
    TB ``tests/``                -> copied VERBATIM to Kite ``tests/`` (hidden tests)
    TB ``run-tests.sh``          -> copied verbatim (reference; how TB ran the tests)
    TB ``docker-compose.yaml``   -> copied verbatim when present (reference)
    TB ``solution.sh``/``.yaml`` -> copied to ``tb-solution/`` (reference ONLY)
    TB ``category``/``tags``/``author_*``/``parser_name``/estimates
                                 -> Kite ``terminal_bench:`` provenance block
                                 (extra top-level key; the validator ignores it)

    Primary axis (chuẩn v2 — one ``axis:`` per task, declared at import,
    before the task runs; ``axes:`` is never written for TB imports):
    - The importer maps TB ``category`` (primary) and ``tags`` (fallback
      when the category is unmapped) to one of the eight Kite axes through
      the explicit tables ``TB_CATEGORY_AXIS`` / ``TB_TAG_AXIS`` below.
      Reasoning-first categories (``mathematics``, ``scientific-computing``,
      ``security``, ``games``) map to ``Suy luận``; speed categories/tags
      map to ``Tốc độ``; the engineering categories map to ``Coding``.
    - An unmapped category defaults to ``Coding`` and the import result
      says so (``axis_source="default"`` + a warning naming the task), so
      a batch import report can list every task that used the default.
    - ``Tốc độ`` needs ``par_seconds``: derived from the TB
      ``expert_time_estimate_min`` (× 60) or an explicit TB par field /
      the importer's ``par_seconds`` parameter. ``max_agent_timeout_sec``
      is a hard cap, not a par, and is never used as one. A *mapped*
      ``Tốc độ`` task without a par is downgraded to ``Coding``
      (``axis_source="downgraded_no_par"`` + warning) instead of failing
      validation for the whole import; an *overridden* ``Tốc độ`` task
      without a par is skipped with a reason (the importer's explicit
      declaration cannot be expressed).
    - No TB category maps to ``Chi phí`` (TB carries no GPU budget),
      ``Phân tích`` / ``Đúng việc`` (no TB field maps to
      ``expected_files`` — the TB convention "a file named in both the
      tests and the solution is an expected output" is a heuristic, not
      a field), ``Trí nhớ`` (no ``lesson_ref``) or ``Ổn định`` (TB
      checkers verify work products, not run stability). Those axes are
      reachable only through an explicit axis override, and only when
      the required field is supplied (import parameter or an explicit
      TB metadata field); otherwise the import is skipped with a reason
      instead of inventing the field.
    - Override: ``axis=`` applies to the imported task,
      ``axis_by_category=`` applies per TB category (more specific, so
      it wins over ``axis=``); both win over the tables.
      ``parse_axis_override`` parses the CLI/API text form
      (``"Suy luận"`` or ``"debugging=Coding,mathematics=Suy luận"``).

    NOT mapped:
    - ``solution.sh`` is a *script* that produces the fix, not a file patch,
      so it does NOT become Kite ``solution.*`` (which holds repo file
      contents for ``make_fixture(..., solved=True)``).
    - The TB starting state lives in the Docker image, not in files: the
      imported task gets an EMPTY ``files/`` directory (the validator only
      needs the directory to exist) and the run driver must build the
      starting state from the copied ``Dockerfile`` (worker (c) territory).

    Skipped (with reason) when: no ``task.yaml`` / not a mapping / no
    ``instruction`` / ``parser_name`` is not ``pytest`` / no ``tests/`` /
    no ``Dockerfile`` / a timeout is present but not a positive number /
    an overridden axis lacks its required field (par, budget,
    ``expected_files``, ``lesson_ref``) / the produced task fails bench
    validation / the destination already exists.

SWE-bench (``import_swebench``; one instance dict from the dataset)::

    instance ``instance_id``     -> Kite ``id``
    instance ``problem_statement``-> Kite ``goal``
    instance ``repo``            -> Kite ``repo``
    instance ``base_commit``     -> Kite ``base_commit``
    gold ``patch``: files it touches that are NOT tests
                                 -> Kite ``expected_files`` (kept as the
                                 field the ``Phân tích`` / ``Đúng việc``
                                 axes require, and as metadata otherwise)
    gold ``patch``: touches no non-test file
                                 -> no ``expected_files`` can be derived

    Primary axis (chuẩn v2 — one ``axis:`` per task, declared at import,
    before the task runs; ``axes:`` is never written for SWE imports):
    - Default ``Coding`` (``axis_source="default"``): a SWE-bench task is
      a code fix verified by the FAIL_TO_PASS / PASS_TO_PASS tests, so
      the checker measures coding. The decision is recorded in the
      ``swe_bench.axis_decision`` provenance block and on the import
      result, mirroring the Terminal-Bench importer's
      ``terminal_bench.axis_decision``.
    - Override: ``axis=`` applies to the imported instance,
      ``axis_by_repo=`` per ``repo``, ``axis_by_instance=`` per
      ``instance_id`` (instance > repo > global > default).
      ``parse_swe_axis_override`` parses the CLI/API text form
      (``"Suy luận"``, ``"django/django=Suy luận"`` for a repo,
      ``"django__django-12345=Coding"`` for one instance). No axis is
      inferred from FAIL_TO_PASS / PASS_TO_PASS or the patch shape —
      SWE-bench metadata carries no axis classification, so anything
      other than the Coding default is the importer's explicit
      declaration.
    - An overridden axis that needs a field is expressed only when the
      field is supplied, else the import is skipped with a reason:
      ``Tốc độ`` needs ``par_seconds`` (import parameter or an explicit
      instance par field; the caller-supplied timeouts are caps, never
      a par), ``Chi phí`` needs a budget (``cost_budget_gpu_minutes``
      or ``cost_budget_usd``), ``Phân tích`` / ``Đúng việc`` need
      ``expected_files`` (the gold patch's non-test files when it has
      any, else the import parameter), ``Trí nhớ`` needs ``lesson_ref``.
      The skip reason names the missing field and how to supply it at
      import (or by editing ``task.yaml`` after a default import).
    ``test_patch`` applied to a checkout of the repo at ``base_commit``
                                 -> Kite ``tests/`` (hidden tests)
    instance ``FAIL_TO_PASS`` / ``PASS_TO_PASS``
                                 -> Kite ``swe_bench:`` provenance block
    gold ``patch`` / ``test_patch`` -> kept as ``swe_bench_patch.diff`` /
                                 ``swe_bench_test_patch.diff`` (provenance)
    caller-supplied ``timeouts`` -> Kite ``timeouts`` (SWE-bench carries
                                 no timeouts; the caller decides — there is
                                 NO hidden default)
    SWE-bench carries no difficulty -> Kite ``difficulty`` is the explicit
                                 marker ``SWE_DIFFICULTY_UNRATED``
                                 ("chưa xếp hạng"), never a fake level

    NOT mapped / limits (documented, not silent):
    - Python-centric: SWE-bench is a Python benchmark; the test-file
      heuristic (``_is_test_path``) only knows Python test layouts.
    - The default axis is ``Coding`` alone: a SWE-bench instance says
      nothing about speed, memory, cost or stability, so those axes are
      reachable only through an explicit override with its required
      field supplied (see the primary-axis block above).
    - Per-repo environment setup is NOT automated: SWE-bench keeps install
      commands per repository, not per instance, so the imported task has
      an empty ``environment:`` and the task author must add the repo's
      setup. (This is why SWE-bench tasks are heavy to run.)
    - ``RepoTask.fix`` has no source in SWE-bench (the dataset has no fix
      commit SHA); the dispatcher (``bench.py``) therefore treats the
      folder's ``tests/`` as the hidden tests and documents the placeholder
      it uses for ``fix`` — see ``dispatch_v1_task``.
    - ``test_patch`` is a diff, not file contents: materialising ``tests/``
      needs a checkout of the repo at ``base_commit`` (``repo_checkout``).
      Without one the import is skipped with a reason, not guessed.

    Skipped (with reason) when: a required instance field is missing /
    empty / ``test_patch`` touches no file / ``repo_checkout`` is missing /
    the checkout is not a git repo at ``base_commit`` / ``git apply`` of
    the test patch fails / an overridden axis lacks its required field
    (par, budget, ``expected_files``, ``lesson_ref``) / the produced task
    fails bench validation / the destination already exists.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
import shutil
import subprocess
from pathlib import Path
import tempfile

import yaml

from .bench_criteria import AXES
from .bench_standard import load_task_file, load_yaml_capped, validate_task_data

# --- shared -----------------------------------------------------------------

TB_SOURCE = "terminal-bench"
SWE_SOURCE = "swe-bench"

# Terminal-Bench's own documented timeout defaults (task docs: 360.0 /
# 60.0). These are the *source's* defaults, used only when the TB task
# omits the field, and the import records a warning when it uses one.
TB_DEFAULT_AGENT_TIMEOUT_SEC = 360.0
TB_DEFAULT_TEST_TIMEOUT_SEC = 60.0
# The only TB result parser Kite's hidden-test runner (pytest) can run.
TB_SUPPORTED_PARSERS: tuple[str, ...] = ("pytest",)
# Primary-axis assignment at import (chuẩn v2): every imported TB task
# declares exactly one ``axis:`` before it runs. Keys are normalized TB
# category/tag strings (see ``_normalize_tb_key``: lower-case, ``_`` and
# spaces become ``-``). The category table covers the Terminal-Bench
# domain categories (TB 1 ``task.yaml`` / TB 2 ``task.toml`` taxonomy:
# software-engineering, debugging, data-science, machine-learning,
# security, system-administration, file-operations, games,
# scientific-computing, mathematics, data-processing, model-training,
# scripting) plus the free-form speed labels a TB author can declare
# (TB categories are free-form strings). Anything else falls through to
# the tag table, then to ``TB_DEFAULT_AXIS`` with the default recorded
# in the import result -- never silently.
TB_DEFAULT_AXIS = "Coding"
TB_CATEGORY_AXIS: dict[str, str] = {
    # Engineering deliverable verified by tests -> Coding.
    "software-engineering": "Coding",
    "scripting": "Coding",
    "debugging": "Coding",
    "data-science": "Coding",
    "data-processing": "Coding",
    "machine-learning": "Coding",
    "ml": "Coding",
    "model-training": "Coding",
    "system-administration": "Coding",
    "file-operations": "Coding",
    # Reasoning is the bottleneck (derive, infer, strategize,
    # cryptanalyze); code is the vehicle, not the deliverable.
    "mathematics": "Suy luận",
    "math": "Suy luận",
    "scientific-computing": "Suy luận",
    "security": "Suy luận",
    "games": "Suy luận",
    # Speed is the evaluation focus; needs a par (see module docstring).
    "performance": "Tốc độ",
    "performance-optimization": "Tốc độ",
    "optimization": "Tốc độ",
    "speed": "Tốc độ",
}
# Consulted only when the category is unmapped (category is TB's primary
# classification; tags are fine-grained descriptors). A tag-mapped Coding
# is recorded as ``axis_source="tag_map"``, distinct from the default.
TB_TAG_AXIS: dict[str, str] = {
    "coding": "Coding",
    "scripting": "Coding",
    "software-engineering": "Coding",
    "debugging": "Coding",
    "data-processing": "Coding",
    "data-science": "Coding",
    "machine-learning": "Coding",
    "file-operations": "Coding",
    "system-administration": "Coding",
    "mathematics": "Suy luận",
    "math": "Suy luận",
    "algorithm": "Suy luận",
    "algorithms": "Suy luận",
    "reasoning": "Suy luận",
    "logic": "Suy luận",
    "puzzle": "Suy luận",
    "games": "Suy luận",
    "chess": "Suy luận",
    "cryptography": "Suy luận",
    "crypto": "Suy luận",
    "security": "Suy luận",
    "performance": "Tốc độ",
    "performance-optimization": "Tốc độ",
    "optimization": "Tốc độ",
    "speed": "Tốc độ",
    "efficiency": "Tốc độ",
}
# How the primary axis was decided (``ImportResult.axis_source``):
# "override" / "override_category" (explicit at import), "category_map" /
# "tag_map" (the tables above), "default" (unmapped -> Coding, listed in
# the import report), "downgraded_no_par" (mapped to Tốc độ but no par
# could be derived -> Coding).
# SWE-bench carries no difficulty; this value says so explicitly instead
# of inventing a level.
SWE_DIFFICULTY_UNRATED = "chưa xếp hạng"
# Primary-axis assignment at import (chuẩn v2): a SWE-bench task is a
# code fix whose checker is the FAIL_TO_PASS / PASS_TO_PASS test set, so
# the default primary axis is Coding (coordinator decision, Việc 5).
# SWE-bench metadata (repo, FAIL_TO_PASS, patch shape) carries no axis
# classification, so no other axis is ever inferred: a different axis
# is the importer's explicit override (global, per repo, or per
# instance). ``ImportResult.axis_source`` values: "default" (Coding,
# recorded in ``swe_bench.axis_decision``), "override",
# "override_repo", "override_instance".
SWE_DEFAULT_AXIS = "Coding"


@dataclass(frozen=True)
class ImportResult:
    """The outcome of one import: either an imported task folder
    (``ok``) or a skip with an explicit ``reason``.

    ``axis`` / ``axis_source`` record the primary-axis decision (the
    axis written to ``task.yaml`` and how it was chosen -- see
    ``TB_CATEGORY_AXIS`` for Terminal-Bench, ``SWE_DEFAULT_AXIS`` for
    SWE-bench); both are ``None`` when no decision was reached (early
    skip).
    """

    task_id: str | None
    dest: Path | None
    source: str
    skipped: bool = False
    reason: str | None = None
    warnings: tuple[str, ...] = field(default_factory=tuple)
    axis: str | None = None
    axis_source: str | None = None

    @property
    def ok(self) -> bool:
        return not self.skipped and self.task_id is not None and self.dest is not None


class _SkipImport(Exception):
    """Internal: the source cannot be expressed — carry the reason out."""


def _write_task_yaml(dest: Path, data: dict) -> None:
    (dest / "task.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _validate_or_skip(data: dict, *, task_id: str) -> None:
    """The produced task must pass bench validation, or the import is a skip
    (the source cannot be expressed) — never a half-written task."""
    errors = validate_task_data(data)
    if errors:
        raise _SkipImport(
            f"bài {task_id!r} sau khi nhập không đạt chuẩn bench: "
            + "; ".join(f"{e.field}: {e.message}" for e in errors))


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _check_dest(dest_root: Path, task_id: str) -> Path:
    """The write gate: ``task_id`` becomes a directory name under
    ``dest_root``, so it must be a plain task id — never a path. Bench
    validation already enforces this on the produced ``task.yaml``, and
    this check repeats it at the exact point of writing so no caller
    can turn an id like ``../../evil`` into a write outside the bench
    root (V5-10)."""
    if not isinstance(task_id, str) or len(task_id) > 128 \
            or not _TASK_ID_RE.match(task_id):
        raise _SkipImport(f"id bài không hợp lệ (không dùng làm tên thư mục được): {task_id!r}")
    dest = Path(dest_root) / task_id
    if dest.exists():
        raise _SkipImport(f"bài {task_id!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)")
    return dest


def _copy_file(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)


def _diff_files(patch_text: str) -> list[str]:
    """Files a unified diff touches, from its ``+++ b/<path>`` lines.

    ``/dev/null`` targets (deletions) carry no new content and are left
    out — there is nothing to copy for them.
    """
    files: list[str] = []
    for line in patch_text.splitlines():
        if not line.startswith("+++ b/"):
            continue
        path = line[len("+++ b/"):].split("\t")[0].strip().strip('"')
        if path and path != "/dev/null" and path not in files:
            files.append(path)
    return files


def _is_test_path(path: str) -> bool:
    """Heuristic for "this diff file is a test" (Python-centric, see the
    module docstring): ``test_*.py`` / ``*_test.py`` / anything under a
    ``tests/`` or ``test/`` directory."""
    name = path.rsplit("/", 1)[-1]
    return (name.startswith("test_") or name.endswith("_test.py")
            or "/tests/" in f"/{path}" or "/test/" in f"/{path}")


# --- Terminal-Bench ----------------------------------------------------------


def _is_positive_finite(value: object) -> bool:
    """A usable declared number at import: finite and ``> 0`` (never a
    bool). ``inf``/``NaN`` pass a bare ``value > 0`` check (``inf > 0``)
    or slip past ``value <= 0`` (``NaN <= 0`` is False), so every par /
    budget / timeout gate here checks finiteness explicitly -- an
    ``expert_time_estimate_min: .inf`` must never become ``par_seconds:
    inf`` in a task.yaml (b5-review R2)."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)


def _unusable_field_note(data: dict, names: tuple[str, ...]) -> str | None:
    """Name the first field among ``names`` that is PRESENT but not a
    positive finite number (``"expert_time_estimate_min đang là inf
    (...)"``), so a skip/downgrade reason can say the source value was
    broken instead of claiming the field is absent. ``None`` when every
    named field is absent or usable."""
    for name in names:
        value = data.get(name)
        if value is not None and not _is_positive_finite(value):
            return f"{name} đang là {value!r} (không phải số dương hữu hạn)"
    return None


def _tb_positive_number(value: object, default: float, *, field_name: str,
                        warnings: list[str]) -> float:
    if value is None:
        warnings.append(f"TB thiếu {field_name}, dùng mặc định của Terminal-Bench ({default}s)")
        return default
    if not _is_positive_finite(value):
        raise _SkipImport(f"TB {field_name} phải là số dương hữu hạn (giây), đang là {value!r}")
    return value


def _normalize_tb_key(value: object) -> str:
    """A TB category/tag as a lookup key: lower-case, ``_``/spaces become
    ``-``, repeated ``-`` collapsed. Non-strings normalize to ``""``."""
    if not isinstance(value, str):
        return ""
    key = value.strip().lower().replace("_", "-").replace(" ", "-")
    while "--" in key:
        key = key.replace("--", "-")
    return key.strip("-")


def _check_axis_name(axis: object, *, where: str) -> str:
    if axis not in AXES:
        raise ValueError(f"{where}: trục {axis!r} không hợp lệ (8 trục: {list(AXES)})")
    return str(axis)


def resolve_tb_axis(category: object, tags: object, *,
                    axis: str | None = None,
                    axis_by_category: dict[str, str] | None = None) -> tuple[str, str, str | None]:
    """Decide one TB task's primary axis: ``(axis, axis_source, mapped_from)``.

    Precedence: per-category override (most specific) > global ``axis``
    override > ``TB_CATEGORY_AXIS`` > ``TB_TAG_AXIS`` (first matching tag,
    in declared order) > ``TB_DEFAULT_AXIS``. ``mapped_from`` is the
    normalized category/tag that produced the decision (``None`` for a
    global override). Raises ``ValueError`` for an override naming a
    non-axis -- a bad declaration is a caller error, not a skip.

    A lone string ``tags`` (``tags: performance`` instead of a YAML
    list) counts as that one tag: the author's intent is unambiguous,
    and silently dropping it would re-axis the task to the Coding
    default. Any other non-list ``tags`` shape maps nothing (the
    caller warns that the field was unusable).
    """
    cat = _normalize_tb_key(category)
    if axis_by_category:
        overrides = {_normalize_tb_key(k): _check_axis_name(v, where=f"axis_by_category[{k!r}]")
                     for k, v in axis_by_category.items()}
        if cat and cat in overrides:
            return overrides[cat], "override_category", cat
    if axis is not None:
        return _check_axis_name(axis, where="axis"), "override", None
    if cat in TB_CATEGORY_AXIS:
        return TB_CATEGORY_AXIS[cat], "category_map", cat
    tag_list = tags if isinstance(tags, list) else ([tags] if isinstance(tags, str) else [])
    for tag in tag_list:
        key = _normalize_tb_key(tag)
        if key in TB_TAG_AXIS:
            return TB_TAG_AXIS[key], "tag_map", key
    return TB_DEFAULT_AXIS, "default", cat or None


def parse_axis_override(text: str | None) -> tuple[str | None, dict[str, str]]:
    """Parse the CLI/API axis-override text into ``(axis, axis_by_category)``.

    Forms: ``"Suy luận"`` (global), ``"debugging=Coding"`` (one category),
    ``"debugging=Coding,mathematics=Suy luận"``, or a global axis plus
    per-category exceptions. Empty/``None`` means no override. Raises
    ``ValueError`` with a plain message on a bad axis or malformed pair.
    """
    if text is None or not str(text).strip():
        return None, {}
    global_axis: str | None = None
    by_category: dict[str, str] = {}
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"axis override {text!r} có mục rỗng (dạng đúng: 'Suy luận' "
                             "hoặc 'debugging=Coding,mathematics=Suy luận')")
        if "=" in part:
            raw_cat, _, raw_axis = part.partition("=")
            cat = _normalize_tb_key(raw_cat)
            if not cat:
                raise ValueError(f"axis override {part!r} thiếu category trước dấu '='")
            if cat in by_category:
                raise ValueError(f"axis override khai category {cat!r} hai lần")
            by_category[cat] = _check_axis_name(raw_axis.strip(), where=f"axis override {part!r}")
        else:
            if global_axis is not None:
                raise ValueError(f"axis override {text!r} khai hai trục toàn cục "
                                 f"({global_axis!r} và {part!r}); chỉ một trục toàn cục")
            global_axis = _check_axis_name(part, where="axis override")
    return global_axis, by_category


def _tb_positive_field(data: dict, names: tuple[str, ...]) -> tuple[float | None, str | None]:
    """First usable positive-finite field among ``names`` in TB ``data``:
    ``(value, field_name)``; ``(None, None)`` when none is usable (a
    present-but-broken value such as ``.inf`` is not usable -- see
    :func:`_unusable_field_note` for naming it in a skip reason)."""
    for name in names:
        value = data.get(name)
        if _is_positive_finite(value):
            return float(value), name
    return None, None


def _tb_par_seconds(data: dict, par_seconds: float | None) -> tuple[float | None, str | None]:
    """The par for a ``Tốc độ`` task: ``(seconds, source)``.

    Priority: the importer's explicit ``par_seconds`` parameter, an
    explicit TB par field, then ``expert_time_estimate_min`` × 60 (the
    expert pace is the par). ``max_agent_timeout_sec`` is deliberately
    NOT a par source: it is a hard cap, so par=cap would count every
    in-time pass as fast and collapse ``Tốc độ`` into ``Coding``.
    """
    if par_seconds is not None:
        return float(par_seconds), "tham số par_seconds khi nhập"
    value, name = _tb_positive_field(data, ("par_seconds", "par_time_sec"))
    if value is not None:
        return value, f"trường {name} của bài TB"
    expert, _ = _tb_positive_field(data, ("expert_time_estimate_min",))
    if expert is not None:
        par = expert * 60.0
        if math.isfinite(par):
            return par, "expert_time_estimate_min × 60"
        # A finite-but-astronomical estimate overflows to inf at x60: no
        # usable par (the caller names it via _unusable_field_note's
        # overflow check), never an infinite par_seconds.
    return None, None


def _tb_cost_budgets(data: dict, cost_budget_gpu_minutes: float | None,
                     cost_budget_usd: float | None) -> tuple[dict, dict]:
    """The declared budgets for a ``Chi phí`` task: ``(fields, sources)``.

    Either basis satisfies the axis (GPU minutes for GPU workers, USD
    for paid-relay workers -- the validator accepts either). TB has no
    standard budget field, so a budget is the import parameter or an
    explicit non-standard TB field -- never an invented number.
    """
    fields: dict = {}
    sources: dict = {}
    if cost_budget_gpu_minutes is not None:
        fields["cost_budget_gpu_minutes"] = float(cost_budget_gpu_minutes)
        sources["cost_budget_gpu_minutes"] = "tham số cost_budget_gpu_minutes khi nhập"
    else:
        value, name = _tb_positive_field(data, ("cost_budget_gpu_minutes", "gpu_budget_minutes"))
        if value is not None:
            fields["cost_budget_gpu_minutes"] = value
            sources["cost_budget_gpu_minutes"] = f"trường {name} của bài TB"
    if cost_budget_usd is not None:
        fields["cost_budget_usd"] = float(cost_budget_usd)
        sources["cost_budget_usd"] = "tham số cost_budget_usd khi nhập"
    else:
        value, name = _tb_positive_field(data, ("cost_budget_usd", "usd_budget"))
        if value is not None:
            fields["cost_budget_usd"] = value
            sources["cost_budget_usd"] = f"trường {name} của bài TB"
    return fields, sources


def import_terminal_bench(src_dir: Path | str, dest_root: Path | str, *,
                          task_id: str | None = None,
                          axis: str | None = None,
                          axis_by_category: dict[str, str] | None = None,
                          par_seconds: float | None = None,
                          cost_budget_gpu_minutes: float | None = None,
                          cost_budget_usd: float | None = None,
                          expected_files: list[str] | None = None,
                          lesson_ref: str | None = None) -> ImportResult:
    """Import one Terminal-Bench task folder into a Kite task folder.

    The TB task id is the source directory's name (Terminal-Bench has no
    id field in ``task.yaml``); pass ``task_id`` to override it.

    The task's ONE primary axis (chuẩn v2) is declared here, at import,
    before the task ever runs: ``axis`` / ``axis_by_category`` override
    the category/tag tables (see ``resolve_tb_axis``). ``par_seconds``
    and ``cost_budget_gpu_minutes`` / ``cost_budget_usd`` supply the
    required fields of the ``Tốc độ`` / ``Chi phí`` axes when TB
    metadata does not carry them; ``expected_files`` / ``lesson_ref``
    do the same for ``Phân tích`` / ``Đúng việc`` / ``Trí nhớ`` (TB has
    no such fields, so an override to those axes needs them supplied
    here — the import parameter wins over a same-named field in the TB
    task data when both exist).
    A bad override (non-axis, non-positive par/budget, malformed
    ``expected_files`` / ``lesson_ref``) raises ``ValueError``; a source
    that cannot express the declared axis is skipped with a reason (or,
    for a table-mapped ``Tốc độ`` without a par, downgraded to
    ``Coding`` with the downgrade recorded).
    """
    if axis is not None:
        _check_axis_name(axis, where="axis")
    if axis_by_category:
        for cat, name in axis_by_category.items():
            _check_axis_name(name, where=f"axis_by_category[{cat!r}]")
    for name, value in (("par_seconds", par_seconds),
                        ("cost_budget_gpu_minutes", cost_budget_gpu_minutes),
                        ("cost_budget_usd", cost_budget_usd)):
        if value is not None and not _is_positive_finite(value):
            raise ValueError(f"{name} phải là số dương hữu hạn, đang là {value!r}")
    if expected_files is not None and not (
            isinstance(expected_files, list) and expected_files
            and all(isinstance(p, str) and p.strip() for p in expected_files)):
        raise ValueError("expected_files phải là danh sách không rỗng các đường dẫn chuỗi không rỗng, "
                         f"đang là {expected_files!r}")
    if expected_files is not None:
        expected_files = [p.strip() for p in expected_files]
    if lesson_ref is not None and not (isinstance(lesson_ref, str) and lesson_ref.strip()):
        raise ValueError(f"lesson_ref phải là chuỗi không rỗng, đang là {lesson_ref!r}")
    lesson_ref = lesson_ref.strip() if isinstance(lesson_ref, str) else None
    src = Path(src_dir)
    task_id = task_id or src.name
    warnings: list[str] = []
    decided_axis: str | None = None
    decided_source: str | None = None
    try:
        task_path = src / "task.yaml"
        if not task_path.is_file():
            raise _SkipImport(f"thiếu task.yaml trong {src} (không phải thư mục bài Terminal-Bench)")
        try:
            data = load_yaml_capped(task_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise _SkipImport(f"task.yaml lỗi cú pháp YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise _SkipImport("task.yaml của Terminal-Bench phải là một mapping YAML")
        instruction = data.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise _SkipImport("thiếu instruction (mô tả bài) trong task.yaml")
        parser = data.get("parser_name", "pytest")
        if parser not in TB_SUPPORTED_PARSERS:
            raise _SkipImport(
                f"parser_name {parser!r} không nhập được: Kite chỉ chạy test ẩn bằng pytest, "
                f"hỗ trợ {list(TB_SUPPORTED_PARSERS)}")
        tests_dir = src / "tests"
        if not tests_dir.is_dir() or not any(p.is_file() for p in tests_dir.rglob("*")):
            raise _SkipImport("thiếu tests/ (test ẩn) trong bài Terminal-Bench")
        if not (src / "Dockerfile").is_file():
            raise _SkipImport(
                "thiếu Dockerfile: trạng thái bắt đầu của bài Terminal-Bench nằm trong image, "
                "không có Dockerfile thì không tái tạo được điểm bắt đầu")
        difficulty = data.get("difficulty")
        if not isinstance(difficulty, str) or not difficulty.strip():
            difficulty = "unknown"
            warnings.append("TB thiếu difficulty, dùng 'unknown'")
        agent_timeout = _tb_positive_number(
            data.get("max_agent_timeout_sec"), TB_DEFAULT_AGENT_TIMEOUT_SEC,
            field_name="max_agent_timeout_sec", warnings=warnings)
        test_timeout = _tb_positive_number(
            data.get("max_test_timeout_sec"), TB_DEFAULT_TEST_TIMEOUT_SEC,
            field_name="max_test_timeout_sec", warnings=warnings)

        provenance: dict = {"task": src.name, "parser_name": parser}
        for key in ("category", "tags", "author_name", "author_email",
                    "run_tests_in_same_shell", "expert_time_estimate_min",
                    "junior_time_estimate_min"):
            value = data.get(key)
            if value is None:
                continue
            if isinstance(value, float) and not math.isfinite(value):
                # A non-finite provenance number (e.g. expert_time_estimate_min:
                # .inf) must not ride into task.yaml: drop it and say so.
                warnings.append(
                    f"bài {task_id}: trường TB {key} đang là {value!r} (không hữu hạn) "
                    "nên không ghi vào provenance của task.yaml")
                continue
            provenance[key] = value

        # Primary axis, declared now (before any run): override > tables
        # > default. The decision (and any downgrade) is recorded on the
        # result and in the task's provenance, so an import report can
        # list every task that used the default or was downgraded.
        raw_tags = data.get("tags")
        if raw_tags is not None and not isinstance(raw_tags, (list, str)):
            warnings.append(
                f"bài {task_id}: trường TB tags đang là {type(raw_tags).__name__} "
                "(không phải danh sách hay chuỗi) nên không dùng khi gán trục")
        decided_axis, decided_source, mapped_from = resolve_tb_axis(
            data.get("category"), raw_tags,
            axis=axis, axis_by_category=axis_by_category)
        par_value, par_source = _tb_par_seconds(data, par_seconds)
        budget_fields, budget_sources = _tb_cost_budgets(
            data, cost_budget_gpu_minutes, cost_budget_usd)
        axis_fields: dict = {}
        if decided_axis == "Tốc độ":
            if par_value is None:
                broken_par = _unusable_field_note(
                    data, ("par_seconds", "par_time_sec", "expert_time_estimate_min"))
                expert_raw = data.get("expert_time_estimate_min")
                if broken_par is None and _is_positive_finite(expert_raw) \
                        and not math.isfinite(float(expert_raw) * 60.0):
                    broken_par = (f"expert_time_estimate_min đang là {expert_raw!r} "
                                  "(× 60 vượt quá số hữu hạn)")
                par_problem = (f"par của bài TB hỏng ({broken_par})" if broken_par
                               else "bài TB không có expert_time_estimate_min (hay trường par)")
                if decided_source in ("override", "override_category"):
                    raise _SkipImport(
                        f"trục đè 'Tốc độ' cho bài {task_id!r} cần par_seconds nhưng "
                        f"{par_problem} và khi nhập cũng không cấp par_seconds; "
                        "cấp par khi nhập (--par-seconds) hoặc chọn trục khác")
                decided_axis, decided_source = TB_DEFAULT_AXIS, "downgraded_no_par"
                warnings.append(
                    f"bài {task_id}: {mapped_from!r} map sang trục Tốc độ nhưng {par_problem} "
                    "nên hạ về Coding; cấp par khi nhập để giữ Tốc độ")
            else:
                axis_fields["par_seconds"] = par_value
        elif decided_axis == "Chi phí":
            if not budget_fields:
                broken_budget = _unusable_field_note(
                    data, ("cost_budget_gpu_minutes", "gpu_budget_minutes",
                           "cost_budget_usd", "usd_budget"))
                budget_problem = (f"ngân sách của bài TB hỏng ({broken_budget})"
                                  if broken_budget else "TB không có ngân sách")
                raise _SkipImport(
                    f"trục 'Chi phí' cho bài {task_id!r} cần ngân sách (cost_budget_gpu_minutes "
                    f"phút GPU hoặc cost_budget_usd USD) nhưng {budget_problem} và khi nhập "
                    "cũng không cấp; cấp ngân sách khi nhập (--cost-budget-gpu-minutes / "
                    "--cost-budget-usd) hoặc chọn trục khác")
            axis_fields.update(budget_fields)
        elif decided_axis in ("Phân tích", "Đúng việc"):
            # The import parameter wins; a same-named field in the TB
            # task data is the fallback (TB itself has no such field,
            # and expected files are never inferred from tests/solution).
            expected = expected_files if expected_files else data.get("expected_files")
            expected_source = ("tham số expected_files khi nhập" if expected_files
                               else "trường expected_files của bài TB")
            if not (isinstance(expected, list) and expected
                    and all(isinstance(p, str) and p.strip() for p in expected)):
                raise _SkipImport(
                    f"trục {decided_axis!r} cho bài {task_id!r} cần expected_files nhưng "
                    "Terminal-Bench không có trường này (không suy từ tests/solution) và khi "
                    "nhập cũng không cấp expected_files; cấp khi nhập (--expected-files / "
                    "expected_files), hoặc nhập với trục mặc định rồi tự thêm axis + "
                    "expected_files vào task.yaml, hoặc chọn trục khác")
            axis_fields["expected_files"] = [p.strip() for p in expected]
        elif decided_axis == "Trí nhớ":
            lesson = lesson_ref if lesson_ref else data.get("lesson_ref")
            lesson_source = ("tham số lesson_ref khi nhập" if lesson_ref
                             else "trường lesson_ref của bài TB")
            if not (isinstance(lesson, str) and lesson.strip()):
                raise _SkipImport(
                    f"trục 'Trí nhớ' cho bài {task_id!r} cần lesson_ref nhưng bài TB không có "
                    "bài học nào để tham chiếu và khi nhập cũng không cấp lesson_ref; cấp khi "
                    "nhập (--lesson-ref / lesson_ref), hoặc nhập với trục mặc định rồi tự thêm "
                    "axis + lesson_ref vào task.yaml, hoặc chọn trục khác")
            axis_fields["lesson_ref"] = lesson.strip()
        # An explicitly supplied par/budget/expected_files/lesson_ref is
        # a declaration at import: keep it on the task even when the axis
        # is another one, so the author can flip the axis later without
        # losing the declaration.
        if par_seconds is not None and "par_seconds" not in axis_fields:
            axis_fields["par_seconds"] = float(par_seconds)
        if cost_budget_gpu_minutes is not None and "cost_budget_gpu_minutes" not in axis_fields:
            axis_fields["cost_budget_gpu_minutes"] = float(cost_budget_gpu_minutes)
        if cost_budget_usd is not None and "cost_budget_usd" not in axis_fields:
            axis_fields["cost_budget_usd"] = float(cost_budget_usd)
        if expected_files and "expected_files" not in axis_fields:
            axis_fields["expected_files"] = list(expected_files)
        if lesson_ref and "lesson_ref" not in axis_fields:
            axis_fields["lesson_ref"] = lesson_ref
        if decided_source == "default":
            warnings.append(
                f"bài {task_id}: category {data.get('category')!r} không có trong bảng map "
                "TB→trục nên dùng trục mặc định Coding (khai trục đè khi nhập nếu muốn khác)")
        decision: dict = {"axis": decided_axis, "source": decided_source}
        if mapped_from:
            decision["mapped_from"] = mapped_from
        if decided_axis == "Tốc độ" and par_source:
            decision["par_source"] = par_source
        if decided_axis == "Chi phí" and budget_sources:
            decision["budget_sources"] = budget_sources
        if decided_axis in ("Phân tích", "Đúng việc"):
            decision["expected_files_source"] = expected_source
        if decided_axis == "Trí nhớ":
            decision["lesson_source"] = lesson_source
        provenance["axis_decision"] = decision

        kite_data: dict = {
            "id": task_id,
            "goal": instruction.strip(),
            "kind": "terminal",
            "language": "en",
            "axis": decided_axis,
            **axis_fields,
            "difficulty": difficulty,
            "timeouts": {"agent": agent_timeout, "test": test_timeout},
            "environment": {"dockerfile": "Dockerfile"},
            "terminal_bench": provenance,
        }
        _validate_or_skip(kite_data, task_id=task_id)
        dest = _check_dest(Path(dest_root), task_id)
        created = False
        try:
            try:
                dest.mkdir(parents=True)
            except FileExistsError:
                # Thư mục xuất hiện giữa _check_dest và mkdir (hai lần
                # nhập cùng id chạy đua): bài của lần nhập thắng — skip
                # như _check_dest, tuyệt đối không xóa thư mục của nó.
                raise _SkipImport(
                    f"bài {task_id!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)")
            created = True
            _write_task_yaml(dest, kite_data)
            (dest / "files").mkdir()  # empty: the TB starting state is the Docker image
            for name in ("Dockerfile", "run-tests.sh", "docker-compose.yaml"):
                if (src / name).is_file():
                    _copy_file(src / name, dest / name)
            for path in sorted(p for p in tests_dir.rglob("*") if p.is_file()):
                _copy_file(path, dest / "tests" / path.relative_to(tests_dir))
            for name in ("solution.sh", "solution.yaml"):
                if (src / name).is_file():
                    _copy_file(src / name, dest / "tb-solution" / name)
            task, errors = load_task_file(dest / "task.yaml")
            if task is None:
                raise _SkipImport(
                    "thư mục bài sau khi nhập không nạp được: "
                    + "; ".join(f"{e.field}: {e.message}" for e in errors))
        except _SkipImport:
            # Never leave a half-written task behind: it would block a
            # retry ("đã tồn tại") and could even load as runnable with
            # truncated tests (V5-10). Only a folder this import created
            # is removed — a race winner's folder is never ours to delete.
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        except Exception as exc:
            # Mọi lỗi ghi bất ngờ (kể cả phi-OSError như lỗi mã hóa hay
            # RuntimeError giữa chừng) đều dọn thư mục vừa tạo và skip
            # có lý do — không để bài mồ côi ngoài sổ.
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            reason = (exc.strerror or str(exc) or type(exc).__name__) \
                if isinstance(exc, OSError) else (str(exc) or type(exc).__name__)
            raise _SkipImport(f"không ghi được bài {task_id!r}: {reason}") from exc
        return ImportResult(task_id=task_id, dest=dest, source=TB_SOURCE,
                            warnings=tuple(warnings),
                            axis=decided_axis, axis_source=decided_source)
    except _SkipImport as exc:
        return ImportResult(task_id=task_id, dest=None, source=TB_SOURCE,
                            skipped=True, reason=str(exc), warnings=tuple(warnings),
                            axis=decided_axis, axis_source=decided_source)


# --- SWE-bench ---------------------------------------------------------------


def _materialize_test_patch(*, repo_checkout: Path, base_commit: str,
                            test_patch: str, dest_tests_dir: Path) -> list[str]:
    """Apply ``test_patch`` in a throwaway worktree of ``repo_checkout`` at
    ``base_commit`` and copy the touched files into ``dest_tests_dir``.

    A worktree (not a copy) is used so a big repository costs no extra
    disk beyond the patch itself; the worktree is removed afterwards.
    Returns the touched file paths (relative). Raises ``_SkipImport``
    when the checkout is not a usable git repo or the patch does not apply.
    """
    files = _diff_files(test_patch)
    if not files:
        raise _SkipImport("test_patch không chạm file nào (không có test ẩn để nhập)")
    for rel in files:
        # A diff path becomes a write path under dest_tests_dir (and a
        # read path under the worktree): it must stay relative and
        # inside both trees. ``git apply`` already refuses escaping
        # paths, and this repeats the check at the copy point so the
        # importer never writes outside the bench root (V5-10).
        parts = rel.replace("\\", "/").split("/")
        if rel.startswith(("/", "\\")) or ".." in parts or not any(parts):
            raise _SkipImport(
                f"test_patch chạm đường dẫn không an toàn {rel!r} "
                "(đường dẫn phải tương đối và nằm trong repo)")
    tmp = Path(tempfile.mkdtemp(prefix="kite-swe-"))
    worktree = tmp / "wt"
    patch_file = tmp / "test_patch.diff"
    patch_file.write_text(test_patch, encoding="utf-8")
    try:
        add = subprocess.run(["git", "-C", str(repo_checkout), "worktree", "add", "--detach",
                              str(worktree), base_commit],
                             capture_output=True, text=True)
        if add.returncode != 0:
            raise _SkipImport(
                f"không tạo được worktree của {repo_checkout} ở {base_commit}: "
                f"{(add.stderr or add.stdout).strip()[-500:]}")
        applied = subprocess.run(["git", "-C", str(worktree), "apply", str(patch_file)],
                                 capture_output=True, text=True)
        if applied.returncode != 0:
            raise _SkipImport(
                "không áp được test_patch lên checkout ở base_commit: "
                f"{(applied.stderr or applied.stdout).strip()[-500:]}")
        for rel in files:
            source = worktree / rel
            if source.is_file():
                _copy_file(source, dest_tests_dir / rel)
        return files
    finally:
        subprocess.run(["git", "-C", str(repo_checkout), "worktree", "remove", "--force",
                        str(worktree)], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


def _normalize_swe_repo(value: object) -> str:
    """A SWE-bench ``repo`` as an override lookup key: stripped and
    lower-cased (``owner/name``; ``_`` and ``-`` are kept, unlike TB
    category keys, because they are part of real repo names)."""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def resolve_swe_axis(repo: object, instance_id: object = None, *,
                     axis: str | None = None,
                     axis_by_repo: dict[str, str] | None = None,
                     axis_by_instance: dict[str, str] | None = None) -> tuple[str, str, str | None]:
    """Decide one SWE-bench instance's primary axis:
    ``(axis, axis_source, mapped_from)``.

    Precedence: per-instance override (most specific) > per-repo
    override > global ``axis`` override > ``SWE_DEFAULT_AXIS``
    (Coding — the checker is the FAIL_TO_PASS / PASS_TO_PASS tests of
    a code fix). ``mapped_from`` is the instance_id / normalized repo
    that produced an override decision (``None`` otherwise). Nothing
    is inferred from FAIL_TO_PASS or the patch: SWE-bench carries no
    axis classification. Raises ``ValueError`` for an override naming
    a non-axis — a bad declaration is a caller error, not a skip.
    """
    if axis_by_instance:
        by_instance = {str(k).strip(): _check_axis_name(v, where=f"axis_by_instance[{k!r}]")
                       for k, v in axis_by_instance.items()}
        key = str(instance_id).strip() if isinstance(instance_id, str) else ""
        if key and key in by_instance:
            return by_instance[key], "override_instance", key
    if axis_by_repo:
        by_repo = {_normalize_swe_repo(k): _check_axis_name(v, where=f"axis_by_repo[{k!r}]")
                   for k, v in axis_by_repo.items()}
        repo_key = _normalize_swe_repo(repo)
        if repo_key and repo_key in by_repo:
            return by_repo[repo_key], "override_repo", repo_key
    if axis is not None:
        return _check_axis_name(axis, where="axis"), "override", None
    return SWE_DEFAULT_AXIS, "default", None


def parse_swe_axis_override(text: str | None) -> tuple[str | None, dict[str, str], dict[str, str]]:
    """Parse the CLI/API SWE axis-override text into
    ``(axis, axis_by_repo, axis_by_instance)``.

    Forms: ``"Suy luận"`` (global), ``"django/django=Suy luận"`` (one
    repo — a key with ``/`` is a repo), ``"django__django-12345=Coding"``
    (one instance_id), or a mix (per-instance beats per-repo beats
    global). Empty/``None`` means no override. Raises ``ValueError``
    with a plain message on a bad axis or malformed pair.
    """
    if text is None or not str(text).strip():
        return None, {}, {}
    global_axis: str | None = None
    by_repo: dict[str, str] = {}
    by_instance: dict[str, str] = {}
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"axis override {text!r} có mục rỗng (dạng đúng: 'Suy luận', "
                             "'django/django=Suy luận' theo repo, hoặc "
                             "'django__django-12345=Coding' theo instance)")
        if "=" in part:
            raw_key, _, raw_axis = part.partition("=")
            key = raw_key.strip()
            if not key:
                raise ValueError(f"axis override {part!r} thiếu repo/instance trước dấu '='")
            name = _check_axis_name(raw_axis.strip(), where=f"axis override {part!r}")
            if "/" in key:
                repo_key = _normalize_swe_repo(key)
                if repo_key in by_repo:
                    raise ValueError(f"axis override khai repo {repo_key!r} hai lần")
                by_repo[repo_key] = name
            else:
                if key in by_instance:
                    raise ValueError(f"axis override khai instance {key!r} hai lần")
                by_instance[key] = name
        else:
            if global_axis is not None:
                raise ValueError(f"axis override {text!r} khai hai trục toàn cục "
                                 f"({global_axis!r} và {part!r}); chỉ một trục toàn cục")
            global_axis = _check_axis_name(part, where="axis override")
    return global_axis, by_repo, by_instance


def _swe_positive_field(data: dict, names: tuple[str, ...]) -> tuple[float | None, str | None]:
    """First usable positive-finite field among ``names`` in the SWE
    instance: ``(value, field_name)``; ``(None, None)`` when none is
    usable. SWE-bench instances carry no standard par/budget field, so
    this only picks up an explicit non-standard field."""
    for name in names:
        value = data.get(name)
        if _is_positive_finite(value):
            return float(value), name
    return None, None


def _swe_axis_fields(instance: dict, task_id: str, decided_axis: str, *,
                     gold_expected_files: list[str],
                     par_seconds: float | None,
                     cost_budget_gpu_minutes: float | None,
                     cost_budget_usd: float | None,
                     expected_files: list[str] | None,
                     lesson_ref: str | None) -> tuple[dict, dict]:
    """The required-field values for the decided axis:
    ``(axis_fields, decision_extra)``.

    The SWE default (Coding) needs no field, so this only refuses an
    *overridden* axis whose field cannot be supplied — the import is
    skipped with a reason naming the field and how to supply it,
    instead of inventing a number. Sources, in order: the import
    parameter, then an explicit instance field; ``expected_files``
    additionally falls back to the gold patch's non-test files (real
    metadata, not a heuristic). An explicitly supplied par / budget /
    lesson / expected_files is kept on the task even when the axis is
    another one (a declaration at import, like the TB importer), and
    ``expected_files`` from the gold patch is kept as metadata.
    """
    axis_fields: dict = {}
    extra: dict = {}
    # par: import parameter, then an explicit instance par field. The
    # caller-supplied timeouts are hard caps, never a par.
    if par_seconds is not None:
        par_value, par_source = float(par_seconds), "tham số par_seconds khi nhập"
    else:
        par_value, par_name = _swe_positive_field(instance, ("par_seconds", "par_time_sec"))
        par_source = f"trường {par_name} của instance" if par_value is not None else None
    # budgets: either basis satisfies Chi phí (GPU minutes / USD).
    budget_fields: dict = {}
    budget_sources: dict = {}
    if cost_budget_gpu_minutes is not None:
        budget_fields["cost_budget_gpu_minutes"] = float(cost_budget_gpu_minutes)
        budget_sources["cost_budget_gpu_minutes"] = "tham số cost_budget_gpu_minutes khi nhập"
    else:
        value, name = _swe_positive_field(instance, ("cost_budget_gpu_minutes", "gpu_budget_minutes"))
        if value is not None:
            budget_fields["cost_budget_gpu_minutes"] = value
            budget_sources["cost_budget_gpu_minutes"] = f"trường {name} của instance"
    if cost_budget_usd is not None:
        budget_fields["cost_budget_usd"] = float(cost_budget_usd)
        budget_sources["cost_budget_usd"] = "tham số cost_budget_usd khi nhập"
    else:
        value, name = _swe_positive_field(instance, ("cost_budget_usd", "usd_budget"))
        if value is not None:
            budget_fields["cost_budget_usd"] = value
            budget_sources["cost_budget_usd"] = f"trường {name} của instance"
    # expected_files: the import parameter wins; else the gold patch's
    # non-test files. lesson_ref: parameter, then an instance field.
    if expected_files:
        expected_value: list[str] | None = list(expected_files)
        expected_source = "tham số expected_files khi nhập"
    elif gold_expected_files:
        expected_value = list(gold_expected_files)
        expected_source = "gold patch (file không phải test)"
    else:
        expected_value, expected_source = None, None
    if lesson_ref:
        lesson_value, lesson_source = lesson_ref, "tham số lesson_ref khi nhập"
    elif isinstance(instance.get("lesson_ref"), str) and instance["lesson_ref"].strip():
        lesson_value, lesson_source = instance["lesson_ref"].strip(), "trường lesson_ref của instance"
    else:
        lesson_value, lesson_source = None, None

    if decided_axis == "Tốc độ":
        if par_value is None:
            broken_par = _unusable_field_note(instance, ("par_seconds", "par_time_sec"))
            par_problem = (f"par của instance hỏng ({broken_par})" if broken_par
                           else "instance SWE-bench không có par")
            raise _SkipImport(
                f"trục đè 'Tốc độ' cho bài {task_id!r} cần par_seconds nhưng "
                f"{par_problem} và khi nhập cũng không cấp par_seconds (timeout "
                "là trần cứng, không dùng làm par); cấp par khi nhập (--par-seconds / "
                "par_seconds) hoặc chọn trục khác")
        axis_fields["par_seconds"] = par_value
        extra["par_source"] = par_source
    elif decided_axis == "Chi phí":
        if not budget_fields:
            broken_budget = _unusable_field_note(
                instance, ("cost_budget_gpu_minutes", "gpu_budget_minutes",
                           "cost_budget_usd", "usd_budget"))
            budget_problem = (f"ngân sách của instance hỏng ({broken_budget})"
                              if broken_budget else "instance SWE-bench không có ngân sách")
            raise _SkipImport(
                f"trục 'Chi phí' cho bài {task_id!r} cần ngân sách (cost_budget_gpu_minutes "
                f"phút GPU hoặc cost_budget_usd USD) nhưng {budget_problem} và khi nhập "
                "cũng không cấp; cấp ngân sách khi nhập "
                "(--cost-budget-gpu-minutes / --cost-budget-usd) hoặc chọn trục khác")
        axis_fields.update(budget_fields)
        extra["budget_sources"] = budget_sources
    elif decided_axis in ("Phân tích", "Đúng việc"):
        if not expected_value:
            raise _SkipImport(
                f"trục {decided_axis!r} cho bài {task_id!r} cần expected_files nhưng gold "
                "patch chỉ chạm file test nên không suy được file kỳ vọng, và khi nhập cũng "
                "không cấp expected_files; cấp khi nhập (--expected-files / expected_files), "
                "hoặc nhập với trục mặc định rồi tự thêm axis + expected_files vào task.yaml, "
                "hoặc chọn trục khác")
        axis_fields["expected_files"] = expected_value
        extra["expected_files_source"] = expected_source
    elif decided_axis == "Trí nhớ":
        if not lesson_value:
            raise _SkipImport(
                f"trục 'Trí nhớ' cho bài {task_id!r} cần lesson_ref nhưng instance SWE-bench "
                "không có bài học nào để tham chiếu và khi nhập cũng không cấp lesson_ref; "
                "cấp khi nhập (--lesson-ref / lesson_ref), hoặc nhập với trục mặc định rồi tự "
                "thêm axis + lesson_ref vào task.yaml, hoặc chọn trục khác")
        axis_fields["lesson_ref"] = lesson_value
        extra["lesson_source"] = lesson_source
    # Explicit declarations at import stay on the task even under
    # another axis, so the author can flip the axis later without
    # losing the number; gold-patch expected_files stays as metadata.
    if par_seconds is not None and "par_seconds" not in axis_fields:
        axis_fields["par_seconds"] = float(par_seconds)
    if cost_budget_gpu_minutes is not None and "cost_budget_gpu_minutes" not in axis_fields:
        axis_fields["cost_budget_gpu_minutes"] = float(cost_budget_gpu_minutes)
    if cost_budget_usd is not None and "cost_budget_usd" not in axis_fields:
        axis_fields["cost_budget_usd"] = float(cost_budget_usd)
    if lesson_ref and "lesson_ref" not in axis_fields:
        axis_fields["lesson_ref"] = lesson_ref
    if expected_value and "expected_files" not in axis_fields:
        axis_fields["expected_files"] = expected_value
    return axis_fields, extra


def swebench_to_task_data(instance: dict, *, timeouts: dict,
                          expected_files: list[str],
                          axis: str = SWE_DEFAULT_AXIS, axis_source: str = "default",
                          mapped_from: str | None = None,
                          axis_fields: dict | None = None,
                          decision: dict | None = None) -> dict:
    """The pure instance -> ``task.yaml`` mapping (no filesystem access).

    ``expected_files`` comes from the gold patch (non-test files it
    touches); the caller computes it with ``_diff_files`` + ``_is_test_path``.
    ``axis`` is the ONE primary axis declared at import (chuẩn v2;
    default ``Coding``, ``axis_source="default"``); ``axis_fields``
    carries the decided axis's required fields (par, budgets,
    ``expected_files``, ``lesson_ref``) and wins over the gold-derived
    ``expected_files``. The decision is recorded in
    ``swe_bench.axis_decision`` (``decision`` when the caller built
    one, else ``{axis, source[, mapped_from]}``). ``axes:`` is never
    written.
    """
    axis = _check_axis_name(axis, where="axis")
    fields = dict(axis_fields or {})
    effective_expected = fields.pop("expected_files", None) or list(expected_files)
    if effective_expected:
        fields["expected_files"] = list(effective_expected)
    provenance: dict = {"instance_id": instance["instance_id"], "repo": instance["repo"]}
    for key in ("version", "FAIL_TO_PASS", "PASS_TO_PASS"):
        if instance.get(key) is not None:
            provenance[key] = instance[key]
    if decision is None:
        decision = {"axis": axis, "source": axis_source}
        if mapped_from:
            decision["mapped_from"] = mapped_from
    provenance["axis_decision"] = decision
    data: dict = {
        "id": instance["instance_id"],
        "goal": instance["problem_statement"].strip(),
        "kind": "repo",
        "language": "en",
        "axis": axis,
        **fields,
        "difficulty": SWE_DIFFICULTY_UNRATED,
        "timeouts": dict(timeouts),
        "environment": {},
        "repo": instance["repo"],
        "base_commit": instance["base_commit"],
        "swe_bench": provenance,
    }
    return data


def import_swebench(instance: dict, dest_root: Path | str, *,
                    timeouts: dict, repo_checkout: Path | str | None = None,
                    axis: str | None = None,
                    axis_by_repo: dict[str, str] | None = None,
                    axis_by_instance: dict[str, str] | None = None,
                    par_seconds: float | None = None,
                    cost_budget_gpu_minutes: float | None = None,
                    cost_budget_usd: float | None = None,
                    expected_files: list[str] | None = None,
                    lesson_ref: str | None = None) -> ImportResult:
    """Import one SWE-bench instance dict into a Kite task folder.

    ``timeouts`` is required (SWE-bench carries no timeouts — the caller
    decides; there is no hidden default). ``repo_checkout`` is a local
    checkout of the instance's repo: without it the test patch cannot be
    materialised into ``tests/`` and the import is skipped with a reason.

    The task's ONE primary axis (chuẩn v2) is declared here, at import,
    before the task ever runs: ``Coding`` by default (the checker is
    the FAIL_TO_PASS / PASS_TO_PASS tests of a code fix), overridden by
    ``axis`` / ``axis_by_repo`` / ``axis_by_instance`` (see
    ``resolve_swe_axis``). ``par_seconds``, the cost budgets,
    ``expected_files`` and ``lesson_ref`` supply the required fields
    of the axes that need them. A bad override (non-axis, non-positive
    par/budget, malformed ``expected_files`` / ``lesson_ref``) raises
    ``ValueError``; an overridden axis whose required field cannot be
    supplied is skipped with a reason.
    """
    if not isinstance(instance, dict):
        raise ValueError(f"instance SWE-bench phải là mapping, đang là {type(instance).__name__}")
    if not isinstance(timeouts, dict) or not timeouts or any(
            not _is_positive_finite(v) for v in timeouts.values()):
        raise ValueError("timeouts phải là mapping không rỗng, mọi giá trị là số giây dương hữu hạn")
    if axis is not None:
        _check_axis_name(axis, where="axis")
    if axis_by_repo:
        for repo_key, name in axis_by_repo.items():
            _check_axis_name(name, where=f"axis_by_repo[{repo_key!r}]")
    if axis_by_instance:
        for inst_key, name in axis_by_instance.items():
            _check_axis_name(name, where=f"axis_by_instance[{inst_key!r}]")
    for name, value in (("par_seconds", par_seconds),
                        ("cost_budget_gpu_minutes", cost_budget_gpu_minutes),
                        ("cost_budget_usd", cost_budget_usd)):
        if value is not None and not _is_positive_finite(value):
            raise ValueError(f"{name} phải là số dương hữu hạn, đang là {value!r}")
    if expected_files is not None and not (
            isinstance(expected_files, list) and expected_files
            and all(isinstance(p, str) and p.strip() for p in expected_files)):
        raise ValueError("expected_files phải là danh sách không rỗng các đường dẫn chuỗi không rỗng, "
                         f"đang là {expected_files!r}")
    if lesson_ref is not None and not (isinstance(lesson_ref, str) and lesson_ref.strip()):
        raise ValueError(f"lesson_ref phải là chuỗi không rỗng, đang là {lesson_ref!r}")
    lesson_ref = lesson_ref.strip() if isinstance(lesson_ref, str) else None
    task_id = instance.get("instance_id") if isinstance(instance.get("instance_id"), str) else None
    warnings: list[str] = []
    decided_axis: str | None = None
    decided_source: str | None = None
    try:
        for name in ("repo", "instance_id", "base_commit", "problem_statement", "patch", "test_patch"):
            value = instance.get(name)
            if not isinstance(value, str) or not value.strip():
                raise _SkipImport(f"instance SWE-bench thiếu trường {name!r} (rỗng hoặc không phải chuỗi)")
        if repo_checkout is None:
            raise _SkipImport(
                "cần checkout của repo ở base_commit để giải test_patch thành file test "
                "(test_patch chỉ là diff, không chứa đủ nội dung file); chưa có checkout nên chưa nhập được")
        gold_files = _diff_files(instance["patch"])
        if not gold_files:
            raise _SkipImport("patch (gold) rỗng: không biết bản sửa chạm file nào")
        gold_expected_files = [p for p in gold_files if not _is_test_path(p)]
        if not gold_expected_files:
            warnings.append("patch chỉ chạm file test nên không có expected_files từ gold patch "
                            "(trục chính mặc định vẫn là Coding)")

        # Primary axis, declared now (before any run): per-instance >
        # per-repo > global override > Coding default. The decision is
        # recorded on the result and in ``swe_bench.axis_decision``,
        # mirroring the TB importer's ``terminal_bench.axis_decision``.
        decided_axis, decided_source, mapped_from = resolve_swe_axis(
            instance["repo"], instance["instance_id"],
            axis=axis, axis_by_repo=axis_by_repo, axis_by_instance=axis_by_instance)
        axis_fields, decision_extra = _swe_axis_fields(
            instance, task_id or "?", decided_axis,
            gold_expected_files=gold_expected_files,
            par_seconds=par_seconds,
            cost_budget_gpu_minutes=cost_budget_gpu_minutes,
            cost_budget_usd=cost_budget_usd,
            expected_files=expected_files, lesson_ref=lesson_ref)
        decision: dict = {"axis": decided_axis, "source": decided_source}
        if mapped_from:
            decision["mapped_from"] = mapped_from
        decision.update(decision_extra)

        warnings.append("environment trống: setup theo repo chưa tự động, tác giả bài phải thêm setup của repo")
        kite_data = swebench_to_task_data(instance, timeouts=timeouts,
                                          expected_files=gold_expected_files,
                                          axis=decided_axis, axis_source=decided_source,
                                          axis_fields=axis_fields, decision=decision)
        _validate_or_skip(kite_data, task_id=task_id or "?")
        dest = _check_dest(Path(dest_root), task_id)
        created = False
        try:
            try:
                dest.mkdir(parents=True)
            except FileExistsError:
                # Thư mục xuất hiện giữa _check_dest và mkdir (hai lần
                # nhập cùng id chạy đua): bài của lần nhập thắng — skip
                # như _check_dest, tuyệt đối không xóa thư mục của nó.
                raise _SkipImport(
                    f"bài {task_id!r} đã tồn tại (đã có thư mục trên đĩa, không ghi đè)")
            created = True
            (dest / "swe_bench_patch.diff").write_text(instance["patch"], encoding="utf-8")
            (dest / "swe_bench_test_patch.diff").write_text(instance["test_patch"], encoding="utf-8")
            hidden = _materialize_test_patch(repo_checkout=Path(repo_checkout),
                                             base_commit=instance["base_commit"],
                                             test_patch=instance["test_patch"],
                                             dest_tests_dir=dest / "tests")
            if not hidden:
                raise _SkipImport("test_patch không cho ra file test nào trong tests/")
            _write_task_yaml(dest, kite_data)
            task, errors = load_task_file(dest / "task.yaml")
            if task is None:
                raise _SkipImport(
                    "thư mục bài sau khi nhập không nạp được: "
                    + "; ".join(f"{e.field}: {e.message}" for e in errors))
        except _SkipImport:
            # An unappliable test_patch (or any later refusal) must not
            # leave the half-written folder behind: it blocks every
            # retry with "đã tồn tại" (V5-10). Only a folder this import
            # created is removed — a race winner's folder is never ours.
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            raise
        except Exception as exc:
            # Mọi lỗi ghi bất ngờ (kể cả phi-OSError như lỗi mã hóa hay
            # RuntimeError giữa chừng) đều dọn thư mục vừa tạo và skip
            # có lý do — không để bài mồ côi ngoài sổ.
            if created:
                shutil.rmtree(dest, ignore_errors=True)
            reason = (exc.strerror or str(exc) or type(exc).__name__) \
                if isinstance(exc, OSError) else (str(exc) or type(exc).__name__)
            raise _SkipImport(f"không ghi được bài {task_id!r}: {reason}") from exc
        return ImportResult(task_id=task_id, dest=dest, source=SWE_SOURCE,
                            warnings=tuple(warnings),
                            axis=decided_axis, axis_source=decided_source)
    except _SkipImport as exc:
        return ImportResult(task_id=task_id, dest=None, source=SWE_SOURCE,
                            skipped=True, reason=str(exc), warnings=tuple(warnings),
                            axis=decided_axis, axis_source=decided_source)


# --- instance input (CLI + web share this) -----------------------------------

def parse_swebench_instances(text: str) -> list[dict]:
    """Parse SWE-bench instance input: one JSON object, a JSON array, or
    JSONL (one object per line). Returns the instance dicts in order.
    Raises ValueError with a plain message when the text is not usable."""
    stripped = text.strip()
    if not stripped:
        raise ValueError("chưa có dữ liệu instance SWE-bench (JSON trống)")
    try:
        data = json.loads(stripped)
    except RecursionError as exc:
        # JSON lồng sâu vượt giới hạn đệ quy của bộ đọc: lỗi dữ liệu vào
        # (400), không phải lỗi máy chủ (500).
        raise ValueError("JSON lồng nhau quá sâu (vượt giới hạn đọc); "
                         "instance SWE-bench/bài v1 là object phẳng, không lồng sâu") from exc
    except json.JSONDecodeError:
        instances: list[dict] = []
        for line in stripped.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                instances.append(json.loads(line))
            except RecursionError as exc:
                raise ValueError("dòng JSON lồng nhau quá sâu (vượt giới hạn đọc)") from exc
            except json.JSONDecodeError as exc:
                raise ValueError(f"dòng JSON lỗi cú pháp: {exc}") from exc
        data = instances
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError("dữ liệu SWE-bench phải là một instance JSON, một mảng JSON, hoặc JSONL")
    if not all(isinstance(item, dict) for item in data):
        raise ValueError("mỗi instance SWE-bench phải là một JSON object")
    return data


def pick_swebench_instance(instances: list[dict], instance_id: str | None = None) -> dict:
    """Pick one instance: by id when given, the only one when there is
    exactly one. Raises ValueError when the choice is ambiguous or missing."""
    if not instances:
        raise ValueError("không có instance SWE-bench nào để nhập")
    if instance_id:
        for item in instances:
            if item.get("instance_id") == instance_id:
                return item
        raise ValueError(f"không có instance {instance_id!r} trong dữ liệu đã nhập")
    if len(instances) > 1:
        ids = ", ".join(str(item.get("instance_id") or "?") for item in instances[:10])
        raise ValueError(
            f"dữ liệu có {len(instances)} instance ({ids}); chỉ rõ một instance bằng --instance-id")
    return instances[0]


def load_swebench_instance_file(path: Path | str, instance_id: str | None = None) -> dict:
    """Read a SWE-bench instance file (JSON object / JSON array / JSONL)
    and pick one instance out of it."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"không đọc được file instance {path}: {exc}") from exc
    return pick_swebench_instance(parse_swebench_instances(text), instance_id)
