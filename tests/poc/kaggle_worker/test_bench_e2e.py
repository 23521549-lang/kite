"""End-to-end tests for the Bench page (/bench) in a real browser.

Covers demo-catalog §8 + gap-table §8 as built by lanes bench-vis (FE),
bench-be (router) and bench-db (store) in this worktree:

- page loads (HTTP 200, React mounts, no stuck loading) with 0 console /
  page errors;
- score card 69,8% + the 5-box Dreyfus selector (chuẩn thống nhất v2,
  Thuận duyệt 02/12/2026: the FE takes the level from the BE — the run
  stamp's level plus the GET /api/bench/levels table, even 20-point
  bands; 69,8% is level 4 "Thành thạo · Proficient", the old demo
  0/40/55/75/90 bands are gone);
- purple radar (#6c6ce5) enlarged to fill its card, with NO axis-bar
  table under it (Thuận, 03/12/2026: the "Năng lực theo 8 trục" card
  holds only the radar; the 8-axis list stays in the score card);
- bench list (3 built-in sets) + run history (seeded Kite run 17/24,
  70,8%, overall 69,8%, level 4) + official gate-v1 summary via
  GET /api/bench/runs (official only over gate-v1 runs, >= 3 runs);
- the Add-bench modal (file upload via the real file chooser + URL
  validation) and starting a run on the idle Kaggle worker.

Runs only when asked: KITE_WEB_PAGES=1 (same convention as
test_web_pages.py). KITE_PAGES_BROWSER=/path/to/chrome uses a browser of
your own instead of Playwright's (this lane: the real Puppeteer Chrome,
never ``playwright install chromium``).

Back end: the test_web.py fakes (no Kite, no gateway), served by uvicorn
on the first free port in 8811-8820. The seeded worker kaggle-han is
IDLE here (IdleGateway) so the Run buttons are enabled — the base
FakeGateway reports it busy. Only fake secrets are used (PASSWORD /
SECRET from test_web.py, worker token "w"*32).

BLOCKED (honest, not faked): running a bench on a REAL runner needs a
live gateway + a real Kaggle/RunPod worker; this VM has neither. The
run-start flow below only proves the UI calls POST /api/bench/sets/{id}/run
and FakeOps.bench_start accepts it — the run itself never executes on a
real worker. See test_run_bench_start_with_fake_ops.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")

ROOT = Path(__file__).resolve().parents[3]
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
# First free port in the lane's range (8811-8820); the fixture records the
# one actually used in the yielded dict ("port").
PORT_RANGE = range(8811, 8821)

# Demo numbers (demo-catalog §8): 8 axes, mean 558/8 = 69.75 -> 69,8%.
AXES = {
    "Coding": 70, "Phân tích": 66, "Suy luận": 63, "Tốc độ": 80,
    "Đúng việc": 65, "Chi phí": 90, "Ổn định": 64, "Trí nhớ": 60,
}
LEVEL_NAMES_VI = ("Mới bắt đầu", "Mới có kinh nghiệm", "Vững việc", "Thành thạo", "Chuyên gia")

SETTLE_SCRIPT = """(() => {
  let running = 0
  const fetch = window.fetch
  window.fetch = (...args) => { running++; return fetch(...args).finally(() => { running-- }) }
  window.__kiteQuietFrames = 0
  window.__kiteSettled = () => {
    window.__kiteQuietFrames = running === 0 && !document.querySelector('.kite-skel') ? window.__kiteQuietFrames + 1 : 0
    return window.__kiteQuietFrames >= 5
  }
})()"""


def seed_demo_run(state_dir: Path) -> None:
    """One finished Kite run with the demo's numbers, so the score card,
    the purple radar and the history rows render with real data."""
    run = state_dir / "bench" / "demo-2026-11-25"
    run.mkdir(parents=True, exist_ok=True)
    v1 = [{"id": f"kite-v1-{i:02d}", "passed": i < 17} for i in range(24)]
    results = {
        "label": "demo-2026-11-25",
        "started": "2026-11-25T10:00:00",
        "models": {"qwen3.6": {"v1": v1, "code": []}},
        "criteria": {
            "runs": [
                {
                    "criteria_version": "v2",
                    "gate_set": "gate-v1",
                    "system_config": {"model": "qwen3.6", "worker": "kaggle-han"},
                    "overall": 69.8,
                    "overall_axes": 8,
                    # BE v2 stamp: 69,8 -> level 4 (even 20-point bands).
                    "level": {"level": 4, "name_en": "Proficient",
                              "name_vi": "Thành thạo", "range": [60, 80]},
                    "axes": AXES,
                    # Pass ratios matching AXES (70=7/10, 66=33/50, ...).
                    "axes_counts": {
                        "Coding": {"passed": 7, "total": 10},
                        "Phân tích": {"passed": 33, "total": 50},
                        "Suy luận": {"passed": 63, "total": 100},
                        "Tốc độ": {"passed": 8, "total": 10},
                        "Đúng việc": {"passed": 13, "total": 20},
                        "Chi phí": {"passed": 9, "total": 10},
                        "Ổn định": {"passed": 16, "total": 25},
                        "Trí nhớ": {"passed": 6, "total": 10},
                    },
                    "axes_status": {axis: "ok" for axis in AXES},
                }
            ]
        },
    }
    (run / "results.json").write_text(json.dumps(results), encoding="utf-8")


@pytest.fixture
def bench_server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    # NOTE: function-scoped on purpose (same as test_web_pages.py): the
    # app refuses a reused TOTP code (security.py verify_totp: a code at or
    # before last_counter is spent), and the fake clock is fixed at NOW, so
    # the same code is computed for every login. A shared server/DB would
    # let only the FIRST login through and every later test would time out
    # waiting for the nav on the login page. A fresh DB per test keeps each
    # login the first use of the code.
    tmp_path = tmp_path

    class IdleGateway(FakeGateway):
        """Same fake gateway, but kaggle-han is IDLE (not busy) so the
        page's Run buttons are enabled and the run-start flow is clickable.
        Everything else (token, status shape) is the base fake's."""

        async def __call__(self, method, path, body):
            result = await super().__call__(method, path, body)
            if path == "/status":
                result = dict(result)
                result["workers"] = [
                    {**w, "busy": False, "running": 0} for w in result["workers"]
                ]
                result["running_jobs"] = 0
            return result

    seed_demo_run(tmp_path)
    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm run build"
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=IdleGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist)
    port = None
    web = None
    thread = None
    # Try the ports in order; starting uvicorn is racy against the other
    # lanes sharing 8811-8820 (a probe-bind can succeed and the real bind
    # still lose the port to a lane starting in between), so a bind
    # failure on one port retries the next instead of failing the test.
    for candidate in PORT_RANGE:
        candidate_web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1",
                                                       port=candidate, log_level="warning"))
        candidate_thread = threading.Thread(target=candidate_web.run, daemon=True)
        candidate_thread.start()
        deadline = time.monotonic() + 8
        while not candidate_web.started:
            if not candidate_thread.is_alive() or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if candidate_web.started:
            web, thread, port = candidate_web, candidate_thread, candidate
            break
        candidate_web.should_exit = True
        candidate_thread.join(5)
    assert web is not None and port is not None, "no free port in 8811-8820 for the bench e2e server"
    print(f"\n[bench-e2e] serving {ROOT} on http://127.0.0.1:{port}")
    yield {"url": f"http://127.0.0.1:{port}", "port": port,
           "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD,
           "state_dir": tmp_path}
    web.should_exit = True
    thread.join(10)


@pytest.fixture
def bench_page(bench_server):
    """A logged-in browser page on /bench, with console/page errors
    collected. Each test gets a fresh page (same server); the error list
    is asserted empty at the end of the test that owns it."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER", CHROME)
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            # A status error of the fake back end (a route it does not fake)
            # is the browser's console line "Failed to load resource": not
            # the page's fault. Any other console error is.
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            response = page.goto(bench_server["url"] + "/", timeout=60_000)
            assert response is not None and response.status == 200, "login page did not return HTTP 200"
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(bench_server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(bench_server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=60_000)
            response = page.goto(bench_server["url"] + "/bench", timeout=60_000)
            assert response is not None and response.status == 200, "/bench did not return HTTP 200"
            page.wait_for_url(bench_server["url"] + "/bench")
            page.evaluate("window.__kiteQuietFrames = 0")
            # 30s settle budget: under parallel-lane load the dev server +
            # headless Chrome can take much longer than 15s to go quiet.
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
            yield {"page": page, "errors": errors, "server": bench_server}
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def _main_text(bench_page) -> str:
    return bench_page["page"].locator("main").inner_text(timeout=5_000)


def test_bench_loads_without_js_errors(bench_page):
    """Load: HTTP 200 (asserted in the fixture), React mounted, the page
    is not stuck on a loading state, 0 console/page errors (fixture)."""
    bench_page["page"].get_by_text("69,8%").first.wait_for(timeout=30_000)
    text = _main_text(bench_page)
    assert text.strip(), "/bench shows nothing"
    assert "Bench" in text
    assert "Năng lực theo 8 trục" in text
    assert "Điểm tổng & cấp độ" in text
    assert "Danh sách bench" in text
    assert "Lịch sử chạy bench" in text
    # Not stuck loading: no Loading spinner text left once settled.
    assert "Đang tải" not in text


def test_score_card_and_dreyfus_five_boxes(bench_page):
    """Chuẩn v2: score card 69,8% + chip 'Thành thạo · Proficient' (the
    BE level for 69,8) + 5 Dreyfus boxes in one row, the selected one
    (level 4) marked data-selected=true."""
    page = bench_page["page"]
    page.get_by_text("69,8%").first.wait_for(timeout=30_000)
    text = _main_text(bench_page)
    assert "69,8%" in text
    assert "Thành thạo · Proficient" in text
    for name in LEVEL_NAMES_VI:
        assert name in text, f"Dreyfus box {name!r} missing"
    boxes = page.locator(".bench-level-box")
    assert boxes.count() == 5, f"expected 5 Dreyfus boxes, got {boxes.count()}"
    selected = page.locator(".bench-level-box[data-selected='true']")
    assert selected.count() == 1, "exactly one Dreyfus box must be selected"
    assert "Thành thạo" in selected.first.inner_text()
    # The 8-axis list in the score card (dot + name + %).
    for axis, pct in AXES.items():
        assert f"{pct}%" in text, f"axis {axis} value {pct}% missing"


def test_set_task_list_shows_primary_axis(bench_page):
    """Chuẩn v2: a set's task list shows each task's primary axis. The
    Kite set lists the 24 lead scenarios with their BE-assigned axis
    (L01 -> Đúng việc, L24 -> Trí nhớ)."""
    page = bench_page["page"]
    kite_item = page.locator(".bench-set-item", has_text="Nội bộ Kite").first
    kite_item.get_by_role("button", name="Danh sách task").click()
    task_list = kite_item.locator(".bench-task-list")
    task_list.wait_for(timeout=15_000)
    text = task_list.inner_text()
    assert "L01" in text and "Đúng việc" in text
    assert "L24" in text and "Trí nhớ" in text
    chips = task_list.locator(".bench-axis-chip")
    assert chips.count() >= 24, f"expected an axis chip per task, got {chips.count()}"


def test_task_list_shows_import_skipped_task_with_reason(bench_page):
    """V5-7: a set imported with one valid task and one task the
    importer skips (axis Tốc độ without par_seconds) reports
    loaded=1 / file=2, and after a full page reload its task list
    still shows the skipped task with the invalid chip and the BE
    reason — the import report alone (shown right after an in-UI add)
    is not the only place the broken task exists."""
    page = bench_page["page"]
    payload = json.dumps([
        {"id": "e2e-ok-task", "goal": "Trả lời ngắn gọn: 2 + 2 bằng mấy?",
         "kind": "scenario", "language": "vi", "axis": "Coding",
         "difficulty": "dễ", "timeouts": {"agent": 600, "test": 300},
         "environment": {},
         "scenario": {"prompt": "Trả lời ngắn gọn: 2 + 2 bằng mấy?", "expect": []}},
        {"id": "e2e-broken-speed", "goal": "Bài hỏng: trục Tốc độ thiếu par_seconds.",
         "kind": "scenario", "language": "vi", "axis": "Tốc độ",
         "difficulty": "dễ", "timeouts": {"agent": 600, "test": 300},
         "environment": {},
         "scenario": {"prompt": "Bài hỏng: trục Tốc độ thiếu par_seconds.", "expect": []}},
    ])
    added = page.evaluate("""async (payload) => {
      const me = await (await fetch('/api/auth/me')).json()
      const form = new FormData()
      form.append('file', new Blob([payload], {type: 'application/json'}), 'e2e-skipped.json')
      form.append('name', 'e2e-skipped-merge')
      const res = await fetch('/api/bench/sets',
        {method: 'POST', headers: {'X-CSRF-Token': me.csrf}, body: form})
      return {status: res.status, body: await res.json().catch(() => null)}
    }""", payload)
    assert added["status"] == 201, f"POST /api/bench/sets failed: {added}"
    body = added["body"]
    assert body["task_count_loaded"] == 1 and body["source_total"] == 2, body
    assert len(body["skipped"]) == 1 and "par_seconds" in body["skipped"][0]["reason"], body

    # Full reload: only what the BE persists may show (no import report).
    page.goto(bench_page["server"]["url"] + "/bench", timeout=60_000)
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    item = page.locator(".bench-set-item", has_text="e2e-skipped-merge").first
    item.wait_for(timeout=15_000)
    assert "1 task chạy được (trong file nhập 2 task)" in item.inner_text()
    item.get_by_role("button", name="Danh sách task").click()
    task_list = item.locator(".bench-task-list")
    task_list.wait_for(timeout=15_000)
    text = task_list.inner_text()
    assert "e2e-ok-task" in text
    assert "e2e-broken-speed" in text, "skipped task vanished from the task list after reload"
    assert "chưa hợp lệ — không chạy được" in text
    assert "par_seconds" in text
    assert task_list.locator(".bench-axis-chip[data-invalid='true']").count() == 1


def test_radar_is_purple_enlarged_and_no_axis_bars(bench_page):
    """Thuận, 03/12/2026 (Điểm 3): the "Năng lực theo 8 trục" card holds
    ONLY the radar — the 8 progress bars under it are gone — and the
    radar is enlarged to fill the freed space (old fixed 320px; the
    drawing now spans the card's full content height, ~453px at the
    1440px test viewport) while the card keeps its outer size (the two
    top cards stay equal height). The score card keeps its 8-axis list.
    The series stays purple #6c6ce5 (demo §8 / gap 8.7)."""
    page = bench_page["page"]
    # Wait for the seeded run's data to land (the settle check can pass
    # before React mounts / the first fetch resolves under load).
    page.locator('main svg path[fill="#6c6ce5"]').first.wait_for(timeout=30_000)
    assert page.locator("main svg").count() >= 1, "no radar SVG on the page"
    purple = page.locator('main svg path[fill="#6c6ce5"]')
    assert purple.count() >= 1, "radar has no #6c6ce5 series polygon"
    # No axis-bar table anywhere (the removed SimpleGrid bars).
    assert page.locator(".bench-axis-fill").count() == 0, "axis bars are back in the radar card"
    assert page.locator(".bench-axis-track").count() == 0, "axis bar tracks are back in the radar card"
    sizes = page.evaluate("""() => {
      const cards = [...document.querySelectorAll('.bench-top-grid .bench-card')]
      const svg = cards[0].querySelector('svg')
      const r = (el) => { const b = el.getBoundingClientRect(); return {w: b.width, h: b.height} }
      return {radarCard: r(cards[0]), scoreCard: r(cards[1]), svg: r(svg),
              wrap: r(cards[0].querySelector('.bench-radar-wrap'))}
    }""")
    # Enlarged: the SVG box fills the wrap and is well above the old
    # fixed 320px (drawing is square via preserveAspectRatio=meet, so
    # the box height is the drawing size when width >= height).
    assert sizes["svg"]["h"] > 400, f"radar not enlarged: svg box {sizes['svg']}"
    assert abs(sizes["svg"]["h"] - sizes["wrap"]["h"]) <= 2, "radar does not fill its wrap"
    assert sizes["svg"]["w"] <= sizes["radarCard"]["w"], "radar overflows its card"
    # Outer size kept: both top cards share the grid row height.
    assert abs(sizes["radarCard"]["h"] - sizes["scoreCard"]["h"]) <= 2, (
        f"top cards misaligned: {sizes['radarCard']} vs {sizes['scoreCard']}")
    # The score card still lists all 8 axes (dot + %).
    score_card = page.locator(".bench-top-grid .bench-card").nth(1)
    assert score_card.locator(".bench-axis-dot").count() == 8
    assert score_card.locator(".bench-axis-value").count() == 8
    # The card header names the series the radar shows (demo: qwen3.6 · GPU Kaggle).
    assert "qwen3.6 · GPU Kaggle" in _main_text(bench_page)


RADAR_DOM_JS = """() => {
  const path = document.querySelector('main svg path[fill="#6c6ce5"]')
  if (!path) return null
  const svg = path.closest('svg')
  const vb = svg.viewBox.baseVal
  const circles = [...svg.querySelectorAll('circle')].map(c => ({
    cx: +c.getAttribute('cx'), cy: +c.getAttribute('cy'),
    r: +c.getAttribute('r'), fill: c.getAttribute('fill'),
    fillOpacity: c.getAttribute('fill-opacity'),
  }))
  const verts = path.getAttribute('d').replace(/^M/, '').replace(/ Z$/, '')
    .split(' L').map(p => p.split(',').map(Number))
  const labels = [...svg.querySelectorAll('text')].map(t => t.textContent)
  return { cx: vb.width / 2, cy: vb.height / 2, circles, verts, labels }
}"""


def test_radar_null_axis_has_no_dot_real_zero_keeps_center_dot(bench_server):
    """Chuẩn v2 / lane b5-radar: an axis without enough data (null) draws
    NO dot on the radar — a center dot would read as a real 0 — while a
    measured 0 keeps its dot at the center. Seed: On dinh = real 0
    (0/20, ok), Tri nho = null (2/2, insufficient), overall 61,9 over
    7 axes. The polygon joins across the null axis (7 vertices) and its
    only center vertex/dot is the real 0."""
    import os as _os

    from playwright.sync_api import sync_playwright

    # Rewrite the seeded run BEFORE the first page load.
    results_path = bench_server["state_dir"] / "bench" / "demo-2026-11-25" / "results.json"
    results = json.loads(results_path.read_text(encoding="utf-8"))
    run = results["criteria"]["runs"][0]
    run["axes"] = {
        "Coding": 90.0, "Phân tích": 70.0, "Suy luận": 66.7, "Tốc độ": 80.0,
        "Đúng việc": 60.0, "Chi phí": 66.7, "Ổn định": 0.0, "Trí nhớ": None,
    }
    run["axes_counts"] = {
        "Coding": {"passed": 9, "total": 10},
        "Phân tích": {"passed": 7, "total": 10},
        "Suy luận": {"passed": 2, "total": 3},
        "Tốc độ": {"passed": 4, "total": 5},
        "Đúng việc": {"passed": 3, "total": 5},
        "Chi phí": {"passed": 2, "total": 3},
        "Ổn định": {"passed": 0, "total": 20},
        "Trí nhớ": {"passed": 2, "total": 2},
    }
    run["axes_status"] = {
        axis: ("insufficient" if axis == "Trí nhớ" else "ok") for axis in run["axes"]
    }
    run["overall"] = 61.9
    run["overall_axes"] = 7
    results_path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=_os.environ.get("KITE_PAGES_BROWSER", CHROME),
            args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            response = page.goto(bench_server["url"] + "/", timeout=60_000)
            assert response is not None and response.status == 200
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(bench_server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(bench_server["code"], delay=80)
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=60_000)
            response = page.goto(bench_server["url"] + "/bench", timeout=60_000)
            assert response is not None and response.status == 200
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
            page.get_by_text("Trục chưa đủ dữ liệu không có điểm trên radar: Trí nhớ").wait_for(timeout=30_000)

            text = page.locator("main").inner_text(timeout=5_000)
            assert "Trục chưa đủ dữ liệu không có điểm trên radar: Trí nhớ" in text
            # Axis values now live only in the score card (the radar
            # card's bar table was removed 03/12/2026); scope to it.
            score_values = page.locator(".bench-top-grid .bench-card").nth(1).locator(".bench-axis-value")
            assert score_values.count() == 8
            assert score_values.nth(6).inner_text() == "0%"
            # The insufficient axis reads as missing data with its task
            # count (never 0%), and the overall names its N/8 basis.
            assert score_values.nth(7).inner_text() == (
                "Chưa đủ dữ liệu (2/3 task)")
            assert "Trung bình trên 7/8 trục có dữ liệu" in text
            assert "Tổng 61,9% (trên 7/8 trục)" in text

            radar = page.evaluate(RADAR_DOM_JS)
            assert radar is not None, "radar SVG not found"
            cx, cy = radar["cx"], radar["cy"]
            circles = radar["circles"]
            assert len(circles) == 7, f"expected 7 dots (7 scored axes), got {len(circles)}"
            assert all(c["r"] == 3 and c["fill"] == "#6c6ce5" for c in circles), circles
            center = [c for c in circles
                      if abs(c["cx"] - cx) < 0.01 and abs(c["cy"] - cy) < 0.01]
            assert len(center) == 1, f"exactly one center dot (the real 0), got {len(center)}"
            assert not [c for c in circles if c["r"] == 2.5 or c["fillOpacity"]], \
                "old null-axis center dot is back"
            verts = radar["verts"]
            assert len(verts) == 7, f"polygon must join across the null axis, got {len(verts)} vertices"
            center_verts = [v for v in verts if abs(v[0] - cx) < 0.01 and abs(v[1] - cy) < 0.01]
            assert len(center_verts) == 1, "only the real-0 axis may touch the center"
            assert len(radar["labels"]) == 8 and "Trí nhớ" in radar["labels"]
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_radar_empty_state_without_any_run(bench_server):
    """Điểm 3 / empty state: with no bench run at all, the radar card
    shows the empty 8-axis grid plus the "Chưa có điểm trục để vẽ
    radar." note, no series polygon, no axis bars, and the layout
    holds (top cards equal height, enlarged radar area)."""
    import os as _os
    import shutil

    from playwright.sync_api import sync_playwright

    # Remove the seeded run BEFORE the first page load: no Kite run.
    shutil.rmtree(bench_server["state_dir"] / "bench" / "demo-2026-11-25")

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=_os.environ.get("KITE_PAGES_BROWSER", CHROME),
            args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            response = page.goto(bench_server["url"] + "/", timeout=60_000)
            assert response is not None and response.status == 200
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(bench_server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(bench_server["code"], delay=80)
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=60_000)
            response = page.goto(bench_server["url"] + "/bench", timeout=60_000)
            assert response is not None and response.status == 200
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
            page.get_by_text("Chưa có điểm trục để vẽ radar.").first.wait_for(timeout=30_000)

            radar_card = page.locator(".bench-top-grid .bench-card").first
            card_text = radar_card.inner_text()
            assert "Năng lực theo 8 trục" in card_text
            assert "Chưa có điểm trục để vẽ radar." in card_text
            # Empty grid: SVG with 8 labels, no purple series, no bars.
            assert radar_card.locator("svg").count() == 1
            assert radar_card.locator('svg path[fill="#6c6ce5"]').count() == 0
            assert radar_card.locator("svg text").count() == 8
            assert page.locator(".bench-axis-fill").count() == 0
            sizes = page.evaluate("""() => {
              const cards = [...document.querySelectorAll('.bench-top-grid .bench-card')]
              const svg = cards[0].querySelector('svg')
              const r = (el) => { const b = el.getBoundingClientRect(); return {w: b.width, h: b.height} }
              return {radarCard: r(cards[0]), scoreCard: r(cards[1]), svg: r(svg)}
            }""")
            assert sizes["svg"]["h"] > 400, f"empty radar not enlarged: {sizes['svg']}"
            assert abs(sizes["radarCard"]["h"] - sizes["scoreCard"]["h"]) <= 2
            # Score card keeps its list and shows its OWN empty wording
            # (bench.score.empty) — the radar's sentence must not repeat
            # on the same screen (locked by
            # test_score_card_empty_wording_is_not_the_radar_wording).
            score_card = page.locator(".bench-top-grid .bench-card").nth(1)
            assert "Chưa có điểm tổng — chạy bench để đo." in score_card.inner_text()
            assert "Chưa có điểm trục để vẽ radar." not in score_card.inner_text()
            assert score_card.locator(".bench-axis-dot").count() == 8
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_radar_fills_card_on_mobile(bench_page):
    """Điểm 3 / mobile (390x844): the enlarged radar fills the card
    width as a square, labels stay inside, no horizontal overflow,
    and there are no axis bars."""
    page = bench_page["page"]
    page.locator('main svg path[fill="#6c6ce5"]').first.wait_for(timeout=30_000)
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(600)
    sizes = page.evaluate("""() => {
      const card = document.querySelector('.bench-top-grid .bench-card')
      const svg = card.querySelector('svg')
      const r = (el) => { const b = el.getBoundingClientRect(); return {w: b.width, h: b.height} }
      const cs = getComputedStyle(card)
      return {card: r(card), svg: r(svg),
              innerW: card.getBoundingClientRect().width
                - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight),
              labels: svg.querySelectorAll('text').length,
              scrollW: document.documentElement.scrollWidth,
              viewW: window.innerWidth}
    }""")
    assert sizes["labels"] == 8
    assert abs(sizes["svg"]["w"] - sizes["innerW"]) <= 2, f"radar does not fill card width: {sizes}"
    assert abs(sizes["svg"]["w"] - sizes["svg"]["h"]) <= 2, f"mobile radar not square: {sizes['svg']}"
    assert sizes["scrollW"] <= sizes["viewW"] + 1, "horizontal overflow on mobile"
    assert page.locator(".bench-axis-fill").count() == 0


def test_bench_list_and_history(bench_page):
    """Demo §8 / gaps 8.4 + 8.6: 3 built-in sets with kind chips, a Run
    button each, and the seeded run's history entry with all three lines
    (result / Kite benchmark / the 8 %s)."""
    page = bench_page["page"]
    page.get_by_text("69,8%").first.wait_for(timeout=30_000)
    text = _main_text(bench_page)
    assert "3 bench" in text
    assert "Nội bộ Kite" in text
    assert "Bộ đề bên ngoài" in text
    assert "Đo đủ 8 tiêu chí (%)" in text
    assert "Chỉ ghi % task đúng" in text
    run_buttons = page.get_by_role("button", name="Chạy bench")
    assert run_buttons.count() >= 3, "expected a Run button per set"
    # Seeded run: 17/24, 70,8%, overall 69,8%, level 4, 8 axes.
    assert "Kết quả: 17/24 task đúng · đạt 70,8%" in text
    assert "Điểm chuẩn Kite: Tổng 69,8% · Thành thạo · Proficient" in text
    assert "kaggle-han · qwen3.6 · GPU Kaggle" in text


def test_refresh_buttons_reload_one_card_each(bench_page, tmp_path):
    """C5 + E3 (loop-fix 01/12/2026): each card has its own "Tải lại"
    button (same shell language as the Knowledge page). Clicking the
    list button issues a fresh GET /api/bench/sets and NO GET
    /api/bench/runs; clicking the history button issues a fresh GET
    /api/bench/runs and NO GET /api/bench/sets — neither reloads the
    whole page. Data really updates: a set added behind the page's back
    (POST /api/bench/sets from the page's own fetch, bypassing React)
    only appears after the list refresh (3 -> 4 bench), and a run folder
    dropped into the state dir only appears after the history refresh.

    The page also auto-reloads both endpoints every 30s (useLoad
    interval); that poll fetches sets+runs together, so a request to the
    other endpoint only counts as a cross-call when NO request to this
    card's endpoint arrived within 300 ms before it."""
    import time as _time

    page = bench_page["page"]
    server = bench_page["server"]
    events: list[tuple[str, float]] = []

    def _on_request(request):
        url = request.url
        if "/api/bench/sets" in url and request.method == "GET":
            events.append(("sets", _time.monotonic()))
        elif "/api/bench/runs" in url and request.method == "GET":
            events.append(("runs", _time.monotonic()))

    page.on("request", _on_request)

    def _lone_other_since(mark: float, target: str) -> int:
        other = "runs" if target == "sets" else "sets"
        lone = 0
        for kind, at in events:
            if kind != other or at < mark:
                continue
            # The 30s auto-poll issues both endpoints together; a request
            # to the other endpoint right after one to this card's
            # endpoint is the poll, not a cross-call from the refresh.
            if not any(k == target and 0 <= at - t <= 0.3 for k, t in events):
                lone += 1
        return lone

    def _count_since(mark: float, target: str) -> int:
        return sum(1 for kind, at in events if kind == target and at >= mark)

    page.get_by_text("69,8%").first.wait_for(timeout=30_000)
    list_btn = page.get_by_role("button", name="Tải lại danh sách bench")
    hist_btn = page.get_by_role("button", name="Tải lại lịch sử chạy bench")
    assert list_btn.count() == 1, "list card has no refresh button"
    assert hist_btn.count() == 1, "history card has no refresh button"
    assert "Tải lại" in list_btn.inner_text()
    assert "Tải lại" in hist_btn.inner_text()

    # 1. List refresh: fresh GET /api/bench/sets, no lone GET /api/bench/runs.
    mark = _time.monotonic()
    with page.expect_response(
            lambda r: "/api/bench/sets" in r.url and r.request.method == "GET",
            timeout=10_000) as resp_info:
        list_btn.click()
    assert resp_info.value.status == 200
    page.wait_for_timeout(1500)
    assert _count_since(mark, "sets") >= 1, "list refresh issued no GET /api/bench/sets"
    assert _lone_other_since(mark, "sets") == 0, "list refresh also fetched /api/bench/runs"
    assert "3 bench" in _main_text(bench_page)

    # 2. Add a 4th set behind the page's back (API call from the page's
    # own fetch, so React state is untouched), then refresh the list:
    # the new set must appear (3 -> 4 bench) without a full reload.
    t_post = _time.monotonic()
    added = page.evaluate("""async () => {
      const me = await (await fetch('/api/auth/me')).json()
      const form = new FormData()
      form.append('file', new Blob(
        ['## refresh-task-01\\nKiem tra nut tai lai danh sach.\\n'], {type: 'text/markdown'}), 'bench-moi-refresh.md')
      form.append('name', 'bench-moi-refresh')
      const res = await fetch('/api/bench/sets',
        {method: 'POST', headers: {'X-CSRF-Token': me.csrf}, body: form})
      return {status: res.status, body: await res.json().catch(() => null)}
    }""")
    assert added["status"] == 201, f"POST /api/bench/sets failed: {added}"
    # Normally the new set is invisible until the refresh below. The 30s
    # auto-poll may legitimately pull it in first — that is only
    # acceptable when a poll GET /api/bench/sets actually fired after
    # the POST; anything else would be an unexplained leak.
    if "4 bench" in _main_text(bench_page):
        assert _count_since(t_post, "sets") >= 1, "new set leaked into the list with no GET /api/bench/sets"
    mark = _time.monotonic()
    with page.expect_response(
            lambda r: "/api/bench/sets" in r.url and r.request.method == "GET",
            timeout=10_000):
        list_btn.click()
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    assert _lone_other_since(mark, "sets") == 0, "list refresh also fetched /api/bench/runs"
    text = _main_text(bench_page)
    assert "4 bench" in text, "list refresh did not pick up the new set"
    assert "bench-moi-refresh" in text

    # 3. History refresh: drop a second run folder into the state dir
    # (same shape as seed_demo_run), then refresh history — the new
    # entry appears, and no lone GET /api/bench/sets is issued.
    t_seed = _time.monotonic()
    run2 = server["state_dir"] / "bench" / "demo-2026-11-26"
    run2.mkdir(parents=True, exist_ok=True)
    v1 = [{"id": f"kite-v1-{i:02d}", "passed": i < 16} for i in range(24)]
    (run2 / "results.json").write_text(json.dumps({
        "label": "demo-2026-11-26",
        "started": "2026-11-26T10:00:00",
        "models": {"qwen3.6": {"v1": v1, "code": []}},
        "criteria": {"runs": [{
            "system_config": {"model": "qwen3.6", "worker": "kaggle-han"},
            "overall": 60.0,
            "level": {"level": 3},
            "axes": {axis: 60 for axis in AXES},
        }]},
    }), encoding="utf-8")
    # Same poll caveat as step 2: the new run may legitimately appear
    # early only if a poll GET /api/bench/runs fired after the seed.
    if "16/24 task đúng" in _main_text(bench_page):
        assert _count_since(t_seed, "runs") >= 1, "new run leaked into history with no GET /api/bench/runs"
    mark = _time.monotonic()
    with page.expect_response(
            lambda r: "/api/bench/runs" in r.url and r.request.method == "GET",
            timeout=10_000) as resp_info:
        hist_btn.click()
    assert resp_info.value.status == 200
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    assert _count_since(mark, "runs") >= 1, "history refresh issued no GET /api/bench/runs"
    assert _lone_other_since(mark, "runs") == 0, "history refresh also fetched /api/bench/sets"
    text = _main_text(bench_page)
    assert "16/24 task đúng" in text, "history refresh did not pick up the new run"
    assert "17/24 task đúng" in text, "seeded run disappeared after history refresh"


def test_levels_and_official_gate_from_the_api(bench_page):
    """The 5 Dreyfus levels come from GET /api/bench/levels (BE lane),
    and GET /api/bench/runs reports the official gate-v1 summary: only
    gate-v1 runs count, and official needs >= 3 runs — with the single
    seeded run, official is false with runs == 1."""
    page = bench_page["page"]
    levels = page.evaluate("async () => (await fetch('/api/bench/levels')).json()")
    assert levels["criteria_version"] == "v2"
    assert levels["min_tasks_per_axis"] == 3
    assert [level["number"] for level in levels["levels"]] == [1, 2, 3, 4, 5]
    assert [(level["low"], level["high"]) for level in levels["levels"]] == [
        (0, 20), (20, 40), (40, 60), (60, 80), (80, 100)]
    runs = page.evaluate("async () => (await fetch('/api/bench/runs')).json()")
    assert len(runs["runs"]) == 1
    assert runs["official"]["runs"] == 1
    assert runs["official"]["official"] is False


def test_add_bench_modal_opens_and_validates_url(bench_page):
    """Demo §8 / gap 8.5: the header button opens the Add-bench modal
    (segmented file/link, dashed dropzone, footer Hủy + 'Thêm vào danh
    sách bench'); a malformed link is rejected in the modal."""
    page = bench_page["page"]
    page.get_by_role("button", name="+ Thêm bench mới").click()
    # The Mantine Modal root stays in the DOM (hidden) while closed, so
    # wait for the visible dialog itself, not the root element.
    modal = page.get_by_role("dialog", name="Thêm bench mới")
    modal.wait_for(timeout=10_000)
    modal_text = modal.inner_text()
    assert "Thêm bench mới" in modal_text
    assert "Tải file từ máy" in modal_text
    assert "Dán link bên ngoài" in modal_text
    assert ".zip, .json, .md" in modal_text
    assert "Thêm vào danh sách bench" in modal_text
    assert "Hủy" in modal_text
    page.get_by_text("Dán link bên ngoài", exact=True).click()
    page.locator('input[placeholder*="github.com"]').fill("not a url")
    page.get_by_role("button", name="Thêm vào danh sách bench").click()
    page.get_by_text("Link chưa đúng dạng URL.").wait_for(timeout=5_000)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)


def test_add_bench_from_md_file(bench_page, tmp_path):
    """Add-bench via a real .md file through the file chooser: the modal
    auto-detects the file, the submit adds the set, and the list grows
    from 3 to 4 bench. (Each test gets a fresh server, so this mutation
    does not leak into the other tests.)"""
    page = bench_page["page"]
    suite = tmp_path / "bench-e2e-moi.md"
    suite.write_text(
        "## e2e-task-01\nSửa lỗi giỏ hàng Safari: kiểm tra localStorage khi chuyển tab.\n"
        "\n## e2e-task-02\nThêm idempotency cho checkout theo userId.\n",
        encoding="utf-8")
    page.get_by_role("button", name="+ Thêm bench mới").click()
    page.get_by_role("dialog", name="Thêm bench mới").wait_for(timeout=10_000)
    with page.expect_file_chooser() as chooser_info:
        page.locator(".bench-dropzone").click()
    chooser_info.value.set_files(str(suite))
    # "Tự nhận:" with the colon: the static note below ("... số task tự
    # nhận từ file ...") also contains "tự nhận", so the bare word matches
    # two elements and Playwright's strict mode refuses it.
    page.get_by_text("Tự nhận:", exact=False).wait_for(timeout=10_000)
    assert "bench-e2e-moi" in page.get_by_role("dialog", name="Thêm bench mới").inner_text()
    page.get_by_role("button", name="Thêm vào danh sách bench").click()
    page.get_by_text("Đã thêm bench-e2e-moi (2 task chạy được)").wait_for(timeout=15_000)
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    text = _main_text(bench_page)
    assert "4 bench" in text
    assert "bench-e2e-moi" in text


def test_add_bench_axis_selector_conditional_fields(bench_page):
    """Chuẩn v2 import declaration: the modal's primary-axis selector
    shows exactly the chosen axis's required field, blocks submit while
    that field is missing/invalid, and treats expected_files as an
    optional override (no error, submit unblocked by it)."""
    page = bench_page["page"]
    page.get_by_role("button", name="+ Thêm bench mới").click()
    modal = page.get_by_role("dialog", name="Thêm bench mới")
    modal.wait_for(timeout=10_000)
    assert "Trục chính của các bài nhập vào" in modal.inner_text()
    submit = modal.get_by_role("button", name="Thêm vào danh sách bench")

    def choose(axis: str) -> None:
        modal.get_by_role("combobox").first.click()
        page.get_by_role("option", name=axis, exact=True).click()

    # Tốc độ: par field + inline error + submit blocked until a
    # positive par is typed.
    choose("Tốc độ")
    modal.get_by_text("Par (giây)").wait_for(timeout=5_000)
    assert "Trục Tốc độ cần par là số giây dương." in modal.inner_text()
    assert submit.is_disabled()
    modal.get_by_label("Par (giây)").fill("90")
    page.wait_for_function(
        "() => !document.body.innerText.includes('Trục Tốc độ cần par')",
        timeout=5_000)
    # Chi phí: both budget fields; either positive budget clears it.
    choose("Chi phí")
    modal.get_by_text("Phút GPU", exact=True).wait_for(timeout=5_000)
    assert "Ngân sách" in modal.inner_text()
    assert "Trục Chi phí cần một ngân sách dương (phút GPU hoặc USD)." in modal.inner_text()
    modal.get_by_label("USD", exact=True).fill("0.5")
    page.wait_for_function(
        "() => !document.body.innerText.includes('Trục Chi phí cần')",
        timeout=5_000)
    # Trí nhớ: lesson_ref field with its error while empty.
    choose("Trí nhớ")
    modal.get_by_text("Bài học tham chiếu (lesson_ref)").wait_for(timeout=5_000)
    assert "Trục Trí nhớ cần bài học tham chiếu." in modal.inner_text()
    # Phân tích: expected_files is optional (R7) — hint shown, no error.
    choose("Phân tích")
    modal.get_by_text("để trống = suy từ gold patch", exact=False).wait_for(timeout=5_000)
    modal_text = modal.inner_text()
    assert "cần bài học tham chiếu" not in modal_text
    assert "cần par là số giây dương" not in modal_text
    page.keyboard.press("Escape")


def test_external_run_shows_external_label_and_source(bench_server):
    """A Terminal-Bench run in history carries the 'Kết quả ngoài' chip
    and its source line, percent only — no Kite benchmark line, no axes
    (chuẩn v2: external results are never converted to the 8 axes)."""
    import os as _os

    from playwright.sync_api import sync_playwright

    from poc.kaggle_worker import bench_importers as bi

    state_dir = bench_server["state_dir"]
    assert bi.import_terminal_bench(
        ROOT / "tests" / "poc" / "kaggle_worker" / "fixtures" / "bench" / "tb-hello",
        state_dir / "bench-tasks").ok
    run = state_dir / "bench" / "run-tb-ext"
    run.mkdir(parents=True)
    (run / "results.json").write_text(json.dumps({
        "label": "run-tb-ext", "started": "2026-11-26T09:00:00",
        "models": {"qwen3.6": {"v1": [{"id": "tb-hello", "passed": True}]}},
    }), encoding="utf-8")

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=_os.environ.get("KITE_PAGES_BROWSER", CHROME),
            args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            response = page.goto(bench_server["url"] + "/", timeout=60_000)
            assert response is not None and response.status == 200
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(bench_server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(bench_server["code"], delay=80)
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=60_000)
            response = page.goto(bench_server["url"] + "/bench", timeout=60_000)
            assert response is not None and response.status == 200
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)

            entry = page.locator(".bench-history-entry", has_text="Kết quả ngoài").first
            entry.wait_for(timeout=10_000)
            entry_text = entry.inner_text()
            assert "Kết quả: 1/1 task đúng · đạt 100%" in entry_text
            assert "Nguồn: github.com/laude-institute/terminal-bench" in entry_text
            assert "Điểm chuẩn Kite" not in entry_text
            # Exactly one external chip on the page (the Kite run has none).
            assert page.locator(".bench-axis-chip", has_text="Kết quả ngoài").count() == 1
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_pending_swe_checkout_from_the_page(bench_page):
    """R11 in the browser: a SWE set imported without a checkout shows
    its stored axis declaration and a Checkout control; completing it
    with a real checkout path imports the task under the declared axis
    (Suy luận) and the set leaves the pending state."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)

    page = bench_page["page"]
    server = bench_page["server"]
    swe_src = server["state_dir"] / "swe-src"
    swe_src.mkdir()
    repo, sha = make_sample_checkout(swe_src)
    instance = load_swe_instance(swe_src, base_commit=sha)
    added = page.evaluate("""async (instance) => {
      const me = await (await fetch('/api/auth/me')).json()
      const form = new FormData()
      form.append('file', new Blob([JSON.stringify(instance)], {type: 'application/json'}), 'swe.json')
      form.append('axis', 'Suy luận')
      const res = await fetch('/api/bench/sets',
        {method: 'POST', headers: {'X-CSRF-Token': me.csrf}, body: form})
      return {status: res.status, body: await res.json().catch(() => null)}
    }""", instance)
    assert added["status"] == 201, f"pending SWE import failed: {added}"
    assert added["body"]["status"] == "pending_checkout"

    page.get_by_role("button", name="Tải lại danh sách bench").click()
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    item = page.locator(".bench-set-item", has_text="1 instance đang chờ checkout").first
    item.wait_for(timeout=10_000)
    item_text = item.inner_text()
    assert "Khai báo trục đã lưu" in item_text and "Suy luận" in item_text
    item.locator('input[placeholder*="/home/han/repos/django"]').fill(str(repo))
    item.get_by_role("button", name="Checkout", exact=True).click()
    page.get_by_text("Đã checkout", exact=False).wait_for(timeout=15_000)
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    assert "đang chờ checkout" not in _main_text(bench_page)
    # The imported task carries the stored declaration's axis. (The
    # pending-text locator no longer matches once the set is ready, so
    # re-locate the item by the set's name.)
    item = page.locator(".bench-set-item", has_text=added["body"]["name"]).first
    item.get_by_role("button", name="Danh sách task").click()
    task_list = item.locator(".bench-task-list")
    task_list.wait_for(timeout=15_000)
    assert "sample__calc-1" in task_list.inner_text()
    assert "Suy luận" in task_list.inner_text()


def test_run_bench_start_with_fake_ops(bench_page):
    """Clicking 'Chạy bench' on the Kite set starts a run through fake
    ops (FakeOps.bench_start) and shows the started toast. This is the
    UI + router path only — a run on a REAL runner is BLOCKED on this VM
    (no live gateway, no real Kaggle/RunPod worker), so no real bench
    ever executes here; the router's note says the same."""
    page = bench_page["page"]
    kite_item = page.locator(".bench-set-item", has_text="Nội bộ Kite").first
    kite_item.get_by_role("button", name="Chạy bench").click()
    page.get_by_text("Đã bắt đầu chạy bench ở nền.").wait_for(timeout=15_000)


def test_mobile_390_stacks_without_horizontal_overflow(bench_page):
    """Mobile 390px (demo §11): single column, no horizontal overflow.
    Same page/session as the desktop tests (a new page would lose the
    login session) — viewport switched, then reloaded."""
    page = bench_page["page"]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(bench_page["server"]["url"] + "/bench", timeout=60_000)
    page.wait_for_url(bench_page["server"]["url"] + "/bench")
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    assert overflow <= 1, f"horizontal overflow on mobile: {overflow}px"
    page.get_by_text("69,8%").first.wait_for(timeout=30_000)
    text = _main_text(bench_page)
    assert "69,8%" in text
    assert "Thành thạo · Proficient" in text
    boxes = page.locator(".bench-level-box")
    assert boxes.count() == 5


def test_delete_custom_set_flow(bench_page):
    """Việc 5 (quyết Thuận 03/12): a custom set created through the API
    shows a "Xóa" button on its card while the 3 built-in cards never
    do; the confirm dialog names the set, its task count and the lost
    run history; cancelling ("Thôi") keeps the set; confirming removes
    the card with a toast and the set is gone from the API too. The
    test set is cleaned up through the new DELETE route itself."""
    page = bench_page["page"]
    payload = json.dumps([
        {"id": "e2e-del-task-1", "goal": "Trả lời ngắn gọn: 3 + 4 bằng mấy?",
         "kind": "scenario", "language": "vi", "axis": "Coding",
         "difficulty": "dễ", "timeouts": {"agent": 600, "test": 300},
         "environment": {},
         "scenario": {"prompt": "Trả lời ngắn gọn: 3 + 4 bằng mấy?", "expect": []}},
        {"id": "e2e-del-task-2", "goal": "Giải thích vì sao bầu trời xanh.",
         "kind": "scenario", "language": "vi", "axis": "Suy luận",
         "difficulty": "dễ", "timeouts": {"agent": 600, "test": 300},
         "environment": {},
         "scenario": {"prompt": "Giải thích vì sao bầu trời xanh.", "expect": []}},
    ])
    added = page.evaluate("""async (payload) => {
      const me = await (await fetch('/api/auth/me')).json()
      const form = new FormData()
      form.append('file', new Blob([payload], {type: 'application/json'}), 'e2e-delete.json')
      form.append('name', 'e2e-delete-me')
      const res = await fetch('/api/bench/sets',
        {method: 'POST', headers: {'X-CSRF-Token': me.csrf}, body: form})
      return {status: res.status, body: await res.json().catch(() => null)}
    }""", payload)
    assert added["status"] == 201, f"POST /api/bench/sets failed: {added}"
    set_id = added["body"]["id"]
    try:
        page.goto(bench_page["server"]["url"] + "/bench", timeout=60_000)
        page.evaluate("window.__kiteQuietFrames = 0")
        page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=30_000)
        # The 3 built-in cards never carry a delete button.
        for name in ("Nội bộ Kite", "Terminal-Bench", "SWE-bench"):
            builtin = page.locator(".bench-set-item", has_text=name).first
            builtin.wait_for(timeout=15_000)
            assert builtin.locator(".bench-delete-btn").count() == 0, (
                f"built-in {name} must not have a delete button")
        item = page.locator(".bench-set-item", has_text="e2e-delete-me").first
        item.wait_for(timeout=15_000)
        delete_btn = item.locator(".bench-delete-btn")
        assert delete_btn.count() == 1
        assert delete_btn.inner_text() == "Xóa"
        # Cancelling the confirm dialog keeps the set.
        delete_btn.click()
        modal = page.locator(".mantine-Modal-content")
        modal.wait_for(timeout=15_000)
        modal_text = modal.inner_text()
        assert "Xóa bộ bench?" in modal_text
        assert "e2e-delete-me" in modal_text and "2 task" in modal_text
        assert "Lịch sử chạy của bộ sẽ mất" in modal_text
        modal.get_by_role("button", name="Thôi").click()
        modal.wait_for(state="detached", timeout=15_000)
        assert page.locator(".bench-set-item", has_text="e2e-delete-me").count() == 1
        kept = page.evaluate("""async (setId) => {
          const res = await fetch(`/api/bench/sets/${setId}`)
          return res.status
        }""", set_id)
        assert kept == 200, "cancelling the dialog must keep the set"
        # Confirming deletes: card gone, toast shown, API detail 404.
        item.locator(".bench-delete-btn").click()
        modal = page.locator(".mantine-Modal-content")
        modal.wait_for(timeout=15_000)
        modal.get_by_role("button", name="Xóa").click()
        page.wait_for_function(
            """() => ![...document.querySelectorAll('.bench-set-item')]
              .some((el) => el.textContent.includes('e2e-delete-me'))""",
            timeout=15_000)
        page.get_by_text("Đã xóa e2e-delete-me.").wait_for(timeout=15_000)
        gone = page.evaluate("""async (setId) => {
          const res = await fetch(`/api/bench/sets/${setId}`)
          return res.status
        }""", set_id)
        assert gone == 404, "deleted set detail must be 404"
    finally:
        # Cleanup through the new route itself (404 is fine when the UI
        # flow already deleted the set).
        page.evaluate("""async (setId) => {
          const me = await (await fetch('/api/auth/me')).json()
          await fetch(`/api/bench/sets/${setId}`,
            {method: 'DELETE', headers: {'X-CSRF-Token': me.csrf}})
        }""", set_id)
