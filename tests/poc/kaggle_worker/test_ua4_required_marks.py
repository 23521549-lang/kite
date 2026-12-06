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
  // Việc 8 chia chunk theo route: import() lười không đi qua window.fetch,
  // nên fetch-yên bắn trong lúc fallback Suspense (Loader) còn hiện và
  // nhãn form chưa render. "Đã tải xong" = fetch yên VÀ không còn Loader
  // nào đang hiện trong main (cùng sửa với test_web_pages.py).
  const loading = () => {
    const scope = document.querySelector('main') || document.body
    return [...scope.querySelectorAll('[class*="Loader"], [class*="loader"], .kite-skel')].some((el) => {
      const r = el.getBoundingClientRect()
      const s = getComputedStyle(el)
      return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'
    })
  }
  window.__kiteSettled = () => {
    window.__kiteQuietFrames = running === 0 && !loading() ? window.__kiteQuietFrames + 1 : 0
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
    // Hop so lieu cua the la .worker-stat (MetricCell); the cu dung Stack con
    // truc tiep cua Card nen selector cu khong con bat duoc hop nao.
    cards.push({w: Math.round(r.width * 10) / 10, h: Math.round(r.height * 10) / 10,
      metric_boxes: c.querySelectorAll('.worker-stat').length});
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
    if not (dist / "index.html").is_file():
        pytest.skip("web/dist chưa build — job tests của CI không build trang; chạy sau npm run build")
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
        # Cho form dang nhap render that thay vi ngu co dinh 1200ms: tren VM
        # dung chung tai nang, 1200ms khong du de bundle tai xong va labels
        # rong (do gia o V2-10, load 11-63). Khang dinh giu nguyen.
        pg.locator('input[autocomplete="username"]').wait_for(timeout=60_000)
        _settle(pg)
        labels = _labels(pg)
        _assert_mark(labels, "Tên đăng nhập *")
        _assert_mark(labels, "Mật khẩu *")
    finally:
        ctx.close()


def test_kaggle_token_is_required(page):
    pg, server = page["page"], page["server"]
    # /workers/new mo modal chon hang; chon Kaggle vao thang modal 2 buoc
    # (khong con the trung gian "Mo cau hinh Kaggle").
    _goto(pg, server, "/workers/new")
    pg.get_by_role("button", name="Kaggle", exact=True).click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    assert pg.get_by_role("button", name="Mở cấu hình Kaggle").count() == 0
    _click(pg, "Tiếp tục")
    labels = _labels(pg)
    _assert_mark(labels, "Kernel — địa chỉ notebook trên Kaggle")
    _assert_mark(labels, "Kaggle API token")
    _assert_mark(labels, "Tự tắt sau (phút)", star=False)
    _assert_mark(labels, "Cách bật", star=False)
    _assert_mark(labels, "Trần quota GPU (giờ / 7 ngày)", star=False)


def test_anthropic_and_runpod_keys_are_required(page):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/workers/new")
    # Nhan nut hang theo demo chi ghi ten hang ("Anthropic", khong "(Claude)").
    pg.get_by_role("button", name="Anthropic", exact=True).click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    pg.get_by_text("Tạo worker — Anthropic", exact=True).wait_for(timeout=5000)
    labels = _labels(pg)
    # BE (config._validate_relay): Anthropic bat buoc secrets.api_key.
    _assert_mark(labels, "API key")
    _goto(pg, server, "/workers/new")
    pg.get_by_role("button", name="RunPod", exact=True).click(timeout=5000)
    pg.wait_for_timeout(800)
    _settle(pg)
    pg.get_by_text("Tạo worker — RunPod", exact=True).wait_for(timeout=5000)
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
    # Nhan modal Tao theo demo la "PAT" (duoi o URL repo GitHub, placeholder
    # ghp_... + mo ta "PAT duoc luu kin"); modal Quan ly PAT van ghi day du
    # "Token GitHub (PAT) *". PAT o day tuy chon (repo cong khai khong can).
    _assert_mark(labels, "PAT", star=False)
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
    for text in ("Mật khẩu hiện tại", "Mật khẩu mới", "Nhập lại mật khẩu mới", "Mã 2FA"):
        _assert_mark(labels, text)
    # ntfy nay tach "May chu ntfy" + "Topic": cap tuy chon (de trong ca hai =
    # giu topic da luu, dien mot ben thi bao loi) nen ca hai khong co *.
    _assert_mark(labels, "Máy chủ ntfy", star=False)
    _assert_mark(labels, "Topic", star=False)
    # Form doi app 2FA nam sau nut "Doi app xac thuc".
    _click(pg, "Đổi app xác thực")
    labels = _labels(pg)
    _assert_mark(labels, "Mật khẩu")
    _assert_mark(labels, "Mã 2FA hiện tại")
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
    # Form quy tac canh bao da chuyen tu /giam-sat sang Cai dat (muc "Quy tac
    # canh bao" trong Thong bao); /giam-sat chi con bang nguong + link Cai dat.
    _goto(pg, server, "/settings")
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


def test_bench_url_and_knowledge_file_marks(page, tmp_path):
    pg, server = page["page"], page["server"]
    _goto(pg, server, "/bench")
    # Form them bench nam trong modal "Them bench moi"; cach them la
    # SegmentedControl (radio an, bam nhan) "Tai file tu may" / "Dan link ben ngoai".
    _click(pg, "Thêm bench mới")
    pg.locator(".mantine-SegmentedControl-label", has_text="Dán link bên ngoài").click(timeout=5000)
    pg.wait_for_timeout(500)
    labels = _labels(pg)
    _assert_mark(labels, "Dán link bên ngoài")
    _assert_mark(labels, "Tên bench", star=False)
    # Kien thuc: "Nap file" mo thang hop chon file cua he dieu hanh (demo
    # muc 7, input file an #fileUpload, khong modal/nhan form). File la bat
    # buoc theo nghia hanh vi: khong chon file thi khong co duong nap nao;
    # chon file that thi file vao cay kien thuc.
    _goto(pg, server, "/knowledge")
    file_input = pg.locator("#fileUpload")
    assert file_input.count() == 1, "thieu input file an #fileUpload"
    assert file_input.get_attribute("type") == "file"
    md = tmp_path / "ua4-kiem-thu.md"
    # BE slug hoa ten file theo tieu de H1 nen H1 phai trung ten file.
    md.write_text("# ua4-kiem-thu\n\nKiem thu nap file bat buoc.\n")
    with pg.expect_file_chooser(timeout=5000) as chooser:
        pg.get_by_role("button", name="Nạp file", exact=True).click(timeout=5000)
    chooser.value.set_files(str(md))
    pg.get_by_text("ua4-kiem-thu.md").first.wait_for(timeout=15_000)
    pg.get_by_text("Đã nạp 1 file").first.wait_for(timeout=15_000)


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
        assert card["metric_boxes"] == 1, f"moi card dung 1 hop so, thay {card}"
    assert cards[0]["w"] == cards[1]["w"] and cards[0]["h"] == cards[1]["h"], \
        f"card phai cung kich co, thay {cards}"
