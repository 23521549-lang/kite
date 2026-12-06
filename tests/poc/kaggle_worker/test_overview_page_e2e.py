"""E2E cho trang Tổng quan, trong trình duyệt thật (Playwright).

Chạy khi được yêu cầu: KITE_WEB_PAGES=1 (giống test_web_pages.py; CI's
web-pages job build trang và cài Chromium của Playwright trước).
KITE_PAGES_BROWSER=/path/to/chrome dùng trình duyệt riêng thay vì của Playwright.

Chuẩn: demo-catalog.md §1 + gap-table.md §1 + lanes/tong-quan-vis.md
(lane FE đã sửa 1.1/1.2/1.4–1.9). Back end là bản giả của test_web.py
(không Kite, không gateway thật), chạy bằng uvicorn trên cổng local trong
dải 8811-8820 — dữ liệu mẫu trong thư mục tạm, không đụng DB thật/demo.
Số liệu seed theo đúng mẫu lane VIS đã kiểm bằng mắt, cộng thêm FIX-1/FIX-2
của lane syn (01/12/2026): seed neo theo đầu tháng UTC hiện tại (không đỏ
vào mùng 1–2) + 1 dòng $5,00 của worker đã xóa khỏi config ("Đã xóa" ở khối
hãng). Số kỳ vọng tính động từ seed — ngày thường hôm nay $6,84 / tháng
$25,74 (OpenRouter $12,30 · DeepSeek $8,44 · Đã xóa $5,00); mùng 1 hai dòng
cũ rơi vào hôm nay nên hôm nay cũng $25,74. Quota Kaggle 8,5/30 giờ.

Phạm vi:
- load: 4 thẻ số liệu đúng nhãn + đúng số thật, khối Chi theo hãng
  (thanh tím + Tổng), Quota GPU Kaggle (thanh + ghi chú), khung Văn phòng
  (3D/2D), Đang làm / Task gần đây / Sự kiện mới, 0 lỗi console/page.
- click: 7 đích demo lane VIS đã đo + 2 thẻ số liệu còn lại.
- "Chi hôm nay" -> /giam-sat ở cả 2 chỗ (thẻ + dòng Thông tin; Thuận duyệt
  02/12/2026, Việc 7): bấm chuột thật, Enter/Space, chạm mobile, và bản EN
  ("Spent today") bấm chuột thật cả 2 chỗ. Khóa nguồn (không cần trình
  duyệt) ở test_overview_page.py::test_spend_today_source_locks_both_places_to_giam_sat.
- events: 4 sự kiện ghi vào journal sau khi trang mở phải hiện live,
  đủ 3 màu chấm (xanh/vàng/đỏ).
- mobile 390px: xếp chồng 1 cột, thẻ số liệu 2 cột, không tràn ngang.

Lỗi console trước đăng nhập (401 /api/overview — có sẵn, lane VIS đã ghi)
không tính: danh sách lỗi được reset ngay sau khi đăng nhập xong.
"""

from __future__ import annotations

import datetime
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

# 2 worker relay giả (secret giả sk-test-*, chỉ dùng trong thư mục tạm).
# Cùng body test_overview_page.py dùng qua POST /api/workers; ở đây ghi qua
# add_worker (đường production) trước khi server chạy.
RELAY_WORKERS = (
    {
        "type": "openai",
        "id": "openrouter",
        "base_url": "https://openrouter.ai/api/v1",
        "models": ["gpt=openai/gpt-5-mini"],
        "api_key": "sk-test-openrouter-fake",
        "price_in": 0.25,
        "price_out": 2,
        "daily_cap": 10,
        "monthly_cap": 50,
    },
    {
        "type": "openai",
        "id": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "models": ["chat=deepseek-chat"],
        "api_key": "sk-test-deepseek-fake",
        "price_in": 0.27,
        "price_out": 1.1,
        "daily_cap": 10,
        "monthly_cap": 50,
    },
)


def _seed_spend_lines() -> list[dict]:
    """Chi mẫu theo giờ thật (SpendLedger dùng time.time, không dùng NOW).

    Neo theo đầu tháng UTC hiện tại (FIX-1, syn 01/12/2026): seed cũ dùng
    ``now - 2 ngày`` mù cho cả 2 dòng $10,46/$8,44 — chạy vào mùng 1–2 thì
    2 dòng rơi sang tháng trước, deepseek hết tháng này nên khối hãng chỉ
    còn 1 thanh (đỏ e2e đúng assert :337, đã kiểm 3 lần ở rev). Hai dòng cũ
    neo vào ngày gần nhất trong tháng này mà không phải hôm nay; chỉ mùng 1
    mới bất khả kháng rơi vào hôm nay (tháng này chưa có "hôm qua") — kỳ
    vọng tính động từ seed (``expected_spend``) nên test vẫn đúng cả mùng 1.

    Dòng cuối: worker đã xóa khỏi config (không có trong RELAY_WORKERS) —
    chi cũ vẫn trong ledger, endpoint spend-by-brand gom vào "Đã xóa"
    (FIX-2; kiểm bằng mắt qua khối hãng ở test 1).
    """
    now = time.time()
    day = 86400
    now_utc = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    if now_utc.day >= 3:
        older = now - 2 * day
    elif now_utc.day == 2:
        older = now - 1 * day
    else:  # mùng 1: tháng này chưa có ngày nào khác hôm nay
        older = now - 3600
    return [
        {"ts": now, "worker": "openrouter", "usd": 1.84},
        {"ts": older, "worker": "openrouter", "usd": 10.46},
        {"ts": older, "worker": "deepseek", "usd": 8.44},
        {"ts": now, "worker": "worker-da-xoa", "usd": 5.00},
    ]


def expected_spend(lines: list[dict], worker: str) -> dict:
    """Kỳ vọng theo đúng luật SpendLedger: ngày/tháng theo lịch UTC của giờ thật."""
    now = datetime.datetime.fromtimestamp(time.time(), datetime.timezone.utc)
    today = month = 0.0
    for record in lines:
        if record["worker"] != worker:
            continue
        at = datetime.datetime.fromtimestamp(record["ts"], datetime.timezone.utc)
        if (at.year, at.month, at.day) == (now.year, now.month, now.day):
            today += record["usd"]
        if (at.year, at.month) == (now.year, now.month):
            month += record["usd"]
    return {"today_usd": round(today, 4), "month_usd": round(month, 4)}


def vi_money(value: float) -> str:
    """Tiền kiểu demo: 20.74 -> "$20,74" (Overview.tsx: money)."""
    return f"${value:.2f}".replace(".", ",")


@pytest.fixture
def server(tmp_path):
    import uvicorn

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url
    from poc.kaggle_worker.web.workers import add_worker
    from tests.poc.kaggle_worker.test_launcher import raw_config
    from tests.poc.kaggle_worker.test_web import (
        NOW,
        PASSWORD,
        SECRET,
        FakeGateway,
        FakeOps,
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
    for body in RELAY_WORKERS:
        add_worker(config_path, body, sealer=sealer)
    journal = tmp_path / "journal"
    journal.mkdir(exist_ok=True)
    spend_lines = _seed_spend_lines()
    (journal / "spend.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in spend_lines)
    )
    # Quota Kaggle: mốc giờ là ctx.clock() = NOW (23/11/2026), 30600s = 8,5 giờ
    # trong cửa sổ 7 ngày lăn; quota trong raw_config là 108000s = 30 giờ.
    (journal / "gateway.jsonl").write_text(
        json.dumps(
            {
                "ts": NOW - 3600,
                "worker": "kaggle-han",
                "run_s": 30600.0,
                "tag": "quota-seed",
            }
        )
        + "\n"
    )
    # Plain http on localhost: the session cookie without the Secure flag (its name changes with it).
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
    # Nhiều lane chạy e2e song song cùng tranh dải 8811-8820: probe-bind rồi
    # thả ra có thể bị lane khác cướp mất trước khi uvicorn bind (đã gặp
    # Errno 98 ở 8813) — thử từng cổng, cổng nào bind thua thì sang cổng sau.
    port = web = thread = None
    for candidate in range(8811, 8821):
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
                break  # bind thua lane khác — thử cổng sau
            time.sleep(0.05)
        if port is not None:
            break
        if candidate_thread.is_alive():
            # Vẫn đang khởi động (VM chậm) — giữ cổng này, đợi tiếp ở dưới.
            web, thread, port = candidate_web, candidate_thread, candidate
            break
    assert port is not None, "no free port in 8811-8820"
    deadline = time.monotonic() + 30
    while not web.started:
        assert time.monotonic() < deadline and thread.is_alive(), (
            "the web did not start"
        )
        time.sleep(0.05)
    print(f"[e2e] overview server on http://127.0.0.1:{port}")
    yield {
        "url": f"http://127.0.0.1:{port}",
        "port": port,
        "code": sec.totp_code(SECRET, int(NOW // 30)),
        "password": PASSWORD,
        "journal": journal,
        "spend_lines": spend_lines,
    }
    web.should_exit = True
    thread.join(10)


def _launch(playwright):
    own = os.environ.get("KITE_PAGES_BROWSER") or CHROME
    return playwright.chromium.launch(executable_path=own, args=["--no-sandbox"])


def _collect(page, errors):
    page.on("pageerror", lambda error: errors.append(f"{page.url}: {error}"))
    page.on(
        "console",
        lambda message: (
            message.type == "error"
            and not message.text.startswith("Failed to load resource")
            and errors.append(f"{page.url}: console: {message.text}")
        ),
    )


def _login(page, server):
    # goto chờ "load" mặc định kẹt >30s dưới tải nặng (load VM ~32, nhiều
    # lane song song): chỉ chờ response commit, các locator sau (fill) tự
    # chờ phần tử sẵn sàng — wait đúng, không sleep. Ngân sách mặc định
    # 30s của locator cũng không đủ dưới tải đó (lượt spend-today 02/12:
    # navigation sau đăng nhập quá 30s ở viewport mobile) — nâng mặc định
    # của trang lên 60s như các ngân sách khác trong file này.
    page.set_default_timeout(60_000)
    page.goto(server["url"] + "/", wait_until="commit", timeout=60_000)
    page.locator('input[autocomplete="username"]').fill("han")
    page.locator('input[autocomplete="current-password"]').fill(server["password"])
    page.locator('input[inputmode="numeric"]').first.click()
    page.keyboard.type(server["code"])
    page.keyboard.press("Enter")
    page.get_by_role("navigation").wait_for(timeout=60_000)


def _open_overview(page, server, timeout=60_000):
    page.goto(server["url"] + "/", wait_until="commit", timeout=timeout)
    # Đợi React mount rồi đợi nội dung thật: KHÔNG đợi fetch yên như
    # test_web_pages.py — dưới tải nặng (nhiều lane chạy song song), poll
    # 10s + trả lời 5-7s khiến fetch gần như không bao giờ yên trong 20s
    # (đo thật bằng probe: batch poll 7s/lượt, quietFrames kẹt ở 0).
    page.locator("main").wait_for(timeout=timeout)
    page.wait_for_function(
        "() => [...document.querySelectorAll('main .ov-stat-value')]"
        "  .filter(el => el.textContent.trim() !== '').length === 4",
        polling=500,
        timeout=timeout,
    )
    return page.locator("main")


def _js_click(locator, timeout=60_000):
    # Click thường của Playwright treo ("waiting for element to be stable")
    # do poll 10s làm mới DOM + vòng lặp 3D chiếm main thread (lane VIS §5.3);
    # JS click vẫn kích hoạt đúng handler React. Timeout mặc định 30s của
    # locator.evaluate KHÔNG đủ dưới tải nặng: 2 lần chạy liên tiếp đều kẹt
    # ở đích thứ 2 ("Chi tháng này") trong wait_for_selector dù element đã
    # visible — main thread bị đói CPU (load ~12, nhiều lane pytest + Chrome
    # song song trên VM 1.5 CPU), không phải lỗi sản phẩm (lane VIS đã bấm
    # thật 7/7 bằng cùng cách này). Dùng wait đúng với ngân sách 60s thay vì
    # sleep cố định; không hạ chuẩn, không bỏ đích nào.
    locator.evaluate("el => el.click()", timeout=timeout)


def _main_text(main, timeout=30_000):
    # inner_text mặc định 5s kẹt dưới tải nặng: phải tính layout/text trên main
    # thread trong khi vòng lặp 3D + poll 10s chiếm thread (lần chạy full 2:
    # cả 4 sự kiện đã hiện live, chỉ bước đọc text sau đó timeout 5s) — dùng
    # wait đúng với ngân sách 30s thay vì sleep cố định.
    return main.inner_text(timeout=timeout)


def _expected_totals(server):
    # Tổng hôm nay/tháng cộng MỌI dòng ledger (kể cả worker đã xóa — sổ chi
    # tổng cộng mọi worker, không chỉ worker còn trong config).
    lines = server["spend_lines"]
    workers = {record["worker"] for record in lines}
    today = round(sum(expected_spend(lines, w)["today_usd"] for w in workers), 4)
    month = round(sum(expected_spend(lines, w)["month_usd"] for w in workers), 4)
    brands = {
        "OpenRouter": expected_spend(lines, "openrouter")["month_usd"],
        "DeepSeek": expected_spend(lines, "deepseek")["month_usd"],
    }
    deleted = expected_spend(lines, "worker-da-xoa")["month_usd"]
    return today, month, brands, deleted


def test_overview_opens_with_four_stats_brand_spend_and_office(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    today, month, brands, deleted = _expected_totals(server)
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            _collect(page, errors)
            _login(page, server)
            errors.clear()  # 401 /api/overview trước đăng nhập: có sẵn, không phải do trang này
            main = _open_overview(page, server)
            text = _main_text(main)
            # 4 thẻ số liệu: đúng nhãn demo + đúng số thật (FakeOps: 1 LEASED đang
            # chạy; scan chờ duyệt ra 0 patch).
            assert main.locator(".ov-stat-label").all_text_contents() == [
                "Task đang chạy",
                "Task chờ duyệt",
                "Chi hôm nay",
                "Chi tháng này",
            ]
            assert main.locator(".ov-stat-value").all_text_contents() == [
                "1",
                "0",
                vi_money(today),
                vi_money(month),
            ]
            assert (
                "tính đến" in text
                and f"tháng {datetime.datetime.now().month}/{datetime.datetime.now().year}"
                in text
            )
            # Khối chi theo hãng: thanh tím + số tiền từng hãng + dòng Tổng.
            # 3 thanh: OpenRouter, DeepSeek và "Đã xóa" (chi $5,00 của worker
            # đã xóa khỏi config — FE đọc endpoint spend-by-brand, FIX-2).
            assert "Chi theo hãng tháng này" in text, text[:2000]
            fills = main.locator(".ov-brand-fill")
            assert fills.count() == 3, (
                f"chỉ hãng chi > 0 mới hiện thanh, got {fills.count()}"
            )
            assert "100%" in (fills.first.get_attribute("style") or "")
            for brand, total in brands.items():
                assert brand in text and vi_money(total) in text, text[:2000]
            assert "Đã xóa" in text and vi_money(deleted) in text, text[:2000]
            total_row = main.locator(".ov-brand-total").inner_text()
            assert "Tổng" in total_row and vi_money(month) in total_row, total_row
            # Quota GPU Kaggle: thanh tiến độ + ghi chú (8,5/30 giờ, còn 21,5 giờ).
            assert "Quota GPU Kaggle" in text, text[:2000]
            assert "đã dùng 8,5 / 30,0 giờ" in text and "còn 21,5 giờ" in text, text[
                :2000
            ]
            assert "Tính theo 7 ngày gần nhất" in text
            quota_fill = (
                main.locator(".ov-quota-fill").first.get_attribute("style") or ""
            )
            assert "28.33" in quota_fill, quota_fill
            # Khung văn phòng 3D/2D + các khối còn lại.
            assert "Văn phòng Kite" in text, text[:2000]
            assert "3D" in text and "2D" in text, text[:2000]
            assert (
                "Đang làm" in text
                and "chat-1 — sửa lỗi" in text
                and "đang chạy" in text
            ), text[:2000]
            assert (
                "Task gần đây" in text and "chat-0 — cũ" in text and "xong" in text
            ), text[:2000]
            assert "Sự kiện mới" in text and "Thông tin" in text, text[:2000]
            # Bấm thẻ "Chi hôm nay" trong lưới 4 thẻ số liệu (nhãn này còn xuất
            # hiện 1 lần nữa ở tab thông tin bên cạnh văn phòng, nên phải
            # khoanh vùng vào lưới thẻ chứ không bấm theo chữ toàn trang).
            stats = page.locator("main .mantine-SimpleGrid-root").first
            _js_click(stats.get_by_text("Chi hôm nay", exact=True))
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


# 7 đích demo lane VIS đã đo bằng bấm thật (lanes/tong-quan-vis.md §3)
# + 2 thẻ số liệu Task (OV-01(b), loop-fix 01/12: -> /tasks, không phải /chat).
CLICK_TARGETS = [
    ("stat", "Chi hôm nay", "/giam-sat"),
    ("stat", "Chi tháng này", "/workers"),
    ("link", "Mở Chat ›", "/chat"),
    ("link", "Chi tiết ›", "/workers"),
    ("link", "Giám sát ›", "/giam-sat"),
    ("row", "Đang làm", "/chat"),
    ("link", "Mở Worker ›", "/workers"),
    ("stat", "Task đang chạy", "/tasks"),
    ("stat", "Task chờ duyệt", "/tasks"),
]


def test_overview_click_targets_match_demo(server):
    from playwright.sync_api import sync_playwright

    errors: list[tuple[str, str]] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            page.on("pageerror", lambda error: errors.append((page.url, f"{error}")))
            page.on(
                "console",
                lambda message: (
                    message.type == "error"
                    and not message.text.startswith("Failed to load resource")
                    and errors.append((page.url, f"console: {message.text}"))
                ),
            )
            _login(page, server)
            errors.clear()
            _open_overview(page, server)
            # N11 (loop-fix 01/12): khối Văn phòng có link "Mở Worker ›"
            # riêng, ngoài link cùng chữ ở khối Quota — tổng 2 trong main.
            assert (
                page.locator("main").get_by_text("Mở Worker ›", exact=True).count()
                == 2
            ), "khối Văn phòng thiếu link 'Mở Worker ›' riêng (N11)"
            stats = page.locator("main .mantine-SimpleGrid-root").first
            for kind, label, dest in CLICK_TARGETS:
                _open_overview(page, server)
                if kind == "stat":
                    target = stats.get_by_text(label, exact=True)
                elif kind == "link":
                    target = page.get_by_text(label, exact=True).first
                else:  # hàng đầu tiên của khối "Đang làm" (hàng .ov-row đầu trang)
                    target = page.locator("main .ov-row").first
                _js_click(target)
                page.wait_for_url(f"{server['url']}{dest}", timeout=30_000)
            # /chat có FAIL baseline đã biết ở test_web_pages.py (tích hợp,
            # không thuộc trang này): chỉ fail khi lỗi ở trang khác /chat.
            bad = [f"{url}: {msg}" for url, msg in errors if "/chat" not in url]
            chat_only = [f"{url}: {msg}" for url, msg in errors if "/chat" in url]
            if chat_only:
                print(
                    "[e2e] errors seen only while on /chat (known baseline, not failed):"
                )
                print("\n".join(chat_only))
            assert not bad, "\n".join(bad)
        finally:
            browser.close()


def test_overview_events_arrive_live_with_coloured_dots(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    # JournalTail chỉ đẩy dòng mới sau khi WS nối: ghi sự kiện SAU khi trang mở.
    new_events = [
        {
            "ts": 1795400000.0,
            "event": "task_started",
            "worker": "openrouter",
            "tag": "runpod-qwen nhận task-821",
            "outcome": "ok",
        },
        {
            "ts": 1795400000.0,
            "event": "lesson_pending",
            "worker": "kaggle-han",
            "tag": "Bài học mới chờ duyệt",
            "outcome": "ok",
        },
        {
            "ts": 1795400000.0,
            "event": "worker_down",
            "worker": "kaggle-han",
            "tag": "kaggle-han vẫn chưa kết nối",
            "outcome": "warning",
        },
        {
            "ts": 1795400000.0,
            "event": "task_failed",
            "worker": "deepseek",
            "tag": "task-815 lỗi 2 test",
            "outcome": "error",
        },
    ]
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            main = _open_overview(page, server)
            with (server["journal"] / "gateway.jsonl").open(
                "a", encoding="utf-8"
            ) as stream:
                for record in new_events:
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
            for record in new_events:
                page.wait_for_function(
                    "(tag) => document.querySelector('main').innerText.includes(tag)",
                    arg=record["tag"],
                    polling=500,
                    timeout=30_000,
                )
            text = _main_text(main)
            for record in new_events:
                assert record["tag"] in text, text[:2000]
            # Giờ HH:MM ở cột phải mỗi hàng sự kiện.
            assert re.search(r"\d{2}:\d{2}", text), text[:2000]
            # Chấm màu theo heuristic Overview.tsx: xanh ok, vàng "chờ duyệt"/
            # warning, đỏ error — phải đủ cả 3 màu trên trang.
            colors = page.evaluate(
                "() => [...document.querySelectorAll('main .ov-dot')]"
                "  .map(el => getComputedStyle(el).backgroundColor)"
            )
            assert "rgb(63, 185, 124)" in colors, colors  # #3fb97c xanh
            assert "rgb(224, 166, 62)" in colors, colors  # #e0a63e vàng
            assert "rgb(224, 82, 82)" in colors, colors  # #e05252 đỏ
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_overview_mobile_390px_stacks_without_horizontal_overflow(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
            )
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            main = _open_overview(page, server)
            text = _main_text(main)
            for label in (
                "Task đang chạy",
                "Task chờ duyệt",
                "Chi hôm nay",
                "Chi tháng này",
                "Chi theo hãng tháng này",
                "Quota GPU Kaggle",
                "Đang làm",
                "Task gần đây",
                "Sự kiện mới",
            ):
                assert label in text, f"thiếu khối trên mobile: {label}\n{text[:1500]}"
            # Không tràn ngang: chiều rộng cuộn của tài liệu không vượt viewport.
            assert page.evaluate("document.documentElement.scrollWidth") <= 390
            # Thẻ số liệu thành lưới 2 cột: 2 thẻ đầu cùng hàng, thẻ 3 xuống hàng.
            boxes = [
                b
                for b in (
                    card.bounding_box() for card in main.locator(".ov-stat").all()
                )
                if b
            ]
            assert len(boxes) == 4, f"muốn 4 thẻ số liệu, got {len(boxes)}"
            assert (
                abs(boxes[1]["y"] - boxes[0]["y"]) < 5 and boxes[1]["x"] > boxes[0]["x"]
            )
            assert boxes[2]["y"] > boxes[0]["y"] + 10
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


# Việc 7 (Thuận duyệt 02/12/2026): "Chi hôm nay" -> /giam-sat ở CẢ 2 chỗ —
# thẻ số liệu (Overview.tsx:284) và dòng khối Thông tin (:506-507). Test cũ
# mới khóa thẻ bằng JS click (test đầu + CLICK_TARGETS); các test dưới khóa
# nốt: bấm chuột thật cả 2 chỗ, Enter/Space cả 2 chỗ, chạm mobile cả 2 chỗ,
# và bản EN ("Spent today") bấm chuột thật cả 2 chỗ.


def _spend_today_stat(page, label="Chi hôm nay"):
    return page.locator("main button.ov-stat").filter(has_text=label)


def _spend_today_info_row(page, label="Chi hôm nay"):
    # Dòng Thông tin là div role="button" (Group), thẻ là <button> gốc —
    # khoanh theo thẻ div + nhãn đúng chữ thì chỉ còn đúng 1 phần tử.
    return page.locator(
        'main div[role="button"]',
        has=page.get_by_text(label, exact=True),
    )


def _wait_spend_today_places(page, label="Chi hôm nay", timeout=60_000):
    # locator.count() không tự chờ: dưới tải nặng (nhiều lane e2e song song),
    # đếm ngay sau _open_overview có thể bắt gặp trang đang vẽ lại (lượt
    # full3 02/12 đỏ ở test click). Chờ đúng điều kiện cần kiểm — đúng 2
    # nhãn, đúng 1 thẻ, đúng 1 dòng Thông tin — rồi mới trả locator; hết
    # ngân sách mà chưa đủ thì test đỏ đúng ở wait này, không đỏ thoáng qua.
    page.wait_for_function(
        """(label) => {
          const texts = [...document.querySelectorAll('main *')]
            .filter(el => el.children.length === 0 && el.textContent.trim() === label)
          const stats = [...document.querySelectorAll('main button.ov-stat')]
            .filter(el => el.textContent.includes(label))
          const rows = [...document.querySelectorAll('main div[role="button"]')]
            .filter(el => [...el.querySelectorAll('*')]
              .some(n => n.children.length === 0 && n.textContent.trim() === label))
          return texts.length === 2 && stats.length === 1 && rows.length === 1
        }""",
        arg=label,
        polling=500,
        timeout=timeout,
    )
    return _spend_today_stat(page, label), _spend_today_info_row(page, label)


def _assert_monitor_shown(page, title, timeout=30_000):
    # URL đúng chưa đủ: trang Giám sát phải hiện thật (tiêu đề trang trong
    # main, không tính nhãn nav cùng chữ ở ngoài main).
    page.wait_for_function(
        "(title) => document.querySelector('main')?.innerText.includes(title)",
        arg=title,
        polling=500,
        timeout=timeout,
    )


def _real_click(page, locator, timeout=30_000):
    # Bấm chuột thật qua CDP (mousedown/mouseup/click), khác _js_click
    # (el.click()). Ba nấc, nấc sau chỉ dùng khi nấc trước timeout:
    # 1. click thường (chờ "stable" — kẹt khi poll 10s vẽ lại DOM).
    # 2. force=True: vẫn sự kiện chuột thật tại tâm phần tử, bỏ chờ ổn định.
    # 3. chuột CDP tại tâm hộp bao: force vẫn cần main thread tính điểm
    #    bấm sau khi cuộn — dưới tải nặng (nhiều lane e2e song song + vòng
    #    lặp 3D) bước đó đã timeout 20s thật (lượt spend-today 02/12);
    #    mouse.click qua Input domain không qua vòng actionability của
    #    Playwright. Cả 3 nấc đều là chuột thật: phần tử bị che thì click
    #    trúng lớp trên, không điều hướng được, wait_for_url vẫn đỏ đúng.
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    try:
        locator.click(timeout=timeout)
        return
    except PlaywrightTimeoutError:
        pass
    try:
        locator.click(force=True, timeout=timeout)
        return
    except PlaywrightTimeoutError:
        pass
    locator.scroll_into_view_if_needed(timeout=60_000)
    box = locator.bounding_box()
    assert box, "phần tử không có hộp bao để bấm chuột thật"
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


def test_overview_spend_today_both_places_click_to_giam_sat(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            _open_overview(page, server)
            # Đúng 2 chỗ mang nhãn "Chi hôm nay" trên trang: thẻ số liệu và
            # dòng Thông tin (chờ đúng điều kiện này thay vì đếm tức thì).
            # Thêm chỗ thứ ba thì test này đỏ để review lại đích của chỗ
            # mới, không lặng lẽ bỏ sót.
            stat, info_row = _wait_spend_today_places(page)
            assert stat.count() == 1 and info_row.count() == 1
            _real_click(page, stat)
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Giám sát")
            _open_overview(page, server)
            _wait_spend_today_places(page)
            _real_click(page, _spend_today_info_row(page))
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Giám sát")
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_overview_spend_today_keyboard_enter_space_both_places(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    combos = [
        ("thẻ", _spend_today_stat, "Enter"),
        ("thẻ", _spend_today_stat, "Space"),
        ("dòng Thông tin", _spend_today_info_row, "Enter"),
        ("dòng Thông tin", _spend_today_info_row, "Space"),
    ]
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            for place, locate, key in combos:
                _open_overview(page, server)
                _wait_spend_today_places(page)
                target = locate(page)
                assert target.count() == 1, f"{place}: không đúng 1 phần tử"
                # Locator.focus chờ phần tử "stable" như click — dưới tải
                # nặng (load ~26, poll 10s vẽ lại DOM) đã timeout 20s thật
                # (lượt full2 02/12). Focus qua DOM vẫn là focus thật
                # (kiểm activeElement ngay dưới), phím bấm sau đó là phím
                # thật qua CDP nên kích hoạt gốc/React vẫn được kiểm đúng.
                target.evaluate("el => el.focus()", timeout=60_000)
                assert target.evaluate(
                    "el => document.activeElement === el"
                ), f"{place}: focus không vào được phần tử"
                page.keyboard.press(key)
                try:
                    page.wait_for_url(
                        f"{server['url']}/giam-sat", timeout=30_000
                    )
                except Exception as exc:
                    raise AssertionError(
                        f"{place} + {key} không tới /giam-sat "
                        f"(đang ở {page.url})"
                    ) from exc
                _assert_monitor_shown(page, "Giám sát")
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_overview_spend_today_mobile_tap_both_places(server):
    from playwright.sync_api import sync_playwright

    errors: list[str] = []

    def tap_center(page, locator):
        locator.scroll_into_view_if_needed(timeout=60_000)
        box = locator.bounding_box()
        assert box, "phần tử không có hộp bao để chạm trên mobile"
        page.touchscreen.tap(
            box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        )

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page(
                viewport={"width": 390, "height": 844},
                device_scale_factor=2,
                is_mobile=True,
                has_touch=True,
            )
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            _open_overview(page, server)
            stat, _ = _wait_spend_today_places(page)
            tap_center(page, stat)
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Giám sát")
            _open_overview(page, server)
            _, info_row = _wait_spend_today_places(page)
            tap_center(page, info_row)
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Giám sát")
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)


def test_overview_spend_today_en_both_places_click_to_giam_sat(server):
    # Việc 7 bản EN: nhãn là "Spent today" (en.ts, khóa overview.stat.spend-today),
    # đích vẫn /giam-sat ở cả 2 chỗ. Chuyển ngôn ngữ đúng cách người dùng
    # chuyển: setLanguage ghi localStorage 'kite-language' (i18n/index.ts)
    # rồi trang đọc lại khi tải — ở đây ghi cùng khóa đó rồi tải lại trang.
    from playwright.sync_api import sync_playwright

    errors: list[str] = []
    with sync_playwright() as playwright:
        browser = _launch(playwright)
        try:
            page = browser.new_page()
            _collect(page, errors)
            _login(page, server)
            errors.clear()
            page.evaluate(
                "() => localStorage.setItem('kite-language', 'en')"
            )
            _open_overview(page, server)
            stat, info_row = _wait_spend_today_places(page, "Spent today")
            assert stat.count() == 1 and info_row.count() == 1
            _real_click(page, stat)
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Monitor")
            _open_overview(page, server)
            _wait_spend_today_places(page, "Spent today")
            _real_click(page, _spend_today_info_row(page, "Spent today"))
            page.wait_for_url(f"{server['url']}/giam-sat", timeout=30_000)
            _assert_monitor_shown(page, "Monitor")
            assert not errors, "\n".join(errors)
        finally:
            browser.close()
    assert not errors, "\n".join(errors)
