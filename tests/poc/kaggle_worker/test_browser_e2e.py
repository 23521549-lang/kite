"""E2E cho trang Trình duyệt, trong trình duyệt thật (Playwright + Chrome thật).

Chạy khi được yêu cầu: KITE_WEB_PAGES=1 (giống test_web_pages.py và
test_overview_page_e2e.py; CI's web-pages job build trang và cài Chromium
của Playwright trước). KITE_PAGES_BROWSER=/path/to/chrome dùng trình duyệt
riêng thay vì của Playwright; mặc định dùng Chrome thật đã có trên VM này.

Serve web/dist đã build qua uvicorn, đúng mẫu test_web_pages.py và
test_overview_page_e2e.py (cũng là setup probe thật của lane VIS — xem
lanes/trinh-duyet-vis.md: "server fixture test_web_pages.py, cổng 8815").
Back end là bản giả của test_web.py (FakeGateway/FakeOps, không Kite, không
gateway thật). Dữ liệu mẫu trong thư mục tạm, không đụng DB thật/demo, không
secret thật (mọi secret trong fixture đều là giá trị giả đã có sẵn trong
test_web.py).

Ghi chú về vite dev server (đã thử, đã bỏ — xem báo cáo lane): bản đầu của
file này chạy vite dev + back end 8790 (đích proxy '/api' trong
vite.config.ts). Ba lần chạy dưới tải VM lúc đó (load 13–37, 5 lane e2e
khác chạy cùng lúc) đều đỏ vì lý do ngoài trang: vite biên dịch module theo
yêu cầu nên lần tải đầu + chunk 3D (Office3D/three.js) làm nghẽn render tới
mức nav chờ 120s vẫn timeout, và cổng 8790 có lúc bị lane khác giữ. Dist đã
build từ đúng source của worktree (19:43, sau sửa VIS; đã kiểm asset chứa
'Đăng nhập — Kaggle') nên hành vi trang test được là như nhau, chỉ ổn định
và nhanh hơn nhiều.

Phạm vi (chuẩn gap-table.md §5 + demo-catalog.md §5):
- trang load (HTTP 200, React mount, không kẹt tải) + 0 lỗi console/pageerror;
- mở trình duyệt thật ngay khi mount (Việc 2): trang hỏi
  GET /api/browser/status, chưa mở thì POST /api/browser/open {} rồi nối
  WebSocket — FakeGateway stateful (test_web.py) trả trạng thái đúng
  contract gateway thật và socket màn hình giả phát khung status từ cùng
  trạng thái đó, nên trang tới được trạng thái "đang mở": overlay chờ gỡ,
  nút "Dừng trình duyệt" bật, tiêu đề tab theo trang đã mở;
- thanh tab: nút "+" tab mới, nút "Dừng trình duyệt" (bật khi đang mở,
  confirm rồi dừng hẳn → overlay chờ + nút "Mở notebook" thử lại hiện lại),
  nút × ẩn về Worker (Chromium giả vẫn chạy nền: open + background);
- overlay "Chưa kết nối" đúng demo VIS khi trình duyệt đã dừng: thẻ
  "Đăng nhập Kaggle", nút "Mở notebook" + "Quên đăng nhập", và KHÔNG có ô
  email/mật khẩu nào (mật khẩu chỉ gõ trực tiếp vào trang Kaggle thật —
  Kite không thấy/không lưu);
- flow tab mới / đóng tab (đóng tab cuối → tab trống "New tab"), overlay
  tab trống "Browse the web" khi trình duyệt đang mở;
- thanh địa chỉ chặn URL ngoài kaggle.com ngay ở FE;
- smoke mobile 390px: xếp chồng, không tràn ngang.

BLOCKED (ghi trung thực, không bịa — xem test cuối file):
- khung hình screencast JPEG thật + chuột/bàn phím điều khiển trang Kaggle
  thật: cần gateway thật 8787 đang mở Chromium — fixture giả không có
  Chromium để quay màn hình, chỉ phát khung status.
- đăng nhập Kaggle thật + Save Version thật: cần tài khoản Kaggle thật của
  Thuận; lane e2e không có và không được tự tạo/dùng credential thật.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("KITE_WEB_PAGES") != "1",
    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)",
)

ROOT = Path(__file__).resolve().parents[3]
# Chrome thật trên VM này (lane VIS đã dùng); KITE_PAGES_BROWSER thắng nếu đặt.
DEFAULT_CHROME = (
    "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
)
# Cổng của server test (dải 8811-8820 theo task lane; lấy cổng trống đầu
# tiên trong dải vì các lane khác có thể đang giữ một cổng).
WEB_PORTS = range(8811, 8821)
KAGGLE_HOME = "https://www.kaggle.com/"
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


def _free_port(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """Back end giả + web/dist đã build, serve qua uvicorn trên cổng trống
    đầu tiên trong dải 8811–8820 (mẫu test_web_pages.py / test_overview_page_e2e.py)."""
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import (
        NOW,
        PASSWORD,
        SECRET,
        FakeGateway,
        FakeOps,
        browser_http_factory,
    )

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), (
        "build the page first: cd web && npm ci && npm run build"
    )
    tmp_path = tmp_path_factory.mktemp("browser-e2e")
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
    ctx = WebContext(
        config_path,
        store,
        sealer,
        ops_factory=lambda _config: FakeOps(),
        gateway=gateway,
        clock=lambda: NOW,
        events_every=0.05,
        secure_cookies=False,
        dist=dist,
        # Socket màn hình nối tới upstream giả của chính gateway này (khung
        # status từ cùng trạng thái trình duyệt), không nối tới gateway
        # 8787 không chạy — trước đây mọi socket đều đóng 4503.
        http_factory=browser_http_factory(gateway),
    )
    app = create_app(ctx)
    # Nhiều lane cùng lấy "cổng trống đầu tiên trong dải" nên có race: cổng
    # vừa probe thấy trống có thể bị lane khác giành ngay sau đó (run4 đỏ
    # vì EADDRINUSE trên 8813). Thử từng cổng: thread uvicorn chết nhanh
    # khi bind thua thì sang cổng sau; thread còn sống mà chưa started
    # trong 30s mới là lỗi khởi động thật.
    port = None
    web = None
    thread = None
    for candidate in WEB_PORTS:
        if not _free_port(candidate):
            continue
        web = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=candidate, log_level="warning")
        )
        thread = threading.Thread(target=web.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if web.started or not thread.is_alive():
                break
            time.sleep(0.05)
        if web.started:
            port = candidate
            break
        if thread.is_alive():
            raise AssertionError("the web did not start")
        # thread đã chết (thường là EADDRINUSE): thử cổng sau.
    if port is None:
        raise AssertionError("no free port in 8811-8820 for the test server")
    yield {
        "url": f"http://127.0.0.1:{port}",
        "code": sec.totp_code(SECRET, int(NOW // 30)),
        "password": PASSWORD,
        "store": store,
        "gateway": gateway,
    }
    web.should_exit = True
    thread.join(10)


@pytest.fixture(autouse=True)
def _reset_browser_state(server):
    """Server dùng chung cả module nhưng trạng thái trình duyệt giả phải về
    "chưa mở" trước mỗi test: test trước mở/dừng/ẩn trình duyệt thì test sau
    vẫn bắt đầu từ đúng trạng thái trang gặp lần đầu (mount tự mở). Chỉ
    chạm trạng thái của chính fixture này."""
    gateway = server["gateway"]
    gateway._browser_close()
    gateway.calls.clear()
    yield


@pytest.fixture(autouse=True)
def _reset_totp_replay(server):
    """Mỗi test đăng nhập bằng cùng một mã TOTP (đồng hồ fixture đứng yên ở
    NOW): mã đã dùng một lần thì verify_totp từ chối dùng lại (chống replay —
    đúng luật của BE, security.py:79-89). Đặt lại bộ đếm đã dùng trước mỗi
    test để mỗi lần đăng nhập là một lần dùng mã mới — tương đương fixture
    tạo user mới mỗi test như test_overview_page_e2e.py, chỉ rẻ hơn vì không
    phải khởi động lại server. Chỉ chạm store của chính fixture này."""
    user = server["store"].user_by_name("han")
    if user is not None:
        server["store"].update_user(user.id, totp_last=0, failed=0, locked_until=0.0)
    yield


def _chrome() -> str:
    own = os.environ.get("KITE_PAGES_BROWSER") or DEFAULT_CHROME
    if not Path(own).is_file():
        pytest.skip(f"no real Chrome at {own} (set KITE_PAGES_BROWSER)")
    return own


def _open_browser(errors: list[str], viewport: dict | None = None):
    """Launch Chrome thật; thu mọi pageerror + console error (trừ lỗi tài nguyên)."""
    from playwright.sync_api import sync_playwright

    playwright = sync_playwright().start()
    browser = playwright.chromium.launch(
        executable_path=_chrome(), args=["--no-sandbox"]
    )
    context = browser.new_context(
        **(viewport or {"viewport": {"width": 1440, "height": 900}})
    )
    page = context.new_page()
    # VM chạy nhiều lane song song: render lần đầu có thể chậm hơn nhiều
    # lần so với máy rảnh (đã đỏ giả ở fill ô TOTP + chờ khung trang với
    # timeout mặc định 30s/120s lúc load >20). Timeout mặc định rộng như
    # các wait tường minh 120s trong file; khẳng định vẫn chờ đúng trạng
    # thái cuối, chỉ không đỏ vì máy bận.
    page.set_default_timeout(180_000)
    from playwright.sync_api import expect

    expect.set_options(timeout=60_000)
    page.add_init_script(SETTLE_SCRIPT)
    page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
    page.on(
        "console",
        lambda message: (
            message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"{page.url}: console: {message.text}")
        ),
    )
    return playwright, browser, page


def _sign_in(page, server):
    # Lần tải đầu dưới tải nặng của VM có thể mất hơn 30s nên timeout phải
    # rộng + chờ "domcontentloaded" thay vì "load".
    page.goto(server["url"] + "/", wait_until="domcontentloaded", timeout=120_000)
    page.locator('input[autocomplete="username"]').wait_for(timeout=120_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    # Điền từng ô PinInput bằng fill() rồi kiểm lại 6 số trước khi bấm:
    # gõ dồn bằng keyboard.type phụ thuộc thời gian (PinInput tự nhảy ô sau
    # mỗi số; dưới tải nặng một số có thể rơi sai ô → mã sai → login 401).
    # fill() từng ô không phụ thuộc focus/timing; kiểm lại để fail rõ ràng
    # nếu form không giữ đúng mã, thay vì 401 khó hiểu ở bước sau.
    pins = page.locator('input[inputmode="numeric"]')
    pins.first.wait_for(timeout=120_000)
    for i, digit in enumerate(server["code"]):
        # force: bỏ qua kiểm tra "ổn định" của Playwright (cần 2 khung
        # hình liên tiếp) — renderer đói CPU trên VM dùng chung làm kiểm
        # tra đó treo hết timeout dù ô đã hiện và sửa được (đỏ giả ở test
        # mobile, load >70). Giá trị vẫn được kiểm nguyên văn ngay dưới.
        pins.nth(i).fill(digit, force=True)
    values = pins.evaluate_all("els => els.map((e) => e.value).join('')")
    assert values == server["code"], f"TOTP đã nhập {values!r} != {server['code']!r}"
    # Bấm nút submit trực tiếp (Enter trong PinInput cũng submit nhưng nút là
    # đường chắc chắn nhất — đã thấy Enter chỉ quay spinner rồi kẹt chờ nav).
    page.get_by_role("button", name="Đăng nhập").click()
    page.get_by_role("navigation").wait_for(timeout=120_000)


def _open_browser_page(page, server):
    """Mở /browser sau khi đăng nhập; trả về HTTP status của lần goto."""
    _sign_in(page, server)
    response = page.goto(
        server["url"] + "/browser", wait_until="domcontentloaded", timeout=120_000
    )
    assert response is not None and response.status == 200, (
        f"/browser did not load: {response.status if response else None}"
    )
    page.locator(".kite-browser").wait_for(timeout=180_000)
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function(
        "() => window.__kiteSettled()", polling="raf", timeout=120_000
    )


def test_browser_page_loads_with_tab_bar_address_bar_and_no_console_errors(server):
    """§5.1/5.2/5.4/5.5 + Việc 2 (mở thật khi mount): trang load 200 +
    React mount, không H1; mount hỏi status rồi POST /api/browser/open {}
    (gateway giả ghi nhận đúng hai lời gọi đó, không worker) và nối socket
    màn hình — trình duyệt tới trạng thái đang mở: tiêu đề tab theo trang
    đã mở, ô URL kaggle.com, đủ 3 nút tab bar (+ / Dừng BẬT / × ẩn),
    overlay chờ đã gỡ (không thẻ đăng nhập mô phỏng), KHÔNG ô
    email/mật khẩu, 0 lỗi console/pageerror."""
    from playwright.sync_api import expect

    errors: list[str] = []
    playwright, browser, page = _open_browser(errors)
    try:
        _open_browser_page(page, server)
        frame = page.locator(".kite-browser")
        expect(frame.locator("h1")).to_have_count(0)
        # Mount đã mở trình duyệt thật qua REST: hỏi status trước, chưa mở
        # mới POST open {} (trang Trình duyệt không gắn worker).
        calls = server["gateway"].calls
        assert ("GET", "/kite/browser/status", None) in calls, calls
        assert ("POST", "/kite/browser/open", {}) in calls, calls
        assert server["gateway"].browser_status()["open"] is True
        # Thanh tab (§5.2): tab đầu mang tiêu đề trang đã mở (status.title
        # của gateway giả), nút "+" tab mới.
        expect(frame.locator(".kite-browser__tab-label").first).to_have_text("Kaggle")
        expect(frame.get_by_role("button", name="Tab mới")).to_be_visible()
        # Thanh địa chỉ (§5.4): ô URL kaggle.com, có khóa.
        address = frame.locator(".kite-browser__address input")
        expect(address).to_have_value(KAGGLE_HOME)
        expect(frame.locator(".kite-browser__lock")).to_be_visible()
        # Nút "Dừng trình duyệt" (§5.2): có, kiểu demo (chữ đỏ/viền đỏ/nền
        # trong suốt), và BẬT vì trình duyệt đang mở (status.open True).
        stop = frame.get_by_role("button", name="Dừng trình duyệt")
        expect(stop).to_be_visible()
        expect(stop).to_be_enabled()
        style = stop.evaluate(
            "el => { const s = getComputedStyle(el); "
            "return [s.color, s.backgroundColor, s.borderColor] }"
        )
        assert style == ["rgb(232, 160, 160)", "rgba(0, 0, 0, 0)", "rgb(90, 43, 43)"], (
            style
        )
        # Nút × ẩn trình duyệt (§5.2): chỉ ở mode="page", bấm là về Worker.
        expect(frame.get_by_role("button", name="Về trang Worker")).to_be_visible()
        # Đang mở: overlay thẻ đăng nhập đã gỡ — không thẻ đăng nhập mô
        # phỏng, khung màn hình hiện; và KHÔNG có ô nhập credential nào
        # trong cả trang (mật khẩu chỉ gõ vào trang Kaggle thật trong
        # khung). Skeleton chờ khung hình đầu (--opening) được phép còn ở
        # gateway giả vì giả không quay screencast JPEG; bản thật khung
        # đầu về thì skeleton tự gỡ.
        expect(frame.locator(".kite-browser__overlay--offline")).to_have_count(0)
        expect(frame.get_by_role("heading", name="Đăng nhập Kaggle")).to_have_count(0)
        expect(frame.locator("canvas.screen")).to_be_visible()
        expect(frame.locator('input[type="password"]')).to_have_count(0)
        expect(frame.locator('input[type="email"]')).to_have_count(0)
        expect(frame.locator('input[placeholder="ban@vidu.com"]')).to_have_count(0)
        expect(frame.locator('input[placeholder*="Mật khẩu"]')).to_have_count(0)
        assert not errors, "\n".join(errors)
    finally:
        browser.close()
        playwright.stop()
    assert not errors, "\n".join(errors)


def test_browser_new_tab_open_close_and_blocked_address(server):
    """§5.3/5.6/5.7: "+" mở tab mới "New tab"; địa chỉ ngoài kaggle.com bị
    chặn ngay ở FE (hiện ghi chú, không gửi đi); đóng tab mới rồi đóng tab
    cuối — còn đúng 1 tab trống "New tab"."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

    errors: list[str] = []
    playwright, browser, page = _open_browser(errors)
    try:
        _open_browser_page(page, server)
        frame = page.locator(".kite-browser")
        tabs = frame.locator(".kite-browser__tab")
        # "+" → tab mới (ảnh state-tab-moi.png: chỉ globe + 2 dòng chữ,
        # không có ô nhập URL trong viewport — URL gõ ở thanh địa chỉ).
        # Trình duyệt đang mở nên overlay tab trống hiện (trước đây BLOCKED
        # vì gateway giả không bao giờ mở).
        frame.get_by_role("button", name="Tab mới").click()
        expect(tabs).to_have_count(2)
        expect(frame.locator(".kite-browser__tab-label").nth(1)).to_have_text("New tab")
        expect(frame.locator(".kite-browser__overlay--blank")).to_be_visible()
        expect(frame.get_by_text("Browse the web")).to_be_visible()
        # §5.6: URL ngoài kaggle.com bị chặn ở FE, ghi chú hiện ngay. Socket
        # màn hình nối ổn định tới upstream giả nên không còn note mất kết
        # nối chen vào; vẫn chờ theo từng frame + thử lại tối đa 3 lần để
        # một nhịp render trùng không làm test đỏ giả.
        blocked = "Đã chặn trang ngoài kaggle.com: https://example.com/"
        for attempt in range(3):
            frame.locator(".kite-browser__address input").fill("https://example.com/")
            page.keyboard.press("Enter")
            try:
                page.wait_for_function(
                    """() => document.querySelector('.kite-browser__note')
                        ?.textContent?.includes('Đã chặn trang ngoài kaggle.com: https://example.com/')""",
                    polling="raf",
                    timeout=2_000,
                )
                break
            except PlaywrightTimeoutError:
                if attempt == 2:
                    raise AssertionError(
                        f"ghi chú chặn URL ngoài không hiện: {blocked}"
                    )
        # Địa chỉ bị chặn thì tab không đổi: vẫn tab Kaggle đã mở, không
        # điều hướng (gateway giả không nhận goto nào tới example.com).
        expect(frame.locator(".kite-browser__tab-label").first).to_have_text("Kaggle")
        assert server["gateway"].browser_status()["url"] == KAGGLE_HOME
        # Đóng tab mới → còn tab Kaggle; đóng tab cuối → 1 tab trống "New tab".
        tabs.nth(1).locator(".kite-browser__tab-close").click()
        expect(tabs).to_have_count(1)
        expect(frame.locator(".kite-browser__tab-label").first).to_have_text("Kaggle")
        tabs.first.locator(".kite-browser__tab-close").click()
        expect(tabs).to_have_count(1)
        expect(frame.locator(".kite-browser__tab-label").first).to_have_text("New tab")
        assert not errors, "\n".join(errors)
    finally:
        browser.close()
        playwright.stop()
    assert not errors, "\n".join(errors)


def test_browser_hide_button_returns_to_workers(server):
    """§5.2: nút × góc phải thanh tab chỉ ẨN trình duyệt — bấm là về trang
    Worker, Chromium (giả) vẫn chạy nền: trạng thái gateway còn open +
    background, không bị dừng; 0 lỗi console/pageerror."""
    from playwright.sync_api import expect

    errors: list[str] = []
    playwright, browser, page = _open_browser(errors)
    try:
        _open_browser_page(page, server)
        frame = page.locator(".kite-browser")
        frame.get_by_role("button", name="Về trang Worker").click()
        page.wait_for_url(f"{server['url']}/workers", timeout=30_000)
        expect(page.locator(".kite-browser")).to_have_count(0)
        # Ẩn ≠ dừng: lệnh hide qua socket đã tới gateway, trình duyệt còn
        # mở ở nền (unmount cũng gửi hide lần nữa, vô hại). Chờ trạng thái
        # gateway đổi thay vì ngủ cố định: lệnh đi qua socket bất đồng bộ.
        deadline = time.monotonic() + 10
        status = server["gateway"].browser_status()
        while not (status["open"] and status["background"]) and time.monotonic() < deadline:
            time.sleep(0.05)
            status = server["gateway"].browser_status()
        assert status["open"] is True and status["background"] is True, status
        assert status["url"] == KAGGLE_HOME, status
        assert not errors, "\n".join(errors)
    finally:
        browser.close()
        playwright.stop()
    assert not errors, "\n".join(errors)


def test_browser_mobile_390px_stacks_without_horizontal_overflow(server):
    """§11 + §5 mobile: 390px — trang xếp chồng, không tràn ngang; mount
    vẫn mở được trình duyệt (tab theo trang đã mở, khung màn hình vừa
    khung), 0 lỗi console/pageerror."""
    from playwright.sync_api import expect

    errors: list[str] = []
    playwright, browser, page = _open_browser(
        errors,
        viewport={
            "viewport": {"width": 390, "height": 844},
            "device_scale_factor": 2,
            "is_mobile": True,
            "has_touch": True,
        },
    )
    try:
        _open_browser_page(page, server)
        frame = page.locator(".kite-browser")
        expect(frame.locator(".kite-browser__tab-label").first).to_have_text("Kaggle")
        expect(frame.locator("canvas.screen")).to_be_visible()
        overflow = page.evaluate(
            "() => [document.documentElement.scrollWidth, "
            "document.body.scrollWidth, window.innerWidth]"
        )
        assert overflow[0] <= 390 and overflow[1] <= 390, overflow
        box = frame.bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, box
        assert not errors, "\n".join(errors)
    finally:
        browser.close()
        playwright.stop()
    assert not errors, "\n".join(errors)


def test_browser_stop_confirms_then_reopens_from_the_waiting_card(server):
    """§5.2/5.5: "Dừng trình duyệt" bật khi đang mở → confirm → dừng hẳn
    (gateway giả đóng: open False, khác nút × chỉ ẩn) → overlay chờ đúng
    demo VIS hiện lại (thẻ "Đăng nhập Kaggle", nút "Mở notebook" +
    "Quên đăng nhập", nút Dừng tắt) → bấm "Mở notebook" mở lại qua POST
    (nút thử lại không phụ thuộc socket), overlay gỡ, nút Dừng bật lại.
    0 lỗi console/pageerror."""
    from playwright.sync_api import expect

    errors: list[str] = []
    playwright, browser, page = _open_browser(errors)
    try:
        _open_browser_page(page, server)
        frame = page.locator(".kite-browser")
        stop = frame.get_by_role("button", name="Dừng trình duyệt")
        expect(stop).to_be_enabled()
        # Dừng phải hỏi trước bằng hộp xác nhận kiểu demo (.kb-confirm),
        # không phải confirm() mặc định: Hủy thì không dừng, xác nhận mới dừng.
        stop.click()
        confirm = page.get_by_role("dialog", name="Dừng trình duyệt")
        expect(confirm).to_be_visible()
        assert "Chuyển sang trang khác thì trình duyệt vẫn chạy nền" in confirm.inner_text()
        confirm.get_by_role("button", name="Hủy", exact=True).click()
        expect(confirm).to_be_hidden()
        assert server["gateway"].browser_status()["open"] is True
        stop.click()
        confirm.get_by_role("button", name="Dừng trình duyệt", exact=True).click()
        # Sau dừng tab về trống như demo: tab "New tab", thanh địa chỉ trống.
        expect(frame.get_by_text("New tab", exact=True)).to_be_visible()
        assert frame.locator(".kite-browser__address input").input_value() == ""
        expect(frame.get_by_role("heading", name="Đăng nhập Kaggle")).to_be_visible()
        expect(frame.get_by_role("button", name="Mở notebook")).to_be_visible()
        expect(frame.get_by_role("button", name="Quên đăng nhập")).to_be_visible()
        expect(stop).to_be_disabled()
        status = server["gateway"].browser_status()
        assert status["open"] is False and status["background"] is False, status
        # Mở lại bằng nút thử lại: POST /api/browser/open lần nữa, trạng
        # thái đang mở trở lại và overlay gỡ.
        opens_before = server["gateway"].calls.count(("POST", "/kite/browser/open", {}))
        frame.get_by_role("button", name="Mở notebook").click()
        expect(stop).to_be_enabled()
        # Thẻ đăng nhập gỡ; skeleton chờ khung đầu có thể còn ở gateway giả
        # (không có screencast JPEG) — xem ghi chú ở test trang tải.
        expect(frame.locator(".kite-browser__overlay--offline")).to_have_count(0)
        assert server["gateway"].calls.count(("POST", "/kite/browser/open", {})) == opens_before + 1
        assert server["gateway"].browser_status()["open"] is True
        assert not errors, "\n".join(errors)
    finally:
        browser.close()
        playwright.stop()
    assert not errors, "\n".join(errors)


@pytest.mark.skip(
    reason="BLOCKED — cần gateway thật 8787 đang mở Chromium + "
    "tài khoản Kaggle thật của Thuận: fixture giả không có Chromium "
    "để quay screencast JPEG (xem test_browser_page.py, ghi chú "
    "'Still unverified here'). Không bịa login/screencast."
)
def test_browser_live_kaggle_login_screencast_and_stop_when_open():
    """Flow chưa phủ được trên VM này (ghi BLOCKED, không chạy):
    (1) mount → gateway mở Chromium thật, khung JPEG stream về, trang
    Kaggle thật hiện trong viewport; (2) gõ email/mật khẩu Kaggle thật
    rồi đăng nhập (mật khẩu chỉ gõ vào trang Kaggle, Kite không
    thấy/không lưu); (3) Save Version thật trên notebook Kaggle. Phần
    dừng/mở lại/ẩn/tab trống đã phủ bằng gateway giả ở các test trên.
    Cần máy có gateway 8787 + Chromium thật + Thuận tự đăng nhập —
    chạy tay, không tự động hóa credential thật."""
