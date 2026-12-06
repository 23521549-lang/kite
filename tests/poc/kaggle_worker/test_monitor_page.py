"""Giám sát page (UI rebuild, BE lane): GET /api/monitor-page — health per service,
the 18-edge service graph, and the merged costs/thresholds/alerts table.

Fixture pattern follows tests/poc/kaggle_worker/test_web_monitor.py (same three
providers: Kaggle pull + relay with caps + RunPod pod); the router is mounted on a
fresh app exactly as the wave integrator mounts it in ``create_app`` — this
test file never touches ``app.py``. Tests that need injected probes remove the
create_app-mounted monitor routes first (see ``_make_site``) so the probe
router instance is the one answering.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.journal import Journal  # noqa: E402
from poc.kaggle_worker.relay import SpendLedger  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.monitor_api import (  # noqa: E402
    EDGES, FE_SERVICE_IDS, NORMALIZED_STATUSES, SERVICE_IDS, PgProbe, Probes,
    _pg_query, _pg_uptime_probe, create_router, normalize_service, normalized_edges)
from tests.poc.kaggle_worker.test_web_monitor import (  # noqa: E402
    NOW, PASSWORD, SECRET, FakeGateway, FakeOps, _code, _raw)

SERVICE_IDS_SET = set(SERVICE_IDS)


def _make_site(tmp_path: Path, *, probes: Probes | None = None,
               raw: dict | None = None) -> dict:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw if raw is not None
                                     else _raw(tmp_path, relay_caps={"daily_usd": 1,
                                                                    "monthly_usd": 10})))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    gateway = FakeGateway()
    ledger_factory = lambda: SpendLedger(Journal(tmp_path / "journal").read("spend"),
                                         clock=lambda: clock["now"])
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05,
                     ledger_factory=ledger_factory)
    app = create_app(ctx)
    # Wave tích hợp đã mount monitor router thật trong create_app (không probes).
    # Fixture này cần router với probes đã tiêm, nên gỡ placeholder mount của nó
    # ra trước rồi mới chèn router probes — nếu không route thật (đăng ký trước)
    # sẽ shadow router probes và test này thấy probe thật thay vì probe đã tiêm.
    # (FastAPI 0.165 include router lười: route thật nằm trong
    # ``_IncludedRouter.original_router``, KHÔNG có trong ``app.routes`` nên
    # không lọc được theo ``path``; ``app.routes`` là property chỉ-đọc nên
    # mutate in-place, không gán lại.)
    def _is_mounted_monitor_placeholder(route):
        orig = getattr(route, "original_router", None)
        return (type(route).__name__ == "_IncludedRouter" and orig is not None
                and any(getattr(sub, "path", "") in ("/api/monitor-page", "/api/monitor/services")
                        for sub in orig.routes))

    app.routes[:] = [r for r in app.routes if not _is_mounted_monitor_placeholder(r)]
    # The mount the wave integrator adds in app.py (before the catch-all page route).
    # auth=None here: the require_session middleware still enforces a live session
    # for every /api/ route, exactly as for the other routers. Because create_app
    # already registered its /{path:path} catch-all, the test inserts this router's
    # routes ahead of it — the same order the real mount inside create_app gives.
    router = create_router(ctx, None, None, probes=probes)
    before = len(app.routes)
    app.include_router(router)
    new_routes = app.routes[before:]
    del app.routes[before:]
    catch_all = next(i for i, r in enumerate(app.routes)
                     if getattr(r, "path", "") == "/{path:path}")
    for offset, route in enumerate(new_routes):
        app.routes.insert(catch_all + offset, route)
    client = TestClient(app, base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}


@pytest.fixture
def site(tmp_path):
    return _make_site(tmp_path)


def _raw_temporal_down(tmp_path):
    """Raw config như `_raw` mặc định, nhưng Temporal trỏ tới một cổng loopback
    vừa bind rồi đóng — chắc chắn không gì nghe ở đó. Test khẳng định
    temporal == "down" nên phải tự kiểm soát đầu đo, không được dựa vào việc
    cổng 7233 tình cờ trống trên máy chạy test: server Temporal dùng chung của
    các lane khác nghe ở 7233 làm test đỏ giả (P5, 30/11/2026)."""
    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    raw["temporal"] = {"endpoint": f"127.0.0.1:{port}", "task_queue": "q"}
    return raw


def signed_in(site):
    response = site["client"].post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": _code(site["clock"])})
    assert response.status_code == 200, response.text


def _service(payload, service_id):
    return next(s for s in payload["services"] if s["id"] == service_id)


def _pg_down_probes() -> Probes:
    """Postgres không kết nối được, tất định: truy vấn pg_postmaster_start_time()
    thất bại và pg_isready dự phòng cũng không trả lời — trạng thái phải giữ
    hành vi cũ (unknown ngoài Compose, uptime null)."""
    return Probes(
        pg_uptime=lambda ctx: PgProbe(
            ok=False, error="127.0.0.1:5432/postgres: OperationalError: connection refused"),
        run=lambda cmd, t: (2, "postgres:5432 - no response"))


def _pg_up_probes() -> Probes:
    """Postgres đang chạy: truy vấn pg_postmaster_start_time() trả uptime thật."""
    return Probes(pg_uptime=lambda ctx: PgProbe(
        ok=True, uptime_seconds=3723.5, started_at="2026-12-02T02:34:12-05:00",
        latency_ms=4.2, target="127.0.0.1:5432/postgres"))


def test_unauthenticated_is_401(site):
    assert site["client"].get("/api/monitor-page").status_code == 401


def test_payload_shape(site):
    signed_in(site)
    response = site["client"].get("/api/monitor-page")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert [s["id"] for s in payload["services"]] == list(SERVICE_IDS)
    assert len(payload["edges"]) == 18
    assert len(EDGES) == 18
    for edge in payload["edges"]:
        assert edge["from"] in SERVICE_IDS_SET and edge["to"] in SERVICE_IDS_SET
        assert edge["label"] and edge["evidence"]
    # No 14-day cost series anywhere in this payload (the old chart is gone).
    assert "days" not in payload and "days" not in payload["costs"]
    assert payload["notes"]


def test_health_from_real_probes(tmp_path):
    """Gateway + web + knowledge answer; Temporal is down (endpoint trỏ tới
    cổng loopback đóng — xem `_raw_temporal_down`); Postgres không kết nối
    được (probe tiêm `_pg_down_probes`: truy vấn pg_postmaster_start_time()
    thất bại + pg_isready không trả lời) nên giữ hành vi cũ unknown ngoài
    Compose; sandbox is not configured (raw_config has no sandbox). Trường
    hợp Postgres chạy được khóa ở `test_postgres_uptime_from_pg_postmaster_start_time`."""
    # browser_missing tiêm tất định (V6-7): test này khẳng định nhánh
    # "thiếu Chromium + không worker launch.via browser" — không dựa vào
    # việc máy chạy test tình cờ có/không có Chromium thật.
    probes = Probes(
        pg_uptime=lambda ctx: PgProbe(
            ok=False, error="127.0.0.1:5432/postgres: OperationalError: connection refused"),
        run=lambda cmd, t: (2, "postgres:5432 - no response"),
        browser_missing=lambda: "Chromium của Playwright")
    site = _make_site(tmp_path, probes=probes, raw=_raw_temporal_down(tmp_path))
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    assert _service(payload, "gateway")["status"] == "ok"
    assert _service(payload, "gateway")["latency_ms"] is not None
    assert _service(payload, "gateway")["detail"].startswith("chạy; 2/2 worker sống")
    assert _service(payload, "web")["status"] == "ok"
    assert _service(payload, "web")["latency_ms"] is not None
    assert _service(payload, "temporal")["status"] == "down"
    assert _service(payload, "postgres")["status"] == "unknown"
    assert "chưa có dữ liệu thật" not in _service(payload, "postgres")["detail"]
    # Luật UI 6 (Usability L6-6): detail nói nguyên nhân bằng chữ thường —
    # không tên hàm SQL nội bộ; nguyên nhân probe thật (lỗi tiêm
    # "connection refused") vẫn nằm trong detail.
    postgres_detail = _service(payload, "postgres")["detail"]
    assert "không kết nối được Postgres từ web" in postgres_detail
    assert "truy vấn thời gian khởi động thất bại" in postgres_detail
    assert "connection refused" in postgres_detail
    assert "pg_postmaster_start_time()" not in postgres_detail
    assert _service(payload, "sandbox")["status"] == "not_configured"
    # Không worker Kaggle nào đặt launch.via browser (fixture via api):
    # trình duyệt Kite không được dùng — not_configured, không báo đỏ oan
    # vì Chromium thiếu trên máy không dùng tới nó (V6-9, như doctor).
    browser = _service(payload, "kaggle_browser")
    assert browser["status"] == "not_configured"
    assert "launch.via" in browser["detail"]
    assert _service(payload, "knowledge")["status"] == "ok"
    assert _service(payload, "knowledge")["detail"] == "0 tài liệu trong kho"
    assert _service(payload, "ntfy")["status"] == "not_configured"
    # Uptime is honestly absent everywhere here: Postgres không kết nối được,
    # các dịch vụ còn lại không có nguồn thời gian khởi động.
    for service in payload["services"]:
        assert service["uptime_ms"] is None
        assert service["uptime_note"].startswith("chưa có dữ liệu thật")


def test_worker_services_from_gateway_status(site):
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    kaggle = _service(payload, "kaggle")
    assert kaggle["status"] == "ok"
    assert "kaggle-han: sống" in kaggle["detail"]
    assert "qwen3.6" in kaggle["detail"]
    runpod = _service(payload, "runpod")
    assert runpod["status"] == "ok"
    assert "runpod: sống" in runpod["detail"]
    relay = _service(payload, "relay")
    assert relay["status"] == "down"          # openrouter is not in /status
    assert "openrouter: chưa kết nối" in relay["detail"]


def test_browser_present_but_unused_is_ok(tmp_path):
    """V6-7: Chromium có sẵn thì node Trình duyệt Kaggle là ok kể cả khi
    chưa worker nào đặt launch.via browser — chủ vẫn mở trang Trình duyệt
    bấm Save Version tay được, khả năng mở trình duyệt là sự thật hiện tại
    (deploy fresh sau sửa vòng 3: trình duyệt mở được). Chỉ khi THIẾU
    Chromium mà không ai dùng mới là not_configured (test_health_from_real_probes),
    thiếu + có worker dùng là down (test_monitor_services_detail_is_probe_cause_not_uptime_note)."""
    probes = Probes(
        pg_uptime=lambda ctx: PgProbe(ok=False, error="x"),
        run=lambda cmd, t: (2, "postgres:5432 - no response"),
        browser_missing=lambda: "")
    site = _make_site(tmp_path, probes=probes)
    signed_in(site)
    browser = _service(site["client"].get("/api/monitor-page").json(), "kaggle_browser")
    assert browser["status"] == "ok"
    assert "có Playwright và Chromium" in browser["detail"]


def test_worker_group_configured_but_disabled_says_disabled(tmp_path):
    """V6-7: worker đã cấu hình nhưng tắt hết thì detail phải nói "đang tắt"
    kèm id — trước sửa, nhóm bị lọc theo enabled nên detail nói sai nguyên
    nhân "không có worker nào được cấu hình". Nhóm chưa cấu hình worker
    nào giữ nguyên câu cũ."""
    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    for provider in raw["providers"]:
        if provider["id"] == "openrouter":
            provider["enabled"] = False
    raw["providers"] = [p for p in raw["providers"] if p["id"] != "runpod"]
    site = _make_site(tmp_path, probes=_pg_down_probes(), raw=raw)
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    relay = _service(payload, "relay")
    assert relay["status"] == "not_configured"
    assert "đã cấu hình nhưng đang tắt: openrouter" in relay["detail"]
    runpod = _service(payload, "runpod")
    assert runpod["status"] == "not_configured"
    assert runpod["detail"] == "không có worker Worker RunPod nào được cấu hình"


def test_gateway_held_worker_removed_from_config_is_named(tmp_path):
    """V6-7b: worker đã gỡ khỏi config nhưng gateway còn phục vụ (gateway chỉ
    nạp lại provider khi restart) — node Relay phải nêu worker đó sống ở
    gateway + cần restart, không nói "không có worker nào được cấu hình"
    trong khi node Gateway đếm nó vào "worker sống" (hai node mâu thuẫn
    trên cùng màn hình, gặp thật trên deploy fresh: v1-7-test)."""
    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    raw["providers"] = [p for p in raw["providers"] if p["id"] == "kaggle-han"]
    site = _make_site(tmp_path, probes=_pg_down_probes(), raw=raw)

    async def held_gateway(method, path, body):
        return {"workers": [
                    {"worker_id": "kaggle-han", "alive": True, "busy": False, "running": 0,
                     "slots": 2, "loaded_model": "qwen3.6", "version": "abc",
                     "switch": {"on": True, "auto": True}},
                    {"worker_id": "v1-7-test", "alive": True, "busy": False, "running": 0,
                     "slots": 2, "loaded_model": "v1-7-model", "version": "relay-openai",
                     "seconds_since_heartbeat": 1.2,
                     "switch": {"on": True, "auto": True}}],
                "queued_jobs": 0, "running_jobs": 0}

    site["ctx"].gateway = held_gateway
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    relay = _service(payload, "relay")
    assert relay["status"] == "ok"
    assert "v1-7-test: sống ở gateway" in relay["detail"]
    assert "restart gateway" in relay["detail"]
    gateway = _service(payload, "gateway")
    assert "2/2 worker sống" in gateway["detail"]
    assert "gateway còn giữ worker không còn bật trong config: v1-7-test" in gateway["detail"]
    assert _service(payload, "kaggle")["status"] == "ok"


def test_browser_session_state_is_measured(tmp_path):
    """V6-7b: phiên trình duyệt có nguồn đo thật (gateway
    /kite/browser/status) — detail phải nêu trạng thái phiên thật thay vì
    "chưa có dữ liệu thật"; phiên lỗi mà không mở được là down kèm lỗi."""
    cases = [
        ({"open": True, "background": False, "url": "https://www.kaggle.com/", "error": ""},
         "ok", "phiên trình duyệt đang mở tại https://www.kaggle.com/"),
        ({"open": True, "background": True, "url": "https://www.kaggle.com/", "error": ""},
         "ok", "phiên trình duyệt chạy nền"),
        ({"open": False, "background": False, "url": "", "error": ""},
         "ok", "phiên trình duyệt chưa mở"),
        ({"open": False, "background": False, "url": "", "error": "Chromium exited"},
         "down", "phiên trình duyệt lỗi: Chromium exited"),
    ]
    for i, (session, status, fragment) in enumerate(cases):
        sub = tmp_path / f"case{i}"
        sub.mkdir()
        probes = Probes(
            pg_uptime=lambda ctx: PgProbe(ok=False, error="x"),
            run=lambda cmd, t: (2, "postgres:5432 - no response"),
            browser_missing=lambda: "",
            browser_status=lambda ctx, s=session: s)
        site = _make_site(sub, probes=probes)
        signed_in(site)
        browser = _service(site["client"].get("/api/monitor-page").json(), "kaggle_browser")
        assert browser["status"] == status, (i, browser)
        assert fragment in browser["detail"], (i, browser)
        assert "chưa có dữ liệu thật" not in browser["detail"]
    assert browser["last_error"]["message"] == "Chromium exited"


def test_gateway_probe_retries_once_before_down(tmp_path):
    """V6-7b (điểm V6-7 để lại): gateway GET timeout 3s — dưới tải VM cao
    /status trả lời 3,5s nên một vòng probe timeout làm node Gateway đỏ
    "down" dù gateway sống (V6-7 gặp thật: đỏ 1 vòng, kiểm lại ngay sau
    ok 3558ms). Probe thử lại đúng 1 lần trước khi kết luận down: lỗi
    thoáng qua → ok; lỗi cả hai lần → down + last_error ghi đã thử lại."""
    site = _make_site(tmp_path, probes=_pg_down_probes())
    calls = {"n": 0}

    async def flaky_gateway(method, path, body):
        if path == "/status":
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("TimeoutError")
            return {"workers": [], "queued_jobs": 0, "running_jobs": 0}
        return {"open": False, "background": False, "url": "", "error": ""}

    site["ctx"].gateway = flaky_gateway
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    gateway = _service(payload, "gateway")
    assert gateway["status"] == "ok", gateway
    assert calls["n"] >= 2

    async def dead_gateway(method, path, body):
        raise TimeoutError("TimeoutError")

    site["ctx"].gateway = dead_gateway
    payload = site["client"].get("/api/monitor-page").json()
    gateway = _service(payload, "gateway")
    assert gateway["status"] == "down"
    assert "đã thử lại 1 lần" in gateway["last_error"]["message"]


def test_gateway_down_downgrades_gateway_and_workers(site):
    site["gateway"].down = True
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    assert _service(payload, "gateway")["status"] == "down"
    assert _service(payload, "gateway")["last_error"] is not None
    assert _service(payload, "kaggle")["status"] == "down"
    assert _service(payload, "runpod")["status"] == "down"
    assert _service(payload, "relay")["status"] == "down"
    # Costs still report (workers read not alive, spend from the ledger).
    assert len(payload["costs"]["workers"]) == 3


def test_costs_thresholds_alerts_reuse_monitor(site):
    """The merged table is monitor.py's rows; with no rules file there are no
    rules, no history, and active_count 0 — and reading the page fires nothing."""
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    costs = payload["costs"]
    assert [w["id"] for w in costs["workers"]] == ["kaggle-han", "openrouter", "runpod"]
    assert costs["workers"][0]["kaggle"]["quota_gpu_seconds"] == 108000
    assert costs["workers"][1]["relay"]["caps"] == {"daily_usd": 1, "monthly_usd": 10}
    assert costs["workers"][2]["runpod"]["price_hour"] == 0.79
    assert costs["totals"] == {"today_usd": 0.0, "month_usd": 0.0}
    alerts = payload["alerts"]
    assert alerts["rules"] == [] and alerts["history"] == []
    assert alerts["active_count"] == 0 and alerts["latest_alert"] is None
    assert alerts["ntfy_configured"] is False
    assert not (site["path"] / "monitor" / "alerts.json").exists()


def _login_headers(site):
    """Đăng nhập một lần và trả headers CSRF (signed_in ở file này không trả
    headers; đăng nhập lần hai cùng mã TOTP đông cứng bị chống dùng lại mã)."""
    response = site["client"].post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": _code(site["clock"])})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _assert_all_finite(value, path="limits"):
    if isinstance(value, float):
        assert value == value and value not in (float("inf"), float("-inf")), path
    elif isinstance(value, dict):
        for key, item in value.items():
            _assert_all_finite(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _assert_all_finite(item, f"{path}[{index}]")


def test_monitor_page_folds_system_limits_defaults(site):
    """Payload monitor-page gộp trần chi phí toàn hệ (khối system + progress
    của GET /api/settings/limits) để trang Giám sát không gọi endpoint limits
    riêng nữa (V4-8b: tập endpoint khởi tạo không được tăng). Trạng thái tươi:
    chưa đặt trần nào → system mặc định, progress khớp nguyên văn endpoint
    settings/limits (cùng một phép tính, không tính lại khác đi)."""
    headers = _login_headers(site)
    settings = site["client"].get("/api/settings/limits", headers=headers).json()
    payload = site["client"].get("/api/monitor-page", headers=headers).json()
    assert payload["limits"]["system"] == {"daily_usd": None, "monthly_usd": None,
                                           "kaggle_quota_hours": None, "warn_pct": 80.0,
                                           "corrupt": False}
    assert payload["limits"]["system"] == settings["system"]
    assert payload["limits"]["progress"] == settings["progress"]
    _assert_all_finite(payload["limits"])


def test_monitor_page_folds_system_limits_matches_settings_limits(site):
    """Đặt trần toàn hệ ở Cài đặt (PUT /api/settings/limits — route giữ nguyên)
    + chi relay 25 USD trong tháng: limits gộp trong monitor-page khớp đúng
    GET /api/settings/limits (system + progress, spend_month_pct 25% của trần
    tháng 100) — hàng "Toàn hệ thống" của bảng chi phí đọc số này thay vì
    fetch riêng."""
    headers = _login_headers(site)
    saved = site["client"].put("/api/settings/limits", headers=headers, json={
        "system": {"daily_usd": 10, "monthly_usd": 100, "warn_pct": 50}})
    assert saved.status_code == 200, saved.text
    site["ctx"].journal().write("spend", {"worker": "openrouter", "usd": 25.0, "ts": NOW})
    settings = site["client"].get("/api/settings/limits", headers=headers).json()
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    assert "NaN" not in response.text and "Infinity" not in response.text
    payload = response.json()
    assert payload["limits"]["system"] == settings["system"]
    assert payload["limits"]["system"]["daily_usd"] == 10.0
    assert payload["limits"]["system"]["monthly_usd"] == 100.0
    assert payload["limits"]["system"]["warn_pct"] == 50.0
    assert payload["limits"]["progress"] == settings["progress"]
    assert payload["limits"]["progress"]["spend_month_pct"] == 25.0
    _assert_all_finite(payload["limits"])


def test_monitor_page_limits_corrupt_file_degrades_to_defaults(site):
    """File settings-limits.json hỏng: monitor-page vẫn 200, limits đọc về
    mặc định kèm corrupt=true — đúng hành vi GET /api/settings/limits hiện
    tại (trang vẫn chạy, không 500)."""
    headers = _login_headers(site)
    (site["path"] / "settings-limits.json").write_text("{không phải json", encoding="utf-8")
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["limits"]["system"] == {"daily_usd": None, "monthly_usd": None,
                                           "kaggle_quota_hours": None, "warn_pct": 80.0,
                                           "corrupt": True}
    settings = site["client"].get("/api/settings/limits", headers=headers).json()
    assert payload["limits"]["progress"] == settings["progress"]


def test_monitor_page_limits_read_failure_degrades_not_500(site, monkeypatch):
    """Đọc limits nổ ngoài dự kiến: payload vẫn 200 với limits=null (FE suy
    ngưỡng như khi fetch limits lỗi trước đây — "—"/chưa đặt ngưỡng), 11 dịch
    vụ vẫn đủ; số không hữu hạn trong limits bị sanitize thành null thay vì
    token JSON hỏng (chuẩn A8)."""
    from poc.kaggle_worker.web import system_limits

    headers = _login_headers(site)

    def boom(ctx, config):
        raise RuntimeError("limits read exploded")

    monkeypatch.setattr(system_limits, "system_limits_view", boom)
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["limits"] is None
    assert [s["id"] for s in payload["services"]] == list(SERVICE_IDS)

    monkeypatch.setattr(system_limits, "system_limits_view", lambda ctx, config: {
        "system": {"daily_usd": float("inf"), "monthly_usd": 100.0,
                   "kaggle_quota_hours": None, "warn_pct": 80.0, "corrupt": False},
        "progress": {"spend_month_usd": float("nan"), "monthly_cap_usd": 100.0,
                     "spend_month_pct": float("inf"), "kaggle_used_hours": 0.0,
                     "kaggle_quota_hours": None, "kaggle_pct_used": None,
                     "warn_pct": 80.0, "at_warn": False}})
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    assert "NaN" not in response.text and "Infinity" not in response.text
    payload = response.json()
    assert payload["limits"]["system"]["daily_usd"] is None
    assert payload["limits"]["system"]["monthly_usd"] == 100.0
    assert payload["limits"]["progress"]["spend_month_pct"] is None
    _assert_all_finite(payload["limits"])


def test_monitor_services_endpoint_returns_11_services(tmp_path):
    """GET /api/monitor/services — the FE-facing contract: the same 11 live-probed
    services as /api/monitor-page, ALREADY NORMALIZED to the FE ``ServicesData``
    shape (``normalize_service``), plus ``edges`` — ALWAYS a list, never null
    (gap 9.7). No costs/alerts. The page must never fall back to deriveServices
    (latency "—") while the monitor router is mounted. Postgres probe tiêm
    thất bại (`_pg_down_probes`) nên uptime_seconds null ở mọi dịch vụ —
    trường hợp Postgres chạy khóa ở test uptime riêng."""
    site = _make_site(tmp_path, probes=_pg_down_probes())
    signed_in(site)
    response = site["client"].get("/api/monitor/services")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"services", "edges"}
    assert [s["id"] for s in payload["services"]] == list(FE_SERVICE_IDS)
    for service in payload["services"]:
        assert set(service) == {"id", "status", "latency_ms", "uptime_seconds",
                                "uptime_note", "last_error", "detail"}
        assert service["status"] in NORMALIZED_STATUSES
        assert service["uptime_seconds"] is None
        assert service["last_error"] is None or isinstance(service["last_error"], str)
        # V6-9: detail là nguyên nhân probe, uptime_note là trường riêng —
        # câu mẫu uptime ("chưa có dữ liệu thật: …") không nằm trong detail.
        assert "chưa có dữ liệu thật:" not in (service["detail"] or "")
        assert isinstance(service["uptime_note"], str) and service["uptime_note"]
    assert isinstance(payload["edges"], list) and len(payload["edges"]) == 18
    for edge in payload["edges"]:
        assert set(edge) == {"from", "to", "label", "evidence"}
        assert edge["from"] in FE_SERVICE_IDS and edge["to"] in FE_SERVICE_IDS
        assert edge["label"] and edge["evidence"]
    # Same services as the page (this call recorded one probe round, so the page
    # read right after it already sees stored history — see the test below):
    # same 11 services in the same order, modulo the normalization (raw id /
    # status on the page, FE id / status here).
    page = site["client"].get("/api/monitor-page").json()
    assert [("kaggle-browser" if s["id"] == "kaggle_browser" else s["id"])
            for s in page["services"]] == [s["id"] for s in payload["services"]]
    assert [{"ok": "healthy", "down": "error", "not_configured": "off"}.get(s["status"], "unknown")
            for s in page["services"]] == [s["status"] for s in payload["services"]]


def test_monitor_services_normalization_matches_monitor_page(tmp_path):
    """Normalization is exactly FE ``normalizeServices`` (``Monitor.api.ts``):
    ok -> healthy, down -> error, not_configured -> off (V6-7: trạng thái
    đã biết nguyên nhân thì badge là Tắt, không phải Chưa rõ),
    unknown -> unknown; id
    ``kaggle_browser`` -> ``kaggle-browser``; ``last_error`` object -> message
    string; ``uptime_seconds`` = raw ``uptime_ms`` / 1000 (null khi probe
    không có thời gian khởi động — ở đây Postgres tiêm thất bại nên null ở
    mọi dịch vụ; số thật khóa ở unit pin + test uptime riêng). The live
    comparison below only checks fields that are stable across probe rounds
    (ids, statuses, last_error messages, latency null-ness — timings and
    store-enriched notes differ between rounds); the mapping itself is pinned
    by the unit cases."""
    site = _make_site(tmp_path, probes=_pg_down_probes())
    signed_in(site)
    page = site["client"].get("/api/monitor-page").json()
    services = site["client"].get("/api/monitor/services").json()
    for raw, normalized in zip(page["services"], services["services"]):
        assert normalized["id"] == ("kaggle-browser" if raw["id"] == "kaggle_browser"
                                    else raw["id"])
        expected = {"ok": "healthy", "down": "error",
                    "not_configured": "off"}.get(raw["status"], "unknown")
        assert normalized["status"] == expected, (raw["id"], raw["status"])
        assert normalized["uptime_seconds"] is None
        assert normalized["last_error"] == (raw["last_error"] or {}).get("message")
        assert (normalized["latency_ms"] is None) == (raw["latency_ms"] is None)
        # V6-9: hai đường nhất quán — detail chuẩn hóa là nguyên văn detail
        # probe của đường thô (store chỉ làm giàu uptime_note giữa hai vòng
        # probe nên uptime_note không so nguyên văn ở đây; unit pin dưới
        # khóa việc giữ nó ở trường riêng). V6-9b: probe để trống detail thì
        # BE suy nguyên nhân từ last_error/trạng thái (unit pin dưới khóa
        # từng trường hợp) nên ở đây chỉ đòi nguyên văn khi probe có ghi.
        if raw["detail"]:
            assert normalized["detail"] == raw["detail"], raw["id"]
        elif expected != "healthy":
            assert normalized["detail"], raw["id"]
        assert "chưa có dữ liệu thật:" not in (normalized["detail"] or "")
    # The fixture's known statuses, spelled out: gateway + web answer (healthy),
    # relay is down (openrouter not in /status), ntfy is not configured (off —
    # V6-7: đã biết nguyên nhân "chưa cấu hình" thì badge là Tắt).
    by_id = {s["id"]: s for s in services["services"]}
    assert by_id["gateway"]["status"] == "healthy"
    assert by_id["web"]["status"] == "healthy"
    assert by_id["relay"]["status"] == "error"
    assert by_id["ntfy"]["status"] == "off"
    assert "kaggle_browser" not in by_id
    # Unit pin of the mapping itself (no probe rounds involved).
    # V6-9: detail là nguyên nhân probe (`detail` thô), uptime_note giữ ở
    # trường riêng — trước đây BE gộp detail = uptime_note nên đường dự
    # phòng /api/monitor/services hiện chữ uptime chung chung thay nguyên
    # nhân probe (V6-4 phía FE đã sửa, BE chưa).
    assert normalize_service({"id": "kaggle_browser", "status": "not_configured",
                              "latency_ms": 12.5, "uptime_ms": None,
                              "uptime_note": "ghi chú", "last_error": {"at": "t", "message": "lỗi x"},
                              "detail": "chi tiết", "source": "nguồn"}) == {
        "id": "kaggle-browser", "status": "off", "latency_ms": 12.5,
        "uptime_seconds": None, "uptime_note": "ghi chú", "last_error": "lỗi x",
        "detail": "chi tiết"}
    assert normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                              "uptime_ms": None, "uptime_note": None,
                              "last_error": None, "detail": "không gọi được",
                              "source": "nguồn"}) == {
        "id": "gateway", "status": "error", "latency_ms": None,
        "uptime_seconds": None, "uptime_note": None, "last_error": None,
        "detail": "không gọi được"}
    # Probe không có detail lẫn last_error (V6-9b): detail suy từ trạng
    # thái probe — không rỗng, không phải câu mẫu uptime; uptime_note vẫn
    # ở trường riêng. Trước đây detail null làm FE né bằng uptime_note nên
    # node Lỗi hiện câu uptime chung chung ở cả Chi tiết lẫn Lỗi gần nhất.
    assert normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                              "uptime_ms": None,
                              "uptime_note": "chưa có dữ liệu thật: gateway /status không trả thời gian khởi động",
                              "last_error": None, "detail": "",
                              "source": "nguồn"}) == {
        "id": "gateway", "status": "error", "latency_ms": None,
        "uptime_seconds": None,
        "uptime_note": "chưa có dữ liệu thật: gateway /status không trả thời gian khởi động",
        "last_error": None,
        "detail": "Đầu đo báo dịch vụ không trả lời nhưng không ghi nguyên nhân chi tiết."}
    # uptime_ms số thật (Postgres) -> uptime_seconds = ms / 1000, status ok -> healthy;
    # detail vẫn là chi tiết probe kết nối, ghi chú uptime thật ở trường riêng.
    assert normalize_service({"id": "postgres", "status": "ok", "latency_ms": 4.2,
                              "uptime_ms": 3723500.0,
                              "uptime_note": "thời gian chạy thật: pg_postmaster_start_time()",
                              "last_error": None, "detail": "chi tiết", "source": "nguồn"}) == {
        "id": "postgres", "status": "healthy", "latency_ms": 4.2,
        "uptime_seconds": 3723.5,
        "uptime_note": "thời gian chạy thật: pg_postmaster_start_time()",
        "last_error": None, "detail": "chi tiết"}


def test_normalize_service_detail_carries_probe_cause():
    """V6-9b: ``detail`` của payload chuẩn hóa luôn mang nguyên nhân thật.

    - Lỗi có nguyên nhân probe -> ``detail`` là nguyên nhân đó, không phải
      ``uptime_note`` (câu mẫu về thiếu số thời gian chạy).
    - Khỏe -> ``detail`` giữ nguyên thông tin probe đang hiện đúng.
    - Lỗi mà probe không ghi ``detail``: lấy nguyên nhân từ ``last_error``;
      không có cả ``last_error`` thì suy từ trạng thái probe — ``detail``
      không rỗng gây hiểu nhầm (FE trước đây phải né bằng ``uptime_note``,
      làm cả cột Chi tiết lẫn Lỗi gần nhất hiện câu uptime chung chung).
    - Khỏe mà probe không ghi ``detail`` -> ``detail`` null (không nhét
      câu mẫu uptime vào cột Chi tiết)."""
    uptime_note = "chưa có dữ liệu thật: gateway /status không trả thời gian khởi động"
    # Lỗi có nguyên nhân probe: detail là nguyên nhân, uptime_note ở trường riêng.
    out = normalize_service({"id": "sandbox", "status": "down", "latency_ms": None,
                             "uptime_ms": None,
                             "uptime_note": "chưa có dữ liệu thật: docker version không trả thời gian chạy",
                             "last_error": {"at": "t", "message": "Cannot connect to the Docker daemon"},
                             "detail": "không chạy được docker version: Cannot connect to the Docker daemon",
                             "source": "docker version (doctor.py)"})
    assert out["detail"] == "không chạy được docker version: Cannot connect to the Docker daemon"
    assert "chưa có dữ liệu thật:" not in out["detail"]
    # Khỏe: detail giữ nguyên thông tin probe.
    out = normalize_service({"id": "gateway", "status": "ok", "latency_ms": 3.0,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": None, "detail": "chạy; 2/2 worker sống",
                             "source": "gateway /status"})
    assert out["status"] == "healthy" and out["detail"] == "chạy; 2/2 worker sống"
    # Lỗi, probe không ghi detail nhưng có last_error: detail là nguyên nhân đó.
    out = normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": {"at": "t", "message": "không gọi được gateway: timeout"},
                             "detail": "", "source": "gateway /status"})
    assert out["detail"] == "không gọi được gateway: timeout"
    assert out["last_error"] == "không gọi được gateway: timeout"
    # Lỗi, không detail lẫn last_error: detail suy từ trạng thái probe,
    # không rỗng và không phải câu mẫu uptime.
    out = normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": None, "detail": "", "source": "gateway /status"})
    assert out["detail"] == "Đầu đo báo dịch vụ không trả lời nhưng không ghi nguyên nhân chi tiết."
    assert "chưa có dữ liệu thật:" not in out["detail"]
    # Chưa cấu hình / chưa đo được mà probe không ghi detail: detail nêu
    # đúng trạng thái đã biết thay vì rỗng.
    out = normalize_service({"id": "ntfy", "status": "not_configured", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": None, "detail": "", "source": "config.notify.ntfy"})
    assert out["status"] == "off" and out["detail"] == "Dịch vụ chưa được cấu hình."
    out = normalize_service({"id": "postgres", "status": "unknown", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": None, "source": "pg_isready"})
    assert out["status"] == "unknown" and out["detail"] == "Chưa đo được trạng thái dịch vụ này."
    # Khỏe mà probe không ghi detail: detail null, không nhét câu mẫu uptime.
    out = normalize_service({"id": "web", "status": "ok", "latency_ms": 1.0,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": None, "detail": "", "source": "Store.user_count()"})
    assert out["status"] == "healthy" and out["detail"] is None
    # Ca biên (V6-9b tấn công): detail/last_error toàn khoảng trắng là rỗng —
    # không được thắng nguyên nhân thật hay để cột Chi tiết/Lỗi gần nhất trắng.
    out = normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": {"at": "t", "message": "không gọi được gateway: timeout"},
                             "detail": "   ", "source": "gateway /status"})
    assert out["detail"] == "không gọi được gateway: timeout"
    out = normalize_service({"id": "gateway", "status": "down", "latency_ms": None,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": "", "detail": "không gọi được gateway /status",
                             "source": "gateway /status"})
    assert out["last_error"] is None and out["detail"] == "không gọi được gateway /status"
    out = normalize_service({"id": "gateway", "status": "down", "latency_ms": True,
                             "uptime_ms": None, "uptime_note": uptime_note,
                             "last_error": "  ", "detail": 123, "source": "gateway /status"})
    assert out["latency_ms"] is None and out["last_error"] is None
    assert out["detail"] == "Đầu đo báo dịch vụ không trả lời nhưng không ghi nguyên nhân chi tiết."


def test_monitor_services_edges_never_null():
    """Gap 9.7: ``edges`` is always a list — the endpoint never answers null, and
    the normalizer returns ``[]`` (not null) when there are no edges at all."""
    assert normalized_edges([]) == []
    assert normalized_edges([("web", "gateway", "gọi /status", "app.py")]) == [
        {"from": "web", "to": "gateway", "label": "gọi /status", "evidence": "app.py"}]
    assert normalized_edges([("kaggle_browser", "kaggle", "mở kaggle.com", "doctor.py")]) == [
        {"from": "kaggle-browser", "to": "kaggle", "label": "mở kaggle.com",
         "evidence": "doctor.py"}]
    assert normalized_edges([("web", "nowhere", "lạ", "x")]) == []  # unknown node dropped


def test_monitor_services_no_secrets(site):
    """Probe: no secret leaks in the response — neither the fixture TOTP seed nor
    the user password appears anywhere in the body, and no secret-like key is
    present in the payload (the services payload carries health only: no tokens,
    keys, passwords, or config secrets)."""
    signed_in(site)
    response = site["client"].get("/api/monitor/services")
    assert response.status_code == 200, response.text
    assert SECRET not in response.text
    assert PASSWORD not in response.text

    def _walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                assert key.lower() not in {"api_key", "apikey", "token", "password",
                                           "secret", "access_key", "api-key"}, key
                yield from _walk(value)
        elif isinstance(node, list):
            for item in node:
                yield from _walk(item)

    list(_walk(response.json()))


def test_monitor_store_file_and_page_carry_no_secrets(site):
    """Probe: sau một lần đọc trang, file monitor.sqlite3 (lịch sử đo) và payload
    /api/monitor-page đều không chứa TOTP seed hay mật khẩu của user — store chỉ
    ghi trạng thái đo (service/ts/ok/latency/detail của probe), không ghi secret."""
    signed_in(site)
    page = site["client"].get("/api/monitor-page")
    assert page.status_code == 200, page.text
    assert SECRET not in page.text and PASSWORD not in page.text
    store_path = site["path"] / "monitor" / "monitor.sqlite3"
    assert store_path.exists()
    raw = store_path.read_bytes()
    assert SECRET.encode() not in raw and PASSWORD.encode() not in raw


def test_monitor_services_needs_a_session(site):
    assert site["client"].get("/api/monitor/services").status_code == 401


def _seed_store(site):
    """The monitor_store the router reads, in the fixture's state dir."""
    from poc.kaggle_worker.web.monitor_store import MonitorStore, monitor_db_path

    return MonitorStore(monitor_db_path(site["path"]))


def test_store_thresholds_merge_into_rules(site):
    """Stored thresholds (monitor_store) are reported next to the engine rules
    (alerts.json) — same value/over semantics, told apart by ``source`` — and
    reading them fires nothing."""
    store = _seed_store(site)
    try:
        store.set_threshold("worker", "openrouter", "cost_day_pct", 50,
                            formula="chi ngày / trần ngày * 100, UTC, từ spend.sqlite3")
        store.set_threshold("service", "gateway", "latency_ms", 100000,
                            formula="phản hồi /status, mili-giây")
    finally:
        store.close()
    site["ctx"].journal().write("spend", {"worker": "openrouter", "usd": 0.5, "ts": NOW})
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    rules = {(r.get("source"), r.get("worker_id") or r.get("service"), r["metric"]): r
             for r in payload["alerts"]["rules"]}
    assert ("alerts.json", "openrouter", "cost_day_pct") not in rules   # no engine rule
    worker_rule = rules[("store", "openrouter", "cost_day_pct")]
    assert worker_rule["value"] == 50.0 and worker_rule["over"] is True
    assert worker_rule["enabled"] is True and worker_rule["threshold"] == 50
    service_rule = rules[("store", "gateway", "latency_ms")]
    assert service_rule["value"] == _service(payload, "gateway")["latency_ms"]
    assert service_rule["over"] is False
    assert payload["alerts"]["active_count"] == 1
    assert (site["path"] / "monitor" / "alerts.json").exists() is False  # read fired nothing


def test_store_health_enriches_uptime_note_on_second_read(tmp_path):
    """The first read has no stored history (honest "chưa có dữ liệu thật"); it
    records its live probes, so the second read reports the stored uptime — the
    store is the health history, the live probe stays the current status.
    Postgres probe tiêm thất bại nên mọi uptime_ms đều null ở lượt đầu."""
    site = _make_site(tmp_path, probes=_pg_down_probes())
    signed_in(site)
    first = site["client"].get("/api/monitor-page").json()
    for service in first["services"]:
        assert service["uptime_ms"] is None
        assert service["uptime_note"].startswith("chưa có dữ liệu thật")
    second = site["client"].get("/api/monitor-page").json()
    gateway = _service(second, "gateway")
    assert gateway["status"] == "ok" and gateway["uptime_ms"] is None
    assert "lịch sử đo trong monitor.sqlite3" in gateway["uptime_note"]
    assert "uptime 100.0% (1 lần đo" in gateway["uptime_note"]


def test_store_alert_history_merges(site):
    """Stored firings (monitor_store.alert_history) join the engine history
    (alerts.json) in one chronological list, told apart by ``source``."""
    store = _seed_store(site)
    try:
        store.record_alert(worker_id="openrouter", metric="cost_day_pct", level="warning",
                           value=50.0, threshold=50.0, message="vượt trần ngày", ts=NOW)
    finally:
        store.close()
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    assert len(payload["alerts"]["history"]) == 1
    entry = payload["alerts"]["history"][0]
    assert entry["message"] == "vượt trần ngày" and entry["source"] == "store"
    assert entry["value"] == 50.0 and entry["notified"] is False
    assert payload["alerts"]["latest_alert"] == entry


def test_injected_probes_drive_temporal_and_docker(tmp_path):
    """Deterministic probes: Temporal answers, docker answers, browser present.
    Postgres: truy vấn pg_postmaster_start_time() tiêm thất bại nhưng
    pg_isready dự phòng trả lời (run trả 0) nên ok mà không có uptime thật."""
    def _run(cmd, t):
        if "network" in cmd:
            return 0, "true\n"          # mạng sandbox internal (doctor: sandbox network)
        return 0, "28.0.0\n"

    probes = Probes(tcp=lambda h, p, t: (True, 12.5),
                    run=_run,
                    browser_missing=lambda: "",
                    # V6-7b: trạng thái phiên trình duyệt đo thật qua gateway
                    # /kite/browser/status — tiêm tất định phiên chưa mở để
                    # detail khẳng định đúng trạng thái phiên đã đo.
                    browser_status=lambda ctx: {"open": False, "background": False,
                                                "url": "", "error": ""},
                    list_documents=lambda state_dir: [{"id": "a"}, {"id": "b"}],
                    user_count=lambda store: 3,
                    pg_uptime=lambda ctx: PgProbe(
                        ok=False, error="127.0.0.1:5432/postgres: OperationalError: auth failed"))
    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    raw["sandbox"] = {"image": "kite-sandbox:latest", "network": "kite-sandbox-net"}
    raw["providers"][0]["launch"] = {"kernel": "hanle/kite-worker", "via": "browser"}
    site = _make_site(tmp_path, probes=probes, raw=raw)
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    temporal = _service(payload, "temporal")
    assert temporal["status"] == "ok" and temporal["latency_ms"] == 12.5
    sandbox = _service(payload, "sandbox")
    assert sandbox["status"] == "ok"
    assert "docker server 28.0.0" in sandbox["detail"]
    assert "image kite-sandbox:latest có sẵn" in sandbox["detail"]
    assert "kite-sandbox-net internal" in sandbox["detail"]
    browser = _service(payload, "kaggle_browser")
    assert browser["status"] == "ok"
    # V6-7b/V6-9b: detail mang trạng thái phiên đã đo thật (tiêm ở trên:
    # phiên chưa mở) thay câu cũ "chưa có dữ liệu thật" — khẳng định nguyên
    # nhân/trạng thái thật, không hạ chuẩn.
    assert browser["detail"] == "có Playwright và Chromium — phiên trình duyệt chưa mở"
    assert _service(payload, "knowledge")["detail"] == "2 tài liệu trong kho"
    postgres = _service(payload, "postgres")
    assert postgres["status"] == "ok"        # pg_isready dự phòng trả lời (run trả 0)
    assert postgres["uptime_ms"] is None     # nhưng không có uptime thật
    # Luật UI 6: chữ thường thay tên hàm SQL; nhánh kiểm tra sẵn sàng +
    # nguyên nhân probe (lỗi tiêm "auth failed") vẫn rõ trong detail.
    assert "Postgres nhận kết nối (kiểm tra sẵn sàng)" in postgres["detail"]
    assert "truy vấn thời gian khởi động qua kết nối Postgres không thành công" in postgres["detail"]
    assert "auth failed" in postgres["detail"]
    assert "pg_postmaster_start_time()" not in postgres["detail"]
    assert postgres["uptime_note"].startswith("chưa có dữ liệu thật")


def test_monitor_services_detail_is_probe_cause_not_uptime_note(tmp_path):
    """V6-9 (đỏ→xanh): node lỗi thì detail ở CẢ HAI đường chứa nguyên nhân
    probe thật, không chứa câu mẫu uptime; uptime_note giữ ở trường riêng.

    Năm node được rà (docker version, Chromium, ntfy, temporal, postgres)
    đều tiêm lỗi tất định: temporal không nối được, docker version hỏng,
    thiếu Chromium (worker đặt launch.via browser), ntfy chưa cấu hình,
    Postgres không kết nối được. Trước sửa, `normalize_service` gộp
    detail = uptime_note nên /api/monitor/services hiện "chưa có dữ liệu
    thật: …" ở mọi node thay nguyên nhân trên."""
    def _run(cmd, t):
        if cmd and cmd[0] == "pg_isready":
            return 2, "postgres:5432 - no response"
        return 1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock"

    probes = Probes(
        tcp=lambda h, p, t: (False, None),
        run=_run,
        browser_missing=lambda: "Chromium của Playwright",
        pg_uptime=lambda ctx: PgProbe(
            ok=False, error="127.0.0.1:5432/postgres: OperationalError: connection refused"))
    raw = _raw_temporal_down(tmp_path)
    raw["sandbox"] = {"image": "kite-sandbox:latest", "network": "kite-sandbox-net"}
    raw["providers"][0]["launch"] = {"kernel": "hanle/kite-worker", "via": "browser"}
    site = _make_site(tmp_path, probes=probes, raw=raw)
    signed_in(site)
    page = site["client"].get("/api/monitor-page").json()
    services = site["client"].get("/api/monitor/services").json()
    causes = {
        "temporal": "không kết nối được",
        "sandbox": "không chạy được docker trên máy Kite",
        "kaggle_browser": "Chromium của Playwright",
        "ntfy": "chưa cấu hình ntfy",
        "postgres": "không kết nối được Postgres từ web",
    }
    normalized_by_id = {s["id"]: s for s in services["services"]}
    for service_id, cause in causes.items():
        raw_service = _service(page, service_id)
        normalized = normalized_by_id["kaggle-browser" if service_id == "kaggle_browser"
                                      else service_id]
        # Đường thô: detail là nguyên nhân probe, uptime_note là câu mẫu uptime.
        assert cause in raw_service["detail"], (service_id, raw_service["detail"])
        assert raw_service["uptime_note"].startswith("chưa có dữ liệu thật:")
        # Đường dự phòng: detail nguyên văn nguyên nhân probe của đường thô,
        # không chứa câu mẫu uptime; uptime_note ở trường riêng.
        assert normalized["detail"] == raw_service["detail"], service_id
        assert cause in normalized["detail"]
        assert "chưa có dữ liệu thật:" not in normalized["detail"]
        assert normalized["uptime_note"].startswith("chưa có dữ liệu thật:") \
            or "lịch sử đo trong monitor.sqlite3" in normalized["uptime_note"]
    # Luật UI 6: output thô của docker (kèm đường dẫn socket) không lên
    # UI — detail/last_error chỉ nói nguyên nhân bằng chữ thường; output
    # thô nằm ở nhật ký máy (monitor_api log "docker version failed").
    sandbox_detail = normalized_by_id["sandbox"]["detail"]
    assert "Cannot connect to the Docker daemon" not in sandbox_detail
    assert "/var/run/docker.sock" not in sandbox_detail
    assert "docker version" not in sandbox_detail
    assert _service(page, "sandbox")["last_error"]["message"] == "không chạy được docker trên máy Kite"
    # Node đỏ có last_error thật ở đường thô (không để FE phải đoán):
    # temporal/sandbox đã có từ trước; browser + postgres bổ sung ở V6-9.
    assert "Chromium của Playwright" in _service(page, "kaggle_browser")["last_error"]["message"]
    assert "connection refused" in _service(page, "postgres")["last_error"]["message"]
    assert _service(page, "temporal")["status"] == "down"
    assert _service(page, "sandbox")["status"] == "down"
    assert _service(page, "kaggle_browser")["status"] == "down"
    assert _service(page, "ntfy")["status"] == "not_configured"
    assert _service(page, "postgres")["status"] == "unknown"   # ngoài Compose


def test_sandbox_image_or_network_missing_is_down(tmp_path):
    """V6-9 rà probe docker: docker version trả lời nhưng image sandbox
    chưa có hoặc mạng sandbox không internal thì Sandbox Docker không
    dùng được — doctor xếp FAIL cả hai (`sandbox image`/`sandbox network`),
    nên node phải down kèm nguyên nhân, không xanh với chữ "chưa có"
    trong detail như trước."""
    def _run_image_missing(cmd, t):
        if "network" in cmd:
            return 0, "true\n"
        if "image" in cmd:
            return 1, "Error: No such image: kite-sandbox:latest"
        return 0, "28.0.0\n"

    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    raw["sandbox"] = {"image": "kite-sandbox:latest", "network": "kite-sandbox-net"}
    site = _make_site(tmp_path, probes=Probes(run=_run_image_missing,
                                              pg_uptime=lambda ctx: PgProbe(ok=False, error="x")),
                      raw=raw)
    signed_in(site)
    sandbox = _service(site["client"].get("/api/monitor-page").json(), "sandbox")
    assert sandbox["status"] == "down"
    assert "image kite-sandbox:latest chưa có" in sandbox["detail"]
    # Luật UI 6: không lệnh CLI trong chữ hiển thị — detail chỉ gợi ý
    # việc cần làm bằng chữ thường.
    assert "cần dựng lại sandbox" in sandbox["detail"]
    assert "kite sandbox build" not in sandbox["detail"]
    assert "kite-sandbox:latest" in sandbox["last_error"]["message"]

    def _run_network_open(cmd, t):
        if "network" in cmd:
            return 0, "false\n"         # mạng không internal: sandbox có Internet
        return 0, "28.0.0\n"

    (tmp_path / "b").mkdir()
    site2 = _make_site(tmp_path / "b", probes=Probes(run=_run_network_open,
                                                     pg_uptime=lambda ctx: PgProbe(ok=False, error="x")),
                       raw=raw)
    signed_in(site2)
    sandbox2 = _service(site2["client"].get("/api/monitor-page").json(), "sandbox")
    assert sandbox2["status"] == "down"
    assert "kite-sandbox-net" in sandbox2["detail"]
    assert "không internal" in sandbox2["detail"]


def test_postgres_uptime_from_pg_postmaster_start_time(tmp_path):
    """Postgres đang chạy -> Khỏe + uptime > 0: probe truy vấn
    pg_postmaster_start_time() thành công thì /api/monitor-page trả status ok
    + uptime_ms thật, /api/monitor/services trả healthy + uptime_seconds,
    và lịch sử đo trong store nối thêm vào ghi chú chứ không thay mất thời
    gian chạy thật. Dịch vụ khác vẫn null trung thực."""
    site = _make_site(tmp_path, probes=_pg_up_probes())
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    postgres = _service(payload, "postgres")
    assert postgres["status"] == "ok"
    assert postgres["uptime_ms"] == 3723500.0
    assert postgres["latency_ms"] == 4.2
    # Luật UI 6: ghi chú nói thời gian chạy + lúc khởi động bằng chữ
    # thường, không tên hàm SQL nội bộ (probe vẫn truy vấn hàm đó — số
    # uptime_ms/latency_ms ở trên khóa nguồn số thật).
    assert "thời gian chạy thật" in postgres["uptime_note"]
    assert "Postgres khởi động lúc 2026-12-02T02:34:12-05:00" in postgres["uptime_note"]
    assert "pg_postmaster_start_time()" not in postgres["uptime_note"]
    assert "3723.5" in postgres["uptime_note"]
    assert not postgres["uptime_note"].startswith("chưa có dữ liệu thật")
    assert _service(payload, "gateway")["uptime_ms"] is None
    services = site["client"].get("/api/monitor/services").json()
    normalized = next(s for s in services["services"] if s["id"] == "postgres")
    assert normalized["status"] == "healthy"
    assert normalized["uptime_seconds"] == 3723.5
    # Lượt đọc sau: store đã có lịch sử đo — ghi chú giữ thời gian chạy thật
    # và nối thêm tỉ lệ uptime lịch sử (mẫu Gateway 100%).
    second = _service(site["client"].get("/api/monitor-page").json(), "postgres")
    assert second["status"] == "ok" and second["uptime_ms"] == 3723500.0
    assert "thời gian chạy thật" in second["uptime_note"]
    assert "pg_postmaster_start_time()" not in second["uptime_note"]
    assert "Lịch sử đo trong monitor.sqlite3" in second["uptime_note"]
    assert "uptime 100.0%" in second["uptime_note"]


def test_postgres_unreachable_keeps_unknown_and_no_uptime(tmp_path):
    """Postgres không kết nối được -> giữ hành vi cũ: unknown ngoài Compose,
    uptime null ở cả hai endpoint, latency vẫn là số đo của pg_isready."""
    site = _make_site(tmp_path, probes=_pg_down_probes())
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    postgres = _service(payload, "postgres")
    assert postgres["status"] == "unknown"
    assert postgres["uptime_ms"] is None
    assert isinstance(postgres["latency_ms"], (int, float))
    assert postgres["uptime_note"].startswith("chưa có dữ liệu thật")
    services = site["client"].get("/api/monitor/services").json()
    normalized = next(s for s in services["services"] if s["id"] == "postgres")
    assert normalized["status"] == "unknown"
    assert normalized["uptime_seconds"] is None


def test_pg_query_accepts_decimal_epoch():
    """Hồi quy: extract(epoch ...) của Postgres là numeric -> psycopg trả
    Decimal; probe phải nhận Decimal chứ không loại thành 'không dùng được'."""
    from datetime import datetime, timezone
    from decimal import Decimal

    class _Result:
        def one(self):
            return (datetime(2026, 12, 2, 2, 34, 12, tzinfo=timezone.utc), Decimal("1966.75"))

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, _sql):
            return _Result()

    class _Engine:
        def connect(self):
            return _Conn()

    probe = _pg_query(_Engine(), "127.0.0.1:5432/postgres", [])
    assert probe.ok and probe.uptime_seconds == 1966.75
    assert probe.started_at == "2026-12-02T02:34:12+00:00"


def test_postgres_live_probe_measures_real_uptime(site):
    """Probe thật trên máy chạy test: Postgres tới được thì uptime > 0 và
    payload xếp Postgres ok; không tới được thì skip trung thực (máy CI
    không có Postgres không phải lỗi của code)."""
    probe = _pg_uptime_probe(site["ctx"])
    if not probe.ok:
        pytest.skip(f"Postgres không tới được từ máy chạy test: {probe.error}")
    assert probe.uptime_seconds is not None and probe.uptime_seconds > 0
    assert probe.started_at
    assert "://" not in probe.target and "@" not in probe.target  # không lộ credential
    signed_in(site)
    postgres = _service(site["client"].get("/api/monitor-page").json(), "postgres")
    assert postgres["status"] == "ok"
    assert postgres["uptime_ms"] is not None and postgres["uptime_ms"] > 0
