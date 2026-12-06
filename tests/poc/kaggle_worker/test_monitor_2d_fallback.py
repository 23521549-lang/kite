"""Fallback 2D cua trang Giam sat khi WebGL tat (lane C9, chuong trinh 12 loai
hinh kiem thu Kite, giai doan 2).

Mo /giam-sat bang Playwright Chromium voi WebGL bi tat
(--disable-webgl --disable-webgl2) va khoa lai:
- WebGL that su tat trong trang (canvas moi getContext('webgl2'/'webgl') null);
- ban do 2D SVG hien (khong canvas 3D), du 11 node / 18 canh (so voi
  GET /api/monitor-page);
- MOI node deu co ten hien day du trong khung nhin SVG (nhan khong bi cat
  boi viewBox) — khoa loi C9-1: node "Trinh duyet Kaggle" (z=5.8, nhan o
  y=610.8) tung bi viewBox "0 0 660 600" cat mat nhan;
- 0 loi JS.

Chay nhu test_web_pages.py: KITE_WEB_PAGES=1 (CI's web-pages job) va
KITE_PAGES_BROWSER=/path/to/chrome khi dung browser cua minh (Playwright
chromium mac dinh khi khong dat bien). Fixture server sao theo
test_web_pages.py: create_app that + FakeGateway/FakeOps, user han, dang
nhap that qua form + ma TOTP.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")

pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[3]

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

EXPECTED_LABELS = ["Gateway", "Web", "Temporal", "Postgres", "Worker Relay",
                   "Worker RunPod", "Worker Kaggle", "Sandbox Docker",
                   "Trình duyệt Kaggle", "Kho kiến thức", "ntfy"]


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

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
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=FakeGateway(),
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist)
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
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD}
    web.should_exit = True
    thread.join(10)


def test_monitor_2d_fallback_when_webgl_disabled(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        args = ["--no-sandbox", "--disable-webgl", "--disable-webgl2"]
        browser = playwright.chromium.launch(**({"executable_path": own, "args": args} if own else {"args": args}))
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
            page.get_by_role("navigation").wait_for(timeout=15000)

            # WebGL that su tat trong trang nay (truoc khi ket luan ve fallback).
            probe = page.evaluate("""(() => {
              const a = document.createElement('canvas')
              const b = document.createElement('canvas')
              return { webgl2: !!a.getContext('webgl2'), webgl: !!b.getContext('webgl') }
            })()""")
            assert probe == {"webgl2": False, "webgl": False}, probe

            page.goto(server["url"] + "/giam-sat")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15000)
            page.wait_for_timeout(500)

            # Ban 2D SVG hien, khong canvas 3D.
            assert page.locator("svg.monitor-map-2d").count() == 1
            assert page.locator(".monitor-map-3d canvas").count() == 0
            # Du 11 node / 18 canh, khop API.
            assert page.locator("svg.monitor-map-2d g[role='button']").count() == 11
            assert page.locator("svg.monitor-map-2d line").count() == 18
            labels = page.evaluate(
                "() => [...document.querySelectorAll(\"svg.monitor-map-2d g[role='button']\")].map(g => {"
                " const ts = g.querySelectorAll('text');"
                " return ts[ts.length - 1].textContent })")
            assert sorted(labels) == sorted(EXPECTED_LABELS), labels
            # Moi nhan ten deu nam tron trong khung nhin SVG (C9-1: nhan
            # "Trinh duyet Kaggle" tung nam ngoai viewBox 600 va bi cat mat).
            boxes = page.evaluate("""(() => {
              const svg = document.querySelector('svg.monitor-map-2d')
              const sr = svg.getBoundingClientRect()
              return [...document.querySelectorAll('svg.monitor-map-2d g[role=button]')].map(g => {
                const ts = g.querySelectorAll('text')
                const tr = ts[ts.length - 1].getBoundingClientRect()
                return { label: g.getAttribute('aria-label'),
                         top: tr.top - sr.top, bottom: tr.bottom - sr.top,
                         left: tr.left - sr.left, right: tr.right - sr.left,
                         svgW: sr.width, svgH: sr.height }
              })
            })()""")
            for box in boxes:
                assert box["top"] >= -0.5, f"{box['label']}: label tren {box['top']:.1f}px tren svg"
                assert box["bottom"] <= box["svgH"] + 0.5, (
                    f"{box['label']}: label duoi {box['bottom']:.1f}px vuot svg cao {box['svgH']:.1f}px")
                assert box["left"] >= -0.5, f"{box['label']}: label trai {box['left']:.1f}px vuot svg"
                assert box["right"] <= box["svgW"] + 0.5, (
                    f"{box['label']}: label phai {box['right']:.1f}px vuot svg rong {box['svgW']:.1f}px")
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
