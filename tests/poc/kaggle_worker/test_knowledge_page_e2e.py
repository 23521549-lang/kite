"""E2E trang Kiến thức 2 tab trong trình duyệt thật.

Theo đúng hạ tầng sẵn có của repo (``test_web_pages.py``): chỉ chạy khi
``KITE_WEB_PAGES=1`` (job web-pages của CI build trang + cài Chromium trước),
phục vụ ``web/dist`` đã build bằng uvicorn trên cổng local, đăng nhập qua form
thật rồi mở trang Kiến thức.

TRANG THẬT LÀM GÌ (theo ``web/src/pages/Knowledge.tsx`` hiện tại, thiết kế
2 tab Thuận quyết 02/12 khôi phục quyết 30/11 — thay thiết kế 1 cây của
REDO-100): một khung pill ``.kn-pill-tabs`` chứa đúng 2 tab ``role="tab"``
"Kiến thức" / "Chờ duyệt", mỗi tab một số đếm thật. Tab Kiến thức chỉ hiện
cây file đã duyệt còn hiệu lực (gốc ``"kite"``, 2 nhánh ``Kiến thức`` /
``Bài học``) — bài chờ duyệt và file pending không bao giờ lọt vào cây này.
Tab Chờ duyệt hiện hàng đợi: bài học nhóm theo repo (nhóm do BE trả, FE chỉ
sắp xếp), mỗi hàng gắn nhãn loại "Bài học", rồi mục "File chờ duyệt" cho file
trên đĩa còn pending (nhãn "File"); số đếm pill Chờ duyệt = bài học + file.
Tab suy ra từ URL: ``/knowledge/pending/<id>`` mở tab Chờ duyệt đúng bài đó,
``/knowledge/pending/file/<rel>`` mở đúng file pending,
``/knowledge/file/<rel>`` mở tab Kiến thức và thư mục cha của file tự mở để
hàng file lộ diện (duyệt xong, deep link, chuyển tab về file cũ đều vậy).
Chuyển tab giữ lựa chọn cuối của mỗi tab. Một ô tìm dùng chung lọc riêng
tab đang mở: ở cây khớp tên file hoặc tên thư mục chủ đề/repo (gập dấu, dấu
cách khớp slug), ở Chờ duyệt khớp nội dung/task_id/repo của bài và
tên/nội dung/thư mục của file. Duyệt bài học (kể cả sau khi sửa nháp — bản
sửa được lưu thật qua ``PUT /lessons/{id}``) chuyển bài thành file trong cây
Kiến thức và trang đi tới file đó; duyệt file pending cũng vậy; từ chối ở
lại ``/knowledge/pending``. Bàn phím mũi tên/Home/End chuyển tab theo mẫu
ARIA tabs. "Nạp file" kích hoạt ``<input type=file id="fileUpload">`` ẩn,
không mở modal. Tài liệu nằm dưới ``Kiến thức`` theo chủ đề = H1 đầu tiên
của file, đã slug hóa (vd ``# Hướng dẫn`` -> chủ đề ``"huong-dan"``).

Fixture gieo: 2 tài liệu đã duyệt (2 chủ đề) + 1 bài học đã duyệt sẵn trong
cây Bài học (tab Kiến thức đếm 3) và 3 bài học chờ duyệt ở 2 repo + 1 file
pending đặt tay trên đĩa (tab Chờ duyệt đếm 3 + 1 = 4). Gieo tài liệu theo
đúng flow upload thật: ``ingest_document`` xếp file vào
``<state>/knowledge/<doc_id>/``, ``split_document_to_tree`` tách vào cây
``<state>/kite/``; bài đã duyệt gieo bằng ``propose_lesson`` +
``knowledge_api.approve_lesson``; file pending ghi thẳng vào cây để
``sync_tree`` đăng ký pending như file đặt tay thật.

Chạy: ``cd web && npm run build`` trước, rồi
``PYTHONPATH=$PWD KITE_WEB_PAGES=1 python -m pytest tests/poc/kaggle_worker/test_knowledge_page_e2e.py -q``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time
from urllib.parse import quote

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("KITE_WEB_PAGES") != "1",
                                reason="KITE_WEB_PAGES=1 runs the page in a browser (CI's web-pages job)")
pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[3]

# Đếm số fetch của trang; trang coi là yên khi không còn fetch nào trong vài frame.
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

SEED_1 = "# Hướng dẫn\n\nDùng pytest -q cho repo này, từ khoá duy nhất quokkae2e.\n"
SEED_2 = "# Triển khai\n\nMáy chạy Docker Compose, sao lưu EBS hằng ngày, từ khoá duy nhất wombate2e.\n"

# Dữ liệu gieo của fixture (xem docstring module): tab Kiến thức đếm 3
# (2 tài liệu + 1 bài đã duyệt), tab Chờ duyệt đếm 4 (3 bài + 1 file).
APPROVED_SEED_TEXT = "Bài học đã duyệt sẵn trong cây, từ khoá approvedseed-e2e"
PENDING_APPROVE_TEXT = "Luôn chạy test trước khi báo xong"
PENDING_REJECT_TEXT = "Bài học sẽ bị từ chối"
PENDING_OTHER_TEXT = "Kiểm tra lại số liệu trước khi gửi báo cáo"
EDITED_TEXT = "Số liệu phải kiểm tra hai lần, từ khoá zebra-sua-e2e"
PENDING_FILE_REL = "Bài học/repo-x/bai-dat-tay.md"
PENDING_FILE_NAME = "bai-dat-tay.md"

SEARCH_KNOWLEDGE = "Tìm theo tên file hoặc thư mục…"
SEARCH_PENDING = "Tìm bài học hoặc file…"


def _free_port() -> int:
    """Cổng local riêng của lane (8811-8820), tránh cổng deploy chung 8801."""
    for port in range(8811, 8821):
        with socket.socket() as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _login(page, server) -> None:
    """Đăng nhập qua form thật (han + mật khẩu fixture + TOTP đồng hồ đóng băng).

    Timeout 60s cho nav (mặc định 30s): VM 1,5 CPU chia sẻ + nhiều lane
    chạy song song, canvas 3D trang Tổng quan làm renderer chậm — lần chạy
    4 rớt đúng chỗ này dù nav đã resolve visible (flake dưới tải, không
    phải lỗi trang). Đây vẫn là wait đúng (chờ điều kiện), không phải sleep.
    Cùng lý do, mọi page.goto trong file này đều dùng timeout=60_000:
    đã rớt thật ở page.goto("/knowledge") với timeout 30s mặc định khi
    load avg ~21 (chờ sự kiện "load" không kịp, không phải lỗi trang).
    """
    page.goto(server["url"] + "/", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=60_000)


def _settle(page) -> None:
    page.evaluate("window.__kiteQuietFrames = 0")
    page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)


def _open_knowledge(page, server) -> None:
    page.goto(server["url"] + "/knowledge", timeout=60_000)
    page.wait_for_url(f"{server['url']}/knowledge")
    _settle(page)


def _pill_count(page, tab_id: str) -> str:
    return page.locator(f"#{tab_id} .kn-pill-count").inner_text(timeout=10_000).strip()


def _assert_two_tabs(page, *, active: str, knowledge: int, pending: int) -> None:
    """Đúng 2 pill tab: role/aria-selected/aria-controls/panel + số đếm thật."""
    assert page.locator(".kn-pill-tabs").count() == 1
    assert page.get_by_role("tab").count() == 2
    knowledge_tab = page.locator("#kn-tab-knowledge")
    pending_tab = page.locator("#kn-tab-pending")
    assert knowledge_tab.get_attribute("aria-selected") == (
        "true" if active == "knowledge" else "false")
    assert pending_tab.get_attribute("aria-selected") == (
        "true" if active == "pending" else "false")
    assert knowledge_tab.get_attribute("aria-controls") == "kn-tabpanel"
    assert pending_tab.get_attribute("aria-controls") == "kn-tabpanel"
    panel = page.locator('[role="tabpanel"]')
    assert panel.count() == 1
    assert panel.get_attribute("aria-labelledby") == (
        "kn-tab-knowledge" if active == "knowledge" else "kn-tab-pending")
    assert _pill_count(page, "kn-tab-knowledge") == str(knowledge), (
        f"pill Kiến thức đếm {_pill_count(page, 'kn-tab-knowledge')}, muốn {knowledge}")
    assert _pill_count(page, "kn-tab-pending") == str(pending), (
        f"pill Chờ duyệt đếm {_pill_count(page, 'kn-tab-pending')}, muốn {pending}")


def _row(tree, text: str):
    """Hàng cây/hàng chờ duyệt theo nhãn đúng nguyên văn (span tên hàng)."""
    return tree.get_by_text(text, exact=True)


def _assert_row_visible(tree, text: str) -> None:
    # Hàng trong thư mục/nhóm đang đóng không được render, nên "hiển thị"
    # ở đây đồng nghĩa thư mục cha đang mở — đúng điều cần khóa.
    _row(tree, text).wait_for(state="visible", timeout=15_000)


def _assert_row_absent(tree, text: str) -> None:
    assert _row(tree, text).count() == 0, f"hàng {text!r} lẽ ra không hiện"


def _selected_row_text(page) -> str:
    selected = page.locator(".kn-row--selected")
    assert selected.count() == 1, f"có {selected.count()} hàng đang chọn, muốn đúng 1"
    return selected.inner_text(timeout=10_000)


def _search(page, placeholder: str, text: str) -> None:
    page.get_by_placeholder(placeholder).fill(text)
    _settle(page)


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import knowledge as know
    from poc.kaggle_worker.web import knowledge_api as kapi
    from poc.kaggle_worker.web import knowledge_store as ks
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps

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
    # Gieo 2 tài liệu đã duyệt (2 chủ đề) trước khi mở trang.
    # ingest_document chỉ xếp file vào <state>/knowledge/<doc_id>/; tách
    # vào cây <state>/kite/ như endpoint upload làm (xem docstring module).
    for filename, seed in (("huong-dan-kien-thuc.md", SEED_1),
                           ("trien-khai-kien-thuc.md", SEED_2)):
        meta = know.ingest_document(tmp_path, filename, seed.encode())
        markdown = know.read_markdown(tmp_path, meta["doc_id"])
        kapi.split_document_to_tree(tmp_path, markdown, filename)
    from poc.kaggle_worker import memory as mem
    # Gieo 1 bài học đã duyệt sẵn trong cây Bài học (đếm vào tab Kiến thức):
    # propose rồi approve bằng đúng hàm BE của endpoint duyệt.
    kstore = ks.KnowledgeStore(store.engine)
    kstore.migrate()
    approved_seed = mem.propose_lesson(tmp_path, str(tmp_path / "repo-a"),
                                       "task-approved-seed", APPROVED_SEED_TEXT)
    approved_report = kapi.approve_lesson(tmp_path, kstore, approved_seed["id"])
    approved_file_rel = approved_report["file"]
    # Gieo 3 bài học chờ duyệt ở 2 repo (1 duyệt thường, 1 từ chối,
    # 1 ở repo khác để sửa-rồi-duyệt và khóa việc nhóm theo repo).
    pending_approve = mem.propose_lesson(tmp_path, str(tmp_path / "repo-a"), "task-1",
                                         PENDING_APPROVE_TEXT)
    pending_reject = mem.propose_lesson(tmp_path, str(tmp_path / "repo-a"), "task-2",
                                        PENDING_REJECT_TEXT)
    pending_other_repo = mem.propose_lesson(tmp_path, str(tmp_path / "repo-b"), "task-3",
                                            PENDING_OTHER_TEXT)
    # Gieo 1 file pending đặt tay trên đĩa: sync_tree đăng ký pending,
    # file hiện ở mục "File chờ duyệt" của tab Chờ duyệt, không vào cây.
    pending_file_target = kapi.tree_root(tmp_path) / PENDING_FILE_REL
    pending_file_target.parent.mkdir(parents=True, exist_ok=True)
    pending_file_target.write_text("# Bài đặt tay\n\nNội dung đặt tay, từ khoá taydat-e2e.\n",
                                   encoding="utf-8")
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=FakeGateway(),
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist)
    port = _free_port()
    # Các lane khác chạy song song cùng dải 8811-8820: cổng probe được có
    # thể bị lane khác chiếm đúng lúc uvicorn bind (Errno 98 đã gặp thật
    # ở lần chạy 3) — thử lại với cổng khác thay vì rớt cả test.
    web = None
    thread = None
    for _attempt in range(5):
        candidate = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
        candidate_thread = threading.Thread(target=candidate.run, daemon=True)
        candidate_thread.start()
        deadline = time.monotonic() + 10
        while (not candidate.started and time.monotonic() < deadline
               and candidate_thread.is_alive()):
            time.sleep(0.05)
        if candidate.started:
            web, thread = candidate, candidate_thread
            break
        port = _free_port()
    assert web is not None and web.started, "the web did not start (all port attempts failed)"
    yield {"url": f"http://localhost:{port}", "port": port,
           "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD,
           "kstore": kstore,
           "approved_seed": approved_seed, "approved_file_rel": approved_file_rel,
           "pending_approve": pending_approve, "pending_reject": pending_reject,
           "pending_other_repo": pending_other_repo,
           "pending_file_rel": PENDING_FILE_REL}
    web.should_exit = True
    thread.join(10)


def test_knowledge_page_lists_seeded_docs_and_opens_one_markdown(server, tmp_path):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            menu = page.get_by_role("navigation")
            # _login đã chờ nav hiện (60s); ở đây chỉ khẳng định còn hiện.
            # The nav link to /knowledge is present and visible, but clicking
            # it with locator.click() from the landing page (Overview) hangs
            # in Playwright's scroll-into-view step while the Overview 3D
            # office canvas saturates the renderer on this VM (verified by
            # probe: the same locator.click works in ~1s from canvas-free
            # pages, and a plain mouse click at the link's coordinates works
            # from Overview too). A real user's click needs no programmatic
            # scroll — the link is already in view — so this is a harness
            # limitation, not a page bug. Go straight to the page instead.
            # wait_for 60s thay cho is_visible() mặc định 30s: kiểm tra
            # visibility cần vòng renderer, dưới tải nặng (load avg ~15,
            # canvas 3D Tổng quan chiếm renderer) is_visible() đã timeout
            # 30s ở lần chạy 3 dù nav vừa hiện trong _login — flake
            # harness, không phải lỗi trang. Đây vẫn là wait đúng
            # (chờ điều kiện), không phải sleep.
            menu.locator('a[href="/knowledge"]').wait_for(state="visible", timeout=60_000)
            _open_knowledge(page, server)
            main = page.locator("main")
            assert main.inner_text(timeout=5_000).strip(), "/knowledge shows nothing"
            # 2 pill tab, tab Kiến thức đang mở, đếm 3 đã duyệt / 4 chờ duyệt.
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            # Cây thư mục: gốc "kite" -> 2 nhánh Kiến thức / Bài học; nút nạp file.
            tree = page.locator("aside.knowledge-tree")
            assert "kite" in tree.inner_text()
            assert "Kiến thức" in tree.inner_text()
            assert "Bài học" in tree.inner_text()
            assert "Nạp file" in main.inner_text()
            # Bài học đã duyệt sẵn nằm trong thư mục repo của nó: thư mục
            # bắt đầu đóng nên hàng file chưa hiện; mở thư mục thì thấy.
            from poc.kaggle_worker import memory as mem
            repo_key_a = mem.repo_key(str(tmp_path / "repo-a"))
            approved_name = f"{server['approved_seed']['id']}.md"
            _assert_row_visible(tree, repo_key_a)
            _assert_row_absent(tree, approved_name)
            _row(tree, repo_key_a).click()
            _settle(page)
            _assert_row_visible(tree, approved_name)
            _row(tree, approved_name).click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert "approvedseed-e2e" in main.inner_text()
            assert "đã vào rag" in main.inner_text().lower()
            # Mở chủ đề "huong-dan" (H1 đầu của file gieo sẵn, đã slug hóa):
            # file của nó hiện ra; chủ đề của file còn lại cũng liệt kê.
            _row(tree, "huong-dan").click()
            _settle(page)
            assert "huong-dan.md" in tree.inner_text()
            assert "trien-khai" in tree.inner_text()
            # Bấm 1 file .md: khung chi tiết hiện đúng nội dung Markdown của nó.
            _row(tree, "huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert "quokkae2e" in main.inner_text()
            assert "Dùng pytest -q cho repo này" in main.inner_text()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_buttons_search_edit_approve_reject_upload(server, tmp_path):
    """Bấm thử mọi nút của trang Kiến thức 2 tab trong trình duyệt thật.

    Khóa trọn luồng 2 tab: đúng 2 pill tab với số đếm thật (Kiến thức 3 =
    2 tài liệu + 1 bài đã duyệt; Chờ duyệt 4 = 3 bài + 1 file pending); tab
    Kiến thức không chứa bài chờ/file pending; tìm kiếm lọc riêng từng tab
    (cây: tên file + tên thư mục; chờ duyệt: nội dung/task_id/repo/file);
    chuyển tab giữ lựa chọn mỗi tab; duyệt bài học → sang tab Kiến thức và
    hàng file mới lộ diện trong thư mục tự mở; từ chối → ở lại
    /knowledge/pending; duyệt file pending → vào cây; sửa file rồi Hủy bỏ
    bản nháp; nạp file qua input ẩn.
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            tree = page.locator("aside.knowledge-tree")
            reader = page.locator("section.knowledge-reader")
            from poc.kaggle_worker import memory as mem
            repo_key_a = mem.repo_key(str(tmp_path / "repo-a"))
            approved_name = f"{server['approved_seed']['id']}.md"
            approve_id = server["pending_approve"]["id"]
            reject_id = server["pending_reject"]["id"]

            # --- Đúng 2 tab, tab Kiến thức mở, số đếm thật; không dialog.
            # Gốc kite đếm 3 file đã duyệt (2 tài liệu + 1 bài đã duyệt).
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            assert page.get_by_role("dialog").count() == 0
            assert tree.locator("button", has_text="kite").first.inner_text().strip().endswith("3")

            # --- Tab Kiến thức chỉ có cây đã duyệt: 2 chủ đề + thư mục
            # repo của bài đã duyệt; bài chờ duyệt và file pending không lọt.
            _assert_row_visible(tree, "huong-dan")
            _assert_row_visible(tree, "trien-khai")
            _assert_row_visible(tree, repo_key_a)
            _assert_row_absent(tree, approved_name)  # thư mục repo đang đóng
            _assert_row_absent(tree, "repo-a")
            _assert_row_absent(tree, "repo-b")
            _assert_row_absent(tree, PENDING_FILE_NAME)
            for text in (PENDING_APPROVE_TEXT, PENDING_REJECT_TEXT, PENDING_OTHER_TEXT):
                assert text not in tree.inner_text(), f"bài chờ {text!r} lọt vào tab Kiến thức"

            # --- Tìm kiếm ở cây: tên file, tên thư mục (dấu cách khớp
            # slug), thư mục repo; tìm nội dung bài chờ không ra gì ở tab này.
            _search(page, SEARCH_KNOWLEDGE, "trien")
            _assert_row_visible(tree, "trien-khai.md")
            _assert_row_absent(tree, "huong-dan.md")
            _search(page, SEARCH_KNOWLEDGE, "huong dan")
            _assert_row_visible(tree, "huong-dan")
            _assert_row_visible(tree, "huong-dan.md")
            _assert_row_absent(tree, "trien-khai.md")
            _search(page, SEARCH_KNOWLEDGE, "huong-dan")
            _assert_row_visible(tree, "huong-dan.md")
            _assert_row_absent(tree, "trien-khai.md")
            _search(page, SEARCH_KNOWLEDGE, repo_key_a)
            _assert_row_visible(tree, approved_name)
            _assert_row_absent(tree, "huong-dan.md")
            _assert_row_absent(tree, "trien-khai.md")
            _search(page, SEARCH_KNOWLEDGE, "luon chay test")
            assert "Không tìm thấy file nào khớp." in tree.inner_text()
            assert PENDING_APPROVE_TEXT not in tree.inner_text()
            _search(page, SEARCH_KNOWLEDGE, "")
            _assert_row_visible(tree, "huong-dan")
            _assert_row_visible(tree, "trien-khai")
            # Xóa tìm kiếm thì thư mục repo đóng lại như cũ (tìm kiếm mở
            # tạm, không ghi vào trạng thái mở thư mục) — tiền đề cho việc
            # khóa "duyệt xong cây tự mở" ở dưới.
            _assert_row_absent(tree, approved_name)

            # --- Tải lại: cây và số đếm vẫn đủ sau khi tải lại.
            page.get_by_role("button", name="Tải lại").click()
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            _assert_row_visible(tree, "huong-dan")
            _assert_row_visible(tree, repo_key_a)

            # --- Chỉnh sửa file → Lưu, rồi Chỉnh sửa → Hủy (bản nháp bị bỏ).
            _row(tree, "huong-dan").click()
            _settle(page)
            _row(tree, "huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert "quokkae2e" in reader.inner_text()
            assert "huong-dan.md" in _selected_row_text(page)
            page.get_by_role("button", name="Chỉnh sửa").click()
            page.locator("textarea").fill("# Hướng dẫn\n\nNội dung đã sửa, từ khoá zebra-e2e.\n")
            page.get_by_role("button", name="Lưu", exact=True).click()
            _settle(page)
            assert "zebra-e2e" in reader.inner_text()
            page.get_by_role("button", name="Chỉnh sửa").click()
            page.locator("textarea").fill("# Hướng dẫn\n\nBản nháp sẽ bị hủy.\n")
            page.get_by_role("button", name="Hủy").click()
            _settle(page)
            assert "zebra-e2e" in reader.inner_text()
            assert "Bản nháp sẽ bị hủy" not in reader.inner_text()

            # --- Bấm tab Chờ duyệt: nhóm theo repo + mục File chờ duyệt.
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=3, pending=4)
            group_a = tree.locator("button").filter(has_text="repo-a")
            group_b = tree.locator("button").filter(has_text="repo-b")
            assert group_a.count() == 1 and group_a.inner_text().strip().endswith("2")
            assert group_b.count() == 1 and group_b.inner_text().strip().endswith("1")
            # Tiêu đề nhóm mang đường dẫn đầy đủ làm tooltip phân biệt repo.
            assert group_a.get_attribute("title") == str(tmp_path / "repo-a")
            assert group_b.get_attribute("title") == str(tmp_path / "repo-b")
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)
            _assert_row_visible(tree, PENDING_REJECT_TEXT)
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            assert page.locator(".kn-pending-section").inner_text().strip() == "File chờ duyệt"
            _assert_row_visible(tree, PENDING_FILE_NAME)
            # Nhãn loại phân biệt bài học với file trên từng hàng.
            assert page.locator(".kn-row-tag", has_text="Bài học").count() == 3
            assert page.locator(".kn-row-tag", has_text="File").count() == 1
            # File đã duyệt không hiện ở tab Chờ duyệt.
            _assert_row_absent(tree, "huong-dan.md")
            _assert_row_absent(tree, approved_name)

            # --- Tìm kiếm ở tab Chờ duyệt: nội dung, task_id, nội dung
            # file, tên repo — lọc riêng tab này.
            _search(page, SEARCH_PENDING, "luon chay test")
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)
            _assert_row_absent(tree, PENDING_REJECT_TEXT)
            _assert_row_absent(tree, PENDING_OTHER_TEXT)
            _assert_row_absent(tree, PENDING_FILE_NAME)
            _search(page, SEARCH_PENDING, "task-3")
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            _assert_row_absent(tree, PENDING_APPROVE_TEXT)
            _search(page, SEARCH_PENDING, "taydat-e2e")
            _assert_row_visible(tree, PENDING_FILE_NAME)
            _assert_row_absent(tree, PENDING_APPROVE_TEXT)
            _assert_row_absent(tree, PENDING_OTHER_TEXT)
            _search(page, SEARCH_PENDING, "repo-b")
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            _assert_row_absent(tree, PENDING_APPROVE_TEXT)
            _assert_row_absent(tree, PENDING_FILE_NAME)
            _search(page, SEARCH_PENDING, "")
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)
            _assert_row_visible(tree, PENDING_FILE_NAME)

            # --- Chuyển tab qua lại giữ lựa chọn cuối của mỗi tab.
            _row(tree, PENDING_APPROVE_TEXT).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/{approve_id}")
            _settle(page)
            assert "Bài học chờ duyệt" in reader.inner_text()
            assert PENDING_APPROVE_TEXT in reader.inner_text()
            assert "Task task-1" in reader.inner_text()
            page.locator("#kn-tab-knowledge").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            assert "zebra-e2e" in reader.inner_text()
            _assert_row_visible(tree, "huong-dan.md")
            assert "huong-dan.md" in _selected_row_text(page)
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/{approve_id}")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=3, pending=4)
            assert PENDING_APPROVE_TEXT in reader.inner_text()
            assert PENDING_APPROVE_TEXT in _selected_row_text(page)

            # --- Duyệt bài học: chuyển sang tab Kiến thức, file mới lộ
            # diện trong cây (thư mục repo tự mở — test chưa từng mở tay
            # thư mục này ở tab Kiến thức) và là hàng đang chọn.
            page.get_by_role("button", name="Duyệt bài học").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=3)
            # The pill renders "Đã vào RAG" (normal case, demo .pill);
            # match case-insensitively.
            assert "đã vào rag" in reader.inner_text().lower()
            assert PENDING_APPROVE_TEXT in reader.inner_text()
            new_name = f"{approve_id}.md"
            _assert_row_visible(tree, new_name)
            assert new_name in _selected_row_text(page)
            assert PENDING_APPROVE_TEXT not in tree.inner_text()
            # Tìm theo thư mục repo giữ cả 2 file con; tìm theo tên file
            # chỉ còn file đó (file anh em bị cắt).
            _search(page, SEARCH_KNOWLEDGE, repo_key_a)
            _assert_row_visible(tree, approved_name)
            _assert_row_visible(tree, new_name)
            _search(page, SEARCH_KNOWLEDGE, approve_id)
            _assert_row_visible(tree, new_name)
            _assert_row_absent(tree, approved_name)
            _search(page, SEARCH_KNOWLEDGE, "")

            # --- Từ chối bài học: ở lại /knowledge/pending, bài biến
            # mất, bài repo khác và file pending vẫn còn.
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _row(tree, PENDING_REJECT_TEXT).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/{reject_id}")
            _settle(page)
            page.get_by_role("button", name="Từ chối", exact=True).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            assert page.url == f"{server['url']}/knowledge/pending"
            _assert_two_tabs(page, active="pending", knowledge=4, pending=2)
            _assert_row_absent(tree, PENDING_REJECT_TEXT)
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            _assert_row_visible(tree, PENDING_FILE_NAME)

            # --- Duyệt file pending: file vào cây Kiến thức, hàng file
            # lộ diện trong thư mục tự mở.
            _row(tree, PENDING_FILE_NAME).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/file/*")
            _settle(page)
            assert PENDING_FILE_NAME in reader.inner_text()
            assert "taydat-e2e" in reader.inner_text()
            assert "Chưa vào RAG — chờ duyệt" in reader.inner_text()
            page.get_by_role("button", name="Duyệt file").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=5, pending=1)
            assert "đã vào rag" in reader.inner_text().lower()
            assert "taydat-e2e" in reader.inner_text()
            _assert_row_visible(tree, PENDING_FILE_NAME)
            assert PENDING_FILE_NAME in _selected_row_text(page)

            # --- Nạp file qua input ẩn của hệ điều hành (không modal):
            # .md 2 mục → tách thành 2 file .md; trang đi tới file mới.
            upload_file = tmp_path / "nap-thu.md"
            upload_file.write_text(
                "# Nạp thử\n\nNội dung nạp thử, từ khoá upload-e2e.\n\n"
                "## Mục hai\n\nMục hai của file nạp thử.\n", encoding="utf-8")
            assert page.locator('input#fileUpload[type="file"]').count() == 1
            page.locator('input#fileUpload').set_input_files(str(upload_file))
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert page.get_by_role("dialog").count() == 0
            assert "upload-e2e" in reader.inner_text()
            _assert_two_tabs(page, active="knowledge", knowledge=7, pending=1)
            _assert_row_visible(tree, "nap-thu.md")
            _assert_row_visible(tree, "muc-hai.md")
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_two_tabs_groups_pending_by_repo_and_edited_approve_moves_lesson(server, tmp_path):
    """Khóa thiết kế 2 tab (Thuận quyết 02/12, khôi phục 30/11).

    Tab Kiến thức chỉ có cây đã duyệt; tab Chờ duyệt nhóm bài theo repo
    (repo-a: 2 bài, repo-b: 1 bài) cộng mục File chờ duyệt. Sửa nháp một
    bài rồi duyệt: file trong cây chứa bản sửa, không chứa bản gốc, hàng
    file lộ diện trong thư mục repo tự mở. Deep link bài/file pending và
    deep link file mở đúng tab với hàng đang chọn lộ diện; từ chối file
    pending thì file rời cả hai tab; phím mũi tên/Home/End chuyển tab.
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            tree = page.locator("aside.knowledge-tree")
            reader = page.locator("section.knowledge-reader")
            from poc.kaggle_worker import memory as mem
            repo_key_a = mem.repo_key(str(tmp_path / "repo-a"))
            repo_key_b = mem.repo_key(str(tmp_path / "repo-b"))
            approve_id = server["pending_approve"]["id"]
            other_id = server["pending_other_repo"]["id"]
            approved_name = f"{server['approved_seed']['id']}.md"

            # --- Tab Kiến thức: chỉ cây đã duyệt; repo-b chưa có file
            # đã duyệt nên thư mục của nó không có trong cây.
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            _assert_row_visible(tree, repo_key_a)
            _assert_row_absent(tree, repo_key_b)
            _assert_row_absent(tree, PENDING_FILE_NAME)
            for text in (PENDING_APPROVE_TEXT, PENDING_REJECT_TEXT, PENDING_OTHER_TEXT):
                assert text not in tree.inner_text(), f"bài chờ {text!r} lọt vào tab Kiến thức"

            # --- Tab Chờ duyệt: nhóm theo repo + mục File chờ duyệt;
            # nhóm đóng/mở được bằng cách bấm hàng thư mục.
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=3, pending=4)
            assert tree.locator("button").filter(has_text="repo-a").inner_text().strip().endswith("2")
            assert tree.locator("button").filter(has_text="repo-b").inner_text().strip().endswith("1")
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)
            _assert_row_visible(tree, PENDING_REJECT_TEXT)
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            assert page.locator(".kn-pending-section").inner_text().strip() == "File chờ duyệt"
            _assert_row_visible(tree, PENDING_FILE_NAME)
            assert page.locator(".kn-row-tag", has_text="Bài học").count() == 3
            assert page.locator(".kn-row-tag", has_text="File").count() == 1
            _row(tree, "repo-a").click()
            _settle(page)
            _assert_row_absent(tree, PENDING_APPROVE_TEXT)
            _assert_row_absent(tree, PENDING_REJECT_TEXT)
            _assert_row_visible(tree, PENDING_OTHER_TEXT)
            _row(tree, "repo-a").click()
            _settle(page)
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)

            # --- Sửa nháp bài ở repo-b rồi duyệt: bản sửa được lưu thật,
            # duyệt ghi bản sửa vào file cây (không ghi bản gốc).
            _row(tree, PENDING_OTHER_TEXT).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/{other_id}")
            _settle(page)
            assert "Bài học chờ duyệt" in reader.inner_text()
            assert PENDING_OTHER_TEXT in reader.inner_text()
            assert "Task task-3" in reader.inner_text()
            assert str(tmp_path / "repo-b") in reader.inner_text()
            page.get_by_role("button", name="Chỉnh sửa").click()
            page.locator("textarea").fill(EDITED_TEXT)
            page.get_by_role("button", name="Lưu", exact=True).click()
            _settle(page)
            assert "zebra-sua-e2e" in reader.inner_text()
            assert "Kiểm tra lại số liệu" not in reader.inner_text()
            # Nhãn hàng trong danh sách chờ duyệt cũng là bản đã sửa.
            _assert_row_visible(tree, EDITED_TEXT)
            _assert_row_absent(tree, PENDING_OTHER_TEXT)
            page.get_by_role("button", name="Duyệt bài học").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=3)
            assert "đã vào rag" in reader.inner_text().lower()
            assert "zebra-sua-e2e" in reader.inner_text()
            assert "Kiểm tra lại số liệu" not in reader.inner_text()
            other_name = f"{other_id}.md"
            _assert_row_visible(tree, repo_key_b)
            _assert_row_visible(tree, other_name)
            assert other_name in _selected_row_text(page)
            # Nhóm repo-b biến khỏi tab Chờ duyệt; repo-a và file còn nguyên.
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_row_absent(tree, "repo-b")
            _assert_row_visible(tree, PENDING_APPROVE_TEXT)
            _assert_row_visible(tree, PENDING_REJECT_TEXT)
            _assert_row_visible(tree, PENDING_FILE_NAME)

            # --- Deep link bài chờ duyệt: tải thẳng URL mở đúng tab,
            # đúng bài, hàng đang chọn lộ diện, không báo "không có mục".
            page.goto(f"{server['url']}/knowledge/pending/{approve_id}", timeout=60_000)
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=4, pending=3)
            assert PENDING_APPROVE_TEXT in reader.inner_text()
            assert "Task task-1" in reader.inner_text()
            assert "Không có mục chờ duyệt này" not in reader.inner_text()
            assert PENDING_APPROVE_TEXT in _selected_row_text(page)

            # --- Deep link file: tải thẳng URL mở tab Kiến thức và thư
            # mục cha tự mở (trang vừa tải lại, thư mục repo mặc định đóng).
            page.goto(f"{server['url']}/knowledge/file/{quote(server['approved_file_rel'], safe='')}",
                      timeout=60_000)
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=3)
            assert "approvedseed-e2e" in reader.inner_text()
            assert "đã vào rag" in reader.inner_text().lower()
            _assert_row_visible(tree, approved_name)
            assert approved_name in _selected_row_text(page)

            # --- Deep link file pending mở đúng tab Chờ duyệt + file đó;
            # từ chối file thì file rời cả hai tab.
            page.goto(f"{server['url']}/knowledge/pending/file/{quote(server['pending_file_rel'], safe='')}",
                      timeout=60_000)
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=4, pending=3)
            assert PENDING_FILE_NAME in reader.inner_text()
            assert "taydat-e2e" in reader.inner_text()
            assert PENDING_FILE_NAME in _selected_row_text(page)
            page.get_by_role("button", name="Từ chối", exact=True).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=4, pending=2)
            _assert_row_absent(tree, PENDING_FILE_NAME)
            page.locator("#kn-tab-knowledge").click()
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=2)
            _assert_row_absent(tree, PENDING_FILE_NAME)

            # --- Bàn phím: mũi tên chuyển tab và đưa focus theo; Home/End
            # về tab đầu/cuối (mẫu ARIA tabs).
            page.locator("#kn-tab-knowledge").focus()
            page.keyboard.press("ArrowRight")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=4, pending=2)
            assert page.evaluate("document.activeElement && document.activeElement.id") == "kn-tab-pending"
            page.keyboard.press("ArrowLeft")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=2)
            assert page.evaluate("document.activeElement && document.activeElement.id") == "kn-tab-knowledge"
            page.keyboard.press("End")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=4, pending=2)
            assert page.evaluate("document.activeElement && document.activeElement.id") == "kn-tab-pending"
            page.keyboard.press("Home")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=2)
            assert page.evaluate("document.activeElement && document.activeElement.id") == "kn-tab-knowledge"
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_loads_clean_count_circles(server):
    """Trang load: HTTP 200 + React mount, 0 lỗi console/page; khớp demo §7.

    Đúng 2 pill tab (Kiến thức đang mở, đếm 3/4), không dialog khi mở
    trang; mỗi số đếm ``.kn-count`` là vòng tròn cao ~21,5px (demo
    ``.cnt``); dòng file đang chọn nền ``rgba(108,108,229,.16)``.
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            response = page.goto(server["url"] + "/knowledge", timeout=60_000)
            assert response is not None and response.status == 200, "GET /knowledge is not HTTP 200"
            page.wait_for_url(f"{server['url']}/knowledge")
            _settle(page)
            main = page.locator("main")
            assert page.locator("h1", has_text="Kiến thức").is_visible()
            assert main.inner_text(timeout=5_000).strip(), "/knowledge shows nothing"
            assert "Nạp file" in main.inner_text()
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            assert page.get_by_role("dialog").count() == 0
            assert page.locator('input#fileUpload[type="file"]').count() == 1
            # Số đếm vòng tròn: mọi .kn-count cao ~21,5px (demo §7 .cnt:
            # 11,5px/1.7 + viền 1px); rộng tối thiểu 20px (2 số giãn thành
            # pill cùng chiều cao).
            counts = page.locator(".kn-count")
            assert counts.count() >= 3, "no count circles rendered"
            for i in range(counts.count()):
                box = counts.nth(i).bounding_box()
                assert box is not None and 21 <= box["height"] <= 22 and box["width"] >= 20, (
                    f".kn-count #{i} box is {box}, want height ~21.5 / width >= 20")
            # Dòng file đang chọn nền rgba(108,108,229,.16) (demo §7, C-1).
            tree = page.locator("aside.knowledge-tree")
            _row(tree, "huong-dan").click()
            _settle(page)
            _row(tree, "huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert "quokkae2e" in main.inner_text()
            # :hover (rgba(108,108,229,.12)) beats .kn-row--selected on
            # specificity while the pointer rests on the row, so move the
            # mouse away before reading the selected background.
            page.mouse.move(10, 10)
            selected_bg = page.locator(".kn-row--selected").evaluate(
                "el => getComputedStyle(el).backgroundColor")
            assert selected_bg == "rgba(108, 108, 229, 0.16)", (
                f"selected row bg is {selected_bg}, want rgba(108,108,229,.16)")
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_mobile_390px_stacks_without_horizontal_overflow(server):
    """Smoke mobile 390px (demo §11): cây trên, trình đọc dưới, không tràn
    ngang, 2 tab bấm được, 0 lỗi."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                      device_scale_factor=2, is_mobile=True, has_touch=True)
            page = ctx.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            assert "Kiến thức" in page.locator("main").inner_text()
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            # Không tràn ngang: cả trang lẫn khung trang Kiến thức đều vừa 390px.
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                f"page overflows horizontally: scrollWidth="
                f"{page.evaluate('document.documentElement.scrollWidth')}")
            assert page.locator(".knowledge-page").evaluate(
                "el => el.scrollWidth <= el.clientWidth"), "knowledge page overflows horizontally"
            # Xếp chồng 1 cột: cây (aside) nằm hoàn toàn trên trình đọc (section).
            tree_box = page.locator("aside.knowledge-tree").bounding_box()
            reader_box = page.locator("section.knowledge-reader").bounding_box()
            assert tree_box is not None and reader_box is not None
            assert tree_box["y"] + tree_box["height"] <= reader_box["y"] + 1, (
                f"mobile is not stacked: tree={tree_box} reader={reader_box}")
            assert tree_box["width"] <= 390
            # Tab bấm được ở mobile: sang Chờ duyệt thấy nhóm repo, quay
            # lại Kiến thức thấy cây; cả hai lượt đều không tràn ngang.
            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_two_tabs(page, active="pending", knowledge=3, pending=4)
            tree = page.locator("aside.knowledge-tree")
            _assert_row_visible(tree, "repo-a")
            _assert_row_visible(tree, PENDING_FILE_NAME)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                "page overflows horizontally on the pending tab")
            page.locator("#kn-tab-knowledge").click()
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            _assert_row_visible(tree, "huong-dan")
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                "page overflows horizontally back on the knowledge tab")
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_reader_reaches_right_edge_at_wide_and_mobile(server):
    """Điểm 7 (Thuận chấm 03/12): cây + khung đọc giãn hết chiều ngang,
    không còn khoảng trống đen bên phải.

    Nguyên nhân gốc đo được: trong trang, khung đọc luôn chạm mép phải
    của .knowledge-body; khoảng dư nằm ngoài main vì .kite-main bị trần
    max-width 1360px (màn 1920 dư 352px, panel thu 64px ở 1440 dư 16px).
    Knowledge.css bỏ trần riêng cho trang này (.kite-main:has(.knowledge-page)).
    Test khóa: ở 1920px và 390px, trạng thái chưa chọn file (tab Kiến
    thức + tab Chờ duyệt) và đã chọn file, mép phải khung đọc trùng mép
    phải vùng nội dung của main (sai số <= 2px) và cách mép phải viewport
    đúng padding phải của main.
    """
    from playwright.sync_api import sync_playwright

    measure_js = """() => {
      const main = document.querySelector('.kite-main')
      const body = document.querySelector('.knowledge-body')
      const reader = document.querySelector('.knowledge-reader')
      const tree = document.querySelector('.knowledge-tree')
      const mr = main.getBoundingClientRect()
      const mcs = getComputedStyle(main)
      const contentRight = mr.right - parseFloat(mcs.paddingRight)
      const rr = reader.getBoundingClientRect()
      const br = body.getBoundingClientRect()
      const tr = tree.getBoundingClientRect()
      return {
        maxWidth: mcs.maxWidth,
        paddingRight: parseFloat(mcs.paddingRight),
        gapToContentRight: contentRight - rr.right,
        gapToBodyRight: br.right - rr.right,
        gapToViewportRight: window.innerWidth - rr.right,
        treeLeftGap: tr.left - br.left,
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
      }
    }"""

    def assert_full_width(page, state):
        m = page.evaluate(measure_js)
        assert m["maxWidth"] == "none", f"{state}: main still capped: {m}"
        assert abs(m["gapToBodyRight"]) <= 2, f"{state}: reader does not fill body: {m}"
        assert abs(m["gapToContentRight"]) <= 2, f"{state}: reader does not reach content right edge: {m}"
        assert abs(m["gapToViewportRight"] - m["paddingRight"]) <= 2, (
            f"{state}: empty space right of reader beyond main padding: {m}")
        assert abs(m["treeLeftGap"]) <= 2, f"{state}: tree not flush left: {m}"
        assert m["scrollWidth"] <= m["innerWidth"], f"{state}: horizontal overflow: {m}"

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            # Desktop rộng 1920: nơi trần 1360px cũ để lại 352px đen.
            ctx = browser.new_context(viewport={"width": 1920, "height": 1080})
            page = ctx.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            assert page.locator(".knowledge-empty-reader").is_visible()
            assert_full_width(page, "1920 knowledge no-selection")
            # Đã chọn file: mở thư mục chủ đề rồi bấm file của nó.
            tree = page.locator("aside.knowledge-tree")
            _row(tree, "huong-dan").click()
            _settle(page)
            _row(tree, "huong-dan.md").click()
            page.wait_for_selector(".knowledge-reader-head", timeout=60_000)
            _settle(page)
            assert_full_width(page, "1920 knowledge file-selected")
            # Tab Chờ duyệt chưa chọn mục.
            page.goto(server["url"] + "/knowledge/pending", timeout=60_000)
            _settle(page)
            assert page.locator(".knowledge-empty-reader").is_visible()
            assert_full_width(page, "1920 pending no-selection")

            # Mobile 390 (cùng context, đổi viewport): xếp dọc, khung đọc
            # vẫn chạm mép phải vùng nội dung.
            page.set_viewport_size({"width": 390, "height": 844})
            _open_knowledge(page, server)
            assert page.locator(".knowledge-empty-reader").is_visible()
            assert_full_width(page, "390 knowledge no-selection")
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_upload_button_opens_os_file_chooser(server, tmp_path):
    """Bấm "Nạp file" mở hộp chọn file của hệ điều hành (demo §7).

    Khác test nạp file ở ``test_knowledge_page_buttons_search_edit_approve_reject_upload``
    (set file thẳng vào input ẩn): test này bấm đúng nút "Nạp file" như người
    dùng thật và bắt sự kiện file chooser của trình duyệt — khóa hành vi
    "không mở modal trong trang, kích hoạt <input type=file> ẩn". Nạp xong
    trang đi tới file mới ở tab Kiến thức, không có dialog nào mở.
    """
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            main = page.locator("main")
            upload_file = tmp_path / "nap-qua-nut.md"
            upload_file.write_text(
                "# Nạp qua nút\n\nNội dung nạp qua nút Nạp file, từ khoá chooser-e2e.\n",
                encoding="utf-8")
            with page.expect_file_chooser(timeout=10_000) as chooser_info:
                page.get_by_role("button", name="Nạp file").click()
            chooser_info.value.set_files(str(upload_file))
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert page.get_by_role("dialog").count() == 0
            assert "chooser-e2e" in main.inner_text()
            _assert_two_tabs(page, active="knowledge", knowledge=4, pending=4)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_reader_shows_breadcrumbs_and_rag_pill(server):
    """Trình đọc file đã duyệt (demo §7.4): breadcrumb + chip "Đã vào RAG" + nút "Chỉnh sửa"."""
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            main = page.locator("main")
            tree = page.locator("aside.knowledge-tree")
            _row(tree, "huong-dan").click()
            _settle(page)
            _row(tree, "huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            assert "quokkae2e" in main.inner_text()
            reader = main.locator("section.knowledge-reader")
            assert "kite" in reader.inner_text()
            assert "Kiến thức" in reader.inner_text()
            assert "huong-dan" in reader.inner_text()
            # The pill renders "Đã vào RAG" (normal case, demo .pill);
            # match case-insensitively (same as the approve test).
            assert "đã vào rag" in reader.inner_text().lower()
            assert page.get_by_role("button", name="Chỉnh sửa").is_visible()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_expired_lesson_reapproves_from_pending_tab(server, tmp_path):
    """k1-fix: bài hết hạn hiện ở tab Chờ duyệt với nhãn riêng, duyệt lại về cây.

    Bài học đã duyệt bị lùi mốc duyệt (approved_at) quá TTL 180 ngày: rời
    cây Kiến thức, hiện ở tab Chờ duyệt với nhãn "Hết hạn — duyệt lại"
    (phân biệt với bài chờ mới), bấm "Duyệt lại" thì về cây. Kèm hai điểm
    FE nhỏ: số đếm gốc "kite" theo kết quả lọc khi tìm kiếm (L4) và hàng
    cây focus bằng bàn phím có outline 2px màu nhấn (L5).
    """
    from playwright.sync_api import sync_playwright
    from sqlalchemy import text as sql_text

    from poc.kaggle_worker.web import knowledge_store as ks

    errors: list[str] = []
    with sync_playwright() as playwright:
        own = os.environ.get("KITE_PAGES_BROWSER")
        browser = playwright.chromium.launch(**({"executable_path": own, "args": ["--no-sandbox"]} if own else {}))
        try:
            page = browser.new_page()
            page.add_init_script(SETTLE_SCRIPT)
            page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
            page.on("console", lambda message: message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append(f"{page.url}: console: {message.text}"))
            _login(page, server)
            _open_knowledge(page, server)
            tree = page.locator("aside.knowledge-tree")
            reader = page.locator("section.knowledge-reader")
            approved_name = f"{server['approved_seed']['id']}.md"
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)

            # L5: Tab tới một hàng cây — outline focus-visible 2px #6c6ce5.
            focused_row = False
            for _ in range(40):
                page.keyboard.press("Tab")
                focused_row = page.evaluate(
                    "() => document.activeElement?.classList.contains('kn-row') ?? false")
                if focused_row:
                    break
            assert focused_row, "Tab không tới được hàng cây nào"
            outline = page.evaluate(
                "() => { const s = getComputedStyle(document.activeElement);"
                " return [s.outlineWidth, s.outlineStyle, s.outlineColor] }")
            assert outline == ["2px", "solid", "rgb(108, 108, 229)"], outline

            # L4: tìm đúng 1 file — số đếm gốc "kite" theo số đang hiện.
            root_count = tree.locator("button.kn-row").first.locator(".kn-count")
            assert root_count.inner_text().strip() == "3"
            _search(page, "Tìm theo tên file hoặc thư mục…", approved_name)
            _assert_row_visible(tree, approved_name)
            assert root_count.inner_text().strip() == "1", root_count.inner_text()
            _search(page, "Tìm theo tên file hoặc thư mục…", "")
            assert root_count.inner_text().strip() == "3"

            # Lùi mốc duyệt quá TTL: bài rời cây, sang tab Chờ duyệt dạng
            # hết hạn (đếm chờ duyệt tăng 1).
            old = time.time() - (ks.LESSON_TTL_DAYS + 1) * 86400
            with server["kstore"].engine.begin() as conn:
                conn.execute(sql_text(
                    "UPDATE knowledge_files SET approved_at = :t WHERE rel_path = :r"),
                    {"t": old, "r": server["approved_file_rel"]})
            page.reload(timeout=60_000)
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=2, pending=5)
            _assert_row_absent(tree, approved_name)

            page.locator("#kn-tab-pending").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending")
            _settle(page)
            _assert_row_visible(tree, approved_name)
            assert page.locator(".kn-row-tag", has_text="Hết hạn — duyệt lại").count() == 1
            # Bài chờ mới vẫn giữ nhãn File/Bài học, không mang nhãn hết hạn.
            assert page.locator(".kn-row-tag", has_text="File").count() == 1

            _row(tree, approved_name).click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/file/*")
            _settle(page)
            assert "Hết hạn — duyệt lại" in reader.inner_text()
            assert "approvedseed-e2e" in reader.inner_text()
            page.get_by_role("button", name="Duyệt lại", exact=True).click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            _settle(page)
            _assert_two_tabs(page, active="knowledge", knowledge=3, pending=4)
            assert "approvedseed-e2e" in reader.inner_text()
            assert "đã vào rag" in reader.inner_text().lower()
            _assert_row_visible(tree, approved_name)
            assert approved_name in _selected_row_text(page)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
