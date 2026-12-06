"""Trang Connect trong trình duyệt thật (Playwright) — REDO-100 lane connect-e2e.

Chạy khi được yêu cầu: KITE_WEB_PAGES=1 (giống test_web_pages.py; CI's
web-pages job build trang và cài Chromium của Playwright trước).
KITE_PAGES_BROWSER=/path/to/chrome dùng trình duyệt riêng thay vì của
Playwright; mặc định dùng Chrome thật của puppeteer (KHÔNG ``playwright
install chromium``).

KITE_E2E_VITE=1: chạy qua vite dev server thay vì web/dist đã build —
mẫu test_environments_e2e.py (lane moi-truong): backend thật trên cổng
tự do, fixture viết config tạm web/vite.e2e-tmp.config.mjs (mirror tối
thiểu của vite.config.ts, chỉ đổi đích proxy /api về backend của chính
nó) rồi xóa sau khi xong, thử từng cổng 8811-8820 cho tới khi vite của
mình bind được. Kiểm sẵn sàng bằng log của chính process vite đó (dòng
``Local: http://127.0.0.1:<port>/``) — chỉ kiểm HTTP 200 thì chưa đủ vì
cổng có thể đang bị server của lane khác giữ. Mặc định (không đặt biến):
backend phục vụ web/dist trên cổng tự do đầu tiên trong 8811-8820.

Back end là app thật (``create_app``) chạy bằng uvicorn trên cổng local
thuộc dải 8811-8820 (``KITE_CONNECT_E2E_PORT`` ghim một cổng trong dải,
mặc định lấy cổng trống đầu tiên trong dải) — dữ liệu mẫu trong thư mục
tạm, không đụng DB thật/demo, không dùng key thật: mọi token trong file
này đều là giá trị giả (seed chỉ ghi registry, không có secret nào).

Seed bám demo-catalog.md §6 (4 MCP / 4 skill / 4 platform, quét ngày
28/11/2026) để đối chiếu đúng các flow demo; hai điểm khác demo là hành
vi thật đã ghi ở connect-vis.md D1/D2 nên test ghim hành vi thật:
- tab "Công cụ" đếm 7 (catalogue BE luôn có github/ntfy/drive/docs +
  3 platform seed), không phải 4 như demo tĩnh;
- thẻ postgres-shop / bao-cao-thu-ky quét đạt nhưng chưa bật hiện
  "Chờ duyệt" (``pending_approval``), không phải "Đã tắt" như demo.

Phạm vi: trang load (HTTP 200 + React mount, không kẹt tải) + 0 lỗi
console/page; tab + số đếm; thẻ MCP/skill/platform đúng demo; toggle
bật/tắt đúng màu (bật ``#6c6ce5``, tắt ``#101016``) và đổi trạng thái +
số đếm thật qua API; search lọc đúng + ô tìm cap 460px; trạng thái
"Chờ duyệt" vs "Đã tắt"; ``pending_scan`` / quét fail khóa switch;
modal "Thêm MCP" mở/đóng; mobile 390px xếp chồng, không tràn ngang.

KHÔNG phủ ở đây (đã có lane khác hoặc cần scanner/mạng thật):
- nút "Quét lại" chạy scanner thật (API đã ghim bằng fake scan ở
  test_connect_lane_connect_page.py; scanner thật cần binary/mạng).

Submit form "Thêm MCP" trọn luồng F2 (path mã nguồn, gợi ý Package,
đổi kind, path hệ thống/symlink, PyPI, bảng quét mobile) được phủ ở
các test ``test_f2_*`` cuối file (lane c2-e2e): trình duyệt + BE thật,
chỉ mock ở seam ngoài VM không có — ``run_mcpiranha`` (binary
mcpiranha), registry/OSV/tải gói (``_http_get_json``/``_http_post_json``/
``_http_get_bytes``) và container quét (``list_tools_in_container``,
Docker). Tools/list của MCP local là server stdio thật (script MCP tối
thiểu trong thư mục tạm trả ``tools: []``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import threading
import time

import pytest

pytestmark = [
    pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                       reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)"),
    # Vòng thử cổng của fixture cố tình bind vào cổng có thể đã bị lane
    # khác giữ -> thread uvicorn của lần thử đó chết với SystemExit; lần
    # thử sau bind được và test vẫn chạy đúng. Lọc warning đó ở file này.
    pytest.mark.filterwarnings(
        "ignore:Exception in thread.*:pytest.PytestUnhandledThreadExceptionWarning"),
]
pytest.importorskip("playwright")

from poc.kaggle_worker import connect as engine  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
CHROME = os.environ.get(
    "KITE_PAGES_BROWSER",
    str(Path.home() / ".cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"))
# Cổng của lane: dải tự do 8811-8820 (không dùng deploy chung 8801).
PORT_RANGE = range(8811, 8821)
# Config tạm cho chế độ vite: mirror tối thiểu của web/vite.config.ts, chỉ
# khác đích proxy /api (cổng backend tự do của chính test này). File này
# được fixture viết rồi xóa sau mỗi lần chạy; KHÔNG commit.
VITE_TMP_CONFIG = ROOT / "web" / "vite.e2e-tmp.config.mjs"
ON_TRACK = "rgb(108, 108, 229)"   # #6c6ce5 — toggle bật (demo §6)
OFF_TRACK = "rgb(16, 16, 22)"     # #101016 — toggle tắt (demo §6)
BLOCKED_SCAN_TEXT = "Chưa quét đạt — quét rồi chờ duyệt trước khi bật."


# ---------------------------------------------------------- seed (bám demo §6)

def _scan(verdict, version, findings=None):
    return {
        "verdict": verdict,
        "scanned_at": "2026-11-28T09:00:00+00:00",
        "scanner": "kite-scan",
        "scanner_version": version,
        "findings": findings or [],
    }


def _mcp(name, kind, config, ntools, version, enabled, verdict, findings=None):
    return {
        "id": engine.new_tool_id(),
        "kind": kind,
        "name": name,
        "enabled": enabled,
        "config": config,
        "lock": None,
        "last_scan": _scan(verdict, version, findings),
        "tools": [f"{name}-tool-{i + 1}" for i in range(ntools)],
    }


def _skill(name, path, version, enabled):
    return {
        "id": engine.new_tool_id(),
        "kind": "skill",
        "name": name,
        "enabled": enabled,
        "config": {"path": path},
        "lock": {"version": version},
        "last_scan": _scan("pass", version),
    }


def _demo_registry():
    return {
        "mcp": [
            _mcp("filesystem", "local",
                 {"command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "~/repos"],
                  "version": "1.0"},
                 12, "1.0", True, "pass"),
            _mcp("github", "remote",
                 {"url": "https://api.githubcopilot.com/mcp/", "version": "1.0"},
                 26, "1.0", True, "pass"),
            _mcp("postgres-shop", "local",
                 {"command": ["npx", "-y", "@modelcontextprotocol/server-postgres",
                              "postgresql://localhost:5432/shop"], "version": "0.6.2"},
                 8, "0.6.2", False, "pass"),
            _mcp("fetch", "remote",
                 {"url": "https://mcp.example.com/fetch", "version": "0.3.0"},
                 3, "0.3.0", False, "fail",
                 [{"rule": "unverified-source", "severity": "medium",
                   "message": "Nguồn phát hành chưa được xác thực đầy đủ."}]),
        ],
        "skills": [
            _skill("chat-loc-ngu-canh", "skills/chat-loc-ngu-canh", "1.2", True),
            _skill("review-patch", "skills/review-patch", "0.9", True),
            _skill("codemap-graphify", "skills/codemap-graphify", "2.0", True),
            _skill("bao-cao-thu-ky", "skills/bao-cao-thu-ky", "1.0", False),
        ],
        "platforms": [
            {"id": "temporal", "name": "Temporal", "kind": "ĐIỀU PHỐI WORKFLOW",
             "detail": "Chạy và theo dõi các workflow giao task cho worker.",
             "status": "configured", "enabled": True},
            {"id": "docker-sandbox", "name": "Docker sandbox", "kind": "MÔI TRƯỜNG CHẠY",
             "detail": "Mỗi task chạy trong container riêng, không có Internet.",
             "status": "configured", "enabled": True},
            {"id": "llama-gateway", "name": "llama.cpp gateway", "kind": "API MODEL",
             "detail": "Cổng OpenAI-compatible tới các model GGUF chạy trên Kaggle và RunPod.",
             "status": "configured", "enabled": True},
            {"id": "ntfy", "name": "ntfy", "kind": "THÔNG BÁO ĐẨY",
             "detail": "Đẩy thông báo khi task xong hoặc cần bạn duyệt.",
             "status": "not_configured", "enabled": False},
        ],
    }


def _pending_registry():
    """Seed demo + 1 MCP chưa quét (``pending_scan``): khóa switch, hiện
    "Chờ quét" / "Chưa quét". Tách riêng vì nó đổi số đếm tab MCP 4 -> 5."""
    registry = _demo_registry()
    registry["mcp"].append({
        "id": engine.new_tool_id(),
        "kind": "local",
        "name": "moi-chua-quet",
        "enabled": False,
        "config": {"command": ["python3", "server.py"], "version": "1.0"},
        "lock": None,
        "last_scan": None,
        "tools": [],
    })
    return registry


# ---------------------------------------------------------- server fixture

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


def _vite_tmp_config_text(backend_port: int) -> str:
    return f"""// TẠM — do fixture test_connect_e2e.py viết/xóa, không commit.
// Mirror tối thiểu của vite.config.ts, chỉ đổi đích proxy /api.
import react from '@vitejs/plugin-react'

export default {{
  plugins: [react()],
  server: {{ proxy: {{ '/api': {{ target: 'http://127.0.0.1:{backend_port}', ws: true }} }} }},
}}
"""


def _vite_ready(proc, log_path: Path, port: int, timeout: float = 30.0) -> bool:
    """True khi chính process vite này đã bind xong cổng: log của nó phải
    chứa dòng ``Local: http://127.0.0.1:<port>/``. Chỉ kiểm HTTP 200 thì
    chưa đủ — cổng có thể đang bị server của lane khác giữ (nó cũng trả
    200), trong khi vite của mình sắp chết EADDRINUSE (mẫu
    test_environments_e2e.py)."""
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


def _stop_proc(proc) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _start_backend(app, *, vite_mode: bool):
    """Backend thật trên cổng tự do: chế độ dist thử từng cổng 8811-8820
    (retry vì dải dùng chung với các lane khác), chế độ vite dùng cổng
    tạm (vite mới là cổng 8811-8820, proxy về đây)."""
    import uvicorn

    if vite_mode:
        ports = [_free_port()]
    else:
        ports = list(PORT_RANGE)
    last_error: Exception | None = None
    for port in ports:
        web = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        thread = threading.Thread(target=web.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not web.started:
            if not thread.is_alive():
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        if web.started:
            print(f"[connect-e2e] backend on http://127.0.0.1:{port}")
            return port, web, thread
        last_error = RuntimeError(f"uvicorn không lên được ở cổng {port}")
        web.should_exit = True
        thread.join(5)
    raise RuntimeError(f"không bind được backend ở cổng nào trong {ports}") from last_error


def _start_vite(tmp_path, backend_port: int):
    """Vite dev trên cổng tự do đầu tiên trong 8811-8820 (mẫu
    test_environments_e2e.py): config tạm trỏ proxy /api về backend của
    chính test này; gọi node trực tiếp (không qua npx — npx chết thì con
    vite thành orphan và giữ cổng)."""
    VITE_TMP_CONFIG.write_text(_vite_tmp_config_text(backend_port), encoding="utf-8")
    attempts = 0
    for candidate in PORT_RANGE:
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
            print(f"[connect-e2e] vite dev on http://127.0.0.1:{candidate} (backend :{backend_port})")
            return candidate, proc
        _stop_proc(proc)
    if VITE_TMP_CONFIG.is_file():
        VITE_TMP_CONFIG.unlink()
    raise RuntimeError("no vite port in 8811-8820 came up for this test")


def _start_server(tmp_path, registry, *, real_clock=False):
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
    # real_clock (test F2): đồng hồ thật để đăng nhập theo kỷ luật TOTP
    # đầu cửa sổ 30s; mặc định giữ NOW cố định như các test cũ.
    clock = time.time if real_clock else (lambda: NOW)
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=clock)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    engine.save_registry(tmp_path, registry)
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=FakeGateway(),
                     clock=clock, events_every=0.05, secure_cookies=False, dist=dist)
    vite_mode = os.environ.get("KITE_E2E_VITE") == "1"
    backend_port, web, thread = _start_backend(create_app(ctx), vite_mode=vite_mode)
    vite_proc = None
    vite_port = None
    try:
        if vite_mode:
            vite_port, vite_proc = _start_vite(tmp_path, backend_port)
            url = f"http://127.0.0.1:{vite_port}"
        else:
            url = f"http://localhost:{backend_port}"
    except Exception:
        web.should_exit = True
        thread.join(10)
        raise
    return {"url": url, "port": vite_port or backend_port, "backend_port": backend_port,
            "vite_mode": vite_mode, "vite_port": vite_port, "real_clock": real_clock,
            "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD,
            "web": web, "thread": thread, "vite_proc": vite_proc}


def _stop_server(started):
    if started.get("vite_proc") is not None:
        _stop_proc(started["vite_proc"])
    started["web"].should_exit = True
    started["thread"].join(10)
    if VITE_TMP_CONFIG.is_file():
        VITE_TMP_CONFIG.unlink()


@pytest.fixture
def server(tmp_path):
    started = _start_server(tmp_path, _demo_registry())
    yield started
    _stop_server(started)


@pytest.fixture
def server_pending(tmp_path):
    started = _start_server(tmp_path, _pending_registry())
    yield started
    _stop_server(started)


# ---------------------------------------------------------- browser helpers

def _launch(playwright):
    """Chrome thật (KITE_PAGES_BROWSER hoặc Chrome của puppeteer) — không
    bao giờ ``playwright install chromium``."""
    assert Path(CHROME).is_file(), f"Chrome thật không thấy ở {CHROME} (đặt KITE_PAGES_BROWSER)"
    return playwright.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])


def _open_browser(playwright, errors, *, width=1280, height=800):
    """Mở browser + page đã gắn bộ thu lỗi console/page; trả (browser, page).
    Caller đóng browser trong finally (mẫu test_chat_page_e2e.py)."""
    browser = _launch(playwright)
    page = browser.new_page(viewport={"width": width, "height": height})
    page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
    # Lỗi "Failed to load resource" của back end giả / Google Fonts fail
    # trên VM không phải lỗi của trang (như test_web_pages.py).
    page.on("console", lambda message: message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"{page.url}: console: {message.text}"))
    return browser, page


def _login(page, server):
    """Đăng nhập qua form. Chờ đúng response POST /api/auth/login (cookie
    phiên đã đặt) thay vì chờ nav của trang Tổng quan: nav chỉ hiện sau khi
    React mount + văn phòng 3D render, dưới tải chung việc đó từng quá
    30s trong khi login thật ra đã xong — chờ response là chờ đúng thứ cần
    chờ, rồi mới goto (goto ngay sẽ hủy POST đang chạy, xem
    test_chat_page_e2e.py)."""
    page.goto(server["url"] + "/", wait_until="domcontentloaded", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    with page.expect_response("**/api/auth/login", timeout=60_000) as resp_info:
        page.keyboard.press("Enter")
    assert resp_info.value.status == 200, f"login HTTP {resp_info.value.status}"


def _open_connect(page, server):
    """Đăng nhập rồi mở /connect, chờ H1 hiện (60s).

    KHÔNG chờ "mạng lặng" (fetch quiet frames — mẫu cũ của
    test_web_pages.py): dưới tải VM, fetch nền (events/shell) khiến 5
    frame lặng liên tiếp không bao giờ tới trong 15s (bài học của lane
    moi-truong, test_environments_e2e.py). Chờ nội dung render (H1 +
    số thẻ ở từng test) mới là wait đúng cho trang này."""
    from playwright.sync_api import expect

    _login(page, server)
    response = page.goto(server["url"] + "/connect", wait_until="domcontentloaded", timeout=60_000)
    assert response is not None and response.status == 200, f"/connect HTTP {response.status if response else None}"
    expect(page.get_by_role("heading", name="Connect")).to_be_visible(timeout=60_000)


def _card(page, name):
    """Thẻ có tên ``name`` trong tab đang mở (tên là duy nhất trong tab)."""
    return page.locator(".connect-card", has_text=name)


def _switch(card):
    return card.get_by_role("switch")


def _expect_track_color(card, expected):
    """Chờ (poll, không sleep) tới khi track toggle đúng màu mong đợi.
    Track của Mantine có CSS transition nên đo ngay sau khi bật/tắt có thể
    bắt đúng lúc đang chuyển màu (từng đo được rgb(105,105,223) giữa
    #101016 và #6c6ce5) — to_have_css tự retry tới khi màu tới nơi."""
    from playwright.sync_api import expect

    expect(card.locator(".mantine-Switch-track")).to_have_css(
        "background-color", expected, timeout=10_000)


def _click_toggle(page, card):
    """Bấm vào track (điểm bấm thật của người dùng). Caller chờ trạng thái
    mới bằng expect-poll (``_expect_count`` / ``to_be_checked``), không sleep."""
    card.locator(".mantine-Switch-track").click()


def _expect_count(page, total, on):
    """Chờ (poll, không sleep cố định) tới khi dòng đếm đúng total/on."""
    from playwright.sync_api import expect

    expect(page.locator(".connect-count")).to_contain_text(f"{total} mục", timeout=10_000)
    expect(page.locator(".connect-count")).to_contain_text(f"{on} đang bật", timeout=10_000)


def _expect_no_errors(errors):
    assert not errors, "\n".join(errors)


# ---------------------------------------------------------- load + tab

def test_connect_page_loads_without_js_errors(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator("main")).to_contain_text("Connect", timeout=5_000)
            assert page.locator("main").inner_text(timeout=5_000).strip(), "/connect shows nothing"
            # 4 thẻ MCP đã render (React mount + inventory về, không kẹt tải).
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_tabs_show_counts_and_selected_pill(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            tabs = page.locator(".cn-tab")
            # H1 hiện ngay ở skeleton; tab chỉ render khi inventory về —
            # chờ 30s như các expect nội dung khác, mặc định 5s flake
            # dưới tải VM chung (fix-draft-language, cổng e2e liên quan).
            expect(tabs).to_have_count(3, timeout=30_000)
            # Số đếm trong vòng tròn (demo §6.1); tab Công cụ đếm 7 vì
            # catalogue BE luôn có github/ntfy/drive/docs + 3 seed (VIS D1).
            assert tabs.nth(0).inner_text().strip().endswith("4"), tabs.nth(0).inner_text()
            assert tabs.nth(1).inner_text().strip().endswith("4"), tabs.nth(1).inner_text()
            assert tabs.nth(2).inner_text().strip().endswith("7"), tabs.nth(2).inner_text()
            # Tab đang chọn là pill accent #6c6ce5 (Connect.css .cn-tab.on).
            selected = page.locator(".cn-tab.on")
            assert selected.inner_text().strip().startswith("MCP")
            assert selected.evaluate(
                "el => getComputedStyle(el).backgroundColor") == ON_TRACK
            _expect_count(page, 4, 2)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- thẻ MCP (demo §6)

def test_connect_mcp_cards_match_demo(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)

            fs = _card(page, "filesystem")
            expect(fs).to_contain_text("LOCAL")
            expect(fs).to_contain_text("npx -y @modelcontextprotocol/server-filesystem ~/repos")
            expect(fs).to_contain_text("12 tool")
            expect(fs).to_contain_text("v1.0")
            expect(fs).to_contain_text("Đã kết nối")
            expect(fs).to_contain_text("An toàn · quét 28/11/2026 · v1.0")
            expect(fs).to_contain_text("Quét lại")
            expect(fs).to_contain_text("Sửa")

            gh = _card(page, "github")
            expect(gh).to_contain_text("REMOTE")
            expect(gh).to_contain_text("https://api.githubcopilot.com/mcp/")
            expect(gh).to_contain_text("26 tool")
            expect(gh).to_contain_text("Đã kết nối")
            expect(gh).to_contain_text("An toàn · quét 28/11/2026 · v1.0")

            pg = _card(page, "postgres-shop")
            expect(pg).to_contain_text("LOCAL")
            expect(pg).to_contain_text("8 tool")
            expect(pg).to_contain_text("v0.6.2")
            # Hành vi thật (VIS D2): quét đạt nhưng chưa bật -> "Chờ duyệt",
            # không phải "Đã tắt" như demo tĩnh.
            expect(pg).to_contain_text("Chờ duyệt")
            expect(pg).to_contain_text("An toàn · quét 28/11/2026 · v0.6.2")

            fetch = _card(page, "fetch")
            expect(fetch).to_contain_text("REMOTE")
            expect(fetch).to_contain_text("3 tool")
            expect(fetch).to_contain_text("v0.3.0")
            expect(fetch).to_contain_text("Đã tắt")
            expect(fetch).to_contain_text("Cảnh báo · quét 28/11/2026 · v0.3.0")
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_toggle_track_colors(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            # Bật = #6c6ce5, tắt = #101016 (đo computed thật — lỗi VIS §2.1
            # từng làm toggle bật vẫn nền tối do selector dead).
            _expect_track_color(_card(page, "filesystem"), ON_TRACK)
            _expect_track_color(_card(page, "github"), ON_TRACK)
            _expect_track_color(_card(page, "postgres-shop"), OFF_TRACK)
            _expect_track_color(_card(page, "fetch"), OFF_TRACK)
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_toggle_off_then_on_updates_count_and_status(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            fs = _card(page, "filesystem")
            expect(_switch(fs)).to_be_checked()
            _click_toggle(page, fs)
            _expect_count(page, 4, 1)
            expect(_switch(_card(page, "filesystem"))).not_to_be_checked()
            # Tắt xong trạng thái là "Chờ duyệt" (quét đạt + chưa bật =
            # pending_approval), không phải "Đã tắt" — "Đã tắt" chỉ dành cho
            # mục quét fail (xem test_connect_mcp_cards_match_demo: fetch).
            expect(_card(page, "filesystem")).to_contain_text("Chờ duyệt")
            _expect_track_color(_card(page, "filesystem"), OFF_TRACK)
            # Bật lại: về đúng trạng thái ban đầu.
            _click_toggle(page, _card(page, "filesystem"))
            _expect_count(page, 4, 2)
            expect(_switch(_card(page, "filesystem"))).to_be_checked()
            expect(_card(page, "filesystem")).to_contain_text("Đã kết nối")
            _expect_track_color(_card(page, "filesystem"), ON_TRACK)
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_toggle_on_pending_approval_card(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            pg = _card(page, "postgres-shop")
            expect(_switch(pg)).not_to_be_checked()
            assert not _switch(pg).is_disabled(), "thẻ quét đạt phải bật được"
            _click_toggle(page, pg)
            _expect_count(page, 4, 3)
            expect(_switch(_card(page, "postgres-shop"))).to_be_checked()
            expect(_card(page, "postgres-shop")).to_contain_text("Đã kết nối")
            _expect_track_color(_card(page, "postgres-shop"), ON_TRACK)
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_scan_fail_card_switch_is_locked(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            fetch = _card(page, "fetch")
            # Quét fail -> cổng bật khóa (FE canEnable + BE enable 400).
            assert _switch(fetch).is_disabled(), "thẻ quét fail phải khóa switch"
            expect(fetch).to_contain_text(BLOCKED_SCAN_TEXT)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- tìm kiếm (demo §6.2)

def test_connect_search_filters_and_search_box_capped_at_460(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            search = page.get_by_placeholder("Tìm MCP…")
            # Ô tìm cap 460px (VIS §2.2: trước sửa chiếm 1052px). Class
            # .connect-search nằm trên WRAPPER div của Mantine TextInput
            # (không phải <input>), nên đo computed/bounding box ở wrapper.
            search_box = page.locator(".connect-toolbar .connect-search")
            assert search_box.evaluate("el => getComputedStyle(el).maxWidth") == "460px"
            box = search_box.bounding_box()
            assert box is not None and box["width"] <= 460, f"ô tìm rộng {box}"
            # Lọc đúng: chỉ github còn lại; số "đang bật" là toàn tab (2),
            # không phải trong số đã lọc (Connect.tsx: mcpOn không lọc).
            search.fill("git")
            expect(page.locator(".connect-card")).to_have_count(1, timeout=10_000)
            expect(_card(page, "github")).to_be_visible()
            _expect_count(page, 1, 2)
            search.fill("postgres")
            expect(page.locator(".connect-card")).to_have_count(1, timeout=10_000)
            expect(_card(page, "postgres-shop")).to_be_visible()
            _expect_count(page, 1, 2)
            search.fill("khong-co-muc-nay")
            expect(page.locator(".connect-card")).to_have_count(0, timeout=10_000)
            _expect_count(page, 0, 2)
            search.fill("")
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            _expect_count(page, 4, 2)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- pending_scan khóa switch

def test_connect_pending_scan_card_switch_is_locked(server_pending):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server_pending)
            expect(page.locator(".connect-card")).to_have_count(5, timeout=10_000)
            _expect_count(page, 5, 2)
            card = _card(page, "moi-chua-quet")
            expect(card).to_contain_text("Chờ quét")
            expect(card).to_contain_text("Chưa quét")
            assert _switch(card).is_disabled(), "mục chưa quét phải khóa switch"
            expect(card).to_contain_text(BLOCKED_SCAN_TEXT)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- tab Skill / Công cụ (demo §6.5)

def test_connect_skill_tab_lists_skills(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            page.locator(".cn-tab", has_text="Skill").click()
            expect(page.get_by_placeholder("Tìm Skill…")).to_be_visible(timeout=10_000)
            expect(page.get_by_role("button", name="Thêm skill")).to_be_visible()
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            _expect_count(page, 4, 3)
            expect(_card(page, "chat-loc-ngu-canh")).to_contain_text("skills/chat-loc-ngu-canh")
            expect(_card(page, "chat-loc-ngu-canh")).to_contain_text("Đang bật")
            expect(_card(page, "review-patch")).to_contain_text("Đang bật")
            # Skill quét đạt nhưng chưa bật -> "Chờ duyệt" (như MCP, VIS D2).
            expect(_card(page, "bao-cao-thu-ky")).to_contain_text("Chờ duyệt")
            _expect_track_color(_card(page, "chat-loc-ngu-canh"), ON_TRACK)
            _expect_track_color(_card(page, "bao-cao-thu-ky"), OFF_TRACK)
        finally:
            browser.close()
    _expect_no_errors(errors)


def test_connect_platform_tab_and_toggle(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            page.locator(".cn-tab", has_text="Công cụ").click()
            expect(page.get_by_placeholder("Tìm công cụ…")).to_be_visible(timeout=10_000)
            expect(page.get_by_role("button", name="Thêm công cụ")).to_be_visible()
            # 7 = 4 catalogue (github/ntfy/drive/docs) + 3 tự thêm (VIS D1).
            expect(page.locator(".connect-card")).to_have_count(7, timeout=10_000)
            _expect_count(page, 7, 3)
            expect(_card(page, "Temporal")).to_be_visible()
            expect(_card(page, "Docker sandbox")).to_be_visible()
            # Platform chưa từng kiểm tra -> "Chưa kiểm tra", không badge quét.
            expect(_card(page, "Docker sandbox")).to_contain_text("Chưa kiểm tra")
            # Platform bật/tắt không qua cổng quét (BE test :717): tắt rồi bật lại.
            docker = _card(page, "Docker sandbox")
            expect(_switch(docker)).to_be_checked()
            _click_toggle(page, docker)
            _expect_count(page, 7, 2)
            expect(_switch(_card(page, "Docker sandbox"))).not_to_be_checked()
            _click_toggle(page, _card(page, "Docker sandbox"))
            _expect_count(page, 7, 3)
            expect(_switch(_card(page, "Docker sandbox"))).to_be_checked()
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- modal "Thêm MCP"

def test_connect_add_mcp_modal_opens_and_closes(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect(page, server)
            page.get_by_role("button", name="Thêm MCP").click()
            modal = page.get_by_role("dialog")
            # Tiêu đề thật là "Thêm MCP ngoài" (i18n, VIS D6) — không phải
            # "Thêm MCP" như demo tĩnh.
            expect(modal).to_contain_text("Thêm MCP ngoài", timeout=10_000)
            expect(modal).to_contain_text(
                "MCP mới được thêm ở trạng thái tắt và được quét bảo mật ngay khi thêm.")
            # Hai ô bắt buộc render nhãn kèm dấu * ("Tên *") nên bắt bằng
            # placeholder thay vì get_by_label exact.
            expect(page.get_by_placeholder("vd: mcp-filesystem")).to_be_visible()
            expect(page.get_by_placeholder("vd: python /opt/mcp/server.py")).to_be_visible()
            expect(page.get_by_label("Phiên bản")).to_be_visible()
            expect(page.get_by_label("Số tool cung cấp")).to_have_value("Chưa thử kết nối")
            expect(page.get_by_role("button", name="Local", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Remote", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="Thêm và quét")).to_be_visible()
            page.get_by_role("button", name="Thôi").click()
            expect(modal).to_have_count(0, timeout=10_000)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- mobile 390px (demo §11)

def test_connect_mobile_390_stacks_without_horizontal_overflow(server):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors, width=390, height=844)
        try:
            _open_connect(page, server)
            expect(page.locator(".connect-card")).to_have_count(4, timeout=10_000)
            # Không tràn ngang.
            overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert overflow <= 1, f"tràn ngang {overflow}px ở 390px"
            # Xếp chồng 1 cột: 2 thẻ đầu cùng x, thẻ rộng gần full viewport.
            boxes = [page.locator(".connect-card").nth(i).bounding_box() for i in range(2)]
            assert boxes[0] is not None and boxes[1] is not None
            assert abs(boxes[0]["x"] - boxes[1]["x"]) <= 2, f"không xếp 1 cột: {boxes}"
            assert boxes[0]["width"] > 300, f"thẻ hẹp bất thường: {boxes[0]}"
            # Ô tìm full-width ở mobile (media query <=640px: max-width none).
            # Đo ở wrapper .connect-search như test desktop (class nằm ở đó).
            search_box = page.locator(".connect-toolbar .connect-search")
            assert search_box.evaluate("el => getComputedStyle(el).maxWidth") == "none"
            assert search_box.bounding_box()["width"] > 300
            # Toggle vẫn thấy + đúng màu ở mobile (ảnh VIS mobile-connect-mcp).
            _expect_track_color(_card(page, "filesystem"), ON_TRACK)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- F2 trọn luồng (lane c2-e2e)
#
# Trình duyệt thật + BE thật (uvicorn scratch, dist đã build, đồng hồ
# thật: đăng nhập han + fixture test_web.py, chờ đầu cửa sổ TOTP 30s
# rồi mint 1 lần, gõ 80ms/ký tự, submit 1 lần). Chỉ mock ở seam ngoài
# VM không có, ghi rõ tại fixture ``server_f2``:
# - ``engine.run_mcpiranha`` (VM thiếu binary mcpiranha): giả sạch,
#   ghi lại thư mục được quét;
# - ``engine._http_get_json`` / ``_http_post_json`` / ``_http_get_bytes``
#   (registry npm/PyPI + OSV + tải gói): metadata giả ghim version,
#   publish 2026-01-01 (ngoài quarantine 7 ngày), hash khớp bytes giả;
# - ``engine.list_tools_in_container`` (Docker): trả ``tools: []``,
#   ghi lại lệnh quét; có cổng chặn (Event) để test đổi kind chứng
#   minh "quét lại đạt mới bật được" không đua với lần quét tự động.
# Tools/list của MCP local là thật: script MCP stdio tối thiểu trong
# thư mục nguồn tạm trả initialize + ``tools: []``.

F2_FS_PKG = "@modelcontextprotocol/server-filesystem"
F2_FS_VERSION = "2.4.0"
F2_FETCH_PKG = "mcp-server-fetch"
F2_FETCH_VERSION = "2025.4.7"
F2_PUBLISHED = "2026-01-01T00:00:00.000Z"
F2_NPM_BYTES = b"kite-c2-e2e fake npm tarball bytes"
F2_PYPI_BYTES = b"kite-c2-e2e fake pypi wheel bytes"
F2_LONG_TOKEN = "aGVsbG9Xb3JsZEhlbGxvV29ybGRIZWxsb1dvcmxkSGVsbG9Xb3JsZEhlbGxv" * 2

F2_SERVER_PY = '''import json
import sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    if msg.get("method") == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"), "result": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "serverInfo": {"name": "f2-e2e", "version": "1.0"}}}), flush=True)
    elif msg.get("method") == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": msg.get("id"),
                          "result": {"tools": []}}), flush=True)
'''


def _f2_registry_get(url):
    """Registry giả cho ``engine._http_get_json``: packument npm / JSON
    PyPI ghim đúng version các test F2 dùng, không dep nào (cây dep
    chỉ có gói gốc), integrity khớp bytes giả ở ``_f2_get_bytes``."""
    import urllib.parse

    if "registry.npmjs.org" in url:
        name = urllib.parse.unquote(url.split("registry.npmjs.org/", 1)[1])
        base = name.rsplit("/", 1)[-1]
        integrity = "sha512-" + base64.b64encode(
            hashlib.sha512(F2_NPM_BYTES).digest()).decode()
        versions = {
            version: {
                "dist": {
                    "tarball": f"https://registry.npmjs.org/{name}/-/{base}-{version}.tgz",
                    "integrity": integrity,
                },
                "dependencies": {},
            }
            for version in (F2_FS_VERSION, "1.0.0")
        }
        return {"versions": versions,
                "time": {version: F2_PUBLISHED for version in versions}}
    if "pypi.org" in url:
        return {
            "urls": [{
                "packagetype": "bdist_wheel",
                "url": ("https://files.pythonhosted.org/packages/f2/"
                        f"mcp_server_fetch-{F2_FETCH_VERSION}-py3-none-any.whl"),
                "digests": {"sha256": hashlib.sha256(F2_PYPI_BYTES).hexdigest()},
                "upload_time_iso_8601": F2_PUBLISHED,
            }],
            "info": {"requires_dist": []},
            "releases": {F2_FETCH_VERSION: [{}]},
        }
    raise engine.ConnectError(f"registry giả F2 không biết URL: {url}")


def _f2_registry():
    """Seed F2: mục npx cũ (source, quét fail source-missing) cho ca
    đổi kind, và mục có báo cáo fail nhiều phát hiện dài cho bảng quét
    mobile. Thư mục nguồn thật được fixture ghi vào config của mục
    mobile qua ``path`` (chuỗi thay sau khi biết tmp_path)."""
    return {
        "mcp": [
            {
                "id": engine.new_tool_id(), "kind": "source", "name": "npx-cu",
                "enabled": False,
                "config": {"command": ["npx", "-y", f"{F2_FS_PKG}@{F2_FS_VERSION}", "/tmp"]},
                "lock": None,
                "last_scan": _scan("fail", "1.0", [
                    {"rule": "source-missing", "severity": "high",
                     "message": "MCP local không khai path mã nguồn — không quét được"}]),
                "tools": [],
            },
            {
                "id": engine.new_tool_id(), "kind": "source", "name": "mau-bang-quet",
                "enabled": False,
                "config": {"command": ["python3", "server.py"], "path": "__F2_SRC__"},
                "lock": None,
                "last_scan": _scan("fail", "1.0", [
                    {"rule": "source-missing", "severity": "high",
                     "message": ("Không tìm thấy mã nguồn của MCP server tại đường dẫn đã "
                                 "khai: thư mục trống hoặc không chứa file khởi động nào, "
                                 "nên scanner không đọc được mã để kiểm tra. Hãy khai đúng "
                                 "thư mục mã nguồn mà lệnh chạy trỏ tới rồi quét lại.")},
                    {"rule": "tool-poisoning", "severity": "critical",
                     "message": f"Mô tả tool chứa chuỗi nghi ngờ chèn lệnh: {F2_LONG_TOKEN} — "
                                "đoạn mã hóa dài không có khoảng trắng này phải xuống dòng "
                                "được thay vì tràn khỏi ô."},
                    {"rule": "osv-vulnerable-dependency", "severity": "medium",
                     "message": ("Gói phụ thuộc có lỗ hổng đã biết, chi tiết tại "
                                 "https://osv.dev/vulnerability/GHSA-xxxx-yyyy-zzzz-1234-5678"
                                 "-90ab-cdef-1234567890abcdef?ecosystem=npm&package=%40model"
                                 "contextprotocol%2Fserver-filesystem&version=1.2.3")},
                ]),
                "tools": ["read_file"],
            },
        ],
        "skills": [],
        "platforms": [],
    }


@pytest.fixture
def server_f2(tmp_path, monkeypatch):
    """Server F2: đồng hồ thật + mock ở seam scanner/registry/container
    (xem khối chú thích đầu mục F2). Trả thêm thư mục nguồn thật,
    symlink -> /etc, nhật ký mcpiranha/container và cổng chặn quét."""
    src = tmp_path / "f2-src"
    src.mkdir()
    (src / "server.py").write_text(F2_SERVER_PY, encoding="utf-8")
    link_etc = tmp_path / "link-etc"
    link_etc.symlink_to("/etc")

    piranha_seen: list[str] = []
    container_calls: list[dict] = []
    container_gate = threading.Event()
    container_gate.set()  # mặc định mở; test đổi kind đóng rồi mở lại

    def fake_piranha(path, *, runner=None, timeout=180):
        piranha_seen.append(str(path))
        return [], engine.MCPIRANHA_VERSION

    def fake_container(settings, *, pkg_dir, pkg_filename, ecosystem,
                       server_command, timeout=120, runner=None):
        container_calls.append({"ecosystem": ecosystem,
                                "server_command": list(server_command),
                                "pkg_filename": pkg_filename})
        # Cổng đóng = lần quét package đang chờ: test đổi kind dùng để
        # khẳng định trạng thái "đã đặt lại quét, chưa bật được" trước
        # khi cho quét xong. Chờ tối đa 30s để test hỏng không treo.
        container_gate.wait(timeout=30)
        return []

    monkeypatch.setattr(engine, "run_mcpiranha", fake_piranha)
    monkeypatch.setattr(engine, "_http_get_json", lambda url, *, timeout=30: _f2_registry_get(url))
    monkeypatch.setattr(engine, "_http_post_json",
                        lambda url, payload, *, timeout=30: {
                            "results": [{} for _ in payload.get("queries", [])]})
    monkeypatch.setattr(engine, "_http_get_bytes",
                        lambda url, *, timeout=60: (
                            F2_PYPI_BYTES if "pythonhosted" in url else F2_NPM_BYTES))
    monkeypatch.setattr(engine, "list_tools_in_container", fake_container)

    registry = _f2_registry()
    registry["mcp"][1]["config"]["path"] = str(src)
    started = _start_server(tmp_path, registry, real_clock=True)
    started.update({"src": src, "link_etc": link_etc,
                    "piranha_seen": piranha_seen,
                    "container_calls": container_calls,
                    "container_gate": container_gate})
    yield started
    container_gate.set()
    _stop_server(started)


def _login_f2(page, server):
    """Đăng nhập đúng kỷ luật TOTP thật: chờ đầu cửa sổ 30s, mint mã
    1 lần, gõ 80ms/ký tự, submit 1 lần (han + fixture test_web.py)."""
    from poc.kaggle_worker.web import security as sec
    from tests.poc.kaggle_worker.test_web import SECRET

    page.goto(server["url"] + "/", wait_until="domcontentloaded", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    while time.time() % 30 >= 3:
        page.wait_for_timeout(200)
    code = sec.totp_code(SECRET, int(time.time() // 30))
    page.keyboard.type(code, delay=80)
    with page.expect_response("**/api/auth/login", timeout=60_000) as resp_info:
        page.keyboard.press("Enter")
    assert resp_info.value.status == 200, f"login HTTP {resp_info.value.status}"


def _open_connect_f2(page, server):
    from playwright.sync_api import expect

    _login_f2(page, server)
    response = page.goto(server["url"] + "/connect", wait_until="domcontentloaded", timeout=60_000)
    assert response is not None and response.status == 200
    expect(page.get_by_role("heading", name="Connect")).to_be_visible(timeout=60_000)


def _f2_inventory_mcp(page, name):
    data = page.evaluate(
        """async () => {
          const r = await fetch('/api/connect/inventory', {credentials: 'same-origin'});
          return await r.json();
        }""")
    for item in data.get("mcp", []):
        if item.get("name") == name:
            return item
    return None


def _f2_poll_item(page, name, predicate, *, timeout=60.0):
    """Chờ (poll inventory, không sleep cố định) tới khi mục thỏa
    ``predicate``; trả mục cuối cùng thấy được."""
    deadline = time.monotonic() + timeout
    item = None
    while time.monotonic() < deadline:
        item = _f2_inventory_mcp(page, name)
        if item is not None and predicate(item):
            return item
        page.wait_for_timeout(300)
    raise AssertionError(f"mục {name} không đạt trạng thái chờ trong {timeout}s: {item}")


def _f2_rules(item):
    return [f.get("rule") for f in ((item or {}).get("last_scan") or {}).get("findings", [])]


def _f2_enable_attempt_status(page, item_id):
    """Thử Bật qua API thật trong phiên trình duyệt (CSRF lấy từ
    /api/auth/me như client thật): trả HTTP status."""
    return page.evaluate(
        """async (id) => {
          const me = await (await fetch('/api/auth/me', {credentials: 'same-origin'})).json();
          const r = await fetch(`/api/connect/mcp/${id}/enable`, {
            method: 'POST', credentials: 'same-origin',
            headers: {'X-CSRF-Token': me.csrf}});
          return r.status;
        }""", item_id)


def _f2_scan_modal(page, name):
    return page.locator(".mantine-Modal-content", has_text=f"Kiểm tra bảo mật: {name}")


def _f2_wait_scan_done(page, name):
    """Chờ hộp tiến độ quét xong (nút Đóng bật = BE đã trả báo cáo)."""
    from playwright.sync_api import expect

    modal = _f2_scan_modal(page, name)
    expect(modal).to_be_visible(timeout=30_000)
    expect(modal.get_by_role("button", name="Đóng")).to_be_enabled(timeout=120_000)
    return modal


def _f2_close_scan(page, name):
    from playwright.sync_api import expect

    modal = _f2_wait_scan_done(page, name)
    modal.get_by_role("button", name="Đóng").click()
    expect(page.locator(".mantine-Modal-content")).to_have_count(0, timeout=15_000)


def _f2_open_report_from_scan(page, name):
    from playwright.sync_api import expect

    modal = _f2_wait_scan_done(page, name)
    modal.get_by_role("button", name="Xem báo cáo").click()
    report = page.locator(".mantine-Modal-content", has_text=f"Xem báo cáo quét: {name}")
    expect(report).to_be_visible(timeout=15_000)
    return report


def _f2_open_add(page):
    from playwright.sync_api import expect

    page.get_by_role("button", name="Thêm MCP").first.click()
    modal = page.locator(".mantine-Modal-content")
    expect(modal.get_by_text("Thêm MCP ngoài")).to_be_visible(timeout=10_000)
    return modal


def _f2_submit_add(page, modal):
    """Bấm "Thêm và quét", chờ đúng response POST tạo MCP; trả response."""
    with page.expect_response(
            lambda r: r.url.endswith("/api/connect/mcp") and r.request.method == "POST",
            timeout=30_000) as resp_info:
        modal.get_by_role("button", name="Thêm và quét").click()
    return resp_info.value


# ---------------------------------------------------------- F2 (a)+(d): Local thiếu path -> khai path thật; /etc + symlink bị chặn

def test_f2_tabs_and_local_source_path_flow(server_f2):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    src = server_f2["src"]
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect_f2(page, server_f2)

            # 3 tab MCP/Skill/Công cụ chuyển được thật (hành vi test tĩnh khóa).
            tabs = page.get_by_role("tab")
            expect(tabs).to_have_count(3)
            expect(tabs.nth(0)).to_have_attribute("aria-selected", "true")
            tabs.nth(1).click()
            expect(tabs.nth(1)).to_have_attribute("aria-selected", "true")
            expect(page.get_by_placeholder("Tìm Skill…")).to_be_visible(timeout=10_000)
            tabs.nth(2).click()
            expect(page.get_by_placeholder("Tìm công cụ…")).to_be_visible(timeout=10_000)
            tabs.nth(0).click()
            expect(page.get_by_placeholder("Tìm MCP…")).to_be_visible(timeout=10_000)

            # (d) path /etc và symlink -> /etc: 400 hiện ngay trong form.
            modal = _f2_open_add(page)
            modal.get_by_label("Tên").fill("f2-local")
            modal.get_by_label("Lệnh chạy").fill(f"python3 {src}/server.py")
            modal.get_by_label("Đường dẫn mã nguồn").fill("/etc")
            assert _f2_submit_add(page, modal).status == 400
            expect(modal.get_by_text("thư mục hệ thống")).to_be_visible(timeout=10_000)
            expect(modal.get_by_text("Thêm MCP ngoài")).to_be_visible()
            assert _f2_inventory_mcp(page, "f2-local") is None

            modal.get_by_label("Đường dẫn mã nguồn").fill(str(server_f2["link_etc"]))
            assert _f2_submit_add(page, modal).status == 400
            expect(modal.get_by_text("thư mục hệ thống")).to_be_visible(timeout=10_000)
            assert _f2_inventory_mcp(page, "f2-local") is None

            # (a) thiếu path: thêm được, quét fail source-missing, không bật được.
            modal.get_by_label("Đường dẫn mã nguồn").fill("")
            assert _f2_submit_add(page, modal).status == 200
            report = _f2_open_report_from_scan(page, "f2-local")
            expect(report.locator(".cn-scan-table")).to_contain_text("source-missing")
            expect(report.locator(".cn-scan-table")).to_contain_text("high")
            report.get_by_role("button", name="Thôi").click()
            expect(page.locator(".mantine-Modal-content")).to_have_count(0, timeout=15_000)

            item = _f2_poll_item(page, "f2-local", lambda i: i.get("last_scan") is not None)
            assert _f2_rules(item) == ["source-missing"], _f2_rules(item)
            assert server_f2["piranha_seen"] == []  # không path thì mcpiranha không chạy
            card = _card(page, "f2-local")
            expect(_switch(card)).to_be_disabled()
            assert _f2_enable_attempt_status(page, item["id"]) == 400

            # (a) khai path thư mục thật ở form Sửa: PUT đặt lại quét, quét
            # chạy trên đúng path (mcpiranha giả ghi nhận), đạt thì bật được.
            card.get_by_role("button", name="Sửa").click()
            modal = page.locator(".mantine-Modal-content")
            expect(modal.get_by_text("Sửa MCP: f2-local")).to_be_visible(timeout=10_000)
            assert modal.get_by_label("Đường dẫn mã nguồn").input_value() == ""
            modal.get_by_label("Đường dẫn mã nguồn").fill(str(src))
            with page.expect_response(
                    lambda r: "/api/connect/mcp/" in r.url and r.request.method == "PUT",
                    timeout=30_000) as resp_info:
                modal.get_by_role("button", name="Lưu").click()
            assert resp_info.value.status == 200
            put_body = resp_info.value.json()
            assert put_body.get("last_scan") is None and put_body.get("enabled") is False
            assert put_body.get("path") == str(src)

            scan_modal = _f2_wait_scan_done(page, "f2-local")
            expect(scan_modal.get_by_text("An toàn — quét xong")).to_be_visible(timeout=10_000)
            scan_modal.get_by_role("button", name="Đóng").click()
            expect(page.locator(".mantine-Modal-content")).to_have_count(0, timeout=15_000)
            assert server_f2["piranha_seen"] == [str(src)]

            item = _f2_poll_item(page, "f2-local",
                                 lambda i: (i.get("last_scan") or {}).get("verdict") == "pass")
            assert _f2_rules(item) == []
            card = _card(page, "f2-local")
            expect(card.locator(".cn-scan-badge.pass")).to_be_visible(timeout=10_000)
            expect(_switch(card)).to_be_enabled()
            _click_toggle(page, card)
            item = _f2_poll_item(page, "f2-local", lambda i: i.get("enabled") is True)
            expect(_switch(_card(page, "f2-local"))).to_be_checked(timeout=10_000)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- F2 (b)+(e): npx -> gợi ý Package; Package PyPI ghim version

def test_f2_npx_suggestion_package_and_pypi_package(server_f2):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect_f2(page, server_f2)

            # (b) gõ lệnh npx ở Local -> gợi ý hiện, chưa bấm thì vẫn Local.
            modal = _f2_open_add(page)
            modal.get_by_label("Tên").fill("f2-npx-pkg")
            modal.get_by_label("Lệnh chạy").fill(f"npx -y {F2_FS_PKG}@{F2_FS_VERSION} /tmp")
            suggest = modal.get_by_role("button", name="Chuyển sang Package")
            expect(suggest).to_be_visible(timeout=10_000)
            expect(modal.get_by_label("Đường dẫn mã nguồn")).to_be_visible()
            assert modal.get_by_label("Package").count() == 0

            suggest.click()
            expect(modal.get_by_label("Package")).to_be_visible(timeout=10_000)
            assert modal.get_by_label("Package").input_value() == F2_FS_PKG
            assert modal.get_by_label("Version (ghim tuyệt đối)").input_value() == F2_FS_VERSION
            assert modal.get_by_label("Hệ sinh thái").input_value() == "npm"
            assert modal.get_by_label("Tham số").input_value() == "/tmp"

            response = _f2_submit_add(page, modal)
            assert response.status == 200
            config = (response.request.post_data_json or {}).get("config", {})
            assert config.get("ecosystem") == "npm" and config.get("package") == F2_FS_PKG
            assert config.get("server_command") == [
                "npx", "-y", f"{F2_FS_PKG}@{F2_FS_VERSION}", "/tmp"]

            _f2_close_scan(page, "f2-npx-pkg")
            item = _f2_poll_item(page, "f2-npx-pkg",
                                 lambda i: (i.get("last_scan") or {}).get("verdict") == "pass")
            assert "source-missing" not in _f2_rules(item) and _f2_rules(item) == []
            assert item.get("kind") == "package" and item.get("enabled") is False
            assert server_f2["container_calls"][-1] == {
                "ecosystem": "npm",
                "server_command": ["npx", "-y", f"{F2_FS_PKG}@{F2_FS_VERSION}", "/tmp"],
                "pkg_filename": "package.tgz"}
            _click_toggle(page, _card(page, "f2-npx-pkg"))
            _f2_poll_item(page, "f2-npx-pkg", lambda i: i.get("enabled") is True)

            # (e) Package PyPI ghim version: lưu + quét đạt + bật được.
            modal = _f2_open_add(page)
            modal.get_by_label("Tên").fill("f2-pypi-pkg")
            modal.locator(".cn-segmented button", has_text="Package").click()
            modal.get_by_label("Hệ sinh thái").click()
            page.get_by_role("option", name="PyPI").click()
            modal.get_by_label("Package").fill(F2_FETCH_PKG)
            modal.get_by_label("Version (ghim tuyệt đối)").fill(F2_FETCH_VERSION)
            modal.get_by_label("Tham số").fill("--ignore-robots-txt")
            response = _f2_submit_add(page, modal)
            assert response.status == 200
            config = (response.request.post_data_json or {}).get("config", {})
            assert config.get("ecosystem") == "pypi"
            assert config.get("server_command") == [
                "uvx", f"{F2_FETCH_PKG}=={F2_FETCH_VERSION}", "--ignore-robots-txt"]

            _f2_close_scan(page, "f2-pypi-pkg")
            item = _f2_poll_item(page, "f2-pypi-pkg",
                                 lambda i: (i.get("last_scan") or {}).get("verdict") == "pass")
            assert _f2_rules(item) == []
            stored = item.get("config") or {}
            assert stored.get("ecosystem") == "pypi"
            assert stored.get("registry") == "https://pypi.org"
            assert stored.get("version") == F2_FETCH_VERSION
            _click_toggle(page, _card(page, "f2-pypi-pkg"))
            _f2_poll_item(page, "f2-pypi-pkg", lambda i: i.get("enabled") is True)
        finally:
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- F2 (c): sửa mục npx cũ đổi kind Package qua PUT

def test_f2_edit_old_npx_to_package_resets_scan_then_enables(server_f2):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors)
        try:
            _open_connect_f2(page, server_f2)
            before = _f2_inventory_mcp(page, "npx-cu")
            assert before is not None and before.get("kind") == "source"
            assert _f2_rules(before) == ["source-missing"]

            # Đóng cổng container: lần quét lại sau PUT sẽ chờ, để khẳng
            # định trạng thái đặt lại quét mà không đua với quét tự động.
            server_f2["container_gate"].clear()
            _card(page, "npx-cu").get_by_role("button", name="Sửa").click()
            modal = page.locator(".mantine-Modal-content")
            expect(modal.get_by_text("Sửa MCP: npx-cu")).to_be_visible(timeout=10_000)
            assert modal.get_by_label("Lệnh chạy").input_value() == "npx"
            modal.locator(".cn-segmented button", has_text="Package").click()
            expect(modal.get_by_label("Package")).to_be_visible(timeout=10_000)
            assert modal.get_by_label("Package").input_value() == F2_FS_PKG
            assert modal.get_by_label("Version (ghim tuyệt đối)").input_value() == F2_FS_VERSION
            assert modal.get_by_label("Tham số").input_value() == "/tmp"
            expect(modal.get_by_text("Đổi loại: kết quả quét cũ bị đặt lại")).to_be_visible()

            with page.expect_response(
                    lambda r: "/api/connect/mcp/" in r.url and r.request.method == "PUT",
                    timeout=30_000) as resp_info:
                modal.get_by_role("button", name="Lưu").click()
            assert resp_info.value.status == 200
            put_body = resp_info.value.json()
            assert put_body.get("kind") == "package"
            assert put_body.get("last_scan") is None
            assert put_body.get("status") == "pending_scan"
            assert put_body.get("enabled") is False
            request_config = (resp_info.value.request.post_data_json or {}).get("config", {})
            assert (resp_info.value.request.post_data_json or {}).get("kind") == "package"
            assert request_config.get("package") == F2_FS_PKG

            # Quét lại đang chờ (cổng container đóng): chưa quét đạt thì
            # Bật bị từ chối 400 và inventory vẫn chưa có last_scan.
            scan_modal = _f2_scan_modal(page, "npx-cu")
            expect(scan_modal).to_be_visible(timeout=30_000)
            expect(scan_modal.get_by_role("button", name="Đóng")).to_be_disabled()
            item = _f2_poll_item(page, "npx-cu", lambda i: i.get("kind") == "package")
            assert item.get("last_scan") is None and item.get("enabled") is False
            assert _f2_enable_attempt_status(page, item["id"]) == 400

            # Cho quét xong: đạt mới bật được.
            server_f2["container_gate"].set()
            _f2_close_scan(page, "npx-cu")
            item = _f2_poll_item(page, "npx-cu",
                                 lambda i: (i.get("last_scan") or {}).get("verdict") == "pass")
            assert _f2_rules(item) == [] and item.get("enabled") is False
            card = _card(page, "npx-cu")
            expect(_switch(card)).to_be_enabled()
            _click_toggle(page, card)
            _f2_poll_item(page, "npx-cu", lambda i: i.get("enabled") is True)
        finally:
            server_f2["container_gate"].set()
            browser.close()
    _expect_no_errors(errors)


# ---------------------------------------------------------- F2 (f): bảng quét mobile 390px + điểm chính EN

def test_f2_mobile_scan_table_and_en_labels(server_f2):
    from playwright.sync_api import expect, sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser, page = _open_browser(playwright, errors, width=390, height=844)
        try:
            _open_connect_f2(page, server_f2)
            card = _card(page, "mau-bang-quet")
            card.locator(".cn-scan-badge.fail").click()
            report = page.locator(".mantine-Modal-content",
                                  has_text="Xem báo cáo quét: mau-bang-quet")
            expect(report).to_be_visible(timeout=15_000)
            expect(report.locator(".cn-scan-table")).to_be_visible(timeout=10_000)

            dims = page.evaluate(
                """() => {
                  const modal = document.querySelector('.mantine-Modal-content');
                  const cells = [...document.querySelectorAll(
                    '.cn-scan-table tbody td[data-label="Nội dung"]')];
                  return {
                    innerWidth: window.innerWidth,
                    docScrollWidth: document.documentElement.scrollWidth,
                    docClientWidth: document.documentElement.clientWidth,
                    modalScrollWidth: modal.scrollWidth,
                    modalClientWidth: modal.clientWidth,
                    widths: cells.map((c) => c.getBoundingClientRect().width),
                    cellOverflow: cells.map((c) => c.scrollWidth - c.clientWidth),
                  };
                }""")
            print(f"[c2-e2e] mobile 390 scan table dims: {dims}")
            assert dims["widths"], "không thấy ô Nội dung trong bảng quét"
            assert min(dims["widths"]) >= 250, f"cột Nội dung hẹp: {dims['widths']}"
            assert dims["docScrollWidth"] <= dims["docClientWidth"] + 1, dims
            assert dims["modalScrollWidth"] <= dims["modalClientWidth"] + 1, dims
            assert all(v <= 1 for v in dims["cellOverflow"]), dims
            expect(report).to_contain_text(F2_LONG_TOKEN)
            report.get_by_role("button", name="Thôi").click()
            expect(page.locator(".mantine-Modal-content")).to_have_count(0, timeout=15_000)

            # Điểm chính EN (desktop): nhãn form + gợi ý + tiêu đề bảng quét.
            # VI/EN chuyển vào Cài đặt > Giao diện (Điểm 4, 03/12/2026): sang
            # Cài đặt đổi EN rồi quay lại Connect.
            page.set_viewport_size({"width": 1280, "height": 900})
            page.locator('.kite-nav-item[href="/settings"]').click()
            page.locator(".settings-appearance").get_by_text("EN", exact=True).click()
            page.locator('.kite-nav-item[href="/connect"]').click()
            page.get_by_role("button", name="Add MCP").first.click()
            modal = page.locator(".mantine-Modal-content")
            expect(modal.get_by_label("Source code path")).to_be_visible(timeout=10_000)
            modal.get_by_label("Name").fill("en-pkg")
            modal.get_by_label("Run command").fill(f"uvx {F2_FETCH_PKG}")
            suggest = modal.get_by_role("button", name="Switch to Package")
            expect(suggest).to_be_visible(timeout=10_000)
            suggest.click()
            expect(modal.get_by_label("Ecosystem")).to_be_visible(timeout=10_000)
            assert modal.get_by_label("Ecosystem").input_value() == "PyPI"
            expect(modal.get_by_text("Pin one exact version")).to_be_visible()
            modal.get_by_role("button", name="Cancel").click()
            expect(page.locator(".mantine-Modal-content")).to_have_count(0, timeout=15_000)

            _card(page, "mau-bang-quet").locator(".cn-scan-badge.fail").click()
            report = page.locator(".mantine-Modal-content",
                                  has_text="View scan report: mau-bang-quet")
            expect(report).to_be_visible(timeout=15_000)
            for header in ("Rule", "Severity", "Message"):
                expect(report.get_by_role("columnheader", name=header)).to_be_visible()
            report.get_by_role("button", name="Cancel").click()
        finally:
            browser.close()
    _expect_no_errors(errors)
