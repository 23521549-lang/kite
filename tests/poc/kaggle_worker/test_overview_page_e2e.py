"""E2E tối thiểu cho trang Tổng quan, trong trình duyệt thật (Playwright).

Chạy khi được yêu cầu: KITE_WEB_PAGES=1 (giống test_web_pages.py; CI's
web-pages job build trang và cài Chromium của Playwright trước).
KITE_PAGES_BROWSER=/path/to/chrome dùng trình duyệt riêng thay vì của Playwright.

Phạm vi tối thiểu: đăng nhập qua form, mở trang Tổng quan, thấy 4 thẻ số liệu
+ khối Chi theo hãng + khung Văn phòng (3D/2D), bấm 1 khối nhảy đúng trang,
không có lỗi JavaScript. Back end là bản giả của test_web.py (không Kite,
không gateway thật), chạy bằng uvicorn trên cổng local — dữ liệu mẫu trong
thư mục tạm, không đụng DB thật/demo.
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
SETTLE_SCRIPT = """(() => {
  let running = 0
  const fetch = window.fetch
  window.fetch = (...args) => { running++; return fetch(...args).finally(() => { running-- }) }
  window.__kiteQuietFrames = 0
  window.__kiteSettled = () => {
    window.__kiteQuietFrames = running === 0 ? window.__kiteQuietFrames + 1 : 0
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
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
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


def test_overview_opens_with_four_stats_brand_spend_and_office(server):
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
            page.get_by_role("navigation").wait_for()
            page.goto(server["url"] + "/")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            main = page.locator("main")
            text = main.inner_text(timeout=5_000)
            # 4 thẻ số liệu (Overview.tsx: Stat).
            for label in ("Gateway", "Việc đang chờ / đang chạy", "Chi hôm nay", "Chi tháng này"):
                assert label in text, f"thiếu thẻ số liệu: {label}\n{text[:2000]}"
            # Khối chi theo hãng + khung văn phòng 3D/2D (OfficePanel).
            assert "Chi theo hãng tháng này" in text, text[:2000]
            assert "Văn phòng Kite" in text, text[:2000]
            assert "3D" in text and "2D" in text, text[:2000]
            # Bấm thẻ "Chi hôm nay" trong lưới 4 thẻ số liệu (nhãn này còn xuất
            # hiện 1 lần nữa ở tab thông tin bên cạnh văn phòng, nên phải
            # khoanh vùng vào lưới thẻ chứ không bấm theo chữ toàn trang).
            stats = page.locator("main .mantine-SimpleGrid-root").first
            stats.get_by_text("Chi hôm nay", exact=True).click()
            page.wait_for_url(f"{server['url']}/workers", timeout=5_000)
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
