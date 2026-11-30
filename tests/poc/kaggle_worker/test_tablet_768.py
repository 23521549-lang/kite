"""Tablet 768x1024 (lane C4, kiểm thử COMPATIBILITY): hai lỗi layout đã đo được
bằng Playwright trên trang thật — test ĐỎ trước khi sửa, XANH sau khi sửa.

1. Trang Trình duyệt: khung màn hình từ xa (canvas 1280x800, scale theo khung)
   bị lệch trái — flex căn giữa hộp layout chưa scale nên ảnh đã scale bắt đầu
   ở x=-224 thay vì mép trái khung (81), 24% bề ngang màn hình từ xa bị cắt
   khỏi khung khi đã kết nối (đo ở viewport 768x1024: viewport 81..751,
   canvas -224..446). Khắc phục ở KaggleScreen.css (transform-origin).
2. Trang Giám sát: badge trạng thái ngưỡng "Chưa đặt ngưỡng" bị cắt bằng
   dấu … trong cột hẹp — scrollWidth 118 > clientWidth 82 ở viewport 768x1024.
   Khắc phục ở Monitor.tsx (minWidth cho ô trạng thái).

Chạy như test_web_pages.py: KITE_WEB_PAGES=1 (máy CI cài Chromium; VM này dùng
KITE_PAGES_BROWSER trỏ tới binary Puppeteer, KHÔNG chạy playwright install).
Server là back end thật (create_app + web/dist) trên cổng tạm, FakeOps/FakeGateway
như test_web_pages.py — fixture server sao chép từ đó.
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

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm ci && npm run build"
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


def _signed_in_page(playwright, server):
    own = os.environ.get("KITE_PAGES_BROWSER")
    browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
    page = browser.new_page(viewport={"width": 768, "height": 1024})
    page.goto(server["url"] + "/")
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=15000)
    return browser, page


def test_browser_canvas_stays_inside_viewport_at_768(server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser, page = _signed_in_page(playwright, server)
        try:
            page.goto(server["url"] + "/browser")
            page.locator(".kite-browser__viewport").wait_for(timeout=15000)
            page.wait_for_timeout(1500)
            rects = page.evaluate(
                """() => {
                  const v = document.querySelector('.kite-browser__viewport').getBoundingClientRect();
                  const c = document.querySelector('.kite-browser__canvas-wrap canvas').getBoundingClientRect();
                  return {vpLeft: v.left, vpRight: v.right, vpTop: v.top,
                          cvLeft: c.left, cvRight: c.right, cvTop: c.top};
                }""")
            assert rects["cvLeft"] >= rects["vpLeft"] - 1, rects
            assert rects["cvRight"] <= rects["vpRight"] + 1, rects
            assert rects["cvTop"] >= rects["vpTop"] - 1, rects
        finally:
            browser.close()


def test_monitor_threshold_badges_not_truncated_at_768(server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser, page = _signed_in_page(playwright, server)
        try:
            page.goto(server["url"] + "/giam-sat")
            page.get_by_text("Chưa đặt ngưỡng").first.wait_for(timeout=15000)
            page.wait_for_timeout(1000)
            badges = page.evaluate(
                """() => {
                  const out = [];
                  for (const el of document.querySelectorAll('*')) {
                    if (el.children.length > 0) continue;
                    if (/đặt ngưỡng/i.test(el.textContent || '')) {
                      out.push({text: el.textContent.trim(),
                                scrollWidth: el.scrollWidth, clientWidth: el.clientWidth});
                    }
                  }
                  return out;
                }""")
            assert badges, "no 'Chưa đặt ngưỡng' badge rendered"
            for badge in badges:
                assert badge["scrollWidth"] <= badge["clientWidth"], badge
        finally:
            browser.close()
