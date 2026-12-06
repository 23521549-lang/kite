"""Trang Cài đặt: bấm thật 4 mục đưa lại theo quyết định 5b (30/11) — đăng xuất
nơi khác, cập nhật Kite, dọn ổ đĩa, khởi động lại kite-workflow-worker — trên
Chrome thật qua KITE_PAGES_BROWSER, với back end giả như test_web_pages.py
(FakeOps + FakeGateway, không Kite thật, không gateway thật).

Khác test_web_pages ở chỗ FakeOps ở đây trả kế hoạch cập nhật/dọn dẹp có nội
dung thật (behind=2, 3 thư mục/1 GB) để nút Cập nhật/Dọn có cái để bấm, và
ctx.restart ghi lại lời gọi để kiểm đúng dịch vụ được khởi động lại.

Chạy: KITE_WEB_PAGES=1 KITE_PAGES_BROWSER=/opt/meta-chromium/chrome pytest
tests/poc/kaggle_worker/test_settings_page_e2e.py -q (cần web/dist đã build).

Các test thêm sau (lane cai-dat-e2e, REDO-100, gap-table §10): load + thứ tự
lưới 2 cột + 3 dòng Hệ thống thật; flow lưu giới hạn toàn hệ (P0-5(a));
ngưỡng ntfy không mất khi tắt ntfy (fix cai-dat-db); editor trần theo worker;
tái sinh mã khôi phục trên backend test local; smoke mobile 390px.

Lane r6-e2e (Việc 6, 02/12): luồng mã khôi phục đầy đủ — số "Còn X mã" trên
UI khớp GET /api/settings/security ở mọi bước, tạo bộ mới hiện đúng 10 mã,
đăng nhập bằng mã khôi phục tiêu đúng 1 mã (10 -> 9), dùng lại mã đó bị từ
chối. Mã thật chỉ nằm trong biến của test, không in vào log/báo cáo.

Lane r6-totp-ui (02/12): đổi app xác thực khi TOTP đang bật — reauth ->
khóa mới -> xác nhận; hủy giữa chừng giữ app cũ (confirm sau hủy 400);
đổi thật đá phiên thứ hai, app mới đăng nhập được, app cũ bị từ chối;
390px không tràn trong luồng. Khóa/mã thật chỉ trong bộ nhớ test.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time

import pytest
pytest.importorskip("playwright")  # job tests của CI không cài playwright; job web-pages có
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
    window.__kiteQuietFrames = running === 0 && !document.querySelector('.kite-skel') ? window.__kiteQuietFrames + 1 : 0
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

    async def update_kite(self, confirm=False, refresh=False):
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


def _start_server(ctx):
    """Khởi động uvicorn trên cổng tự do đầu tiên trong 8811-8820 (dải lane
    e2e Cài đặt). Thử bind trực tiếp từng cổng thay vì probe trước — probe
    rồi đóng có race với lane khác đang lấy cổng cùng lúc (đã gặp 30/11:
    uvicorn SystemExit 3 vì cổng bị chiếm giữa probe và bind).

    Dải 8811-8820 dùng chung cho cả 10 lane e2e chạy song song nên một lượt
    quét có thể gặp cả 10 cổng đều bận (đã gặp 30/11, load ~26: 4 test rớt
    ở fixture vì hết cổng) — quét lại tới hết hạn 120s thay vì bỏ cuộc ngay;
    mỗi lần bind trượt chỉ tốn ~0s (uvicorn thoát ngay với SystemExit 3, chỉ
    để lại PytestUnhandledThreadExceptionWarning vô hại)."""
    import uvicorn

    from poc.kaggle_worker.web.app import create_app

    deadline = time.monotonic() + 120
    while True:
        for port in range(8811, 8821):
            candidate = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1",
                                                       port=port, log_level="warning"))
            thread = threading.Thread(target=candidate.run, daemon=True)
            thread.start()
            start_deadline = time.monotonic() + 10
            while not candidate.started and time.monotonic() < start_deadline and thread.is_alive():
                time.sleep(0.05)
            if candidate.started:
                return candidate, thread, port
            candidate.should_exit = True
            thread.join(5)
        if time.monotonic() >= deadline:
            raise AssertionError("no free port in 8811-8820 for the test server (120s)")
        time.sleep(2)


@pytest.fixture
def server(tmp_path):
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway

    dist = ROOT / "web" / "dist"
    # Worktree dùng chung cho nhiều lane chạy song song: lane khác build lại
    # web/dist giữa chừng làm index.html vắng mặt vài giây (vite xóa dist
    # trước khi ghi) — chờ nó xuất hiện thay vì ERROR oan ở setup (gặp thật
    # 02/12, lane r6-e2e); hết 120s vẫn không có thì mới kết luận chưa build.
    dist_deadline = time.monotonic() + 120
    while not (dist / "index.html").is_file() and time.monotonic() < dist_deadline:
        time.sleep(2)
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
    web, thread, port = _start_server(ctx)
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)),
           "password": PASSWORD, "restarted": restarted}
    web.should_exit = True
    thread.join(10)


def _settle(page):
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=60_000)


def _confirm_dialog(page, confirm_name: str, dialog_name: str):
    """Bấm nút xác nhận trong modal có tên dialog_name, rồi chờ modal đó
    unmount hẳn. Mantine Modal giữ node trong DOM ~100–200 ms lúc chạy exit
    transition sau khi đóng — không chờ detach thì dialog bước sau mở ra trong
    lúc dialog cũ còn đó, `get_by_role("dialog")` không scope sẽ gặp strict
    mode violation (2 dialog). Sửa ở test, không đụng code sản phẩm."""
    dialog = page.get_by_role("dialog", name=dialog_name)
    dialog.get_by_role("button", name=confirm_name, exact=True).click()
    expect(dialog).to_have_count(0, timeout=15_000)


def _wait_toast_gone(page, text: str):
    """Chờ một toast biến mất hẳn trước khi bấm tiếp: Mantine xếp chồng
    toast cùng nội dung, nên toast cũ còn hiện mà toast mới cùng chữ đã lên
    thì `get_by_text` gặp strict mode violation (2 phần tử) — flake đã gặp
    ở test notify (lưu 2 lần cùng chữ "Đã lưu thông báo"). Sửa ở test,
    không đụng code sản phẩm."""
    expect(page.get_by_text(text)).to_have_count(0, timeout=15_000)


def _launch(playwright):
    own = os.environ.get("KITE_PAGES_BROWSER")
    return playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))


def _new_page(browser, errors, *, viewport=None, mobile=False):
    """Page mới đã gắn settle-script + thu lỗi console/page (như test gốc)."""
    if mobile:
        context = browser.new_context(viewport=viewport or {"width": 390, "height": 844},
                                      device_scale_factor=2, has_touch=True, is_mobile=True)
    else:
        context = browser.new_context(viewport=viewport or {"width": 1440, "height": 900})
    page = context.new_page()
    page.add_init_script(SETTLE_SCRIPT)
    page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
    page.on("console", lambda message: message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"{page.url}: console: {message.text}"))
    return page


def _goto_app(page, url):
    """goto tới khi SPA thật hiện: worktree dùng chung cho nhiều lane chạy
    song song — lane khác build lại web/dist giữa chừng thì server trả
    trang fallback MINI_PAGE trong vài giây (dist/index.html vắng mặt lúc
    vite đang ghi, index.html ghi cuối nên thấy SPA là assets đã đủ).
    Tải lại thay vì rớt test vì race môi trường (gặp thật 02/12, lane
    r6-e2e: dist bị build lại giữa test luồng mã khôi phục)."""
    for _attempt in range(12):
        page.goto(url)
        if page.get_by_text("Giao diện đầy đủ chưa sẵn sàng").count() == 0:
            return
        page.wait_for_timeout(5_000)
    raise AssertionError("SPA không hiện sau 60s — web/dist vẫn vắng mặt?")


def _login(page, server):
    _goto_app(page, server["url"] + "/")
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=30_000)


def _open_settings(page, server):
    _goto_app(page, server["url"] + "/settings")
    page.wait_for_url(f"{server['url']}/settings")
    _settle(page)


def _fetch_json(page, path):
    return page.evaluate(f"async () => (await fetch('{path}')).json()")


def _expect_codes_left(page, expected: int):
    """Số mã khôi phục còn lại: API GET /api/settings/security và chữ
    "Còn X mã" trên UI phải cùng bằng expected (FE hiện số từ API, không
    hard-code — Việc 6)."""
    security = _fetch_json(page, "/api/settings/security")
    assert security["totp_enabled"] is True, security
    assert security["recovery_codes_left"] == expected, \
        f"API recovery_codes_left={security['recovery_codes_left']}, expected {expected}"
    expect(page.get_by_text(f"Còn {expected} mã")).to_be_visible(timeout=10_000)


def _regen_recovery_codes(page, server) -> list[str]:
    """Bấm thật "Tạo bộ mới" -> mật khẩu + mã 2FA cửa sổ kế tiếp -> "Tái
    sinh mã khôi phục"; khẳng định lưới hiện đúng 10 mã phân biệt và trả
    danh sách mã cho test dùng tiếp (chỉ trong bộ nhớ test — không in ra
    log/báo cáo, không đưa vào thông điệp assert).

    Mã đăng nhập đã tiêu (login ghi totp_last, single-use) nên tái sinh
    phải dùng mã cửa sổ kế tiếp — verify_totp chấp nhận ±1 cửa sổ (dung
    sai lệch giờ), mã C+1 hợp lệ dù clock fixture đứng yên."""
    from poc.kaggle_worker.web import security as sec
    from tests.poc.kaggle_worker.test_web import NOW, SECRET

    next_code = sec.totp_code(SECRET, int(NOW // 30) + 1)
    page.get_by_role("button", name="Tạo bộ mới", exact=True).click()
    # Nhãn Mantine có dấu * bắt buộc nên lấy ô cuối (form tái sinh).
    page.locator('input[type="password"]').last.fill(server["password"])
    page.locator('input[inputmode="numeric"]').last.fill(next_code)
    page.get_by_role("button", name="Tái sinh mã khôi phục", exact=True).click()
    expect(page.get_by_text("Mã khôi phục mới — chỉ hiện lần này")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("Đã tái sinh 10 mã khôi phục mới")).to_be_visible()
    # Đếm mã trong đúng lưới tái sinh (.settings-recovery-codes — D-12 bỏ
    # alert cam, mã nằm trong lưới 2 cột; trang còn 2 <code> khác ở mục
    # Cập nhật/Dọn dẹp nên không đếm toàn trang).
    regen_grid = page.locator(".settings-recovery-codes")
    expect(regen_grid.locator("code")).to_have_count(10)
    codes = [text.strip() for text in regen_grid.locator("code").all_inner_texts()]
    assert len(codes) == 10 and len(set(codes)) == 10, "phải hiện đúng 10 mã khôi phục phân biệt"
    return codes


def _logout(page):
    """Đăng xuất thật qua menu user ở sidebar (bấm khối user cuối panel ->
    "Đăng xuất"), chờ form đăng nhập hiện lại và nav biến mất."""
    page.locator('.kite-side-user[title="han"]').click()
    page.get_by_role("menuitem", name="Đăng xuất", exact=True).click()
    expect(page.locator('input[autocomplete="username"]')).to_be_visible(timeout=15_000)
    expect(page.get_by_role("navigation")).to_have_count(0)


def _login_with_recovery(page, server, code: str, *, expect_success: bool = True):
    """Đăng nhập bằng mã khôi phục thay mã 2FA (link "Mất điện thoại? Dùng
    mã khôi phục" trên form đăng nhập). expect_success=False: khẳng định
    bị từ chối — alert lỗi 401 hiện ra, vẫn ở form đăng nhập, không có
    nav. Mã không bao giờ đưa vào thông điệp assert/log."""
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    recovery_input = page.locator('input[placeholder="XXXX-XXXX-XXXX"]')
    if recovery_input.count() == 0:
        page.get_by_text("Mất điện thoại? Dùng mã khôi phục", exact=True).click()
        recovery_input = page.locator('input[placeholder="XXXX-XXXX-XXXX"]')
    recovery_input.fill(code)
    page.get_by_role("button", name="Đăng nhập", exact=True).click()
    if expect_success:
        page.get_by_role("navigation").wait_for(timeout=30_000)
    else:
        expect(page.get_by_text("sai tên đăng nhập, mật khẩu hoặc mã 2FA")).to_be_visible(timeout=15_000)
        expect(page.get_by_role("navigation")).to_have_count(0)
        expect(page.locator('input[autocomplete="username"]')).to_be_visible()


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
            _goto_app(page, server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for()

            _goto_app(page, server["url"] + "/settings")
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


# --- Lane cai-dat-e2e (REDO-100, gap-table §10) ---------------------------
# Mỗi test dùng fixture server riêng (backend test local, secret giả) nên
# không rò trạng thái sang test khác; không chạm deploy 8801 chung.


def test_settings_loads_grid_order_and_system_rows(server):
    """Load: HTTP 200 + React mount, 0 lỗi; lưới 2 cột đúng thứ tự demo
    (trái Tài khoản/Hệ thống, phải Thông báo/Giới hạn & Chi phí); 3 dòng Hệ
    thống là số thật — phiên bản = commit git, Gateway đang chạy cổng 8787,
    Cơ sở dữ liệu "—" (không bịa Postgres/sao lưu)."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            resp = page.goto(server["url"] + "/")
            assert resp is not None and resp.status == 200, resp
            _login(page, server)
            resp = page.goto(server["url"] + "/settings")
            assert resp is not None and resp.status == 200, resp
            _open_settings(page, server)

            expect(page.get_by_role("heading", name="Cài đặt", exact=True)).to_be_visible()
            for title in ("Tài khoản", "Thông báo", "Hệ thống", "Giới hạn & Chi phí"):
                expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible()
            # Không kẹt tải: các ô giới hạn toàn hệ đã nhập được (không disabled).
            expect(page.get_by_label("Trần chi mỗi ngày (USD)", exact=True)).to_be_enabled()

            boxes = {t: page.get_by_role("heading", name=t, exact=True).bounding_box()
                     for t in ("Tài khoản", "Hệ thống", "Thông báo", "Giới hạn & Chi phí")}
            assert all(boxes.values()), boxes
            # Cùng cột trái / cùng cột phải, cột phải nằm phải hẳn cột trái.
            assert abs(boxes["Tài khoản"]["x"] - boxes["Hệ thống"]["x"]) < 50, boxes
            assert abs(boxes["Thông báo"]["x"] - boxes["Giới hạn & Chi phí"]["x"]) < 50, boxes
            assert boxes["Thông báo"]["x"] - boxes["Tài khoản"]["x"] > 200, boxes
            # Hệ thống dưới Tài khoản, Giới hạn dưới Thông báo.
            assert boxes["Hệ thống"]["y"] > boxes["Tài khoản"]["y"] + 100, boxes
            assert boxes["Giới hạn & Chi phí"]["y"] > boxes["Thông báo"]["y"] + 100, boxes

            # Phiên bản = commit git thật của worktree (98556b8), không "1.4.2".
            expect(page.get_by_text("98556b8")).to_be_visible()
            expect(page.get_by_text("1.4.2")).to_have_count(0)
            expect(page.get_by_text("Đang chạy · cổng 8787 nội bộ")).to_be_visible()
            db_row = page.locator("tr", has_text="Cơ sở dữ liệu")
            expect(db_row).to_have_count(1)
            expect(db_row).to_contain_text("—")
            expect(page.get_by_role("button", name="Khởi động lại gateway")).to_be_visible()
            expect(page.get_by_role("button", name="Sao lưu cấu hình")).to_be_visible()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_global_limits_save_flow(server):
    """Khối giới hạn toàn hệ P0-5(a): 4 ô 10/150/30/75 + nút Lưu giới hạn;
    lưu xong toast + server-side đúng + 2 thanh tiến độ hiện; quota 0 vô
    hiệu nút Lưu; trần theo worker không bị đụng."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            _login(page, server)
            _open_settings(page, server)

            daily = page.get_by_label("Trần chi mỗi ngày (USD)", exact=True)
            monthly = page.get_by_label("Trần chi mỗi tháng (USD)", exact=True)
            quota = page.get_by_label("Trần quota Kaggle (giờ / tuần)", exact=True)
            warn = page.get_by_label("Cảnh báo khi đạt (% trần tháng)", exact=True)
            expect(daily).to_have_value("")
            expect(monthly).to_have_value("")
            expect(quota).to_have_value("")
            expect(warn).to_have_value("80")
            # Chưa đặt trần: chưa có thanh tiến độ nào, chỉ có chữ "chưa đặt trần".
            expect(page.get_by_role("progressbar")).to_have_count(0)
            expect(page.get_by_text("chưa đặt trần")).to_have_count(2)

            save_btn = page.get_by_role("button", name="Lưu giới hạn", exact=True)
            expect(save_btn).to_be_disabled()
            for inp, val in ((daily, "10"), (monthly, "150"), (quota, "30"), (warn, "75")):
                inp.fill(val)
            expect(save_btn).to_be_enabled()
            save_btn.click()
            expect(page.get_by_text("Đã lưu giới hạn toàn hệ")).to_be_visible(timeout=10_000)
            _settle(page)

            limits = _fetch_json(page, "/api/settings/limits")
            assert limits["system"] == {"daily_usd": 10.0, "monthly_usd": 150.0,
                                        "kaggle_quota_hours": 30.0, "warn_pct": 75.0,
                                        "corrupt": False}, limits["system"]
            assert limits["progress"]["monthly_cap_usd"] == 150.0, limits["progress"]
            assert limits["progress"]["kaggle_quota_hours"] == 30.0, limits["progress"]
            kaggle_row = [p for p in limits["providers"] if p["id"] == "kaggle-han"][0]
            assert kaggle_row["kaggle_quota_hours"] == 30, kaggle_row

            # 2 thanh tiến độ hiện với đúng số: chi 0/150, quota 0/30 giờ.
            expect(page.get_by_role("progressbar")).to_have_count(2)
            expect(page.get_by_text("$0,00 / $150")).to_be_visible()
            expect(page.get_by_text("0 / 30 giờ")).to_be_visible()

            # Validation: quota 0 vô hiệu nút Lưu; đổi sang giá trị hợp lệ
            # khác giá trị đã lưu thì bật lại; trả đúng giá trị đã lưu (hết
            # dirty) thì nút lại tắt — đó là hành vi đúng, không phải lỗi.
            quota.fill("0")
            expect(save_btn).to_be_disabled()
            quota.fill("31")
            expect(save_btn).to_be_enabled()
            quota.fill("30")
            expect(save_btn).to_be_disabled()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_notify_threshold_survives_disable(server):
    """Fix cai-dat-db: ngưỡng ntfy đã lưu không mất khi tắt ntfy.
    Bật ntfy (server + topic giả) -> ngưỡng 90 -> lưu -> tắt -> lưu ->
    GET vẫn 90, ntfy tắt. Ô ngưỡng vô hiệu khi ntfy tắt nhưng giữ số 90."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            _login(page, server)
            _open_settings(page, server)

            notif = _fetch_json(page, "/api/settings/notifications")
            assert notif["enabled"] is False and notif["near_cap_pct"] == 80, notif
            threshold = page.get_by_label("Ngưỡng cảnh báo sớm (% trần relay)")
            expect(threshold).to_be_disabled()
            expect(threshold).to_have_value("80")
            save_btn = page.get_by_role("button", name="Lưu thông báo", exact=True)
            expect(save_btn).to_be_disabled()
            switches = [page.get_by_role("switch", name=name)
                        for name in ("Task xong hoặc lỗi", "Có việc chờ duyệt",
                                     "Chạm ngưỡng cảnh báo chi phí")]
            for sw in switches:
                expect(sw).not_to_be_checked()

            # Bật ntfy: 3 toggle dùng chung một công tắc nên bật 1 là cả 3 bật.
            page.get_by_label("Máy chủ ntfy").fill("https://ntfy.sh")
            page.get_by_label("Topic").fill("kite-test-e2e")
            # Switch Mantine: input ẩn dưới track nên click thường bị track
            # chặn pointer events — dùng force=True như script shots của VIS.
            switches[0].click(force=True)
            for sw in switches:
                expect(sw).to_be_checked()
            expect(threshold).to_be_enabled()
            threshold.fill("90")
            expect(save_btn).to_be_enabled()
            save_btn.click()
            expect(page.get_by_text("Đã lưu thông báo")).to_be_visible(timeout=10_000)
            _wait_toast_gone(page, "Đã lưu thông báo")
            _settle(page)
            notif = _fetch_json(page, "/api/settings/notifications")
            assert notif["enabled"] is True and notif["near_cap_pct"] == 90, notif

            # Tắt ntfy rồi lưu lại: ngưỡng 90 phải còn, không reset về 80.
            switches[0].click(force=True)
            for sw in switches:
                expect(sw).not_to_be_checked()
            expect(threshold).to_be_disabled()
            expect(threshold).to_have_value("90")
            expect(save_btn).to_be_enabled()
            save_btn.click()
            expect(page.get_by_text("Đã lưu thông báo")).to_be_visible(timeout=10_000)
            _settle(page)
            notif = _fetch_json(page, "/api/settings/notifications")
            assert notif["enabled"] is False, notif
            assert notif["near_cap_pct"] == 90, notif
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_per_worker_quota_editor(server):
    """Editor trần theo worker vẫn sống dưới khối toàn hệ: fixture không có
    worker relay -> Empty; QuotaEditor kaggle-han 30 -> 31 lưu được, server-side
    đúng, khối toàn hệ không bị đụng."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            _login(page, server)
            _open_settings(page, server)

            expect(page.get_by_text("Chưa có worker relay nào để đặt trần.")).to_be_visible()
            expect(page.get_by_role("heading", name="Quota Kaggle", exact=True)).to_be_visible()
            quota = page.get_by_label("Trần quota (giờ/tuần)", exact=True)
            expect(quota).to_have_value("30")
            quota.fill("31")
            page.get_by_role("button", name="Lưu", exact=True).click()
            expect(page.get_by_text("Đã lưu trần quota Kaggle — cần khởi động lại gateway để áp dụng")).to_be_visible(timeout=10_000)
            _settle(page)

            limits = _fetch_json(page, "/api/settings/limits")
            kaggle_row = [p for p in limits["providers"] if p["id"] == "kaggle-han"][0]
            assert kaggle_row["kaggle_quota_hours"] == 31, kaggle_row
            assert limits["system"] == {"daily_usd": None, "monthly_usd": None,
                                        "kaggle_quota_hours": None, "warn_pct": 80.0,
                                        "corrupt": False}, limits["system"]
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_regen_recovery_codes_local_fixture(server):
    """TOTP đã bật (fixture local, không chạm deploy chung): toggle hiển thị
    disabled + 'Còn 0 mã' khớp API; tái sinh bằng mật khẩu + mã 2FA -> hiện
    1 lần đúng 10 mã (thống nhất 10 ở cả hai đường, quyết Thuận 02/12) và
    số còn lại trên UI/API cùng thành 10 ngay, không đợi tải lại trang."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            _login(page, server)
            _open_settings(page, server)

            expect(page.get_by_text("Xác thực 2 lớp (TOTP)")).to_be_visible()
            expect(page.get_by_text("Đang bật · thêm mã 6 số từ ứng dụng xác thực khi đăng nhập")).to_be_visible()
            totp_switch = page.get_by_role("switch", name="Xác thực 2 lớp đang bật")
            expect(totp_switch).to_be_checked()
            expect(totp_switch).to_be_disabled()
            _expect_codes_left(page, 0)

            _regen_recovery_codes(page, server)
            _expect_codes_left(page, 10)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_recovery_code_login_consumes_once(server):
    """Luồng đầy đủ mã khôi phục (Việc 6): tạo bộ mới 10 mã -> đăng xuất
    thật -> đăng nhập bằng 1 mã khôi phục thay TOTP thành công, số còn lại
    10 -> 9 (UI khớp API) -> đăng xuất -> dùng lại đúng mã đó bị từ chối
    (alert 401, vẫn ở form đăng nhập, không tiêu thêm mã) -> mã khác trong
    bộ vẫn đăng nhập được (9 -> 8), chứng minh lần từ chối không phá bộ mã
    và mỗi mã chỉ dùng đúng một lần."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = _new_page(browser, errors)
            _login(page, server)
            _open_settings(page, server)
            _expect_codes_left(page, 0)

            codes = _regen_recovery_codes(page, server)
            _expect_codes_left(page, 10)

            _logout(page)
            _login_with_recovery(page, server, codes[0])
            _open_settings(page, server)
            _expect_codes_left(page, 9)

            _logout(page)
            _login_with_recovery(page, server, codes[0], expect_success=False)

            _login_with_recovery(page, server, codes[1])
            _open_settings(page, server)
            _expect_codes_left(page, 8)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


@pytest.fixture
def server_realclock(tmp_path):
    """Như `server` nhưng đồng hồ THẬT: fixture đóng băng NOW chỉ cho phép
    2 mã TOTP hợp lệ (C, C+1) nên không tái sinh được lần 2 khi đã có
    phiên khác — test thông báo phiên cần 3 mã ở 3 cửa sổ liên tiếp."""
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import PASSWORD, SECRET, FakeGateway

    dist = ROOT / "web" / "dist"
    dist_deadline = time.monotonic() + 120
    while not (dist / "index.html").is_file() and time.monotonic() < dist_deadline:
        time.sleep(2)
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm run build"
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=time.time)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: SettingsFakeOps(),
                     gateway=FakeGateway(), clock=time.time, events_every=0.05,
                     secure_cookies=False, dist=dist)
    web, thread, port = _start_server(ctx)
    yield {"url": f"http://localhost:{port}", "password": PASSWORD}
    web.should_exit = True
    thread.join(10)


def _mint_window_code(secret: str | None = None) -> str:
    """Chờ tới đầu cửa sổ 30s kế tiếp rồi mint mã của cửa sổ đó — mỗi mã
    TOTP chỉ dùng đúng một lần (totp_last), nên mỗi lần submit phải ở một
    cửa sổ mới. `secret` mặc định là khóa fixture; test đổi app truyền
    khóa mới đọc từ UI (chỉ nằm trong bộ nhớ test)."""
    from poc.kaggle_worker.web import security as sec
    from tests.poc.kaggle_worker.test_web import SECRET

    now = time.time()
    time.sleep((int(now // 30) + 1) * 30 - now + 0.2)
    return sec.totp_code(secret or SECRET, int(time.time() // 30))


def _login_realclock(page, server, secret: str | None = None):
    _goto_app(page, server["url"] + "/")
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(_mint_window_code(secret), delay=80)
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=30_000)


def _login_realclock_rejected(page, server, secret: str):
    """Đăng nhập bằng mã của `secret` phải bị từ chối: alert 401 hiện ra,
    vẫn ở form đăng nhập, không có nav. Mã không đưa vào thông điệp assert."""
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(_mint_window_code(secret), delay=80)
    page.get_by_role("button", name="Đăng nhập", exact=True).click()
    expect(page.get_by_text("sai tên đăng nhập, mật khẩu hoặc mã 2FA")).to_be_visible(timeout=15_000)
    expect(page.get_by_role("navigation")).to_have_count(0)
    expect(page.locator('input[autocomplete="username"]')).to_be_visible()


def _begin_rotate(page, server, old_secret: str) -> str:
    """Bấm thật "Đổi app xác thực" -> mật khẩu + mã 2FA hiện tại (reauth
    của totpBegin) -> "Tạo khóa mới"; khẳng định khối khóa chờ hiện khóa
    mới khác khóa cũ + link otpauth + ghi chú app cũ còn hiệu lực, trả
    khóa mới cho test sinh mã (chỉ trong bộ nhớ test — không in ra
    log/báo cáo, không đưa vào thông điệp assert)."""
    page.get_by_role("button", name="Đổi app xác thực", exact=True).click()
    expect(page.get_by_text("Đổi app cần nhập lại mật khẩu + mã 2FA hiện tại")).to_be_visible(timeout=10_000)
    widths = page.evaluate("({sw: document.documentElement.scrollWidth, "
                           "cw: document.documentElement.clientWidth})")
    assert widths["sw"] <= widths["cw"] + 1, widths
    page.locator('input[type="password"]').last.fill(server["password"])
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(_mint_window_code(old_secret), delay=80)
    with page.expect_response(
            lambda r: "/api/auth/totp/begin" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Tạo khóa mới", exact=True).click()
    assert resp_info.value.status == 200, f"totp begin status={resp_info.value.status}"
    expect(page.get_by_text("Thêm khóa này vào app xác thực")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("App cũ vẫn đăng nhập được tới khi bạn xác nhận")).to_be_visible()
    secret_el = page.locator(".settings-totp-secret")
    expect(secret_el).to_be_visible()
    new_secret = secret_el.inner_text().strip()
    assert len(new_secret) >= 16 and new_secret != old_secret, "khóa chờ phải là khóa mới khác khóa cũ"
    href = page.get_by_role("link", name="Mở trong app xác thực", exact=True).get_attribute("href")
    assert href is not None and href.startswith("otpauth://totp/"), "link mở app xác thực phải là otpauth URI"
    return new_secret


def _confirm_rotate(page, new_secret: str) -> list[str]:
    """Nhập mã sinh từ khóa mới -> "Xác nhận"; khẳng định response confirm
    đá đúng 1 phiên khác + cấp đúng 10 mã phân biệt, lưới trên UI khớp
    response và thông báo phiên hiện ra. Trả danh sách mã (bộ nhớ test).
    Trước mã đúng: một mã sai phải bị 400, khối khóa chờ vẫn nguyên để
    nhập lại (mã sai đếm vào bộ đếm khóa tài khoản như đăng nhập sai —
    xác nhận đúng sau đó xóa bộ đếm)."""
    from poc.kaggle_worker.web import security as sec

    counter = int(time.time() // 30)
    valid = {sec.totp_code(new_secret, counter + off) for off in (-1, 0, 1)}
    wrong = next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(wrong, delay=80)
    with page.expect_response(
            lambda r: "/api/auth/totp/confirm" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Xác nhận", exact=True).click()
    assert resp_info.value.status == 400, f"confirm mã sai phải 400, got {resp_info.value.status}"
    expect(page.get_by_text("mã chưa đúng; kiểm tra giờ trên điện thoại")).to_be_visible(timeout=10_000)
    expect(page.get_by_text("Thêm khóa này vào app xác thực")).to_be_visible()

    page.locator('input[inputmode="numeric"]').last.fill("")
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(sec.totp_code(new_secret, int(time.time() // 30)), delay=80)
    with page.expect_response(
            lambda r: "/api/auth/totp/confirm" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Xác nhận", exact=True).click()
    resp = resp_info.value
    assert resp.status == 200, f"totp confirm status={resp.status}"
    payload = resp.json()
    assert payload.get("other_sessions_closed") == 1, \
        f"other_sessions_closed={payload.get('other_sessions_closed')}, expected 1"
    codes = payload.get("recovery_codes") or []
    assert len(codes) == 10 and len(set(codes)) == 10, "confirm phải cấp đúng 10 mã khôi phục phân biệt"
    expect(page.get_by_text("Mã khôi phục mới — chỉ hiện lần này")).to_be_visible(timeout=15_000)
    expect(page.get_by_text("Các phiên đăng nhập khác đã bị đăng xuất", exact=True)).to_be_visible(timeout=15_000)
    grid = page.locator(".settings-recovery-codes")
    expect(grid.locator("code")).to_have_count(10, timeout=15_000)
    shown = [text.strip() for text in grid.locator("code").all_inner_texts()]
    assert shown == codes, "lưới mã trên UI phải khớp recovery_codes của response confirm"
    return codes


def _regen_realclock(page, server, prev_codes=None) -> list[str]:
    page.get_by_role("button", name="Tạo bộ mới", exact=True).click()
    page.locator('input[type="password"]').last.fill(server["password"])
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(_mint_window_code(), delay=80)
    # Chờ đúng response tái sinh rồi mới đọc lưới: tiêu đề + lưới 10 của
    # lần trước đã hiện sẵn, đọc sớm sẽ lấy mã cũ (đã tiêu) — flake thật
    # đã gặp ở lane r6-syn.
    with page.expect_response(
            lambda r: "/api/settings/recovery-codes" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Tái sinh mã khôi phục", exact=True).click()
    assert resp_info.value.status == 200, f"regen status={resp_info.value.status}"
    expect(page.get_by_text("Mã khôi phục mới — chỉ hiện lần này")).to_be_visible(timeout=15_000)
    regen_grid = page.locator(".settings-recovery-codes")
    expect(regen_grid.locator("code")).to_have_count(10, timeout=15_000)
    if prev_codes:
        page.wait_for_function(
            "(prev) => { const els = document.querySelectorAll('.settings-recovery-codes code');"
            " return els.length === 10 && els[0].textContent.trim() !== prev }",
            arg=prev_codes[0], timeout=15_000)
    codes = [text.strip() for text in regen_grid.locator("code").all_inner_texts()]
    assert len(codes) == 10 and len(set(codes)) == 10, "phải hiện đúng 10 mã khôi phục phân biệt"
    return codes


def test_settings_regen_closes_other_sessions_notice(server_realclock):
    """Tái sinh mã khi có phiên khác đang đăng nhập: trang Cài đặt hiện
    đúng 10 mã mới + thông báo ngắn "Các phiên đăng nhập khác đã bị đăng
    xuất" (other_sessions_closed > 0), và phiên kia thật sự bị đá
    (/api/auth/me -> 401) trong khi phiên đang thao tác vẫn sống. Tái
    sinh khi không có phiên khác thì không hiện thông báo."""
    errors: list[str] = []
    notice_text = "Các phiên đăng nhập khác đã bị đăng xuất"
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page_a = _new_page(browser, errors)
            _login_realclock(page_a, server_realclock)
            _open_settings(page_a, server_realclock)

            codes = _regen_realclock(page_a, server_realclock)
            expect(page_a.get_by_text(notice_text, exact=True)).to_have_count(0)

            page_b = _new_page(browser, errors)
            _goto_app(page_b, server_realclock["url"] + "/")
            _login_with_recovery(page_b, server_realclock, codes[0])
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            _regen_realclock(page_a, server_realclock, prev_codes=codes)
            expect(page_a.get_by_text(notice_text, exact=True)).to_be_visible(timeout=15_000)
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 401
            assert page_a.evaluate("async () => (await fetch('/api/auth/me')).status") == 200
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_totp_rotate_app_flow(server_realclock):
    """Đổi app xác thực khi TOTP đang bật (lane r6-totp-ui): nút "Đổi app
    xác thực" -> reauth mật khẩu + mã hiện tại -> khóa mới. Hủy giữa
    chừng: khóa chờ bị xóa ở BE (confirm sau hủy -> 400), app cũ và mọi
    phiên vẫn nguyên. Đổi thật: xác nhận bằng mã sinh từ khóa mới ->
    đúng 10 mã khôi phục mới + thông báo phiên, phiên thứ hai bị đá 401,
    đăng nhập lại bằng mã app mới được còn mã app cũ bị từ chối. Khối
    khóa chờ + lưới mã ở 390px không tràn ngang."""
    from poc.kaggle_worker.web import security as sec
    from tests.poc.kaggle_worker.test_web import SECRET

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page_a = _new_page(browser, errors)
            _login_realclock(page_a, server_realclock)
            _open_settings(page_a, server_realclock)
            expect(page_a.get_by_role("button", name="Đổi app xác thực", exact=True)).to_be_visible()
            _expect_codes_left(page_a, 0)

            # Phiên thứ hai đăng nhập bằng app cũ — phải sống qua hủy, chết sau đổi thật.
            page_b = _new_page(browser, errors)
            _login_realclock(page_b, server_realclock)
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            # --- Hủy giữa chừng: không đổi trạng thái đăng nhập nào.
            cancelled_secret = _begin_rotate(page_a, server_realclock, SECRET)
            with page_a.expect_response(
                    lambda r: "/api/auth/totp/cancel" in r.url and r.request.method == "POST",
                    timeout=30_000) as resp_info:
                page_a.get_by_role("button", name="Thôi", exact=True).click()
            assert resp_info.value.status == 200, f"totp cancel status={resp_info.value.status}"
            expect(page_a.get_by_text("Đã hủy đổi app — app cũ vẫn hiệu lực")).to_be_visible(timeout=10_000)
            expect(page_a.locator(".settings-totp-secret")).to_have_count(0)
            expect(page_a.get_by_role("button", name="Đổi app xác thực", exact=True)).to_be_visible()
            # Khóa vừa hủy không xác nhận được nữa (khóa chờ đã bị xóa ở BE).
            confirm_after_cancel = page_a.evaluate(
                """async (code) => {
                  const me = await (await fetch('/api/auth/me')).json()
                  const r = await fetch('/api/auth/totp/confirm', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'x-csrf-token': me.csrf},
                    body: JSON.stringify({code}),
                  })
                  return r.status
                }""",
                sec.totp_code(cancelled_secret, int(time.time() // 30)),
            )
            assert confirm_after_cancel == 400, f"confirm sau hủy phải 400, got {confirm_after_cancel}"
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 200
            assert page_a.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            # --- Đổi thật, kiểm tràn ngang ở 390px ngay trong luồng.
            new_secret = _begin_rotate(page_a, server_realclock, SECRET)
            assert new_secret != cancelled_secret, "begin lần 2 phải sinh khóa chờ mới, không dùng lại khóa đã hủy"
            page_a.set_viewport_size({"width": 390, "height": 844})
            widths = page_a.evaluate("({sw: document.documentElement.scrollWidth, "
                                      "cw: document.documentElement.clientWidth})")
            assert widths["sw"] <= widths["cw"] + 1, widths
            expect(page_a.locator(".settings-totp-secret")).to_be_visible()

            _confirm_rotate(page_a, new_secret)
            widths = page_a.evaluate("({sw: document.documentElement.scrollWidth, "
                                      "cw: document.documentElement.clientWidth})")
            assert widths["sw"] <= widths["cw"] + 1, widths
            _expect_codes_left(page_a, 10)
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 401
            assert page_a.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            # --- Đăng nhập lại: mã app cũ bị từ chối, mã app mới vào được.
            page_a.set_viewport_size({"width": 1440, "height": 900})
            _logout(page_a)
            _login_realclock_rejected(page_a, server_realclock, SECRET)
            _login_realclock(page_a, server_realclock, secret=new_secret)
            _open_settings(page_a, server_realclock)
            _expect_codes_left(page_a, 10)
            expect(page_a.get_by_role("button", name="Đổi app xác thực", exact=True)).to_be_visible()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def _expect_rotation_pending_block(page, pending_secret: str):
    """Sau reload giữa lúc chờ xác nhận đổi app: khối chờ hiện chữ rõ app
    cũ còn hiệu lực + ghi chú khóa chỉ hiện 1 lần; khóa chờ và link
    otpauth không xuất hiện lại ở bất cứ đâu (DOM lẫn JSON security);
    nút "Đổi app xác thực" ẩn trong lúc chờ (muốn khóa mới: hủy trước
    rồi begin lại qua reauth). Khóa chờ chỉ dùng để khẳng định vắng mặt,
    không đưa vào thông điệp assert."""
    expect(page.locator(".settings-totp-rotation-pending")).to_be_visible(timeout=15_000)
    expect(page.get_by_text("Đang chờ xác nhận app xác thực mới — app cũ vẫn dùng được tới khi xác nhận")).to_be_visible()
    expect(page.get_by_text("Khóa thiết lập chỉ hiện một lần lúc tạo khóa mới")).to_be_visible()
    expect(page.locator(".settings-totp-secret")).to_have_count(0)
    expect(page.get_by_role("link", name="Mở trong app xác thực", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Đổi app xác thực", exact=True)).to_have_count(0)
    assert pending_secret not in page.content(), "khóa chờ không được hiện lại sau reload"
    security = _fetch_json(page, "/api/settings/security")
    assert security["totp_rotation_pending"] is True, security
    assert pending_secret not in json.dumps(security), "security không được chứa khóa chờ"


def _confirm_after_reload(page, new_secret: str) -> list[str]:
    """Xác nhận đổi app từ khối chờ khôi phục sau reload (không có khóa
    trên màn hình): mã sai bị 400 và khối chờ vẫn nguyên để nhập lại; mã
    đúng mint ở đầu cửa sổ 30s kế tiếp, gõ 80ms/ký tự, submit 1 lần ->
    200, đá đúng 1 phiên khác, cấp đúng 10 mã khớp lưới UI, khối chờ
    biến mất. Trả danh sách mã (bộ nhớ test)."""
    from poc.kaggle_worker.web import security as sec

    counter = int(time.time() // 30)
    valid = {sec.totp_code(new_secret, counter + off) for off in (-1, 0, 1)}
    wrong = next(c for c in ("000000", "111111", "222222", "333333") if c not in valid)
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(wrong, delay=80)
    with page.expect_response(
            lambda r: "/api/auth/totp/confirm" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Xác nhận", exact=True).click()
    assert resp_info.value.status == 400, f"confirm mã sai phải 400, got {resp_info.value.status}"
    expect(page.get_by_text("mã chưa đúng; kiểm tra giờ trên điện thoại")).to_be_visible(timeout=10_000)
    expect(page.locator(".settings-totp-rotation-pending")).to_be_visible()

    page.locator('input[inputmode="numeric"]').last.fill("")
    page.locator('input[inputmode="numeric"]').last.click()
    page.keyboard.type(_mint_window_code(new_secret), delay=80)
    with page.expect_response(
            lambda r: "/api/auth/totp/confirm" in r.url and r.request.method == "POST",
            timeout=30_000) as resp_info:
        page.get_by_role("button", name="Xác nhận", exact=True).click()
    resp = resp_info.value
    assert resp.status == 200, f"totp confirm status={resp.status}"
    payload = resp.json()
    assert payload.get("other_sessions_closed") == 1, \
        f"other_sessions_closed={payload.get('other_sessions_closed')}, expected 1"
    codes = payload.get("recovery_codes") or []
    assert len(codes) == 10 and len(set(codes)) == 10, "confirm phải cấp đúng 10 mã khôi phục phân biệt"
    expect(page.get_by_text("Mã khôi phục mới — chỉ hiện lần này")).to_be_visible(timeout=15_000)
    expect(page.get_by_text("Các phiên đăng nhập khác đã bị đăng xuất", exact=True)).to_be_visible(timeout=15_000)
    grid = page.locator(".settings-recovery-codes")
    expect(grid.locator("code")).to_have_count(10, timeout=15_000)
    shown = [text.strip() for text in grid.locator("code").all_inner_texts()]
    assert shown == codes, "lưới mã trên UI phải khớp recovery_codes của response confirm"
    expect(page.locator(".settings-totp-rotation-pending")).to_have_count(0)
    return codes


def test_settings_totp_rotation_pending_survives_reload(server_realclock):
    """Trạng thái chờ đổi app sau reload (lane r6-totp-pending): begin
    đổi app rồi tải lại trang Cài đặt -> khối chờ hiện lại nhờ
    totp_rotation_pending (bool) mà không lộ khóa/otpauth. Hủy sau
    reload: khối chờ mất, app cũ nguyên vẹn (phiên thứ hai đăng nhập
    bằng app cũ trong lúc chờ vẫn sống, confirm sau hủy -> 400). Xác
    nhận bằng mã app mới sau reload: đổi thành công, đúng 10 mã mới,
    phiên thứ hai bị đá 401, đăng nhập lại bằng app mới được còn app
    cũ bị từ chối."""
    from poc.kaggle_worker.web import security as sec
    from tests.poc.kaggle_worker.test_web import SECRET

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page_a = _new_page(browser, errors)
            _login_realclock(page_a, server_realclock)
            _open_settings(page_a, server_realclock)
            security = _fetch_json(page_a, "/api/settings/security")
            assert security["totp_rotation_pending"] is False, security
            expect(page_a.locator(".settings-totp-rotation-pending")).to_have_count(0)

            # --- Hủy sau reload: khối chờ mất, không đổi trạng thái nào.
            cancelled_secret = _begin_rotate(page_a, server_realclock, SECRET)
            _open_settings(page_a, server_realclock)   # tải lại trang: state local mất
            _expect_rotation_pending_block(page_a, cancelled_secret)

            # App cũ vẫn đăng nhập được trong lúc chờ xác nhận.
            page_b = _new_page(browser, errors)
            _login_realclock(page_b, server_realclock)
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            with page_a.expect_response(
                    lambda r: "/api/auth/totp/cancel" in r.url and r.request.method == "POST",
                    timeout=30_000) as resp_info:
                page_a.get_by_role("button", name="Thôi", exact=True).click()
            assert resp_info.value.status == 200, f"totp cancel status={resp_info.value.status}"
            expect(page_a.get_by_text("Đã hủy đổi app — app cũ vẫn hiệu lực")).to_be_visible(timeout=10_000)
            expect(page_a.locator(".settings-totp-rotation-pending")).to_have_count(0, timeout=15_000)
            expect(page_a.get_by_role("button", name="Đổi app xác thực", exact=True)).to_be_visible()
            security = _fetch_json(page_a, "/api/settings/security")
            assert security["totp_rotation_pending"] is False, security
            # Khóa vừa hủy không xác nhận được nữa (khóa chờ đã bị xóa ở BE).
            confirm_after_cancel = page_a.evaluate(
                """async (code) => {
                  const me = await (await fetch('/api/auth/me')).json()
                  const r = await fetch('/api/auth/totp/confirm', {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'x-csrf-token': me.csrf},
                    body: JSON.stringify({code}),
                  })
                  return r.status
                }""",
                sec.totp_code(cancelled_secret, int(time.time() // 30)),
            )
            assert confirm_after_cancel == 400, f"confirm sau hủy phải 400, got {confirm_after_cancel}"
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 200
            assert page_a.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            # --- Xác nhận sau reload bằng mã app mới.
            new_secret = _begin_rotate(page_a, server_realclock, SECRET)
            assert new_secret != cancelled_secret, "begin lần 2 phải sinh khóa chờ mới, không dùng lại khóa đã hủy"
            _open_settings(page_a, server_realclock)   # tải lại trang lần nữa
            _expect_rotation_pending_block(page_a, new_secret)
            _confirm_after_reload(page_a, new_secret)
            _expect_codes_left(page_a, 10)
            assert page_b.evaluate("async () => (await fetch('/api/auth/me')).status") == 401
            assert page_a.evaluate("async () => (await fetch('/api/auth/me')).status") == 200

            # --- Đăng nhập lại: mã app cũ bị từ chối, mã app mới vào được.
            _logout(page_a)
            _login_realclock_rejected(page_a, server_realclock, SECRET)
            _login_realclock(page_a, server_realclock, secret=new_secret)
            _open_settings(page_a, server_realclock)
            _expect_codes_left(page_a, 10)
            security = _fetch_json(page_a, "/api/settings/security")
            assert security["totp_rotation_pending"] is False, security
            expect(page_a.locator(".settings-totp-rotation-pending")).to_have_count(0)
            expect(page_a.get_by_role("button", name="Đổi app xác thực", exact=True)).to_be_visible()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_settings_mobile_390_no_horizontal_overflow(server):
    """Smoke mobile 390px: lưới xếp chồng 1 cột, không tràn ngang, 4 ô giới
    hạn toàn hệ vẫn thấy được, 0 lỗi console/page."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            desktop = _new_page(browser, errors)
            _login(desktop, server)
            cookies = desktop.context.cookies()
            desktop.context.close()

            page = _new_page(browser, errors, mobile=True)
            page.context.add_cookies(cookies)
            resp = page.goto(server["url"] + "/settings")
            assert resp is not None and resp.status == 200, resp
            _open_settings(page, server)

            widths = page.evaluate("({sw: document.documentElement.scrollWidth, "
                                   "cw: document.documentElement.clientWidth})")
            assert widths["sw"] <= widths["cw"] + 1, widths
            # Xếp chồng: Thông báo nằm dưới Tài khoản, cùng cột.
            account = page.get_by_role("heading", name="Tài khoản", exact=True).bounding_box()
            notify = page.get_by_role("heading", name="Thông báo", exact=True).bounding_box()
            assert account and notify, (account, notify)
            assert notify["y"] > account["y"] + 100, (account, notify)
            assert abs(notify["x"] - account["x"]) < 50, (account, notify)
            assert account["width"] > 300, account
            for label in ("Trần chi mỗi ngày (USD)", "Trần chi mỗi tháng (USD)",
                          "Trần quota Kaggle (giờ / tuần)", "Cảnh báo khi đạt (% trần tháng)"):
                expect(page.get_by_label(label, exact=True)).to_be_visible()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
