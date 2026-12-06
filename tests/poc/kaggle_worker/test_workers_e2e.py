"""Trang Worker end-to-end trong trình duyệt thật (lane worker-e2e, REDO-100):
mở /workers, thấy khung worker + quota Kaggle dạng demo, mở modal chọn hãng
3×4, sang form tạo theo hãng, menu ⋯ của khung, smoke mobile 390px.

Lane s3-test (Việc 3c) khóa thêm luồng công tắc cần restart gateway: gạt
"Bật / tắt" → khối "chưa áp dụng" + nút restart tại thẻ/banner → bấm restart
gateway nạp lại cấu hình thật (gateway giả có trạng thái đọc config lúc
restart, đúng ngữ nghĩa gateway thật) → restart thường bị 409 khi có task
LEASED (hiện id task, không restart thật) → nút ép "Vẫn khởi động lại" áp
dụng được → biên switch.on=false không đổi công tắc thẻ (enabled quyết
định) và không đòi restart.

Dùng chung hạ tầng với test_web_pages.py (back end giả của test_web.py +
uvicorn trên cổng local + Chromium của Playwright), cộng quota Kaggle giả
``còn 21.5h / 30h`` để ô "Quota GPU còn lại" hiện đúng dạng demo
(``21,5 giờ · 72%``) như lane worker-vis đã làm trong shots.py. Fixture chỉ
dùng secret giả (token/key giả trong tmp_path), không key thật.

Chỉ chạy khi KITE_WEB_PAGES=1 (job web-pages của CI build trang và cài
Chromium trước). KITE_PAGES_BROWSER=/path/to/chrome dùng Chrome thật thay
cho Chromium của Playwright; KITE_WORKERS_E2E_PORT=8811 ghim cổng server
(ví dụ chạy tay trong dải 8811-8820), mặc định cổng tự do.

LƯU Ý VỀ BASE: file này viết theo Workers.tsx sau lane worker-vis (modal
"Tạo worker — chọn hãng" + lưới 3×4 + menu ⋯ theo loại worker), không theo
bản gốc b488932 (nút "Tạo worker" sang thẳng /workers/new, không modal).
test_web_pages_worker.py vẫn giữ luồng cũ nên sẽ đỏ ở bước form — xem
lanes/worker-e2e.md, không sửa file đó ở lane này.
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
CHROME = "/home/hatch/.cache/puppeteer/chrome/linux-156.0.8078.47/chrome-linux64/chrome"
# 12 hãng theo đúng demo moi-truong-kite §4 (thứ tự trong modal theo preset
# BE nên chỉ so tập hợp, không so thứ tự).
BRANDS = (
    "OpenAI",
    "DeepSeek",
    "xAI",
    "Groq",
    "OpenRouter",
    "Together AI",
    "Mistral AI",
    "Google Gemini",
    "Anthropic",
    "Meta",
    "Kaggle",
    "RunPod",
)
KAGGLE_DATASETS = (
    "kite-llama-bin",
    "kite-gguf-gemma4-26b",
    "kite-gguf-qwen3-6",
    "kite-gguf-devstral",
    "kite-gguf-gemma4-12b",
    "kite-gguf-qwen3-coder-next",
    "kite-gguf-qwen3-coder-30b",
)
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

    async def fake_quota():
        # Quota Kaggle thật dạng "còn X / Y" để ô "Quota GPU còn lại" hiện
        # đúng dạng demo (21,5 giờ · 72% + thanh bar), thay vì "chưa đọc được".
        return {"kaggle-han": {"status": "ok", "detail": "còn 21.5h / 30h"}}

    class StatefulFakeGateway(FakeGateway):
        """Gateway giả có trạng thái trung thực (3c, theo probe s3c):
        ``loaded`` = worker ``enabled`` trong config tại thời điểm gateway
        khởi động; PATCH enabled đổi config nhưng gateway chưa thấy cho tới
        khi restart callable đọc lại config — đúng ngữ nghĩa gateway thật
        (config.py chỉ cho provider enabled; workers.py tính in_gateway từ
        /status). /kite/switch ghi lại cả ``on`` lẫn ``auto`` để công tắc
        vận hành trong form sửa kiểm được thật."""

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
            # Browser REST (status/open/token) answers the real gateway
            # contract through the base fake's shared browser state: the
            # Kaggle create modal's frame opens the browser on mount, and a
            # generic {"ok": ...} here would leave it believing the browser
            # never opened (V2-10).
            browser = self.browser_call(path, body)
            if browser is not None:
                return browser
            return {"ok": True, "path": path, "body": body}

    class RestartAwareOps(FakeOps):
        """FakeOps với task LEASED bật/tắt được: restart gateway bị 409 khi
        có task LEASED (app.py), nên luồng 3c cần kiểm soát được trạng thái
        này thay vì LEASED cố định của FakeOps gốc."""

        def __init__(self):
            super().__init__()
            self.leased = False

        async def list_tasks(self, limit=10):
            if self.leased:
                return [
                    {"task_id": "e2e-leased-1", "state": "LEASED", "task_type": "coding",
                     "goal": "việc e2e", "created": "x"},
                    {"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding",
                     "goal": "cũ", "created": "x"},
                ]
            return [{"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding",
                     "goal": "cũ", "created": "x"}]

    gateway = StatefulFakeGateway(config_path)
    ops = RestartAwareOps()

    async def restart_gateway(services):
        gateway.reload()
        return {"ok": True, "services": services}

    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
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
        # The browser screen socket reaches the fake gateway's upstream
        # (status frames from the same browser state), not a gateway that
        # is not running.
        http_factory=browser_http_factory(gateway),
    )
    pinned = int(os.environ.get("KITE_WORKERS_E2E_PORT", "0") or 0)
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
    }
    web.should_exit = True
    thread.join(10)


@pytest.fixture
def worker_page(server):
    """Một trang /workers đã đăng nhập (desktop 1440×900) + danh sách lỗi JS."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
        browser = playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])
        try:
            # Context tường minh để test mobile mở tab sau dùng chung session
            # (browser.new_page() tạo context có owner page, không new_page() thêm được).
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            # A status error of the fake back end (a route it does not fake) is the browser's console line
            # "Failed to load resource": not the page's fault. Any other console error is.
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
            page.get_by_role("navigation").wait_for(timeout=60_000)
            page.goto(
                server["url"] + "/workers",
                timeout=60_000,
                wait_until="domcontentloaded",
            )
            page.wait_for_url(f"{server['url']}/workers")
            settle(page)
            yield {"page": page, "errors": errors, "url": server["url"],
                   "gateway": server["gateway"], "ops": server["ops"]}
        finally:
            browser.close()


def settle(page) -> None:
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function(
        "() => window.__kiteSettled()", polling="raf", timeout=30_000
    )


def assert_no_js_errors(errors: list[str]) -> None:
    assert not errors, "\n".join(errors)


def test_workers_page_loads_with_200_and_no_javascript_errors(server, worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    # HTTP 200 + React mount: main có nội dung, không kẹt ở màn tải.
    response = page.goto(
        server["url"] + "/workers", timeout=60_000, wait_until="domcontentloaded"
    )
    assert response is not None and response.status == 200, (
        f"/workers trả {response.status if response else None}"
    )
    page.wait_for_url(f"{server['url']}/workers")
    settle(page)
    main = page.locator("main")
    text = main.inner_text(timeout=10_000)
    assert text.strip(), "/workers shows nothing"
    assert "kaggle-han" in text, "không thấy khung worker kaggle-han"
    page.get_by_role("heading", name="Worker").first.wait_for(timeout=10_000)
    assert page.get_by_role("button", name="Tạo worker", exact=True).is_visible()
    assert_no_js_errors(errors)


def test_worker_card_shows_kaggle_quota_demo_values(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    # Chờ thẻ worker tải xong rồi mới đọc (settle theo fetch-yên có thể về
    # trước khi danh sách render xong dưới tải máy cao).
    page.get_by_text("kaggle-han", exact=True).first.wait_for(timeout=15_000)
    main = page.locator("main")
    text = main.inner_text(timeout=10_000)
    # Thẻ kaggle-han theo demo §4: chấm + tên + chip hãng + chip trạng thái,
    # nhãn Model + tên model, ô quota dạng demo.
    assert "kaggle-han" in text
    assert "KAGGLE" in text
    assert "đang chạy" in text.lower(), (
        "chip trạng thái phải là ĐANG CHẠY (fixture: worker bận)"
    )
    assert "Model" in text and "qwen3.6" in text
    assert "Quota GPU còn lại" in text
    assert "21,5 giờ" in text, (
        "quota Kaggle phải hiện 21,5 giờ (fake_quota: còn 21.5h / 30h)"
    )
    assert "72%" in text, "quota Kaggle phải hiện 72% (21.5/30)"
    # Pha 2 đối chiếu demo sống: thẻ Kaggle có HAI công tắc vận hành
    # "Tự bật khi tới chat" + "Kite tự bấm"; "Bật / tắt" (enabled) nằm ở
    # form Cấu hình (catalog §4 ghi đơn giản một công tắc — demo sống thắng).
    assert page.get_by_text("Tự bật khi tới chat", exact=True).is_visible()
    assert page.get_by_text("Kite tự bấm", exact=True).is_visible()
    assert page.get_by_text("Bật / tắt", exact=True).count() == 0
    assert_no_js_errors(errors)


def test_create_brand_modal_lists_all_twelve_brands_and_closes(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    page.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    grid = page.locator(".brand-grid")
    labels = [label.strip() for label in grid.locator("button").all_inner_texts()]
    assert sorted(labels) == sorted(BRANDS), f"lưới hãng lệch demo: {labels}"
    assert len(labels) == 12
    # Đóng bằng Escape: modal biến mất, vẫn ở /workers.
    page.keyboard.press("Escape")
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(
        state="detached", timeout=5_000
    )
    assert page.url.rstrip("/") == worker_page["url"] + "/workers"
    assert_no_js_errors(errors)


def test_brand_modal_openai_opens_create_form_modal(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    page.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    page.get_by_role("button", name="OpenAI", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers/new/openai", timeout=10_000)
    settle(page)
    # Form là modal "Tạo worker — OpenAI" trên trang Worker (demo §4), không
    # còn trang riêng "Thêm worker": danh sách worker vẫn ở sau modal.
    dialog = page.get_by_role("dialog", name="Tạo worker — OpenAI")
    dialog.get_by_text("Tạo worker — OpenAI", exact=True).wait_for(timeout=10_000)
    assert "kaggle-han" in page.locator("main").inner_text(timeout=10_000)
    form_text = dialog.inner_text(timeout=10_000)
    assert "Tên hiển thị" in form_text and "API key" in form_text
    assert "Thêm worker" not in form_text
    # Form không còn lưới hãng, ô Địa chỉ API, dòng giá, description cũ.
    assert dialog.locator(".brand-grid").count() == 0
    assert "Địa chỉ API" not in form_text
    assert "Giá:" not in form_text
    assert "sinh ra id kỹ thuật" not in form_text
    # Model để trống, placeholder là model mẫu của hãng (preset OpenAI: gpt-5).
    model = dialog.get_by_label("Model", exact=False)
    assert model.input_value() == ""
    assert model.get_attribute("placeholder") == "gpt-5"
    # Footer modal: Đóng + Tạo worker. Đóng thì về /workers, khung còn đó.
    assert dialog.get_by_role("button", name="Tạo worker", exact=True).is_visible()
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    page.get_by_text("Tạo worker — OpenAI", exact=True).wait_for(state="detached", timeout=5_000)
    settle(page)
    assert "kaggle-han" in page.locator("main").inner_text(timeout=10_000)
    assert_no_js_errors(errors)


def test_deepseek_form_matches_demo_fields(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    page.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    page.get_by_role("button", name="DeepSeek", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers/new/deepseek", timeout=10_000)
    settle(page)
    dialog = page.get_by_role("dialog", name="Tạo worker — DeepSeek")
    dialog.get_by_text("Tạo worker — DeepSeek", exact=True).wait_for(timeout=10_000)
    form_text = dialog.inner_text(timeout=10_000)
    for field in ("Tên hiển thị", "API key", "Model", "Trần chi tiêu (USD)"):
        assert field in form_text, f"form DeepSeek thiếu trường {field}"
    assert "Địa chỉ API" not in form_text and "Giá:" not in form_text
    # API key che dạng password, nút Hiện/Ẩn xem được giá trị.
    api_key = dialog.get_by_label("API key", exact=True)
    assert api_key.get_attribute("type") == "password"
    api_key.fill("sk-fake-deepseek")
    dialog.get_by_role("button", name="Hiện API key", exact=True).click()
    assert api_key.get_attribute("type") == "text"
    dialog.get_by_role("button", name="Ẩn API key", exact=True).click()
    assert api_key.get_attribute("type") == "password"
    # Model trống + placeholder deepseek-chat; nút Thử kết nối bấm được.
    model = dialog.get_by_label("Model", exact=False)
    assert model.input_value() == "" and model.get_attribute("placeholder") == "deepseek-chat"
    assert dialog.get_by_role("button", name="Thử kết nối", exact=True).is_enabled()
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    assert_no_js_errors(errors)


def test_unusable_model_verdict_blocks_save_until_model_changes(worker_page):
    """Quyết Thuận 05/12 (Lane B): phán quyết model khóa nút lưu.

    Chặn POST /api/providers/test bằng Playwright route: lần thử đầu
    trả model_verdict=unusable → hộp đỏ "Model không dùng được — chưa
    lưu được", nút Tạo worker bị khóa kèm dòng lý do; sửa ô Model thì
    kết quả cũ bị xóa và nút mở lại; thử lần hai trả inconclusive →
    cảnh báo vàng như cũ và nút vẫn bấm được.
    """
    from playwright.sync_api import expect

    page, errors = worker_page["page"], worker_page["errors"]
    verdicts = ["unusable", "inconclusive"]
    calls: list[str] = []

    def _test_route(route):
        verdict = verdicts[min(len(calls), len(verdicts) - 1)]
        calls.append(verdict)
        payload = route.request.post_data_json or {}
        tested = (payload.get("models") or ["gpt-5"])[0]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "ok": True,
                    "detail": "kết nối được; 2 model",
                    "models": ["gpt-4o", "gpt-5"],
                    "model_tested": tested,
                    "model_ok": False,
                    "model_verdict": verdict,
                    "chat_detail": "provider rejected the model",
                }
            ),
        )

    page.route("**/api/providers/test", _test_route)
    page.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    page.get_by_role("button", name="OpenAI", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers/new/openai", timeout=10_000)
    settle(page)
    dialog = page.get_by_role("dialog", name="Tạo worker — OpenAI")
    dialog.get_by_text("Tạo worker — OpenAI", exact=True).wait_for(timeout=10_000)
    dialog.get_by_label("Tên hiển thị", exact=False).fill("Worker kiểm model")
    dialog.get_by_label("API key", exact=True).fill("sk-fake-openai")
    # textbox theo role: sau lần thử 1, get_by_label("Model") khớp cả
    # hộp Alert (tiêu đề chứa "Model…") nên strict mode vỡ.
    model = dialog.get_by_role("textbox", name="Model", exact=True)
    model.fill("gpt-5")
    create = dialog.get_by_role("button", name="Tạo worker", exact=True)
    expect(create).to_be_enabled()
    # Lần thử 1: unusable → đỏ + khóa lưu + lý do hiện cạnh nút.
    dialog.get_by_role("button", name="Thử kết nối", exact=True).click()
    expect(
        dialog.get_by_text("Model không dùng được — chưa lưu được", exact=True)
    ).to_be_visible(timeout=10_000)
    expect(create).to_be_disabled()
    expect(
        dialog.get_by_text(
            "Chưa lưu được: model vừa thử không dùng được.", exact=False
        )
    ).to_be_visible(timeout=5_000)
    # Sửa trường đã probe (Model) → kết quả bị xóa → nút mở khóa tự nhiên.
    model.fill("gpt-4o")
    expect(create).to_be_enabled(timeout=5_000)
    expect(
        dialog.get_by_text("Model không dùng được — chưa lưu được", exact=True)
    ).to_have_count(0)
    # Lần thử 2: inconclusive → vàng như cũ, vẫn cho lưu.
    dialog.get_by_role("button", name="Thử kết nối", exact=True).click()
    expect(
        dialog.get_by_text(
            "Kết nối được, nhưng model chưa trả lời được", exact=True
        )
    ).to_be_visible(timeout=10_000)
    expect(create).to_be_enabled()
    assert calls == ["unusable", "inconclusive"], calls
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    assert_no_js_errors(errors)


def test_meta_form_defaults_and_login_lock(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    page.get_by_role("button", name="Tạo worker", exact=True).click()
    page.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    page.get_by_role("button", name="Meta", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers/new/meta", timeout=10_000)
    settle(page)
    dialog = page.get_by_role("dialog", name="Tạo worker — Meta")
    dialog.get_by_text("Tạo worker — Meta", exact=True).wait_for(timeout=10_000)
    form_text = dialog.inner_text(timeout=10_000)
    # Hộp hướng dẫn sidecar + dòng trạng thái dưới hộp; môi trường test chưa
    # đăng nhập Meta nên trạng thái là "Chưa đăng nhập" và có nút đăng nhập.
    assert "Kết nối qua CLIProxyAPI" in form_text
    assert "Chưa đăng nhập" in form_text
    assert dialog.get_by_role("button", name="Đăng nhập Meta", exact=True).is_visible()
    # Mặc định theo sidecar: gateway 8317, model muse-spark-1.3, key che.
    assert dialog.get_by_label("Địa chỉ gateway", exact=False).input_value() == "http://127.0.0.1:8317/v1"
    assert dialog.get_by_label("Model", exact=False).input_value() == "muse-spark-1.3"
    assert dialog.get_by_label("API key", exact=True).get_attribute("type") == "password"
    assert "Trần chi tiêu (USD)" in form_text
    # Chưa đăng nhập Meta thì Thử kết nối + Tạo worker bị khóa, kèm lý do
    # hiện cạnh nút bị khóa (V3-8: khóa + lý do, không disabled lặng lẽ).
    assert not dialog.get_by_role("button", name="Thử kết nối", exact=True).is_enabled()
    assert not dialog.get_by_role("button", name="Tạo worker", exact=True).is_enabled()
    assert "Chưa đăng nhập Meta — đăng nhập ở hộp hướng dẫn phía trên để mở khóa." in form_text
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    assert_no_js_errors(errors)


def test_kaggle_create_flow_two_steps(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    # Bước 1 mở sẵn khi vào thẳng /workers/new/kaggle (như chọn Kaggle ở modal).
    # Modal Mantine render ra portal ngoài <main> nên khẳng định bằng
    # locator toàn trang, không đọc main.inner_text().
    page.goto(
        worker_page["url"] + "/workers/new/kaggle",
        timeout=60_000,
        wait_until="domcontentloaded",
    )
    page.wait_for_url(worker_page["url"] + "/workers/new/kaggle", timeout=10_000)
    settle(page)
    # Vào thẳng modal 2 bước: không còn thẻ trung gian "Mở cấu hình Kaggle".
    page.get_by_text("Tạo worker Kaggle — Cấu hình notebook", exact=True).wait_for(
        timeout=10_000
    )
    assert page.get_by_role("button", name="Mở cấu hình Kaggle").count() == 0
    for dataset in KAGGLE_DATASETS:
        page.get_by_text(dataset, exact=True).first.wait_for(timeout=10_000)
    assert page.locator('input[value="KITE_WORKER_TOKEN"]').count() == 1
    continue_button = page.get_by_role("button", name="Tiếp tục", exact=True)
    assert continue_button.is_enabled(), (
        "nút Tiếp tục phải luôn bấm được (demo: không khóa bước)"
    )
    continue_button.click()
    # Bước 2: form worker, kernel điền sẵn read-only, nhãn theo demo.
    page.get_by_text("Tạo worker — Kaggle", exact=True).wait_for(
        timeout=5_000
    )
    kernel = page.locator('input[value="han/kite-worker-moi"]')
    assert kernel.count() == 1, "kernel phải điền sẵn han/kite-worker-moi"
    assert kernel.is_disabled() or kernel.get_attribute("readonly") is not None, (
        "kernel phải read-only"
    )
    dialog = page.get_by_role("dialog", name="Tạo worker — Kaggle")
    assert "Kernel — địa chỉ notebook trên Kaggle" in dialog.inner_text(timeout=5_000)
    # Khối Chi phí của demo đang bị bỏ theo quyết vòng trước; Pha 2 ghi
    # chờ Thuận quyết giữ bỏ hay khôi phục (xem tong-hop.md Việc 2).
    assert "Chi phí — Miễn phí" not in dialog.inner_text(timeout=5_000)
    # Trần quota GPU là trường nhập, mặc định 30 giờ; sửa được và Quay lại
    # rồi Tiếp tục vẫn giữ giá trị đã nhập.
    quota = dialog.get_by_label("Trần quota GPU (giờ / 7 ngày)", exact=False)
    assert quota.input_value() == "30"
    quota.fill("25")
    assert quota.input_value() == "25"
    dialog.get_by_role("button", name="Quay lại", exact=True).click()
    page.get_by_text("Tạo worker Kaggle — Cấu hình notebook", exact=True).wait_for(
        timeout=5_000
    )
    page.get_by_role("button", name="Tiếp tục", exact=True).click()
    page.get_by_text("Tạo worker — Kaggle", exact=True).wait_for(
        timeout=5_000
    )
    assert dialog.get_by_label("Trần quota GPU (giờ / 7 ngày)", exact=False).input_value() == "25"
    assert dialog.get_by_role("button", name="Kiểm tra notebook", exact=True).is_visible()
    # Đóng modal bằng nút Đóng của chính modal: về /workers.
    page.get_by_role("button", name="Đóng", exact=True).click()
    page.get_by_text("Tạo worker — Kaggle", exact=True).wait_for(
        state="detached", timeout=5_000
    )
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    assert_no_js_errors(errors)


def test_kaggle_name_over_100_chars_shows_field_error_and_sends_nothing(worker_page):
    """Pha 3 Việc 2: tên 101 ký tự ở modal Kaggle không bị cắt lặng.

    Trước sửa, ô Tên bước 2 có maxLength=100: gõ/dán 101 ký tự bị trình
    duyệt cắt còn 100 không báo và worker được tạo với tên đã bị cắt.
    Sau sửa: giá trị giữ nguyên 101 ký tự, lỗi hiện tại trường tên, và
    cả Tạo worker lẫn Kiểm tra notebook đều không gửi request nào.
    Gõ bằng phím thật (press_sequentially) vì fill() đặt value bằng JS
    và không qua giới hạn maxlength của trình duyệt.
    """
    from urllib.parse import urlparse

    from playwright.sync_api import expect

    page, errors = worker_page["page"], worker_page["errors"]
    sent: list[str] = []

    def _record(request):
        path = urlparse(request.url).path
        if request.method == "POST" and path in ("/api/workers", "/api/providers/test"):
            sent.append(f"{request.method} {path}")

    page.on("request", _record)
    page.goto(
        worker_page["url"] + "/workers/new/kaggle",
        timeout=60_000,
        wait_until="domcontentloaded",
    )
    page.wait_for_url(worker_page["url"] + "/workers/new/kaggle", timeout=10_000)
    settle(page)
    page.get_by_text("Tạo worker Kaggle — Cấu hình notebook", exact=True).wait_for(
        timeout=10_000
    )
    page.get_by_role("button", name="Tiếp tục", exact=True).click()
    page.get_by_text("Tạo worker — Kaggle", exact=True).wait_for(timeout=5_000)
    dialog = page.get_by_role("dialog", name="Tạo worker — Kaggle")
    name = dialog.get_by_label("Tên hiển thị", exact=False)
    name.click()
    name.press_sequentially("a" * 101)
    assert len(name.input_value()) == 101, (
        f"tên 101 ký tự bị cắt còn {len(name.input_value())} — maxLength cắt lặng còn tồn tại"
    )
    dialog.get_by_role("button", name="Tạo worker", exact=True).click()
    expect(
        dialog.get_by_text("Tên hiển thị bắt buộc, tối đa 100 ký tự.", exact=True)
    ).to_be_visible(timeout=5_000)
    assert sent == [], f"tên sai mà vẫn gửi request: {sent}"
    # Kiểm tra notebook dùng chung validate(): cũng chặn tại trường tên.
    dialog.get_by_role("button", name="Kiểm tra notebook", exact=True).click()
    expect(
        dialog.get_by_text("Tên hiển thị bắt buộc, tối đa 100 ký tự.", exact=True)
    ).to_be_visible(timeout=5_000)
    assert sent == [], f"tên sai mà vẫn gửi request kiểm tra: {sent}"
    # Biên đúng 100 ký tự: lỗi tên biến mất, chặn chuyển sang thiếu token
    # Kaggle (vẫn 0 POST) — chứng minh 100 qua được validation tên.
    name.fill("a" * 100)
    dialog.get_by_role("button", name="Tạo worker", exact=True).click()
    expect(
        dialog.get_by_text("Tự bật notebook cần Kaggle API token", exact=False)
    ).to_be_visible(timeout=5_000)
    assert dialog.get_by_text(
        "Tên hiển thị bắt buộc, tối đa 100 ký tự.", exact=True
    ).count() == 0, "tên đúng 100 ký tự không được báo lỗi tên"
    assert sent == [], f"thiếu token mà vẫn gửi request: {sent}"
    assert_no_js_errors(errors)


def test_card_menu_lists_kaggle_actions_and_delete_confirm_cancels(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    page.get_by_role("button", name="Tùy chọn worker kaggle-han").click()
    menu = page.get_by_role("menu")
    menu.wait_for(timeout=10_000)
    items = [
        item.strip() for item in menu.locator('[role="menuitem"]').all_inner_texts()
    ]
    # Menu Kaggle theo demo (worker-vis A2): Cấu hình + Dừng + Trình duyệt Kaggle + Xóa.
    assert items == ["Cấu hình", "Dừng", "Trình duyệt Kaggle", "Xóa"], (
        f"menu ⋯ lệch: {items}"
    )
    # Bấm Xóa chỉ mở modal xác nhận (không xóa thật); Hủy thì khung còn nguyên.
    page.get_by_role("menuitem", name="Xóa").click()
    page.get_by_text("Xóa worker kaggle-han?", exact=True).wait_for(timeout=10_000)
    assert page.get_by_role("button", name="Xóa worker", exact=True).is_visible()
    page.get_by_role("button", name="Hủy", exact=True).click()
    page.get_by_text("Xóa worker kaggle-han?", exact=True).wait_for(
        state="detached", timeout=5_000
    )
    assert "kaggle-han" in page.locator("main").inner_text(timeout=10_000)
    assert_no_js_errors(errors)


def _toggle_enabled_via_form(worker_page, on: bool) -> None:
    """Gạt "Bật / tắt" (enabled) trong form Cấu hình: Pha 2 thẻ Kaggle theo
    demo sống chỉ có công tắc vận hành, enabled nằm ở form sửa."""
    page = worker_page["page"]
    open_edit_form(worker_page)
    dialog = page.get_by_role("dialog", name="Cấu hình — kaggle-han")
    # Bấm thẳng vào input switch (nhãn chữ bị input che điểm bấm).
    dialog.get_by_label("Bật/tắt worker").click()
    page.wait_for_function(
        f"() => document.querySelector('input[aria-label=\"Bật/tắt worker\"]')?.checked === {str(on).lower()}",
        timeout=10_000,
    )
    dialog.get_by_role("button", name="Đóng", exact=True).click()
    dialog.wait_for(state="detached", timeout=10_000)


def test_card_enable_switch_toggles_enabled_and_restores(worker_page):
    """Pha 2: "Bật / tắt" (PATCH enabled) ở form Cấu hình: tắt thì chip
    chuyển "Đã tắt", bật lại thì về "Đang chạy" (fixture: worker bận)."""
    page, errors = worker_page["page"], worker_page["errors"]
    assert _api_worker_row(page, worker_page["url"])["enabled"] is True
    _toggle_enabled_via_form(worker_page, False)
    page.get_by_text("Đã tắt", exact=True).first.wait_for(timeout=10_000)
    _toggle_enabled_via_form(worker_page, True)
    page.get_by_text("Đang chạy", exact=True).first.wait_for(timeout=10_000)
    assert_no_js_errors(errors)


def _api_worker_row(page, url: str) -> dict:
    resp = page.request.get(f"{url}/api/workers")
    assert resp.ok, f"GET /api/workers -> {resp.status}"
    return next(w for w in resp.json()["workers"] if w["id"] == "kaggle-han")


def _wait_worker_row(page, url: str, *, enabled: bool, in_gateway: bool) -> dict:
    deadline = time.monotonic() + 20
    while True:
        row = _api_worker_row(page, url)
        if row["enabled"] is enabled and row["in_gateway"] is in_gateway:
            return row
        assert time.monotonic() < deadline, f"worker row never became enabled={enabled} in_gateway={in_gateway}: {row}"
        time.sleep(0.3)


def test_enable_switch_pending_restart_and_409_force_flow(worker_page):
    """3c: gạt "Bật / tắt" chỉ đổi cấu hình — thẻ hiện khối "chưa áp dụng" +
    nút restart (thẻ + banner); bấm restart gateway nạp lại cấu hình thật
    (in_gateway đổi); restart thường bị 409 khi có task LEASED (hiện id
    task, gateway không restart thật) rồi ép restart áp dụng được; biên
    switch.on=false không đổi công tắc thẻ và không đòi restart."""
    page, errors = worker_page["page"], worker_page["errors"]
    url, gateway, ops = worker_page["url"], worker_page["gateway"], worker_page["ops"]
    # Pha 2: "Bật / tắt" gạt ở form Cấu hình (thẻ chỉ còn công tắc vận hành).
    row = _api_worker_row(page, url)
    assert row["enabled"] is True, "worker mẫu phải đang bật (enabled=true)"
    assert row["enabled"] is True and row["in_gateway"] is True, row
    assert page.locator(".worker-pending").count() == 0
    assert page.locator(".workers-restart-banner").count() == 0

    # Gạt tắt: PATCH enabled=false, gateway vẫn nạp -> pending disable.
    _toggle_enabled_via_form(worker_page, False)
    pending = page.locator(".worker-pending")
    pending.wait_for(timeout=10_000)
    assert "Đã tắt trong cấu hình — gateway vẫn đang nhận việc" in pending.inner_text()
    assert pending.get_by_role("button", name="Khởi động lại gateway để áp dụng").is_visible()
    assert page.locator(".workers-restart-banner").is_visible()
    page.get_by_text("Đã tắt", exact=True).first.wait_for(timeout=10_000)
    row = _api_worker_row(page, url)
    assert row["enabled"] is False and row["in_gateway"] is True, row
    assert gateway.restarts == 0 and gateway.loaded == {"kaggle-han"}

    # Bấm restart (xác nhận): gateway nạp lại config, worker rời gateway.
    pending.get_by_role("button", name="Khởi động lại gateway để áp dụng").click()
    page.get_by_role("button", name="Khởi động lại", exact=True).click()
    page.get_by_text("Đã khởi động lại gateway", exact=True).wait_for(timeout=15_000)
    _wait_worker_row(page, url, enabled=False, in_gateway=False)
    pending.wait_for(state="detached", timeout=15_000)
    assert page.locator(".workers-restart-banner").count() == 0
    assert gateway.restarts == 1 and gateway.loaded == set()
    assert page.request.get(f"{url}/api/health").status == 200

    # Bật lại khi có task LEASED: pending enable, restart thường -> 409.
    ops.leased = True
    _toggle_enabled_via_form(worker_page, True)
    pending.wait_for(timeout=10_000)
    assert "Đã bật trong cấu hình — gateway chưa nạp" in pending.inner_text()
    row = _api_worker_row(page, url)
    assert row["enabled"] is True and row["in_gateway"] is False, row
    pending.get_by_role("button", name="Khởi động lại gateway để áp dụng").click()
    page.get_by_role("button", name="Khởi động lại", exact=True).click()
    conflict = page.locator(".worker-pending-conflict")
    conflict.wait_for(timeout=15_000)
    assert "e2e-leased-1" in conflict.inner_text(), conflict.inner_text()
    force = pending.get_by_role("button", name="Vẫn khởi động lại")
    assert force.is_visible(), "409 phải hiện nút ép khởi động lại"
    assert gateway.restarts == 1, "409 không được restart thật"
    row = _api_worker_row(page, url)
    assert row["in_gateway"] is False, row

    # Ép restart (xác nhận riêng): gateway nạp lại worker.
    force.click()
    page.get_by_role("dialog").get_by_role("button", name="Vẫn khởi động lại").click()
    page.get_by_text("Đã khởi động lại gateway", exact=True).wait_for(timeout=15_000)
    _wait_worker_row(page, url, enabled=True, in_gateway=True)
    pending.wait_for(state="detached", timeout=15_000)
    ops.leased = False
    assert gateway.restarts == 2 and gateway.loaded == {"kaggle-han"}
    page.get_by_text("Đang chạy", exact=True).first.wait_for(timeout=10_000)

    # Biên switch.on: tắt nhận việc ở runtime không đổi công tắc thẻ
    # (enabled quyết định), badge vận hành "Đã tắt", không khối pending.
    # Đổi switch.on trực tiếp trên gateway giả không phát sự kiện WS nào:
    # trang chỉ biết qua poll lưới an toàn 15s (WORKERS_POLL_MS, Việc 8)
    # nên chờ phải rộng hơn một nhịp poll, không đua đúng 15s.
    gateway.switch_on["kaggle-han"] = False
    page.wait_for_function(
        "() => document.querySelector('.worker-status-badge')?.textContent?.includes('Đã tắt')",
        timeout=45_000,
    )
    assert _api_worker_row(page, url)["enabled"] is True, "enabled vẫn true dù switch.on=false"
    assert page.locator(".worker-pending").count() == 0, "switch.on=false không cần restart gateway"
    gateway.switch_on["kaggle-han"] = True
    page.wait_for_function(
        "() => document.querySelector('.worker-status-badge')?.textContent?.includes('Đang chạy')",
        timeout=45_000,
    )
    row = _api_worker_row(page, url)
    assert row["enabled"] is True and row["in_gateway"] is True, row
    assert_no_js_errors(errors)


def open_edit_form(worker_page):
    """Menu ⋯ của thẻ → Cấu hình → form sửa /workers/kaggle-han."""
    page = worker_page["page"]
    page.get_by_role("button", name="Tùy chọn worker kaggle-han").click()
    page.get_by_role("menuitem", name="Cấu hình").click()
    page.wait_for_url(worker_page["url"] + "/workers/kaggle-han", timeout=10_000)
    settle(page)
    return page


def test_edit_form_title_names_worker_and_runtime_switches_live_there(worker_page):
    """Form sửa là modal "Cấu hình — kaggle-han" (worker mẫu không có
    label nên tiêu đề dùng id; không còn trang "Sửa kaggle-han"), footer
    Cập nhật + Đóng. W6: hai công tắc vận hành ở trong form sửa ("Tự bật
    khi tới chat" + "Kite tự bấm"), bấm được và nhớ trạng thái."""
    page, errors = worker_page["page"], worker_page["errors"]
    open_edit_form(worker_page)
    dialog = page.get_by_role("dialog", name="Cấu hình — kaggle-han")
    dialog.get_by_text("Cấu hình — kaggle-han", exact=True).wait_for(timeout=10_000)
    assert page.get_by_text("Sửa kaggle-han", exact=True).count() == 0
    assert dialog.get_by_role("button", name="Cập nhật", exact=True).is_visible()
    assert dialog.get_by_role("button", name="Đóng", exact=True).is_visible()
    # Form sửa không hiện lưới hãng / dòng giá; quota Kaggle nhập được.
    assert dialog.locator(".brand-grid").count() == 0
    assert dialog.get_by_label("Trần quota GPU (giờ / 7 ngày)", exact=False).input_value() == "30"
    # Pha 2: thẻ phía sau modal cũng có hai nhãn này — soi trong dialog.
    assert dialog.get_by_text("Tự bật khi tới chat", exact=True).is_visible()
    assert dialog.get_by_text("Kite tự bấm", exact=True).is_visible()
    # Pha 2: "Bật / tắt" (enabled) cũng ở form sửa, đang bật theo fixture.
    enabled_switch = page.get_by_label("Bật/tắt worker")
    enabled_switch.wait_for(timeout=10_000)
    assert enabled_switch.is_checked(), "enabled mẫu phải đang bật"
    # "Tự bật khi tới chat": tắt rồi bật lại (trạng thái về như cũ).
    auto = page.get_by_label("Tự động bật worker")
    auto.wait_for(timeout=10_000)
    assert auto.is_checked(), "auto mẫu phải đang bật"
    auto.click()
    page.wait_for_function(
        "() => document.querySelector('input[aria-label=\"Tự động bật worker\"]').checked === false",
        timeout=10_000,
    )
    auto.click()
    page.wait_for_function(
        "() => document.querySelector('input[aria-label=\"Tự động bật worker\"]').checked === true",
        timeout=10_000,
    )
    # "Kite tự bấm": bật thì có hộp xác nhận rủi ro (chấp nhận), trạng thái
    # nhớ sau khi tải lại form; rồi tắt lại để trả về như cũ.
    auto_click = page.get_by_label("Kite tự bấm cho worker")
    auto_click.wait_for(timeout=10_000)
    assert not auto_click.is_checked(), "Kite tự bấm mặc định tắt"
    page.once("dialog", lambda dialog: dialog.accept())
    auto_click.click()
    page.wait_for_function(
        "() => document.querySelector('input[aria-label=\"Kite tự bấm cho worker\"]').checked === true",
        timeout=10_000,
    )
    page.goto(
        worker_page["url"] + "/workers/kaggle-han",
        timeout=60_000,
        wait_until="domcontentloaded",
    )
    settle(page)
    auto_click = page.get_by_label("Kite tự bấm cho worker")
    auto_click.wait_for(timeout=10_000)
    assert auto_click.is_checked(), "Kite tự bấm phải nhớ trạng thái sau khi tải lại form"
    auto_click.click()
    page.wait_for_function(
        "() => document.querySelector('input[aria-label=\"Kite tự bấm cho worker\"]').checked === false",
        timeout=10_000,
    )
    # Đóng modal Cấu hình: về /workers, danh sách worker còn nguyên.
    page.get_by_role("dialog", name="Cấu hình — kaggle-han").get_by_role("button", name="Đóng", exact=True).click()
    page.wait_for_url(worker_page["url"] + "/workers", timeout=10_000)
    page.get_by_text("Cấu hình — kaggle-han", exact=True).wait_for(
        state="detached", timeout=5_000
    )
    assert "kaggle-han" in page.locator("main").inner_text(timeout=10_000)
    assert_no_js_errors(errors)


def test_workers_page_mobile_390px_stacks_without_horizontal_overflow(worker_page):
    page, errors = worker_page["page"], worker_page["errors"]
    # Tab mobile trong cùng context để dùng chung session (mã TOTP của
    # fixture chỉ dùng được 1 lần, đăng nhập lại bằng đúng mã sẽ bị từ chối).
    mob = page.context.new_page()
    mob.set_viewport_size({"width": 390, "height": 844})
    mob.add_init_script(SETTLE_SCRIPT)
    mob.on("pageerror", lambda error: errors.append(f"mobile {mob.url}: {error}"))
    mob.on(
        "console",
        lambda message: (
            message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"mobile {mob.url}: console: {message.text}")
        ),
    )
    mob.goto(
        worker_page["url"] + "/workers", timeout=60_000, wait_until="domcontentloaded"
    )
    mob.wait_for_url(worker_page["url"] + "/workers", timeout=15_000)
    settle(mob)
    mob.locator("main").wait_for(timeout=15_000)
    text = mob.locator("main").inner_text(timeout=10_000)
    assert "kaggle-han" in text
    assert "21,5 giờ" in text
    assert mob.get_by_role("button", name="Tạo worker", exact=True).is_visible()
    # Không tràn ngang: nội dung không rộng hơn viewport 390px.
    assert mob.evaluate("document.documentElement.scrollWidth") <= 390, (
        f"tràn ngang mobile: scrollWidth={mob.evaluate('document.documentElement.scrollWidth')}"
    )
    # Modal hãng trên mobile: bấm bằng JS (Playwright click hay kẹt ở bước
    # scroll-into-view, như nav ở test_web_pages.py).
    mob.evaluate(
        "() => { const b=[...document.querySelectorAll('button')]"
        ".find(x=>x.textContent.trim()==='Tạo worker'); if(b) b.click(); }"
    )
    mob.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(timeout=10_000)
    labels = [
        label.strip() for label in mob.locator(".brand-grid button").all_inner_texts()
    ]
    assert sorted(labels) == sorted(BRANDS)
    mob.keyboard.press("Escape")
    mob.get_by_text("Tạo worker — chọn hãng", exact=True).wait_for(
        state="detached", timeout=5_000
    )
    assert_no_js_errors(errors)
