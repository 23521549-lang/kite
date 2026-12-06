"""Trang Worker trong trình duyệt thật: đăng nhập, mở trang Worker, thấy khung worker,
mở menu ⋯ của khung đó, mở form Tạo worker. Dùng chung hạ tầng với test_web_pages.py
(back end giả của test_web.py + uvicorn trên cổng local + Chromium của Playwright).

Chỉ chạy khi KITE_WEB_PAGES=1 (job web-pages của CI build trang và cài Chromium trước).
Trang Worker ở đây có 1 worker (kaggle-han, từ config giả) nên test khẳng định 1 khung
chứ không phải 12 khung của bản demo dữ liệu mẫu.

LƯU Ý VỀ BASE: file này viết theo Workers.tsx đã được lane UI viết lại trong worktree
(lưới khung + menu ⋯ + nút Xóa), không theo bản gốc b488932 (mỗi worker một Card, không
có menu ⋯, không có nút Xóa).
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
# Counts the page's fetches; the page has settled once none ran for a few frames in a row.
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


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps, browser_http_factory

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
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    gateway = FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=gateway,
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist,
                     # Khung Kaggle trong form tạo worker mở trình duyệt khi
                     # mount: socket màn hình nối tới upstream giả của
                     # gateway này, không đóng 4503 (V2-10).
                     http_factory=browser_http_factory(gateway))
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


def test_worker_page_shows_its_card_menu_and_create_form(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            # A status error of the fake back end (a route it does not fake) is the browser's console line
            # "Failed to load resource": not the page's fault. Any other console error is.
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            menu = page.get_by_role("navigation")
            menu.wait_for()
            # Đi thẳng bằng goto (quyết định 3b, 30/11): bấm nav từ Tổng quan
            # kẹt ở scroll-into-view vì vòng lặp 3D chiếm main thread.
            page.goto(server["url"] + "/workers")
            page.wait_for_url(f"{server['url']}/workers")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            main = page.locator("main")
            assert "kaggle-han" in main.inner_text(timeout=5_000)          # 1 khung worker từ config giả
            assert page.get_by_role("button", name="Tạo worker").is_visible()
            # Menu ⋯ của khung: mở ra thấy Cấu hình và Xóa (không bấm Xóa).
            page.get_by_role("button", name="Tùy chọn worker kaggle-han").click()
            page.get_by_role("menuitem", name="Cấu hình").wait_for(timeout=5_000)
            assert page.get_by_role("menuitem", name="Xóa").is_visible()
            page.keyboard.press("Escape")
            # Form Tạo worker: bấm nút tạo mở modal chọn hãng 3×4; chọn OpenAI
            # thì mở modal form "Tạo worker — OpenAI" ngay trên trang Worker
            # (URL /workers/new/openai, danh sách worker vẫn ở sau modal —
            # không còn trang riêng "Thêm worker").
            page.get_by_role("button", name="Tạo worker").click()
            page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
            page.get_by_role("button", name="OpenAI", exact=True).click()
            page.wait_for_url(f"{server['url']}/workers/new/openai", timeout=10_000)
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            dialog = page.get_by_role("dialog", name="Tạo worker — OpenAI")
            dialog.get_by_text("Tạo worker — OpenAI", exact=True).wait_for(timeout=10_000)
            form_text = dialog.inner_text(timeout=5_000)
            assert "Tên hiển thị" in form_text and "Thêm worker" not in form_text
            assert "kaggle-han" in main.inner_text(timeout=5_000)
            dialog.get_by_role("button", name="Đóng", exact=True).click()
            page.wait_for_url(f"{server['url']}/workers", timeout=10_000)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_worker_switch_shows_pending_and_restart_409(server):
    """3c (mức smoke): gạt "Bật / tắt" -> khối "chưa áp dụng" + nút restart
    hiện tại thẻ và banner; bấm restart khi FakeOps đang có task LEASED
    (chat-1) -> 409 hiện nguyên message kèm id task + nút ép; gạt lại thì
    pending (và 409 cũ) tự ẩn. Luồng restart thành công + ép restart khóa
    đầy đủ ở test_workers_e2e.py (gateway có trạng thái + restart callable);
    fixture ở đây không có restart callable nên chỉ khóa tới 409."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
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
            page.get_by_role("navigation").wait_for(timeout=60_000)
            page.goto(server["url"] + "/workers")
            page.wait_for_url(f"{server['url']}/workers")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)

            switch = page.get_by_label("Bật/tắt worker kaggle-han")
            switch.wait_for(timeout=10_000)
            assert switch.is_checked()
            assert page.locator(".worker-pending").count() == 0
            switch.click()
            page.wait_for_function(
                "() => document.querySelector('input[aria-label=\"Bật/tắt worker kaggle-han\"]').checked === false",
                timeout=10_000,
            )
            pending = page.locator(".worker-pending")
            pending.wait_for(timeout=10_000)
            assert "Đã tắt trong cấu hình" in pending.inner_text()
            assert pending.get_by_role("button", name="Khởi động lại gateway để áp dụng").is_visible()
            assert page.locator(".workers-restart-banner").is_visible()

            pending.get_by_role("button", name="Khởi động lại gateway để áp dụng").click()
            page.get_by_role("button", name="Khởi động lại", exact=True).click()
            conflict = page.locator(".worker-pending-conflict")
            conflict.wait_for(timeout=15_000)
            assert "chat-1" in conflict.inner_text(), conflict.inner_text()
            assert pending.get_by_role("button", name="Vẫn khởi động lại").is_visible()

            # Gạt lại về bật: cấu hình khớp gateway đang nạp -> pending và
            # 409 cũ cùng ẩn (không hiện lại nút ép của lần restart trước).
            switch.click()
            page.wait_for_function(
                "() => document.querySelector('input[aria-label=\"Bật/tắt worker kaggle-han\"]').checked === true",
                timeout=10_000,
            )
            pending.wait_for(state="detached", timeout=15_000)
            assert page.locator(".workers-restart-banner").count() == 0
            assert page.locator(".worker-pending-conflict").count() == 0
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
