"""Khóa vòng focus bàn phím của panel trái (khung ứng dụng), lane o7-panel-focus.

Bối cảnh (tồn dư o7-syn §3.1, 02/12/2026): link panel trái giữ outline mặc
định 1px của trình duyệt trong khi trang Tổng quan đã đồng nhất vòng tím
2px #6c6ce5 offset 2px (lane o7-keyboard). Panel trái vẫn Tab/Enter được —
đây là đồng nhất thị giác focus, không phải lỗi chặn. Lane này áp cùng vòng
cho mọi phần tử bấm được trong `.kite-sidebar` (link điều hướng, nút thu
gọn panel, chuyển ngôn ngữ/theme, menu người dùng) ở cả trạng thái mở rộng
lẫn thu gọn 64px.

Hai lớp khóa:
- Nguồn (chạy không cần trình duyệt): rule trong web/src/app.css còn đủ
  selector + đúng giá trị outline, và components/Sidebar.tsx còn đúng cấu
  trúc panel mà selector dựa vào.
- E2E (KITE_WEB_PAGES=1, trình duyệt thật): Tab xuyên panel trái trên
  Tổng quan + Worker, đo computed outline từng điểm dừng; Enter điều
  hướng; thu gọn 64px vòng không bị cắt; mobile 390px không tràn ngang.

Cập nhật Điểm 4 (03/12/2026): VI/EN + sáng/tối chuyển vào Cài đặt nên panel
không còn SegmentedControl — điểm dừng Tab của panel còn 12 (nút thu/xổ +
10 link nav + khối user mở menu). Panel mặc định thu lại; test đặt sẵn
localStorage 'kite-nav-collapsed'='0' để đo trạng thái xổ trước, rồi thu
bằng bàn phím như cũ.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[3]
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"

RING = {
    "outlineStyle": "solid",
    "outlineWidth": "2px",
    "outlineColor": "rgb(108, 108, 229)",
    "outlineOffset": "2px",
}

NAV_HREFS = [
    "/",
    "/chat",
    "/environments",
    "/workers",
    "/browser",
    "/connect",
    "/knowledge",
    "/bench",
    "/giam-sat",
    "/settings",
]


def test_sidebar_focus_ring_source_lock():
    """Rule focus panel trái trong app.css: đủ selector, đúng vòng tím 2px.

    Bỏ một selector (link/nút), đổi màu/độ dày/offset, hay gỡ cấu trúc panel
    trong App.tsx mà selector dựa vào — test này đỏ. Panel không còn
    SegmentedControl (VI/EN chuyển vào Cài đặt, Điểm 4) nên rule chỉ còn
    link + nút; khối user là <button> nên vẫn nằm trong vòng focus.
    """
    css = (ROOT / "web/src/app.css").read_text(encoding="utf-8")
    block = re.search(
        r"\.kite-sidebar a:focus-visible,\s*"
        r"\.kite-sidebar button:focus-visible \{(?P<body>[^}]*)\}",
        css,
    )
    assert block is not None, "không tìm thấy rule focus panel trái trong app.css"
    body = block.group("body")
    assert "outline: 2px solid #6c6ce5;" in body, body
    assert "outline-offset: 2px;" in body, body

    # Panel sống ở components/Sidebar.tsx (vòng 3, Việc 1); App.tsx chỉ
    # render <Sidebar/>. Selector focus dựa vào cấu trúc trong Sidebar.tsx.
    sidebar = (ROOT / "web/src/components/Sidebar.tsx").read_text(encoding="utf-8")
    app = (ROOT / "web/src/App.tsx").read_text(encoding="utf-8")
    for marker in (
        "kite-sidebar",
        "kite-nav-item",
        "kite-side-toggle",
        "kite-side-user",
    ):
        assert marker in sidebar, f"Sidebar.tsx thiếu {marker} — selector focus không còn khớp"
    assert "<Sidebar " in app, "App.tsx không còn render panel dùng chung"
    # Điểm 4: hàng nút VI/EN + theme không còn ở panel.
    assert "kite-side-controls" not in sidebar and "kite-side-controls" not in app, "panel còn hàng nút VI/EN/theme cũ"
    assert "header.never-push" not in sidebar and "header.never-push" not in app, "panel còn dòng never-push"


def test_nav_scroll_room_for_focus_ring_source():
    """Vùng cuộn nav phải chừa chỗ cho vòng focus, không cắt hai cạnh dọc.

    Pha 3 Việc 1 mảng B (04/12/2026): `.kite-nav` là vùng cuộn
    (`overflow-y:auto` → overflow-x tính thành auto) không padding, mục nav
    chiếm hết bề ngang vùng cuộn nên outline 2px + offset 2px của mục đang
    focus bị cắt ở mép trái/phải (và mép trên của mục đầu, mép dưới của mục
    cuối khi cửa sổ thấp) — vòng focus chỉ còn hai nét ngang, đo thật bằng
    Chromium với CSS panel nguyên văn. Khắc phục: `.kite-nav` padding 4px +
    margin -4px (hộp vùng cuộn nới 4px vào padding panel, mục nav giữ
    nguyên vị trí/kích thước, vòng focus nằm trọn trong hộp vùng cuộn).
    Gỡ padding/margin này là test đỏ.
    """
    css = (ROOT / "web/src/app.css").read_text(encoding="utf-8")
    block = re.search(r"\.kite-nav \{(?P<body>[^}]*)\}", css)
    assert block is not None, "không tìm thấy rule .kite-nav trong app.css"
    body = block.group("body")
    assert "overflow-y: auto" in body, body
    assert "padding: 4px" in body, f".kite-nav thiếu padding chừa chỗ vòng focus: {body}"
    assert "margin: -4px" in body, f".kite-nav thiếu margin bù padding (mục nav sẽ lệch 4px): {body}"
    # Chrome không tính padding-bottom vào vùng cuộn flex column: cần spacer
    # cuối nav + scroll-padding để cạnh dưới vòng focus mục cuối không bị
    # cắt ở cửa sổ thấp (trình duyệt chỉ cuộn đủ lộ hộp mục, không lộ vòng).
    assert ".kite-nav::after" in css, "thiếu spacer cuối .kite-nav cho cạnh dưới vòng focus"
    assert "scroll-padding-block: 4px" in body, f".kite-nav thiếu scroll-padding cho vòng focus: {body}"


def test_nav_links_keep_accessible_name_when_collapsed_source():
    """Link nav phải có aria-label: khi thu 64px nhãn chữ display:none.

    Pha 3 Việc 1 mảng B (04/12/2026): nhãn `.kite-nav-label` bị
    `display:none` khi thu nên bị loại khỏi tên truy cập (accessible name)
    của link; icon Tabler không có tiêu đề — link nav thu gọn thành link
    không tên với trình đọc màn hình (tooltip chỉ là hình ảnh). Khắc phục:
    `aria-label={t(item.labelKey)}` trên mọi link nav (khi xổ tên vẫn
    trùng nhãn chữ nên không đổi hành vi).
    """
    sidebar = (ROOT / "web/src/components/Sidebar.tsx").read_text(encoding="utf-8")
    assert "aria-label={t(item.labelKey)}" in sidebar, (
        "link nav thiếu aria-label — khi thu 64px link không còn tên truy cập"
    )


def test_focus_restored_after_chat_shell_navigation_source():
    """Qua lại Chat ↔ shell App bằng bàn phím không được mất focus về body.

    Pha 3 Việc 1 mảng B (04/12/2026): Enter trên link Chat (shell → Chat)
    và link Tổng quan trong Chat (Chat → shell) làm sidebar remount, focus
    rơi về <body> — người dùng bàn phím mất vị trí, Tab lại từ đầu. Điều
    hướng SPA trong shell giữ focus trên link. Khắc phục ở App: sau khi
    route đổi mà focus đang ở body (dấu hiệu remount), đưa focus về mục
    nav active của trang mới; lần tải đầu không tự giành focus.
    """
    app = (ROOT / "web/src/App.tsx").read_text(encoding="utf-8")
    assert "kite-nav-item.active" in app, "App thiếu khôi phục focus về mục nav active sau điều hướng"
    assert "document.activeElement !== document.body" in app, (
        "khôi phục focus phải chỉ chạy khi focus đã rơi về body (remount), không giành focus của chuột"
    )


def test_mobile_right_overlay_escape_closes_source():
    """Overlay frame phải mobile đóng bằng Esc + trả focus về nút strip.

    Pha 3 Việc 1 mảng B (04/12/2026): probe live trên deploy — mở overlay
    mobile (320×844) rồi Esc: overlay vẫn mở, focus rơi về body. Người
    dùng bàn phím chỉ thoát được bằng chuột. Khắc phục ở Chat: khi
    `mobileRight` mở, nghe Escape → đóng + focus nút `.chat-strip-btn`
    tương ứng tab đang xem.
    """
    chat = (ROOT / "web/src/pages/Chat.tsx").read_text(encoding="utf-8")
    assert "mobileRight" in chat and "Escape" in chat, "Chat thiếu xử lý Escape cho overlay mobile"
    assert "chat-strip-btn" in chat.split("Escape")[1][:600] if "Escape" in chat else False, (
        "Esc đóng overlay phải trả focus về nút strip (.chat-strip-btn)"
    )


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
    for candidate in range(8831, 8841):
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
    assert port is not None, "no free port in 8831-8840"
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


_FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body) return {tag: 'BODY', inSidebar: false};
  const cs = getComputedStyle(el);
  const r = el.getBoundingClientRect();
  const sidebar = document.querySelector('.kite-sidebar');
  const sr = sidebar ? sidebar.getBoundingClientRect() : null;
  const grow = (parseFloat(cs.outlineWidth) || 0) + Math.max(parseFloat(cs.outlineOffset) || 0, 0);
  return {
    tag: el.tagName,
    href: el.getAttribute('href'),
    ariaLabel: el.getAttribute('aria-label'),
    title: el.getAttribute('title'),
    haspopup: el.getAttribute('aria-haspopup'),
    inSidebar: !!el.closest('.kite-sidebar'),
    outlineStyle: cs.outlineStyle, outlineWidth: cs.outlineWidth,
    outlineColor: cs.outlineColor, outlineOffset: cs.outlineOffset,
    focusVisible: el.matches(':focus-visible'),
    outlineWithinSidebarX: sr ? (r.left - grow >= sr.left - 0.5 && r.right + grow <= sr.right + 0.5) : null,
    // Vòng focus so với hộp vùng cuộn .kite-nav: giá trị âm = vòng bị vùng
    // cuộn cắt (Pha 3 Việc 1 mảng B — outline ngoài hộp vùng cuộn bị clip).
    outlineBeyondNav: (() => {
      const nav = document.querySelector('.kite-nav');
      if (!nav || !el.closest('.kite-nav')) return null;
      const nr = nav.getBoundingClientRect();
      return {
        left: Math.round((r.left - grow) - nr.left),
        right: Math.round(nr.right - (r.right + grow)),
        top: Math.round((r.top - grow) - nr.top),
        bottom: Math.round(nr.bottom - (r.bottom + grow)),
      };
    })(),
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


def _open(page, server, path):
    page.goto(server["url"] + path, wait_until="commit", timeout=60_000)
    page.locator(".kite-sidebar").wait_for(timeout=60_000)
    page.wait_for_function(
        f"() => document.querySelector('.kite-nav-item.active')?.getAttribute('href') === {json.dumps(path)}",
        polling=300,
        timeout=60_000,
    )
    page.wait_for_timeout(400)


def _sidebar_walk(page):
    stops = []
    for _ in range(30):
        page.keyboard.press("Tab")
        page.wait_for_timeout(120)
        info = page.evaluate(_FOCUS_JS)
        if info.get("tag") == "BODY" or not info.get("inSidebar"):
            break
        stops.append(info)
    return stops


def _assert_ring(stop, where):
    got = {k: stop.get(k) for k in RING}
    assert got == RING, f"{where}: vòng focus {got} != {RING} (stop={stop})"
    assert stop.get("focusVisible"), f"{where}: điểm dừng không khớp :focus-visible ({stop})"
    # Mục trong vùng cuộn nav: vòng focus không được vượt hộp vùng cuộn
    # (vượt = bị cắt mất cạnh, Pha 3 Việc 1 mảng B).
    beyond = stop.get("outlineBeyondNav")
    if beyond is not None:
        assert all(v >= -1 for v in beyond.values()), (
            f"{where}: vòng focus bị vùng cuộn .kite-nav cắt: {beyond} (stop={stop})"
        )


@pytest.mark.skipif(
    os.environ.get("KITE_WEB_PAGES") != "1",
    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)",
)
def test_sidebar_keyboard_focus_ring_both_pages_collapsed_and_mobile(server):
    from playwright.sync_api import sync_playwright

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
            # Panel mặc định thu lại (Điểm 4): đặt sẵn lựa chọn xổ để đo vòng
            # focus ở trạng thái 232px trước; _open tải lại trang nên App đọc
            # lại localStorage.
            page.evaluate("() => localStorage.setItem('kite-nav-collapsed', '0')")

            # Tổng quan: 12 điểm dừng panel trái (nút thu/xổ + 10 link + khối
            # user), vòng tím 2px từng điểm.
            _open(page, server, "/")
            stops = _sidebar_walk(page)
            hrefs = [s["href"] for s in stops if s["tag"] == "A"]
            assert hrefs == NAV_HREFS, f"thứ tự link panel trái: {hrefs}"
            assert len(stops) == 12, f"muốn 12 điểm dừng panel trái, đo {len(stops)}: {stops}"
            for i, stop in enumerate(stops, 1):
                _assert_ring(stop, f"Tổng quan Tab {i} ({stop.get('href') or stop.get('ariaLabel') or stop.get('title')})")

            # Enter trên link Giám sát điều hướng đúng.
            _open(page, server, "/")
            for _ in range(30):
                page.keyboard.press("Tab")
                page.wait_for_timeout(60)
                if page.evaluate(
                    "() => document.activeElement?.getAttribute('href') === '/giam-sat'"
                    " && !!document.activeElement.closest('.kite-sidebar')"
                ):
                    break
            else:
                raise AssertionError("Tab không tới được link Giám sát ở panel trái")
            page.keyboard.press("Enter")
            page.wait_for_url(server["url"] + "/giam-sat", timeout=30_000)

            # Worker: cùng vòng ở trang thứ hai.
            _open(page, server, "/workers")
            stops = _sidebar_walk(page)
            assert len(stops) == 12, f"Worker: muốn 12 điểm dừng, đo {len(stops)}"
            for i, stop in enumerate(stops, 1):
                _assert_ring(stop, f"Worker Tab {i}")

            # Thu gọn 64px bằng bàn phím: vòng còn đủ và không bị cắt.
            _open(page, server, "/")
            page.keyboard.press("Tab")  # điểm dừng đầu tiên: nút thu panel
            page.wait_for_timeout(150)
            toggle = page.evaluate(_FOCUS_JS)
            assert toggle.get("inSidebar") and toggle["tag"] == "BUTTON", toggle
            _assert_ring(toggle, "nút thu panel")
            page.keyboard.press("Enter")
            page.wait_for_function(
                "() => document.querySelector('.kite-shell')?.classList.contains('kite-shell-collapsed')",
                timeout=15_000,
            )
            width = page.evaluate(
                "() => Math.round(document.querySelector('.kite-sidebar').getBoundingClientRect().width)"
            )
            assert width == 64, f"panel thu gọn phải 64px, đo {width}"
            stops = _sidebar_walk(page)
            assert stops, "panel thu gọn không còn điểm dừng Tab nào"
            for i, stop in enumerate(stops, 1):
                _assert_ring(stop, f"thu gọn Tab {i} ({stop.get('href') or stop.get('ariaLabel')})")
                assert stop.get("outlineWithinSidebarX"), (
                    f"thu gọn Tab {i}: vòng focus vượt mép panel (bị cắt?): {stop}"
                )

            # Thu gọn: link nav vẫn có tên truy cập (aria-label) dù nhãn chữ
            # display:none (Pha 3 Việc 1 mảng B).
            labels = page.evaluate(
                "() => [...document.querySelectorAll('.kite-nav-item')]"
                ".map(a => a.getAttribute('aria-label'))"
            )
            assert len(labels) == 10 and all(labels), (
                f"link nav thu gọn thiếu aria-label: {labels}"
            )

            # Qua lại Chat ↔ shell bằng Enter: focus về mục nav active của
            # trang mới, không rơi về body (sidebar remount — Pha 3 mảng B).
            _open(page, server, "/")
            page.locator('.kite-nav-item[href="/chat"]').focus()
            page.keyboard.press("Enter")
            page.wait_for_url(server["url"] + "/chat", timeout=30_000)
            page.wait_for_function(
                "() => document.activeElement?.getAttribute('href') === '/chat'"
                " && !!document.activeElement.closest('.kite-sidebar')",
                timeout=15_000,
            )
            page.locator('.kite-nav-item[href="/"]').focus()
            page.keyboard.press("Enter")
            page.wait_for_url(server["url"] + "/", timeout=30_000)
            page.wait_for_function(
                "() => document.activeElement?.getAttribute('href') === '/'"
                " && !!document.activeElement.closest('.kite-sidebar')",
                timeout=15_000,
            )

            # Mobile 390px: panel không tràn ngang.
            page.set_viewport_size({"width": 390, "height": 844})
            _open(page, server, "/")
            overflow = page.evaluate(
                "() => ({innerWidth: window.innerWidth,"
                " docScrollWidth: document.documentElement.scrollWidth})"
            )
            assert overflow["docScrollWidth"] == overflow["innerWidth"] == 390, overflow

            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
