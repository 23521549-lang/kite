"""Lane Ua4 (USABILITY): moi truong bat buoc co dau `*` do, truong khong bat buoc
khong co hau to "tuy chon"; moi card worker dung 1 hop so, card cung kich co.

Luat goc (Thuan 29/11 13:44 EST): bo hau to chu thich kieu "- tuy chon...";
truong bat buoc co dau `*` do, truong khong bat buoc khong co gi them.

Chay live tren Chromium that (KITE_PAGES_BROWSER), dang nhap form that, mo tung
form that — giong test_web_pages.py / test_no_scrollbar.py (create_app +
FakeOps/FakeGateway, state tam, 2 worker Kaggle, fake OpenCode + chat_dir).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
import time

import pytest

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

LABELS_JS = """(() => {
  const out = [];
  document.querySelectorAll('.mantine-InputWrapper-label').forEach(el => {
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return;
    const ast = el.querySelector('.mantine-InputWrapper-required, .env-required');
    out.push({text: (el.innerText || '').trim(), asterisk: !!ast,
      color: ast ? getComputedStyle(ast).color : null});
  });
  return out;
})()"""

CARDS_JS = """(() => {
  const cards = [];
  document.querySelectorAll('.worker-card').forEach(c => {
    const r = c.getBoundingClientRect();
    cards.push({w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10,
      metric_stacks: c.querySelectorAll(':scope > .mantine-Stack-root').length});
  });
  return cards;
})()"""


def _is_red(color: str | None) -> bool:
    """rgb(224,49,49) (Mantine) hay rgb(255,107,107) (#ff6b6b) la do; xam thi khong."""
    if not color:
        return False
    parts = color.replace("rgba(", "").replace("rgb(", "").rstrip(")").split(",")
    try:
        r, g, b = (float(p) for p in parts[:3])
    except ValueError:
        return False
    return r >= 180 and g <= 120 and b <= 120


@pytest.fixture
def server(tmp_path):
    import uvicorn
    from http.server import ThreadingHTTPServer

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_no_scrollbar import _OpenCodeHandler, _free_port
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

    dist = ROOT / "web" / "dist"
    assert (dist / "index.html").is_file(), "build the page first: cd web && npm run build"
    chat_dir = tmp_path / "kite-chat"
    chat_dir.mkdir()
    (chat_dir / "opencode.json").write_text("{}\n")
    oc_port = _free_port()
    oc = ThreadingHTTPServer(("127.0.0.1", oc_port), _OpenCodeHandler)
    threading.Thread(target=oc.serve_forever, daemon=True).start()
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"}, second=True)
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    (tmp_path / "secrets" / "worker_token_kaggle-an").write_text("v" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=FakeGateway(), clock=lambda: NOW, events_every=0.05,
                     secure_cookies=False, dist=dist, chat_dir=chat_dir,
                     opencode_url=f"http://127.0.0.1:{oc_port}")
    port = _free_port()
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port,
                                        log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)),
           # Ma cua so ke tiep: ma dang nhap da bi "tieu" (chong phat lai) nen buoc
           # totp/begin phai dung ma cua so sau (verify_totp chap nhan +-1 cua so).
           "next_code": sec.totp_code(SECRET, int(NOW // 30) + 1),
           "password": PASSWORD}
    web.should_exit = True
    thread.join(10)
    oc.shutdown()


@pytest.fixture
def page(server):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]}
                                               if own else {"args": ["--no-sandbox"]}))
        try:
            pg = browser.new_page(viewport={"width": 1280, "height": 800})
            pg.add_init_script(SETTLE_SCRIPT)
            pg.goto(server["url"] + "/")
            pg.wait_for_timeout(1200)
            pg.locator('input[autocomplete="username"]').fill("han")
            pg.locator('input[autocomplete="current-password"]').fill(server["password"])
            pg.locator('input[inputmode="numeric"]').first.click()
            pg.keyboard.type(server["code"])
            pg.keyboard.press("Enter")
            pg.get_by_role("navigation").wait_for(timeout=15_000)
            yield {"page": pg, "server": server}
        finally:
            browser.close()


def _settle(pg):
    try:
        pg.evaluate("window.__kiteQuietFrames = 0")
        pg.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
    except Exception:  # noqa: BLE001 - trang poll lien tuc (chat) thi cu tiep tuc
        pass


def _goto(pg, server, path):
    pg.goto(server["url"] + path)
    pg.wait_for_url(server["url"] + path, timeout=15_000)
    _settle(pg)


def _labels(pg):
    return pg.evaluate(LABELS_JS)


def _find(labels, text):
    # innerText cua label BAO GOM dau * khi co (Mantine render * trong label),
    # nen nhan "Ten ke hoach" hien ra la "Ten ke hoach *".
    return [lb for lb in labels if lb["text"] == text or lb["text"] == text + " *"]


def _assert_mark(labels, text, *, star=True):
    found = _find(labels, text)
    assert found, f"khong thay nhan {text!r} trong {[lb['text'] for lb in labels]}"
    if star:
        assert found[0]["asterisk"], f"{text!r} thieu dau *"
        assert _is_red(found[0]["color"]), \
            f"{text!r} co * nhung khong do (mau {found[0]['color']})"
    else:
        assert not found[0]["asterisk"], f"{text!r} khong bat buoc nhung lai co *"


def _click(pg, text, role="button", timeout=5000):
    pg.get_by_role(role, name=text, exact=False).first.click(timeout=timeout)
    pg.wait_for_timeout(600)
    _settle(pg)


def test_login_marks_are_red(page):
    # Trang dang nhap chi hien khi CHUA dang nhap: mo context moi (khong cookie).
    browser = page["page"].context.browser
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    try:
        pg = ctx.new_page()
        pg.add_init_script(SETTLE_SCRIPT)
        pg.goto(page["server"]["url"] + "/")
        pg.wait_for_timeout(1200)
        labels = _labels(pg)
        _assert_mark(labels, "Tên đăng nhập *")
        _assert_mark(labels, "Mật khẩu *")
    finally:
        ctx.close()


def test_kaggle_token_is_required(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/workers/new")
    pg.get_by_text("Kaggle", exact=True).first.click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    try:
        pg.get_by_role("button", name="Mở cấu hình Kaggle").click(timeout=5000)
    except Exception:  # noqa: BLE001 - nut doi khi khong an duoc ngay, bam manh
        pg.get_by_role("button", name="Mở cấu hình Kaggle").click(timeout=5000, force=True)
    pg.wait_for_timeout(800)
    _settle(pg)
    _click(pg, "Tiếp tục")
    labels = _labels(pg)
    _assert_mark(labels, "Kernel *")
    _assert_mark(labels, "Kaggle API token")
    _assert_mark(labels, "Tự tắt sau (phút)", star=False)
    _assert_mark(labels, "Cách bật", star=False)


def test_anthropic_and_runpod_keys_are_required(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/workers/new")
    pg.get_by_text("Anthropic (Claude)", exact=True).first.click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    labels = _labels(pg)
    # BE (config._validate_relay): Anthropic bat buoc secrets.api_key.
    _assert_mark(labels, "API key")
    _goto(pg, server, "/workers/new")
    pg.get_by_text("RunPod", exact=True).first.click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    labels = _labels(pg)
    # BE: pod nao cung bat buoc secrets.api_key cho model server.
    _assert_mark(labels, "API key của model server trên pod")
    _assert_mark(labels, "RunPod API key *")
    _assert_mark(labels, "Pod ID *")


def test_env_modal_marks_are_red(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/environments")
    _click(pg, "Tạo môi trường")
    labels = _labels(pg)
    for text in ("Tên môi trường *", "Loại *", "URL repo *", "Nhánh *"):
        _assert_mark(labels, text)
    _assert_mark(labels, "Token GitHub (PAT)", star=False)
    _assert_mark(labels, "Mô tả", star=False)
    pg.get_by_role("combobox", name="Loại").click(timeout=5000)
    pg.get_by_role("option", name="Local").click(timeout=5000)
    pg.wait_for_timeout(500)
    labels = _labels(pg)
    _assert_mark(labels, "Đường dẫn repo *")


def test_settings_password_totp_ntfy_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/settings")
    labels = _labels(pg)
    for text in ("Mật khẩu hiện tại", "Mật khẩu mới", "Nhập lại mật khẩu mới", "Mã 2FA",
                 "Mật khẩu", "Mã 2FA hiện tại", "Topic ntfy (URL)"):
        _assert_mark(labels, text)
    # Mo form doi app 2FA: dien mat khau + ma hien tai roi bam "Tao khoa moi".
    # (Sau khi them required, ten truy cap cua nhan co them " *" o cuoi.)
    modal = pg.locator("main")
    modal.get_by_label("Mật khẩu *", exact=True).fill(server["password"])
    modal.get_by_label("Mã 2FA hiện tại *", exact=True).fill(server["next_code"])
    _click(pg, "Tạo khóa mới")
    labels = _labels(pg)
    _assert_mark(labels, "Mã từ app mới")


def test_alert_threshold_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/giam-sat")
    labels = _labels(pg)
    _assert_mark(labels, "Worker")
    _assert_mark(labels, "Ngưỡng")
    _assert_mark(labels, "Chỉ số", star=False)


def test_tasks_new_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/tasks")
    _click(pg, "Task mới")
    labels = _labels(pg)
    _assert_mark(labels, "Repo")
    _assert_mark(labels, "Việc cần làm")
    _assert_mark(labels, "Loại task", star=False)
    _assert_mark(labels, "Sửa tiếp từ task", star=False)


def test_task_note_dialogs(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/tasks/chat-0")
    _click(pg, "👎 Chưa tốt")
    labels = _labels(pg)
    _assert_mark(labels, "Sai ở đâu? Kite rút kinh nghiệm cho repo này")
    pg.keyboard.press("Escape")
    pg.wait_for_timeout(400)
    _click(pg, "👍 Tốt")
    labels = _labels(pg)
    # Ly do la tuy chon (mac dinh "ok") nen khong co * va khong co hau to.
    found = _find(labels, "Lý do")
    assert found, f"nhan ly do phai la 'Lý do' khong hau to, thay {[lb['text'] for lb in labels]}"
    assert not found[0]["asterisk"], "ly do khong bat buoc nhung lai co *"
    assert not any("(không bắt buộc)" in lb["text"] or "tùy chọn" in lb["text"]
                   for lb in labels), "con hau to 'tuy chon/khong bat buoc' trong dialog"


def test_bench_url_and_knowledge_file_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/bench")
    pg.get_by_role("radio", name="Dán link").click(timeout=5000)
    pg.wait_for_timeout(500)
    labels = _labels(pg)
    _assert_mark(labels, "Dán link bên ngoài")
    _assert_mark(labels, "Tên bench", star=False)
    _goto(pg, server, "/knowledge")
    pg.get_by_role("button", name="Nạp").first.click(timeout=5000)
    pg.wait_for_timeout(700)
    labels = _labels(pg)
    _assert_mark(labels, "File")


def test_chat_plan_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/chat")
    pg.get_by_text("Phiên kiểm thử C6 số", exact=False).first.click(timeout=8000)
    pg.wait_for_timeout(1200)
    _settle(pg)
    pg.get_by_role("button", name="Kế hoạch", exact=True).first.click(timeout=8000)
    pg.wait_for_timeout(900)
    _settle(pg)
    _click(pg, "Thêm kế hoạch")
    labels = _labels(pg)
    _assert_mark(labels, "Tên kế hoạch")
    _assert_mark(labels, "Nội dung (.md)", star=False)


def test_chat_env_marks(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/chat")
    pg.get_by_text("Phiên kiểm thử C6 số", exact=False).first.click(timeout=8000)
    pg.wait_for_timeout(1200)
    _settle(pg)
    pg.locator(".chat-chip").first.click(timeout=8000)
    pg.get_by_text("Thêm môi trường", exact=False).first.click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    labels = _labels(pg)
    # Nhan that trong form Chat (i18n env.form-*): "Ten hien thi", "Duong dan thu muc
    # tren may Kite" — khac ban Environments ("Ten moi truong", "Duong dan repo").
    _assert_mark(labels, "Tên hiển thị")
    _assert_mark(labels, "Đường dẫn thư mục trên máy Kite")
    _assert_mark(labels, "Loại", star=False)
    _assert_mark(labels, "URL repo GitHub", star=False)


def test_workspace_schedule_mark(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/workspace")
    labels = _labels(pg)
    _assert_mark(labels, "File plan (.md)")


def test_worker_cards_one_metric_each_same_size(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/workers")
    cards = pg.evaluate(CARDS_JS)
    assert len(cards) == 2, f"can 2 card worker, thay {cards}"
    for card in cards:
        assert card["metric_stacks"] == 1, f"moi card dung 1 hop so, thay {card}"
    assert cards[0]["w"] == cards[1]["w"] and cards[0]["h"] == cards[1]["h"], \
        f"card phai cung kich co, thay {cards}"
