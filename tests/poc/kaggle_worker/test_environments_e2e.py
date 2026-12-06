"""Trang Môi trường trong trình duyệt thật (lane moi-truong-e2e, REDO-100).

Phủ demo-catalog §2 + gap-table §2 trên app thật đang chạy:

- load: HTTP 200 + React mount, không kẹt tải, 0 lỗi console/page.
- thẻ env: chip loại / badge trạng thái màu demo, pill nhánh + HEAD 7 ký tự,
  dòng trạng thái sạch/bẩn, 4 ô số liệu (Phiên chat / Task / Bài học / Số node),
  chân thẻ + nút ⋯ góc dưới-phải.
- modal "Tạo môi trường" 620px: mở/đóng, đủ trường, Loại+Nhánh 2 cột,
  chiều cao khóa 544,5 ±2px (3a — demo 544,5px, đo thật 543,83px ở cả
  desktop lẫn mobile 390px) + ghi chú PAT còn nguyên; tạo env Local qua UI
  rồi xóa nó; tạo env clone qua URL file:// rồi xóa —
  CHỈ xóa clone/env tạm do chính test tạo, KHÔNG bao giờ xóa env thật đã seed
  (shop-api / storefront / Mặc định) và KHÔNG bao giờ xóa repo nguồn.
- modal Ngữ cảnh: 4 hàng (Codemap / Bài học / Mô tả / Repo) + tab Context
  ở trang chi tiết; số node trên thẻ khớp số trong tab Context.
- mobile 390px: xếp 1 cột, không tràn ngang.

Chạy chỉ khi có yêu cầu: KITE_WEB_PAGES=1 (giống test_web_pages.py — job
web-pages của CI build trang và cài Chromium của Playwright trước). Trình
duyệt là Chrome thật qua KITE_PAGES_BROWSER (KHÔNG ``playwright install
chromium``); playwright đã có trong venv ~/workspace/kite/.venv.

Hai chế độ chạy (mặc định: dist):
- dist (mặc định): uvicorn phục vụ web/dist đã build, cùng origin với /api
  (đúng quy ước test_web_pages.py / test_environments_e2e.py cũ).
- vite (KITE_E2E_VITE=1): vite dev server trên cổng tự do đầu tiên trong
  8811-8820 + backend test local trên cổng tự do (KHÔNG dùng 8790 cố định
  của vite.config.ts: nhiều lane chạy song song nên 8790 hay bị lane khác
  giữ — lần chạy vite đầu rớt 7/9 test ở setup vì `_port_is_free(8790)`
  False, còn 1 test dính vite của lane khác do cổng 8813 bị cướp giữa lúc
  check và lúc vite bind. Fixture tự viết config tạm
  web/vite.e2e-tmp.config.mjs trỏ proxy /api về backend của chính nó rồi
  xóa sau khi xong, thử từng cổng 8811-8820 cho tới khi vite của mình
  thật sự lên). KHÔNG chạm full deploy 8801.

Fixture seed (tmp_path riêng mỗi test, không đụng DB thật/demo):
- 2 repo git thật: shop-api (main, bẩn — 1 file chưa commit) và storefront
  (develop, sạch), đăng ký bằng đường dẫn local; graph.json cho mỗi repo
  (shop-api 3 node / 2 file, storefront 2 node / 1 file) nên thẻ hiện đúng
  Số node và tab Context đọc cùng graph.
- 1 repo nguồn clone-src (main, sạch) để test tạo clone qua URL file://.
- FakeOps của test_goi2_sessions: repo_status đọc git thật + scheduler
  store thật (counts phiên/task + guard xóa hoạt động); login dùng 1 mã
  TOTP duy nhất theo clock đóng băng NOW (seed KHÔNG login qua TestClient
  để khỏi đốt mã — chống replay sẽ từ chối mã thứ hai giống hệt).
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
import urllib.request

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")

ROOT = Path(__file__).resolve().parents[3]
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
VITE_PORTS = range(8811, 8821)
# Config tạm cho chế độ vite: mirror tối thiểu của web/vite.config.ts, chỉ
# khác đích proxy /api (cổng backend tự do của chính test này). File này
# được fixture viết rồi xóa sau mỗi lần chạy; KHÔNG commit.
VITE_TMP_CONFIG = ROOT / "web" / "vite.e2e-tmp.config.mjs"


def _vite_tmp_config_text(backend_port: int) -> str:
    return f"""// TẠM — do fixture test_environments_e2e.py viết/xóa, không commit.
// Mirror tối thiểu của vite.config.ts, chỉ đổi đích proxy /api.
import react from '@vitejs/plugin-react'

export default {{
  plugins: [react()],
  server: {{ proxy: {{ '/api': {{ target: 'http://127.0.0.1:{backend_port}', ws: true }} }} }},
}}
"""

# Màu demo (demo-catalog §0.1) dạng rgb() như getComputedStyle trả về.
RGB = {
    "chip_github": "rgb(165, 165, 245)",   # #a5a5f5
    "chip_default": "rgb(240, 193, 105)",  # #f0c169
    "chip_local": "rgb(143, 216, 178)",    # #8fd8b2
    "badge_clean": "rgb(126, 214, 168)",   # #7ed6a8
    "badge_dirty": "rgb(240, 193, 105)",   # #f0c169
    "dot_on": "rgb(63, 185, 124)",         # #3fb97c
    "dot_dirty": "rgb(224, 166, 62)",      # #e0a63e
}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


def _wait_up(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 500:
                    return
        except Exception:
            pass
        assert time.monotonic() < deadline, f"{url} did not come up in {timeout}s"
        time.sleep(0.2)


def _vite_ready(proc: subprocess.Popen, log_path: Path, port: int, timeout: float = 30.0) -> bool:
    """True khi chính process vite này đã bind xong cổng: log của nó phải
    chứa dòng ``Local: http://127.0.0.1:<port>/``. Chỉ kiểm HTTP 200 thì
    chưa đủ — cổng có thể đang bị server của lane khác giữ (nó cũng trả
    200), trong khi vite của mình sắp chết EADDRINUSE; lần chạy vite đầu
    đã dính đúng bẫy này (test modal chỉ thấy 1 thẻ vì list trả về từ
    backend của lane khác)."""
    marker = f"Local:   http://127.0.0.1:{port}/"
    deadline = time.monotonic() + timeout
    while True:
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if marker in text:
            return True
        if proc.poll() is not None:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _write_graph(state_dir: Path, env_id: str, nodes: list[dict]) -> None:
    graph_dir = state_dir / "codemap" / env_id / "graphify-out"
    graph_dir.mkdir(parents=True)
    graph = {"nodes": nodes, "links": []}
    (graph_dir / "graph.json").write_text(json.dumps(graph), encoding="utf-8")


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_goi2_sessions import (
        NOW, PASSWORD, SECRET, FakeGateway, FakeOps, git, make_repo,
    )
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
    ops, gateway = FakeOps(tmp_path), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist)

    # Seed: 2 repo git thật + 1 repo nguồn cho test clone. Đăng ký thẳng
    # vào store (không qua HTTP login) để giữ mã TOTP duy nhất cho browser.
    shop_path = tmp_path / "shop-api"
    shop_heads = make_repo(shop_path)
    (shop_path / "dirty.txt").write_text("chưa commit\n", encoding="utf-8")
    store_path = tmp_path / "storefront"
    store_heads = make_repo(store_path, branch="develop")
    git("checkout", "-q", "develop", path=store_path)
    clone_src = tmp_path / "clone-src"
    clone_heads = make_repo(clone_src)
    shop_id = str(store.add_repo("shop-api", str(shop_path)))
    store_id = str(store.add_repo("storefront", str(store_path)))
    _write_graph(tmp_path, shop_id, [
        {"id": "n1", "label": "alpha", "source_file": "a.py", "source_location": "a.py:10"},
        {"id": "n2", "label": "beta()", "source_file": "a.py", "source_location": "a.py:20"},
        {"id": "n3", "label": "Gamma", "source_file": "b.py", "source_location": "b.py:5"},
    ])
    _write_graph(tmp_path, store_id, [
        {"id": "m1", "label": "one", "source_file": "app.py", "source_location": "app.py:3"},
        {"id": "m2", "label": "two()", "source_file": "app.py", "source_location": "app.py:9"},
    ])

    vite_mode = os.environ.get("KITE_E2E_VITE") == "1"
    vite_proc: subprocess.Popen | None = None
    vite_port: int | None = None
    backend_port = _free_port()
    app = create_app(ctx)
    web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=backend_port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    if vite_mode:
        # Backend trên cổng tự do + config tạm trỏ proxy về nó (xem
        # docstring): cổng 8790 cố định hay bị lane khác giữ. Thử từng
        # cổng 8811-8820: check-trống rồi bind vẫn có thể bị cướp giữa
        # chừng (TOCTOU) nên vite chết EADDRINUSE thì thử cổng khác.
        VITE_TMP_CONFIG.write_text(_vite_tmp_config_text(backend_port), encoding="utf-8")
        attempts = 0
        for candidate in VITE_PORTS:
            if attempts >= 4:
                break
            if not _port_is_free(candidate):
                continue
            attempts += 1
            log_path = tmp_path / f"vite-{candidate}.log"
            with open(log_path, "w", encoding="utf-8") as log_file:
                proc = subprocess.Popen(
                    ["node", str(ROOT / "web" / "node_modules" / "vite" / "bin" / "vite.js"),
                     "--config", "vite.e2e-tmp.config.mjs",
                     "--port", str(candidate), "--strictPort", "--host", "127.0.0.1"],
                    cwd=str(ROOT / "web"), stdout=log_file, stderr=subprocess.STDOUT)
            if _vite_ready(proc, log_path, candidate):
                try:
                    _wait_up(f"http://127.0.0.1:{candidate}/", timeout=15)
                except AssertionError:
                    pass
                else:
                    vite_port, vite_proc = candidate, proc
                    break
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        assert vite_port is not None, "no vite port in 8811-8820 came up for this test"
        base_url = f"http://127.0.0.1:{vite_port}"
    else:
        base_url = f"http://127.0.0.1:{backend_port}"
    yield {"url": base_url, "vite_mode": vite_mode, "vite_port": vite_port, "backend_port": backend_port,
           "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD,
           "tmp_path": tmp_path,
           "shop": {"id": shop_id, "path": shop_path, "head": shop_heads["main"]},
           "store": {"id": store_id, "path": store_path, "head": store_heads["develop"]},
           "clone_src": {"path": clone_src, "head": clone_heads["main"]}}
    web.should_exit = True
    thread.join(10)
    if vite_proc is not None:
        vite_proc.terminate()
        try:
            vite_proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            vite_proc.kill()
            vite_proc.wait(timeout=5)
    if VITE_TMP_CONFIG.is_file():
        VITE_TMP_CONFIG.unlink()


def _wait_for_env_list(page, count: int) -> None:
    """Chờ đúng thứ test cần: H1 + đủ số thẻ (expect tự retry tới 30s).

    KHÔNG chờ "mạng lặng" (window.__kiteSettled): dưới tải VM, fetch nền
    (events/shell) khiến 5 frame lặng liên tiếp không bao giờ tới trong 15s
    — 3 test rớt TimeoutError vì thế ở lần chạy dist đầu (30/11). Chờ nội
    dung render mới là wait đúng cho trang này.
    """
    from playwright.sync_api import expect

    expect(page.get_by_role("heading", name="Môi trường")).to_be_visible(timeout=60_000)
    expect(page.locator(".env-card")).to_have_count(count, timeout=60_000)


@contextmanager
def logged_in_page(server, *, viewport=None):
    """Chrome thật, đã đăng nhập, đang ở /environments, đủ 3 thẻ đã seed.

    Yield (page, errors): errors gom pageerror + console error (trừ lỗi tải
    tài nguyên ngoài — cùng bộ lọc với test_web_pages.py). Mỗi test tự
    assert ``not errors`` ở cuối để lỗi nào cũng gắn đúng test.
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            page = browser.new_page(viewport=viewport) if viewport else browser.new_page()
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            # domcontentloaded + timeout dài: dưới tải VM, "load" (đợi hết
            # font/JS) từng timeout 30s; cổng thật là _wait_for_env_list
            # bên dưới. Vite dev còn transform lần đầu nên timeout gấp đôi.
            first_load = 120_000 if server.get("vite_mode") else 60_000
            page.goto(server["url"] + "/", wait_until="domcontentloaded", timeout=first_load)
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            from playwright.sync_api import expect

            expect(page.get_by_role("navigation")).to_be_visible(
                timeout=90_000 if server.get("vite_mode") else 60_000)
            page.goto(server["url"] + "/environments", wait_until="domcontentloaded", timeout=first_load)
            _wait_for_env_list(page, 3)
            yield page, errors
        finally:
            browser.close()


def _card(page, name: str):
    return page.locator(".env-card", has_text=name)


def _stat(card, label: str) -> str:
    return card.locator(".env-stat", has_text=label).locator(".env-stat-value").inner_text()


def _style(locator, prop: str) -> str:
    """getComputedStyle qua element handle (Playwright selector, không dùng
    document.querySelector với pseudo-class riêng của Playwright)."""
    return locator.evaluate(f"el => getComputedStyle(el)['{prop}']")


def _create_modal_height(page) -> float:
    """Chiều cao ổn định của modal Tạo môi trường (.env-create-modal).

    Đo bằng getBoundingClientRect đúng cách lane s3a đo thật (543,83px ở cả
    desktop 1440×900 lẫn mobile 390px). Mantine Modal có transition mở nên
    poll tới khi 2 lần đo liên tiếp lệch ≤0,5px (tối đa 10s); hết hạn thì
    trả số đo cuối để assert bên ngoài báo đúng giá trị thật, không che lỗi.
    """
    modal = page.locator(".env-create-modal")
    modal.wait_for(timeout=15_000)
    deadline = time.monotonic() + 10
    previous = None
    height = 0.0
    while True:
        height = modal.evaluate("el => el.getBoundingClientRect().height")
        if previous is not None and abs(height - previous) <= 0.5:
            return height
        previous = height
        assert time.monotonic() < deadline, f"modal height never stabilized (last {height})"
        time.sleep(0.3)


def _assert_create_modal_height_and_pat_note(page, modal) -> None:
    """Khóa 3a: modal cao 544,5 ±2px (demo) và dòng ghi chú PAT còn nguyên.

    Đo ở trạng thái mặc định kind=github (có trường PAT + ghi chú) — chiều
    cao 543,83px của s3a là của đúng trạng thái này; đổi sang Local thì bộ
    trường khác, không còn là số đo của demo. Ghi chú PAT là dòng +19,39px
    mà gap 9 đã bù: mất ghi chú thì chiều cao cũng lệch, nên khóa cả hai.
    """
    height = _create_modal_height(page)
    assert abs(height - 544.5) <= 2, f"create modal height {height}px, demo 544.5±2 (3a)"
    assert modal.get_by_text("PAT được lưu kín, không hiển thị lại").is_visible(), \
        "ghi chú PAT phải còn nguyên trong modal Tạo môi trường (3a)"


def _open_card_menu(page, name: str):
    _card(page, name).get_by_role("button", name="Mở menu môi trường").click()
    page.locator(".env-menu").wait_for()


def _delete_card_via_menu(page, name: str):
    """Mở menu ⋯ của thẻ -> Xóa -> xác nhận. Chỉ gọi cho env tạm do test tạo."""
    _open_card_menu(page, name)
    page.get_by_role("button", name="Xóa", exact=True).click()
    modal = page.get_by_role("dialog")
    modal.wait_for()
    assert "Xóa môi trường này?" in modal.inner_text()
    modal.get_by_role("button", name="Xóa môi trường", exact=True).click()
    page.locator(".env-card", has_text=name).wait_for(state="detached", timeout=15_000)


# ------------------------------------------------------------------ load

def test_environments_page_loads_without_errors(server):
    with logged_in_page(server) as (page, errors):
        response = page.goto(server["url"] + "/environments",
                             wait_until="domcontentloaded",
                             timeout=120_000 if server.get("vite_mode") else 60_000)
        assert response is not None and response.status == 200
        _wait_for_env_list(page, 3)
        assert page.get_by_role("heading", name="Môi trường").is_visible()
        assert page.get_by_role("button", name="Tạo môi trường").is_visible()
        assert page.locator(".env-card").count() == 3
        assert not page.get_by_text("Đang tải").is_visible()
        assert not errors, "\n".join(errors)


# ------------------------------------------------------------------ thẻ env

def test_env_cards_show_demo_fields(server):
    with logged_in_page(server) as (page, errors):
        # Mặc định: không repo, không nhánh, số liệu "—".
        default = _card(page, "Mặc định")
        assert default.locator(".env-kind-chip").inner_text() == "MẶC ĐỊNH"
        assert default.locator(".env-status-badge").inner_text() == "SẠCH"
        assert "Không gắn repo" in default.inner_text()
        assert "Không có nhánh" in default.inner_text()
        assert "Sạch" in default.inner_text()
        assert _stat(default, "Phiên chat") == "0"
        assert _stat(default, "Task") == "0"
        assert _stat(default, "Bài học") == "—"
        assert _stat(default, "Số node") == "—"
        assert "Mặc định" in default.locator(".env-foot-meta").inner_text()

        # shop-api: main, bẩn, HEAD 7 ký tự khớp git thật, node = 3.
        # Số node + chân thẻ về cùng GET /api/environments (node_count /
        # codemap_built_at trên card, SYN 01/12) — không còn GET /context
        # riêng từng thẻ; vẫn đợi số về rồi mới đọc (đọc ngay khi thẻ vừa
        # render sẽ thấy "—" — đã rớt 1 lần ở chế độ vite, proxy chậm hơn
        # dưới tải).
        from playwright.sync_api import expect

        shop = _card(page, "shop-api")
        expect(shop.locator(".env-stat", has_text="Số node").locator(
            ".env-stat-value")).to_have_text("3", timeout=30_000)
        store = _card(page, "storefront")
        expect(store.locator(".env-stat", has_text="Số node").locator(
            ".env-stat-value")).to_have_text("2", timeout=30_000)
        assert shop.locator(".env-kind-chip").inner_text() == "LOCAL"  # CSS uppercase từ "Local"
        assert shop.locator(".env-status-badge").inner_text() == "CHƯA SẠCH"
        assert "main" in shop.locator(".env-bname").inner_text()
        assert shop.locator(".env-head").inner_text() == server["shop"]["head"][:7]
        assert re.fullmatch(r"[0-9a-f]{7}", shop.locator(".env-head").inner_text())
        assert "Có thay đổi chưa commit" in shop.inner_text()
        assert _stat(shop, "Bài học") == "1"
        assert _stat(shop, "Số node") == "3"
        assert re.search(r"Codemap cập nhật \d{1,2}/\d{1,2}",
                          shop.locator(".env-foot-meta").inner_text())

        # storefront: develop, sạch, HEAD 7 ký tự khớp git thật, node = 2.
        assert store.locator(".env-status-badge").inner_text() == "SẠCH"
        assert "develop" in store.locator(".env-bname").inner_text()
        assert store.locator(".env-head").inner_text() == server["store"]["head"][:7]
        assert "Sạch — không có thay đổi chưa commit" in store.inner_text()
        assert _stat(store, "Số node") == "2"
        assert not errors, "\n".join(errors)


def test_env_card_demo_colors(server):
    with logged_in_page(server) as (page, errors):
        assert _style(_card(page, "Mặc định").locator(".env-kind-chip"), "color") == RGB["chip_default"]
        assert _style(_card(page, "shop-api").locator(".env-kind-chip"), "color") == RGB["chip_local"]
        assert _style(_card(page, "shop-api").locator(".env-status-badge"), "color") == RGB["badge_dirty"]
        assert _style(_card(page, "storefront").locator(".env-status-badge"), "color") == RGB["badge_clean"]
        assert _style(_card(page, "shop-api").locator(".env-status-dot"), "backgroundColor") == RGB["dot_dirty"]
        assert _style(_card(page, "storefront").locator(".env-status-dot"), "backgroundColor") == RGB["dot_on"]
        assert not errors, "\n".join(errors)


def test_card_menu_items_and_dots_button_position(server):
    with logged_in_page(server) as (page, errors):
        # Nút ⋯ ở góc dưới-phải thẻ (demo §2), không phải trên-phải.
        card_box = _card(page, "shop-api").bounding_box()
        dots_box = _card(page, "shop-api").get_by_role(
            "button", name="Mở menu môi trường").bounding_box()
        assert card_box and dots_box
        assert dots_box["x"] + dots_box["width"] >= card_box["x"] + card_box["width"] - 20
        assert dots_box["y"] + dots_box["height"] >= card_box["y"] + card_box["height"] - 16

        # Menu đủ 7 mục đúng thứ tự demo; Mặc định khóa Xóa / Đồng bộ / PAT / Sửa mô tả.
        _open_card_menu(page, "Mặc định")
        items = page.locator(".env-menu button").all_inner_texts()
        assert items == ["Xem chi tiết", "Ngữ cảnh", "Đồng bộ", "Quản lý PAT",
                         "Sửa mô tả", "Xây lại codemap", "Xóa"]
        menu = page.locator(".env-menu")
        for label in ["Đồng bộ", "Quản lý PAT", "Sửa mô tả", "Xóa"]:
            assert menu.get_by_role("button", name=label, exact=True).is_disabled()
        assert menu.get_by_role("button", name="Ngữ cảnh", exact=True).is_enabled()
        page.keyboard.press("Escape")
        page.locator(".env-menu").wait_for(state="detached")

        # shop-api (Local): Xóa được; PAT khóa vì chỉ repo GitHub mới dùng PAT.
        _open_card_menu(page, "shop-api")
        menu = page.locator(".env-menu")
        assert menu.get_by_role("button", name="Xóa", exact=True).is_enabled()
        assert menu.get_by_role("button", name="Quản lý PAT", exact=True).is_disabled()
        page.keyboard.press("Escape")
        assert not errors, "\n".join(errors)


# ------------------------------------------------------------------ modal tạo

def test_create_modal_layout_and_close(server):
    with logged_in_page(server) as (page, errors):
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        assert "Tạo môi trường" in modal.inner_text()
        box = page.locator(".env-modal-content").bounding_box()
        assert box and abs(box["width"] - 620) <= 2, f"modal width {box}"
        # 3a: chiều cao khớp demo 544,5 ±2px + ghi chú PAT còn nguyên.
        _assert_create_modal_height_and_pat_note(page, modal)
        for placeholder in ["vd: billing-api", "https://github.com/23521549-lang/ten-repo",
                            "ghp_…", "Mô tả ngắn cho môi trường này"]:
            assert modal.get_by_placeholder(placeholder).is_visible(), placeholder
        # Loại + Nhánh 2 cột cạnh nhau (cùng hàng, không chồng). Chỉ đếm
        # wrapper field thật: Mantine Select còn render 1 <input> ẩn
        # (display:none, 0x0) làm con trực tiếp của .env-form-row.
        fields = modal.locator(".env-form-row > div.mantine-InputWrapper-root")
        kind_box = fields.nth(0).bounding_box()
        branch_box = fields.nth(1).bounding_box()
        assert kind_box and branch_box
        assert abs(kind_box["y"] - branch_box["y"]) <= 2
        assert kind_box["x"] + kind_box["width"] <= branch_box["x"] + 2
        assert modal.get_by_role("button", name="Hủy", exact=True).is_visible()
        assert modal.get_by_role("button", name="Tạo môi trường", exact=True).is_visible()
        # Đóng bằng Hủy không tạo gì; mở lại, đóng bằng Escape cũng không tạo gì.
        modal.get_by_role("button", name="Hủy", exact=True).click()
        modal.wait_for(state="detached")
        assert page.locator(".env-card").count() == 3
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal.wait_for()
        page.keyboard.press("Escape")
        modal.wait_for(state="detached")
        assert page.locator(".env-card").count() == 3
        assert not errors, "\n".join(errors)


# ------------------------------------------------------------------ Gap-3 delete

def test_create_local_env_via_modal_then_delete_it(server):
    """Local path: tạo qua UI -> xóa qua UI; thư mục repo nguồn còn nguyên."""
    tmp_repo = server["tmp_path"] / "e2e-tam-local-src"
    from tests.poc.kaggle_worker.test_goi2_sessions import make_repo
    make_repo(tmp_repo)
    with logged_in_page(server) as (page, errors):
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        modal.get_by_placeholder("vd: billing-api").fill("e2e-tam-local")
        modal.get_by_role("combobox").first.click()
        page.get_by_role("option", name="Local").click()
        modal.get_by_placeholder("/home/ubuntu/sweetpaw").fill(str(tmp_repo))
        modal.get_by_placeholder("Mô tả ngắn cho môi trường này").fill("env tạm do test e2e tạo")
        modal.get_by_role("button", name="Tạo môi trường", exact=True).click()
        page.wait_for_url(re.compile(r"/environments/\d+$"), timeout=15_000)
        from playwright.sync_api import expect

        expect(page.get_by_role("heading", name="e2e-tam-local")).to_be_visible(timeout=15_000)
        page.goto(server["url"] + "/environments")
        _wait_for_env_list(page, 4)
        expect(_card(page, "e2e-tam-local")).to_be_visible(timeout=15_000)
        _delete_card_via_menu(page, "e2e-tam-local")
        assert page.locator(".env-card").count() == 3
        # Env thật đã seed còn đủ; repo nguồn của env tạm không bị đụng.
        for name in ["Mặc định", "shop-api", "storefront"]:
            assert _card(page, name).is_visible(), name
        assert (tmp_repo / "README.md").is_file()
        assert (tmp_repo / ".git").is_dir()
        assert not errors, "\n".join(errors)


def test_create_clone_env_via_modal_and_delete_removes_only_clone(server):
    """URL clone (file://): tạo qua UI -> xóa qua UI; chỉ thư mục clone
    trong <state>/envs bị xóa, repo nguồn còn nguyên."""
    src = server["clone_src"]["path"]
    with logged_in_page(server) as (page, errors):
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        modal.get_by_placeholder("vd: billing-api").fill("e2e-tam-clone")
        modal.get_by_placeholder("https://github.com/23521549-lang/ten-repo").fill(f"file://{src}")
        modal.get_by_role("button", name="Tạo môi trường", exact=True).click()
        page.wait_for_url(re.compile(r"/environments/\d+$"), timeout=30_000)
        page.goto(server["url"] + "/environments")
        _wait_for_env_list(page, 4)
        clone_card = _card(page, "e2e-tam-clone")
        assert clone_card.locator(".env-kind-chip").inner_text() == "GITHUB"
        assert _style(clone_card.locator(".env-kind-chip"), "color") == RGB["chip_github"]
        assert clone_card.locator(".env-head").inner_text() == server["clone_src"]["head"][:7]
        clone_dirs = list((server["tmp_path"] / "envs").glob("clone-*/repo"))
        assert len(clone_dirs) == 1 and clone_dirs[0].is_dir()
        # GitHub kind: Quản lý PAT mở được.
        _open_card_menu(page, "e2e-tam-clone")
        assert page.locator(".env-menu").get_by_role(
            "button", name="Quản lý PAT", exact=True).is_enabled()
        page.keyboard.press("Escape")
        _delete_card_via_menu(page, "e2e-tam-clone")
        assert not clone_dirs[0].exists(), "clone dir must be removed by delete"
        assert (src / "README.md").is_file(), "source repo must survive a clone delete"
        assert (src / ".git").is_dir()
        for name in ["Mặc định", "shop-api", "storefront"]:
            assert _card(page, name).is_visible(), name
        assert not errors, "\n".join(errors)


# ------------------------------------------------------------------ ngữ cảnh

def test_context_modal_views_and_detail_context_tab(server):
    with logged_in_page(server) as (page, errors):
        _open_card_menu(page, "shop-api")
        page.get_by_role("button", name="Ngữ cảnh", exact=True).click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        assert "Ngữ cảnh — shop-api" in modal.inner_text()
        # Số node trên thẻ (3) khớp số trong hàng Codemap của modal. Bundle
        # ngữ cảnh tải async sau khi modal mở nên đợi hàng Codemap hiện số
        # rồi mới đọc — đọc ngay sẽ thấy "Chưa tạo bản đồ code".
        from playwright.sync_api import expect

        expect(modal.get_by_role("button", name=re.compile(r"Codemap"))).to_contain_text(
            "2 file · 3 node", timeout=30_000)
        assert "2 file · 3 node" in modal.inner_text()
        assert "1 bài học" in modal.inner_text()
        modal.get_by_role("button", name=re.compile(r"Codemap")).click()
        assert "2 file · 3 node" in modal.inner_text()
        expect(modal.get_by_text("a.py", exact=True)).to_be_visible(timeout=15_000)
        expect(modal.get_by_text("b.py", exact=True)).to_be_visible(timeout=15_000)
        modal.get_by_role("button", name="‹ Quay lại").click()
        modal.get_by_role("button", name=re.compile(r"Bài học áp dụng")).click()
        assert "test lesson" in modal.inner_text()
        modal.get_by_role("button", name="‹ Quay lại").click()
        modal.get_by_role("button", name="Mô tả").click()
        assert "Chưa có mô tả." in modal.inner_text()
        modal.get_by_role("button", name="‹ Quay lại").click()
        modal.get_by_role("button", name="Repo").click()
        assert str(server["shop"]["path"]) in modal.inner_text()
        page.keyboard.press("Escape")
        modal.wait_for(state="detached")

        # Tab Context ở trang chi tiết đọc cùng graph: 3 node, file a.py.
        _open_card_menu(page, "shop-api")
        page.get_by_role("button", name="Xem chi tiết", exact=True).click()
        page.wait_for_url(re.compile(r"/environments/\d+$"), timeout=15_000)
        page.get_by_role("tab", name="Ngữ cảnh").click()
        page.wait_for_url(re.compile(r"/environments/\d+/context$"), timeout=15_000)
        expect(page.get_by_text("a.py (2)")).to_be_visible(timeout=15_000)
        expect(page.get_by_text("b.py (1)")).to_be_visible(timeout=15_000)
        assert not errors, "\n".join(errors)


# ------------------------------------------------- Pha 3 Việc 2: mô tả 2000


def _record_env_writes(page) -> list[str]:
    """Ghi mọi request ghi vào /api/environments (tạo/lưu mô tả) để khẳng
    định 0 request khi mô tả quá trần."""
    from urllib.parse import urlparse

    sent: list[str] = []

    def _record(request):
        path = urlparse(request.url).path
        if request.method in ("POST", "PATCH", "PUT") and path.startswith("/api/environments"):
            sent.append(f"{request.method} {path}")

    page.on("request", _record)
    return sent


def _type_over_description_limit(page, field) -> None:
    """Đưa ô mô tả (đã focus) lên 2001 ký tự: nạp bulk bằng insert_text
    tới 1999 rồi vượt biên bằng 2 phím thật.

    Gõ thật cả 2001 ký tự đo được ~148ms/ký tự trên VM này (≈296s —
    vượt mọi timeout hợp lý, test chết ở press_sequentially trước khi
    chạm assertion). Chỉ 2 ký tự cuối đi bằng phím thật, đúng cơ chế
    maxlength chặn: trước sửa phím thứ 2001 bị ăn mất, giá trị dừng ở
    2000 và assertion độ dài đỏ; sau sửa giá trị là 2001. insert_text
    chỉ nạp phần dưới trần nên không che được lỗi cắt lặng.
    """
    page.keyboard.insert_text("a" * 1999)
    field.press_sequentially("aa", timeout=60_000)


def test_description_over_2000_in_edit_modal_shows_field_error_and_sends_nothing(server):
    """Mô tả 2001 ký tự ở modal Sửa mô tả: không bị cắt lặng còn 2000.

    Trước sửa maxLength=2000 cắt phần vượt không báo và Lưu lưu bản đã
    cắt. Sau sửa: giá trị giữ nguyên, lỗi tại trường kèm số ký tự, nút
    Lưu khóa, 0 PATCH. Xóa về đúng 2000 thì lỗi mất và nút mở lại.
    Ký tự vượt biên đi bằng phím thật (fill() đặt value bằng JS, không
    qua maxlength) — xem _type_over_description_limit.
    """
    from playwright.sync_api import expect

    with logged_in_page(server) as (page, errors):
        sent = _record_env_writes(page)
        _open_card_menu(page, "shop-api")
        page.get_by_role("button", name="Sửa mô tả", exact=True).click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        assert "Sửa mô tả — shop-api" in modal.inner_text()
        area = modal.locator("textarea")
        area.click()
        _type_over_description_limit(page, area)
        assert len(area.input_value()) == 2001, (
            f"mô tả 2001 ký tự bị cắt còn {len(area.input_value())} — maxLength cắt lặng còn tồn tại"
        )
        expect(modal.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_be_visible(
            timeout=5_000
        )
        save = modal.get_by_role("button", name="Lưu mô tả", exact=True)
        assert save.is_disabled(), "mô tả quá trần mà nút Lưu vẫn mở"
        assert sent == [], f"mô tả sai mà vẫn gửi request: {sent}"
        page.keyboard.press("Backspace")
        assert len(area.input_value()) == 2000
        expect(modal.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_have_count(0)
        assert save.is_enabled(), "mô tả đúng 2000 ký tự phải lưu được"
        assert sent == [], f"chưa bấm Lưu mà đã gửi request: {sent}"
        assert not errors, "\n".join(errors)


def test_description_over_2000_in_create_modal_blocks_create(server):
    """Mô tả quá trần ở modal Tạo môi trường khóa nút Tạo, 0 POST."""
    from playwright.sync_api import expect

    with logged_in_page(server) as (page, errors):
        sent = _record_env_writes(page)
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        modal.get_by_placeholder("vd: billing-api").fill("e2e-mo-ta-dai")
        modal.get_by_placeholder("https://github.com/23521549-lang/ten-repo").fill(
            "https://github.com/23521549-lang/e2e-mo-ta-dai"
        )
        desc = modal.get_by_placeholder("Mô tả ngắn cho môi trường này")
        desc.click()
        _type_over_description_limit(page, desc)
        assert len(desc.input_value()) == 2001, (
            f"mô tả 2001 ký tự bị cắt còn {len(desc.input_value())} — maxLength cắt lặng còn tồn tại"
        )
        expect(modal.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_be_visible(
            timeout=5_000
        )
        create = modal.get_by_role("button", name="Tạo môi trường", exact=True)
        assert create.is_disabled(), "mô tả quá trần mà nút Tạo vẫn mở"
        assert sent == [], f"mô tả sai mà vẫn gửi request: {sent}"
        page.keyboard.press("Backspace")
        assert len(desc.input_value()) == 2000
        expect(modal.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_have_count(0)
        assert create.is_enabled(), "mô tả đúng 2000 ký tự phải tạo được"
        assert sent == [], f"chưa bấm Tạo mà đã gửi request: {sent}"
        assert not errors, "\n".join(errors)


def test_description_over_2000_in_context_tab_shows_field_error_and_sends_nothing(server):
    """Ô mô tả ở tab Ngữ cảnh trang chi tiết: cùng luật 2000 tại trường."""
    from playwright.sync_api import expect

    with logged_in_page(server) as (page, errors):
        sent = _record_env_writes(page)
        _open_card_menu(page, "shop-api")
        page.get_by_role("button", name="Xem chi tiết", exact=True).click()
        page.wait_for_url(re.compile(r"/environments/\d+$"), timeout=15_000)
        page.get_by_role("tab", name="Ngữ cảnh").click()
        page.wait_for_url(re.compile(r"/environments/\d+/context$"), timeout=15_000)
        area = page.get_by_placeholder("Repo này để làm gì, kiến trúc tóm tắt, quy ước…")
        area.wait_for(timeout=15_000)
        area.click()
        _type_over_description_limit(page, area)
        assert len(area.input_value()) == 2001, (
            f"mô tả 2001 ký tự bị cắt còn {len(area.input_value())} — maxLength cắt lặng còn tồn tại"
        )
        expect(page.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_be_visible(
            timeout=5_000
        )
        save = page.get_by_role("button", name="Lưu mô tả", exact=True)
        assert save.is_disabled(), "mô tả quá trần mà nút Lưu vẫn mở"
        assert sent == [], f"mô tả sai mà vẫn gửi request: {sent}"
        page.keyboard.press("Backspace")
        assert len(area.input_value()) == 2000
        expect(page.get_by_text("Mô tả tối đa 2000 ký tự", exact=False)).to_have_count(0)
        assert save.is_enabled(), "mô tả đúng 2000 ký tự phải lưu được"
        assert sent == [], f"chưa bấm Lưu mà đã gửi request: {sent}"
        assert not errors, "\n".join(errors)


# ------------------------------------------------------------------ mobile

def test_mobile_390px_stacks_without_horizontal_overflow(server):
    with logged_in_page(server, viewport={"width": 390, "height": 844}) as (page, errors):
        assert page.get_by_role("heading", name="Môi trường").is_visible()
        assert page.get_by_role("button", name="Tạo môi trường").is_visible()
        assert page.locator(".env-card").count() == 3
        overflow = page.evaluate(
            "() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth)")
        assert overflow <= 390, f"horizontal overflow: scrollWidth={overflow}"
        boxes = [b for b in (page.locator(".env-card").nth(i).bounding_box() for i in range(3)) if b]
        assert len(boxes) == 3
        # 1 cột: các thẻ cùng x, thẻ sau nằm dưới thẻ trước.
        assert max(b["x"] for b in boxes) - min(b["x"] for b in boxes) <= 2
        assert boxes[1]["y"] >= boxes[0]["y"] + boxes[0]["height"] - 2
        assert boxes[2]["y"] >= boxes[1]["y"] + boxes[1]["height"] - 2
        for box in boxes:
            assert box["x"] + box["width"] <= 390
        # Modal tạo vẫn vừa màn hình 390px.
        page.get_by_role("button", name="Tạo môi trường").first.click()
        modal = page.get_by_role("dialog")
        modal.wait_for()
        box = page.locator(".env-modal-content").bounding_box()
        assert box and box["x"] >= 0 and box["x"] + box["width"] <= 390
        # 3a (mobile): chiều cao vẫn 544,5 ±2px như desktop (s3a đo 351×543,83
        # ở 390px) và ghi chú PAT vẫn hiện, không bị cắt bởi viewport hẹp.
        _assert_create_modal_height_and_pat_note(page, modal)
        assert not errors, "\n".join(errors)
