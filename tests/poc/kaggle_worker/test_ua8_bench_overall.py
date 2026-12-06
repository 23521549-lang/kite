"""Ua8 — the Bench page's overall + Dreyfus level must be the run's own
(criteria stamp), never a float recompute from the eight axes.

The bug this pins (found live 30/11/2026, lane Ua8): the axes card
recomputed the overall in the browser with
``overallFromAxes(latestAxes)`` — ``Math.floor(mean * 10 + 0.5) / 10`` on
the float mean. For axes [5.7, 22.8, 11.3, 3.4, 8.3, 37.3, 64.6, 6.2]
the exact mean is 19.95, which half-up rounds to 20.0 (level 2, "Mới có
kinh nghiệm") — the value the back end stamps and the history row shows.
The browser recompute gave 19.9 (level 1, "Mới bắt đầu"): one run, two
totals and two levels on the same page. A 2000-case fuzz of random
1-decimal axis sets found the two float paths disagreeing in 39 cases
(1.9%), and at exact level boundaries (mean exactly 19.95/39.95/59.95/
79.95) the level flipped in 16/89 cases (18%).

Fix (Bench.tsx): the axes card reads overall + level straight from the
latest Kite entry's result (the back-end stamp, the same value the
history row shows) instead of recomputing them from the axes.

The live test needs the real build + Chromium (KITE_WEB_PAGES=1, same
gate as test_overview_page_e2e.py). The source pin runs always.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest

pytest.importorskip("fastapi")

from poc.kaggle_worker import bench_criteria as bc  # noqa: E402
from poc.kaggle_worker import bench_importers as bi  # noqa: E402

ROOT = Path(__file__).parents[3]
FIXTURES = Path(__file__).parent / "fixtures" / "bench"

# Axes whose exact mean is 19.95 -> overall 20.0, level 2 (BE stamp).
BOUNDARY_AXES = [5.7, 22.8, 11.3, 3.4, 8.3, 37.3, 64.6, 6.2]


def test_bench_axes_card_does_not_recompute_overall_from_axes():
    """Source pin: the axes card must not recompute the overall from the
    axes — it reads the run entry's stamped overall/level."""
    bench_tsx = (ROOT / "web" / "src" / "pages" / "Bench.tsx").read_text(encoding="utf-8")
    assert "overallFromAxes(latestAxes)" not in bench_tsx
    assert "latestKite?.result" in bench_tsx or "latestKite.result" in bench_tsx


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


class _IdleGateway:
    """FakeGateway with the Kaggle worker idle, so every Run button is enabled."""

    def __init__(self, inner):
        self._inner = inner

    async def __call__(self, method, path, body):
        if path == "/status":
            return {"workers": [{"worker_id": "kaggle-han", "alive": True, "busy": False,
                                 "running": 0, "slots": 2, "loaded_model": "qwen3.6",
                                 "version": "abc", "switch": {"on": True, "auto": True},
                                 "launch": {"state": "alive"}}],
                    "queued_jobs": 0, "running_jobs": 0}
        return await self._inner(method, path, body)


def _seed(tmp_path: Path) -> None:
    """One boundary Kite run (BE overall 20.0 / level 2) + one external
    run (Terminal-Bench 1/2 = 50%, no axes/overall/level). Every set gets
    at least one task, so every Run button is enabled."""
    from tests.poc.kaggle_worker.test_bench_importers import (
        load_swe_instance, make_sample_checkout)
    assert bi.import_terminal_bench(FIXTURES / "tb-hello", tmp_path / "bench-tasks").ok
    assert bi.import_terminal_bench(
        FIXTURES / "tb-hello", tmp_path / "bench-tasks", task_id="tb-bye").ok
    (tmp_path / "swe-src").mkdir(parents=True, exist_ok=True)
    repo, sha = make_sample_checkout(tmp_path / "swe-src")
    instance = load_swe_instance(tmp_path / "swe-src", base_commit=sha)
    assert bi.import_swebench(instance, tmp_path / "bench-tasks",
                              timeouts={"setup": 600, "test": 300},
                              repo_checkout=repo).ok
    # Chuẩn Bench v2 (02/12/2026): điểm trục là tỉ lệ đạt, stamp v2 phải có
    # axes_counts chống lưng mới được hiện điểm. Seed bằng counts tái tạo
    # đúng điểm biên (tổng 1000 task/trục): 5,7/22,8/11,3/3,4/8,3/37,3/64,6/6,2.
    counts = {a: {"passed": round(v * 10), "total": 1000}
              for a, v in zip(bc.AXES, BOUNDARY_AXES)}
    record = bc.build_run_result(
        axis_counts=counts,
        system_config={"worker": "kaggle-han", "model": "qwen3.6",
                       "harness": "poc/kaggle_worker/bench.py",
                       "harness2": "poc/kaggle_worker/harness2.py"},
        network={"mode": "offline", "hosts": []}, gate_set="gate-v1")
    assert record["overall"] == 20.0 and record["level"]["level"] == 2, record
    record["run_id"] = "ua8-kite-qwen3.6"
    record["started"] = "2026-11-29 10:00"
    run_dir = tmp_path / "bench" / "run-ua8-kite"
    run_dir.mkdir(parents=True)
    (run_dir / "results.json").write_text(json.dumps({
        "started": "2026-11-29 10:00", "label": "run-ua8-kite",
        "models": {"qwen3.6": {"code": [{"id": "t1", "passed": True}], "v1": []}},
        "criteria": {"criteria_version": bc.CRITERIA_VERSION, "gate_set": "gate-v1", "runs": [record]},
    }, ensure_ascii=False), encoding="utf-8")
    ext_dir = tmp_path / "bench" / "run-ua8-ext"
    ext_dir.mkdir(parents=True)
    (ext_dir / "results.json").write_text(json.dumps({
        "started": "2026-11-29 11:00", "label": "run-ua8-ext",
        "models": {"qwen3.6": {"code": [], "v1": [
            {"id": "tb-hello", "passed": True}, {"id": "tb-bye", "passed": False}]}},
    }, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    _seed(tmp_path)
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
    inner_gateway = FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=_IdleGateway(inner_gateway), clock=lambda: NOW,
                     events_every=0.05, secure_cookies=False, dist=dist)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {"url": f"http://localhost:{port}",
           "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD}
    web.should_exit = True
    thread.join(10)


@pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")
def test_bench_axes_card_matches_history_for_boundary_run(server):
    """Live: the axes card and the history row show the same run, so they
    must show the same overall and the same Dreyfus level — 20,0% and
    "Mới có kinh nghiệm" (level 2), not the float recompute's 19,9% /
    level 1. The external row shows only its pass rate (50% · 1/2 task),
    with no axes and no level; every set has its own enabled Run button."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(
            **({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for()
            page.goto(server["url"] + "/bench")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=20_000)
            main = page.locator("main")
            text = main.inner_text(timeout=5_000)
            # Score card ("Điểm tổng & cấp độ") holds the big overall +
            # level chip; the radar card is a separate card before it.
            card = main.locator(".bench-card", has_text="Điểm tổng & cấp độ").first
            card_text = card.text_content() or ""
            assert "20,0%" in card_text, card_text
            assert "Mới có kinh nghiệm" in card_text, card_text
            assert "19,9%" not in card_text, card_text
            # Per-axis % are the stamped values, in radar order.
            for expected in ("5,7%", "22,8%", "11,3%", "3,4%", "8,3%", "37,3%", "64,6%", "6,2%"):
                assert expected in text, expected
            # Latest run = the external one: % + đúng/tổng only.
            assert "1/2 task đúng · đạt 50%" in text, text
            # History: the same Kite run shows 20,0% + level 2.
            assert "20,0% · Mới có kinh nghiệm" in text, text
            # Every set has its own enabled "Chạy bench" button (exact
            # name: the history reload button's aria-label also contains
            # the words "chạy bench").
            buttons = page.get_by_role("button", name="Chạy bench", exact=True)
            assert buttons.count() == 3
            for i in range(buttons.count()):
                assert buttons.nth(i).is_enabled()
            # Clicking the Kite set's button starts that set's run.
            buttons.nth(0).click()
            page.wait_for_timeout(1_500)
            assert "Đã bắt đầu chạy bench ở nền." in page.locator("body").inner_text()
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
