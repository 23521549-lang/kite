"""Trang Chat trong trình duyệt thật: cột lịch sử + composer + khung phải.

Chạy khi được gọi: KITE_WEB_PAGES=1 (job web-pages của CI build trang và cài
Chromium của Playwright trước). KITE_PAGES_BROWSER=/path/to/chrome dùng một
trình duyệt có sẵn thay vì Chromium của Playwright.

Khác test_web_pages.py: fixture server ở đây dùng FakeOps có _store (mượn từ
test_chat_page) + một stub OpenCode, để nút "Phiên mới" tạo được session thật
qua POST /api/chat/sessions rồi mở được khung chat (có composer). test_web_pages
dùng FakeOps không có _store nên tạo session rớt 501 và không vào được composer.

Bản kiểm (spec trang Chat làm lại, kiểu Claude):
- cột lịch sử bên trái với nút "Phiên mới",
- composer ở dưới cùng,
- khung phải có 2 tab "Kế hoạch" / "Báo cáo",
- KHÔNG có ô "Tìm phiên",
- KHÔNG có top bar (AppShell.Header được ẩn trên trang Chat).
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading
import time
from urllib.parse import urlparse

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")
pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[3]


class OpenCodeStubE2E(BaseHTTPRequestHandler):
    """OpenCode 2's server, as far as opening one chat session uses it."""

    def _answer(self, status, payload=None, content_type="application/json"):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        # Luôn gửi Content-Type, kể cả khi body rỗng: EventSource của trang
        # Chat sẽ báo lỗi console nếu thiếu MIME text/event-stream (trình
        # duyệt đoán thành text/plain và hủy kết nối).
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _path(self):
        return urlparse(self.path).path

    def do_GET(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        path = self._path()
        if path == "/api/info":
            return self._answer(200, {"version": "2.4.0", "urls": ["http://127.0.0.1"]})
        if path == "/api/agent":
            return self._answer(200, {"data": []})
        if path == "/api/event":
            return self._answer(200, None, content_type="text/event-stream")
        if path == "/api/session":
            return self._answer(200, {"data": []})
        if path.startswith("/api/session/"):
            rest = path[len("/api/session/"):]
            if rest.endswith("/message"):
                return self._answer(200, {"data": []})
            if rest.endswith(("/permission", "/form")):
                return self._answer(200, {"data": []})
            session_id = rest.split("/")[0]
            return self._answer(200, {"data": {"id": session_id, "title": "Phiên kiểm tra",
                                               "time": {"created": 1, "updated": 2}}})
        return self._answer(404, {"error": "không có route này"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self._path() == "/api/session":
            return self._answer(200, {"data": {"id": "ses_e2e", "title": "Phiên kiểm tra",
                                               "time": {"created": 1, "updated": 2}}})
        return self._answer(200, {"data": {}})

    def log_message(self, *args):
        pass


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_chat_page import FakeGateway, FakeOps, NOW, PASSWORD, SECRET
    from tests.poc.kaggle_worker.test_launcher import raw_config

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
    ops = FakeOps(tmp_path)
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    (chat / "opencode.json").write_text("{}")
    stub = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStubE2E)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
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


def test_chat_page_layout(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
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
            # Chờ đăng nhập xong mới rời trang: goto ngay sẽ hủy POST
            # /api/auth/login đang chạy (bcrypt chậm) và phiên không được đặt
            # (test rớt 3/3 lần ở nút "Phiên mới" vì vẫn ở form đăng nhập).
            # Pattern như test_overview_page_e2e: chờ navigation hiện ra.
            page.get_by_role("navigation").wait_for(timeout=15_000)
            page.goto(server["url"] + "/chat")
            # Mở một phiên mới bằng đúng nút của trang: tới đây mới có composer.
            page.get_by_role("button", name="Phiên mới", exact=True).click()
            page.wait_for_url(f"{server['url']}/chat/*", timeout=15_000)
            composer = page.get_by_placeholder("Nhắn cho Kite (Enter để gửi, Shift+Enter xuống dòng)")
            composer.wait_for(timeout=15_000)
            # Khung phải mặc định chỉ là dải 46px: bấm nút của nó mới mở 2 tab.
            page.get_by_role("button", name="Kế hoạch", exact=True).click()
            page.get_by_role("tab", name="Kế hoạch").wait_for(timeout=15_000)
            problems: list[str] = []
            if not page.get_by_role("button", name="Phiên mới", exact=True).first.is_visible():
                problems.append("không thấy cột lịch sử (nút 'Phiên mới')")
            if not composer.is_visible():
                problems.append("không thấy composer (ô 'Nhắn cho Kite…')")
            if not page.get_by_role("tab", name="Kế hoạch").is_visible():
                problems.append("khung phải thiếu tab 'Kế hoạch'")
            if not page.get_by_role("tab", name="Báo cáo").is_visible():
                problems.append("khung phải thiếu tab 'Báo cáo'")
            if page.get_by_text("Tìm phiên").count() != 0:
                problems.append("còn ô 'Tìm phiên' (spec: không có)")
            if page.get_by_placeholder("Tìm phiên").count() != 0:
                problems.append("còn ô nhập 'Tìm phiên' (spec: không có)")
            if page.locator("header").count() != 0:
                problems.append("còn top bar <header> (spec trang Chat: không có)")
            assert not problems, "; ".join(problems)
            assert page.locator("main").inner_text(timeout=5_000).strip(), "/chat shows nothing"
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
