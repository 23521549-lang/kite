"""Trang Giám sát (route FE `giam-sat` → `web/src/pages/Monitor.tsx`): health + bảng gộp
chi phí/ngưỡng/cảnh báo, kiểm qua TestClient trên dữ liệu mẫu trong `tmp_path`.

Phạm vi — những gì kiểm được trên base này (b488932 + file lane CODE đã đổ vào worktree):
- health thật là `GET /api/system/doctor` (kèm `GET /api/health` tối giản, không cần đăng nhập);
  payload của nó KHÔNG có thời gian từng check (`ms`) và KHÔNG có bản đồ node/cạnh.
- backend mới của trang là `GET /api/monitor-page` (`web/monitor_api.py`): 11 dịch vụ +
  trạng thái + `latency_ms` + 18 cạnh có bằng chứng + bảng gộp chi phí/ngưỡng/cảnh báo —
  router ĐÃ được mount vào `create_app` ở wave tích hợp (xem
  `test_monitor_page_route_not_mounted_in_app`, nay xanh và khẳng định 200 + 11 dịch vụ),
  nên các test `/api/monitor-page` dưới đây tự mount router đúng như hướng dẫn mount trong
  docstring của module. `GET /api/monitor/services` (wave 2, cùng router) được kiểm ở mức
  router đã mount standalone (`test_monitor_services_endpoint_serves_fe`).
- FE (`web/src/pages/Monitor.api.ts`) thử `GET /api/monitor-page` TRƯỚC rồi mới tới
  `GET /api/monitor/services` (xem `fetchMonitorGraph`), và `normalizeMonitorPage`
  đã bắc cầu 2 lệch nhỏ: id `kaggle_browser` → `kaggle-browser`, trạng thái
  ok/down → healthy/error (còn lại → unknown). Lệch cạnh ĐÃ chốt ở wave 2
  (parent quyết: danh sách cạnh của BE làm chuẩn): FE không còn danh sách cạnh
  hard-code nào — `fetchMonitorGraph` đọc `edges` từ `/api/monitor-page` và
  `Monitor.tsx` truyền đúng cạnh đó xuống bản đồ; chưa có endpoint thì bản đồ vẽ
  node không có đường nối + ghi rõ là fallback (xem `test_fe_renders_be_edges_not_hardcoded`).
- bảng gộp là `GET /api/monitor` (và `costs` trong `/api/monitor-page`, cùng một phép tính):
  chi theo worker đúng cách tính từng loại (relay theo trần ngày/tháng, Kaggle theo journal
  7 ngày, RunPod theo giờ thuê tháng này), cộng `alerts_active` và `GET /api/monitor/alerts`.
- trạng thái ngưỡng "Chưa chạm / Đã chạm / Vượt" theo đúng định nghĩa của FE
  (`Monitor.api.ts` `thresholdStateFor`): ≥ ngưỡng → Vượt; ≥ 80% ngưỡng → Đã chạm;
  dưới → Chưa chạm; chưa đặt ngưỡng nào → "Chưa đặt ngưỡng".
- KHÔNG có dữ liệu "Chi phí 14 ngày" ở đâu: Kaggle tính 7 ngày, RunPod tính tháng này, và
  test `test_no_14_day_cost_anywhere` quét cả payload lẫn source.

Hạ tầng e2e: repo chưa có Playwright cho web (xem `test_no_playwright_web_e2e_infra`) —
`web/package.json` không có `@playwright/test`, không có thư mục `web/e2e` — nên luồng
"mở trang → thấy sức khỏe + bảng gộp → bấm 1 node thấy chi tiết" được kiểm ở mức API qua
TestClient (`test_giam_sat_page_flow_via_testclient`), là 3 lệnh gọi FE thật sự làm.

Mọi dữ liệu mẫu chỉ sống trong `tmp_path` của từng test; không đụng DB thật/demo, không
phụ thuộc state bẩn (fixture `site` xây app mới mỗi test, theo mẫu của
`test_web_monitor.py`).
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
from poc.kaggle_worker.mcp_server import KiteOps  # noqa: E402
from poc.kaggle_worker.relay import SpendLedger  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from poc.kaggle_worker.web.monitor_api import (  # noqa: E402
    EDGES, SERVICE_IDS, create_router as create_monitor_router)

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "correct horse battery staple"
NOW = 1_795_400_000.0                    # 2026-11-23 (Monday), UTC — the frozen clock
LAST_MONTH = NOW - 40 * 86400            # 2026-10-14: same journal, previous month
DAY = 86400


# ------------------------------------------------------------------ threshold state
def threshold_state(value: float, threshold: float | None) -> str:
    """Trạng thái của một chỉ số so với ngưỡng của nó — đúng định nghĩa của FE
    (`web/src/pages/Monitor.api.ts` `thresholdStateFor`, nhãn `THRESHOLD_STATE_LABEL`):

    - threshold None (chưa đặt ngưỡng nào): "Chưa đặt ngưỡng".
    - value >= threshold: "Vượt" (rule tính là đang vượt ngưỡng: backend kích hoạt
      khi value >= threshold — `monitor_alerts.evaluate_and_notify`).
    - value >= 80% threshold: "Đã chạm" (sắp chạm ngưỡng).
    - còn lại: "Chưa chạm".
    """
    if threshold is None:
        return "Chưa đặt ngưỡng"
    if value >= threshold:
        return "Vượt"
    if value >= threshold * 0.8:
        return "Đã chạm"
    return "Chưa chạm"


def test_threshold_state_boundaries():
    assert threshold_state(39.9, 50.0) == "Chưa chạm"
    assert threshold_state(0.0, 50.0) == "Chưa chạm"
    assert threshold_state(40.0, 50.0) == "Đã chạm"      # đúng 80% ngưỡng
    assert threshold_state(49.9, 50.0) == "Đã chạm"
    assert threshold_state(50.0, 50.0) == "Vượt"
    assert threshold_state(60.0, 50.0) == "Vượt"
    assert threshold_state(5.0, 6.25) == "Đã chạm"       # 5.0 = 80% của 6.25
    assert threshold_state(0.0, None) == "Chưa đặt ngưỡng"


# ------------------------------------------------------------------ fixture (mẫu của test_web_monitor.py)
class FakeGateway:
    """Gateway /status: Kaggle + pod alive, relay not in the gateway (not alive)."""

    def __init__(self):
        self.down = False

    async def __call__(self, method, path, body):
        if self.down:
            from poc.kaggle_worker.web.app import GatewayDown

            raise GatewayDown("ConnectionRefused")
        return {"workers": [{"worker_id": "kaggle-han", "alive": True, "busy": False, "running": 0,
                             "slots": 2, "loaded_model": "qwen3.6", "version": "abc",
                             "switch": {"on": True, "auto": True}},
                            {"worker_id": "runpod", "alive": True, "busy": False, "running": 0,
                             "slots": 1, "loaded_model": "qwen3-32b", "version": "abc",
                             "switch": {"on": True, "auto": True}}],
                "queued_jobs": 0, "running_jobs": 0}


def _raw(tmp_path: Path, *, relay_caps: dict | None = None, kaggle_quota: int = 108000) -> dict:
    """Three providers: Kaggle (30 h quota) + relay with caps + RunPod pod."""
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    raw["providers"][0]["quota"] = {"gpu_seconds": kaggle_quota, "concurrency": 1}
    secrets = tmp_path / "secrets"
    (secrets / "api_key_openrouter").write_text("sk-or-secret\n")
    (secrets / "runpod_api_key_runpod").write_text("rp-secret\n")
    (secrets / "api_key_runpod").write_text("vllm-secret\n")
    relay: dict = {"kind": "openai", "base_url": "https://openrouter.ai/api/v1",
                   "upstream": {"gpt": "openai/gpt-5-mini"}, "price": {"input": 0.25, "output": 2}}
    if relay_caps is not None:
        relay["caps"] = relay_caps
    raw["providers"].append({
        "id": "openrouter", "adapter": "relay", "enabled": True, "model": "gpt", "models": ["claude"],
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 3},
        "secrets": {"api_key": f"file:{secrets / 'api_key_openrouter'}"}, "relay": relay})
    raw["providers"].append({
        "id": "runpod", "adapter": "relay", "enabled": True, "owner": "self", "model": "qwen3-32b",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {"runpod_api_key": f"file:{secrets / 'runpod_api_key_runpod'}",
                    "api_key": f"file:{secrets / 'api_key_runpod'}"},
        "relay": {"kind": "openai", "pod": {"id": "abc123xyz", "price_hour": 0.79},
                  "caps": {"daily_usd": 5}}})
    return raw


def _make_site(tmp_path: Path, raw: dict) -> dict:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    gateway = FakeGateway()
    ledger_factory = lambda: SpendLedger(Journal(tmp_path / "journal").read("spend"),
                                         clock=lambda: clock["now"])
    # Ops thật (KiteOps.doctor → doctor.run_checks với probe thật): FakeOps của
    # test_web_monitor.py không có doctor() nên endpoint /api/system/doctor 500 ở đó.
    # Doctor đọc state thật của máy chạy test nên các test dưới chỉ khẳng định bất biến
    # cấu trúc, không khẳng định một check cụ thể là ok hay lỗi.
    ops_factory = lambda config: KiteOps(config, db_path=tmp_path / "ops.sqlite3",
                                         state_dir=tmp_path, allowed_roots=[tmp_path],
                                         config_path=config_path, clock=lambda: clock["now"])
    ctx = WebContext(config_path, store, sealer, ops_factory=ops_factory, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05, ledger_factory=ledger_factory)
    app = create_app(ctx)
    client = TestClient(app, base_url="https://testserver")
    return {"client": client, "app": app, "ctx": ctx, "store": store, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}


@pytest.fixture
def site(tmp_path):
    return _make_site(tmp_path, _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10}))


def _code(clock, offset=0):
    return sec.totp_code(SECRET, int(clock["now"] // 30) + offset)


def signed_in(site):
    """Đăng nhập MỘT lần rồi dùng lại headers: login ghi `totp_last` nên đăng nhập lần
    hai với cùng mã TOTP đông cứng (đồng hồ fixture đứng yên) bị từ chối 401 vì chống
    dùng lại mã — đó là hành vi đúng của app, không phải lỗi test."""
    response = site["client"].post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": _code(site["clock"])})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _spend(site, worker, usd, ts=NOW, **extra):
    site["ctx"].journal().write("spend", {"worker": worker, "usd": usd, "ts": ts, **extra})


def _gateway_run(site, worker, run_s, ts=NOW):
    site["ctx"].journal().write("gateway", {"worker": worker, "run_s": run_s, "ts": ts})


def _monitor(site, headers):
    response = site["client"].get("/api/monitor", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _doctor(site, headers):
    response = site["client"].get("/api/system/doctor", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _alerts(site, headers):
    response = site["client"].get("/api/monitor/alerts", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _by_id(payload):
    return {w["id"]: w for w in payload["workers"]}


def _walk(obj):
    """Every (key, string-value) pair in a nested payload, for absence scans."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            yield key, value
            yield from _walk(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk(item)


# ------------------------------------------------------------------ health: /api/health + /api/system/doctor
def test_health_endpoint_is_public_and_minimal(site):
    response = site["client"].get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_doctor_needs_a_session(site):
    assert site["client"].get("/api/system/doctor").status_code == 401


def test_doctor_shape_and_counts_are_consistent(site):
    """Cấu trúc thật của health endpoint; trạng thái từng check phụ thuộc máy chạy
    (doctor đọc state thật: gateway, disk, systemctl...) nên test chỉ khẳng định các
    bất biến, không khẳng định một check cụ thể là ok hay lỗi."""
    headers = signed_in(site)
    payload = _doctor(site, headers)
    assert set(payload) == {"status", "fail", "warn", "problems", "ok", "gpu_quota"}
    assert payload["status"] in ("ok", "needs_attention")
    assert isinstance(payload["fail"], int) and isinstance(payload["warn"], int)
    assert payload["fail"] == sum(1 for p in payload["problems"] if p["status"] == "lỗi")
    assert payload["warn"] == sum(1 for p in payload["problems"] if p["status"] == "cảnh báo")
    assert payload["status"] == ("ok" if payload["fail"] == 0 else "needs_attention")
    for problem in payload["problems"]:
        assert set(problem) == {"check", "status", "detail", "fix"}
        assert problem["status"] in ("lỗi", "cảnh báo")
        assert problem["check"] and isinstance(problem["detail"], str)
        # Lỗi/cảnh báo nào cũng phải nói cách sửa (doctor.py: fix là lệnh cụ thể).
        assert isinstance(problem["fix"], str)
    assert isinstance(payload["ok"], list)
    assert not (set(payload["ok"]) & {p["check"] for p in payload["problems"]})
    assert isinstance(payload["gpu_quota"], dict)
    # Khóa quota GPU (nếu có) phải là worker trong bảng /api/monitor.
    assert set(payload["gpu_quota"]) <= set(_by_id(_monitor(site, headers)))


def test_doctor_never_leaks_a_secret(site):
    """Nội dung file secret mẫu không được xuất hiện trong payload doctor (doctor chỉ
    đọc sự tồn tại/quyền của file, không đọc nội dung)."""
    headers = signed_in(site)
    text = json.dumps(_doctor(site, headers))
    for secret in ("sk-or-secret", "rp-secret", "vllm-secret"):
        assert secret not in text


def test_doctor_payload_has_no_timing_or_graph_fields(site):
    """Ghi lại hợp đồng hiện tại: doctor không trả thời gian từng check (`ms`) và không
    trả bản đồ dịch vụ (node/cạnh) — FE Giám sát chỉ vẽ badge + danh sách problem, không
    có bản đồ. Khi code lane thêm endpoint bản đồ thì test này phải được cập nhật."""
    headers = signed_in(site)
    payload = _doctor(site, headers)
    keys = {key for key, _ in _walk(payload)}
    values = " ".join(str(v) for _, v in _walk(payload) if isinstance(v, str))
    assert not (keys & {"ms", "latency_ms", "duration_ms", "nodes", "edges"})
    assert "ms" not in keys
    assert "node" not in values.lower() and "cạnh" not in values


# ------------------------------------------------------------------ GET /api/monitor-page (BE mới, tự mount)
def _make_page_site(tmp_path: Path, *, probes=None, raw: dict | None = None) -> dict:
    """Site + router /api/monitor-page mount đúng như wave tích hợp sẽ mount trong
    `create_app` (xem docstring `monitor_api.py` + `test_monitor_page.py`): chèn route
    trước `/{path:path}` catch-all. Router này CHƯA có trong `create_app` thật —
    xem test lỗ hổng tích hợp ở cuối file."""
    site = _make_site(tmp_path, raw if raw is not None
                      else _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10}))
    app = site["app"]
    router = create_monitor_router(site["ctx"], None, None, probes=probes)
    before = len(app.routes)
    app.include_router(router)
    new_routes = app.routes[before:]
    del app.routes[before:]
    catch_all = next(i for i, r in enumerate(app.routes)
                     if getattr(r, "path", "") == "/{path:path}")
    for offset, route in enumerate(new_routes):
        app.routes.insert(catch_all + offset, route)
    return site


@pytest.fixture
def page_site(tmp_path):
    return _make_page_site(tmp_path)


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


def _page(site, headers):
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _service(payload, service_id):
    return next(s for s in payload["services"] if s["id"] == service_id)


def test_monitor_page_shape_11_services_18_edges(page_site):
    """Đúng contract task: 11 dịch vụ + trạng thái + ms + 18 cạnh có bằng chứng.
    `uptime_ms` luôn null kèm ghi chú (không bịa thời gian chạy — xem `monitor_api.py`)."""
    headers = signed_in(page_site)
    payload = _page(page_site, headers)
    assert set(payload) == {"generated_at", "services", "edges", "costs", "alerts", "notes"}
    assert payload["generated_at"]
    assert [s["id"] for s in payload["services"]] == list(SERVICE_IDS)
    assert len(payload["services"]) == 11
    for service in payload["services"]:
        assert set(service) == {"id", "label", "status", "latency_ms", "uptime_ms",
                                "uptime_note", "last_error", "detail", "source"}
        assert service["status"] in ("ok", "down", "unknown", "not_configured")
        assert service["label"] and service["detail"] and service["source"]
        assert service["uptime_ms"] is None
        assert service["uptime_note"].startswith("chưa có dữ liệu thật")
        assert service["latency_ms"] is None or isinstance(service["latency_ms"], (int, float))
    assert len(payload["edges"]) == 18 and len(EDGES) == 18
    seen: set[tuple[str, str]] = set()
    ids = set(SERVICE_IDS)
    for edge in payload["edges"]:
        assert set(edge) == {"from", "to", "label", "evidence"}
        assert edge["from"] in ids and edge["to"] in ids
        assert edge["from"] != edge["to"]                    # không có cạnh tự nối
        assert edge["label"] and edge["evidence"]            # mỗi cạnh có code chứng minh
        assert (edge["from"], edge["to"]) not in seen        # không trùng cạnh có hướng
        seen.add((edge["from"], edge["to"]))
    assert payload["notes"] and any("14 ngày" in note for note in payload["notes"])


def test_monitor_page_latency_ms_only_where_a_probe_answers(tmp_path):
    """ms chỉ có ở dịch vụ có đầu đo trả thời gian: gateway (gọi /status có bấm giờ),
    web (đọc store có bấm giờ), postgres (chạy pg_isready có bấm giờ — kể cả khi
    unknown). Nhóm worker / trình duyệt / kho / ntfy không có đầu đo ms → null."""
    page_site = _make_page_site(tmp_path, raw=_raw_temporal_down(tmp_path))
    headers = signed_in(page_site)
    payload = _page(page_site, headers)
    assert _service(payload, "gateway")["status"] == "ok"
    assert isinstance(_service(payload, "gateway")["latency_ms"], (int, float))
    assert _service(payload, "web")["status"] == "ok"
    assert isinstance(_service(payload, "web")["latency_ms"], (int, float))
    assert _service(payload, "temporal")["status"] == "down"   # endpoint trỏ tới cổng loopback đóng
    assert _service(payload, "temporal")["latency_ms"] is None
    assert _service(payload, "postgres")["status"] == "unknown"
    assert isinstance(_service(payload, "postgres")["latency_ms"], (int, float))
    for service_id in ("relay", "runpod", "kaggle", "sandbox", "kaggle_browser",
                       "knowledge", "ntfy"):
        assert _service(payload, service_id)["latency_ms"] is None, service_id


def test_monitor_page_costs_match_monitor_and_rule_states(page_site):
    """Bảng gộp trong /api/monitor-page là đúng phép tính của /api/monitor (cùng
    `_workers_and_values`), và rule nào cũng kèm giá trị hiện tại + over → trạng thái
    Chưa chạm / Đã chạm / Vượt theo ngữ nghĩa FE."""
    headers = signed_in(page_site)
    _spend(page_site, "openrouter", 0.5)                     # cost_day_pct 50.0%
    _spend(page_site, "openrouter", 1.5, ts=NOW - DAY)       # cost_month_pct 20.0%
    _gateway_run(page_site, "kaggle-han", 5400.0)            # kaggle_quota_pct 5.0%
    _spend(page_site, "runpod", 1.975, kind="pod", hours=2.5)
    for worker_id, metric, threshold in (("openrouter", "cost_day_pct", 50),
                                         ("kaggle-han", "kaggle_quota_pct", 6.25)):
        created = page_site["client"].post("/api/monitor/alerts", headers=headers, json={
            "worker_id": worker_id, "metric": metric, "threshold": threshold})
        assert created.status_code == 201, created.text
    payload = _page(page_site, headers)
    monitor = _monitor(page_site, headers)
    assert payload["costs"]["workers"] == monitor["workers"]
    assert payload["costs"]["totals"] == monitor["totals"] == {"today_usd": 2.475, "month_usd": 3.975}
    rules = {(r["worker_id"], r["metric"]): r for r in payload["alerts"]["rules"]}
    assert rules[("openrouter", "cost_day_pct")]["value"] == 50.0
    assert rules[("openrouter", "cost_day_pct")]["over"] is True
    assert threshold_state(50.0, 50.0) == "Vượt"
    assert rules[("kaggle-han", "kaggle_quota_pct")]["value"] == 5.0
    assert rules[("kaggle-han", "kaggle_quota_pct")]["over"] is False
    assert threshold_state(5.0, 6.25) == "Đã chạm"
    assert payload["alerts"]["active_count"] == 1
    assert payload["alerts"]["ntfy_configured"] is False
    assert payload["alerts"]["latest_alert"] is None        # đọc trang không kích hoạt


def test_monitor_page_read_is_read_only(page_site):
    """Đọc /api/monitor-page KHÔNG kích hoạt rule và KHÔNG ghi lịch sử — kích hoạt
    chỉ thuộc về `POST /api/monitor/alerts/check` (và job 5 phút)."""
    headers = signed_in(page_site)
    created = page_site["client"].post("/api/monitor/alerts", headers=headers, json={
        "worker_id": "openrouter", "metric": "cost_day_pct", "threshold": 50})
    assert created.status_code == 201, created.text
    _spend(page_site, "openrouter", 0.5)                     # 50.0% — đang vượt ngưỡng
    first = _page(page_site, headers)
    second = _page(page_site, headers)
    assert first["alerts"]["history"] == [] and second["alerts"]["history"] == []
    assert first["alerts"]["active_count"] == 1             # báo đang vượt, không kích hoạt
    check = page_site["client"].post("/api/monitor/alerts/check", headers=headers, json={})
    assert check.status_code == 200, check.text
    assert len(check.json()["fired"]) == 1
    assert len(_page(page_site, headers)["alerts"]["history"]) == 1


def test_monitor_page_has_no_14_day_cost(page_site):
    """Không còn dữ liệu "Chi phí 14 ngày": toàn bộ payload /api/monitor-page không
    nhắc tới 14 ngày (chỉ có ghi chú khẳng định chuỗi 14 ngày đã bỏ)."""
    headers = signed_in(page_site)
    _spend(page_site, "openrouter", 0.5)
    payload = _page(page_site, headers)
    text = json.dumps(payload, ensure_ascii=False)
    assert "14 ngày" not in text.replace("Không có chuỗi chi phí 14 ngày", "")
    assert "14-day" not in text and "14d" not in text
    assert "days" not in payload and "days" not in payload["costs"]
    assert set(payload["costs"]) == {"workers", "gpu_quota", "totals"}


def test_monitor_page_needs_a_session(page_site):
    assert page_site["client"].get("/api/monitor-page").status_code == 401


def test_monitor_page_gateway_down_still_reports_costs_equal_to_monitor(page_site):
    """Gateway chết: dịch vụ gateway + 3 nhóm worker đều down, nhưng bảng chi vẫn báo
    (bằng đúng /api/monitor lúc gateway chết) — trang không trắng vì gateway chết."""
    page_site["gateway"].down = True
    headers = signed_in(page_site)
    _spend(page_site, "openrouter", 0.5)
    payload = _page(page_site, headers)
    assert _service(payload, "gateway")["status"] == "down"
    assert _service(payload, "gateway")["last_error"] is not None
    for service_id in ("relay", "runpod", "kaggle"):
        assert _service(payload, service_id)["status"] == "down", service_id
    assert payload["costs"]["workers"] == _monitor(page_site, headers)["workers"]
    assert payload["costs"]["totals"] == {"today_usd": 0.5, "month_usd": 0.5}


# ------------------------------------------------------------------ bảng gộp: chi theo worker đúng cách tính từng loại
def test_merged_table_relay_cost_and_cap_pct(site):
    """Relay: chi ngày/tháng từ sổ chi; % trần = chi/trần, làm tròn 1 chữ số.
    Trần ngày 1 USD, trần tháng 10 USD."""
    headers = signed_in(site)
    _spend(site, "openrouter", 0.8)                          # hôm nay: 0.80 / 1 → 80.0%
    _spend(site, "openrouter", 1.2, ts=NOW - DAY)            # hôm qua, cùng tháng: tháng 2.00 / 10 → 20.0%
    relay = _by_id(_monitor(site, headers))["openrouter"]["relay"]
    assert relay["price"] == {"input": 0.25, "output": 2.0}
    assert relay["caps"] == {"daily_usd": 1.0, "monthly_usd": 10.0}
    assert (relay["cap_pct_day"], relay["cap_pct_month"]) == (80.0, 20.0)
    # Trần relay là ngưỡng 100%: 80.0% = đúng mốc 80% → Đã chạm (FE đổi sang vàng).
    assert threshold_state(relay["cap_pct_day"], 100.0) == "Đã chạm"


def test_merged_table_kaggle_7_day_window_boundary(site):
    """Kaggle: "đã dùng" là journal gateway 7 ngày qua — chạy đúng 7 ngày trước vẫn tính,
    chạy 7 ngày + 1 giây trước thì không (biên `ts < since` trong monitor.py)."""
    headers = signed_in(site)
    _gateway_run(site, "kaggle-han", 3600.0, ts=NOW - 7 * DAY)        # đúng biên: tính
    _gateway_run(site, "kaggle-han", 9999.0, ts=NOW - 7 * DAY - 1)    # quá biên 1 giây: bỏ
    _gateway_run(site, "kaggle-han", 1800.0)                          # hôm nay: tính
    kaggle = _by_id(_monitor(site, headers))["kaggle-han"]["kaggle"]
    assert kaggle == {"quota_gpu_seconds": 108000, "used_gpu_seconds": 5400.0,
                      "remaining_gpu_seconds": 102600.0, "pct_used": 5.0,
                      "used_source": "journal"}


def test_merged_table_runpod_hours_exclude_relay_charge_and_last_month(site):
    """RunPod: giờ thuê chỉ từ record `kind == "pod"` trong tháng này; tiền thuê tháng là
    toàn bộ chi tháng của worker (gồm cả khoản relay 0.5 — ngữ nghĩa này do monitor.py
    đặt: `cost_month_usd` = spend tháng, không phải giờ × giá giờ)."""
    headers = signed_in(site)
    _spend(site, "runpod", 1.975, kind="pod", hours=2.5)
    _spend(site, "runpod", 1.185, kind="pod", hours=1.5)
    _spend(site, "runpod", 9.99, ts=LAST_MONTH, kind="pod", hours=3.0)   # tháng trước: bỏ
    _spend(site, "runpod", 0.5)                                 # khoản relay: không tính giờ
    pod = _by_id(_monitor(site, headers))["runpod"]["runpod"]
    assert pod == {"price_hour": 0.79, "running_hours_month": 4.0,
                   "cost_month_usd": 3.66, "running": True}


def test_merged_table_totals_exclude_last_month(site):
    headers = signed_in(site)
    _spend(site, "kaggle-han", 0.5)
    _spend(site, "openrouter", 1.25)
    _spend(site, "runpod", 2.0)
    _spend(site, "openrouter", 10.0, ts=LAST_MONTH)          # tháng trước: không vào tổng
    payload = _monitor(site, headers)
    assert payload["totals"] == {"today_usd": 3.75, "month_usd": 3.75}
    assert _by_id(payload)["openrouter"]["spend"] == {"today_usd": 1.25, "month_usd": 1.25}


def test_cap_pct_boundaries_drive_yellow_and_red(site):
    """Ba mốc % trần ngày mà FE đổi màu thanh (Monitor.tsx `CapProgress`: >=80 vàng,
    >=100 đỏ): backend phải trả đúng 79.9 / 80.0 / 100.0, không làm tròn lên mốc."""
    headers = signed_in(site)
    _spend(site, "openrouter", 0.799)
    assert _by_id(_monitor(site, headers))["openrouter"]["relay"]["cap_pct_day"] == 79.9
    _spend(site, "openrouter", 0.001)
    assert _by_id(_monitor(site, headers))["openrouter"]["relay"]["cap_pct_day"] == 80.0
    _spend(site, "openrouter", 0.2)
    assert _by_id(_monitor(site, headers))["openrouter"]["relay"]["cap_pct_day"] == 100.0


def test_no_14_day_cost_anywhere(site):
    """Không còn dữ liệu "Chi phí 14 ngày": payload /api/monitor không có trường/cửa sổ
    14 ngày nào, và source FE/BE/i18n cũng không nhắc tới 14 ngày (Kaggle là 7 ngày,
    RunPod là tháng này)."""
    headers = signed_in(site)
    payload = _monitor(site, headers)
    keys = {str(key) for key, _ in _walk(payload)}
    text = json.dumps(payload, ensure_ascii=False)
    assert not any("14" in key for key in keys)
    assert "14 ngày" not in text and "14-day" not in text and "14d" not in text
    for rel in ("poc/kaggle_worker/web/monitor.py", "web/src/pages/Monitor.tsx",
                "web/src/pages/MonitorAlerts.tsx", "web/src/i18n/vi.ts", "web/src/i18n/en.ts"):
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert "14 ngày" not in source and "14-day" not in source, rel
    assert "7 ngày qua" in (ROOT / "web/src/i18n/vi.ts").read_text(encoding="utf-8")


# ------------------------------------------------------------------ ngưỡng/cảnh báo: Chưa chạm / Đã chạm / Vượt qua API
def test_threshold_states_via_alerts_api(site):
    """Hai rule, ba trạng thái cùng lúc (ngữ nghĩa FE — xem `threshold_state`):
    openrouter `cost_day_pct` ngưỡng 50, chi 0.50 → 50.0% = Vượt → rule đang vượt
    ngưỡng (active) và kích hoạt 1 lần khi vừa chạm; kaggle-han `kaggle_quota_pct`
    ngưỡng 6.25, dùng 5.0% = đúng 80% ngưỡng → Đã chạm (chưa active, chưa kích hoạt);
    một ngưỡng 80 cho cùng giá trị 5.0% thì là Chưa chạm. Chi thêm → 60% = Vượt →
    vẫn active nhưng KHÔNG kích hoạt lại (chỉ kích hoạt khi vượt từ dưới lên)."""
    headers = signed_in(site)
    create = site["client"].post("/api/monitor/alerts", headers=headers, json={
        "worker_id": "openrouter", "metric": "cost_day_pct", "threshold": 50})
    assert create.status_code == 201, create.text
    create2 = site["client"].post("/api/monitor/alerts", headers=headers, json={
        "worker_id": "kaggle-han", "metric": "kaggle_quota_pct", "threshold": 6.25})
    assert create2.status_code == 201, create2.text

    _spend(site, "openrouter", 0.5)                          # 50.0% — bằng ngưỡng
    _gateway_run(site, "kaggle-han", 5400.0)                 # quota 5.0% — 80% ngưỡng 6.25
    check = site["client"].post("/api/monitor/alerts/check", headers=headers, json={})
    assert check.status_code == 200, check.text
    assert check.json()["active_count"] == 1                 # chỉ rule 50% đang vượt ngưỡng
    assert len(check.json()["fired"]) == 1
    assert threshold_state(50.0, 50.0) == "Vượt"
    assert threshold_state(5.0, 6.25) == "Đã chạm"
    assert threshold_state(5.0, 80.0) == "Chưa chạm"

    _spend(site, "openrouter", 0.1)                          # 60.0% — trên ngưỡng
    check2 = site["client"].post("/api/monitor/alerts/check", headers=headers, json={})
    assert check2.json()["active_count"] == 1
    assert check2.json()["fired"] == []                      # ở trên ngưỡng: không kích hoạt lại
    assert threshold_state(60.0, 50.0) == "Vượt"

    history = _alerts(site, headers)["history"]
    assert len(history) == 1 and history[0]["value"] == 50.0
    assert history[0]["threshold"] == 50.0 and history[0]["notified"] is False
    assert _monitor(site, headers)["alerts_active"] == 1


# ------------------------------------------------------------------ e2e tối thiểu qua TestClient (thay Playwright)
def test_no_playwright_web_e2e_infra(site):
    """Ghi rõ: repo chưa có hạ tầng e2e Playwright cho web — `web/package.json` không có
    `@playwright/test`, không có thư mục `web/e2e`, không có file Playwright nào
    trong `web/tests`. Vì vậy test e2e tối thiểu dưới đây chạy qua TestClient thay
    thế (3 lệnh gọi FE thật sự làm).

    `web/tests` ĐƯỢC PHÉP tồn tại từ wave 3.5 (lane K): chỉ chứa test đơn vị
    `node --test` cho helper thuần (`knowledge-pending.test.ts`), không phải
    hạ tầng Playwright — nên cổng khóa đúng tiền đề (không file Playwright)
    thay vì khóa sự tồn tại của thư mục."""
    pkg = json.loads((ROOT / "web" / "package.json").read_text(encoding="utf-8"))
    assert "@playwright/test" not in pkg.get("devDependencies", {})
    assert "@playwright/test" not in pkg.get("dependencies", {})
    assert not (ROOT / "web" / "e2e").exists()
    tests_dir = ROOT / "web" / "tests"
    if tests_dir.exists():
        playwright_files = [
            p for p in tests_dir.rglob("*")
            if p.is_file() and (".spec." in p.name or "playwright" in p.read_text(encoding="utf-8", errors="ignore"))
        ]
        assert playwright_files == []


def test_giam_sat_page_flow_via_testclient(site):
    """Luồng tối thiểu của trang Giám sát, qua đúng các endpoint FE gọi:
    mở trang (health + bảng gộp + cảnh báo đều 200) → thấy sức khỏe và bảng gộp →
    bấm 1 node (kaggle-han) thấy chi tiết của nó (quota Kaggle + chi + trạng thái sống).
    Lệnh gọi thứ tư của FE, `GET /api/monitor/services`, trên app thật nay đã mount
    router nên trả 200 (trước wave tích hợp nó 404 và FE rơi về `deriveServices` —
    xem `test_monitor_page_route_not_mounted_in_app` ở cuối file, nay cũng xanh)."""
    headers = signed_in(site)
    _spend(site, "openrouter", 0.5)
    _gateway_run(site, "kaggle-han", 3600.0)

    doctor = _doctor(site, headers)
    monitor = _monitor(site, headers)
    alerts = _alerts(site, headers)
    assert doctor["status"] in ("ok", "needs_attention")
    assert set(monitor) == {"workers", "gpu_quota", "totals", "alerts_active"}
    assert set(alerts) == {"rules", "history", "ntfy_configured"}
    assert site["client"].get("/api/monitor/services", headers=headers).status_code == 200

    node = _by_id(monitor)["kaggle-han"]                     # bấm 1 node: kaggle-han
    assert node["alive"] is True and node["type"] == "kaggle" and node["brand"] == "Kaggle"
    assert node["relay"] is None and node["runpod"] is None
    assert node["kaggle"] == {"quota_gpu_seconds": 108000, "used_gpu_seconds": 3600.0,
                              "remaining_gpu_seconds": 104400.0, "pct_used": 3.3,
                              "used_source": "journal"}
    assert node["spend"] == {"today_usd": 0.0, "month_usd": 0.0}
    assert monitor["totals"] == {"today_usd": 0.5, "month_usd": 0.5}

    # Route FE của trang tồn tại và trỏ đúng component Monitor.
    app_tsx = (ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    assert "{ path: 'giam-sat'" in app_tsx and "page: Monitor" in app_tsx
    assert "from './pages/Monitor'" in app_tsx or 'from "./pages/Monitor"' in app_tsx


# ------------------------------------------------------------------ lỗ hổng tích hợp còn lại (chờ wave tích hợp mount router vào app.py)
# Chỉ còn test mount ở dưới là ĐỎ trên app thật (cấm sửa app.py ở lane này);
# services + cạnh đã xanh lại ở mức router standalone / FE (wave 2).
def test_monitor_page_route_not_mounted_in_app(site):
    """`GET /api/monitor-page` trên app thật: wave tích hợp đã mount router
    (`app.py` có `include_router` cho nó) — kiểm thật: 200 + 11 dịch vụ.
    (Tên test giữ nguyên từ lúc router chưa mount; khẳng định nay là đã mount.)"""
    headers = signed_in(site)
    response = site["client"].get("/api/monitor-page", headers=headers)
    assert response.status_code == 200, response.text
    assert len(response.json()["services"]) == 11


def test_monitor_services_endpoint_serves_fe(page_site):
    """`GET /api/monitor/services` — endpoint dự phòng mà `fetchServices()` thử sau
    `/api/monitor-page` (`Monitor.api.ts`): router (wave 2) đã có endpoint này, test
    mount router đúng như wave tích hợp sẽ mount trong `create_app` (xem
    `_make_page_site`). Trên app thật endpoint này nay cũng 200 vì wave tích hợp
    đã mount router — xem `test_monitor_page_route_not_mounted_in_app` (nay xanh).
    Khi endpoint này có, FE không rơi về `deriveServices` (latency/uptime "—")."""
    headers = signed_in(page_site)
    response = page_site["client"].get("/api/monitor/services", headers=headers)
    assert response.status_code == 200, response.text
    assert len(response.json()["services"]) == 11
    assert [s["id"] for s in response.json()["services"]] == list(SERVICE_IDS)


def _fe_defs_block():
    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    start = source.index("export const SERVICE_DEFS")
    return source[start:source.index("\n]\n", start)]


def test_fe_renders_be_edges_not_hardcoded():
    """Danh sách cạnh CHUẨN là của BE (wave 2 quyết): FE không còn tự định nghĩa
    danh sách cạnh nào — `Monitor.api.ts` không có `SERVICE_EDGES`, mà
    `fetchMonitorGraph` đọc `edges` từ `GET /api/monitor-page` (chuẩn hóa id
    `kaggle_browser` → `kaggle-browser`, chỉ giữ cạnh nối node đã biết) và
    `Monitor.tsx` truyền đúng cạnh đó xuống `MonitorMap` (2D/3D vẽ từ prop
    `edges`). Khi endpoint chưa có, bản đồ vẽ node không có đường nối + ghi rõ
    là fallback — không bịa thêm cạnh nào. Phía BE, `EDGES` vẫn là 18 cạnh có
    hướng, mỗi cạnh kèm evidence (đã kiểm shape ở `test_monitor_page.py`)."""
    api_source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    assert "SERVICE_EDGES" not in api_source
    assert "fetchMonitorGraph" in api_source
    assert "edges" in api_source and "/api/monitor-page" in api_source
    assert "normalizeMonitorPage" in api_source
    for rel in ("web/src/pages/Monitor.tsx", "web/src/pages/MonitorMap.tsx",
                "web/src/pages/MonitorMap2D.tsx", "web/src/pages/MonitorMap3D.tsx"):
        assert "SERVICE_EDGES" not in (ROOT / rel).read_text(encoding="utf-8"), rel
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    assert "fetchMonitorGraph" in tsx and "edges={edges}" in tsx
    assert "Chưa có dữ liệu cạnh từ BE" in tsx
    assert len(EDGES) == 18
    assert len({(f, t) for f, t, _label, _evidence in EDGES}) == 18  # có hướng, không trùng
    assert all(label and evidence for _f, _t, label, evidence in EDGES)


def test_fe_normalizes_be_service_ids():
    """Lệch id ĐÃ được bắc cầu trong FE: `normalizeMonitorPage` (`Monitor.api.ts`)
    đổi `kaggle_browser` → `kaggle-browser`, các id BE còn lại trùng nguyên văn với
    FE `SERVICE_DEFS` — tra cứu theo id sau chuẩn hóa không lệch node nào."""
    import re

    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    assert "id === 'kaggle_browser' ? 'kaggle-browser'" in source
    fe_ids = set(re.findall(r"id: '([^']+)'", _fe_defs_block()))
    assert set(SERVICE_IDS) - {"kaggle_browser"} <= fe_ids
    assert "kaggle-browser" in fe_ids


def test_fe_normalizes_be_status_vocabulary():
    """Lệch từ vựng trạng thái ĐÃ được bắc cầu trong FE: `normalizeMonitorPage`
    ánh xạ ok → healthy, down → error, còn lại (unknown/not_configured) → unknown —
    mọi trạng thái BE đều rơi vào `ServiceStatus` của FE."""
    import re

    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    assert "s === 'ok' ? 'healthy'" in source
    assert "s === 'down' ? 'error'" in source
    fe_statuses = set(re.findall(r"'([^']+)'", re.search(
        r"export type ServiceStatus = ([^;]+);", source).group(1)))
    be_map = {"ok": "healthy", "down": "error", "unknown": "unknown", "not_configured": "unknown"}
    assert set(be_map.values()) <= fe_statuses
    assert set(be_map) == {"ok", "down", "unknown", "not_configured"}


def test_fe_normalizes_monitor_services_fallback():
    """Nhánh dự phòng /api/monitor/services cũng phải chuẩn hóa như /api/monitor-page.

    Hồi quy (review wave 3): trước đây nhánh này trả thẳng payload thô của BE về
    `deriveServices` — status 'ok'/'down'/'not_configured' không có trong
    `STATUS_COLOR` (màu node vỡ) và `last_error` dạng object render thành
    "[object Object]" trong khung chi tiết, vì `fetchMonitorGraph` chỉ gọi
    `normalizeMonitorPage` ở nhánh /api/monitor-page. Nay cả hai nhánh đều qua
    `normalizeServices` (cùng dạng thô: status BE, id 'kaggle_browser',
    last_error object, uptime_ms null).
    """

    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    assert "function normalizeServices" in source
    block = source[source.index("export async function fetchMonitorGraph"):]
    services_branch = block[block.index("'/api/monitor/services'"):]
    services_branch = services_branch[:services_branch.index("return null")]
    assert "normalizeServices(" in services_branch
    assert "return { services, edges: null }" not in services_branch
