"""Khóa sửa panel trái theo Điểm 4 + Điểm 6 của Thuận (03/12/2026) — Lane B.

Yêu cầu đã duyệt (cham-ui-03-12.md Điểm 4 + Điểm 6, catalog §0.4):
1. Bỏ dòng "Kite không bao giờ push" khỏi panel; xóa i18n key
   header.never-push ở cả vi/en, không nơi nào còn dùng key này.
2. Khối user cuối panel hiện đúng username từ /api/auth/me; avatar là chữ
   cái đầu viết hoa; không còn "chủ máy" ghi cứng (Me không có role).
3. Nút VI/EN + sáng/tối gỡ khỏi panel, chuyển vào Cài đặt > Giao diện và
   hoạt động thật (cùng cơ chế i18n + color scheme Mantine + khóa lưu trữ).
4. Panel đồng nhất 232px (xổ) / 64px (thu) qua token CSS
   --kite-panel-w-expanded / --kite-panel-w-collapsed.
5. Mặc định panel thu lại; lựa chọn xổ/thu lưu localStorage
   ('kite-nav-collapsed') và đọc lại khi tải trang.
6. Icon panel một kích thước duy nhất ở cả hai trạng thái: logo 37px,
   icon nav 18px, chevron 16px; khi thu chỉ ẩn nhãn + căn giữa.

Hai lớp khóa:
- Nguồn (không cần trình duyệt): khẳng định trên components/Sidebar.tsx
  (panel dùng chung, vòng 3 Việc 1) / App.tsx / app.css / Settings.tsx /
  i18n.
- E2E (KITE_WEB_PAGES=1): trình duyệt thật đo bề rộng panel + cỡ icon ở
  cả hai trạng thái, mặc định thu + lưu lựa chọn qua tải lại trang, khối
  user, và mục Giao diện đổi ngôn ngữ/theme thật.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[3]
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
SRC = ROOT / "web/src"


def _read(rel: str) -> str:
    return (SRC / rel).read_text(encoding="utf-8")


# ------------------------------------------------------------------ nguồn


def test_never_push_key_removed_everywhere():
    """Key header.never-push biến mất khỏi cả hai từ điển và mọi nơi dùng."""
    for rel in ("i18n/vi.ts", "i18n/en.ts"):
        assert '"header.never-push"' not in _read(rel), f"{rel} còn key never-push"
    for path in SRC.rglob("*.tsx"):
        text = path.read_text(encoding="utf-8")
        assert "t('header.never-push')" not in text, f"{path} còn dùng header.never-push"
        assert 't("header.never-push")' not in text, f"{path} còn dùng header.never-push"


def test_user_block_shows_me_username_without_hardcoded_role():
    """Khối user: username từ store.me, avatar chữ cái đầu, không 'chủ máy'."""
    sidebar = _read("components/Sidebar.tsx")
    app = _read("App.tsx")
    assert "chủ máy" not in sidebar and "chủ máy" not in app, "panel còn chữ 'chủ máy' ghi cứng"
    assert "kite-ur" not in sidebar and "kite-ur" not in _read("app.css")
    assert "me?.username" in sidebar, "khối user phải lấy username từ /api/auth/me (store.me)"
    assert "toUpperCase()" in sidebar, "avatar phải là chữ cái đầu viết hoa của username"
    # Menu user vẫn ở panel: khối user là nút mở menu (Cài đặt + Đăng xuất).
    assert 'className="kite-side-user"' in sidebar
    assert "header.account-settings" in sidebar and "header.logout" in sidebar
    settings = _read("pages/Settings.tsx")
    assert "· chủ máy" not in settings, "Settings còn ghi cứng vai trò 'chủ máy'"


def test_language_and_theme_moved_to_settings_appearance():
    """VI/EN + sáng/tối: panel không còn, Cài đặt > Giao diện có và dùng cơ chế cũ."""
    panel = _read("App.tsx") + _read("components/Sidebar.tsx")
    for gone in ("SegmentedControl", "toggleColorScheme", "IconSun", "IconMoon", "useLanguage"):
        assert gone not in panel, f"panel còn {gone} — VI/EN/theme phải ở Cài đặt"
    settings = _read("pages/Settings.tsx")
    assert "settings-appearance" in settings
    assert "useLanguage" in settings and "setLanguage" in settings
    assert "useMantineColorScheme" in settings and "setColorScheme" in settings
    assert "settings.appearance.title" in settings
    # Khóa lưu trữ cũ giữ nguyên: ngôn ngữ qua 'kite-language' trong i18n/index.ts.
    assert "LANGUAGE_STORAGE_KEY = 'kite-language'" in _read("i18n/index.ts")


def test_appearance_i18n_keys_in_both_dicts():
    for rel in ("i18n/vi.ts", "i18n/en.ts"):
        text = _read(rel)
        for key in ("settings.appearance.title", "settings.appearance.dark", "settings.appearance.light"):
            assert f'"{key}"' in text, f"{rel} thiếu key {key}"


def test_panel_width_tokens_and_uniform_shell():
    """Token bề rộng panel 232/64 và shell dùng token ở cả hai trạng thái."""
    css = _read("app.css")
    assert "--kite-panel-w-expanded: 232px" in css
    assert "--kite-panel-w-collapsed: 64px" in css
    assert "width: var(--kite-panel-w-expanded)" in css
    assert "width: var(--kite-panel-w-collapsed)" in css
    assert "flex: 0 0 var(--kite-panel-w-expanded)" in css
    assert "flex: 0 0 var(--kite-panel-w-collapsed)" in css


def test_panel_defaults_collapsed_and_persists_choice():
    """Mặc định thu lại; lựa chọn lưu localStorage 'kite-nav-collapsed'."""
    sidebar = _read("components/Sidebar.tsx")
    assert "'kite-nav-collapsed'" in sidebar
    assert "useState<boolean>(readStoredNavCollapsed)" in sidebar
    start = sidebar.index("function readStoredNavCollapsed")
    body = sidebar[start : sidebar.index("\n}", start)]
    assert "return true" in body, "chưa có lựa chọn lưu thì phải mặc định thu lại"
    assert "localStorage.setItem(NAV_COLLAPSED_KEY" in sidebar


def test_panel_icons_one_size_both_states_source():
    """Logo 37px cả hai trạng thái (không override 34px khi thu); nav 18px."""
    css = _read("app.css")
    assert ".kite-brand-mark { width: 37px; height: 37px;" in css
    assert ".kite-shell-collapsed .kite-brand-mark" not in css, "logo bị đổi cỡ khi thu"
    assert ".kite-nav-item svg { width: 18px; height: 18px;" in css
    sidebar = _read("components/Sidebar.tsx")
    assert "<KiteMark size={37} />" in sidebar
    assert "IconChevronRight size={16}" in sidebar and "IconChevronLeft size={16}" in sidebar
    assert "size={18} stroke={1.6}" in sidebar


def test_panel_is_one_shared_component_across_shells():
    """Panel giống hệt mọi trang: một component dùng chung + CSS khóa bề rộng.

    Vòng 3 Việc 1 (Thuận khiếu nại panel khác nhau giữa các trang, ảnh Chat
    không thấy khối user): panel sống ở components/Sidebar.tsx (NAV_ITEMS 10
    mục + useNavCollapsed), App render đúng component đó, và app.css khóa
    bề rộng/viền panel ở cả hai shell (.kite-shell và .chat-page) để CSS
    của một trang không thu hẹp được panel; panel cao 100dvh + nav tự cuộn
    để khối user không bị cắt ở đáy.
    """
    sidebar = _read("components/Sidebar.tsx")
    for path in ("''", "'chat'", "'environments'", "'workers'", "'browser'",
                 "'connect'", "'knowledge'", "'bench'", "'giam-sat'", "'settings'"):
        assert f"path: {path}" in sidebar, f"NAV_ITEMS thiếu mục {path}"
    assert "export function useNavCollapsed" in sidebar
    app = _read("App.tsx")
    assert "from './components/Sidebar'" in app
    assert "<Sidebar " in app and "useNavCollapsed()" in app
    css = _read("app.css")
    assert ".chat-page .kite-sidebar" in css, "app.css thiếu khóa panel cho shell Chat"
    assert "height: 100dvh" in css, "panel phải cao 100dvh để khối user không bị cắt"
    nav_rule = css[css.index(".kite-nav {") : css.index("}", css.index(".kite-nav {"))]
    assert "overflow-y: auto" in nav_rule and "min-height: 0" in nav_rule, (
        "nav phải tự cuộn khi cửa sổ thấp, khối user giữ ở đáy"
    )


def test_skeleton_rail_follows_stored_panel_state_source():
    """Rail khung xương tải trang phải theo trạng thái panel đã lưu.

    Pha 3 Việc 1 mảng B (04/12/2026): `.kite-skel-rail` luôn rộng 64px
    (token thu) nên khi người dùng đang xổ 232px, mỗi lần tải trang panel
    nhấp nháy 64→232 và nội dung chính nhảy ngang; trên mobile rail xương
    là cột 64px trong khi panel thật là hàng trên. Khắc phục: PageFallback
    đọc trạng thái lưu (readStoredNavCollapsed) để rail xương đúng bề rộng
    panel sắp hiện, và CSS ≤720px xếp rail xương thành dải trên.
    """
    app = _read("App.tsx")
    assert "readStoredNavCollapsed" in app, "PageFallback phải đọc trạng thái panel đã lưu"
    start = app.index("function PageFallback")
    body = app[start : app.index("\n}", start)]
    assert "readStoredNavCollapsed()" in body, "rail xương phải lấy bề rộng từ trạng thái đã lưu"
    assert "kite-skel-rail-collapsed" in body or "kite-skel-rail-expanded" in body, (
        "rail xương phải mang lớp theo trạng thái thu/xổ"
    )
    css = _read("app.css")
    assert ".kite-skel-rail-expanded" in css and "var(--kite-panel-w-expanded" in css, (
        "app.css thiếu rail xương bề rộng xổ 232px"
    )
    # Mobile: khung xương toàn trang xếp cột, rail thành dải trên như panel thật.
    mobile = css[css.index("@media (max-width: 720px)") :]
    assert ".kite-skel-full" in mobile, "khung xương mobile chưa xếp lại thành dải trên"


# ------------------------------------------------------------------ E2E


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), (
        "build the page first: cd web && npm ci && npm run build"
    )
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(
        config_path,
        store,
        sealer,
        ops_factory=lambda _config: FakeOps(),
        gateway=FakeGateway(),
        clock=lambda: NOW,
        events_every=0.05,
        secure_cookies=False,
        dist=dist,
    )
    port = web = thread = None
    for candidate in range(8841, 8851):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", candidate))
            except OSError:
                continue
        candidate_web = uvicorn.Server(
            uvicorn.Config(
                create_app(ctx), host="127.0.0.1", port=candidate, log_level="warning"
            )
        )
        candidate_thread = threading.Thread(target=candidate_web.run, daemon=True)
        candidate_thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if candidate_web.started:
                web, thread, port = candidate_web, candidate_thread, candidate
                break
            if not candidate_thread.is_alive():
                break
            time.sleep(0.05)
        if port is not None:
            break
        if candidate_thread.is_alive():
            web, thread, port = candidate_web, candidate_thread, candidate
            break
    assert port is not None, "no free port in 8841-8850"
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {
        "url": f"http://127.0.0.1:{port}",
        "code": sec.totp_code(SECRET, int(NOW // 30)),
        "password": PASSWORD,
    }
    web.should_exit = True
    thread.join(10)


_MEASURE_JS = """() => {
  const box = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10};
  };
  return {
    collapsed: document.querySelector('.kite-shell')?.classList.contains('kite-shell-collapsed'),
    sidebar: box('.kite-sidebar'),
    logo: box('.kite-brand-mark'),
    navIcon: box('.kite-nav-item svg'),
    chevron: box('.kite-side-toggle svg'),
    stored: localStorage.getItem('kite-nav-collapsed'),
  };
}"""


def _login(page, server):
    page.set_default_timeout(60_000)
    page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=60_000)
    page.locator(".kite-sidebar").wait_for(timeout=60_000)


def _measure(page):
    return page.evaluate(_MEASURE_JS)


@pytest.mark.skipif(
    os.environ.get("KITE_WEB_PAGES") != "1",
    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)",
)
def test_panel_default_collapsed_icons_user_and_appearance(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("pageerror", lambda e: errors.append(f"{page.url}: {e}"))
            page.on(
                "console",
                lambda m: m.type == "error"
                and not m.text.startswith("Failed to load resource")
                and errors.append(f"{page.url}: console: {m.text}"),
            )
            _login(page, server)
            errors.clear()
            page.wait_for_timeout(400)

            # 5+4+6: lần đầu (chưa có lựa chọn) panel thu 64px; logo 37,
            # icon nav 18, chevron 16.
            m = _measure(page)
            assert m["collapsed"] is True, m
            assert m["sidebar"]["w"] == 64, m
            assert m["logo"] == {"w": 37, "h": 37}, m
            assert m["navIcon"] == {"w": 18, "h": 18}, m
            assert m["chevron"] == {"w": 16, "h": 16}, m

            # 1+2+3: không never-push, không "chủ máy", không VI/EN/theme ở
            # panel; khối user hiện username + avatar chữ cái đầu.
            sidebar_text = page.locator(".kite-sidebar").inner_text()
            assert "không bao giờ push" not in sidebar_text, sidebar_text
            assert "chủ máy" not in sidebar_text, sidebar_text
            assert page.locator(".kite-sidebar .mantine-SegmentedControl-root").count() == 0
            assert page.locator(".kite-side-controls").count() == 0
            assert page.locator(".kite-side-foot").count() == 0
            assert page.locator(".kite-avatar").inner_text() == "H"

            # Xổ ra: 232px, icon giữ nguyên cỡ; lựa chọn được lưu.
            page.locator(".kite-side-toggle").click()
            page.wait_for_function(
                "() => !document.querySelector('.kite-shell')?.classList.contains('kite-shell-collapsed')",
                timeout=15_000,
            )
            page.wait_for_timeout(200)
            m = _measure(page)
            assert m["sidebar"]["w"] == 232, m
            assert m["logo"] == {"w": 37, "h": 37}, m
            assert m["navIcon"] == {"w": 18, "h": 18}, m
            assert m["chevron"] == {"w": 16, "h": 16}, m
            assert m["stored"] == "0", m
            assert page.locator(".kite-un").inner_text() == "han"

            # Tải lại trang: lựa chọn xổ được đọc lại (vẫn 232px).
            page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
            page.locator(".kite-sidebar").wait_for(timeout=60_000)
            page.wait_for_timeout(400)
            m = _measure(page)
            assert m["collapsed"] is False and m["sidebar"]["w"] == 232, m

            # Panel đồng nhất ở trang khác (Worker vẫn 232px khi đang xổ).
            page.goto(server["url"] + "/workers", wait_until="commit", timeout=60_000)
            page.locator(".kite-sidebar").wait_for(timeout=60_000)
            page.wait_for_timeout(400)
            assert _measure(page)["sidebar"]["w"] == 232

            # Menu user: bấm khối user mở menu có username + Đăng xuất.
            page.locator(".kite-side-user").click()
            expect(page.get_by_role("menuitem", name="Đăng xuất", exact=True)).to_be_visible(timeout=10_000)
            expect(page.get_by_role("menuitem", name="Tài khoản và cài đặt", exact=True)).to_be_visible()
            page.keyboard.press("Escape")

            # Thu lại + tải lại: vẫn thu 64px (lựa chọn lưu '1').
            page.locator(".kite-side-toggle").click()
            page.wait_for_function(
                "() => document.querySelector('.kite-shell')?.classList.contains('kite-shell-collapsed')",
                timeout=15_000,
            )
            assert _measure(page)["stored"] == "1"
            page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
            page.locator(".kite-sidebar").wait_for(timeout=60_000)
            page.wait_for_timeout(400)
            m = _measure(page)
            assert m["collapsed"] is True and m["sidebar"]["w"] == 64, m
            assert m["logo"] == {"w": 37, "h": 37}, m

            # 3: Cài đặt > Giao diện — sáng/tối và VI/EN hoạt động thật.
            page.goto(server["url"] + "/settings", wait_until="commit", timeout=60_000)
            appearance = page.locator(".settings-appearance")
            expect(appearance).to_be_visible(timeout=30_000)
            appearance.get_by_text("Sáng", exact=True).click()
            page.wait_for_function(
                "() => document.documentElement.getAttribute('data-mantine-color-scheme') === 'light'",
                timeout=15_000,
            )
            page.goto(server["url"] + "/settings", wait_until="commit", timeout=60_000)
            page.wait_for_function(
                "() => document.documentElement.getAttribute('data-mantine-color-scheme') === 'light'",
                timeout=15_000,
            )
            appearance = page.locator(".settings-appearance")
            appearance.get_by_text("Tối", exact=True).click()
            page.wait_for_function(
                "() => document.documentElement.getAttribute('data-mantine-color-scheme') === 'dark'",
                timeout=15_000,
            )
            # Ngôn ngữ: EN đổi nhãn nav + lưu 'kite-language'; VI đổi lại.
            appearance.get_by_text("EN", exact=True).click()
            page.wait_for_function(
                "() => document.querySelector('.kite-nav-item[href=\"/settings\"] .kite-nav-label')?.textContent === 'Settings'",
                timeout=15_000,
            )
            assert page.evaluate("() => localStorage.getItem('kite-language')") == "en"
            appearance.get_by_text("VI", exact=True).click()
            page.wait_for_function(
                "() => document.querySelector('.kite-nav-item[href=\"/settings\"] .kite-nav-label')?.textContent === 'Cài đặt'",
                timeout=15_000,
            )
            assert page.evaluate("() => localStorage.getItem('kite-language')") == "vi"

            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


@pytest.mark.skipif(
    os.environ.get("KITE_WEB_PAGES") != "1",
    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)",
)
def test_skeleton_rail_matches_stored_panel_state(server):
    """Rail khung xương khi tải trang đúng bề rộng panel sắp hiện (không nhấp nháy).

    Pha 3 Việc 1 mảng B: giữ /api/auth/me chậm 2,5s bằng route interception
    để khung xương đứng yên mà đo — trạng thái lưu xổ thì rail xương 232px,
    thu thì 64px; mobile 390px rail xương là dải trên (rộng hết màn hình,
    thấp) chứ không phải cột 64px.
    """
    from playwright.sync_api import sync_playwright

    own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            _login(page, server)

            def delay_me(route):
                time.sleep(4)
                route.continue_()

            def rail_rect():
                # Đo bằng JS rect ngay khi rail xương còn trong DOM:
                # bounding_box() của Playwright chờ hộp ổn định và trả None
                # khi khung xương vừa bị thay bằng shell thật (cuộc đua tải).
                page.wait_for_function(
                    "() => { const r = document.querySelector('.kite-skel-rail')?.getBoundingClientRect();"
                    " return r && r.width > 0; }",
                    polling=100, timeout=30_000,
                )
                return page.evaluate(
                    "() => { const r = document.querySelector('.kite-skel-rail').getBoundingClientRect();"
                    " return {w: Math.round(r.width), h: Math.round(r.height)}; }"
                )

            page.route("**/api/auth/me", delay_me)
            for stored, want_w in (("0", 232), ("1", 64)):
                page.evaluate(f"() => localStorage.setItem('kite-nav-collapsed', '{stored}')")
                page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
                box = rail_rect()
                assert box["w"] == want_w, (
                    f"lưu '{stored}': rail xương phải {want_w}px, đo {box}"
                )
                page.locator(".kite-sidebar").wait_for(state="attached", timeout=60_000)
                assert _measure(page)["sidebar"]["w"] == want_w

            # Mobile: rail xương là dải trên, không phải cột dọc 64px.
            page.set_viewport_size({"width": 390, "height": 844})
            page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
            box = rail_rect()
            assert box["w"] == 390 and box["h"] < 120, (
                f"mobile: rail xương phải là dải trên rộng 390px, đo {box}"
            )
            page.unroute("**/api/auth/me", delay_me)
        finally:
            browser.close()
