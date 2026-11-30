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
    EDGES, SERVICE_IDS, Probes, create_router)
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
    cổng loopback đóng — xem `_raw_temporal_down`); Postgres is unknown (no direct probe from the web process);
    sandbox is not configured (raw_config has no sandbox)."""
    site = _make_site(tmp_path, raw=_raw_temporal_down(tmp_path))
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
    assert "không có đầu đo trực tiếp" in _service(payload, "postgres")["detail"]
    assert _service(payload, "sandbox")["status"] == "not_configured"
    assert _service(payload, "knowledge")["status"] == "ok"
    assert _service(payload, "knowledge")["detail"] == "0 tài liệu trong kho"
    assert _service(payload, "ntfy")["status"] == "not_configured"
    # Uptime is honestly absent everywhere: no service exposes its start time.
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


def test_monitor_services_endpoint_returns_11_services(site):
    """GET /api/monitor/services — the thin FE fallback: the same 11 live-probed
    services as /api/monitor-page, no edges/costs/alerts. The page must never fall
    back to deriveServices (latency "—") while the monitor router is mounted."""
    signed_in(site)
    response = site["client"].get("/api/monitor/services")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {"services"}
    assert [s["id"] for s in payload["services"]] == list(SERVICE_IDS)
    for service in payload["services"]:
        assert set(service) == {"id", "label", "status", "latency_ms", "uptime_ms",
                                "uptime_note", "last_error", "detail", "source"}
        assert service["status"] in ("ok", "down", "unknown", "not_configured")
    # Same services as the page (this call recorded one probe round, so the page
    # read right after it already sees stored history — see the test below).
    page = site["client"].get("/api/monitor-page").json()
    assert [s["id"] for s in page["services"]] == [s["id"] for s in payload["services"]]
    assert [s["status"] for s in page["services"]] == [s["status"] for s in payload["services"]]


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


def test_store_health_enriches_uptime_note_on_second_read(site):
    """The first read has no stored history (honest "chưa có dữ liệu thật"); it
    records its live probes, so the second read reports the stored uptime — the
    store is the health history, the live probe stays the current status."""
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
    """Deterministic probes: Temporal answers, docker answers, browser present."""
    probes = Probes(tcp=lambda h, p, t: (True, 12.5),
                    run=lambda cmd, t: (0, "28.0.0\n"),
                    browser_missing=lambda: "",
                    list_documents=lambda state_dir: [{"id": "a"}, {"id": "b"}],
                    user_count=lambda store: 3)
    raw = _raw(tmp_path, relay_caps={"daily_usd": 1, "monthly_usd": 10})
    raw["sandbox"] = {"image": "kite-sandbox:latest", "network": "kite-sandbox-net"}
    site = _make_site(tmp_path, probes=probes, raw=raw)
    signed_in(site)
    payload = site["client"].get("/api/monitor-page").json()
    temporal = _service(payload, "temporal")
    assert temporal["status"] == "ok" and temporal["latency_ms"] == 12.5
    sandbox = _service(payload, "sandbox")
    assert sandbox["status"] == "ok"
    assert "docker server 28.0.0" in sandbox["detail"]
    assert "image kite-sandbox:latest có sẵn" in sandbox["detail"]
    browser = _service(payload, "kaggle_browser")
    assert browser["status"] == "ok"
    assert "chưa có dữ liệu thật" in browser["detail"]
    assert _service(payload, "knowledge")["detail"] == "2 tài liệu trong kho"
    assert _service(payload, "postgres")["status"] == "ok"   # injected tcp answers
