"""E2E tối thiểu trang Kiến thức trong trình duyệt thật.

Theo đúng hạ tầng sẵn có của repo (``test_web_pages.py``): chỉ chạy khi
``KITE_WEB_PAGES=1`` (job web-pages của CI build trang + cài Chromium trước),
phục vụ ``web/dist`` đã build bằng uvicorn trên cổng local, đăng nhập qua form
thật rồi mở tab Kiến thức.

TRANG THẬT LÀM GÌ (theo ``web/src/pages/Knowledge.tsx`` hiện tại): khung cây
có 2 pill tab ở đầu — "Kiến thức" hiện cây gốc ``"kite"`` với 2 nhánh
``Kiến thức theo chủ đề`` / ``Bài học theo repo`` (chỉ bài đã duyệt);
"Chờ duyệt" hiện cây chờ duyệt riêng (chỉ bài chưa duyệt, gom theo repo)
kèm số lượng thật trên tab. Tài liệu nằm dưới ``Kiến thức`` theo chủ đề =
H1 đầu tiên của file, đã slug hóa (vd ``# Hướng dẫn`` -> chủ đề
``"huong-dan"``); bấm một file ``.md`` thì khung chi tiết hiện nội dung
Markdown đã chuyển đổi. Duyệt một bài trong tab Chờ duyệt thì bài biến
khỏi cây chờ duyệt và xuất hiện trong cây Kiến thức dưới đúng repo của nó.
Test này assert đúng hành vi đó: thấy gốc ``kite`` -> 2 nhánh, mở chủ đề
``huong-dan``, bấm 1 file ``.md`` thì thấy nội dung của nó, không lỗi JavaScript.

Gieo dữ liệu theo đúng flow upload thật (``knowledge_api.create_router``):
``ingest_document`` chỉ xếp file vào ``<state>/knowledge/<doc_id>/``; phải
``split_document_to_tree`` nữa thì file mới vào cây ``<state>/kite/`` mà
trang đọc (endpoint ``GET /api/knowledge-tree`` tự sync từ đĩa).

Chạy: ``cd web && npm ci && npm run build`` trước, rồi
``KITE_WEB_PAGES=1 python -m pytest tests/poc/kaggle_worker/test_knowledge_page_e2e.py -q``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import threading
import time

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
    window.__kiteQuietFrames = running === 0 ? window.__kiteQuietFrames + 1 : 0
    return window.__kiteQuietFrames >= 5
  }
})()"""

SEED_1 = "# Hướng dẫn\n\nDùng pytest -q cho repo này, từ khoá duy nhất quokkae2e.\n"
SEED_2 = "# Triển khai\n\nMáy chạy Docker Compose, sao lưu EBS hằng ngày, từ khoá duy nhất wombate2e.\n"


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import knowledge as know
    from poc.kaggle_worker.web import knowledge_api as kapi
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
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    # Gieo 2 tài liệu trước khi mở trang: trang phải liệt kê cả hai.
    # ingest_document chỉ xếp file vào <state>/knowledge/<doc_id>/; tách
    # vào cây <state>/kite/ như endpoint upload làm (xem docstring module).
    for filename, seed in (("huong-dan-kien-thuc.md", SEED_1),
                           ("trien-khai-kien-thuc.md", SEED_2)):
        meta = know.ingest_document(tmp_path, filename, seed.encode())
        markdown = know.read_markdown(tmp_path, meta["doc_id"])
        kapi.split_document_to_tree(tmp_path, markdown, filename)
    # Gieo 2 bài học chờ duyệt (1 để duyệt, 1 để từ chối) cho test nút bấm,
    # cộng 1 bài ở repo khác để khóa việc cây chờ duyệt gom theo repo.
    from poc.kaggle_worker import memory as mem
    pending_approve = mem.propose_lesson(tmp_path, str(tmp_path / "repo-a"), "task-1",
                                         "Luôn chạy test trước khi báo xong")
    pending_reject = mem.propose_lesson(tmp_path, str(tmp_path / "repo-a"), "task-2",
                                        "Bài học sẽ bị từ chối")
    pending_other_repo = mem.propose_lesson(tmp_path, str(tmp_path / "repo-b"), "task-3",
                                            "Kiểm tra lại số liệu trước khi gửi báo cáo")
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(), gateway=FakeGateway(),
                     clock=lambda: NOW, events_every=0.05, secure_cookies=False, dist=dist)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    web = uvicorn.Server(uvicorn.Config(create_app(ctx), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), "the web did not start"
        time.sleep(0.05)
    yield {"url": f"http://localhost:{port}", "code": sec.totp_code(SECRET, int(NOW // 30)), "password": PASSWORD,
           "pending_approve": pending_approve, "pending_reject": pending_reject,
           "pending_other_repo": pending_other_repo}
    web.should_exit = True
    thread.join(10)


def test_knowledge_page_lists_seeded_docs_and_opens_one_markdown(server):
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
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            menu = page.get_by_role("navigation")
            menu.wait_for()
            # The nav link to /knowledge is present and visible, but clicking
            # it with locator.click() from the landing page (Overview) hangs
            # in Playwright's scroll-into-view step while the Overview 3D
            # office canvas saturates the renderer on this VM (verified by
            # probe: the same locator.click works in ~1s from canvas-free
            # pages, and a plain mouse click at the link's coordinates works
            # from Overview too). A real user's click needs no programmatic
            # scroll — the link is already in view — so this is a harness
            # limitation, not a page bug. Go straight to the page instead.
            assert menu.locator('a[href="/knowledge"]').is_visible(), "nav has no /knowledge link"
            page.goto(server["url"] + "/knowledge")
            page.wait_for_url(f"{server['url']}/knowledge")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            main = page.locator("main")
            assert main.inner_text(timeout=5_000).strip(), "/knowledge shows nothing"
            # Cây thư mục: gốc "kite" -> 2 nhánh Kiến thức / Bài học; nút nạp file.
            tree = page.locator("aside")
            assert "kite" in tree.inner_text()
            assert "Kiến thức" in tree.inner_text()
            assert "Bài học" in tree.inner_text()
            assert "Nạp file" in main.inner_text()
            # Mở chủ đề "huong-dan" (H1 đầu của file gieo sẵn, đã slug hóa):
            # file của nó hiện ra; chủ đề của file còn lại cũng liệt kê.
            tree.get_by_text("huong-dan", exact=True).click()
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            assert "huong-dan.md" in tree.inner_text()
            assert "trien-khai" in tree.inner_text()
            # Bấm 1 file .md: khung chi tiết hiện đúng nội dung Markdown của nó.
            tree.get_by_text("huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            page.evaluate("window.__kiteQuietFrames = 0")
            page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)
            assert "quokkae2e" in main.inner_text()
            assert "Dùng pytest -q cho repo này" in main.inner_text()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_buttons_search_edit_approve_reject_upload(server, tmp_path):
    """Bấm thử mọi nút của trang Kiến thức trong trình duyệt thật.

    Tìm kiếm theo từng tab (tên file trong tab Kiến thức, không dấu trên bài
    chờ duyệt trong tab Chờ duyệt), Tải lại, Chỉnh sửa → Lưu / Hủy, Duyệt /
    Từ chối bài chờ duyệt, Nạp file qua hộp thoại (file .md 2 mục → tách
    thành 2 file .md). Dữ liệu gieo sẵn: 2 tài liệu + 3 bài chờ duyệt
    (2 ở repo-a, 1 ở repo-b; xem fixture ``server``).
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
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for()
            page.goto(server["url"] + "/knowledge")
            page.wait_for_url(f"{server['url']}/knowledge")

            def settle() -> None:
                page.evaluate("window.__kiteQuietFrames = 0")
                page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)

            settle()
            main = page.locator("main")
            tree = page.locator("aside")

            # --- Tìm kiếm: lọc theo tên file trong tab Kiến thức, rồi tìm
            # không dấu trên bài chờ duyệt trong tab Chờ duyệt (tìm theo
            # từng tab: tài liệu không hiện trong tab chờ duyệt và ngược lại).
            tabs = page.locator(".knowledge-tree-tabs")
            search = page.get_by_placeholder("Tìm theo tên file…")
            search.fill("trien")
            settle()
            assert "trien-khai.md" in tree.inner_text()
            assert "huong-dan.md" not in tree.inner_text()
            # Clear the query before switching tabs: the search box is
            # shared, and "trien" matches no pending lesson.
            search.fill("")
            settle()
            # The SegmentedControl radio inputs are 0x0 (opacity 0): click
            # their labels, not the inputs. The badge count is the real
            # pending-list length (2 repo-a + 1 repo-b = 3).
            assert "Chờ duyệt 3" in tabs.inner_text()
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            assert tabs.locator('input[value="pending"]').is_checked()
            assert "repo-a" in tree.inner_text() and "repo-b" in tree.inner_text()
            assert "Luôn chạy test trước khi báo xong" in tree.inner_text()
            assert "huong-dan.md" not in tree.inner_text()
            search = page.get_by_placeholder("Tìm bài chờ duyệt…")
            search.fill("luon chay test")
            settle()
            assert "Luôn chạy test trước khi báo xong" in tree.inner_text()
            assert "Bài học sẽ bị từ chối" not in tree.inner_text()
            assert "Kiểm tra lại số liệu" not in tree.inner_text()
            assert "huong-dan.md" not in tree.inner_text()
            search.fill("")
            settle()
            # Sau khi xóa tìm kiếm, cả hai nhóm repo đều hiện lại.
            assert "repo-a" in tree.inner_text()
            assert "repo-b" in tree.inner_text()

            # --- Tải lại: cây vẫn đủ sau khi tải lại; tab giữ nguyên.
            page.get_by_role("button", name="Tải lại").click()
            settle()
            assert "repo-a" in tree.inner_text()
            assert "repo-b" in tree.inner_text()
            tabs.locator("label", has_text="Kiến thức").click()
            settle()
            assert tabs.locator('input[value="knowledge"]').is_checked()
            assert "huong-dan" in tree.inner_text()
            assert "trien-khai" in tree.inner_text()

            # --- Chỉnh sửa → Lưu, rồi Chỉnh sửa → Hủy (bản nháp bị bỏ).
            tree.get_by_text("huong-dan", exact=True).click()
            settle()
            tree.get_by_text("huong-dan.md").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            settle()
            assert "quokkae2e" in main.inner_text()
            page.get_by_role("button", name="Chỉnh sửa").click()
            page.locator("textarea").fill("# Hướng dẫn\n\nNội dung đã sửa, từ khoá zebra-e2e.\n")
            page.get_by_role("button", name="Lưu", exact=True).click()
            settle()
            assert "zebra-e2e" in main.inner_text()
            page.get_by_role("button", name="Chỉnh sửa").click()
            page.locator("textarea").fill("# Hướng dẫn\n\nBản nháp sẽ bị hủy.\n")
            page.get_by_role("button", name="Hủy").click()
            settle()
            assert "zebra-e2e" in main.inner_text()
            assert "Bản nháp sẽ bị hủy" not in main.inner_text()

            # --- Duyệt bài chờ duyệt trong tab Chờ duyệt: bài biến khỏi cây
            # chờ duyệt, hiện trong cây Kiến thức dưới đúng repo của nó, và
            # khung đọc hiện "Đã vào RAG".
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            assert tabs.locator('input[value="pending"]').is_checked()
            tree.get_by_text("Luôn chạy test trước khi báo xong").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/*")
            settle()
            assert "Bài học chờ duyệt" in main.inner_text()
            page.get_by_role("button", name="Duyệt bài học").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            settle()
            # The pill is a Mantine Badge: it renders upper-cased ("ĐÃ VÀO
            # RAG"), so match case-insensitively.
            assert "đã vào rag" in main.inner_text().lower()
            assert "Luôn chạy test trước khi báo xong" in main.inner_text()
            # Approving switches the tree back to the Kiến thức tab, where
            # the lesson is now a file under Bài học/<repo_key>/<id>.md;
            # the pending badge drops from 3 to 2.
            assert tabs.locator('input[value="knowledge"]').is_checked()
            assert "Chờ duyệt 2" in tabs.inner_text()
            from poc.kaggle_worker import memory as mem
            repo_key_a = mem.repo_key(str(tmp_path / "repo-a"))
            tree.get_by_text(repo_key_a, exact=True).click()
            settle()
            assert f"{server['pending_approve']['id']}.md" in tree.inner_text()

            # --- Từ chối bài chờ duyệt còn lại: nó biến khỏi cây chờ duyệt,
            # bài ở repo khác vẫn còn.
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            tree.get_by_text("Bài học sẽ bị từ chối").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/*")
            settle()
            page.get_by_role("button", name="Từ chối", exact=True).click()
            page.wait_for_url(f"{server['url']}/knowledge")
            settle()
            assert "Bài học sẽ bị từ chối" not in tree.inner_text()
            assert "Kiểm tra lại số liệu trước khi gửi báo cáo" in tree.inner_text()
            assert "Chờ duyệt 1" in tabs.inner_text()

            # --- Nạp file qua hộp thoại: .md 2 mục → tách thành 2 file .md.
            upload_file = tmp_path / "nap-thu.md"
            upload_file.write_text(
                "# Nạp thử\n\nNội dung nạp thử, từ khoá upload-e2e.\n\n"
                "## Mục hai\n\nMục hai của file nạp thử.\n", encoding="utf-8")
            page.get_by_role("button", name="Nạp file").first.click()
            dialog = page.get_by_role("dialog")
            dialog.wait_for()
            dialog.locator('input[type="file"]').set_input_files(str(upload_file))
            dialog.get_by_role("button", name="Nạp file").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            settle()
            assert "upload-e2e" in main.inner_text()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_knowledge_page_pending_tab_groups_by_repo_and_approve_moves_lesson(server, tmp_path):
    """Khóa thiết kế mới (lane K, WAVE 3.5): 2 pill tab bấm qua bấm lại.

    Tab Kiến thức (mặc định): cây gốc "kite", bài chờ duyệt KHÔNG hiện.
    Tab Chờ duyệt: cây riêng gom theo repo (repo-a: 2 bài, repo-b: 1 bài),
    badge đếm thật = 3, tài liệu không hiện. Bấm lại Kiến thức thì về cây
    kiến thức. Duyệt bài ở repo-b trong tab Chờ duyệt: bài biến khỏi cây
    chờ duyệt (cả nhóm repo-b biến mất), xuất hiện trong cây Kiến thức
    dưới đúng repo của nó, tab tự chuyển về Kiến thức, badge còn 2.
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
            page.goto(server["url"] + "/")
            page.locator('input[autocomplete="username"]').fill("han")
            page.locator('input[autocomplete="current-password"]').fill(server["password"])
            page.locator('input[inputmode="numeric"]').first.click()
            page.keyboard.type(server["code"])
            page.keyboard.press("Enter")
            page.get_by_role("navigation").wait_for()
            page.goto(server["url"] + "/knowledge")
            page.wait_for_url(f"{server['url']}/knowledge")

            def settle() -> None:
                page.evaluate("window.__kiteQuietFrames = 0")
                page.wait_for_function("() => window.__kiteSettled()", polling="raf", timeout=15_000)

            settle()
            main = page.locator("main")
            tree = page.locator("aside")
            tabs = page.locator(".knowledge-tree-tabs")

            # --- Mặc định là tab Kiến thức: cây kite, không thấy bài chờ duyệt.
            assert tabs.locator('input[value="knowledge"]').is_checked()
            assert "Chờ duyệt 3" in tabs.inner_text()
            assert "kite" in tree.inner_text()
            assert "Luôn chạy test trước khi báo xong" not in tree.inner_text()
            assert "Kiểm tra lại số liệu trước khi gửi báo cáo" not in tree.inner_text()

            # --- Tab Chờ duyệt: cây riêng gom theo repo, không có tài liệu.
            # (Radio input của SegmentedControl là 0x0: bấm label của nó.)
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            assert tabs.locator('input[value="pending"]').is_checked()
            assert "repo-a" in tree.inner_text()
            assert "repo-b" in tree.inner_text()
            assert "Luôn chạy test trước khi báo xong" in tree.inner_text()
            assert "Bài học sẽ bị từ chối" in tree.inner_text()
            assert "Kiểm tra lại số liệu trước khi gửi báo cáo" in tree.inner_text()
            assert "huong-dan.md" not in tree.inner_text()

            # --- Bấm lại Kiến thức: về cây kiến thức, bài chờ duyệt biến mất.
            tabs.locator("label", has_text="Kiến thức").click()
            settle()
            assert tabs.locator('input[value="knowledge"]').is_checked()
            assert "huong-dan" in tree.inner_text()
            assert "Luôn chạy test trước khi báo xong" not in tree.inner_text()

            # --- Duyệt bài ở repo-b trong tab Chờ duyệt.
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            tree.get_by_text("Kiểm tra lại số liệu trước khi gửi báo cáo").click()
            page.wait_for_url(f"{server['url']}/knowledge/pending/*")
            settle()
            assert "Bài học chờ duyệt" in main.inner_text()
            page.get_by_role("button", name="Duyệt bài học").click()
            page.wait_for_url(f"{server['url']}/knowledge/file/*")
            settle()
            # Tab tự chuyển về Kiến thức; bài thành file dưới Bài học/<repo-b-…>.
            assert tabs.locator('input[value="knowledge"]').is_checked()
            assert "Chờ duyệt 2" in tabs.inner_text()
            from poc.kaggle_worker import memory as mem
            repo_key_b = mem.repo_key(str(tmp_path / "repo-b"))
            tree.get_by_text(repo_key_b, exact=True).click()
            settle()
            assert f"{server['pending_other_repo']['id']}.md" in tree.inner_text()

            # --- Quay lại tab Chờ duyệt: bài đã duyệt biến mất, cả nhóm
            # repo-b cũng biến mất; 2 bài repo-a vẫn còn.
            tabs.locator("label", has_text="Chờ duyệt").click()
            settle()
            assert "Kiểm tra lại số liệu trước khi gửi báo cáo" not in tree.inner_text()
            assert "repo-b" not in tree.inner_text()
            assert "Luôn chạy test trước khi báo xong" in tree.inner_text()
            assert "Bài học sẽ bị từ chối" in tree.inner_text()
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
