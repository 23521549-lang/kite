"""Lane Ua6 — khung phải Chat mở ra đúng 326px (brief: rail 46px -> 326px).

Hồi quy cho lỗi loadNumber: khi localStorage chưa có kite.chat.rightWidth,
Number(localStorage.getItem(key)) là Number(null) = 0 (finite) nên giá trị
bị kẹp về min 260 thay vì fallback 326; cùng lỗi khiến cột lịch sử chỉ
rộng 200 thay vì bề rộng mặc định (C7 đã ghi nhận mà chưa rõ nguyên nhân).
Mặc định cột lịch sử nay là 250px theo demo (catalog §3, Điểm 6 03/12/2026).
Chạy khi được gọi: KITE_WEB_PAGES=1.
"""

from __future__ import annotations

import json
import os
from http.server import ThreadingHTTPServer
from pathlib import Path
import socket
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser")
pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_chat_page import FakeGateway, FakeOps, NOW, PASSWORD, SECRET
    from tests.poc.kaggle_worker.test_chat_page_e2e import OpenCodeStubE2E
    from tests.poc.kaggle_worker.test_launcher import raw_config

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
    ops = FakeOps(tmp_path)
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    (chat / "opencode.json").write_text("{}")
    stub = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStubE2E)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist)
    ctx.chat_dir = chat
    ctx.opencode_locator = lambda: (f"http://127.0.0.1:{stub.server_port}", "oc-pass")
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
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)),
           "password": PASSWORD}
    web.should_exit = True
    thread.join(10)
    stub.shutdown()


def test_ua6_right_panel_opens_at_326_and_history_at_250(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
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
            page.get_by_role("navigation").wait_for(timeout=15_000)
            page.goto(server["url"] + "/chat")
            # Chờ đúng trạng thái cần assert (strip đã mount sau khi /api/chat/info
            # load xong) thay vì sleep cố định 2000ms — dưới tải nặng 2s không đủ
            # cho trang rời trạng thái Loading nên strip chưa có (flake, chat-rev §4).
            page.locator(".chat-right-strip").wait_for(timeout=15_000)
            # Chưa mở gì: strip phải 46px, cột lịch sử 250px (mặc định demo).
            strip = page.locator(".chat-right-strip")
            assert strip.count() == 1
            assert strip.bounding_box()["width"] == 46
            history = page.locator(".chat-history")
            assert history.count() == 1
            assert history.bounding_box()["width"] == 250, (
                f"cột lịch sử rộng {history.bounding_box()['width']}px, chờ 250px")
            # Mở khung phải bằng icon Kế hoạch trên strip: 326px.
            page.locator(".chat-right-strip button[aria-label='Kế hoạch']").click()
            page.get_by_role("tab", name="Kế hoạch").wait_for(timeout=15_000)
            panel = page.locator(".chat-right")
            assert panel.count() == 1
            assert panel.bounding_box()["width"] == 326, (
                f"khung phải rộng {panel.bounding_box()['width']}px, chờ 326px")
            # Đóng bằng nút × rồi mở thẳng tab Báo cáo: vẫn 326px.
            page.get_by_label("Thu khung phải").click()
            page.locator(".chat-right-strip").wait_for(timeout=15_000)
            page.locator(".chat-right-strip button[aria-label='Báo cáo']").click()
            page.get_by_role("tab", name="Báo cáo").wait_for(timeout=15_000)
            assert page.locator(".chat-right").bounding_box()["width"] == 326
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
