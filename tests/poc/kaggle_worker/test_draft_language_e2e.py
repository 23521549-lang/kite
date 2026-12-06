"""Bản nháp form sống qua đổi ngôn ngữ VI↔EN (fix-draft-language, Pha 3).

Lỗi gốc: nút đổi ngôn ngữ chỉ ở trang Cài đặt nên đổi VI↔EN buộc rời trang
form; form bị unmount và state cục bộ (useState) mất hết. Sửa: kho bản nháp
ngoài vòng đời component (web/src/formDraft.ts) — form seed từ nháp khi
mount, ghi nháp khi trường đổi, xóa nháp khi gửi thành công.

Mỗi test: nhập form → sang Cài đặt đổi ngôn ngữ → quay lại form → khẳng
định mọi trường còn nguyên; lặp chiều ngược EN→VI ở test worker chính.
Điều hướng trong test là điều hướng SPA thật (pushState + popstate như
nút Back, hoặc bấm Đóng rồi bấm nav) — không tải lại trang, đúng đường
người dùng đổi ngôn ngữ.

Hạ tầng dùng chung mẫu test_workers_e2e.py (back end giả của test_web.py +
uvicorn + Chromium Playwright). Chỉ chạy khi KITE_WEB_PAGES=1.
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

pytestmark = pytest.mark.skipif(
    os.environ.get("KITE_WEB_PAGES") != "1",
    reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)",
)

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


@pytest.fixture
def server(tmp_path):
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

    # KITE_DRAFT_DIST: trỏ tới bản sao dist đã đóng băng để lane khác build
    # đè web/dist giữa chừng không làm test đỏ oan (asset biến mất).
    dist = Path(os.environ.get("KITE_DRAFT_DIST", str(ROOT / "web" / "dist")))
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

    async def fake_quota():
        return {"kaggle-han": {"status": "ok", "detail": "còn 21.5h / 30h"}}

    class StatefulFakeGateway(FakeGateway):
        def __init__(self, config_path: Path):
            super().__init__()
            self.config_path = config_path
            self.switch_on: dict[str, bool] = {}
            self.auto: dict[str, bool] = {}
            self.restarts = 0
            self.loaded: set[str] = set()
            self._load_config()

        def _load_config(self) -> None:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            self.loaded = {p["id"] for p in raw["providers"] if p.get("enabled")}

        def reload(self) -> None:
            self._load_config()
            self.restarts += 1

        async def __call__(self, method, path, body):
            self.calls.append((method, path, body))
            if self.down:
                from poc.kaggle_worker.web.app import GatewayDown

                raise GatewayDown("ConnectionRefused")
            if path == "/status":
                workers = [
                    {
                        "worker_id": wid,
                        "alive": True,
                        "busy": True,
                        "running": 1,
                        "slots": 2,
                        "loaded_model": "qwen3.6",
                        "version": "abc",
                        "switch": {
                            "on": self.switch_on.get(wid, True),
                            "auto": self.auto.get(wid, True),
                        },
                        "launch": {"state": "alive"},
                    }
                    for wid in sorted(self.loaded)
                ]
                return {"workers": workers, "queued_jobs": 2, "running_jobs": 1}
            if path == "/kite/switch" and isinstance(body, dict):
                wid = body.get("worker") or "kaggle-han"
                if "on" in body:
                    self.switch_on[wid] = bool(body["on"])
                if "auto" in body:
                    self.auto[wid] = bool(body["auto"])
                return {
                    "worker": wid,
                    "on": self.switch_on.get(wid, True),
                    "auto": self.auto.get(wid, True),
                }
            browser = self.browser_call(path, body)
            if browser is not None:
                return browser
            return {"ok": True, "path": path, "body": body}

    class RestartAwareOps(FakeOps):
        def __init__(self):
            super().__init__()
            self.leased = False

        async def list_tasks(self, limit=10):
            return [{"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding",
                     "goal": "cũ", "created": "x"}]

    gateway = StatefulFakeGateway(config_path)
    ops = RestartAwareOps()

    async def restart_gateway(services):
        gateway.reload()
        return {"ok": True, "services": services}

    ctx = WebContext(
        config_path,
        store,
        sealer,
        ops_factory=lambda _config: ops,
        gateway=gateway,
        clock=lambda: NOW,
        events_every=0.05,
        secure_cookies=False,
        dist=dist,
        quota=fake_quota,
        restart=restart_gateway,
        http_factory=browser_http_factory(gateway),
    )
    pinned = int(os.environ.get("KITE_DRAFT_E2E_PORT", "0") or 0)
    if pinned:
        port = pinned
    else:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
    web = uvicorn.Server(
        uvicorn.Config(
            create_app(ctx), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), (
            "the web did not start"
        )
        time.sleep(0.05)
    yield {
        "url": f"http://localhost:{port}",
        "code": sec.totp_code(SECRET, int(NOW // 30)),
        "password": PASSWORD,
        "gateway": gateway,
        "ops": ops,
        "tmp_path": tmp_path,
    }
    web.should_exit = True
    thread.join(10)


@pytest.fixture
def draft_page(server):
    """Một trang /workers đã đăng nhập (desktop 1440×900) + danh sách lỗi JS."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
        # Máy dùng chung nhiều lane e2e song song: khởi động Chromium có
        # thể chậm hơn mặc định 180s — nới trần chờ, không đổi khẳng định.
        browser = playwright.chromium.launch(
            executable_path=own, args=["--no-sandbox"], timeout=300_000
        )
        try:
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.set_default_timeout(60_000)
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
            page.goto(
                server["url"] + "/", timeout=60_000, wait_until="domcontentloaded"
            )
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(
                server["password"]
            )
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for(timeout=120_000)
            page.goto(
                server["url"] + "/workers",
                timeout=60_000,
                wait_until="domcontentloaded",
            )
            page.wait_for_url(f"{server['url']}/workers")
            settle(page)
            yield {"page": page, "errors": errors, "url": server["url"],
                   "tmp_path": server["tmp_path"]}
        finally:
            browser.close()


def settle(page) -> None:
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function(
        "() => window.__kiteSettled()", polling="raf", timeout=60_000
    )


def assert_no_js_errors(errors: list[str]) -> None:
    assert not errors, "\n".join(errors)


def spa_go(page, url: str, path: str) -> None:
    """Điều hướng SPA không tải lại trang (như bấm Back / sửa URL rồi Enter
    trong cùng phiên): pushState + popstate để router của app tự chuyển."""
    page.evaluate(
        "(p) => { history.pushState(null, '', p); dispatchEvent(new PopStateEvent('popstate')) }",
        path,
    )
    page.wait_for_url(url + path, timeout=10_000)
    settle(page)


def switch_language(page, url: str, target: str) -> None:
    """Sang Cài đặt và đổi ngôn ngữ sang `target` ('en' hoặc 'vi')."""
    spa_go(page, url, "/settings")
    label = "EN" if target == "en" else "VI"
    heading = "Appearance" if target == "en" else "Giao diện"
    seg = page.locator(".settings-appearance").get_by_text(label, exact=True)
    seg.wait_for(timeout=60_000)
    # Máy quá tải có thể làm cú bấm đầu không ăn (trang bận): bấm lại một
    # lần nếu tiêu đề chưa đổi ngôn ngữ.
    for _ in range(2):
        seg.click(timeout=60_000)
        try:
            page.locator(".settings-appearance").get_by_text(heading, exact=True).wait_for(timeout=30_000)
            break
        except Exception:
            continue
    else:
        page.locator(".settings-appearance").get_by_text(heading, exact=True).wait_for(timeout=60_000)
    settle(page)


def assert_number(locator, expected: float) -> None:
    raw = locator.input_value().replace(",", ".").strip()
    assert raw, "ô số đang trống"
    assert float(raw) == pytest.approx(expected), f"số {raw!r} != {expected}"


def open_create_form(page, brand: str, lang: str = "vi"):
    create_btn = "Tạo worker" if lang == "vi" else "Create worker"
    page.get_by_role("button", name=create_btn, exact=True).click()
    choose = "Tạo worker — chọn hãng" if lang == "vi" else "Create worker — choose a provider"
    page.get_by_text(choose, exact=True).wait_for(timeout=10_000)
    page.get_by_role("button", name=brand, exact=True).click()
    title = f"Tạo worker — {brand}" if lang == "vi" else f"Create worker — {brand}"
    dialog = page.get_by_role("dialog", name=title)
    dialog.get_by_text(title, exact=True).wait_for(timeout=10_000)
    settle(page)
    return dialog


# ---------------------------------------------------------------- worker tạo


def test_worker_create_draft_survives_language_switch_both_ways(draft_page):
    """Form tạo OpenAI đang mở: rời trang đổi VI→EN (đường Back/pushState
    khi modal đang mở) rồi quay lại — tên/key/model/trần còn nguyên; sửa
    tiếp ở EN rồi đổi EN→VI — giá trị mới cũng còn nguyên."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    dialog = open_create_form(page, "OpenAI")
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Nháp OpenAI")
    dialog.get_by_role("textbox", name="API key", exact=True).fill("sk-draft-openai-123")
    dialog.get_by_label("Model", exact=False).fill("gpt-draft-x")
    dialog.get_by_label("Trần chi tiêu (USD)", exact=False).fill("42.5")

    # Modal đang mở mà rời trang (Back/sửa URL): form unmount tại đây.
    switch_language(page, url, "en")
    spa_go(page, url, "/workers/new/openai")
    dialog = page.get_by_role("dialog", name="Create worker — OpenAI")
    dialog.get_by_text("Create worker — OpenAI", exact=True).wait_for(timeout=10_000)
    settle(page)
    assert dialog.get_by_label("Display name", exact=False).input_value() == "Nháp OpenAI"
    assert dialog.get_by_role("textbox", name="API key", exact=True).input_value() == "sk-draft-openai-123"
    assert dialog.get_by_label("Model", exact=False).input_value() == "gpt-draft-x"
    assert_number(dialog.get_by_label("Spending cap (USD)", exact=False), 42.5)

    # Sửa tiếp ở EN rồi đổi ngược EN→VI.
    dialog.get_by_label("Display name", exact=False).fill("Draft OpenAI EN")
    dialog.get_by_label("Spending cap (USD)", exact=False).fill("7.25")
    switch_language(page, url, "vi")
    spa_go(page, url, "/workers/new/openai")
    dialog = page.get_by_role("dialog", name="Tạo worker — OpenAI")
    dialog.get_by_text("Tạo worker — OpenAI", exact=True).wait_for(timeout=10_000)
    settle(page)
    assert dialog.get_by_label("Tên hiển thị", exact=False).input_value() == "Draft OpenAI EN"
    assert dialog.get_by_role("textbox", name="API key", exact=True).input_value() == "sk-draft-openai-123"
    assert dialog.get_by_label("Model", exact=False).input_value() == "gpt-draft-x"
    assert_number(dialog.get_by_label("Trần chi tiêu (USD)", exact=False), 7.25)
    assert_no_js_errors(errors)


def test_worker_draft_isolated_per_brand_and_cleared_after_create(draft_page):
    """Nháp OpenAI không rò sang form Anthropic; tạo worker thành công thì
    nháp bị xóa — mở lại form là form trống."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    dialog = open_create_form(page, "OpenAI")
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Worker nháp tạo")
    dialog.get_by_role("textbox", name="API key", exact=True).fill("sk-draft-create-456")
    dialog.get_by_label("Model", exact=False).fill("gpt-5")
    dialog.get_by_label("Trần chi tiêu (USD)", exact=False).fill("15")
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    dialog = open_create_form(page, "Anthropic")
    assert dialog.get_by_label("Tên hiển thị", exact=False).input_value() == "", (
        "nháp OpenAI rò sang form Anthropic"
    )
    assert dialog.get_by_role("textbox", name="API key", exact=True).input_value() == ""
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    dialog = open_create_form(page, "OpenAI")
    assert dialog.get_by_label("Tên hiển thị", exact=False).input_value() == "Worker nháp tạo"
    dialog.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_role("button", name="Xong", exact=True).wait_for(timeout=15_000)
    page.get_by_role("button", name="Xong", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)
    settle(page)
    assert "Worker nháp tạo" in page.locator("main").inner_text(timeout=10_000)

    dialog = open_create_form(page, "OpenAI")
    assert dialog.get_by_label("Tên hiển thị", exact=False).input_value() == "", (
        "tạo thành công rồi mà nháp cũ vẫn còn"
    )
    assert dialog.get_by_role("textbox", name="API key", exact=True).input_value() == ""
    assert dialog.get_by_label("Model", exact=False).input_value() == ""
    assert dialog.get_by_label("Trần chi tiêu (USD)", exact=False).input_value() == ""
    assert_no_js_errors(errors)


def test_worker_edit_draft_survives_language_switch(draft_page):
    """Form cấu hình kaggle-han: sửa tên + trần quota, đóng, đổi VI→EN,
    mở lại — bản sửa dở còn nguyên (server chưa bị ghi)."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    page.get_by_role("button", name="Tùy chọn worker kaggle-han").click()
    page.get_by_role("menuitem", name="Cấu hình").click()
    page.wait_for_url(url + "/workers/kaggle-han", timeout=10_000)
    settle(page)
    dialog = page.get_by_role("dialog", name="Cấu hình — kaggle-han")
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Kaggle nháp sửa")
    dialog.get_by_label("Trần quota GPU (giờ / 7 ngày)", exact=False).fill("45")
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/workers/kaggle-han")
    dialog = page.get_by_role("dialog", name="Configure — kaggle-han")
    dialog.get_by_text("Configure — kaggle-han", exact=True).wait_for(timeout=10_000)
    settle(page)
    assert dialog.get_by_label("Display name", exact=False).input_value() == "Kaggle nháp sửa"
    assert_number(dialog.get_by_label("GPU quota cap", exact=False), 45)
    assert_no_js_errors(errors)


def test_kaggle_create_draft_keeps_step_values_and_token(draft_page):
    """Kaggle tạo mới: bước 2 nhập tên + trần quota, đổi ngôn ngữ, quay
    lại — vẫn ở bước 2 với giá trị đã nhập và token bước 1 không cấp lại."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/workers/new/kaggle")
    page.get_by_text("Tạo worker Kaggle — Cấu hình notebook", exact=True).wait_for(timeout=10_000)
    token_input = page.get_by_label("Token worker Kaggle")
    page.wait_for_function(
        "() => document.querySelector('input[aria-label=\"Token worker Kaggle\"]').value.length > 0",
        timeout=15_000,
    )
    token_before = token_input.input_value()
    assert token_before
    page.get_by_role("button", name="Tiếp tục", exact=True).click()
    page.get_by_text("Tạo worker — Kaggle", exact=True).wait_for(timeout=10_000)
    dialog = page.get_by_role("dialog", name="Tạo worker — Kaggle")
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Kaggle nháp tạo")
    dialog.get_by_label("Trần quota GPU (giờ / 7 ngày)", exact=False).fill("40")

    switch_language(page, url, "en")
    spa_go(page, url, "/workers/new/kaggle")
    page.get_by_text("Create worker — Kaggle", exact=True).wait_for(timeout=10_000)
    dialog = page.get_by_role("dialog", name="Create worker — Kaggle")
    settle(page)
    assert dialog.get_by_label("Display name", exact=False).input_value() == "Kaggle nháp tạo"
    assert_number(dialog.get_by_label("GPU quota cap", exact=False), 40)
    dialog.get_by_role("button", name="Back", exact=True).click()
    page.get_by_text("Create Kaggle worker — Configure notebook", exact=True).wait_for(timeout=10_000)
    assert page.get_by_label("Kaggle worker token").input_value() == token_before, (
        "token Kaggle bị cấp lại sau khi quay lại form (notebook đã dán token cũ sẽ lệch)"
    )
    assert_no_js_errors(errors)


def test_meta_and_runpod_create_drafts_survive(draft_page):
    """Meta (VI→EN) và RunPod (EN→VI): nháp tạo mới còn nguyên qua đổi
    ngôn ngữ, gồm giá trị điền sẵn của Meta (gateway/model)."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    dialog = open_create_form(page, "Meta")
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Meta nháp")
    dialog.get_by_label("Trần chi tiêu (USD)", exact=False).fill("25")
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/workers/new/meta")
    dialog = page.get_by_role("dialog", name="Create worker — Meta")
    dialog.get_by_text("Create worker — Meta", exact=True).wait_for(timeout=10_000)
    settle(page)
    assert dialog.get_by_label("Display name", exact=False).input_value() == "Meta nháp"
    assert_number(dialog.get_by_label("Spending cap (USD)", exact=False), 25)
    assert dialog.get_by_label("Model", exact=False).input_value() == "muse-spark-1.3"
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    dialog = open_create_form(page, "RunPod", lang="en")
    dialog.get_by_label("Display name", exact=False).fill("RunPod draft")
    dialog.get_by_role("textbox", name="RunPod API key", exact=True).fill("rp-draft-key-789")
    dialog.get_by_role("textbox", name="Model", exact=True).fill("qwen-draft")
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.wait_for_url(url + "/workers", timeout=10_000)

    switch_language(page, url, "vi")
    spa_go(page, url, "/workers/new/runpod")
    dialog = page.get_by_role("dialog", name="Tạo worker — RunPod")
    dialog.get_by_text("Tạo worker — RunPod", exact=True).wait_for(timeout=10_000)
    settle(page)
    assert dialog.get_by_label("Tên hiển thị", exact=False).input_value() == "RunPod draft"
    assert dialog.get_by_role("textbox", name="RunPod API key", exact=True).input_value() == "rp-draft-key-789"
    assert dialog.get_by_role("textbox", name="Model", exact=True).input_value() == "qwen-draft"
    assert_no_js_errors(errors)


# ---------------------------------------------------------------- form khác


def test_environment_create_draft_survives_and_clears_after_create(draft_page):
    """Môi trường: nhập form tạo (Local), Hủy, đổi VI→EN, mở lại — còn
    nguyên; tạo thành công thì mở lại là form trống."""
    from tests.poc.kaggle_worker.test_goi2_sessions import make_repo

    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    tmp_repo = draft_page["tmp_path"] / "draft-env-src"
    make_repo(tmp_repo)
    spa_go(page, url, "/environments")
    page.get_by_role("button", name="Tạo môi trường").first.click()
    modal = page.get_by_role("dialog", name="Tạo môi trường")
    modal.wait_for(timeout=10_000)
    modal.get_by_placeholder("vd: billing-api").fill("env-nhap")
    modal.get_by_role("combobox").first.click()
    page.get_by_role("option", name="Local").click()
    modal.get_by_placeholder("/home/ubuntu/sweetpaw").fill(str(tmp_repo))
    modal.get_by_placeholder("Mô tả ngắn cho môi trường này").fill("mô tả nháp env")
    modal.get_by_role("button", name="Hủy", exact=True).click()
    modal.wait_for(state="detached", timeout=5_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/environments")
    page.get_by_role("button", name="Tạo môi trường").first.click()
    modal = page.get_by_role("dialog", name="Tạo môi trường")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_placeholder("vd: billing-api").input_value() == "env-nhap"
    assert modal.get_by_placeholder("/home/ubuntu/sweetpaw").input_value() == str(tmp_repo)
    assert modal.get_by_placeholder("Mô tả ngắn cho môi trường này").input_value() == "mô tả nháp env"

    modal.get_by_role("button", name="Tạo môi trường", exact=True).click()
    page.wait_for_url(re.compile(r"/environments/\d+$"), timeout=15_000)
    spa_go(page, url, "/environments")
    page.get_by_role("button", name="Tạo môi trường").first.click()
    modal = page.get_by_role("dialog", name="Tạo môi trường")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_placeholder("vd: billing-api").input_value() == "", (
        "tạo môi trường thành công rồi mà nháp cũ vẫn còn"
    )
    assert_no_js_errors(errors)


def test_bench_add_draft_survives_language_switch(draft_page):
    """Bench thêm bộ: tên + cách dán link + URL, đóng modal, đổi VI→EN,
    mở lại — còn nguyên (đóng modal không reset nháp)."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/bench")
    page.get_by_role("button", name="+ Thêm bench mới", exact=True).click()
    modal = page.get_by_role("dialog", name="Thêm bench mới")
    modal.wait_for(timeout=10_000)
    modal.get_by_label("Tên bench", exact=False).fill("Bộ nháp bench")
    modal.get_by_text("Dán link bên ngoài", exact=True).click()
    modal.get_by_placeholder("https://github.com/… / https://huggingface.co/…").fill(
        "https://example.com/bo-nhap.zip"
    )
    page.keyboard.press("Escape")
    modal.wait_for(state="detached", timeout=5_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/bench")
    page.get_by_role("button", name="+ Add a new bench", exact=True).click()
    modal = page.get_by_role("dialog", name="Add a new bench")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_label("Bench name", exact=False).input_value() == "Bộ nháp bench"
    assert (
        modal.get_by_placeholder("https://github.com/… / https://huggingface.co/…").input_value()
        == "https://example.com/bo-nhap.zip"
    ), "cách thêm (link) + URL phải còn nguyên"
    assert_no_js_errors(errors)


def test_settings_forms_keep_values_when_switching_language(draft_page):
    """Cài đặt: đổi ngôn ngữ ngay trên trang không mất ô đã gõ (kể cả ô
    mật khẩu — không remount); rời trang rồi quay lại, nháp Thông báo còn
    nguyên, ô mật khẩu trống theo thiết kế (không lưu mật khẩu vào kho)."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/settings")
    page.get_by_label("Topic", exact=False).fill("kite-nhap-topic")
    page.get_by_label("Máy chủ ntfy", exact=False).fill("https://ntfy.sh")
    page.get_by_label("Mật khẩu hiện tại", exact=False).fill("mat-khau-nhap")

    page.locator(".settings-appearance").get_by_text("EN", exact=True).click()
    page.locator(".settings-appearance").get_by_text("Appearance", exact=True).wait_for(timeout=15_000)
    settle(page)
    assert page.get_by_label("Topic", exact=False).input_value() == "kite-nhap-topic"
    assert page.get_by_label("Máy chủ ntfy", exact=False).input_value() == "https://ntfy.sh"
    assert page.get_by_label("Current password", exact=False).input_value() == "mat-khau-nhap", (
        "đổi ngôn ngữ tại chỗ làm mất ô mật khẩu đã gõ"
    )

    spa_go(page, url, "/workers")
    spa_go(page, url, "/settings")
    settle(page)
    assert page.get_by_label("Topic", exact=False).input_value() == "kite-nhap-topic", (
        "nháp Thông báo mất khi rời trang Cài đặt rồi quay lại"
    )
    assert page.get_by_label("Current password", exact=False).input_value() == "", (
        "mật khẩu không được lưu vào kho nháp qua lần rời trang"
    )
    assert_no_js_errors(errors)


def test_connect_add_mcp_draft_survives_language_switch(draft_page):
    """Connect thêm MCP: tên + lệnh chạy, đóng, đổi VI→EN, mở lại — còn nguyên."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/connect")
    page.get_by_role("button", name="Thêm MCP", exact=True).click()
    modal = page.get_by_role("dialog", name="Thêm MCP ngoài")
    modal.wait_for(timeout=10_000)
    modal.get_by_label("Tên", exact=False).fill("mcp-nhap")
    modal.get_by_label("Lệnh chạy", exact=False).fill("npx -y server-nhap")
    modal.get_by_role("button", name="Thôi", exact=True).click()
    modal.wait_for(state="detached", timeout=5_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/connect")
    page.get_by_role("button", name="Add MCP", exact=True).click()
    modal = page.get_by_role("dialog", name="Add an external MCP")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_label("Name", exact=False).input_value() == "mcp-nhap"
    assert modal.get_by_label("Run command", exact=False).input_value() == "npx -y server-nhap"
    assert_no_js_errors(errors)


def test_new_task_draft_survives_language_switch(draft_page):
    """Giao task mới: nội dung việc, đóng, đổi VI→EN, mở lại — còn nguyên."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/tasks")
    page.get_by_role("button", name="Task mới", exact=True).click()
    modal = page.get_by_role("dialog", name="Giao task cho Kite")
    modal.wait_for(timeout=10_000)
    modal.get_by_label("Việc cần làm", exact=False).fill("Sửa lỗi giỏ hàng Safari — bản nháp")
    modal.get_by_role("button", name="Thôi", exact=True).click()
    modal.wait_for(state="detached", timeout=5_000)

    switch_language(page, url, "en")
    spa_go(page, url, "/tasks")
    page.get_by_role("button", name="New task", exact=True).click()
    modal = page.get_by_role("dialog", name="Assign a task to Kite")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_label("What to do", exact=False).input_value() == "Sửa lỗi giỏ hàng Safari — bản nháp"
    assert_no_js_errors(errors)


def test_connect_no_hooks_order_error_across_states(draft_page):
    """Bổ sung Pha 3 Việc 1-B: tải /connect qua các trạng thái (skeleton →
    dữ liệu, đổi tab MCP/Skill/Công cụ, mở form thêm từng loại, đổi ngôn
    ngữ giữa form MCP) — console không có React error #310 (thứ tự hook)
    và không có lỗi JS nào."""
    page, errors, url = draft_page["page"], draft_page["errors"], draft_page["url"]
    spa_go(page, url, "/connect")
    page.get_by_role("tab", name="MCP").wait_for(timeout=15_000)
    settle(page)
    # Đổi qua cả 3 tab (mỗi tab render panel + toolbar riêng).
    page.get_by_role("tab", name="Skill").click()
    settle(page)
    page.get_by_role("button", name="Thêm skill", exact=True).click()
    modal = page.get_by_role("dialog", name="Thêm skill")
    modal.wait_for(timeout=10_000)
    modal.get_by_role("button", name="Thôi", exact=True).click()
    modal.wait_for(state="detached", timeout=5_000)
    page.get_by_role("tab", name="Công cụ").click()
    settle(page)
    page.get_by_role("button", name="Thêm công cụ", exact=True).click()
    modal = page.get_by_role("dialog", name="Thêm nền tảng")
    modal.wait_for(timeout=10_000)
    modal.get_by_role("button", name="Thôi", exact=True).click()
    modal.wait_for(state="detached", timeout=5_000)
    page.get_by_role("tab", name="MCP").click()
    settle(page)
    # Form MCP: nhập dở, rời trang đổi ngôn ngữ, quay lại mở form.
    page.get_by_role("button", name="Thêm MCP", exact=True).click()
    modal = page.get_by_role("dialog", name="Thêm MCP ngoài")
    modal.wait_for(timeout=10_000)
    modal.get_by_label("Tên", exact=False).fill("mcp-310-check")
    switch_language(page, url, "en")
    spa_go(page, url, "/connect")
    page.get_by_role("tab", name="MCP").wait_for(timeout=15_000)
    settle(page)
    page.get_by_role("button", name="Add MCP", exact=True).click()
    modal = page.get_by_role("dialog", name="Add an external MCP")
    modal.wait_for(timeout=10_000)
    settle(page)
    assert modal.get_by_label("Name", exact=False).input_value() == "mcp-310-check"
    hooks_errors = [e for e in errors if "#310" in e or "hooks" in e.lower()]
    assert not hooks_errors, "React hooks-order error (#310):\n" + "\n".join(hooks_errors)
    assert_no_js_errors(errors)
