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
  ok/down → healthy/error (còn lại → unknown). Cạnh: BE trả về thì dùng cạnh BE;
  BE chưa trả (endpoint chưa có / trả rỗng) thì `Monitor.tsx` dùng `FALLBACK_EDGES`
  — bản sao nguyên văn 18 cạnh của BE (đổi theo gap 9.7 REDO-100, đảo quyết wave 2
  "chưa có endpoint thì vẽ node không có đường nối"; xem
  `test_fe_renders_be_edges_not_hardcoded`).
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
    EDGES, SERVICE_IDS, PgProbe, Probes, create_router as create_monitor_router)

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
        # Lỗi/cảnh báo nào cũng phải nói cách sửa (web dịch lệnh CLI của
        # doctor.py sang hướng dẫn cho chủ máy — test_doctor_web_payload_*).
        assert isinstance(problem["fix"], str)
    assert isinstance(payload["ok"], list)
    assert not (set(payload["ok"]) & {p["check"] for p in payload["problems"]})
    assert isinstance(payload["gpu_quota"], dict)
    # Khóa quota GPU (nếu có) phải là worker trong bảng /api/monitor.
    assert set(payload["gpu_quota"]) <= set(_by_id(_monitor(site, headers)))


def test_doctor_web_payload_has_no_cli_commands_or_paths(site, monkeypatch):
    """Luật UI 6 (Pha 4 vòng 3): chữ doctor cho CLI chứa lệnh shell + đường
    dẫn file; payload web phải dịch sang hướng dẫn cho chủ máy. doctor()
    của MCP giữ nguyên văn (agent vẫn hành động được) — test này chỉ khóa
    tầng web."""
    from poc.kaggle_worker import doctor as doctor_mod

    checks = [
        doctor_mod.Check("bản đồ code (graphify)", doctor_mod.WARN,
                         "chưa cài: task chạy không có bản đồ code",
                         '"$(command -v uv || echo ~/.local/bin/uv)" pip install '
                         '--python .venv/bin/python -e ".[codemap,kaggle]"'),
        doctor_mod.Check("token worker kaggle-p3", doctor_mod.FAIL,
                         "thiếu file /home/han/kite/secrets/kaggle-p3.token",
                         "kite worker token kaggle-p3"),
        doctor_mod.Check("gateway", doctor_mod.FAIL,
                         "không gọi được http://127.0.0.1:8787/status: Connection refused",
                         "sudo systemctl status kite-gateway; journalctl -u kite-gateway -n 50"),
        doctor_mod.Check("docker", doctor_mod.FAIL,
                         "Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
                         "sudo systemctl status docker; user phải thuộc nhóm docker"),
        doctor_mod.Check("cấu hình", doctor_mod.WARN,
                         "/home/han/kite/config.yaml: 2 worker (kaggle-p3, relay-1)",
                         ""),
    ]
    monkeypatch.setattr(doctor_mod, "run_checks", lambda config, config_path: checks)
    headers = signed_in(site)
    payload = _doctor(site, headers)
    text = json.dumps(payload, ensure_ascii=False)
    for banned in ("pip install", "kite worker token", "sudo ", "journalctl",
                   "chmod", "/home/han", "/var/run/docker.sock", ".venv/bin"):
        assert banned not in text, banned
    by_check = {p["check"]: p for p in payload["problems"]}
    assert by_check["token worker kaggle-p3"]["fix"] == "Tạo lại token cho worker kaggle-p3 ở trang Worker"
    assert by_check["token worker kaggle-p3"]["detail"] == "thiếu file secret kaggle-p3.token"
    assert by_check["cấu hình"]["detail"] == "2 worker (kaggle-p3, relay-1)"
    assert by_check["docker"]["detail"] == "không chạy được docker trên máy Kite"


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
def _pg_down_probes() -> Probes:
    """Postgres không kết nối được, tất định: truy vấn pg_postmaster_start_time()
    thất bại + pg_isready dự phòng không trả lời (unknown ngoài Compose,
    uptime null) — không phụ thuộc Postgres của máy chạy test."""
    return Probes(
        pg_uptime=lambda ctx: PgProbe(
            ok=False, error="127.0.0.1:5432/postgres: OperationalError: connection refused"),
        run=lambda cmd, t: (2, "postgres:5432 - no response"))


def _make_page_site(tmp_path: Path, *, probes=None, raw: dict | None = None) -> dict:
    """Site + router /api/monitor-page mount đúng như wave tích hợp mount trong
    `create_app` (xem docstring `monitor_api.py` + `test_monitor_page.py`): chèn route
    trước `/{path:path}` catch-all. Wave tích hợp ĐÃ mount router thật (không
    probes) trong `create_app` nên phải gỡ mount đó ra trước — nếu không route
    thật đăng ký trước sẽ shadow router probes và test thấy probe thật thay vì
    probe đã tiêm (cùng cách gỡ ở `test_monitor_page._make_site`)."""
    site = _make_site(tmp_path, raw if raw is not None
                      else _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10}))
    app = site["app"]

    def _is_mounted_monitor_placeholder(route):
        orig = getattr(route, "original_router", None)
        return (type(route).__name__ == "_IncludedRouter" and orig is not None
                and any(getattr(sub, "path", "") in ("/api/monitor-page", "/api/monitor/services")
                        for sub in orig.routes))

    app.routes[:] = [r for r in app.routes if not _is_mounted_monitor_placeholder(r)]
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
    # Postgres tiêm không kết nối được: các test shape/latency khẳng định
    # unknown + uptime null tất định, không phụ thuộc Postgres của máy chạy.
    return _make_page_site(tmp_path, probes=_pg_down_probes())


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
    `uptime_ms` null kèm ghi chú ở mọi dịch vụ trong fixture này (Postgres
    tiêm không kết nối được nên không có thời gian chạy thật — không bịa số;
    trường hợp Postgres chạy + uptime thật khóa ở
    `test_monitor_services_postgres_healthy_with_real_uptime` và
    `test_monitor_page.py`)."""
    headers = signed_in(page_site)
    payload = _page(page_site, headers)
    # "limits": trần chi phí toàn hệ gộp trong payload (system + progress)
    # để trang không gọi endpoint limits riêng (V4-8b).
    assert set(payload) == {"generated_at", "services", "edges", "costs", "alerts", "notes", "limits"}
    assert set(payload["limits"]) == {"system", "progress"}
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
    web (đọc store có bấm giờ), postgres (pg_isready dự phòng có bấm giờ — kể cả
    khi unknown vì truy vấn pg_postmaster_start_time() tiêm thất bại). Nhóm
    worker / trình duyệt / kho / ntfy không có đầu đo ms → null."""
    page_site = _make_page_site(tmp_path, probes=_pg_down_probes(),
                                raw=_raw_temporal_down(tmp_path))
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
    assert ("from './pages/Monitor'" in app_tsx or 'from "./pages/Monitor"' in app_tsx
            or "import('./pages/Monitor')" in app_tsx)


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
    # The services endpoint returns FE ids (kaggle-browser, not kaggle_browser —
    # the normalized contract, monitor_api.normalize_service).
    fe_ids = ["kaggle-browser" if s == "kaggle_browser" else s for s in SERVICE_IDS]
    assert [s["id"] for s in response.json()["services"]] == fe_ids
    assert isinstance(response.json()["edges"], list) and len(response.json()["edges"]) == 18


def test_monitor_services_postgres_healthy_with_real_uptime(tmp_path):
    """Postgres đang chạy -> node Khỏe + thời gian chạy thật: probe truy vấn
    pg_postmaster_start_time() thành công thì /api/monitor-page trả ok +
    uptime_ms > 0 và /api/monitor/services trả healthy + uptime_seconds —
    FE (`normalizeServices` + `STATUS_COLOR`) vẽ vòng xanh + `duration()`
    từ đúng hai trường này. Hồi quy của lane s3g: trước đây probe chỉ chạy
    pg_isready -h postgres nên Postgres thật ở 127.0.0.1 bị xếp Chưa rõ."""
    probes = Probes(pg_uptime=lambda ctx: PgProbe(
        ok=True, uptime_seconds=3723.5, started_at="2026-12-02T02:34:12-05:00",
        latency_ms=4.2, target="127.0.0.1:5432/postgres"))
    page_site = _make_page_site(tmp_path, probes=probes)
    headers = signed_in(page_site)
    postgres = _service(_page(page_site, headers), "postgres")
    assert postgres["status"] == "ok"
    assert postgres["uptime_ms"] == 3723500.0
    assert "thời gian chạy thật" in postgres["uptime_note"]
    services = page_site["client"].get("/api/monitor/services", headers=headers).json()
    normalized = next(s for s in services["services"] if s["id"] == "postgres")
    assert normalized["status"] == "healthy"
    assert normalized["uptime_seconds"] == 3723.5
    assert normalized["latency_ms"] == 4.2


def test_monitor_services_postgres_unreachable_stays_unknown(page_site):
    """3g nhánh dự phòng ở tầng FE: Postgres không kết nối được (probe tiêm
    thất bại + pg_isready không trả lời, ngoài Compose) thì node giữ Chưa rõ
    + uptime null ở cả hai endpoint — không bịa thời gian chạy. Latency vẫn
    là số đo thật quanh lần probe thất bại."""
    headers = signed_in(page_site)
    postgres = _service(_page(page_site, headers), "postgres")
    assert postgres["status"] == "unknown"
    assert postgres["uptime_ms"] is None
    assert isinstance(postgres["latency_ms"], (int, float))
    services = page_site["client"].get("/api/monitor/services", headers=headers).json()
    normalized = next(s for s in services["services"] if s["id"] == "postgres")
    assert normalized["status"] == "unknown"
    assert normalized["uptime_seconds"] is None
    assert isinstance(normalized["latency_ms"], (int, float))


def test_monitor_services_postgres_live_probe_when_available(tmp_path):
    """3g trên Postgres thật của máy chạy test (probe mặc định, không tiêm):
    kết nối được thì cả hai endpoint phải Khỏe + uptime > 0 với ghi chú
    pg_postmaster_start_time; không kết nối được thì skip trung thực —
    nhánh tất định đã khóa bằng probe mock ở
    test_monitor_services_postgres_healthy_with_real_uptime, không giả lập
    kết quả live."""
    page_site = _make_page_site(tmp_path)
    headers = signed_in(page_site)
    postgres = _service(_page(page_site, headers), "postgres")
    if not (isinstance(postgres["uptime_ms"], (int, float)) and postgres["uptime_ms"] > 0):
        pytest.skip(f"Postgres không kết nối được trên máy chạy test "
                    f"(status={postgres['status']}, uptime_ms={postgres['uptime_ms']})")
    assert postgres["status"] == "ok"
    assert "thời gian chạy thật" in postgres["uptime_note"]
    services = page_site["client"].get("/api/monitor/services", headers=headers).json()
    normalized = next(s for s in services["services"] if s["id"] == "postgres")
    assert normalized["status"] == "healthy"
    assert normalized["uptime_seconds"] > 0
    assert abs(normalized["uptime_seconds"] - postgres["uptime_ms"] / 1000) < 120


def _fe_defs_block():
    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    start = source.index("export const SERVICE_DEFS")
    return source[start:source.index("\n]\n", start)]


def test_fe_renders_be_edges_not_hardcoded():
    """Danh sách cạnh CHUẨN là của BE: `fetchMonitorGraph` đọc `edges` từ
    `GET /api/monitor-page` (chuẩn hóa id `kaggle_browser` → `kaggle-browser`,
    chỉ giữ cạnh nối node đã biết) và `Monitor.tsx` truyền đúng cạnh đó xuống
    `MonitorMap` (2D/3D vẽ từ prop `edges`) — BE trả về thì dùng cạnh BE.
    ĐỔI theo gap 9.7 (REDO-100, đảo quyết wave 2 "chưa có endpoint thì vẽ node
    không có đường nối"): khi BE chưa trả cạnh (endpoint chưa có / trả rỗng),
    `Monitor.tsx` dùng `FALLBACK_EDGES` — BẢN SAO NGUYÊN VĂN 18 cạnh của BE
    (`monitor_api.EDGES`, chỉ đổi id `kaggle_browser` → `kaggle-browser` như
    `normalizeMonitorPage`), KHÔNG tự bịa thêm cạnh nào; bản đồ không bao giờ
    mất hết cạnh. `Monitor.api.ts` vẫn không có `SERVICE_EDGES` (không có danh
    sách cạnh chuẩn thứ hai). Phía BE, `EDGES` vẫn là 18 cạnh có hướng, mỗi cạnh
    kèm evidence (đã kiểm shape ở `test_monitor_page.py`)."""
    import re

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
    assert "Chưa có dữ liệu cạnh từ BE" not in tsx
    assert "FALLBACK_EDGES" in tsx
    # Fallback phải là bản sao nguyên văn EDGES của BE (chỉ chuẩn hóa id).
    fallback = re.findall(
        r"\{ from: '([^']+)', to: '([^']+)', label: '([^']*)', evidence: '([^']*)' \}", tsx)
    be = [(f.replace("kaggle_browser", "kaggle-browser"), t.replace("kaggle_browser", "kaggle-browser"), label, ev)
          for f, t, label, ev in EDGES]
    assert fallback == be
    assert len(EDGES) == 18
    assert len({(f, t) for f, t, _label, _evidence in EDGES}) == 18  # có hướng, không trùng
    assert all(label and evidence for _f, _t, label, evidence in EDGES)


def test_fe_normalizes_be_service_ids():
    """Lệch id ĐÃ được bắc cầu trong FE: `normalizeMonitorPage` (`Monitor.api.ts`)
    đổi `kaggle_browser` → `kaggle-browser`, các id BE còn lại trùng nguyên văn với
    FE `SERVICE_DEFS` — tra cứu theo id sau chuẩn hóa không lệch node nào."""
    import re

    # normalizeId sống ở monitorNormalize.ts từ U5 Pha 4 (module thuần để test node khóa được).
    source = (ROOT / "web" / "src" / "pages" / "monitorNormalize.ts").read_text(encoding="utf-8")
    assert "id === 'kaggle_browser' ? 'kaggle-browser'" in source
    fe_ids = set(re.findall(r"id: '([^']+)'", _fe_defs_block()))
    assert set(SERVICE_IDS) - {"kaggle_browser"} <= fe_ids
    assert "kaggle-browser" in fe_ids


def test_fe_normalizes_be_status_vocabulary():
    """Lệch từ vựng trạng thái ĐÃ được bắc cầu trong FE: `normalizeMonitorPage`
    ánh xạ ok → healthy, down → error, not_configured → off (V6-7: đã biết
    nguyên nhân thì badge là Tắt, không phải Chưa rõ), unknown → unknown —
    mọi trạng thái BE đều rơi vào `ServiceStatus` của FE. Từ REDO-100 lane
    giam-sat-log, `statusOf` còn pass-through giá trị ĐÃ chuẩn hóa
    (healthy/slow/error/off/unknown — xem
    `test_fe_normalizes_already_normalized_services`) nên test này khẳng định
    ánh xạ bằng dạng câu lệnh, không ghim dạng ternary cũ."""
    import re

    source = (ROOT / "web" / "src" / "pages" / "monitorNormalize.ts").read_text(encoding="utf-8")
    assert "if (s === 'ok') return 'healthy'" in source
    assert "if (s === 'down') return 'error'" in source
    assert "if (s === 'not_configured') return 'off'" in source
    fe_statuses = set(re.findall(r"'([^']+)'", re.search(
        r"export type ServiceStatus = ([^;]+);", source).group(1)))
    be_map = {"ok": "healthy", "down": "error", "unknown": "unknown", "not_configured": "off"}
    assert set(be_map.values()) <= fe_statuses
    assert set(be_map) == {"ok", "down", "unknown", "not_configured"}


def test_fe_normalizes_monitor_services_fallback():
    """Nhánh dự phòng /api/monitor/services cũng phải chuẩn hóa như /api/monitor-page.

    Hồi quy (review wave 3): trước đây nhánh này trả thẳng payload thô của BE về
    `deriveServices` — status 'ok'/'down'/'not_configured' không có trong
    `STATUS_COLOR` (màu node vỡ) và `last_error` dạng object render thành
    "[object Object]" trong khung chi tiết, vì `fetchMonitorGraph` chỉ gọi
    `normalizeMonitorPage` ở nhánh /api/monitor-page. Nay cả hai nhánh đều qua
    `normalizeServices` — NHƯNG hai endpoint trả hai dạng khác nhau: /api/monitor-page
    dạng thô (status BE, id 'kaggle_browser', last_error object, uptime_ms),
    /api/monitor/services ĐÃ chuẩn hóa (status FE, id 'kaggle-browser',
    last_error chuỗi, uptime_seconds) — xem `test_fe_normalizes_already_normalized_services`.
    """

    normalize_source = (ROOT / "web" / "src" / "pages" / "monitorNormalize.ts").read_text(encoding="utf-8")
    assert "function normalizeServices" in normalize_source
    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    block = source[source.index("export async function fetchMonitorGraph"):]
    services_branch = block[block.index("'/api/monitor/services'"):]
    services_branch = services_branch[:services_branch.index("return null")]
    assert "normalizeServices(" in services_branch
    assert "return { services, edges: null }" not in services_branch


def test_fe_normalizes_already_normalized_services():
    """`normalizeServices` phải IDEMPOTENT: giá trị ĐÃ chuẩn hóa đi qua nguyên vẹn.

    Hồi quy (lane giam-sat-log, REDO-100): lane BE đổi `GET /api/monitor/services`
    sang trả giá trị ĐÃ chuẩn hóa (status healthy/error/unknown, id
    'kaggle-browser', last_error chuỗi, uptime_seconds — xem
    `monitor_api.normalize_service`). `normalizeServices` cũ chỉ nhận dạng thô
    (statusOf chỉ map 'ok'/'down', last_error chỉ đọc `.message`) nên nhánh
    fallback này map mọi status đã chuẩn hóa thành 'unknown' và làm mất
    last_error chuỗi — đã chứng minh bằng chạy thật hàm TS qua node (repro:
    healthy → unknown, error → unknown, last_error chuỗi → null; xem
    lanes/giam-sat-log.md). Nay hàm pass-through: status FE giữ nguyên,
    last_error chuỗi giữ nguyên, uptime_seconds số giữ nguyên; nhánh fallback
    cũng dùng cạnh BE trả về (`normalizeEdges`) thay vì bỏ cạnh.
    """
    source = (ROOT / "web" / "src" / "pages" / "monitorNormalize.ts").read_text(encoding="utf-8")
    assert "function normalizeServices" in source
    # Pass-through trạng thái FE (không map lại thành 'unknown').
    for status in ("healthy", "slow", "error", "off", "unknown"):
        assert f"s === '{status}'" in source, status
    # Dạng thô vẫn map như cũ.
    assert "s === 'ok'" in source and "s === 'down'" in source
    # last_error chuỗi đi qua nguyên vẹn (không đọc .message của chuỗi).
    assert "typeof s.last_error === 'string'" in source
    # uptime_seconds số hữu hạn đi qua nguyên vẹn (không ép null).
    assert "finite(s.uptime_seconds)" in source and "Number.isFinite" in source
    # Nhánh fallback dùng cạnh BE trả về, không bỏ cạnh.
    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    block = source[source.index("export async function fetchMonitorGraph"):]
    services_branch = block[block.index("'/api/monitor/services'"):]
    services_branch = services_branch[:services_branch.index("return null")]
    assert "normalizeEdges(services.edges)" in services_branch


def test_fe_monitor_no_visible_scrollbar_mobile_stacked():
    """Luật không-thanh-cuộn của Thuận (27/11 + 29/11, test_no_scrollbar.py):
    CSS Giám sát không được hiện thanh cuộn ở bất kỳ đâu — V6-6 từng đặt
    `scrollbar-width: thin` + webkit hiện trên mobile để lộ cột bị cắt, vi
    phạm luật này. Pha 2 vòng 3 thay bằng xếp chồng bảng thành thẻ ở
    ≤640px (nhãn cột qua data-label): không cuộn ngang, không cắt chữ,
    không thanh cuộn. Test này ghim cả hai phía để không ai đưa thanh
    cuộn hiện trở lại lặng lẽ."""
    css = (ROOT / "web" / "src" / "pages" / "Monitor.css").read_text(encoding="utf-8")
    assert "scrollbar-width: thin" not in css
    assert "scrollbar-color" not in css
    assert "::-webkit-scrollbar-thumb" not in css
    assert "scrollbar-width: none" in css  # desktop: cuộn được nhưng không hiện thanh
    # Xếp chồng mobile: hàng thành thẻ + nhãn cột từ data-label.
    assert "attr(data-label)" in css
    assert ".monitor-table-wrap thead" in css
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    # Nhãn cột qua i18n (Pha 3 vòng 3: EN dịch đủ) — khóa + chữ VI trong từ điển.
    vi = (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    for key, label in (("monitor.cost.col-cost", "Chi phí"), ("monitor.cost.col-threshold", "Ngưỡng cảnh báo"),
                       ("monitor.cost.col-state", "Trạng thái"), ("monitor.cost.col-latest-alert", "Cảnh báo gần nhất")):
        assert f"data-label={{t('{key}')}}" in tsx, key
        assert f'"{key}": "{label}"' in vi, key


def test_fe_total_row_reads_system_limits():
    """Hàng "Toàn hệ thống" của bảng chi phí đọc ngưỡng toàn hệ như demo
    (catalog §9) thay vì luôn ghi "—" — nhưng từ limits GỘP trong payload
    /api/monitor-page (khối system + progress cùng hình dạng GET
    /api/settings/limits), không fetch limits riêng nữa (V4-8b: fetch riêng
    làm tập endpoint khởi tạo của trang tăng 4→5 SPA). Monitor.tsx truyền
    graph.data.limits vào buildCostRows; Monitor.api.ts dựng chữ ngưỡng
    ("Chi tháng đạt … trần …", "Chi ngày vượt …") + trạng thái chạm/vượt
    theo warn_pct. Chưa đặt trần hệ thống nào thì trạng thái là "Chưa đặt
    ngưỡng" (none), không giả "Chưa chạm". Route GET /api/settings/limits
    giữ nguyên cho trang Cài đặt."""
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    assert "getLimits" not in tsx and "/api/settings/limits" not in tsx
    assert "graph.data?.limits" in tsx
    source = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    assert "/api/settings/limits" not in source
    assert "normalizeLimits" in source and "spend_month_pct" in source
    assert "function systemThreshold" in source
    # Chữ ngưỡng qua i18n (Pha 3 vòng 3) — mẫu VI nằm trong từ điển.
    vi = (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    assert "monitor.system.month-warn" in source and "monitor.system.day-over" in source
    assert "Chi tháng đạt {pct}% trần ${cap}" in vi and "Chi ngày vượt ${cap}" in vi
    assert "threshold: sys.text" in source and "thresholdState: sys.state" in source
    # Trang Cài đặt vẫn đọc limits qua endpoint riêng của nó.
    settings_tsx = (ROOT / "web" / "src" / "pages" / "Settings.tsx").read_text(encoding="utf-8")
    assert "getLimits" in settings_tsx


def test_fe_monitor_initial_endpoints_exclude_settings_limits():
    """Tập endpoint khởi tạo của trang Giám sát (đếm bằng nguồn FE): đúng 4
    endpoint API lúc mở trang — /api/monitor, /api/system/doctor,
    /api/monitor/alerts và /api/monitor-page (fetchMonitorGraph thử trước;
    /api/monitor/services chỉ là dự phòng khi monitor-page không trả).
    GET /api/settings/limits không còn trong tập này (trước gộp: 5, là
    endpoint +1 so với baseline V4-7 mà V4-8b đo được); trần chi phí đi
    trong payload monitor-page. Mọi useLoad của trang vẫn poll 30s."""
    import re

    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    direct = re.findall(r"get<[^>]+>\('([^']+)'\)", tsx)
    assert direct == ["/api/monitor", "/api/system/doctor", "/api/monitor/alerts"], direct
    assert tsx.count("useLoad(") == 4
    assert tsx.count(", [], 30000)") == 4
    api = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    graph_fn = api[api.index("export async function fetchMonitorGraph"):]
    graph_fn = graph_fn[:graph_fn.index("export async function fetchServices")]
    first = graph_fn.index("'/api/monitor-page'")
    fallback = graph_fn.index("'/api/monitor/services'")
    assert first < fallback
    initial = {*direct, "/api/monitor-page"}
    assert len(initial) == 4 and "/api/settings/limits" not in initial


def test_fe_detail_card_renders_before_data():
    """Thẻ chi tiết node hiện ngay từ khung hình đầu ở trạng thái "Chưa rõ"
    (deriveServices luôn trả đủ 11 node) — Loading chỉ còn khi mọi nguồn
    cùng lỗi. Trước Pha 2 vòng 3 thẻ chờ dữ liệu nên thẻ chi phí nhảy
    ~22px lúc dữ liệu về (khung xương cao khác thẻ thật, đo trên deploy)."""
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    assert "(doctor.error ?? monitor.error ?? graph.error)" in tsx
    assert "!d && !monitor.data && !graph.data && (doctor.error" in tsx
    # LỖI GẦN NHẤT kẹp 1 dòng như CHI TIẾT: lỗi dài xuống dòng làm thẻ cao
    # thêm ~22px lúc dữ liệu về (đo Pha 2 vòng 3) — cả hai cột phải kẹp.
    assert tsx.count("monitor-detail-clamp") >= 2


def test_fe_3d_colors_sync_after_build():
    """Màu node 3D đồng bộ theo dữ liệu mới nhất sau khi dựng cảnh xong:
    bước dựng đọc trạng thái tươi từ servicesRef (không theo ảnh chụp lúc
    effect bắt đầu) và finishBuild gọi applyData trước khung hình đầu.
    Hồi quy Pha 2 vòng 3: dữ liệu về giữa lúc dựng làm node giữ màu xám
    "chưa rõ" (canvas 0 pixel màu trạng thái khi API nhanh, đúng khi API
    chậm) vì applyData bỏ qua node chưa dựng."""
    source = (ROOT / "web" / "src" / "pages" / "MonitorMap3D.tsx").read_text(encoding="utf-8")
    assert "servicesRef.current.find((x) => x.id === b.id)" in source
    finish = source[source.index("const finishBuild"):]
    finish = finish[:finish.index("schedule()", finish.index("applyData()"))]
    assert "applyData()" in finish


# ------------------------------------------------------------------ Pha 3 vòng 3, mảng B (review độc lập)
def test_monitor_page_down_service_has_no_stored_latency(page_site):
    """Dịch vụ DOWN không được hiện latency của lần đo cũ đã lưu: monitor_store
    từng điền latency_ms từ lần đo trước khi đầu đo lần này không trả số, và
    FE hiện số đó như phản hồi hiện tại (đo thật Pha 3 vòng 3 trên deploy:
    gateway down mà payload ghi latency_ms=284). Latency chỉ có khi đầu đo
    lần này thật sự trả lời; down → null (FE hiện "—"). Đồng thời lỗi gateway
    phải ghi rõ đã thử lại 1 lần (V6-7b) để trang nói đúng cơ chế."""
    headers = signed_in(page_site)
    up = _page(page_site, headers)
    assert _service(up, "gateway")["status"] == "ok"
    assert isinstance(_service(up, "gateway")["latency_ms"], (int, float))
    page_site["gateway"].down = True
    down = _page(page_site, headers)
    gateway = _service(down, "gateway")
    assert gateway["status"] == "down"
    assert gateway["latency_ms"] is None, gateway["latency_ms"]
    assert "đã thử lại 1 lần" in gateway["last_error"]["message"]
    assert gateway["detail"] == "không gọi được gateway /status"


def test_fe_monitor_graph_polls_for_live_node_truth():
    """Đồ thị node (/api/monitor-page) phải poll như doctor/monitor/alerts:
    trước Pha 3 vòng 3 useLoad của graph không có chu kỳ nên trạng thái node
    đóng băng từ lúc mở trang — gateway chết giữa chừng hay trình duyệt vừa
    mở ở trang khác đều không đổi node cho tới khi tải lại trang (tấn công
    double Pha 3: node Gateway không xuống sau 75s)."""
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    assert "useLoad(() => fetchMonitorGraph(), [], 30000)" in tsx


def test_fe_monitor_page_fully_translated_en():
    """EN: toàn trang Giám sát dịch đủ — nhãn trạng thái node, ngưỡng, tên
    node, tiêu đề cột/bảng, chữ chi phí và chi tiết node suy từ doctor đều
    qua i18n (trước Pha 3 vòng 3 Monitor.tsx/Monitor.api.ts ghi cứng tiếng
    Việt nên EN vẫn sót gần hết trang). Chữ BE trả (detail/last_error của
    monitor_api + doctor) dịch qua bảng mẫu ở Monitor.i18n.ts; đổi ngôn ngữ
    phải tính lại node/bảng (language nằm trong deps của useMemo)."""
    tsx = (ROOT / "web" / "src" / "pages" / "Monitor.tsx").read_text(encoding="utf-8")
    api = (ROOT / "web" / "src" / "pages" / "Monitor.api.ts").read_text(encoding="utf-8")
    i18n_ts = (ROOT / "web" / "src" / "pages" / "Monitor.i18n.ts").read_text(encoding="utf-8")
    vi = (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    en = (ROOT / "web" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")
    # Không còn chữ Việt ghi cứng trong JSX của trang (chú thích code được phép).
    for hard in ('<Title order={5}>Sức khỏe hệ thống</Title>', '>Phản hồi<', '>Thời gian chạy<',
                 '>Lỗi gần nhất<', 'data-label="Chi phí"', 'data-label="Ngưỡng cảnh báo"'):
        assert hard not in tsx, hard
    for key in ("monitor.health.title-full", "monitor.detail.latency", "monitor.detail.uptime",
                "monitor.detail.detail", "monitor.detail.last-error", "monitor.cost.title-full",
                "monitor.cost.col-worker", "monitor.cost.col-cost", "monitor.cost.col-threshold",
                "monitor.cost.col-state", "monitor.cost.col-latest-alert",
                "monitor.status.healthy", "monitor.status.slow", "monitor.status.error",
                "monitor.status.off", "monitor.status.unknown",
                "monitor.threshold.none", "monitor.threshold.below",
                "monitor.threshold.touched", "monitor.threshold.over",
                "monitor.node.kaggle-browser", "monitor.node.knowledge"):
        assert f'"{key}"' in vi and f'"{key}"' in en, key
    # Nhãn trạng thái/ngưỡng + tên node + chữ chi phí đi qua translate/useT.
    assert "monitor.status." in api and "monitor.threshold." in api
    assert "monitor.node." in api
    assert "translateBeText" in i18n_ts and "translateBeText" in api
    assert "language" in tsx.split("const nodes = useMemo")[1].split(")")[0] or "[doctor.data, monitor.data, alerts.data, graph.data, language]" in tsx
