"""Trang Cài đặt: bấm thật 4 mục đưa lại theo quyết định 5b (30/11) — đăng xuất
nơi khác, cập nhật Kite, dọn ổ đĩa, khởi động lại kite-workflow-worker — trên
Chrome thật qua KITE_PAGES_BROWSER, với back end giả như test_web_pages.py
(FakeOps + FakeGateway, không Kite thật, không gateway thật).

Khác test_web_pages ở chỗ FakeOps ở đây trả kế hoạch cập nhật/dọn dẹp có nội
dung thật (behind=2, 3 thư mục/1 GB) để nút Cập nhật/Dọn có cái để bấm, và
ctx.restart ghi lại lời gọi để kiểm đúng dịch vụ được khởi động lại.

Chạy: KITE_WEB_PAGES=1 KITE_PAGES_BROWSER=/opt/meta-chromium/chrome pytest
tests/poc/kaggle_worker/test_settings_page_e2e.py -q (cần web/dist đã build).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest
from playwright.sync_api import expect, sync_playwright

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


class SettingsFakeOps:
    """FakeOps của test_web, nhưng kế hoạch cập nhật/dọn dẹp có nội dung để
    nút Cập nhật/Dọn hiện ra (FakeOps gốc trả behind=0 và không có folders)."""

    def __init__(self):
        from tests.poc.kaggle_worker.test_web import FakeOps

        self._base = FakeOps()

    def __getattr__(self, name):
        return getattr(self._base, name)

    async def update_kite(self, confirm=False):
        if not confirm:
            return {"head": "abc1234def56", "target": "def5678abcd1",
                    "commits": ["def5678abcd1 sửa lỗi đăng nhập", "abc9999 thêm nút dọn dẹp"],
                    "behind": 2, "dirty": [], "notebook_changed": False}
        return {"started": True, "log": "/tmp/update.log",
                "note": "Kite đang kéo code, chạy test rồi khởi động lại"}

    async def cleanup(self, confirm=False, days=7):
        report = {"folders": 3, "size": "1 GB",
                  "biggest": ["500 MB /home/han/.kite/clones/x", "400 MB /home/han/.kite/lib/y"],
                  "removed": confirm}
        if confirm:
            report["freed"] = "1 GB"
            report["errors"] = []
        return report


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway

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
    ops = SettingsFakeOps()
    restarted: list[list[str]] = []

    async def restart(services):
        restarted.append(list(services))
        return {"ok": True}

    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=FakeGateway(),
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist, restart=restart)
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
           "password": PASSWORD, "restarted": restarted}
    web.should_exit = True
    thread.join(10)


def _settle(page):
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)


def _confirm_dialog(page, confirm_name: str, dialog_name: str):
    """Bấm nút xác nhận trong modal có tên dialog_name, rồi chờ modal đó
    unmount hẳn. Mantine Modal giữ node trong DOM ~100–200 ms lúc chạy exit
    transition sau khi đóng — không chờ detach thì dialog bước sau mở ra trong
    lúc dialog cũ còn đó, `get_by_role("dialog")` không scope sẽ gặp strict
    mode violation (2 dialog). Sửa ở test, không đụng code sản phẩm."""
    dialog = page.get_by_role("dialog", name=dialog_name)
    dialog.get_by_role("button", name=confirm_name, exact=True).click()
    expect(dialog).to_have_count(0, timeout=5_000)


def test_settings_restored_items(server):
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

            page.goto(server["url"] + "/settings")
            page.wait_for_url(f"{server['url']}/settings")
            _settle(page)

            # Vẫn đúng 4 khung đã duyệt, không thêm khung mới. (Khung Tài khoản
            # có hậu tố " — han" nên match không exact ở khung này.)
            expect(page.get_by_role("heading", name="Tài khoản")).to_be_visible()
            for title in ("Thông báo", "Hệ thống", "Giới hạn & Chi phí"):
                expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible()
            # 4 mục đưa lại đều có mặt, đúng khung: phiên trong Tài khoản,
            # cập nhật + dọn dẹp + restart worker trong Hệ thống.
            expect(page.get_by_text("Các nơi đang đăng nhập")).to_be_visible()
            expect(page.get_by_text("2 commit mới:")).to_be_visible()
            expect(page.get_by_text("3 thư mục · 1 GB")).to_be_visible()
            expect(page.get_by_role("button", name="Khởi động lại kite-workflow-worker")).to_be_visible()

            # (1) Đăng xuất nơi khác: xác nhận -> toast, phiên hiện tại vẫn còn.
            page.get_by_role("button", name="Đăng xuất nơi khác").click()
            expect(page.get_by_role("dialog", name="Đăng xuất mọi trình duyệt khác?")).to_contain_text("Đăng xuất mọi trình duyệt khác?")
            _confirm_dialog(page, "Đăng xuất", "Đăng xuất mọi trình duyệt khác?")
            expect(page.get_by_text("Đã đăng xuất các nơi khác")).to_be_visible(timeout=5_000)
            _settle(page)

            # (2) Cập nhật Kite: xác nhận -> kết quả chạy cập nhật hiện ra.
            page.get_by_role("button", name="Cập nhật", exact=True).click()
            expect(page.get_by_role("dialog", name="Cập nhật Kite?")).to_contain_text("Cập nhật Kite?")
            _confirm_dialog(page, "Cập nhật", "Cập nhật Kite?")
            expect(page.get_by_text("Kite đang kéo code, chạy test rồi khởi động lại", exact=True)).to_be_visible(timeout=5_000)
            expect(page.get_by_text("/tmp/update.log")).to_be_visible()
            _settle(page)

            # (3) Dọn ổ đĩa: xác nhận -> toast "Đã dọn".
            page.get_by_role("button", name="Dọn", exact=True).click()
            expect(page.get_by_role("dialog", name="Xóa các bản sao repo")).to_contain_text("Xóa các bản sao repo")
            _confirm_dialog(page, "Dọn", "Xóa các bản sao repo")
            expect(page.get_by_text("Đã dọn")).to_be_visible(timeout=5_000)
            _settle(page)

            # (4) Restart kite-workflow-worker: FakeOps có task LEASED nên lần
            # đầu BE trả 409 -> UI hiện nút "bất chấp"; bấm bất chấp -> restart
            # thật qua ctx.restart, toast thành công.
            page.get_by_role("button", name="Khởi động lại kite-workflow-worker").click()
            expect(page.get_by_role("dialog", name="Khởi động lại kite-workflow-worker?")).to_contain_text("Khởi động lại kite-workflow-worker?")
            _confirm_dialog(page, "Khởi động lại", "Khởi động lại kite-workflow-worker?")
            expect(page.get_by_text("Đang có task chạy", exact=True)).to_be_visible(timeout=5_000)
            page.get_by_role("button", name="Khởi động lại kite-workflow-worker bất chấp").click()
            expect(page.get_by_role("dialog", name="bất chấp?")).to_contain_text("bất chấp?")
            _confirm_dialog(page, "Khởi động lại bất chấp", "bất chấp?")
            expect(page.get_by_text("Đã khởi động lại")).to_be_visible(timeout=5_000)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
    assert server["restarted"] == [["kite-workflow-worker"]], server["restarted"]
