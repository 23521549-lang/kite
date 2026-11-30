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
    lines = [f"id: {task_id}", "goal: Bài kiểm tra", f"kind: {kind}", "language: vi",
             f"axes: [{', '.join(axes)}]", "difficulty: dễ",
             "timeouts: {setup: 60, test: 60}", "environment: {}"]
    for key, value in extra.items():
        lines.append(f"{key}: {value}")
    (task_dir / "task.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return bl.load_task_or_raise(task_dir)


def _kite_results(*, gpu_seconds: float) -> dict:
    """One model entry of v1 outcomes (code + one scenario), all axes covered."""
    code = [
        {"id": "c-coding", "kind": "code", "axes": ["Coding"], "passed": True,
         "wall_seconds": 10.0, "gpu_seconds": gpu_seconds},
        {"id": "c-phantich", "kind": "code", "axes": ["Phân tích"], "passed": False,
         "wall_seconds": 10.0, "gpu_seconds": gpu_seconds},
        {"id": "c-tocdo", "kind": "code", "axes": ["Tốc độ"], "passed": True,
         "wall_seconds": 100.0, "gpu_seconds": gpu_seconds},
        {"id": "c-dungviec", "kind": "code", "axes": ["Đúng việc"], "passed": False,
         "wall_seconds": 10.0, "gpu_seconds": gpu_seconds},
        {"id": "c-trinho-1", "kind": "code", "axes": ["Trí nhớ"], "passed": True,
         "wall_seconds": 10.0, "gpu_seconds": gpu_seconds},
        {"id": "c-trinho-2", "kind": "code", "axes": ["Trí nhớ"], "passed": False,
         "wall_seconds": 10.0, "gpu_seconds": gpu_seconds},
    ]
    scenario = [{"id": "s-suyluan", "kind": "scenario", "axes": ["Suy luận"],
                 "passed": True, "score": 0.8, "score_100": 80.0}]
    return {"started": "2026-11-29 10:00", "models": {"qwen3.6": {"code": [], "v1": code + scenario}}}


def _kite_v1_tasks(tmp_path: Path) -> dict:
    # Required per-axis fields (bench_standard.REQUIRED_FIELDS_PER_AXIS):
    # Phân tích / Đúng việc need expected_files, Tốc độ needs par_seconds,
    # Trí nhớ needs lesson_ref.
    return {
        "c-coding": _v1_task(tmp_path, "c-coding", "code", ["Coding"]),
        "c-phantich": _v1_task(tmp_path, "c-phantich", "code", ["Phân tích"],
                               expected_files="[app.py]"),
        "c-tocdo": _v1_task(tmp_path, "c-tocdo", "code", ["Tốc độ"], par_seconds="100"),
        "c-dungviec": _v1_task(tmp_path, "c-dungviec", "code", ["Đúng việc"],
                               expected_files="[app.py]"),
        "c-trinho-1": _v1_task(tmp_path, "c-trinho-1", "code", ["Trí nhớ"],
                               lesson_ref="lessons/x.md#y"),
        "c-trinho-2": _v1_task(tmp_path, "c-trinho-2", "code", ["Trí nhớ"],
                               lesson_ref="lessons/x.md#y"),
        "s-suyluan": _v1_task(tmp_path, "s-suyluan", "scenario", ["Suy luận"],
                              scenario='{prompt: "Trả lời.", expect: []}'),
    }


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
    return {"criteria_version": "v1", "gate_set": "gate-v1",
            "runs": [{"criteria_version": "v1", "gate_set": "gate-v1",
                      "axes": dict(AXES_80), "overall": 80.0,
                      "level": {"level": 5, "name_en": "Expert", "name_vi": "Chuyên gia"},
                      "level_unstable": False,
                      "network": {"mode": "offline", "hosts": []},
                      "system_config": {"model": "qwen3.6", "worker": "kaggle-han"}}]}


# ------------------------------------------------------------------ adding a bench
def test_bench_add_form_has_no_manual_kind_or_count_inputs():
    """The add form never asks for kind / task count by hand.

    The only kind/count the page shows comes from ``inferSuiteFromFile``
    (client-side guess) and from the back end's answer after upload; the
    upload sends only the file and the fetch sends only the URL.
    """
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert "NumberInput" not in bench_tsx  # no numeric count input anywhere
    assert "setKind" not in bench_tsx and "setTaskCount" not in bench_tsx
    assert "inferSuiteFromFile" in bench_tsx and "inferred.taskCount" in bench_tsx
    # The add call sends only file XOR link, plus the name — never a kind
    # or a task count.
    assert "form.append('file', input.file)" in bench_api
    assert "form.append('link', input.link)" in bench_api
    assert "form.append('name', input.name)" in bench_api
    assert bench_api.count("form.append(") == 3


def test_import_infers_kind_axes_and_count_from_content(site, tmp_path):  # noqa: F811 — the imported fixture, used as a parameter
    """The inference engine the upload path feeds: kind/axes/count come
    from the source content, never from a typed field.

    Terminal-Bench folder -> kind ``terminal``, axes ``["Coding"]``;
    SWE-bench instance whose gold patch touches a non-test file -> kind
    ``repo``, axes ``["Coding", "Đúng việc"]``. One import adds exactly
    one task, so the count is the number of imported folders.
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
    assert swe["kind"] == "repo" and swe["axes"] == ["Coding", "Đúng việc"]


def test_swebench_test_only_patch_scores_coding_only():
    """A gold patch that touches only test files says nothing about
    ``Đúng việc``: the inferred axes are ``["Coding"]`` alone."""
    from poc.kaggle_worker import bench_importers as bi

    instance = {"instance_id": "x__1", "repo": "org/repo", "base_commit": "a" * 40,
                "problem_statement": "Sửa lỗi.", "patch": "diff --git a/tests/test_x.py b/tests/test_x.py\n"
                "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@\n+assert True\n",
                "test_patch": "diff --git a/tests/test_x.py b/tests/test_x.py\n"
                "--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@\n+assert True\n"}
    data = bi.swebench_to_task_data(instance, timeouts={"agent": 360, "test": 60},
                                    expected_files=[])
    assert data["axes"] == ["Coding"] and "expected_files" not in data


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


def test_create_bench_set_link_contract(site):  # noqa: F811 — the imported fixture, used as a parameter
    """Mounted contract (wave 3: the router is mounted in ``create_app``).

    A pasted link is downloaded by the back end itself; the test serves
    the same .zip from a local server (a stand-in for the github link
    the contract names — the real back end downloads over HTTP(S)).
    """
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
    """Kite run: overall = unweighted mean of the EIGHT axes, and a score
    exactly on a Dreyfus boundary belongs to the higher level.

    Axes 100/0/80/100/0/50/100/50 sum to 480 -> overall 60.0 -> level 4
    (Proficient), not level 3. The second run reuses the first as its
    cost baseline, so ``Chi phí`` is scored (50.0); the first run has no
    baseline yet, so its overall stays None.
    """
    from poc.kaggle_worker.cli import write_bench_criteria

    state = tmp_path / "state"
    v1_tasks = _kite_v1_tasks(tmp_path)
    out1 = state / "bench" / "run1"
    out1.mkdir(parents=True)
    first = write_bench_criteria(_kite_results(gpu_seconds=60.0), out1, state_dir=state,
                                 network={"mode": "offline", "hosts": []},
                                 gate_set="gate-v1", v1_tasks=v1_tasks)
    assert first["runs"][0]["axes"]["Chi phí"] is None
    assert first["runs"][0]["overall"] is None

    out2 = state / "bench" / "run2"
    out2.mkdir(parents=True)
    second = write_bench_criteria(_kite_results(gpu_seconds=120.0), out2, state_dir=state,
                                  network={"mode": "offline", "hosts": []},
                                  gate_set="gate-v1", v1_tasks=v1_tasks)
    record = second["runs"][0]
    assert set(record["axes"]) == set(bc.AXES)
    assert record["axes"] == {"Coding": 100.0, "Phân tích": 0.0, "Suy luận": 80.0,
                              "Tốc độ": 100.0, "Đúng việc": 0.0, "Chi phí": 50.0,
                              "Ổn định": 100.0, "Trí nhớ": 50.0}
    mean = sum(record["axes"].values()) / len(record["axes"])
    assert record["overall"] == mean == 60.0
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
        run = store.record_run("kite-gate-v1", "2026-11-29", "kaggle-han",
                               9, 12, run_id="run-round", axes=axes)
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
    and there is no overall and no level. Outcomes with no declared axes
    are skipped outright (``cli.write_bench_criteria`` continues before
    the run-level stability block), so even ``Ổn định`` stays ``None``.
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

    suspect = re.compile(r"(?i)(pct|percent|pass.?rate).*?(ax|axis)|ax.*?(pct|percent|pass.?rate)"
                         r"|from_.*pass.*ax|external.*to.*ax")
    found = [name for mod in (bc, bench_stats, bs, bench)
             for name in dir(mod) if suspect.search(name)]
    assert found == []

    bench_api = (ROOT / "web" / "src" / "pages" / "Bench.api.ts").read_text(encoding="utf-8")
    assert not suspect.search(bench_api)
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
    for text in ("Danh sách bench", "Lịch sử chạy bench", "Chạy bench"):
        assert text in bundle.text, text
