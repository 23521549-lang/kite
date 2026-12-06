"""Tests for the Bench page (trang Bench) — the rebuilt page in
``web/src/pages/Bench.tsx`` + ``web/src/pages/Bench.api.ts``.

What this file pins (each test names the contract it checks):

* Adding a bench: a file upload lets the back end infer the suite kind and
  count the tasks; a pasted link is downloaded by the back end; the add
  form has NO manual kind / task-count input (the kind and the count come
  from the file/link, never typed by hand).
* Running a bench: a Kite run scores the eight axes, the overall is their
  unweighted mean (rounded half-up BEFORE the Dreyfus lookup); an
  external-suite run reports only its pass rate — no axes, no overall,
  no Dreyfus level; and there is NO function anywhere that converts an
  external pass rate into eight axes.
* History: an external run's history row carries no eight-axis fields.

Mount status (wave 3 review, 2026-11-30): the router IS mounted now —
``create_app`` includes it (``app.py``: ``create_bench_router``), so the
three contract tests below assert the mounted behaviour on the real app:
``test_create_bench_set_upload_contract``,
``test_create_bench_set_link_contract`` and
``test_run_bench_set_contract`` call the endpoints the page calls
(``POST /api/bench/sets``, ``POST /api/bench/sets/{id}/run``) and pass.
The page's ``isEndpointMissing`` fallback to the legacy endpoints
(404/405) is still kept for a server without the router.
``test_bench_api_upload_exists_at_sets_path`` keeps proving the upload on
the standalone router as well.
``test_history_rows_do_not_yet_carry_suite_worker_external`` pins only
the OLD endpoint ``GET /api/bench/history`` (its rows still carry no
``suite`` / ``worker`` / ``external`` fields); the NEW endpoint
``GET /api/bench/runs`` does carry ``set_id`` / ``set_name`` / ``worker`` /
``kind`` — the page reads that one, so it can tell an external row from
a legacy row there (see ``test_history_external_row_is_percent_only``
in ``test_bench_api.py``).

The end-to-end test uses the FastAPI TestClient: this repo has no
Playwright setup (no ``playwright.config.*``, no ``@playwright/test`` in
``web/package.json``, no e2e directory), so the browser flow (open the
Bench page, see the bench list on the left and the history on the right,
press one bench's "Chạy bench" button) is covered at the HTTP level
instead: import -> list -> run -> history, plus serving the built page
and its bundle.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import re
import threading
import zipfile

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from poc.kaggle_worker import bench_criteria as bc  # noqa: E402
from poc.kaggle_worker import bench_loader as bl  # noqa: E402
from poc.kaggle_worker.web import bench_store as bs  # noqa: E402
from poc.kaggle_worker.web.bench_api import create_router as create_bench_router  # noqa: E402

from tests.poc.kaggle_worker.test_bench_importers import (
    load_swe_instance,
    make_sample_checkout,
)
from tests.poc.kaggle_worker.test_web import signed_in, site  # noqa: F401, F811  (fixture reuse)

ROOT = Path(__file__).parents[3]
FIXTURES = Path(__file__).parent / "fixtures" / "bench"

AXES_80 = {axis: 80.0 for axis in bc.AXES}


# ------------------------------------------------------------------ helpers
def _v1_task(tmp_path: Path, task_id: str, kind: str, axes: list[str], **extra: str):
    """A validated v1 task folder (same shape as the network tests use)."""
    task_dir = tmp_path / "bench-tasks" / task_id
    (task_dir / "files").mkdir(parents=True)
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "files" / "app.py").write_text("x = 1\n")
    (task_dir / "tests" / "test_app.py").write_text("def test_x():\n    assert True\n")
    axis_line = (f"axis: {axes[0]}" if len(axes) == 1
                 else f"axes: [{', '.join(axes)}]")
    lines = [f"id: {task_id}", "goal: Bài kiểm tra", f"kind: {kind}", "language: vi",
             axis_line, "difficulty: dễ",
             "timeouts: {setup: 60, test: 60}", "environment: {}"]
    for key, value in extra.items():
        lines.append(f"{key}: {value}")
    (task_dir / "task.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bl.load_task_or_raise(task_dir)


def _kite_results() -> dict:
    """One model entry of v2 outcomes: >=3 primary-axis tasks per axis.

    Expected axis pass rates: Coding 3/3=100, Phân tích 0/3=0,
    Suy luận 4/5=80, Tốc độ 3/3 within par=100, Đúng việc 1/3=33.3,
    Chi phí 1/3 within budget=33.3, Ổn định 3/3 clean=100,
    Trí nhớ 2/4=50. Overall = 496.6/8 = 62.1 -> level 4.
    """
    def code(task_id, axis, passed=True, wall=10.0, gpu=60.0):
        return {"id": task_id, "kind": "code", "axis": axis, "axes": [axis],
                "passed": passed, "wall_seconds": wall, "gpu_seconds": gpu,
                "task_id": f"bench-{task_id}"}
    outcomes = [
        code("c-coding-1", "Coding"), code("c-coding-2", "Coding"),
        code("c-coding-3", "Coding"),
        code("c-phantich-1", "Phân tích", passed=False),
        code("c-phantich-2", "Phân tích", passed=False),
        code("c-phantich-3", "Phân tích", passed=False),
        code("c-tocdo-1", "Tốc độ", wall=100.0), code("c-tocdo-2", "Tốc độ", wall=90.0),
        code("c-tocdo-3", "Tốc độ", wall=80.0),
        code("c-dungviec-1", "Đúng việc"), code("c-dungviec-2", "Đúng việc", passed=False),
        code("c-dungviec-3", "Đúng việc", passed=False),
        # Chi phí budget is 2 GPU-minutes: 1 min passes, 3 min fails.
        code("c-chiphi-1", "Chi phí", gpu=60.0), code("c-chiphi-2", "Chi phí", gpu=180.0),
        code("c-chiphi-3", "Chi phí", gpu=240.0),
        code("c-ondinh-1", "Ổn định"), code("c-ondinh-2", "Ổn định"),
        code("c-ondinh-3", "Ổn định"),
        code("c-trinho-1", "Trí nhớ"), code("c-trinho-2", "Trí nhớ", passed=False),
        code("c-trinho-3", "Trí nhớ"), code("c-trinho-4", "Trí nhớ", passed=False),
    ]
    outcomes += [
        {"id": f"s-suyluan-{i}", "kind": "scenario", "axis": "Suy luận",
         "axes": ["Suy luận"], "passed": i < 5, "score": 1.0 if i < 5 else 0.8,
         "score_100": 100.0 if i < 5 else 80.0}
        for i in range(1, 6)]
    return {"started": "2026-11-29 10:00",
            "models": {"qwen3.6": {"code": [], "v1": outcomes}}}


def _kite_v1_tasks(tmp_path: Path) -> dict:
    # Required per-primary-axis fields (bench_standard.REQUIRED_FIELDS_PER_AXIS):
    # Phân tích / Đúng việc need expected_files, Tốc độ par_seconds,
    # Chi phí cost_budget_gpu_minutes, Trí nhớ lesson_ref.
    tasks = {}
    for i in (1, 2, 3):
        tasks[f"c-coding-{i}"] = _v1_task(tmp_path, f"c-coding-{i}", "code", ["Coding"])
        tasks[f"c-phantich-{i}"] = _v1_task(tmp_path, f"c-phantich-{i}", "code",
                                            ["Phân tích"], expected_files="[app.py]")
        tasks[f"c-tocdo-{i}"] = _v1_task(tmp_path, f"c-tocdo-{i}", "code",
                                         ["Tốc độ"], par_seconds="100")
        tasks[f"c-dungviec-{i}"] = _v1_task(tmp_path, f"c-dungviec-{i}", "code",
                                            ["Đúng việc"], expected_files="[app.py]")
        tasks[f"c-chiphi-{i}"] = _v1_task(tmp_path, f"c-chiphi-{i}", "code",
                                          ["Chi phí"], cost_budget_gpu_minutes="2")
        tasks[f"c-ondinh-{i}"] = _v1_task(tmp_path, f"c-ondinh-{i}", "code", ["Ổn định"])
    for i in (1, 2, 3, 4):
        tasks[f"c-trinho-{i}"] = _v1_task(tmp_path, f"c-trinho-{i}", "code",
                                          ["Trí nhớ"], lesson_ref="lessons/x.md#y")
    for i in range(1, 6):
        tasks[f"s-suyluan-{i}"] = _v1_task(tmp_path, f"s-suyluan-{i}", "scenario",
                                           ["Suy luận"],
                                           scenario='{prompt: "Trả lời.", expect: []}')
    return tasks


def _tb_hello_zip() -> bytes:
    """One Terminal-Bench task folder (``tb-hello``) as a .zip upload."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted((FIXTURES / "tb-hello").rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(FIXTURES))
    return buf.getvalue()


def _serve_bytes(payload: bytes) -> ThreadingHTTPServer:
    """A throwaway local server for one payload (the fetch-url test double)."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server naming
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):  # noqa: D102 - keep test output quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _seed_run(state: Path, folder: str, *, criteria: dict | None, code: list[dict]) -> None:
    """One ``<state>/bench/<folder>/results.json`` for the history API."""
    run_dir = state / "bench" / folder
    run_dir.mkdir(parents=True)
    data: dict = {"started": "2026-11-29 10:00", "label": folder,
                  "models": {"qwen3.6": {"code": code}}}
    if criteria is not None:
        data["criteria"] = criteria
    (run_dir / "results.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _kite_criteria_record() -> dict:
    counts = {axis: {"passed": 8, "total": 10} for axis in AXES_80}
    return {"criteria_version": "v2", "gate_set": "gate-v1",
            "runs": [{"criteria_version": "v2", "gate_set": "gate-v1",
                      "axes": dict(AXES_80), "axes_counts": counts,
                      "axes_status": {axis: "ok" for axis in AXES_80},
                      "overall": 80.0, "overall_axes": 8,
                      "level": {"level": 5, "name_en": "Expert", "name_vi": "Chuyên gia"},
                      "level_unstable": False,
                      "network": {"mode": "offline", "hosts": []},
                      "system_config": {"model": "qwen3.6", "worker": "kaggle-han"}}]}


# ------------------------------------------------------------------ adding a bench
def test_bench_add_form_has_no_manual_kind_or_count_inputs():
    """The add form never asks for kind / task count by hand.

    The only kind/count the page shows comes from ``inferSuiteFromFile``
    (client-side guess) and from the back end's answer after upload; the
    upload sends only the file and the fetch sends only the URL. The one
    declaration the form does ask for is the primary axis (chuẩn v2,
    declared at import before the task runs) plus that axis's required
    field — the numeric inputs are the Tốc độ par and the Chi phí
    budgets, never a task count.
    """
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "setKind" not in bench_tsx and "setTaskCount" not in bench_tsx
    assert "inferSuiteFromFile" in bench_tsx and "inferred.taskCount" in bench_tsx
    # Exactly the three axis-field numeric inputs (par, GPU budget, USD
    # budget) — no numeric task-count input anywhere.
    assert bench_tsx.count("<NumberInput") == 3
    assert "label={s.parLabel}" in bench_tsx
    assert "label={s.budgetGpu}" in bench_tsx and "label={s.budgetUsd}" in bench_tsx
    # The add call sends file XOR link, the name, and the axis
    # declaration — never a kind or a task count.
    assert "form.append('file', input.file)" in bench_api
    assert "form.append('link', input.link)" in bench_api
    assert "form.append('name', input.name)" in bench_api
    assert "form.append('axis', input.axis)" in bench_api
    assert "form.append('kind'" not in bench_api and "form.append('task_count'" not in bench_api
    assert bench_api.count("form.append(") == 9


def test_legacy_fallback_never_recomputes_a_v1_overall():
    """R5: a v1 stamp keeps its overall verbatim on the legacy path.

    A first v1 run stamps ``overall: null`` (Chi phí has no baseline
    yet); the fallback must show no overall for it instead of
    recomputing a v2 mean from the remaining axes, and a stamped
    overall is shown as stamped. The recompute helper is gone, so no
    path can fabricate the number again.
    """
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "overallFromAxes" not in bench_api
    assert "const overall = typeof row.overall === 'number' ? row.overall : null" in bench_api
    # Overall null renders as "not enough data", never a derived number.
    assert "if (r.overall == null) return s.insufficient" in bench_tsx


def test_expected_files_field_is_an_optional_override():
    """R7: expected_files never blocks the import form.

    Left empty, the back end derives it from each SWE-bench instance's
    gold patch (Terminal-Bench tasks skip with a reason instead); a
    typed list overrides the derivation for the whole batch, and the
    field says so.
    """
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "description={s.expectedFilesHint}" in bench_tsx
    assert "để trống = suy từ gold patch" in bench_tsx
    # The submit gate no longer reads the expected-files field.
    assert "addExpectedFiles.split" not in bench_tsx
    assert "expectedFilesError" not in bench_tsx


def test_pending_set_checkout_button_wired_to_endpoint():
    """A pending_checkout set completes from the page: the Checkout
    button posts only the repo path to the checkout endpoint (the BE
    applies the stored axis declaration), the stored declaration is
    shown on the set, and a checkout error renders inline while the
    set stays pending."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "checkoutBenchSet" in bench_tsx and "checkoutBenchSet" in bench_api
    assert "`/api/bench/sets/${encodeURIComponent(setId)}/checkout`" in bench_api
    assert "repo_checkout: repoCheckout" in bench_api
    assert "set.status === 'pending_checkout'" in bench_tsx
    assert "declarationSummary(set)" in bench_tsx
    assert "error={checkoutErrors[set.id] || undefined}" in bench_tsx


def test_task_list_marks_invalid_tasks_and_never_serves_stale_cache():
    """V5-4 (e): the task list is the real list. A task whose
    task.yaml no longer validates (BE ``ok: false`` + errors) renders
    with the invalid chip and the BE reason — never as a normal task —
    and reloading the bench list drops the remembered task lists so a
    reopened list refetches instead of showing stale tasks."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    assert "errorText" in bench_api and "row.errors" in bench_api
    assert 'data-invalid="true"' in bench_tsx and "task.errorText" in bench_tsx
    assert "chưa hợp lệ — không chạy được" in bench_tsx
    assert ".bench-axis-chip[data-invalid='true']" in bench_css
    # Cache dropped on add, on checkout, and on bench-list reload.
    assert bench_tsx.count("setTasksBySet({})") >= 3
    # Empty list says so honestly, Kite's v1-only list included.
    assert "Bộ này chưa nạp task nào." in bench_tsx
    assert "Chưa có bài v1 nào trên đĩa" in bench_tsx
    # Pha 2 Việc 4: skeleton danh sách task chỉ một role="status" của
    # Loading — không bọc thêm status/aria-label ngoài (AT nghe hai lần).
    assert 'role="status" aria-label={s.tasksLoading}' not in bench_tsx
    assert "tasksLoading" not in bench_tsx.replace("tasksLoadingSetId", "") \
        .replace("setTasksLoadingSetId", "")


def test_task_list_includes_import_skipped_tasks_with_reason():
    """V5-7: a task the importer skipped at add time has no folder on
    disk, so it is absent from the detail's ``tasks`` — the FE merges
    the detail's ``skipped`` rows into the task list as invalid tasks
    carrying the BE reason. Without the merge the card reads "1 task
    chạy được (trong file nhập 2 task)" while the broken task vanishes
    after a page reload (the import report only shows right after an
    in-UI add)."""
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "entry.skipped" in bench_api
    assert "seen.has(id)" in bench_api  # a skipped id never duplicates a listed task
    assert "ok: false" in bench_api
    assert "row.reason" in bench_api


def test_score_card_empty_wording_is_not_the_radar_wording():
    """Pha 2 (Việc 5): the score card's empty state must not reuse the
    radar's empty wording ("Chưa có điểm trục để vẽ radar.") — the score
    frame talks about the overall score, and the same sentence twice on
    one screen (radar note + score card) is a meaningless annotation.
    The score card has its own i18n key in both languages."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    vi = (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    en = (ROOT / "web" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")
    # The radar key is used exactly once (the radar card note).
    assert bench_tsx.count("t('bench.radar.empty')") == 1
    assert "t('bench.score.empty')" in bench_tsx
    assert '"bench.score.empty": "Chưa có điểm tổng — chạy bench để đo."' in vi
    assert '"bench.score.empty": "No overall score yet — run a bench to measure."' in en


def test_task_list_shows_task_goal():
    """Pha 2 (Việc 5): the detail API returns each task's ``goal``; the
    task list must show it (one truncated line, full text in ``title``)
    instead of bare ids like "L03" that tell the owner nothing about
    what the task asks."""
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    assert "goal: string | null" in bench_api
    assert "row.goal" in bench_api
    assert "task.goal" in bench_tsx and "bench-task-goal" in bench_tsx
    assert ".bench-task-goal" in bench_css and "text-overflow: ellipsis" in bench_css


def test_run_button_lock_reasons_cover_every_lock_condition():
    """Pha 2 (Việc 5, điểm phán xử 3): every condition that disables the
    run button has its own reason line under the button — no worker, no
    runnable tasks, pending checkout, another suite running, and this
    suite itself running (V5-1). The empty deploy can only show the
    first two live; this locks the other three in source."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    for key in ("reasonNoWorker", "reasonNoTasks", "reasonPending",
                "reasonOtherRunning", "reasonThisRunning"):
        assert bench_tsx.count(key) >= 3, key  # VI + EN strings + the branch using it
    assert "function runDisabledReasons" in bench_tsx
    assert "runningInfo?.setId === set.id || runningSet === set.id" in bench_tsx
    assert "set.status === 'pending_checkout'" in bench_tsx


def test_run_button_lock_reasons_cover_invalid_and_broken_gates():
    """Pha 3 (Việc 5-A): two BE run gates had no FE lock reason — a set
    with an on-disk invalid task and a broken task dir anywhere on disk
    both 409 at run time, but the card only showed the worker reason.
    The page now reads ``invalid_task_count`` per set and the top-level
    ``broken_task_dirs`` from GET /api/bench/sets and locks with those
    reasons named, matching the gates exactly."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    for key in ("reasonInvalidTasks", "reasonBrokenDirs"):
        assert bench_tsx.count(key) >= 3, key  # VI + EN strings + the branch using it
    assert "invalid_task_count" in bench_api
    assert "broken_task_dirs" in bench_api
    assert "brokenTaskDirs" in bench_tsx
    assert "(set.invalid_task_count ?? 0) > 0" in bench_tsx


def test_accent_buttons_stay_readable_when_disabled():
    """Pha 2 (Việc 5): the page's other accent buttons (add-bench submit,
    checkout submit) get the same readable disabled treatment V5-1 gave
    the run button — Mantine's default disabled style on the dark theme
    is borderless faint text that no longer reads as a button."""
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    assert ".bench-accent-btn:disabled" in bench_css
    assert ".bench-accent-btn[data-disabled='true']" in bench_css


def test_mobile_touch_targets_reach_44px():
    """Pha 3 (Việc 5-B): on a phone every Bench control the owner taps
    (run button, task-list button, header add button, reload buttons,
    the add-form submit/cancel, the file/link segmented control, the
    modal inputs and select options) is at least 44px tall — the
    Mantine default 36px (segmented labels 28px) is under the touch
    target the Pha 3 mobile attack measures at 390x844. Desktop keeps
    the demo heights; the 44px floor is a mobile media query only."""
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "@media (max-width: 768px)" in bench_css
    mobile = bench_css.split("@media (max-width: 768px)", 1)[1]
    for selector in (".bench-run-btn", ".bench-tasks-btn", ".bench-header-btn",
                     ".bench-accent-btn", ".bench-reload-btn", ".bench-cancel-btn",
                     ".bench-seg", ".mantine-Input-input", ".mantine-Combobox-option"):
        assert selector in mobile, selector
    assert mobile.count("44px") >= 3
    # The reload and cancel buttons carry bench classes so the mobile
    # floor can reach them without styling every Mantine button.
    assert bench_tsx.count("bench-reload-btn") >= 2
    assert "bench-cancel-btn" in bench_tsx
    assert "bench-seg" in bench_tsx


def test_add_modal_focus_enters_and_dropzone_focus_is_visible():
    """Pha 3 (Việc 5-B): opening the add-bench modal moves keyboard
    focus INTO the modal (the name input carries data-autofocus, which
    Mantine's focus trap honours) instead of leaving it on the opener
    button where Tab then walks the page behind the modal; the
    dropzone's keyboard focus ring matches the page's 2px accent ring
    instead of the browser's faint default."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    assert "data-autofocus" in bench_tsx
    assert ".bench-dropzone:focus-visible" in bench_css
    assert "outline: 2px solid #6c6ce5" in bench_css


def test_swe_source_line_follows_page_language():
    """Pha 3 (Việc 5-B): the SWE-bench source line is page copy, so it
    follows the page language — EN mode must not show the Vietnamese
    'dataset trên Hugging Face' from a hard-coded constant."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "sourceSwe: 'swebench.com · dataset trên Hugging Face'" in bench_tsx
    assert "sourceSwe: 'swebench.com · dataset on Hugging Face'" in bench_tsx
    assert "s.sourceSwe" in bench_tsx


def test_en_task_counts_use_singular_for_one():
    """Pha 3 (Việc 5-B): EN counts read '1 task' / '1 runnable task',
    never '1 tasks' — every Bench count line (set cards, the inferred
    line, the added summary, the pending-checkout line) goes through
    the singular-aware helpers."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "function tasksWord" in bench_tsx
    assert "function runnableTasksWord" in bench_tsx
    assert "tasksWord(runnable)" in bench_tsx
    assert "runnableTasksWord(runnable)" in bench_tsx
    assert "tasksWord(inferred.taskCount)" in bench_tsx
    assert "checkoutPendingOne" in bench_tsx
    assert "addedLoadedTasksOne" in bench_tsx


def test_be_bench_text_is_localized_for_en():
    """Pha 3 (Việc 5-B): text the back end generates for the Bench page
    (task validation reasons, skipped-import reasons, import warnings,
    HTTP error details, run-history notes) is Vietnamese at the source;
    in EN mode the page must show it translated, not raw Vietnamese
    next to translated chrome. Bench.api.ts carries the localizer:
    validation errors map by their structured code/field, free-text
    reasons map by their known message frames."""
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "function localizeBenchError" in bench_api
    assert "function localizeBenchBeText" in bench_api
    assert "missing_required_for_axis" in bench_api
    # The known BE frames the EN attack surfaces:
    for frame in ("không đạt chuẩn v1", "đã có thư mục trên đĩa",
                  "không ghi được bài v1 nào", "dòng JSON lỗi cú pháp",
                  "chưa có repo_checkout", "chưa có bài nào chạy được",
                  "lần chạy chưa có dấu chấm điểm", "environment trống",
                  # The delete-held bench lock label + the BenchBusy
                  # colon form a run hits while a delete holds the lock:
                  "đang xóa bộ bench", "không lấy được khóa bench",
                  "chờ nó xong rồi đo tiếp"):
        assert frame in bench_api, frame
    # Applied at the boundaries the page renders:
    assert "localizeBenchError(" in bench_api  # task errorText
    assert "localizeBenchBeText(row.reason" in bench_api  # skipped reasons
    assert "localizeBenchBeText(" in bench_api.split("warnings")[1][:400] or \
        bench_api.count("localizeBenchBeText(") >= 4


def test_pending_note_is_built_by_the_page_not_raw_be_text():
    """Pha 3 (Việc 5-B): the pending-checkout explanation on the set
    card and in the added toast is built by the page from the
    structured fields (pending_count + the stored axis declaration) in
    the page language — the BE's Vietnamese note string is never
    rendered raw."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "function pendingNoteText" in bench_tsx
    assert bench_tsx.count("pendingNote") >= 4  # VI + EN strings + uses
    assert "{set.note}" not in bench_tsx
    assert "added.note" not in bench_tsx


def test_long_names_wrap_and_truncated_title_keeps_full_name():
    """Pha 3 (Việc 5-B): a 200-character set name (one unbroken token)
    must not push the card or a history entry sideways on mobile —
    history titles and source lines wrap anywhere, and the truncated
    card title keeps the full name in its title attribute."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "title={displaySetName(set.id, set.name, s)}" in bench_tsx
    assert bench_tsx.count("overflowWrap: 'anywhere'") >= 2


def test_history_external_note_only_with_external_rows():
    """V5-4 (c): the external-row explanation under the history only
    renders when the history really holds an external row; an empty
    history keeps its honest empty wording."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "entries.some((entry) => entry.result.kind === 'external')" in bench_tsx
    assert "<Empty>{t('bench.history.empty')}</Empty>" in bench_tsx


def test_score_card_empty_state_has_no_fake_numbers():
    """V5-4 (b): with no Kite run the score card shows the empty
    wording, no big number, no selected Dreyfus box, and "—" per axis;
    the big number exists only inside the ``latestOverall != null``
    branch."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert bench_tsx.index("latestOverall != null") < bench_tsx.index("bench-score-big")
    assert "data-selected={latestLevel === lv.level}" in bench_tsx
    assert "{latestResult ? axisValueLabel(latestResult, name) : '—'}" in bench_tsx


def test_radar_wrap_shrinks_for_gap_note_too():
    """V5-4 (a): the radar-only card keeps its height when the
    insufficient-axes note shows under the radar, not only for the
    empty-state note — the wrap takes ``--with-note`` in both cases."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert bench_tsx.count("AXES.some((name) => axisInsufficient(latestResult, name))") >= 2
    assert "bench-radar-wrap bench-radar-wrap--with-note" in bench_tsx
    # Still radar-only: no axis-bar markup anywhere in the page.
    assert "bench-axis-fill" not in bench_tsx and "bench-axis-track" not in bench_tsx


def test_add_form_inferred_line_and_auto_note_position():
    """V5-4 (d): the "Tự nhận" line states only what was really
    inferred (kind / count) plus one note in the page language — no
    triple repetition, no hard-coded Vietnamese note in EN mode — and
    the demo's auto-detect note sits right under the file/link area,
    before the axis declaration block."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "autoUnknownKind" not in bench_tsx and "autoUnknownCount" not in bench_tsx
    assert "s[inferred.note]" in bench_tsx
    assert "inferNoteZip" in bench_tsx and "inferNoteZip" in bench_api
    assert "file .zip — loại và số task do BE đếm sau khi tải lên" not in bench_api
    assert bench_tsx.index("{s.autoNote}") < bench_tsx.index("label={s.axisLabel}")
    # The "added" toast/report leads with the loaded runnable count
    # (task_count_loaded), never the file total as if all tasks ran.
    assert "addedSummary(added)" in bench_tsx and "addedSummary(addReport)" in bench_tsx
    assert "added.task_count} task" not in bench_tsx and "addReport.task_count} task" not in bench_tsx


def test_import_infers_kind_axes_and_count_from_content(site, tmp_path):  # noqa: F811 — the imported fixture, used as a parameter
    """The inference engine the upload path feeds: kind/axes/count come
    from the source content, never from a typed field.

    Terminal-Bench folder -> kind ``terminal``, axes ``["Coding"]``;
    SWE-bench instance -> kind ``repo``, primary axis ``Coding``
    (chuẩn v2 default: the checker is the FAIL_TO_PASS tests of a code
    fix; the gold patch's non-test files stay as expected_files
    metadata, they no longer add a second axis). One import adds
    exactly one task, so the count is the number of imported folders.
    """
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/bench/tasks").json() == {"tasks": []}
    body = client.post("/api/bench/import", headers=headers,
                       json={"source": "terminal-bench",
                             "src": str(FIXTURES / "tb-hello")}).json()
    assert body["ok"] and body["task_id"] == "tb-hello"
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert len(tasks) == 1
    assert tasks[0]["kind"] == "terminal" and tasks[0]["axes"] == ["Coding"]

    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance),
        "repo_checkout": str(repo)}).json()
    assert body["ok"] and body["task_id"] == "sample__calc-1"
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert len(tasks) == 2  # the count is inferred: two imported folders
    swe = [t for t in tasks if t["id"] == "sample__calc-1"][0]
    assert swe["kind"] == "repo" and swe["axes"] == ["Coding"]


def test_swebench_test_only_patch_scores_coding_only():
    """A gold patch that touches only test files yields no
    ``expected_files``: the primary axis is the v2 default ``Coding``
    alone, written as ``axis:`` (never ``axes:``)."""
    from poc.kaggle_worker import bench_importers as bi

    instance = {"instance_id": "x__1", "repo": "org/repo", "base_commit": "a" * 40,
                "problem_statement": "Sửa lỗi.", "patch": "diff --git a/tests/test_x.py b/tests/test_x.py\n"
                "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@\n+assert True\n",
                "test_patch": "diff --git a/tests/test_x.py b/tests/test_x.py\n"
                "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@\n+assert True\n"}
    data = bi.swebench_to_task_data(instance, timeouts={"agent": 360, "test": 60},
                                    expected_files=[])
    assert data["axis"] == "Coding" and "axes" not in data
    assert "expected_files" not in data
    assert data["swe_bench"]["axis_decision"] == {"axis": "Coding", "source": "default"}


def test_create_bench_set_upload_contract(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Mounted contract (wave 3: the router is mounted in ``create_app``).

    A .zip holding one Terminal-Bench task, uploaded to the router's
    ``POST /api/bench/sets``, must come back 201 as that set with its
    task count inferred by the back end (1 task here).
    """
    headers = signed_in(site)
    res = site["client"].post(
        "/api/bench/sets", headers=headers,
        files={"file": ("tb.zip", _tb_hello_zip(), "application/zip")},
        data={"name": "tb-hello"})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["task_count"] == 1 and body["imported"] == 1
    assert body["task_ids"] == ["tb-hello"]


def test_create_bench_set_link_contract(site, monkeypatch):  # noqa: F811 — the imported fixture, used as a parameter
    """Mounted contract (wave 3: the router is mounted in ``create_app``).

    A pasted link is downloaded by the back end itself; the test serves
    the same .zip from a local server (a stand-in for the github link
    the contract names — the real back end downloads over HTTP(S)).
    """
    # Server fixture bind 127.0.0.1 (loopback) — từ quyết 05/12 loopback
    # bị chặn như mọi IP nội bộ, nên ca "tải hợp lệ" này tắt điểm kiểm IP
    # để kiểm hợp đồng route; cổng IP được kiểm thật ở test_bench_api.py
    # (test_download_refuses_* / test_private_host_*).
    from poc.kaggle_worker.web import bench_api

    monkeypatch.setattr(bench_api, "_refuse_private_host", lambda url: None)
    server = _serve_bytes(_tb_hello_zip())
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/tb-hello.zip"
        res = site["client"].post("/api/bench/sets",
                                  headers=signed_in(site),
                                  data={"link": url, "name": "tb-hello"})
    finally:
        server.shutdown()
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["task_count"] == 1 and body["imported"] == 1
    assert body["origin"]["type"] == "link"


def test_run_bench_set_contract(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Mounted contract (wave 3: the router is mounted in ``create_app``).

    One external set runs on its own via
    ``POST /api/bench/sets/{id}/run`` (the old ``POST /api/bench/run``
    runs every v1 task together, so a per-set run needs this endpoint).
    The set is seeded with one imported Terminal-Bench task.
    """
    from poc.kaggle_worker import bench_importers as bi

    assert bi.import_terminal_bench(FIXTURES / "tb-hello", site["path"] / "bench-tasks").ok
    res = site["client"].post("/api/bench/sets/terminal-bench/run",
                              headers=signed_in(site),
                              json={"worker": "kaggle-han"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["started"] is True and body["set_id"] == "terminal-bench"


@pytest.fixture
def bench_api_site(tmp_path):
    """The new bench router on its own app (standalone, besides the
    mounted one in ``create_app``): the upload/run/history capability
    exists here, under the router's own paths."""
    ctx = SimpleNamespace(state_dir=tmp_path, ops=lambda: SimpleNamespace())
    app = FastAPI()
    app.include_router(create_bench_router(ctx, lambda request: SimpleNamespace(id="han"),
                                           lambda *args: None))
    return {"client": TestClient(app), "path": tmp_path}


def test_bench_api_upload_exists_at_sets_path(bench_api_site):
    """The upload capability on the standalone router: a .zip of one
    Terminal-Bench task uploaded to ``POST /api/bench/sets`` is inferred
    (terminal-bench, 1 task). The page calls this same path on the
    mounted router (see ``test_create_bench_set_upload_contract``)."""
    res = bench_api_site["client"].post(
        "/api/bench/sets",
        files={"file": ("tb.zip", _tb_hello_zip(), "application/zip")})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["imported"] == 1 and body["task_ids"] == ["tb-hello"]
    assert body["task_count"] == 1


# ------------------------------------------------------------------ running a bench
def test_kite_run_overall_is_mean_of_eight_unequal_axes(tmp_path):
    """Kite run (v2): each axis score is the pass rate of its primary-axis
    tasks; overall = unweighted mean of the axes with data.

    Axes 100/0/80/100/33.3/33.3/100/50 sum to 496.6 -> overall 62.1 ->
    level 4 (Proficient). Chi phí is scored from the FIRST run (per-task
    budget, no baseline wait as in v1).
    """
    from poc.kaggle_worker.cli import write_bench_criteria

    state = tmp_path / "state"
    v1_tasks = _kite_v1_tasks(tmp_path)
    out1 = state / "bench" / "run1"
    out1.mkdir(parents=True)
    first = write_bench_criteria(_kite_results(), out1, state_dir=state,
                                 network={"mode": "offline", "hosts": []},
                                 gate_set="gate-v1", v1_tasks=v1_tasks)
    record = first["runs"][0]
    assert record["criteria_version"] == "v2"
    assert set(record["axes"]) == set(bc.AXES)
    assert record["axes"] == {"Coding": 100.0, "Phân tích": 0.0, "Suy luận": 80.0,
                              "Tốc độ": 100.0, "Đúng việc": 33.3, "Chi phí": 33.3,
                              "Ổn định": 100.0, "Trí nhớ": 50.0}
    assert record["axes_counts"]["Suy luận"] == {"passed": 4, "total": 5}
    assert record["axes_status"] == {axis: "ok" for axis in bc.AXES}
    assert record["overall"] == 62.1 and record["overall_axes"] == 8
    assert record["level"]["level"] == 4 and record["level"]["name_vi"] == "Thành thạo"


def test_kite_run_overall_rounds_half_up_before_level_lookup(tmp_path):
    """The overall is rounded half-up to one decimal BEFORE the Dreyfus
    lookup: seven axes at 80.0 and one at 79.6 mean 79.95, which rounds to
    80.0 — level 5 (Expert), not level 4."""
    store = bs.BenchStore(tmp_path / "bench-store.sqlite3")
    try:
        store.add_set("Kite gate v1", "kite", 12, added_at="2026-11-29", set_id="kite-gate-v1")
        axes = {axis: 80.0 for axis in bc.AXES}
        axes["Trí nhớ"] = 79.6
        counts = {a: {"passed": int(round(s * 10)), "total": 1000}
                  for a, s in axes.items()}
        run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                               9, 12, run_id="run-round", axes=axes,
                               axes_counts=counts)
        assert run.overall == 80.0
        assert run.level == 5
    finally:
        store.close()


def test_external_run_pct_only_even_at_100_percent(tmp_path):
    """An external run that passes everything still has no axes, no
    overall and no Dreyfus level: 100% pass is a pass rate, not a score
    on the eight axes."""
    store = bs.BenchStore(tmp_path / "bench-store.sqlite3")
    try:
        store.add_set("Terminal-Bench", "external", 40, added_at="2026-11-29",
                      set_id="terminal-bench")
        run = store.record_run("terminal-bench", "2026-11-29", "kaggle-han",
                               40, 40, run_id="run-tb-100")
        assert run.pct == 100.0
        assert run.axes is None and run.overall is None and run.level is None
        assert run.to_dict()["level_detail"] is None
        assert store.summary_for_set("terminal-bench")["official"] is None
    finally:
        store.close()


def test_old_suite_run_has_no_axes_from_pass_rate(tmp_path):
    """A pre-criteria run (old code suite only, 2/2 passed) is stamped
    with NO axis scores from its pass rate: all eight axes stay ``None``
    (status ``no_tasks``) and there is no overall and no level. Outcomes
    with no declared primary axis are skipped outright, so even
    ``Ổn định`` stays ``None`` — v2 has no run-level axis to fill it.
    """
    from poc.kaggle_worker.cli import write_bench_criteria

    state = tmp_path / "state"
    out = state / "bench" / "run-old"
    out.mkdir(parents=True)
    results = {"started": "2026-11-25 10:00",
               "models": {"qwen3.6": {"code": [
                   {"id": "t1", "passed": True, "wall_seconds": 10.0, "gpu_seconds": 60.0},
                   {"id": "t2", "passed": True, "wall_seconds": 10.0, "gpu_seconds": 60.0}]}}}
    stamped = write_bench_criteria(results, out, state_dir=state,
                                   network={"mode": "offline", "hosts": []},
                                   gate_set="gate-v1", v1_tasks={})
    record = stamped["runs"][0]
    assert all(record["axes"][axis] is None for axis in bc.AXES)
    assert record["overall"] is None and record["level"] is None


def test_no_percent_to_axes_converter_exists():
    """No function anywhere converts an external pass rate into eight
    axes — not in the criteria modules, not in the store, and not in the
    page's API layer (its external branch builds no axes and no level)."""
    import re

    from poc.kaggle_worker import bench, bench_stats

    # A converter would show up as ONE identifier naming both sides
    # (``percentToAxes`` / ``pct_to_axes`` / ``passRateToAxes`` ...) or as
    # an ``axes`` value computed FROM a pass rate — never as two unrelated
    # fields (``axes: row.axes`` + ``passed``/``pct``) sharing one object
    # literal. The old whole-file regex flagged that literal at
    # ``Bench.api.ts:203`` (kite branch: BE axes passed through verbatim,
    # ``pct`` computed independently from ``passed``/``total`` at line 195),
    # so it is narrowed to the two shapes a real converter can take.
    suspect = re.compile(
        r"(?i)\b\w*(pct|percent|pass_?rate)\w*(ax|axes|axis)\w*\b"
        r"|\b\w*(ax|axes|axis)\w*(pct|percent|pass_?rate)\w*\b"
        r"|from_.*pass.*ax|external.*to.*ax"
    )
    found = [name for mod in (bc, bench_stats, bs, bench)
             for name in dir(mod) if suspect.search(name)]
    assert found == []

    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert not suspect.search(bench_api)
    # No ``axes`` value is computed from a pass rate: the value expression
    # (up to the next comma / semicolon / brace) must not mention one.
    axes_from_rate = re.compile(
        r"(?i)axes\s*[:=]\s*[^,;}\n]*\b(pct|percent|passed|pass_?rate)\b"
    )
    assert not axes_from_rate.search(bench_api)
    # deriveRunEntries: the external branch builds only { kind, passed,
    # total, pct } — no axes, no level.
    external_branch = bench_api.split("if (kind === 'external') {")[1].split(
        "} else if (typeof row.overall")[0]
    assert "axes" not in external_branch and "level" not in external_branch
    assert "kind: 'external'" in external_branch


# ------------------------------------------------------------------ history
def test_history_external_row_has_no_axis_fields(site):  # noqa: F811 — the imported fixture, used as a parameter
    """History: an old-shape run (no criteria block) is only a pass rate
    — its row has ``code`` "1/2" and NO eight-axis fields at all."""
    _seed_run(site["path"], "run-ngoai", criteria=None, code=[
        {"id": "t1", "passed": True}, {"id": "t2", "passed": False}])
    rows = site["client"].get("/api/bench/history",
                              headers=signed_in(site)).json()["runs"]
    assert len(rows) == 1
    row = rows[0]
    assert row["code"] == "1/2"
    for field in ("axes", "overall", "level", "radar", "criteria_version"):
        assert field not in row, field


def test_history_kite_row_carries_eight_axes(site):  # noqa: F811 — the imported fixture, used as a parameter
    """History: a Kite run (criteria block) carries all eight axes, the
    overall, the Dreyfus level and the radar points."""
    _seed_run(site["path"], "run-kite", criteria=_kite_criteria_record(), code=[
        {"id": "t1", "passed": True}, {"id": "t2", "passed": False}])
    body = site["client"].get("/api/bench/history",
                              headers=signed_in(site)).json()
    assert len(body["runs"]) == 1
    row = body["runs"][0]
    assert set(row["axes"]) == set(bc.AXES)
    assert row["overall"] == 80.0 and row["level"]["level"] == 5
    assert len(row["radar"]) == 8
    assert {point["axis"] for point in row["radar"]} == set(bc.AXES)
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 80.0


def _legacy_stamp(overall: float, **overrides) -> dict:
    """One criteria run record for the legacy endpoint, built by the
    real ``bench_criteria`` (counts behind every score)."""
    counts = {axis: {"passed": int(round(overall * 10)), "total": 1000}
              for axis in bc.AXES}
    record = bc.build_run_result(
        axis_counts=counts,
        system_config={"model": "qwen3.6", "worker": "kaggle-han"},
        gate_set="gate-v1")
    record.update(overrides)
    return record


def _legacy_criteria(record: dict) -> dict:
    return {"criteria_version": "v2", "gate_set": "gate-v1",
            "runs": [record], "official": {}}


def _legacy_history(site):  # noqa: F811 — the imported fixture, used as a parameter
    response = site["client"].get("/api/bench/history", headers=signed_in(site))
    assert response.status_code == 200, response.text
    return response.json()


def test_history_legacy_fabricated_stamps_are_refused(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Legacy path stamp gate (b5-fix-store §6.1): the old endpoint
    applies the same ``validate_stamp_record`` gate as
    ``GET /api/bench/runs``. A v2 stamp with no counts, an axis score
    of 150, and counts contradicting the scores each yield a
    scoreless row with ``stamp_error`` -- no radar scores, no
    official -- and the valid run beside them still lists (one
    broken stamp never 500s the legacy list)."""
    fake = {"criteria_version": "v2", "gate_set": "gate-v1",
            "axes": {axis: 100.0 for axis in bc.AXES}, "axes_counts": None,
            "overall": 100.0, "level": bc.level_to_dict(bc.level_for(100.0)),
            "system_config": {"model": "qwen3.6", "worker": "kaggle-han"}}
    cases = {
        "run-nocounts": fake,
        "run-150": {**fake, "axes": {axis: 150.0 for axis in bc.AXES}},
        "run-mismatch": {**fake,
                         "axes_counts": {axis: {"passed": 0, "total": 10}
                                         for axis in bc.AXES}},
        "run-good": _legacy_stamp(60.0),
    }
    for folder, record in cases.items():
        _seed_run(site["path"], folder, criteria=_legacy_criteria(record),
                  code=[{"id": "t1", "passed": True}])
    body = _legacy_history(site)
    by_folder = {row["folder"]: row for row in body["runs"]}
    assert set(by_folder) == set(cases)
    for folder in ("run-nocounts", "run-150", "run-mismatch"):
        row = by_folder[folder]
        assert row["overall"] is None and row["level"] is None, folder
        assert all(score is None for score in row["axes"].values()), folder
        assert all(point["score"] is None for point in row["radar"]), folder
        assert row["stamp_error"], folder
        assert "stamp bị từ chối" in row["note"], folder
        assert row["code"] == "1/1", folder  # raw outcomes still show
    assert "axes_counts" in by_folder["run-nocounts"]["stamp_error"]
    assert "150" in by_folder["run-150"]["stamp_error"]
    assert "không khớp" in by_folder["run-mismatch"]["stamp_error"]
    good = by_folder["run-good"]
    assert good["overall"] == 60.0 and good["stamp_error"] is None
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 60.0
    assert body["official"]["excluded_runs"] == 3


def test_history_legacy_official_requires_exact_version_and_gate(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Legacy official exact-match (b5-review R9 on the fallback
    path): only a stamp with ``criteria_version`` exactly "v2" AND
    the current gate joins the official. A missing version is
    refused as unknown; a missing/other gate displays its scores
    honestly but stays out."""
    no_version = _legacy_stamp(100.0)
    del no_version["criteria_version"]
    no_gate = _legacy_stamp(100.0)
    del no_gate["gate_set"]
    cases = {"run-good": _legacy_stamp(60.0),
             "run-noversion": no_version,
             "run-nogate": no_gate,
             "run-gate2": _legacy_stamp(100.0, gate_set="gate-v2")}
    for folder, record in cases.items():
        _seed_run(site["path"], folder, criteria=_legacy_criteria(record),
                  code=[{"id": "t1", "passed": True}])
    body = _legacy_history(site)
    by_folder = {row["folder"]: row for row in body["runs"]}
    assert by_folder["run-noversion"]["overall"] is None
    assert by_folder["run-noversion"]["criteria_version"] is None
    assert "không rõ version" in by_folder["run-noversion"]["stamp_error"]
    assert by_folder["run-nogate"]["overall"] == 100.0
    assert by_folder["run-nogate"]["gate_set"] is None
    assert by_folder["run-nogate"]["stamp_error"] is None
    assert by_folder["run-gate2"]["overall"] == 100.0
    assert by_folder["run-gate2"]["gate_set"] == "gate-v2"
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 60.0
    assert body["official"]["excluded_runs"] == 3


def test_history_legacy_v1_rounding_and_malformed_stamps(site):  # noqa: F811 — the imported fixture, used as a parameter
    """The legacy gate keeps the v1 law and the R1xR3 rounding law,
    and malformed criteria junk never crashes the list: a v1 stamp
    keeps its numbers (overall None stays None), a v1 stamp with an
    axis of 150 is refused, an old stamp 0.1 below its exact overall
    shows the exact overall with the stored one as history, and junk
    records / a non-mapping results file are skipped."""
    v1 = {"criteria_version": "v1", "gate_set": "gate-v1",
          "axes": {**{axis: 80.0 for axis in bc.AXES}, "Chi phí": None},
          "overall": None, "level": None,
          "system_config": {"model": "qwen3.6", "worker": "kaggle-han"}}
    _seed_run(site["path"], "run-v1", criteria=_legacy_criteria(v1),
              code=[{"id": "t1", "passed": True}])
    _seed_run(site["path"], "run-v1-bad",
              criteria=_legacy_criteria(
                  {**v1, "axes": {axis: 150.0 for axis in bc.AXES},
                   "overall": 80.0}),
              code=[{"id": "t1", "passed": True}])
    rounded = bc.build_run_result(
        axis_counts={"Coding": {"passed": 558, "total": 1000},
                     "Suy luận": {"passed": 429, "total": 1000}},
        system_config={"model": "qwen3.6", "worker": "kaggle-han"},
        gate_set="gate-v1")
    rounded["overall"] = 49.3
    rounded["level"] = bc.level_to_dict(bc.level_for(49.3))
    _seed_run(site["path"], "run-round", criteria=_legacy_criteria(rounded),
              code=[{"id": "t1", "passed": True}])
    _seed_run(site["path"], "run-junk",
              criteria={"runs": ["junk", 42, None]},
              code=[{"id": "t1", "passed": True}])
    body = _legacy_history(site)
    by_folder = {row["folder"]: row for row in body["runs"]}
    assert by_folder["run-v1"]["overall"] is None  # never recomputed under v2
    assert by_folder["run-v1"]["axes"]["Coding"] == 80.0
    assert by_folder["run-v1"]["stamp_error"] is None
    assert by_folder["run-v1-bad"]["overall"] is None
    assert by_folder["run-v1-bad"]["stamp_error"] is not None
    row = by_folder["run-round"]
    assert row["overall"] == 49.4 and row["stored_overall"] == 49.3
    assert row["level"]["level"] == 3 and "tính lại chính xác" in row["note"]
    assert "axes" not in by_folder["run-junk"]  # junk stamp: old shape, no crash
    assert body["official"]["runs"] == 1 and body["official"]["overall"] == 49.4


def test_history_rows_do_not_yet_carry_suite_worker_external(site):  # noqa: F811 — the imported fixture, used as a parameter
    """PIN for the OLD endpoint only: ``GET /api/bench/history`` rows carry
    no ``suite`` / ``worker`` / ``external`` fields (that endpoint is
    unchanged). The page does NOT use it for this distinction any more —
    the new ``GET /api/bench/runs`` carries ``set_id`` / ``set_name`` /
    ``worker`` / ``kind`` (see ``test_history_external_row_is_percent_only``
    in ``test_bench_api.py``)."""
    _seed_run(site["path"], "run-ngoai", criteria=None, code=[
        {"id": "t1", "passed": True}, {"id": "t2", "passed": False}])
    _seed_run(site["path"], "run-kite", criteria=_kite_criteria_record(), code=[
        {"id": "t1", "passed": True}])
    rows = site["client"].get("/api/bench/history",
                              headers=signed_in(site)).json()["runs"]
    assert len(rows) == 2
    for row in rows:
        assert "suite" not in row and "worker" not in row and "external" not in row


# ------------------------------------------------------------------ end to end (TestClient)
def test_bench_page_flow_end_to_end_via_api(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Minimal end-to-end for the Bench page, without a browser (this
    repo has no Playwright setup): import a bench -> it is listed ->
    a bench run starts -> its history row is there. Then the built page
    itself is served: ``/bench`` returns the SPA and its bundle contains
    the new page's strings ("Danh sách bench" left, "Lịch sử chạy bench"
    right, per-suite "Chạy bench")."""
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/bench/tasks").json() == {"tasks": []}
    imported = client.post("/api/bench/import", headers=headers,
                           json={"source": "terminal-bench",
                                 "src": str(FIXTURES / "tb-hello")}).json()
    assert imported["ok"]
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert [t["id"] for t in tasks] == ["tb-hello"]
    started = client.post("/api/bench/run", headers=headers,
                          json={"label": "e2e-v1"}).json()
    assert started["started"] is True
    _seed_run(site["path"], "run-e2e", criteria=None, code=[
        {"id": "t1", "passed": True}, {"id": "t2", "passed": False}])
    rows = client.get("/api/bench/history").json()["runs"]
    assert [r["folder"] for r in rows] == ["run-e2e"]
    assert rows[0]["code"] == "1/2"

    dist = ROOT / "web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("web/dist chưa build — chạy `npm run build` trong web/ trước")
    site["ctx"].dist = dist
    page = client.get("/bench")
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    asset = re.search(r"/assets/index-[^\"']+\.js", page.text)
    assert asset, "built index.html does not reference a hashed JS bundle"
    bundle = client.get(asset.group(0))
    assert bundle.status_code == 200
    # Việc 8 chia chunk theo route: chuỗi của trang Bench nằm trong chunk
    # lười Bench-*.js mà bundle index tham chiếu (mapDeps), không còn trong
    # chính bundle index. Ý định test giữ nguyên: trang đã build được phục
    # vụ và chuỗi của trang có trong asset mà index nạp tới được.
    texts = bundle.text
    for chunk in sorted(set(re.findall(r"assets/Bench-[A-Za-z0-9_-]+\.js", bundle.text))):
        chunk_response = client.get(f"/{chunk}")
        assert chunk_response.status_code == 200, chunk
        texts += chunk_response.text
    for text in ("Danh sách bench", "Lịch sử chạy bench", "Chạy bench"):
        assert text in texts, text


def test_custom_set_delete_button_wired_to_endpoint():
    """Việc 5 (quyết Thuận 03/12): only a custom (tự thêm) set card
    carries a "Xóa" button — the three built-ins never do. The button
    opens the shared ConfirmButton dialog naming the set, its task
    count and the lost run history; confirming calls
    DELETE /api/bench/sets/{id}, the card and its history rows leave
    the page with a toast, and a 409 shows the BE's real reason on
    the card. Busy follows V4-10 (disabled + busy label + aria-busy)."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    bench_css = (ROOT / "web" / "src" / "pages" / "Bench.css").read_text(encoding="utf-8")
    assert "deleteBenchSet" in bench_tsx and "deleteBenchSet" in bench_api
    assert "del<" in bench_api and "`/api/bench/sets/${encodeURIComponent(setId)}`" in bench_api
    # Only custom sets in new-router mode get the button; built-ins are
    # excluded by kind and by id.
    assert "set.kind === 'custom'" in bench_tsx
    assert "ConfirmButton" in bench_tsx
    # The dialog names the set + task count + lost history, both languages.
    assert "Lịch sử chạy của bộ sẽ mất" in bench_tsx
    assert "Its run history will be lost" in bench_tsx
    assert "deleteMessage(set)" in bench_tsx
    # Success: card + its history rows leave, toast confirms.
    assert "prev.sets.filter" in bench_tsx and "prev.entries.filter" in bench_tsx
    assert "notifyOk(s.deletedOk" in bench_tsx
    # 409 (or any refusal): the BE's real reason renders on the card.
    assert "deleteErrors[set.id]" in bench_tsx
    # V4-10 busy on the trigger, busy label on the confirm button.
    assert "aria-busy={deleteBusySetId === set.id}" in bench_tsx
    assert "busyLabel={s.deleting}" in bench_tsx
    assert ".bench-delete-btn" in bench_css
    # Pha 2 đối chiếu (04/12): a pending set has no imported task_ids,
    # so the dialog must name the file's task_count — never "(0 task)"
    # next to "1 instance đang chờ checkout cũng sẽ mất".
    assert "set.pending_count ? set.task_count" in bench_tsx
    # Mobile: the delete trigger and the confirm dialog's buttons meet
    # the page's 44px touch floor like every other Bench control.
    mobile = bench_css.split("@media (max-width: 768px)", 1)[1]
    assert ".bench-delete-btn" in mobile
    assert ".mantine-Modal-content .mantine-Button-root" in mobile
