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

Lane s3-test (Việc 3d) khóa thêm xóa cứng qua UI: xóa một phiên bằng menu
lịch sử thì phiên biến khỏi danh sách UI + GET /api/chat/sessions, endpoint
theo phiên trả 404, thư mục <state>/chat-sessions/<id>/ mất trên đĩa và
hàng DB mất thật (không phải xóa mềm giữ row) — phiên còn lại không đụng.
"""

from __future__ import annotations

import json
import os
import re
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
            return self._event_stream()
        if path == "/api/session":
            return self._answer(200, {"data": []})
        if path.startswith("/api/session/"):
            rest = path[len("/api/session/"):]
            session_id = rest.split("/")[0]
            if not session_id.startswith("ses"):
                # OpenCode 2.4.3 rejects anything else (verified live, lane
                # chat-f1f2): a Kite uuid gets exactly this 400, and a bare
                # ``ses_<uuid>`` that was never created gets 404.
                return self._answer(400, {"_tag": "InvalidRequestError",
                                          "message": 'Expected a string starting with "ses"\n  at ["sessionID"]',
                                          "kind": "Params"})
            if rest.endswith("/message"):
                return self._answer(200, {"data": []})
            if rest.endswith(("/permission", "/form")):
                return self._answer(200, {"data": []})
            return self._answer(200, {"data": {"id": session_id, "title": "Phiên kiểm tra",
                                               "time": {"created": 1, "updated": 2}}})
        return self._answer(404, {"error": "không có route này"})

    def _event_stream(self):
        """The real OpenCode /api/event: 200 text/event-stream that stays open
        with heartbeats (verified live on 2.4.3, lane chat-f1f2). The old stub
        answered an empty 200, which closed the stream at once and made
        EventSource reconnect forever — hiding the real reconnect behaviour
        under test. Held at most 120 s; the handler thread is a daemon."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(b'data: {"id":"evt_e2e","type":"server.connected","data":{}}\n\n')
            self.wfile.write(b': heartbeat\n\n')
            self.wfile.flush()
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                time.sleep(10)
                self.wfile.write(b': heartbeat\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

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
    stub.daemon_threads = True  # /api/event handlers hold the stream open
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist)
    ctx.chat_dir = chat
    ctx.opencode_locator = lambda: (f"http://127.0.0.1:{stub.server_port}", "oc-pass")
    # Cổng tự do trong 8811-8820 (quy ước lane e2e REDO-100), cổng đầu tiên còn
    # trống mới được dùng; mỗi test có server riêng nên cổng có thể lặp lại.
    # Thử lại cổng tiếp theo nếu uvicorn không khởi động được (cổng bị lane
    # khác giành mất giữa lúc probe và lúc bind — từng gặp dưới tải VM).
    web = None
    thread = None
    port = None
    last_error = "no free port in 8811-8820 for the e2e server"
    for candidate in range(8811, 8821):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
        candidate_web = uvicorn.Server(uvicorn.Config(
            create_app(ctx), host="127.0.0.1", port=candidate, log_level="warning"))
        candidate_thread = threading.Thread(target=candidate_web.run, daemon=True)
        candidate_thread.start()
        deadline = time.monotonic() + 10
        while (not candidate_web.started and time.monotonic() < deadline
               and candidate_thread.is_alive()):
            time.sleep(0.05)
        if candidate_web.started:
            web, thread, port = candidate_web, candidate_thread, candidate
            break
        last_error = f"uvicorn did not start on candidate port {candidate}"
    assert web is not None and web.started, f"the web did not start ({last_error})"
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)),
           "password": PASSWORD, "tmp_path": tmp_path}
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
            page.goto(server["url"] + "/", timeout=60_000)
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            # Chờ đăng nhập xong mới rời trang: goto ngay sẽ hủy POST
            # /api/auth/login đang chạy (bcrypt chậm) và phiên không được đặt
            # (test rớt 3/3 lần ở nút "Phiên mới" vì vẫn ở form đăng nhập).
            # Pattern như test_overview_page_e2e: chờ navigation hiện ra.
            page.get_by_role("navigation").wait_for(timeout=60_000)
            page.goto(server["url"] + "/chat", timeout=60_000)
            # Mở một phiên mới bằng đúng nút của trang: tới đây mới có composer.
            page.get_by_role("button", name="Phiên mới", exact=True).wait_for(timeout=60_000)
            page.get_by_role("button", name="Phiên mới", exact=True).click()
            page.wait_for_url(f"{server['url']}/chat/*", timeout=15_000)
            composer = page.get_by_placeholder("Mô tả việc cần làm hoặc đặt câu hỏi")
            composer.wait_for(timeout=15_000)
            # Khung phải mặc định chỉ là dải 46px: bấm nút của nó mới mở 2 tab.
            page.get_by_role("button", name="Kế hoạch", exact=True).click(timeout=60_000)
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


# ---------------------------------------------------------------------------
# Lane chat-e2e (REDO-100): phủ thêm theo gap-table.md §3 + demo-catalog.md §3.
#
# Quy tắc chờ: chỉ chờ selector / URL / network state có timeout rõ ràng,
# KHÔNG dùng wait_for_timeout cố định (test_ua6 từng flake 2 lần rồi PASS do
# sleep 2000ms dưới tải VM — xem lanes/chat-vis.md).
# ---------------------------------------------------------------------------


def _open_browser(viewport=None):
    """Mở Chrome thật + page có sẵn bộ gom lỗi console/pageerror."""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    own = os.environ.get("KITE_PAGES_BROWSER")
    browser = playwright.chromium.launch(
        **({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
    context = (browser.new_context(viewport=viewport) if viewport
               else browser.new_context())
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
    page.on("console", lambda message: message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"{page.url}: console: {message.text}"))
    return playwright, browser, page, errors


def _close_browser(playwright, browser):
    browser.close()
    playwright.stop()


def _login(page, server):
    page.goto(server["url"] + "/", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    # Chờ đăng nhập xong (navigation hiện ra) mới rời trang: goto ngay sẽ hủy
    # POST /api/auth/login đang chạy (bcrypt chậm).
    page.get_by_role("navigation").wait_for(timeout=60_000)


def _open_session(page, server):
    """Vào /chat rồi tạo một phiên mới; trả về locator ô soạn đã sẵn sàng."""
    from playwright.sync_api import expect

    page.goto(server["url"] + "/chat", timeout=60_000)
    new_session = page.get_by_role("button", name="Phiên mới", exact=True)
    # 60s thay vì 30s: dưới tải VM (load avg 20-30 khi 10 lane e2e chạy cùng
    # lúc, lần chạy 2 rớt đúng bước này 2 lần với Timeout 30s trong khi cùng
    # bước đó ở các test khác vẫn qua) trang cần hơn 30s mới ready (login
    # bcrypt + bundle JS + /api/chat/info + React mount). Đây vẫn là chờ
    # selector, không phải sleep cố định.
    new_session.wait_for(timeout=60_000)
    new_session.click()
    page.wait_for_url(f"{server['url']}/chat/*", timeout=60_000)
    composer = page.get_by_placeholder("Mô tả việc cần làm hoặc đặt câu hỏi")
    composer.wait_for(timeout=60_000)
    expect(composer).to_be_visible()
    return composer


def test_chat_opens_ready_no_banner(server):
    """Gap 3.1 (P0): /chat mở được — HTTP 200, React mount, strip gắn + hiện,
    không banner 'Chat chưa sẵn sàng', không kẹt ở trạng thái tải."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        response = page.goto(server["url"] + "/chat", timeout=60_000)
        assert response is not None and response.status == 200, \
            f"/chat HTTP {response.status if response else 'no response'}"
        # Khung trang (strip + lịch sử) hiện ngay với skeleton (Điểm 6);
        # trạng thái ổn định là skeleton đã nhường chỗ nội dung thật và
        # không còn vòng quay nào trên trang.
        strip = page.locator(".chat-right-strip")
        strip.wait_for(state="attached", timeout=60_000)
        expect(strip).to_be_visible(timeout=60_000)
        page.get_by_role("button", name="Phiên mới", exact=True).wait_for(timeout=60_000)
        expect(page.locator(".chat-history-skeleton")).to_have_count(0, timeout=60_000)
        expect(page.locator(".chat-msg-skeleton")).to_have_count(0, timeout=60_000)
        assert page.locator(".mantine-Loader-root").count() == 0, \
            "trang Chat còn vòng quay (Mantine Loader)"
        assert page.get_by_text("Chat chưa sẵn sàng").count() == 0
        assert page.locator("main").inner_text(timeout=5_000).strip(), \
            "/chat shows nothing"
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_context_modal_three_tiers(server):
    """Gap 3.12: chip ngữ cảnh mở MODAL 3 tầng màu + thanh tổng + nút Đóng;
    đóng bằng nút Đóng thì modal biến mất."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        chip = page.get_by_role("button", name=re.compile(r"Ngữ cảnh phiên"))
        chip.wait_for(timeout=15_000)
        # Chờ fetch ngữ cảnh xong (số token hiện sau ~1s) rồi mới bấm.
        expect(chip).to_contain_text("token", timeout=15_000)
        chip.click()
        dialog = page.get_by_role("dialog", name="Ngữ cảnh phiên")
        dialog.wait_for(timeout=10_000)
        expect(dialog).to_contain_text("1 · Repo (.kite.md)")
        expect(dialog).to_contain_text("2 · Session")
        expect(dialog).to_contain_text("3 · Task")
        expect(dialog).to_contain_text(re.compile(r"Tổng .* / 32\.000 token"))
        assert dialog.locator(".chat-ctx-layer").count() == 3
        assert dialog.locator(".chat-ctx-total-line").count() == 1
        page.get_by_role("button", name="Đóng", exact=True).click()
        dialog.wait_for(state="detached", timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_right_panel_plans_and_reports(server):
    """Gap 3.11: tab Kế hoạch có nút '+ Thêm kế hoạch' (mở form thêm, Hủy
    đóng lại); tab Báo cáo mở được và hiện trạng thái trống."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        page.get_by_role("button", name="Kế hoạch", exact=True).click(timeout=60_000)
        plans_tab = page.get_by_role("tab", name="Kế hoạch")
        plans_tab.wait_for(timeout=15_000)
        expect(plans_tab).to_be_visible()
        expect(page.get_by_role("tab", name="Báo cáo")).to_be_visible()
        add_plan = page.get_by_role("button", name="+ Thêm kế hoạch", exact=True)
        expect(add_plan).to_be_visible()
        add_plan.click()
        expect(page.get_by_text("Tên kế hoạch")).to_be_visible(timeout=10_000)
        page.get_by_role("button", name="Hủy", exact=True).click()
        expect(add_plan).to_be_visible(timeout=10_000)
        page.get_by_role("tab", name="Báo cáo").click()
        expect(page.get_by_role("tab", name="Báo cáo")).to_have_attribute(
            "aria-selected", "true")
        expect(page.get_by_text("Chưa có báo cáo thư ký 00:00 nào.")).to_be_visible()
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_plan_title_opens_content_and_delete_removes_it(server):
    """C15 (lane chat-c15c17): tiêu đề hàng kế hoạch là nút bấm thật — bấm
    mở nội dung đọc; nút "Xóa" ở hàng (hộp xác nhận) xóa hẳn kế hoạch khỏi
    danh sách (khác "Xóa lịch" chỉ gỡ lịch chạy)."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        page.get_by_role("button", name="Kế hoạch", exact=True).click(timeout=60_000)
        page.get_by_role("tab", name="Kế hoạch").wait_for(timeout=15_000)
        page.get_by_role("button", name="+ Thêm kế hoạch", exact=True).click()
        page.get_by_label("Tên kế hoạch").fill("ke-hoach-c15")
        page.get_by_label("Nội dung (.md)").fill("# Kế hoạch kiểm tra\nNội dung đọc thử C15.")
        page.get_by_role("button", name="Thêm kế hoạch", exact=True).click()
        row = page.locator(".chat-plan-row", has_text="ke-hoach-c15.md")
        row.wait_for(timeout=15_000)
        # (a) tiêu đề là nút bấm: bấm mở nội dung đọc.
        title_button = page.get_by_role("button", name="ke-hoach-c15.md", exact=True)
        expect(title_button).to_be_visible()
        title_button.click()
        expect(row).to_contain_text("Nội dung đọc thử C15.", timeout=10_000)
        # (b) nút "Xóa" ở hàng + hộp xác nhận -> kế hoạch biến khỏi danh sách.
        # Hộp confirm() chặn renderer nên phải đăng ký handler dialog TRƯỚC
        # khi bấm (expect_event("dialog") quanh click bị kẹt ở bước click).
        dialogs: list[str] = []
        page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
        row.get_by_role("button", name="Xóa", exact=True).click()
        assert dialogs and "ke-hoach-c15" in dialogs[0], f"không thấy hộp xác nhận xóa: {dialogs}"
        expect(row).to_have_count(0, timeout=10_000)
        expect(page.get_by_text("Chưa có kế hoạch nào.")).to_be_visible(timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_session_menu_delete_removes_from_history(server):
    """C17 (lane chat-c15c17): menu "···" mỗi hàng phiên có mục "Xóa phiên
    Kite" (kèm hộp xác nhận) nối DELETE /api/chat/sessions/{id}; xóa xong
    phiên biến khỏi lịch sử, mục "Lưu trữ" vẫn còn."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        history_row = page.locator(".chat-history-row").first
        history_row.wait_for(timeout=15_000)
        history_row.locator('button[aria-haspopup="menu"]').click()
        archive_item = page.get_by_role("menuitem", name="Lưu trữ", exact=True)
        archive_item.wait_for(timeout=10_000)
        expect(archive_item).to_be_visible()
        # Mục xóa phiên Kite mang nhãn riêng "Xóa phiên Kite" (3b) để phân
        # biệt với "Xóa phiên OpenCode". Hộp confirm() chặn renderer nên đăng
        # ký handler dialog TRƯỚC khi bấm (xem test kế hoạch trên).
        dialogs: list[str] = []
        page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
        page.get_by_role("menuitem", name="Xóa phiên Kite", exact=True).click()
        assert dialogs, "không thấy hộp xác nhận xóa phiên"
        expect(page.locator(".chat-history-row")).to_have_count(0, timeout=15_000)
        expect(page.get_by_text("Chưa có phiên nào.")).to_be_visible(timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_delete_session_via_ui_hard_deletes_everywhere(server):
    """3d: xóa phiên qua UI là xóa cứng ở mọi tầng — lịch sử UI mất hàng,
    GET /api/chat/sessions không còn phiên, GET moves của phiên trả 404,
    thư mục <state>/chat-sessions/<id>/ mất trên đĩa, hàng DB mất thật
    (xóa mềm cũ giữ row + thư mục nên cả 3 kiểm tra đĩa/DB đều phân biệt
    được). Phiên còn lại nguyên vẹn ở cả UI, API, đĩa và DB."""
    from playwright.sync_api import expect

    from poc.kaggle_worker.store import SQLiteSchedulerStore

    def listed_ids(page):
        resp = page.request.get(f"{server['url']}/api/chat/sessions")
        assert resp.ok, f"GET /api/chat/sessions -> {resp.status}"
        return [s["kite_session_id"] for s in resp.json()["sessions"]]

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        url_a = page.url
        kite_a = url_a.rstrip("/").split("/")[-1]
        dir_a = server["tmp_path"] / "chat-sessions" / kite_a
        assert dir_a.is_dir() and (dir_a / "opencode.json").is_file(), dir_a
        assert listed_ids(page) == [kite_a]

        # Phiên B (mới nhất xếp đầu lịch sử), rồi xóa B qua menu của hàng B.
        page.get_by_role("button", name="Phiên mới", exact=True).click()
        page.wait_for_url(lambda url: url != url_a, timeout=15_000)
        kite_b = page.url.rstrip("/").split("/")[-1]
        dir_b = server["tmp_path"] / "chat-sessions" / kite_b
        assert kite_b != kite_a and dir_b.is_dir(), dir_b
        rows = page.locator(".chat-history-row")
        expect(rows).to_have_count(2, timeout=10_000)
        assert sorted(listed_ids(page)) == sorted([kite_a, kite_b])
        rows.nth(0).locator('button[aria-haspopup="menu"]').click()
        page.get_by_role("menuitem", name="Lưu trữ", exact=True).wait_for(timeout=10_000)
        dialogs: list[str] = []
        page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
        page.get_by_role("menuitem", name="Xóa phiên Kite", exact=True).click()
        assert dialogs, "không thấy hộp xác nhận xóa phiên"
        expect(rows).to_have_count(1, timeout=15_000)

        # API: B biến khỏi danh sách, endpoint theo phiên của B 404, A còn.
        assert listed_ids(page) == [kite_a]
        moves_b = page.request.get(f"{server['url']}/api/chat/sessions/{kite_b}/moves")
        assert moves_b.status == 404, f"GET moves phiên đã xóa cứng -> {moves_b.status}"
        moves_a = page.request.get(f"{server['url']}/api/chat/sessions/{kite_a}/moves")
        assert moves_a.status == 200, f"GET moves phiên còn lại -> {moves_a.status}"
        # Đĩa: thư mục B mất, thư mục A còn nguyên.
        assert not dir_b.exists(), f"thư mục phiên đã xóa cứng còn trên đĩa: {dir_b}"
        assert dir_a.is_dir() and (dir_a / "opencode.json").is_file(), dir_a
        # DB: hàng B mất thật (xóa mềm giữ row status=deleted sẽ rớt ở đây).
        store = SQLiteSchedulerStore(server["tmp_path"] / "scheduler.sqlite3")
        try:
            assert store.get_chat_session(kite_b) is None
            assert store.get_chat_session(kite_a) is not None
        finally:
            store.close()
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_context_modal_session_tier_has_description(server):
    """D13 (lane chat-c15c17): tầng Session trong modal "Ngữ cảnh phiên"
    có mô tả (tiêu đề phiên / AGENTS.md / file), không để trống."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        chip = page.get_by_role("button", name=re.compile(r"Ngữ cảnh phiên"))
        chip.wait_for(timeout=15_000)
        expect(chip).to_contain_text("token", timeout=15_000)
        chip.click()
        dialog = page.get_by_role("dialog", name="Ngữ cảnh phiên")
        dialog.wait_for(timeout=10_000)
        session_layer = dialog.locator(".chat-ctx-layer").nth(1)
        expect(session_layer).to_contain_text("2 · Session")
        detail = session_layer.locator(".chat-ctx-layer-detail")
        expect(detail).to_have_count(1)
        expect(detail).to_contain_text("AGENTS.md")
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_plus_opens_add_env_form(server):
    """Gap 3.8: nút '+' trong ô soạn mở thẳng form thêm môi trường."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        page.get_by_role("button", name="Thêm môi trường", exact=True).click()
        expect(page.get_by_text("Tên hiển thị")).to_be_visible(timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_ask_menu_two_options(server):
    """Gap 3.8: chip 'Hỏi trước…' là menu 2 lựa chọn; chọn đổi nhãn chip,
    chọn lại thì nhãn quay về."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        ask_chip = page.locator(".chat-chips .chat-chip").last
        ask_chip.wait_for(timeout=15_000)
        current = (ask_chip.inner_text() or "").strip()
        assert current in ("Hỏi trước khi chạy lệnh", "Chạy luôn, không hỏi"), \
            f"nhãn chip Hỏi trước lạ: {current!r}"
        other = ("Chạy luôn, không hỏi" if current == "Hỏi trước khi chạy lệnh"
                 else "Hỏi trước khi chạy lệnh")
        ask_chip.click()
        page.get_by_role("menuitem", name="Hỏi trước khi chạy lệnh").wait_for(timeout=10_000)
        page.get_by_role("menuitem", name="Chạy luôn, không hỏi").wait_for(timeout=10_000)
        page.get_by_role("menuitem", name=other).click()
        expect(ask_chip).to_contain_text(other, timeout=10_000)
        ask_chip.click()
        page.get_by_role("menuitem", name=current).click()
        expect(ask_chip).to_contain_text(current, timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_send_message_and_switch_session(server):
    """Gap 3.2 + tương tác chính: gửi tin hiện bong bóng user + ô soạn trống;
    đổi phiên thì tin nhắn không rò sang phiên kia; quay lại đúng phiên."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        composer = _open_session(page, server)
        url_a = page.url
        text_a = "tin nhắn chỉ ở phiên A 4821"
        composer.fill(text_a)
        page.get_by_role("button", name="Gửi", exact=True).click()
        bubble = page.locator(".bubble-user", has_text=text_a)
        bubble.wait_for(timeout=10_000)
        # Sau khi gửi, placeholder đổi thành chuỗi "đang xử lý" (busy) nên
        # không tìm lại ô soạn bằng placeholder cũ được — dùng selector ổn
        # định trong khung composer để kiểm ô đã trống.
        expect(page.locator(".chat-composer-box textarea")).to_have_value(
            "", timeout=10_000)
        # Tạo phiên B: URL đổi, tin nhắn của A không còn trên màn hình.
        page.get_by_role("button", name="Phiên mới", exact=True).click()
        page.wait_for_url(lambda url: url != url_a, timeout=15_000)
        url_b = page.url
        expect(page.get_by_text(text_a)).to_have_count(0)
        rows = page.locator(".chat-history-row")
        expect(rows).to_have_count(2, timeout=10_000)
        expect(page.locator(".chat-history-row.active")).to_have_count(1)
        # Đổi về phiên A (hàng cũ hơn, mới nhất xếp đầu) rồi lại về phiên B.
        rows.nth(1).click()
        page.wait_for_url(url_a, timeout=15_000)
        expect(page.locator(".chat-history-row.active")).to_have_count(1)
        expect(page.get_by_placeholder(
            "Mô tả việc cần làm hoặc đặt câu hỏi")).to_be_visible()
        rows.nth(0).click()
        page.wait_for_url(url_b, timeout=15_000)
        expect(page.get_by_text(text_a)).to_have_count(0)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_mobile_390_layout(server):
    """Gap 3.13 (smoke mobile 390px): lịch sử trên, chat dưới, chip ngữ cảnh
    riêng 1 hàng, footer ngắt 2 dòng, không tràn ngang."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser(
        viewport={"width": 390, "height": 844})
    try:
        _login(page, server)
        _open_session(page, server)
        history = page.locator(".chat-history")
        centre = page.locator(".chat-centre")
        history.wait_for(timeout=15_000)
        centre.wait_for(timeout=15_000)
        history_box = history.bounding_box()
        centre_box = centre.bounding_box()
        assert history_box and centre_box, "thiếu .chat-history/.chat-centre"
        assert history_box["y"] + history_box["height"] <= centre_box["y"] + 1, \
            f"mobile: lịch sử không nằm trên chat ({history_box} vs {centre_box})"
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"), \
            "mobile: tràn ngang"
        # Chip ngữ cảnh 1 hàng riêng: nằm dưới dòng tiêu đề phiên.
        title = page.locator(".chat-centre .chat-head h1")
        chip = page.get_by_role("button", name=re.compile(r"Ngữ cảnh phiên"))
        chip.wait_for(timeout=15_000)
        # Chờ số token load xong trước khi đo vị trí: chip lúc đầu chỉ hiện
        # "Ngữ cảnh phiên" (ngắn, vừa cùng hàng với tiêu đề), có số token
        # mới dài ra và xuống hàng riêng — lần chạy 6 đo đúng lúc chip còn
        # ngắn (rộng 141px, y=197.6 chồng lên hàng tiêu đề) nên rớt oan.
        expect(chip).to_contain_text("token", timeout=30_000)
        title_box = title.bounding_box()
        chip_box = chip.bounding_box()
        assert title_box and chip_box, "thiếu tiêu đề/chip ngữ cảnh mobile"
        assert chip_box["y"] >= title_box["y"] + title_box["height"] - 1, \
            f"mobile: chip ngữ cảnh không xuống hàng riêng ({chip_box} vs {title_box})"
        # Footer 2 dòng: khối chip cao hơn 1 hàng chip đơn (~30px + gap).
        chips_box = page.locator(".chat-chips").bounding_box()
        assert chips_box and chips_box["height"] >= 50, \
            f"mobile: footer không ngắt 2 dòng (cao {chips_box})"
        strip = page.locator(".chat-right-strip")
        expect(strip).to_be_visible()
        strip_box = strip.bounding_box()
        assert strip_box and strip_box["y"] >= centre_box["y"], \
            "mobile: dải phải không nằm ở đáy"
        assert page.locator("main").inner_text(timeout=5_000).strip()
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_mobile_right_overlay_escape_closes_and_restores_focus(server):
    """Pha 3 Việc 1 mảng B (04/12/2026): overlay frame phải mobile phải
    đóng bằng Esc và trả focus về nút strip đã mở nó. Trước sửa Esc không
    đóng overlay (probe live: mobileOpen vẫn true sau Esc, focus rơi về
    body) — người dùng bàn phím kẹt trong overlay chỉ đóng được bằng chuột
    (bấm backdrop/nút đóng)."""
    playwright, browser, page, errors = _open_browser(
        viewport={"width": 390, "height": 844})
    try:
        _login(page, server)
        _open_session(page, server)
        strip_btn = page.locator(".chat-right-strip .chat-strip-btn").first
        strip_btn.wait_for(timeout=15_000)
        strip_btn.focus()
        page.keyboard.press("Enter")
        page.wait_for_selector(".chat-right.mobile-open", timeout=15_000)
        page.keyboard.press("Escape")
        page.wait_for_function(
            "() => !document.querySelector('.chat-right.mobile-open')",
            timeout=10_000)
        page.wait_for_function(
            "() => document.activeElement?.classList.contains('chat-strip-btn')",
            timeout=10_000)
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


# ---------------------------------------------------------------------------
# Lane chat-f1f2 (REDO-100 loop-fix): F1 — phiên mới tải được tin nhắn (không
# còn lỗi "ses"); F2 — luồng /event không nối lại thành vòng lặp nóng.
# ---------------------------------------------------------------------------


def test_chat_new_session_loads_messages_without_ses_error(server):
    """F1: bấm "+ Phiên mới" tạo phiên Kite (uuid hex) -> khung tin nhắn phải
    tải được (trạng thái trống, skeleton nhường chỗ nội dung), KHÔNG banner đỏ
    'Expected a string starting with "ses"'. Trước fix: FE gọi OpenCode bằng
    đúng uuid Kite nên loadMessages/loadSession 400, banner đỏ + trạng thái
    tải kẹt vĩnh viễn (UAT 01/12, đã tái hiện trên server scratch 8899)."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        _open_session(page, server)
        # Tin nhắn đã tải xong: skeleton bong bóng biến mất (trạng thái trống
        # hiện ContextCard), không còn banner đỏ hay vòng quay nào.
        expect(page.locator(".chat-msg-skeleton")).to_have_count(0, timeout=15_000)
        assert page.locator(".mantine-Loader-root").count() == 0, \
            "trang Chat còn vòng quay (Mantine Loader)"
        assert page.get_by_text('Expected a string starting with "ses"').count() == 0
        assert page.locator(".chat-scroll-inner .mantine-Alert-root").count() == 0
        # Ánh xạ đã về máy chủ: phiên Kite này nay có opencode_session_id thật.
        sessions = page.evaluate(
            "fetch('/api/chat/sessions').then(r => r.json()).then(j => j.sessions)")
        kite_id = page.url.rstrip("/").split("/")[-1]
        row = [s for s in sessions if s["kite_session_id"] == kite_id]
        assert row, f"không thấy phiên {kite_id} trong /api/chat/sessions"
        assert (row[0].get("opencode_session_id") or "").startswith("ses"), \
            f"phiên Kite chưa map sang session OpenCode thật: {row[0]}"
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)


def test_chat_event_stream_does_not_reconnect_in_a_loop(server):
    """F2: sau khi phiên đã ổn định, đứng yên 12 giây thì số lần gọi
    /api/opencode/api/event và GET danh sách session OpenCode phải KHÔNG
    tăng thêm (sau fix: /event 3 lần tất cả — mở stream, 1 lần sau ensure,
    1 lần sau khi ánh xạ về; danh sách 2 lần — mount + tạo phiên mới).
    Trước fix: useT() trả hàm mới mỗi lần render nên loadSessions đổi identity
    mỗi render -> effect gọi lại -> setSessions -> render -> ... và
    onSessionsChanged đổi theo -> useEffect SSE đóng/mở EventSource lại mỗi
    render (UAT đo 43 lần/10s idle; lane đo lại 157 lần /event trong ~24s
    trên server scratch). Tốc độ vòng lặp phụ thuộc tải VM (~0,25-13 lần/giây)
    nên test đo ĐỘ TĂNG trong 12s đứng yên thay vì đếm tuyệt đối trong cửa sổ
    cố định: sau fix độ tăng là 0 đúng nghĩa, trước fix luôn > 0.
    Stub /event giữ stream mở như OpenCode thật nên mọi lần gọi thêm đều là
    lỗi phía client, không phải server đóng stream."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        seen: list[str] = []
        page.on("request", lambda r: seen.append(r.url))
        page.goto(server["url"] + "/chat", timeout=60_000)
        new_session = page.get_by_role("button", name="Phiên mới", exact=True)
        new_session.wait_for(timeout=60_000)
        new_session.click()
        composer = page.get_by_placeholder("Mô tả việc cần làm hoặc đặt câu hỏi")
        composer.wait_for(timeout=60_000)
        # Chờ phiên ổn định (skeleton tin nhắn đã nhường chỗ nội dung — sau
        # fix chỉ 1-3s) rồi mới lấy mẫu 1; trước fix trạng thái tải không bao
        # giờ hết nên chờ tối đa 8s rồi đo tiếp (vòng lặp vẫn chạy trong cửa
        # sổ đo). Thêm 2s cho đuôi ensure.
        try:
            expect(page.locator(".chat-msg-skeleton")).to_have_count(0, timeout=8_000)
        except AssertionError:
            pass
        time.sleep(2)

        def counts():
            event = sum(1 for u in seen if "/api/opencode/api/event" in u)
            listed = sum(1 for u in seen if "/api/opencode/api/session?" in u)
            return event, listed

        ev1, li1 = counts()
        time.sleep(12)  # cửa sổ đo: 12s đứng yên, không thao tác
        ev2, li2 = counts()
        assert (ev2, li2) == (ev1, li1), \
            f"yêu cầu vẫn tăng trong 12s đứng yên: /event {ev1}->{ev2}, danh sách {li1}->{li2}"
        assert ev2 <= 4 and li2 <= 3, \
            f"số lần gọi tuyệt đối quá cao sau khi ổn định: /event {ev2}, danh sách {li2}"
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)



def test_chat_skeleton_then_content_no_spinner_rail_tokens(server):
    """Điểm 6 (03/12/2026): khi API lúc mount còn chậm, khung Chat + skeleton
    lịch sử/tin nhắn hiện ngay (không chờ info, không vòng quay); skeleton
    nhường chỗ nội dung thật; composer hiện trong lúc tin nhắn còn tải;
    rail rộng theo token panel 64/232; cột lịch sử mặc định 250px."""
    from playwright.sync_api import expect

    playwright, browser, page, errors = _open_browser()
    try:
        _login(page, server)
        # Ghi nhận trạng thái chờ NGAY TRONG TRANG bằng MutationObserver:
        # handler route chạy tuần tự trong driver nên nhịp poll của expect
        # có thể bỏ qua cửa sổ skeleton ngắn — bản ghi trong trang thì
        # không (mọi lần DOM đổi đều được ghi).
        page.add_init_script("""
          window.__chatProbe = {historySkeleton: false, msgSkeleton: false,
            maxSkelRows: 0, loaderSeen: false, composerWithSkeleton: false};
          const probe = () => {
            const p = window.__chatProbe;
            if (document.querySelector('.chat-history-skeleton')) p.historySkeleton = true;
            if (document.querySelector('.chat-msg-skeleton')) p.msgSkeleton = true;
            p.maxSkelRows = Math.max(p.maxSkelRows,
              document.querySelectorAll('.chat-skel-row').length);
            // Chỉ tính vòng quay TRONG trang Chat (.chat-page): vòng quay
            // cổng đăng nhập cấp App lúc khởi động nằm ngoài phạm vi trang
            // này (App.tsx — lane shell), không tính vào đây.
            if (document.querySelector('.chat-page .mantine-Loader-root')) p.loaderSeen = true;
            if (document.querySelector('.chat-msg-skeleton')
                && document.querySelector('.chat-composer textarea')) {
              p.composerWithSkeleton = true;
            }
          };
          const start = () => {
            new MutationObserver(probe).observe(document.documentElement,
              {childList: true, subtree: true});
            setInterval(probe, 50);
            probe();
          };
          if (document.documentElement) start();
          else document.addEventListener('DOMContentLoaded', start);
        """)

        def slower(route):
            time.sleep(3.0)
            route.continue_()

        page.route("**/api/chat/info", slower)
        page.route("**/api/chat/sessions", slower)
        page.route("**/api/opencode/api/session/*/message*", slower)
        page.goto(server["url"] + "/chat", wait_until="commit", timeout=60_000)
        # Skeleton nhường chỗ nội dung thật.
        expect(page.locator(".chat-history-skeleton")).to_have_count(0, timeout=30_000)
        new_session = page.get_by_role("button", name="Phiên mới", exact=True)
        new_session.wait_for(timeout=30_000)
        probe = page.evaluate("() => window.__chatProbe")
        assert probe["historySkeleton"], f"không thấy skeleton lịch sử lúc tải: {probe}"
        assert probe["maxSkelRows"] >= 3, \
            f"skeleton lịch sử thiếu hàng phiên: {probe}"
        assert not probe["loaderSeen"], "trang Chat còn vòng quay (Mantine Loader)"
        assert page.locator(".mantine-Loader-root").count() == 0, \
            "trang Chat còn vòng quay (Mantine Loader)"
        # Rail theo token: mặc định thu 64px, bấm mở thành 232px.
        rail = page.locator(".chat-rail")
        rail.wait_for(timeout=15_000)
        rail_box = rail.bounding_box()
        assert rail_box and abs(rail_box["width"] - 64) <= 1, \
            f"rail thu rộng {rail_box}, chờ 64px"
        tokens = page.evaluate("""() => {
          const cs = getComputedStyle(document.documentElement);
          return [cs.getPropertyValue('--kite-panel-w-expanded').trim(),
                  cs.getPropertyValue('--kite-panel-w-collapsed').trim()];
        }""")
        assert tokens == ["232px", "64px"], f"token panel sai: {tokens}"
        page.get_by_title("Mở panel").click()
        page.wait_for_function(
            "() => Math.abs(document.querySelector('.chat-rail')"
            ".getBoundingClientRect().width - 232) <= 1",
            timeout=10_000)
        # Cột lịch sử mặc định 250px (catalog §3).
        history_box = page.locator(".chat-history").bounding_box()
        assert history_box and abs(history_box["width"] - 250) <= 1, \
            f"cột lịch sử rộng {history_box}, chờ 250px"
        # Mở phiên mới: composer hiện trong lúc tin nhắn còn skeleton
        # (ensure + tải tin nhắn chạy nền, không chặn khung), rồi skeleton
        # nhường chỗ trạng thái trống thật.
        new_session.click()
        composer = page.get_by_placeholder("Mô tả việc cần làm hoặc đặt câu hỏi")
        composer.wait_for(timeout=30_000)
        expect(composer).to_be_visible()
        expect(page.locator(".chat-msg-skeleton")).to_have_count(0, timeout=30_000)
        probe = page.evaluate("() => window.__chatProbe")
        assert probe["msgSkeleton"], f"không thấy skeleton tin nhắn lúc tải: {probe}"
        assert probe["composerWithSkeleton"], \
            "composer không hiện cùng lúc skeleton tin nhắn (khung bị chặn)"
        assert not probe["loaderSeen"], "trang Chat còn vòng quay (Mantine Loader)"
        assert page.locator(".mantine-Loader-root").count() == 0, \
            "trang Chat còn vòng quay (Mantine Loader)"
    finally:
        _close_browser(playwright, browser)
    assert not errors, "\n".join(errors)
