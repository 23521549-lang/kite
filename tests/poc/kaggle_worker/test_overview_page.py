"""Trang Tổng quan (lane TEST): những gì GET /api/overview trả về cho 4 thẻ số liệu,
khối chi theo hãng, quota GPU Kaggle, sự kiện mới và dữ liệu văn phòng 3D.

Dữ liệu mẫu thật (seed) trong thư mục tạm của pytest — không đụng DB thật/demo.
Mọi khẳng định đều theo code thật tại base b488932:

- /api/overview (poc/kaggle_worker/web/app.py, overview): gateway_up, workers
  (worker_rows), queued/running_jobs từ gateway, spend hôm nay/tháng cộng từ
  SpendLedger (ngày/tháng theo lịch UTC, không phải cửa sổ lăn), tasks counts +
  recent[:10], gpu_quota = ctx.quota() passthrough (None khi không có/khi lỗi).
- Chi theo hãng: KHÔNG có endpoint riêng — Overview.tsx cộng
  workers[].spend.month_usd theo workers[].brand; test này kiểm đầu vào của
  phép cộng đó (mỗi worker có brand + spend tháng) và tự cộng lại như FE làm.
- Quota Kaggle có HAI nguồn khác nhau, đừng lẫn: (a) ``/api/overview`` cũ
  passthrough ``ctx.quota()`` — ``doctor.gpu_quota`` đọc ``kaggle quota -v``,
  GPU còn lại TRONG TUẦN; (b) endpoint mới ``/api/overview/gpu-quota``
  (``overview_api.py``) đo ``run_s`` trong ``gateway.jsonl`` ở cửa sổ 7 ngày
  LĂN so với ``ctx.clock()``, đối chiếu với ``quota.gpu_seconds`` trong config.
  Test kiểm cả hai đúng nguồn của nó.
- Sự kiện mới: FE cắt events.slice(0, 14) từ feed WebSocket /api/ws; phía BE
  tương đương là GET /api/journal/events?limit=... (mới nhất trước) và endpoint
  mới GET /api/overview/recent-events (mặc định tối đa 14). Test kiểm cả hai.
- Văn phòng 3D: scene.ts vẽ 9 bệ với 5 worker đã tạo — 5 bàn worker + 1 bàn
  agent trưởng + 1 kệ sách kho kiến thức + 1 bàn kho công cụ + 1 hàng chờ
  (scene.ts:1-10; gateway KHÔNG có bệ, trạng thái của nó ở tab thông tin).
  Endpoint mới GET /api/overview/office trả đúng 5 thành phần đó; test kiểm
  với 5 worker thì đủ 9 bệ (5 + lead + knowledge + tool + queue).
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import FakeGateway, FakeOps, NOW, PASSWORD, SECRET, signed_in  # noqa: E402

QUOTA_DETAIL = "còn 10.00h / 30.00h, làm mới 2026-11-30"


async def fake_quota() -> dict:
    return {"kaggle-han": {"status": "ok", "detail": QUOTA_DETAIL}}


@pytest.fixture
def overview_site(tmp_path):
    """Như fixture `site` của test_web.py, thêm quota Kaggle giả + 2 worker relay."""
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05, quota=fake_quota)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    site = {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}
    # Đăng nhập ĐÚNG MỘT lần: mã TOTP đã dùng thì không dùng lại được
    # (test_web.py: login replay -> 401); TestClient giữ cookie phiên sau đó.
    site["headers"] = signed_in(site)
    headers = site["headers"]
    for body in ({"type": "openai", "id": "openrouter", "base_url": "https://openrouter.ai/api/v1",
                  "models": ["gpt=openai/gpt-5-mini"], "api_key": "sk-test-openrouter",
                  "price_in": 0.25, "price_out": 2, "daily_cap": 10, "monthly_cap": 50},
                 {"type": "openai", "id": "deepseek", "base_url": "https://api.deepseek.com/v1",
                  "models": ["chat=deepseek-chat"], "api_key": "sk-test-deepseek",
                  "price_in": 0.27, "price_out": 1.1, "daily_cap": 10, "monthly_cap": 50},
                 {"type": "openai", "id": "groq", "base_url": "https://api.groq.com/openai/v1",
                  "models": ["chat=llama-3.3-70b-versatile"], "api_key": "sk-test-groq",
                  "price_in": 0.59, "price_out": 0.79, "daily_cap": 10, "monthly_cap": 50},
                 {"type": "openai", "id": "together", "base_url": "https://api.together.xyz/v1",
                  "models": ["chat=meta-llama/Llama-3.3-70B-Instruct-Turbo"], "api_key": "sk-test-together",
                  "price_in": 0.88, "price_out": 0.88, "daily_cap": 10, "monthly_cap": 50}):
        added = client.post("/api/workers", headers=headers, json=body)
        assert added.status_code == 200, added.text
    return site


def seed_spend(site) -> list[dict]:
    """Chi mẫu: hôm nay, cùng tháng khác ngày, tháng trước (phải bị loại khỏi tháng này).

    SpendLedger dùng giờ thật (time.time), không dùng clock giả của test — nên
    mốc "hôm nay" là giờ thật lúc chạy, không phải NOW (23/11/2026).
    """
    import time

    now = time.time()
    day = 86400
    lines = [
        {"ts": now, "at": "today", "worker": "kaggle-han", "usd": 0.5},
        {"ts": now - 2 * day, "at": "same-month", "worker": "kaggle-han", "usd": 1.25},
        {"ts": now - 40 * day, "at": "prev-month", "worker": "kaggle-han", "usd": 9.99},
        {"ts": now, "at": "today", "worker": "openrouter", "usd": 2.0},
        {"ts": now - 2 * day, "at": "same-month", "worker": "deepseek", "usd": 0.75},
    ]
    journal = site["path"] / "journal"
    journal.mkdir(exist_ok=True)
    (journal / "spend.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines))
    return lines


def expected_spend(lines: list[dict], worker: str) -> dict:
    """Kỳ vọng theo đúng luật SpendLedger: ngày/tháng theo lịch UTC của giờ thật."""
    import time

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


def overview(site):
    # Phiên đã đăng nhập ở fixture; GET chỉ cần cookie phiên TestClient giữ.
    response = site["client"].get("/api/overview")
    assert response.status_code == 200, response.text
    return response.json()


def test_overview_returns_the_four_stat_values(overview_site):
    lines = seed_spend(overview_site)
    data = overview(overview_site)
    # Thẻ 1 Gateway + thẻ 2 việc chờ/chạy: lấy thẳng từ gateway giả.
    assert data["gateway_up"] is True
    assert data["queued_jobs"] == 2 and data["running_jobs"] == 1
    # Thẻ 3/4 chi hôm nay/tháng: tổng cộng từ SpendLedger (ngày/tháng lịch UTC).
    total = {"today_usd": round(sum(expected_spend(lines, w)["today_usd"] for w in
                                  ("kaggle-han", "openrouter", "deepseek", "groq", "together")), 4),
             "month_usd": round(sum(expected_spend(lines, w)["month_usd"] for w in
                                  ("kaggle-han", "openrouter", "deepseek", "groq", "together")), 4)}
    assert data["spend"] == total
    # Task: FakeOps trả 2 task LEASED + COMPLETED; recent giữ tối đa 10.
    assert data["tasks"]["counts"] == {"LEASED": 1, "COMPLETED": 1}
    assert len(data["tasks"]["recent"]) <= 10
    assert {t["task_id"] for t in data["tasks"]["recent"]} == {"chat-1", "chat-0"}


def test_overview_spend_is_today_and_calendar_month_not_rolling(overview_site):
    lines = seed_spend(overview_site)
    rows = {r["id"]: r for r in overview(overview_site)["workers"]}
    # Ngày/tháng lịch UTC: bản ghi 40 ngày trước (9.99 USD) phải bị loại khỏi
    # cả hôm nay lẫn tháng này; bản ghi 2 ngày trước chỉ vào tháng, không vào ngày.
    for worker in ("kaggle-han", "openrouter", "deepseek", "groq", "together"):
        assert rows[worker]["spend"] == expected_spend(lines, worker), worker
    assert all(r["usd"] == 9.99 for r in lines if r["at"] == "prev-month")


def test_overview_brand_spend_groups_workers_by_brand(overview_site):
    """FE cộng spend.month_usd theo brand — kiểm đầu vào + cộng lại y như FE."""
    lines = seed_spend(overview_site)
    rows = overview(overview_site)["workers"]
    assert {r["id"] for r in rows} == {"kaggle-han", "openrouter", "deepseek", "groq", "together"}
    assert all(r["brand"] and isinstance(r["spend"]["month_usd"], (int, float)) for r in rows)
    brand_totals: dict[str, float] = {}
    for row in rows:
        brand_totals[row["brand"]] = brand_totals.get(row["brand"], 0.0) + row["spend"]["month_usd"]
    # Nhãn hãng theo catalog presets (web/presets.py): Groq, Together AI.
    expected = {"Kaggle": expected_spend(lines, "kaggle-han")["month_usd"],
                "OpenRouter": expected_spend(lines, "openrouter")["month_usd"],
                "DeepSeek": expected_spend(lines, "deepseek")["month_usd"],
                "Groq": expected_spend(lines, "groq")["month_usd"],
                "Together AI": expected_spend(lines, "together")["month_usd"]}
    assert brand_totals == expected
    assert sum(brand_totals.values()) == pytest.approx(sum(expected.values()))


def test_overview_gpu_quota_is_the_weekly_kaggle_quota_passthrough(overview_site):
    data = overview(overview_site)
    assert data["gpu_quota"] == {"kaggle-han": {"status": "ok", "detail": QUOTA_DETAIL}}
    assert "10.00h / 30.00h" in data["gpu_quota"]["kaggle-han"]["detail"]


async def _failing_quota() -> dict:
    raise RuntimeError("kaggle CLI không chạy được")


def test_overview_gpu_quota_is_null_when_quota_fails_or_is_absent(overview_site):
    overview_site["ctx"].quota = _failing_quota
    assert overview(overview_site)["gpu_quota"] is None
    overview_site["ctx"].quota = None
    assert overview(overview_site)["gpu_quota"] is None


def test_overview_recent_events_are_capped_at_14_newest_first(overview_site):
    journal = overview_site["path"] / "journal"
    journal.mkdir(exist_ok=True)
    records = [{"ts": NOW + i, "event": "tick", "worker": "kaggle-han", "detail": f"sự kiện {i}"}
               for i in range(20)]
    (journal / "gateway.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    headers = overview_site["headers"]
    page = overview_site["client"].get("/api/journal/events", headers=headers,
                                       params={"file": "gateway", "limit": 14})
    assert page.status_code == 200, page.text
    got = page.json()["records"]
    assert len(got) == 14
    assert [r["detail"] for r in got] == [f"sự kiện {i}" for i in range(19, 5, -1)]
    all_records = overview_site["client"].get("/api/journal/events", headers=headers,
                                              params={"file": "gateway"}).json()["records"]
    assert len(all_records) == 20  # mặc định limit=100: không cắt khi ít hơn 14 cũng không sao


def test_overview_office_data_covers_lead_workers_gateway_and_queue(overview_site):
    """Dữ liệu văn phòng 3D: scene.ts dựng 9 bệ với 5 worker đã tạo — 5 bàn
    worker + 1 bàn agent trưởng + 1 kệ kho kiến thức + 1 bàn kho công cụ + 1
    hàng chờ (scene.ts:1-10); gateway KHÔNG có bệ. Endpoint phải trả đủ 5
    worker + gateway_up + queued để dựng các thực thể đó."""
    seed_spend(overview_site)
    data = overview(overview_site)
    assert len(data["workers"]) == 5
    for row in data["workers"]:
        assert row["id"] and row["type"] in ("kaggle", "openai", "anthropic", "runpod")
        assert "alive" in row and "spend" in row and "models" in row
    assert data["gateway_up"] is True and data["queued_jobs"] == 2
    # 5 worker + lead + knowledge + tool + queue = 9 bệ.
    assert len(data["workers"]) + 4 == 9
    scene = Path(__file__).resolve().parents[3] / "web" / "src" / "office" / "scene.ts"
    text = scene.read_text(encoding="utf-8")
    assert "nine pedestals with the five created workers" in text
    assert "new Station({ kind: 'lead'" in text            # bàn agent trưởng
    assert "new Station({ kind: 'worker'" in text          # 1 bàn mỗi worker
    assert "new Prop({ kind: 'knowledge'" in text          # kệ sách kho kiến thức
    assert "new Prop({ kind: 'tool'" in text               # bàn kho công cụ
    assert "queuePos" in text and "kind: 'queue'" in text  # hàng chờ
    assert "gateway has no pedestal" in text      # gateway không có bệ
    assert "'knowledge' | 'tool'" in text                  # Pick có cả 2 kho


# ------------------------------------------------------------------ Part B: endpoint mới
# poc/kaggle_worker/web/overview_api.py — các endpoint trang Tổng quan mới cần
# (cards, spend-by-brand, gpu-quota 7 ngày lăn, recent-events, office, summary).
# Góc kiểm khác test_overview_api.py (FakeCtx): ở đây router chạy trên
# WebContext THẬT của test_web (config + ledger + journal + gateway + clock +
# quota thật), chỉ mount độc lập trên FastAPI trần vì create_app chưa mount nó
# (xem test cuối). Auth ở đây là stub — kiểm 401 đã có ở test_overview_api.py.

from types import SimpleNamespace  # noqa: E402

from fastapi import FastAPI  # noqa: E402

from poc.kaggle_worker.web.overview_api import (  # noqa: E402
    GPU_QUOTA_WINDOW_SECONDS, create_router)


@pytest.fixture
def new_api(overview_site):
    app = FastAPI()
    app.include_router(create_router(overview_site["ctx"], lambda request: SimpleNamespace(user="han")))
    return {**overview_site, "client": TestClient(app)}


def test_new_cards_count_running_tasks_and_spend(new_api):
    lines = seed_spend(new_api)
    cards = new_api["client"].get("/api/overview/cards").json()
    # 4 thẻ: FakeOps trả LEASED 1 + COMPLETED 1 -> đang chạy 1; không có
    # scheduler store -> không có patch chờ duyệt (0, không phải None bịa).
    assert cards["running_tasks"] == 1 and cards["pending_approval"] == 0
    assert cards["spend_today_usd"] == round(
        sum(expected_spend(lines, w)["today_usd"] for w in
            ("kaggle-han", "openrouter", "deepseek", "groq", "together")), 4)
    assert cards["spend_month_usd"] == round(
        sum(expected_spend(lines, w)["month_usd"] for w in
            ("kaggle-han", "openrouter", "deepseek", "groq", "together")), 4)
    assert cards["note"] is None
    brands = new_api["client"].get("/api/overview/spend-by-brand").json()
    assert brands["note"] is None
    by_brand = {row["brand"]: row["month_usd"] for row in brands["brands"]}
    assert by_brand == {"Kaggle": expected_spend(lines, "kaggle-han")["month_usd"],
                        "OpenRouter": expected_spend(lines, "openrouter")["month_usd"],
                        "DeepSeek": expected_spend(lines, "deepseek")["month_usd"],
                        "Groq": expected_spend(lines, "groq")["month_usd"],
                        "Together AI": expected_spend(lines, "together")["month_usd"]}
    assert [row["month_usd"] for row in brands["brands"]] == sorted(
        by_brand.values(), reverse=True)  # hãng chi nhiều nhất trước
    summary = new_api["client"].get("/api/overview/summary").json()
    assert summary["gateway_up"] is True
    assert summary["cards"] == cards and summary["spend_by_brand"] == brands["brands"]


def test_new_gpu_quota_counts_only_kaggle_run_seconds_inside_7_days(new_api):
    journal = new_api["path"] / "journal"
    journal.mkdir(exist_ok=True)
    # Mốc giờ của quota là ctx.clock() = NOW (23/11/2026), không phải giờ thật.
    records = [
        {"ts": NOW - 3600, "worker": "kaggle-han", "run_s": 1200.0, "tag": "trong-cửa-sổ"},
        {"ts": NOW - 100, "worker": "kaggle-han", "run_s": 600.0, "tag": "trong-cửa-sổ"},
        {"ts": NOW - 8 * 86400, "worker": "kaggle-han", "run_s": 9999.0, "tag": "quá-7-ngày"},
        {"ts": NOW - 50, "worker": "deepseek", "run_s": 500.0, "tag": "không-phải-kaggle"},
    ]
    (journal / "gateway.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    quota = new_api["client"].get("/api/overview/gpu-quota").json()
    assert quota["window_seconds"] == GPU_QUOTA_WINDOW_SECONDS == 7 * 86400
    assert quota["used_seconds"] == 1800.0       # chỉ 1200 + 600 trong cửa sổ
    assert quota["total_seconds"] == 108000      # quota.gpu_seconds trong raw_config
    assert quota["remaining_seconds"] == 106200.0
    # Kiểm tra CLI Kaggle passthrough nguyên văn, không bị tính lại.
    assert quota["kaggle_cli"] == {"kaggle-han": {"status": "ok", "detail": QUOTA_DETAIL}}
    assert quota["note"] is None


def test_new_recent_events_and_office_nine_pedestals(new_api):
    journal = new_api["path"] / "journal"
    journal.mkdir(exist_ok=True)
    (journal / "gateway.jsonl").write_text("".join(
        json.dumps({"ts": NOW + i, "at": "x", "tag": f"sự kiện {i}", "worker": "kaggle-han",
                    "outcome": "ok", "run_s": 10.0}) + "\n" for i in range(20)))
    doc_dir = new_api["path"] / "knowledge" / "doc-1"
    doc_dir.mkdir(parents=True)
    (doc_dir / "meta.json").write_text(json.dumps(
        {"doc_id": "doc-1", "status": "ready", "converted_at": "2026-11-29T00:00:00"}))
    connect_dir = new_api["path"] / "connect"
    connect_dir.mkdir(exist_ok=True)  # wave tích hợp: create_app đã mount
    # connect_api nên ConnectStore đã tạo sẵn thư mục này lúc build router.
    (connect_dir / "tools.json").write_text(json.dumps(
        {"mcp": [{"id": "m1", "name": "MCP một"}], "skills": [], "platforms": [{"id": "github"}]}))
    chat_dir = new_api["path"] / "chat"
    chat_dir.mkdir()
    (chat_dir / "opencode.json").write_text('{"model": "kite/qwen"}\n', encoding="utf-8")
    new_api["ctx"].chat_dir = chat_dir
    events = new_api["client"].get("/api/overview/recent-events").json()["events"]
    assert len(events) == 14
    assert [e["tag"] for e in events] == [f"sự kiện {i}" for i in range(19, 5, -1)]
    office = new_api["client"].get("/api/overview/office").json()
    assert len(office["workers"]) == 5
    assert office["lead_agent"]["chat_ready"] is True
    assert office["lead_agent"]["busy_tasks"] == 1  # 1 task LEASED của FakeOps
    assert office["knowledge"] == {"documents": 1, "by_status": {"ready": 1}}
    assert office["tools"] == {"mcp": 1, "skills": 0, "platforms": 1}
    assert office["queue"] == {"queued_jobs": 2, "running_jobs": 1, "gateway_up": True}
    # 9 bệ: 5 worker + lead + knowledge + tool + queue.
    pedestals = len(office["workers"]) + 4
    assert pedestals == 9
    assert all("current_task" in row for row in office["workers"])


def test_new_endpoints_served_by_the_real_app(overview_site):
    """Tripwire đã qua: wave tích hợp đã mount overview_api router vào create_app
    (trước /{path:path} catch-all) nên các endpoint mới trả 200 trên app thật."""
    response = overview_site["client"].get("/api/overview/summary")
    assert response.status_code == 200, response.text
    assert set(response.json()) >= {"cards", "spend_by_brand", "gpu_quota", "recent_events", "office"}


def test_spend_today_source_locks_both_places_to_giam_sat():
    """Khóa nguồn Việc 7 (Thuận duyệt 02/12/2026): "Chi hôm nay" -> /giam-sat
    ở CẢ 2 chỗ bấm được trên trang Tổng quan, và không chỗ nào khác mang
    nhãn này trỏ đi trang khác.

    Chạy không cần trình duyệt (bổ cho e2e ở test_overview_page_e2e.py,
    vốn chỉ chạy khi KITE_WEB_PAGES=1): đọc thẳng Overview.tsx + quét
    toàn bộ web/src. Điều hướng ở đây là onClick -> go(...) chứ không
    phải href, nên khóa theo đích go() gắn với từng chỗ mang nhãn.
    Thêm một chỗ "Chi hôm nay" thứ ba, đổi đích một trong hai chỗ, hay
    đổi nhãn i18n mà e2e dựa vào — test này đỏ.
    """
    import re

    root = Path(__file__).resolve().parents[3]
    overview = (root / "web/src/pages/Overview.tsx").read_text(encoding="utf-8")
    key = "overview.stat.spend-today"

    # Đúng 2 chỗ dùng khóa nhãn này trong Overview.tsx.
    assert overview.count(f"t('{key}')") == 2, (
        "muốn đúng 2 chỗ 'Chi hôm nay' (thẻ số liệu + dòng Thông tin)"
    )

    # Chỗ 1 — thẻ số liệu: onClick cùng câu lệnh phải tới /giam-sat.
    stat = re.search(
        r"<Stat label=\{t\('overview\.stat\.spend-today'\)\}.*?"
        r"onClick=\{\(\) => go\('([^']+)'\)\}",
        overview,
        re.S,
    )
    assert stat is not None, "không tìm thấy thẻ số liệu 'Chi hôm nay'"
    assert stat.group(1) == "/giam-sat", (
        f"thẻ 'Chi hôm nay' trỏ {stat.group(1)!r}, phải là '/giam-sat'"
    )

    # Chỗ 2 — dòng Thông tin: Group bao quanh <Text> nhãn; onClick và
    # onKeyDown (Enter/Space) gần nhất phía trước nhãn phải cùng tới
    # /giam-sat (chuột và bàn phím không được lệch đích).
    text_at = overview.index(f"<Text size=\"sm\">{{t('{key}')}}</Text>")
    before = overview[:text_at]
    clicks = re.findall(r"onClick=\{\(\) => go\('([^']+)'\)\}", before)
    keydowns = re.findall(r"activateOnKey\(e, \(\) => go\('([^']+)'\)\)", before)
    assert clicks and clicks[-1] == "/giam-sat", (
        f"dòng Thông tin 'Chi hôm nay' bấm chuột trỏ {clicks[-1:]!r}, "
        "phải là '/giam-sat'"
    )
    assert keydowns and keydowns[-1] == "/giam-sat", (
        f"dòng Thông tin 'Chi hôm nay' Enter/Space trỏ {keydowns[-1:]!r}, "
        "phải là '/giam-sat'"
    )

    # Không chỗ nào khác trong web/src mang nhãn chi hôm nay (cả hai cách
    # viết khóa: overview.stat.spend-today và overview.stat-spend-today).
    for path in sorted((root / "web/src").rglob("*.tsx")):
        hits = path.read_text(encoding="utf-8").count("spend-today")
        if path.name == "Overview.tsx":
            assert hits == 2, f"Overview.tsx có {hits} chỗ spend-today, muốn 2"
        else:
            assert hits == 0, (
                f"{path.relative_to(root)} có chỗ 'Chi hôm nay' chưa khóa đích"
            )
    for path in sorted((root / "web/src").rglob("*.ts")):
        if "i18n" in path.parts:
            continue
        assert "spend-today" not in path.read_text(encoding="utf-8"), (
            f"{path.relative_to(root)} nhắc spend-today ngoài i18n/Overview"
        )

    # Nhãn hai ngôn ngữ mà e2e bấm theo chữ dựa vào.
    vi = (root / "web/src/i18n/vi.ts").read_text(encoding="utf-8")
    en = (root / "web/src/i18n/en.ts").read_text(encoding="utf-8")
    assert re.search(r'"overview\.stat\.spend-today": "Chi hôm nay"', vi)
    assert re.search(r'"overview\.stat\.spend-today": "Spent today"', en)

    # Đích phải là route thật (trang Giám sát), không phải chuỗi chết.
    app = (root / "web/src/App.tsx").read_text(encoding="utf-8")
    assert "giam-sat" in app, "route /giam-sat không còn trong App.tsx"
