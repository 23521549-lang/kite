"""Trang Giám sát: e2e Playwright trên Chrome thật, qua server fixture như
``test_web_pages.py`` (FakeOps + FakeGateway của ``test_web``, không Kite thật,
không gateway thật) — cùng setup lane giam-sat-vis (script ``giam-sat-shots.py``,
cổng 8811-8820; dist đã build sẵn, KHÔNG chạy vite dev: proxy của vite trỏ
cứng 127.0.0.1:8790 còn quy ước e2e của repo là dist + fixture uvicorn).

Phủ (chuẩn ``gap-table.md`` §9 + ``demo-catalog.md`` §9):
- load: GET /giam-sat HTTP 200, React mount (không kẹt "Đang tải…"), 0 lỗi
  console/pageerror.
- khối "Sức khỏe hệ thống": thẻ chi tiết node mặc định Gateway, grid 4 cột
  (PHẢN HỒI · THỜI GIAN CHẠY · CHI TIẾT · LỖI GẦN NHẤT), chú giải đúng 4 trạng
  thái demo, desktop dùng bản đồ 3D (canvas), không còn nút "Kiểm tra lại" /
  form "Thêm quy tắc" (9.5/9.6 đã gỡ).
- bảng chi phí: đủ hàng worker + Gateway + Toàn hệ thống, link "Cài đặt ›" đi
  đúng /settings, hàng kaggle-han hiện quota cửa sổ 7 ngày ("7 ngày qua",
  1,0/30 giờ — lượt chạy 9999 s ngoài cửa sổ 8 ngày trước KHÔNG được tính).
- API mà FE gọi: /api/monitor-page 11 dịch vụ + 18 cạnh, /api/monitor/services
  11 dịch vụ đã chuẩn hóa id (kaggle-browser), latency_ms chỉ có ở dịch vụ có
  đầu đo (gateway/web), uptime_ms chỉ có số thật ở Postgres khi kết nối được
  (pg_postmaster_start_time — trang hiện thời gian chạy thật; dịch vụ còn lại
  null, trang hiện "—", không bịa số).
- node Postgres (3g): Postgres của máy đang chạy thì bấm node Postgres (bản
  đồ 2D mobile) thấy badge "Khỏe" + Thời gian chạy thật (duration từ
  uptime_seconds, không phải "—"); máy không có Postgres thì khóa nhánh dự
  phòng trung thực (Chưa rõ/Lỗi + "—") — nhánh mock tất định khóa ở
  test_giam_sat.py.
- latency history: mỗi lần mở trang ghi một vòng probe vào monitor.sqlite3
  (health_checks có hàng gateway kèm latency_ms).
- mobile 390px: bản đồ 2D (18 đường nối, 11 node), bấm node Worker Kaggle rồi
  bấm lại Gateway đều đổi thẻ chi tiết, grid chi tiết 2 cột, không tràn ngang.
- fallback cạnh (9.7): chặn cả /api/monitor-page lẫn /api/monitor/services thì
  bản đồ vẫn vẽ đủ 18 cạnh (FALLBACK_EDGES — bản sao nguyên văn cạnh BE).

KHÔNG có trên trang này nên không test: chuyển tab / chọn mốc thời gian —
``Monitor.tsx`` không có Tabs hay ô chọn ngày nào (bảng chi phí cố định theo
tháng, kaggle cố định cửa sổ 7 ngày); mốc thời gian duy nhất được phủ là cửa
sổ 7 ngày của kaggle ở trên.

LƯU Ý FLAKE (đã đo, 30/11): click "Cài đặt ›" trên desktop từng timeout 30 s
mặc định ở 2/3 lượt chạy (run 1 + run 3 FAIL đúng chỗ này, run 2 PASS) trong
khi mọi assert nội dung đều qua và anchor đo thật là hit target tại tâm của
nó (``elementsFromPoint`` trả chính anchor; rect y=889 ổn định tuyệt đối qua
20 mẫu/40 s — không layout shift, không bị header fixed 52 px che).
Chẩn đoán: vòng render 3D (Three.js + OrbitControls tự xoay) trên SwiftShader
khi VM tải nặng chạy ~3,1 s/frame (đo thật: avg 3139 ms, max 6116 ms, 30 frame)
nên các bước kiểm actionability của Playwright — vốn poll theo rAF — không
kịp xong trong 30 s. Click vẫn thành công khi cho đủ thời gian (đo thật:
12,1 s với timeout 60 s). Vì vậy riêng click này dùng ``timeout=120_000``
(chờ đúng — trả ngay khi click xong, không phải sleep cố định); đây là giới
hạn của harness dưới tải, không phải lỗi UX (người dùng thật bấm được link).

Chạy: KITE_WEB_PAGES=1 KITE_PAGES_BROWSER=/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome pytest tests/poc/kaggle_worker/test_monitor_e2e.py -q
(cần web/dist đã build; login 1 lần / server fixture — mã TOTP fixture chống
dùng lại nên mỗi test dùng server + store riêng).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time

import pytest
pytest.importorskip("playwright")  # job tests của CI không cài playwright; job web-pages có
from playwright.sync_api import expect, sync_playwright

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")

ROOT = Path(__file__).resolve().parents[3]
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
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


def _pick_port(exclude: set[int] | None = None) -> int:
    """Cổng tự do trong 8811-8820 (brief lane e2e)."""
    for port in range(8811, 8821):
        if exclude and port in exclude:
            continue
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port in 8811-8820")


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.journal import Journal
    from poc.kaggle_worker.relay import SpendLedger
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm run build"
    # FakeOps của test_web (KHÔNG phải test_web_monitor.FakeOps): có doctor()
    # trả {"status": "ok"} — FakeOps kia thiếu doctor() nên /api/system/doctor
    # 500, trang kẹt ở Loading (xem test_giam_sat.py:165-168).
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    # Đồng hồ đông cứng ở NOW (2026-11-23): ledger tính "hôm nay/tháng này"
    # theo NOW, không theo ngày thật chạy test.
    ledger_factory = lambda: SpendLedger(Journal(tmp_path / "journal").read("spend"),
                                         clock=lambda: NOW)
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist, ledger_factory=ledger_factory)
    # Dữ liệu mẫu: chi kaggle-han $0,50 (hôm nay + tháng này) + 1 giờ GPU trong
    # cửa sổ 7 ngày + 9999 s ngoài cửa sổ (8 ngày trước — phải bị loại).
    ctx.journal().write("spend", {"worker": "kaggle-han", "usd": 0.5, "ts": NOW})
    ctx.journal().write("gateway", {"worker": "kaggle-han", "run_s": 3600.0, "ts": NOW})
    ctx.journal().write("gateway", {"worker": "kaggle-han", "run_s": 9999.0, "ts": NOW - 8 * 86400})
    tried: set[int] = set()
    port = _pick_port()
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not web.started:
        if not thread.is_alive():
            # Cổng bị lane khác giành giữa lúc probe và lúc bind (nhiều lane
            # chạy Playwright cùng lúc, cùng dải 8811-8820) — thử cổng khác.
            web.should_exit = True
            thread.join(10)
            tried.add(port)
            assert len(tried) < 10, "no port in 8811-8820 could start the server"
            port = _pick_port(exclude=tried)
            web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
            thread = threading.Thread(target=web.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            continue
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {"url": f"http://localhost:{port}", "port": port, "path": tmp_path,
           "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD}
    print(f"[monitor-e2e] fixture server was on 127.0.0.1:{port}")
    web.should_exit = True
    thread.join(10)


def _login(page, server):
    page.goto(server["url"] + "/")
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.wait_for_url(server["url"] + "/")
    # Đợi AppShell mount xong (nav hiện) rồi mới goto trang đích — goto ngay
    # sau khi URL đổi đua với mount ban đầu (3D Overview) và trang đích có thể
    # không bao giờ render <main> (xem giam-sat-shots.py: login_once).
    page.get_by_role("navigation").wait_for(timeout=60_000)


def _settle(page, timeout=60_000):
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=timeout)


def _open_monitor(page, server):
    page.goto(server["url"] + "/giam-sat")
    page.wait_for_url(server["url"] + "/giam-sat")
    # VM tải nặng + 3D SwiftShader chậm: timeout rộng thay vì 5 s mặc định.
    page.wait_for_selector("text=Sức khỏe hệ thống", timeout=90_000)
    _settle(page)


def _grid_columns(page):
    """Số cột của grid thẻ chi tiết node (desktop 4, mobile 2)."""
    return page.evaluate(
        "() => getComputedStyle(document.querySelector('.monitor-detail-grid'))"
        ".gridTemplateColumns.split(' ').length")


def _health_rows(path: Path):
    db = path / "monitor" / "monitor.sqlite3"
    assert db.is_file(), f"monitor store missing: {db}"
    with sqlite3.connect(db) as conn:
        return conn.execute(
            "SELECT service, latency_ms FROM health_checks WHERE service = 'gateway'"
        ).fetchall()


def test_monitor_page_e2e(server):
    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER", CHROME)
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            # Đếm request API khi đang ở trang Giám sát (V4-8b): trần chi
            # phí gộp trong payload monitor-page nên trang không được gọi
            # /api/settings/limits riêng nữa. Cờ tắt khi sang trang Cài đặt
            # (trang đó gọi limits là đúng) và bật lại khi quay về Giám sát.
            monitor_api_paths: list[str] = []
            on_monitor = {"value": False}

            def _track_request(request):
                if not on_monitor["value"]:
                    return
                path = request.url.split("?")[0]
                if "/api/" in path:
                    monitor_api_paths.append(path[path.index("/api/"):])

            page.on("request", _track_request)
            _login(page, server)

            # ---- desktop: load + khối sức khỏe + thẻ chi tiết node ----
            on_monitor["value"] = True
            resp = page.goto(server["url"] + "/giam-sat")
            assert resp is not None and resp.status == 200, resp
            page.wait_for_url(server["url"] + "/giam-sat")
            page.wait_for_selector("text=Sức khỏe hệ thống", timeout=90_000)
            _settle(page)
            main = page.locator("main")
            main_text = main.inner_text(timeout=30_000)
            assert "Giám sát" in main_text
            assert "Đang tải" not in main_text
            # Desktop dùng bản đồ 3D (canvas), không phải SVG 2D. Chunk 3D
            # nạp lazy ngoài window.fetch nên _settle (đếm fetch + skeleton)
            # có thể trả về trước khi canvas mount trên VM tải nặng — chờ
            # canvas xuất hiện thay vì đếm ngay (đua thời gian, đo thật:
            # canvas về sau vài giây, không phải mất bản đồ 3D).
            page.wait_for_selector("canvas", timeout=90_000)
            assert page.locator("canvas").count() >= 1
            assert page.locator("svg.monitor-map-2d").count() == 0
            # Thẻ chi tiết mặc định Gateway, đủ 4 cột demo (9.3).
            for label in ("PHẢN HỒI", "THỜI GIAN CHẠY", "CHI TIẾT", "LỖI GẦN NHẤT"):
                assert label in main_text, label
            assert _grid_columns(page) == 4
            detail = main.locator(".monitor-detail-grid").inner_text()
            assert re.search(r"\d+(\.\d+)?\s*ms", detail), detail  # gateway: probe trả ms
            assert "—" in detail  # THỜI GIAN CHẠY: BE chưa có dữ liệu uptime thật
            expect(main.get_by_text("Gateway", exact=True).first).to_be_visible(timeout=30_000)
            expect(main.get_by_text("Khỏe", exact=True).first).to_be_visible(timeout=30_000)
            # Chú giải đúng 4 trạng thái demo (9.2); không còn "Chưa rõ".
            for label in ("Khỏe", "Chậm / cảnh báo", "Lỗi / dừng", "Tắt"):
                assert label in main_text, label
            assert "Chưa rõ" not in main_text
            # Đã gỡ theo 9.5/9.6: không nút "Kiểm tra lại", không form thêm rule.
            assert "Kiểm tra lại" not in main_text
            assert "Thêm quy tắc" not in main_text

            # ---- desktop: bảng chi phí + link Cài đặt ----
            assert "Chi phí, ngưỡng & cảnh báo" in main_text
            for row in ("kaggle-han", "Gateway", "Toàn hệ thống"):
                assert row in main_text, row
            # Kaggle: cửa sổ 7 ngày — 3600 s trong cửa sổ = 1,0/30 giờ; 9999 s
            # ngoài cửa sổ không được tính (không thành 3,8 giờ).
            assert "7 ngày qua" in main_text
            assert "1.0/30" in main_text
            assert "3.8/30" not in main_text
            assert "$0.50/tháng (hôm nay $0.50)" in main_text
            # Anchor "Cài đặt ›" của Mantine không có href nên không mang role
            # link — bấm theo text (lỗi locator của test, không phải của app).
            # timeout 120 s: vòng render 3D trên SwiftShader khi VM tải nặng
            # chạy ~3,1 s/frame (đo thật, xem docstring đầu file) nên các bước
            # kiểm actionability của Playwright (poll theo rAF) không kịp xong
            # trong 30 s mặc định — click vẫn thành công khi cho đủ thời gian
            # (đo thật 12,1 s); đây là chờ đúng, trả ngay khi click xong.
            on_monitor["value"] = False
            main.get_by_text("Cài đặt ›", exact=True).click(timeout=120_000)
            page.wait_for_url(server["url"] + "/settings", timeout=60_000)
            expect(page.locator("main").get_by_role("heading", name="Cài đặt")).to_be_visible()
            on_monitor["value"] = True
            _open_monitor(page, server)

            # ---- API mà FE gọi (cùng session đã đăng nhập) ----
            api = page.context.request
            page_payload = api.get(server["url"] + "/api/monitor-page")
            assert page_payload.status == 200, page_payload.text()
            payload = page_payload.json()
            assert len(payload["services"]) == 11, payload
            # /api/monitor-page trả id THÔ (kaggle_browser) — FE chuẩn hóa ở
            # client (normalizeMonitorPage); chỉ /api/monitor/services mới trả
            # id đã chuẩn hóa (kaggle-browser). Đây là contract đã ghi trong
            # Monitor.api.ts + báo cáo lane BE, không phải lỗi.
            assert [s["id"] for s in payload["services"]] == [
                "gateway", "web", "temporal", "postgres", "relay", "runpod", "kaggle",
                "sandbox", "kaggle_browser", "knowledge", "ntfy"]
            assert len(payload["edges"]) == 18
            by_id = {s["id"]: s for s in payload["services"]}
            assert isinstance(by_id["gateway"]["latency_ms"], (int, float))
            assert isinstance(by_id["web"]["latency_ms"], (int, float))
            # Nhóm không có đầu đo ms thì latency null — bất biến theo
            # test_monitor_page_latency_ms_only_where_a_probe_answers.
            for service_id in ("relay", "runpod", "kaggle", "sandbox", "kaggle_browser",
                               "knowledge", "ntfy"):
                assert by_id[service_id]["latency_ms"] is None, service_id
            # Temporal phụ thuộc máy chạy test: server Temporal dùng chung của
            # lane khác có thể đang nghe ở 7233 (khi đó latency là số, status
            # ok) hoặc không (latency null, status down) — chỉ khẳng định hai
            # trường nhất quán nhau, không ghim một trạng thái.
            temporal = by_id["temporal"]
            assert (temporal["status"] == "down") == (temporal["latency_ms"] is None), temporal
            # uptime_ms chỉ có số thật ở Postgres (pg_postmaster_start_time qua
            # kết nối thật — máy chạy e2e có Postgres thì > 0 và status ok,
            # không có thì null); mọi dịch vụ còn lại vẫn null trung thực.
            for s in payload["services"]:
                if s["id"] == "postgres":
                    assert s["uptime_ms"] is None or s["uptime_ms"] > 0, s
                    assert s["uptime_ms"] is None or s["status"] == "ok", s
                else:
                    assert s["uptime_ms"] is None, s
            services_resp = api.get(server["url"] + "/api/monitor/services")
            assert services_resp.status == 200, services_resp.text()
            services = services_resp.json()["services"]
            assert len(services) == 11
            assert "kaggle-browser" in [s["id"] for s in services]  # id đã chuẩn hóa FE
            # Từ vựng FE đầy đủ gồm "off" (not_configured → Tắt, V6-7 — khớp
            # NORMALIZED_STATUSES của BE; tuple cũ thiếu "off" nên đỏ oan
            # khi có dịch vụ chưa cấu hình như ntfy).
            assert all(s["status"] in ("healthy", "error", "off", "unknown") for s in services)
            assert len(services_resp.json()["edges"]) == 18

            # ---- trần chi phí gộp (V4-8b): payload mang limits, trang
            # không gọi endpoint limits riêng ----
            assert set(payload["limits"]) == {"system", "progress"}, payload["limits"]
            assert payload["limits"]["system"] == {"daily_usd": None, "monthly_usd": None,
                                                   "kaggle_quota_hours": None, "warn_pct": 80.0,
                                                   "corrupt": False}
            assert payload["limits"]["progress"]["spend_month_pct"] is None
            assert "/api/settings/limits" not in monitor_api_paths, monitor_api_paths
            assert "/api/monitor-page" in monitor_api_paths, monitor_api_paths
            monitor_owned = {p for p in monitor_api_paths if p in (
                "/api/monitor", "/api/system/doctor", "/api/monitor/alerts",
                "/api/monitor-page", "/api/monitor/services", "/api/settings/limits")}
            assert monitor_owned == {"/api/monitor", "/api/system/doctor",
                                     "/api/monitor/alerts", "/api/monitor-page"}, monitor_api_paths
            # Đặt trần toàn hệ qua endpoint Cài đặt (route giữ nguyên) rồi
            # tải lại Giám sát: hàng Toàn hệ thống phải hiện ngưỡng từ bản
            # gộp trong payload — chi relay tháng này 0 (fixture chỉ chi
            # kaggle-han) nên 0% < warn 50% → "Chưa chạm".
            csrf = api.get(server["url"] + "/api/auth/me").json()["csrf"]
            saved = api.put(server["url"] + "/api/settings/limits",
                            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
                            data=json.dumps({"system": {"monthly_usd": 1, "warn_pct": 50}}))
            assert saved.status == 200, saved.text()
            _open_monitor(page, server)
            main_text = page.locator("main").inner_text(timeout=30_000)
            assert "Chi tháng đạt 50% trần $1" in main_text, main_text
            assert "Chưa chạm" in main_text, main_text
            assert "/api/settings/limits" not in monitor_api_paths, monitor_api_paths

            # ---- mobile 390px: bản đồ 2D + bấm node + không tràn ngang ----
            page.set_viewport_size({"width": 390, "height": 844})
            _open_monitor(page, server)
            assert page.locator("canvas").count() == 0  # mobile dùng 2D
            assert page.locator("svg.monitor-map-2d line").count() == 18
            assert page.locator("svg.monitor-map-2d g[role='button']").count() == 11
            assert _grid_columns(page) == 2  # mobile 2 cột x 2 hàng
            assert page.evaluate("document.documentElement.scrollWidth <= 390")
            kaggle = page.locator("svg.monitor-map-2d g[aria-label='Worker Kaggle']")
            kaggle.click()
            expect(main.get_by_text("Worker Kaggle", exact=True).first).to_be_visible(timeout=5_000)
            assert "Worker Kaggle" in main.inner_text(timeout=30_000)
            page.locator("svg.monitor-map-2d g[aria-label='Gateway']").click()
            expect(main.get_by_text("Gateway", exact=True).first).to_be_visible(timeout=5_000)

            # ---- fallback cạnh (9.7): chặn cả 2 endpoint đồ thị ----
            p2 = ctx.new_page()
            p2.add_init_script(SETTLE_SCRIPT)
            p2.on("pageerror", lambda error: errors.append(f"{p2.url}: {error}"))
            p2.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{p2.url}: console: {message.text}"))
            p2.route("**/api/monitor-page", lambda r: r.abort())
            p2.route("**/api/monitor/services", lambda r: r.abort())
            p2.set_viewport_size({"width": 390, "height": 844})
            _open_monitor(p2, server)  # đã đăng nhập nhờ cookie context
            assert p2.locator("svg.monitor-map-2d line").count() == 18
            assert "Chưa có dữ liệu cạnh" not in p2.locator("main").inner_text(timeout=30_000)
            p2.close()
            page.close()
            ctx.close()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
    # Latency history: mỗi lần mở trang ghi một vòng probe vào store (chỉ ghi
    # khi có người mở trang — không có job định kỳ). Đồng hồ fixture đông cứng
    # nên các vòng trùng (service, ts) dedup nhau: chỉ khẳng định >= 1 hàng
    # gateway kèm latency_ms, không khẳng định số vòng.
    rows = _health_rows(server["path"])
    assert rows, "no gateway probe recorded in monitor.sqlite3"
    assert all(lat is not None for _, lat in rows), rows


def test_monitor_postgres_node_healthy_with_real_uptime(server):
    """3g: node Postgres trên Giám sát — Postgres thật của máy đang chạy thì
    API trả ok + uptime_ms > 0 (pg_postmaster_start_time), endpoint FE trả
    healthy + uptime_seconds, và bấm node Postgres trên bản đồ 2D thấy badge
    "Khỏe" + Thời gian chạy thật. Máy chạy test không có Postgres thì khóa
    nhánh dự phòng (unknown/down + uptime null + UI "—") thay vì bịa số;
    nhánh tất định bằng probe mock khóa ở test_giam_sat.py
    (test_monitor_services_postgres_healthy_with_real_uptime)."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER", CHROME)
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_monitor(page, server)

            api = page.context.request
            payload = api.get(server["url"] + "/api/monitor-page").json()
            raw_pg = next(s for s in payload["services"] if s["id"] == "postgres")
            services = api.get(server["url"] + "/api/monitor/services").json()["services"]
            fe_pg = next(s for s in services if s["id"] == "postgres")
            live = isinstance(raw_pg["uptime_ms"], (int, float)) and raw_pg["uptime_ms"] > 0
            print(f"[3g-e2e] postgres live={live} status={raw_pg['status']} "
                  f"uptime_ms={raw_pg['uptime_ms']} fe_status={fe_pg['status']} "
                  f"uptime_seconds={fe_pg['uptime_seconds']}")
            if live:
                assert raw_pg["status"] == "ok", raw_pg
                # Luật UI 6: ghi chú chữ thường, không tên hàm SQL nội bộ.
                assert "thời gian chạy thật" in (raw_pg["uptime_note"] or ""), raw_pg
                assert "pg_postmaster_start_time()" not in (raw_pg["uptime_note"] or ""), raw_pg
                assert isinstance(raw_pg["latency_ms"], (int, float)), raw_pg
                assert fe_pg["status"] == "healthy", fe_pg
                assert fe_pg["uptime_seconds"] > 0, fe_pg
                # Hai lượt gọi probe riêng nên uptime lệch nhau vài giây là
                # thật; lệch lớn mới là hai nguồn số khác nhau.
                assert abs(fe_pg["uptime_seconds"] - raw_pg["uptime_ms"] / 1000) < 120, fe_pg
            else:
                assert raw_pg["status"] in ("unknown", "down"), raw_pg
                assert raw_pg["uptime_ms"] is None, raw_pg
                assert fe_pg["status"] in ("unknown", "error"), fe_pg
                assert fe_pg["uptime_seconds"] is None, fe_pg

            # UI: bản đồ 2D mobile bấm được node Postgres (desktop 3D không
            # bấm node ổn định dưới SwiftShader — cùng cách test chính bấm
            # Worker Kaggle/Gateway).
            page.set_viewport_size({"width": 390, "height": 844})
            _open_monitor(page, server)
            page.locator("svg.monitor-map-2d g[aria-label='Postgres']").click()
            main = page.locator("main")
            expect(main.get_by_text("Postgres", exact=True).first).to_be_visible(timeout=10_000)
            # .monitor-badge còn dùng ở bảng ngưỡng chi phí — thu hẹp vào thẻ
            # chi tiết node (thẻ chứa .monitor-detail-grid) mới duy nhất.
            detail_card = main.locator(".mantine-Card-root",
                                       has=page.locator(".monitor-detail-grid"))
            badge = detail_card.locator(".monitor-badge")
            expect(badge).to_be_visible(timeout=10_000)
            values = page.locator(".monitor-detail-grid .monitor-detail-value")
            latency_text = values.nth(0).inner_text().strip()
            uptime_text = values.nth(1).inner_text().strip()
            print(f"[3g-e2e] UI badge={badge.inner_text().strip()!r} "
                  f"latency={latency_text!r} uptime={uptime_text!r}")
            if live:
                assert badge.inner_text().strip() == "Khỏe"
                assert re.fullmatch(r"\d+(\.\d+)? ms", latency_text), latency_text
                assert re.fullmatch(r"\d+ giây|\d+ phút( \d+ giây)?|\d+ giờ \d+ phút",
                                     uptime_text), uptime_text
                detail_title = values.nth(2).get_attribute("title") or ""
                # Luật UI 6: detail chữ thường ("trả thời gian khởi
                # động"), không tên hàm SQL nội bộ.
                assert "thời gian khởi động" in detail_title, detail_title
                assert "pg_postmaster_start_time()" not in detail_title, detail_title
            else:
                assert badge.inner_text().strip() in ("Chưa rõ", "Lỗi / dừng")
                assert uptime_text == "—", uptime_text
            page.close()
            ctx.close()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_monitor_page_requires_login(server):
    """Chưa đăng nhập: /giam-sat hiện form đăng nhập, API đồ thị 401."""
    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER", CHROME)
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            resp = page.goto(server["url"] + "/giam-sat")
            assert resp is not None and resp.status == 200, resp
            expect(page.locator('input[autocomplete="username"]')).to_be_visible(timeout=30_000)
            api = page.context.request
            assert api.get(server["url"] + "/api/monitor-page").status == 401
            assert api.get(server["url"] + "/api/monitor/services").status == 401
            assert api.get(server["url"] + "/api/monitor").status == 401
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
