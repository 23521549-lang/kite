"""Lane API A8 (Pha 4 vòng 3): hợp đồng Monitor/System.

Chuẩn: skill kiem-thu-12-loai (API: mã đúng hợp đồng, 0 endpoint 500 cho dữ
liệu hợp lệ, 0 secret rò). Ngưỡng đăng ký: pha4/nguong-dang-ky.md. Báo cáo:
fix-ui-evidence/vong3/pha4/api-a8.md.

Phạm vi: GET /api/monitor + /api/monitor-page (nodes/graph/costs/alerts) +
/api/monitor/services; alert thresholds (POST/DELETE/check) + ngưỡng lưu trữ
monitor_store + trần settings/limits; GET /api/overview + 8 route con;
GET /api/spend; GET /api/health; /api/system/doctor|update|cleanup|restart;
GET /api/settings/backup. Tấn công biên: ngưỡng âm/NaN/Infinity (token JSON
thô), khoảng lịch sử lạ (days/limit), restart services lạ/rỗng/trùng, backup
khi config hỏng (YAML/JSON/thiếu file), và dữ liệu hỏng (journal, alerts.json,
spend.sqlite3, gateway lạ, DB ngưỡng sửa tay) không thành 500, không phá JSON.

A2/A3/A4 đã khóa phần cơ bản của các bề mặt này; file này khóa chỗ còn thiếu
và kiểm lại cổng restart 409 đọc toàn store không thoái cấp. App thật qua
TestClient (auth+CSRF thật), gateway/ops/restart/quota là double điều khiển
được; không deploy, không mạng thật.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import update as update_mod  # noqa: E402
from poc.kaggle_worker.config import load_config  # noqa: E402
from poc.kaggle_worker.journal import Journal  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.relay import SpendLedger  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore, StoreError  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import GatewayDown, WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from poc.kaggle_worker.web.monitor_alerts import load_state  # noqa: E402
from poc.kaggle_worker.web.monitor_store import MonitorStore, breached  # noqa: E402
from poc.kaggle_worker.web.overview_store import recent_events  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402
from tests.poc.kaggle_worker.test_web_settings import (  # noqa: E402
    NTFY_TOPIC_URL, WORKER_TOKEN, FakeRestart)

RELAY = "relay-openai"
POD = "relay-pod"
KAGGLE = "kaggle-han"
API_KEY = "sk-a8-marker-key-001"
KAGGLE_TOKEN = "KGAT_secret"          # raw_config writes this into the secret file
MARKERS = (WORKER_TOKEN, API_KEY, KAGGLE_TOKEN, NTFY_TOPIC_URL, SECRET, PASSWORD)


# ------------------------------------------------------------------ harness
class A8Gateway(FakeGateway):
    """FakeGateway với /status điều khiển được (lạ hình dạng, sập, lỗi lạ)."""

    _DEFAULT = object()

    def __init__(self):
        super().__init__()
        self.status_payload: object = A8Gateway._DEFAULT
        self.status_exc: BaseException | None = None

    async def __call__(self, method, path, body):
        if path == "/status" and (self.status_payload is not A8Gateway._DEFAULT
                                  or self.status_exc is not None):
            self.calls.append((method, path, body))
            if self.status_exc is not None:
                raise self.status_exc
            return self.status_payload
        return await super().__call__(method, path, body)


class A8Ops(FakeOps):
    """FakeOps với doctor/update/cleanup/list_tasks điều khiển được."""

    def __init__(self, scheduler_db: Path | None = None):
        super().__init__(scheduler_db)
        self.doctor_report: object = {"status": "ok", "fail": 0, "warn": 0,
                                      "problems": [], "ok": ["cấu hình"], "gpu_quota": {}}
        self.doctor_exc: BaseException | None = None
        self.doctor_calls = 0
        self.update_plan: object = {"behind": 0, "commits": [], "head": "abc", "target": "abc",
                                    "dirty": [], "notebook_changed": False}
        self.update_run: object = {"started": True, "queued": False, "log": "update.log"}
        self.update_exc: BaseException | None = None
        self.update_calls: list[tuple] = []
        self.cleanup_report: object = {"days": 7.0, "folders": 0, "size": "0 B",
                                       "biggest": [], "removed": False}
        self.cleanup_exc: BaseException | None = None
        self.cleanup_calls: list[tuple] = []
        self.tasks: object = [
            {"task_id": "chat-1", "state": "LEASED", "task_type": "coding", "goal": "sửa lỗi"},
            {"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding", "goal": "cũ"}]
        self.tasks_exc: BaseException | None = None

    async def doctor(self):
        self.doctor_calls += 1
        if self.doctor_exc is not None:
            raise self.doctor_exc
        return self.doctor_report

    async def update_kite(self, confirm=False, refresh=False):
        self.update_calls.append((confirm, refresh))
        if self.update_exc is not None:
            raise self.update_exc
        return self.update_run if confirm else self.update_plan

    async def cleanup(self, confirm=False, days=7):
        self.cleanup_calls.append((confirm, days))
        if self.cleanup_exc is not None:
            raise self.cleanup_exc
        # Gương luật clamp của KiteOps.cleanup thật (mcp_server): ngày không
        # hữu hạn -> KiteToolError; ngoài 1..3650 -> kẹp và báo lại số đã chạy.
        try:
            days = float(days)
        except (TypeError, ValueError):
            raise KiteToolError("days phải là số ngày") from None
        if not math.isfinite(days):
            raise KiteToolError("days phải là số hữu hạn")
        days = max(1.0, min(days, 3650.0))
        return {**self.cleanup_report, "days": days, "removed": bool(confirm)}

    async def list_tasks(self, limit=10):
        if self.tasks_exc is not None:
            raise self.tasks_exc
        return list(self.tasks)[:limit] if isinstance(self.tasks, list) else self.tasks


class A8Restart(FakeRestart):
    def __init__(self):
        super().__init__()
        self.result: object = None              # None -> FakeRestart mặc định
        self.exc: BaseException | None = None

    async def __call__(self, services):
        self.calls.append(list(services))
        if self.exc is not None:
            raise self.exc
        if self.result is not None:
            return self.result
        return {"ok": True, "services": list(services)}


def _relay_provider(secrets: Path) -> dict:
    return {"id": RELAY, "adapter": "relay", "enabled": True, "owner": "han",
            "model": "gpt-x", "models": [], "capabilities": ["coding"],
            "quota": {"gpu_seconds": 0, "concurrency": 1},
            "relay": {"kind": "openai", "base_url": "https://api.example.test/v1",
                      "price": {"input": 1.0, "output": 2.0},
                      "caps": {"daily_usd": 10.0, "monthly_usd": 100.0}},
            "secrets": {"api_key": f"file:{secrets / 'api_key_relay'}"}}


def _pod_provider(secrets: Path) -> dict:
    return {"id": POD, "adapter": "relay", "enabled": True, "owner": "han",
            "model": "gpt-x", "models": [], "capabilities": ["coding"],
            "quota": {"gpu_seconds": 0, "concurrency": 1},
            "relay": {"kind": "openai", "base_url": "https://pod-1-8000.proxy.runpod.net/v1",
                      "price": {"input": 0.0, "output": 0.0},
                      "caps": {"daily_usd": 50.0, "monthly_usd": 500.0},
                      "pod": {"provider": "runpod", "id": "abc1234", "port": 8000,
                              "price_hour": 0.5}},
            "secrets": {"api_key": f"file:{secrets / 'api_key_relay'}",
                        "runpod_api_key": f"file:{secrets / 'runpod_api_key_relay-pod'}"}}


def make_a8_site(tmp_path: Path) -> dict:
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "worker_token_kaggle-han").write_text(WORKER_TOKEN + "\n")
    (secrets / "api_key_relay").write_text(API_KEY + "\n")
    (secrets / "runpod_api_key_relay-pod").write_text("rp-a8-marker\n")
    (secrets / "ntfy_topic").write_text(NTFY_TOPIC_URL + "\n")
    raw["providers"].append(_relay_provider(secrets))
    raw["providers"].append(_pod_provider(secrets))
    raw["notify"] = {"ntfy": f"file:{secrets / 'ntfy_topic'}", "near_cap_pct": 80}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(secrets / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway, restart = A8Ops(), A8Gateway(), A8Restart()
    quota_state: dict = {"value": {KAGGLE: {"status": "ok", "detail": "GPU 10h/30h"}}, "exc": None}

    async def quota():
        if quota_state["exc"] is not None:
            raise quota_state["exc"]
        return quota_state["value"]

    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _c: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05, restart=restart, quota=quota,
                     ledger_factory=lambda: SpendLedger(
                         Journal(tmp_path / "journal").read("spend"),
                         clock=lambda: clock["now"]))
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    site = {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "restart": restart, "clock": clock, "path": tmp_path, "config": config_path,
            "quota": quota_state}
    ctx.config()      # ấm cache config trước khi test thay _ops/_config_path
    return site


@pytest.fixture
def site(tmp_path):
    # Vào TestClient bằng with để vòng lặp sự kiện sống xuyên các request:
    # không vào thì mỗi request một portal riêng, task nền làm mới trạng thái
    # Tổng quan (stale-while-revalidate) bị hủy khi portal đóng — CI chậm
    # thua cuộc đua này và số chi không bao giờ cập nhật.
    built = make_a8_site(tmp_path)
    with built["client"]:
        yield built


def signed_in(site: dict) -> dict:
    site["clock"]["now"] += 31
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


# ------------------------------------------------------------------ helpers
def _strict(response) -> object:
    """Thân response là JSON chặt: không token NaN/Infinity (trình duyệt parse được)."""
    def _bad(token):
        raise AssertionError(f"JSON không chặt: {token} trong {response.text[:200]}")
    return json.loads(response.text, parse_constant=_bad)


def _error(response, status: int) -> str:
    assert response.status_code == status, response.text
    body = _strict(response)
    if status == 422:                       # envelope A10: {"error", "detail": [...]}
        assert isinstance(body.get("error"), str) and body["error"], body
        assert isinstance(body.get("detail"), list) and body["detail"], body
        return body["error"]
    assert set(body) == {"error"}, body
    assert isinstance(body["error"], str) and body["error"]
    return body["error"]


def _ok(response, status: int = 200):
    assert response.status_code == status, response.text
    assert response.status_code != 500
    return _strict(response)


def _no_secrets(site: dict, *texts: str) -> None:
    blob = "\n".join(texts)
    for marker in MARKERS:
        assert marker not in blob, f"secret lọt: {marker[:12]}..."
    assert "secrets/" not in blob
    assert str(site["path"]) not in blob, "đường dẫn máy chủ lọt trong response"


def _audit_text(site: dict) -> str:
    return json.dumps(site["store"].audit_rows(), ensure_ascii=False, default=str)


def _day(offset_days: float = 0) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(NOW + offset_days * 86400))


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _journal(site: dict, name: str, records: list) -> Path:
    jdir = site["path"] / "journal"
    jdir.mkdir(exist_ok=True)
    path = jdir / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _spend_record(worker: str, usd, ts: float = NOW, **extra) -> dict:
    return {"worker": worker, "usd": usd, "ts": ts, "at": _iso(ts), **extra}


def _alerts_file(site: dict, state: dict) -> Path:
    mdir = site["path"] / "monitor"
    mdir.mkdir(exist_ok=True)
    path = mdir / "alerts.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def _raw_post(site: dict, path: str, headers: dict, raw: bytes):
    return site["client"].post(path, headers={**headers, "Content-Type": "application/json"},
                                content=raw)


GET_ROUTES = ("/api/monitor", "/api/monitor-page", "/api/monitor/services",
              "/api/monitor/alerts", "/api/overview", "/api/overview/cards",
              "/api/overview/spend-by-brand", "/api/overview/gpu-quota",
              "/api/overview/activity", "/api/overview/recent-tasks",
              "/api/overview/recent-events", "/api/overview/office",
              "/api/overview/summary", "/api/spend", "/api/system/doctor",
              "/api/system/update", "/api/system/cleanup", "/api/settings/backup",
              "/api/settings/limits", "/api/settings")


# ================================================================== Mảnh 1: Monitor lõi
def test_a8_monitor_happy_shapes_and_totals(site):
    """Ba mặt Monitor cùng một sự thật: workers/totals khớp nhau, graph 18
    cạnh/11 node, services đã chuẩn hóa đúng từ vựng FE, mọi số hữu hạn."""
    headers = signed_in(site)
    _journal(site, "spend", [_spend_record(RELAY, 1.5), _spend_record(RELAY, 0.5),
                             _spend_record(POD, 2.0, kind="pod", hours=4.0)])
    _journal(site, "gateway", [{"worker": KAGGLE, "run_s": 5400.0, "ts": NOW,
                                "outcome": "ok", "at": _iso(NOW)}])

    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    by_id = {w["id"]: w for w in monitor["workers"]}
    assert by_id[RELAY]["spend"] == {"today_usd": 2.0, "month_usd": 2.0}
    assert by_id[RELAY]["relay"]["cap_pct_day"] == 20.0
    assert by_id[KAGGLE]["kaggle"]["used_gpu_seconds"] == 5400.0
    assert by_id[KAGGLE]["kaggle"]["pct_used"] == 5.0
    assert by_id[POD]["runpod"]["running_hours_month"] == 4.0
    assert monitor["totals"] == {"today_usd": 4.0, "month_usd": 4.0}
    assert monitor["alerts_active"] == 0
    assert monitor["gpu_quota"][KAGGLE]["status"] == "ok"

    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert [s["id"] for s in page["services"]] == [
        "gateway", "web", "temporal", "postgres", "relay", "runpod", "kaggle",
        "sandbox", "kaggle_browser", "knowledge", "ntfy"]
    assert len(page["edges"]) == 18
    assert all(set(e) == {"from", "to", "label", "evidence"} for e in page["edges"])
    assert page["costs"]["workers"] == monitor["workers"]
    assert page["costs"]["totals"] == monitor["totals"]
    assert page["alerts"]["rules"] == [] and page["alerts"]["history"] == []
    # Trần chi phí toàn hệ gộp trong payload (trang Giám sát không gọi
    # /api/settings/limits riêng nữa): cùng khối system + progress với
    # endpoint settings/limits, mọi số hữu hạn.
    settings_limits = _ok(site["client"].get("/api/settings/limits", headers=headers))
    assert page["limits"]["system"] == settings_limits["system"]
    assert page["limits"]["progress"] == settings_limits["progress"]
    for block in (page["limits"]["system"], page["limits"]["progress"]):
        for value in block.values():
            assert value is None or isinstance(value, bool) or (
                isinstance(value, (int, float)) and math.isfinite(value)), block
    gateway_node = page["services"][0]
    assert gateway_node["status"] == "ok" and "1/1 worker sống" in gateway_node["detail"]
    for svc in page["services"]:
        for key in ("latency_ms", "uptime_ms"):
            value = svc[key]
            assert value is None or (isinstance(value, (int, float))
                                     and not isinstance(value, bool) and math.isfinite(value)), svc

    services = _ok(site["client"].get("/api/monitor/services", headers=headers))
    assert [s["id"] for s in services["services"]] == [
        "gateway", "web", "temporal", "postgres", "relay", "runpod", "kaggle",
        "sandbox", "kaggle-browser", "knowledge", "ntfy"]
    assert all(s["status"] in ("healthy", "error", "off", "unknown")
               for s in services["services"])
    assert all(isinstance(s["last_error"], (str, type(None))) for s in services["services"])
    assert isinstance(services["edges"], list) and len(services["edges"]) == 18
    assert services["services"][0]["status"] == "healthy"
    _no_secrets(site, json.dumps(page), json.dumps(monitor), json.dumps(services))


def test_a8_monitor_gateway_down_and_garbled_status(site):
    """Gateway sập/lạ hình dạng là trạng thái hiển thị, không phải 500/400:
    node gateway down, worker không sống, chi phí vẫn tính từ sổ."""
    headers = signed_in(site)
    _journal(site, "spend", [_spend_record(RELAY, 3.0)])

    site["gateway"].status_exc = GatewayDown("ConnectionRefused")
    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    assert monitor["totals"]["today_usd"] == 3.0
    assert all(w["alive"] is False for w in monitor["workers"])
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert page["services"][0]["status"] == "down"
    assert "đã thử lại 1 lần" in page["services"][0]["last_error"]["message"]
    services = _ok(site["client"].get("/api/monitor/services", headers=headers))
    assert services["services"][0]["status"] == "error"
    assert services["services"][0]["detail"]

    for payload in (["không", "phải", "dict"], "rác", 42, None,
                    {"workers": "không-phải-list"},
                    {"workers": [42, "x", {"alive": True}, {"worker_id": 7, "alive": True}],
                     "queued_jobs": "3", "running_jobs": float("inf")}):
        site["gateway"].status_exc = None
        site["gateway"].status_payload = payload
        page = _ok(site["client"].get("/api/monitor-page", headers=headers))
        node = page["services"][0]
        assert node["status"] in ("ok", "down"), (payload, node)
        overview = _ok(site["client"].get("/api/overview", headers=headers))
        assert overview["queued_jobs"] == 0 and overview["running_jobs"] == 0

    site["gateway"].status_payload = {"workers": [], "queued_jobs": 0, "running_jobs": 0}
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert page["services"][0]["status"] == "ok"
    assert "0/0 worker sống" in page["services"][0]["detail"]


def test_a8_monitor_garbled_worker_fields_are_normalized(site):
    """Trường gateway lạ (NaN heartbeat, running chuỗi, switch/start lồng
    khóa lạ) được chuẩn hóa: JSON chặt, không khóa lạ lọt vào hàng worker."""
    headers = signed_in(site)
    site["gateway"].status_payload = {
        "workers": [{"worker_id": KAGGLE, "alive": True, "busy": True, "running": "x",
                     "slots": float("inf"), "seconds_since_heartbeat": float("nan"),
                     "loaded_model": {"m": 1}, "version": 7, "draining": "yes",
                     "switch": {"on": "yes", "auto": 0, "api_key": API_KEY},
                     "launch": {"state": "running", "seconds": float("inf"),
                                "token": WORKER_TOKEN, "detail": "ok", "evil": {"k": 1}}}],
        "queued_jobs": 2, "running_jobs": 1}
    overview = _ok(site["client"].get("/api/overview", headers=headers))
    row = next(w for w in overview["workers"] if w["id"] == KAGGLE)
    assert row["running"] == 0 and row["slots"] == 0
    assert row["seconds_since_heartbeat"] is None
    assert row["loaded_model"] is None and row["version"] is None
    assert row["switch"] == {"on": True, "auto": False}
    assert row["start"]["state"] == "running" and row["start"]["seconds"] is None
    assert "evil" not in row["start"]
    # token trong launch là chế độ token của launcher ("per-launch"...), ở đây
    # gateway giả nhét giá trị secret thật: whitelist giữ khóa token nhưng
    # giá trị phải là chuỗi chế độ — khóa lạ evil bị loại, api_key trong
    # switch bị loại. Giá trị token giả này do gateway giả tự nhét, không
    # phải đường rò của web; web chỉ chép đúng khóa hợp đồng.
    assert row["start"]["token"] == WORKER_TOKEN
    office = _ok(site["client"].get("/api/overview/office", headers=headers))
    orow = next(w for w in office["workers"] if w["id"] == KAGGLE)
    assert orow["running"] == 0 and "evil" not in orow["start"]
    assert API_KEY not in json.dumps(overview) and API_KEY not in json.dumps(office)


def test_a8_journal_corruption_never_500s(site):
    """Dòng journal hỏng (usd list/chuỗi/NaN/âm, ts chuỗi/huge, worker thiếu,
    ngày rác, byte không UTF-8) bị bỏ từng dòng; dòng tốt vẫn tính đúng."""
    headers = signed_in(site)
    good = _spend_record(RELAY, 1.5)
    _journal(site, "spend", [
        good,
        _spend_record(RELAY, [1]), _spend_record(RELAY, "abc"),
        _spend_record(RELAY, float("nan")), _spend_record(RELAY, float("inf")),
        _spend_record(RELAY, True), _spend_record(RELAY, -5.0),
        {"worker": RELAY, "usd": 2.0, "ts": "abc", "at": _iso(NOW)},
        {"worker": RELAY, "usd": 2.0, "ts": 1e30, "at": _iso(NOW)},
        {"usd": 3.0, "ts": NOW, "at": _iso(NOW)},
        {"worker": RELAY, "usd": 4.0, "ts": NOW, "at": "không-phải-ngày"},
        {"worker": "", "usd": 4.0, "ts": NOW, "at": _iso(NOW)},
    ])
    _journal(site, "gateway", [
        {"worker": KAGGLE, "run_s": 60.0, "ts": NOW, "outcome": "ok", "at": _iso(NOW)},
        {"worker": KAGGLE, "run_s": "x", "ts": NOW, "outcome": "ok"},
        {"worker": KAGGLE, "run_s": float("inf"), "ts": NOW, "outcome": "error", "error": "boom"},
        {"worker": KAGGLE, "run_s": 30.0, "ts": float("nan"), "outcome": "ok"},
        {"worker": KAGGLE, "run_s": 30.0, "ts": "abc", "outcome": "ok"},
    ])

    spend = _ok(site["client"].get("/api/spend", headers=headers))
    # /api/spend xếp ngày theo `at`: dòng ts=1e30 (at tốt) được tính, dòng
    # ts="abc" bị cửa sổ đọc journal loại (ts hỏng coi như 0), dòng at hỏng
    # bị loại. Sổ chi của Monitor xếp theo ts: dòng at hỏng (ts tốt) vẫn
    # tính, ts hỏng bị bỏ -> 1.5 + 4.0 = 5.5.
    assert spend["days"] == [{"day": _day(), "workers": {RELAY: 3.5}, "usd": 3.5}]
    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    by_id = {w["id"]: w for w in monitor["workers"]}
    assert by_id[RELAY]["spend"]["today_usd"] == 5.5
    # run_s: dòng 60s (ts tốt) + dòng 30s ts chuỗi (coi như dòng cũ không
    # ts, vẫn tính theo luật monitor) = 90; inf bị bỏ, ts NaN bị loại.
    assert by_id[KAGGLE]["kaggle"]["used_gpu_seconds"] == 90.0
    overview = _ok(site["client"].get("/api/overview", headers=headers))
    assert overview["spend"]["today_usd"] == 5.5
    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert cards["spend_today_usd"] == 5.5
    events = _ok(site["client"].get("/api/overview/recent-events", headers=headers))
    assert all(e["run_s"] is None or math.isfinite(e["run_s"]) for e in events["events"])
    assert all(e["ts"] is None or math.isfinite(e["ts"]) for e in events["events"])

    # Byte không UTF-8 trong journal: dòng tốt còn nguyên, dòng hỏng bị bỏ.
    jdir = site["path"] / "journal"
    (jdir / "spend.jsonl").write_bytes(
        json.dumps(_spend_record(RELAY, 2.5)).encode() + b"\n\xff\xfe bad\n")
    spend = _ok(site["client"].get("/api/spend", headers=headers))
    assert spend["days"][0]["usd"] == 2.5
    _ok(site["client"].get("/api/monitor", headers=headers))

    # Thư mục journal bị chặn bởi file: đọc trả rỗng, không 500.
    (jdir / "gateway.jsonl").unlink()
    (jdir / "gateway.jsonl").mkdir()
    _ok(site["client"].get("/api/monitor-page", headers=headers))
    _ok(site["client"].get("/api/overview/recent-events", headers=headers))


def test_a8_spend_days_range_matrix(site):
    """Khoảng ngày lạ: kẹp 1..400, sai kiểu 422, không bao giờ 500."""
    headers = signed_in(site)
    _journal(site, "spend", [_spend_record(RELAY, 1.0), _spend_record(RELAY, 2.0, NOW - 40 * 86400)])
    for query, expected_days in (("days=31", 1), ("days=0", 1), ("days=-5", 1),
                                 ("days=99999", 2), ("days=400", 2), ("days=1", 1)):
        body = _ok(site["client"].get(f"/api/spend?{query}", headers=headers))
        assert len(body["days"]) == expected_days, query
    for query in ("days=abc", "days=1.5", "days=", "days=1e3"):
        _error(site["client"].get(f"/api/spend?{query}", headers=headers), 422)
    body = _ok(site["client"].get("/api/spend?days=999999999999999999999", headers=headers))
    assert len(body["days"]) == 2


def test_a8_quota_passthrough_is_finite(site):
    """Quota chép nguyên văn nhưng số không hữu hạn thành null ở mọi mặt;
    quota sập -> null + ghi chú, không 500."""
    headers = signed_in(site)
    site["quota"]["value"] = {KAGGLE: {"status": "ok", "used": float("inf"),
                                       "nested": [float("nan"), 1.5]}}
    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    assert monitor["gpu_quota"][KAGGLE]["used"] is None
    assert monitor["gpu_quota"][KAGGLE]["nested"] == [None, 1.5]
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert page["costs"]["gpu_quota"][KAGGLE]["used"] is None
    overview = _ok(site["client"].get("/api/overview", headers=headers))
    assert overview["gpu_quota"][KAGGLE]["used"] is None
    quota = _ok(site["client"].get("/api/overview/gpu-quota", headers=headers))
    assert quota["kaggle_cli"][KAGGLE]["used"] is None

    site["quota"]["exc"] = RuntimeError("kaggle cli down")
    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    assert monitor["gpu_quota"] is None
    quota = _ok(site["client"].get("/api/overview/gpu-quota", headers=headers))
    assert quota["kaggle_cli"] is None and "chưa có dữ liệu thật" in quota["note"]


# ================================================================== Mảnh 2: Alerts/thresholds
def test_a8_alert_create_threshold_matrix(site):
    """Ngưỡng tạo rule: âm/NaN/Infinity/chuỗi/bool/thiếu/sai metric -> 400;
    0 và 1e308 hợp lệ; worker lạ/khóa lạ -> 400 và không ghi gì."""
    headers = signed_in(site)
    create = lambda body: site["client"].post("/api/monitor/alerts", json=body, headers=headers)  # noqa: E731
    base = {"worker_id": RELAY, "metric": "cost_day_pct", "threshold": 80}
    for bad in ({**base, "threshold": -1}, {**base, "threshold": -0.5},
                {**base, "threshold": "80"}, {**base, "threshold": True},
                {**base, "threshold": None}, {**base, "metric": "cpu_pct"},
                {**base, "metric": ""}, {"worker_id": RELAY, "metric": "cost_day_pct"},
                {"metric": "cost_day_pct", "threshold": 1},
                {**base, "worker_id": ""}, {**base, "worker_id": 42},
                {**base, "worker_id": "ghost-w"}, {**base, "enabled": False},
                {**base, "note": "x"}, [], "x", 42, None):
        _error(create(bad), 400)
    for raw in (b'{"worker_id":"relay-openai","metric":"cost_day_pct","threshold":NaN}',
                b'{"worker_id":"relay-openai","metric":"cost_day_pct","threshold":Infinity}',
                b'{"worker_id":"relay-openai","metric":"cost_day_pct","threshold":-Infinity}',
                b'{"worker_id":"relay-openai","metric":"cost_day_pct","threshold":1e999}'):
        _error(_raw_post(site, "/api/monitor/alerts", headers, raw), 400)
    assert load_state(site["path"])["rules"] == []

    zero = _ok(create({**base, "threshold": 0}), 201)
    assert zero["threshold"] == 0.0 and zero["enabled"] is True
    huge = _ok(create({**base, "threshold": 1e308}), 201)
    assert huge["threshold"] == 1e308
    listed = _ok(site["client"].get("/api/monitor/alerts", headers=headers))
    assert {r["id"] for r in listed["rules"]} == {zero["id"], huge["id"]}
    assert listed["ntfy_configured"] is True
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    statuses = {r["id"]: r for r in page["alerts"]["rules"] if r["source"] == "alerts.json"}
    assert statuses[zero["id"]]["value"] == 0.0 and statuses[zero["id"]]["over"] is True
    assert statuses[huge["id"]]["value"] == 0.0 and statuses[huge["id"]]["over"] is False
    # Metric không khớp loại worker (rule chết, value null) không bị từ chối:
    # hành vi hiện tại được khóa, ghi chú ở api-a8.md.
    dead = _ok(create({"worker_id": RELAY, "metric": "kaggle_quota_pct", "threshold": 10}), 201)
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert next(r for r in page["alerts"]["rules"] if r["id"] == dead["id"])["value"] is None


def test_a8_alert_delete_and_check_contract(site, monkeypatch):
    """DELETE: id lạ 404, id tốt 200 đúng hình; check: body lạ 400, {} và
    không body chạy; bắn đúng một lần ở lần vượt, lặng khi còn trên ngưỡng,
    bắn lại sau khi tụt xuống rồi vượt lại."""
    # Kênh ntfy của fixture là URL thật: máy có mạng gửi được thì notified
    # thành True, máy bị chặn mạng thì False — khóa kênh gửi hỏng để ca
    # "bắn nhưng chưa gửi được" xác định ở mọi môi trường.
    from poc.kaggle_worker import notify

    def _send_fails(*args, **kwargs):
        raise RuntimeError("ntfy không gửi được trong test")

    monkeypatch.setattr(notify, "send", _send_fails)
    headers = signed_in(site)
    _error(site["client"].delete("/api/monitor/alerts/khong-co", headers=headers), 404)
    _error(site["client"].delete("/api/monitor/alerts/%20", headers=headers), 404)
    rule = _ok(site["client"].post("/api/monitor/alerts", headers=headers, json={
        "worker_id": RELAY, "metric": "cost_day_pct", "threshold": 80}), 201)

    for bad in ({"x": 1}, [], "x", 42):
        _error(site["client"].post("/api/monitor/alerts/check", json=bad, headers=headers), 400)
    _journal(site, "spend", [_spend_record(RELAY, 9.0)])        # 90% trần ngày 10
    fired = _ok(site["client"].post("/api/monitor/alerts/check", headers=headers))
    assert fired["active_count"] == 1 and len(fired["fired"]) == 1
    assert fired["fired"][0]["value"] == 90.0 and fired["fired"][0]["notified"] is False
    assert fired["values"][RELAY]["cost_day_pct"] == 90.0
    again = _ok(site["client"].post("/api/monitor/alerts/check", json={}, headers=headers))
    assert again["fired"] == [] and again["active_count"] == 1
    _journal(site, "spend", [_spend_record(RELAY, 1.0)])        # tụt xuống 10%
    dipped = _ok(site["client"].post("/api/monitor/alerts/check", headers=headers))
    assert dipped["fired"] == [] and dipped["active_count"] == 0
    _journal(site, "spend", [_spend_record(RELAY, 9.5)])
    refired = _ok(site["client"].post("/api/monitor/alerts/check", headers=headers))
    assert len(refired["fired"]) == 1 and refired["active_count"] == 1
    listed = _ok(site["client"].get("/api/monitor/alerts", headers=headers))
    assert len(listed["history"]) == 2
    assert all(h["value"] is not None and math.isfinite(h["value"]) for h in listed["history"])

    gone = _ok(site["client"].delete(f"/api/monitor/alerts/{rule['id']}", headers=headers))
    assert gone == {"ok": True, "deleted": rule["id"]}
    _error(site["client"].delete(f"/api/monitor/alerts/{rule['id']}", headers=headers), 404)


def test_a8_alerts_file_corruption_sanitized(site):
    """alerts.json sửa tay hỏng: rule thiếu id/worker, metric lạ, ngưỡng
    chuỗi/NaN/âm bị loại từng rule; history/last_alerted hỏng chuẩn hóa;
    cả 5 mặt alerts/monitor/monitor-page/check/delete đều 200/404 sạch."""
    headers = signed_in(site)
    good = {"id": "good1", "worker_id": RELAY, "metric": "cost_day_pct",
            "threshold": 50.0, "enabled": True, "created_at": "2026-11-23T00:00:00"}
    _alerts_file(site, {
        "rules": [good,
                  {"worker_id": RELAY, "metric": "cost_day_pct", "threshold": 1},
                  {"id": "x1", "metric": "cost_day_pct", "threshold": 1},
                  {"id": "x2", "worker_id": RELAY, "metric": "cpu_pct", "threshold": 1},
                  {"id": "x3", "worker_id": RELAY, "metric": "cost_day_pct", "threshold": "abc"},
                  {"id": "x4", "worker_id": RELAY, "metric": "cost_day_pct", "threshold": float("nan")},
                  {"id": "x5", "worker_id": RELAY, "metric": "cost_day_pct", "threshold": -1},
                  {"id": "x6", "worker_id": RELAY, "metric": "cost_day_pct", "threshold": True},
                  "không-phải-dict", 42],
        "history": [{"id": "h1", "rule_id": "good1", "worker_id": RELAY, "metric": "cost_day_pct",
                     "value": float("inf"), "threshold": "abc", "at": "2026-11-23T01:00:00",
                     "notified": False, "message": "m"},
                    "hỏng", {"id": "h2", "value": 12.5, "threshold": 50.0}],
        "last_alerted": {"good1": {"at": "2026-11-23T01:00:00", "value": float("nan"),
                                   "last_value": "abc"},
                         "bad": "không-phải-dict"}})
    _journal(site, "spend", [_spend_record(RELAY, 6.0)])        # 60% > ngưỡng 50

    listed = _ok(site["client"].get("/api/monitor/alerts", headers=headers))
    assert [r["id"] for r in listed["rules"]] == ["good1"]
    by_message = {h["message"]: h for h in listed["history"]}
    assert by_message["m"]["value"] is None and by_message["m"]["threshold"] is None
    assert by_message[""]["value"] == 12.5

    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    assert monitor["alerts_active"] == 1
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    assert [r["id"] for r in page["alerts"]["rules"]] == ["good1"]
    assert page["alerts"]["rules"][0]["over"] is True

    checked = _ok(site["client"].post("/api/monitor/alerts/check", headers=headers))
    # last_value hỏng bị bỏ khi làm sạch -> lần kiểm này bắn lại một lần,
    # hợp lệ và hữu hạn.
    assert checked["active_count"] == 1
    assert all(math.isfinite(f["value"]) for f in checked["fired"])
    gone = _ok(site["client"].delete("/api/monitor/alerts/good1", headers=headers))
    assert gone == {"ok": True, "deleted": "good1"}

    (site["path"] / "monitor" / "alerts.json").write_bytes(b"\xff\xfe khong phai json")
    listed = _ok(site["client"].get("/api/monitor/alerts", headers=headers))
    assert listed["rules"] == [] and listed["history"] == []
    _ok(site["client"].get("/api/monitor-page", headers=headers))
    _ok(site["client"].post("/api/monitor/alerts/check", headers=headers))


def test_a8_store_thresholds_breach_and_corrupt_rows(site):
    """Ngưỡng lưu trữ monitor_store: chạm ngưỡng đúng biên (>=), ngưỡng
    Infinity sửa tay trong DB bị bỏ khỏi trang, lịch sử ngưỡng hữu hạn."""
    headers = signed_in(site)
    store = MonitorStore(site["path"] / "monitor" / "monitor.sqlite3")
    row = {"threshold": 80.0, "operator": ">="}
    assert breached(row, 80.0) is True and breached(row, 79.9) is False
    assert breached(row, None) is False
    assert breached({"threshold": float("inf")}, 99.0) is False
    assert breached({"threshold": 80.0, "operator": ">"}, 80.0) is False
    store.set_threshold("worker", RELAY, "cost_month_pct", 80.0)
    store.set_threshold("worker", RELAY, "cost_day_pct", 900.0)
    store.record_alert(worker_id=RELAY, metric="cost_month_pct", level="warning",
                       value=85.0, threshold=80.0, message="vượt trần tháng")
    _journal(site, "spend", [_spend_record(RELAY, 85.0)])       # 85% trần tháng, 850% trần ngày
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    rules = {r["metric"]: r for r in page["alerts"]["rules"] if r["source"] == "store"}
    assert rules["cost_month_pct"]["value"] == 85.0 and rules["cost_month_pct"]["over"] is True
    assert rules["cost_day_pct"]["value"] == 850.0 and rules["cost_day_pct"]["over"] is False
    history = {(h["metric"], h["value"]) for h in page["alerts"]["history"]}
    assert ("cost_month_pct", 85.0) in history

    conn = sqlite3.connect(site["path"] / "monitor" / "monitor.sqlite3")
    conn.execute("UPDATE thresholds SET threshold = 9e999 WHERE metric = 'cost_month_pct'")
    conn.execute("UPDATE alert_history SET value = 9e999, threshold = 9e999")
    conn.commit()
    conn.close()
    page = _ok(site["client"].get("/api/monitor-page", headers=headers))
    metrics = {r["metric"] for r in page["alerts"]["rules"] if r["source"] == "store"}
    assert "cost_month_pct" not in metrics and "cost_day_pct" in metrics
    assert all(h["value"] is None or math.isfinite(h["value"])
               for h in page["alerts"]["history"])


def test_a8_limits_thresholds_atomic(site):
    """Trần settings/limits (ngưỡng chi phí): NaN/Infinity/âm/sai kiểu 400
    và không ghi nửa vời; giá trị tốt ghi đúng và backup thấy cùng số."""
    headers = signed_in(site)
    limits = _ok(site["client"].get("/api/settings/limits", headers=headers))
    relay_row = next(p for p in limits["providers"] if p["id"] == RELAY)
    assert relay_row["daily_usd"] == 10.0 and relay_row["monthly_usd"] == 100.0
    assert limits["system"]["corrupt"] is False
    entry = lambda **kw: json.dumps({"providers": [{"id": RELAY, **kw}]}).encode()  # noqa: E731
    for raw in (b'{"providers":[{"id":"relay-openai","daily_usd":NaN}]}',
                b'{"providers":[{"id":"relay-openai","daily_usd":Infinity}]}',
                entry(daily_usd=-1), entry(monthly_usd="x"), entry(daily_usd=True),
                entry(daily_usd=1, la=2),
                b'{"providers":[{"id":"ghost","daily_usd":1}]}',
                b'{"providers":[{"id":"kaggle-han","daily_usd":1}]}',
                b'{"daily_usd":1}', b'{"providers":[]}', b'{}'):
        response = site["client"].put("/api/settings/limits",
                                      headers={**headers, "Content-Type": "application/json"},
                                      content=raw)
        _error(response, 400)
    after = _ok(site["client"].get("/api/settings/limits", headers=headers))
    assert next(p for p in after["providers"] if p["id"] == RELAY)["daily_usd"] == 10.0
    saved = _ok(site["client"].put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": RELAY, "daily_usd": 25.5}]}))
    assert any(u.get("id") == RELAY and u.get("daily_usd") == 25.5 for u in saved["updated"])
    reread = _ok(site["client"].get("/api/settings/limits", headers=headers))
    assert next(p for p in reread["providers"] if p["id"] == RELAY)["daily_usd"] == 25.5


# ================================================================== Mảnh 3: Overview
def test_a8_overview_endpoint_shapes(site):
    """Tám route con overview: đúng khóa hợp đồng, số hữu hạn, cùng nguồn
    spend với /api/spend và Monitor."""
    headers = signed_in(site)
    _journal(site, "spend", [_spend_record(RELAY, 1.5), _spend_record(POD, 2.0, kind="pod", hours=4.0)])
    _journal(site, "gateway", [{"worker": KAGGLE, "run_s": 3600.0, "queue_s": 12.0, "ts": NOW,
                                "outcome": "ok", "at": _iso(NOW), "task_id": "t-1",
                                "model": "qwen3.6", "tag": "coding"}])

    overview = _ok(site["client"].get("/api/overview", headers=headers))
    assert overview["spend"] == {"today_usd": 3.5, "month_usd": 3.5}
    assert overview["gateway_up"] is True
    assert {w["id"] for w in overview["workers"]} == {KAGGLE, RELAY, POD}
    assert next(w for w in overview["workers"] if w["id"] == RELAY)["spend"]["today_usd"] == 1.5
    assert overview["tasks"]["counts"] == {"LEASED": 1, "COMPLETED": 1}

    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert set(cards) == {"running_tasks", "queued_tasks", "pending_approval",
                          "spend_today_usd", "spend_month_usd", "note"}
    assert cards["spend_today_usd"] == 3.5 and cards["running_tasks"] == 1

    brand = _ok(site["client"].get("/api/overview/spend-by-brand", headers=headers))
    assert set(brand) == {"brands", "note"}
    assert sum(b["today_usd"] for b in brand["brands"]) == 3.5
    assert all(math.isfinite(b["today_usd"]) and math.isfinite(b["month_usd"])
               for b in brand["brands"])

    quota = _ok(site["client"].get("/api/overview/gpu-quota", headers=headers))
    assert quota["used_seconds"] == 3600.0
    assert quota["kaggle_cli"][KAGGLE]["status"] == "ok"

    activity = _ok(site["client"].get("/api/overview/activity", headers=headers))
    assert set(activity) == {"activity"} and isinstance(activity["activity"], list)

    tasks = _ok(site["client"].get("/api/overview/recent-tasks", headers=headers))
    assert [t["task_id"] for t in tasks["tasks"]] == ["chat-1", "chat-0"]

    events = _ok(site["client"].get("/api/overview/recent-events", headers=headers))
    assert events["events"][0]["worker"] == KAGGLE and events["events"][0]["run_s"] == 3600.0

    office = _ok(site["client"].get("/api/overview/office", headers=headers))
    assert office["workers"]
    assert office["queue"] == {"queued_jobs": 2, "running_jobs": 1, "gateway_up": True}

    summary = _ok(site["client"].get("/api/overview/summary", headers=headers))
    assert summary["gateway_up"] is True
    assert summary["cards"]["spend_today_usd"] == 3.5
    assert summary["recent_tasks"][0]["task_id"] == "chat-1"
    _no_secrets(site, json.dumps([overview, cards, brand, quota, activity, tasks, events, office, summary]))


def test_a8_overview_limit_matrix(site):
    """limit lạ của recent-*: kẹp 1..50 ở route, sai kiểu 422, không 500;
    store recent_events tự kẹp cả khi gọi thẳng (limit 0/âm/huge)."""
    headers = signed_in(site)
    _journal(site, "gateway", [{"worker": KAGGLE, "run_s": 1.0, "ts": NOW - i,
                                "outcome": "ok", "at": _iso(NOW - i)} for i in range(5)])
    site["ops"].tasks = [{"task_id": f"t-{i}", "state": "QUEUED"} for i in range(3)]
    for query, expected in (("limit=2", 2), ("limit=0", 1), ("limit=-3", 1),
                            ("limit=999", 5), ("limit=50", 5)):
        body = _ok(site["client"].get(f"/api/overview/recent-events?{query}", headers=headers))
        assert len(body["events"]) == expected, query
    for query, expected in (("limit=2", 2), ("limit=0", 1), ("limit=999", 3)):
        body = _ok(site["client"].get(f"/api/overview/recent-tasks?{query}", headers=headers))
        assert len(body["tasks"]) == expected, query
    for query in ("limit=abc", "limit=1.5", "limit="):
        _error(site["client"].get(f"/api/overview/recent-events?{query}", headers=headers), 422)
        _error(site["client"].get(f"/api/overview/recent-tasks?{query}", headers=headers), 422)

    journal = Journal(site["path"] / "journal")
    for bad_limit in (0, -1, 10**9, float("nan"), float("inf"), "x", None, True):
        events = recent_events(journal, limit=bad_limit)
        assert 1 <= len(events) <= 5, bad_limit
    assert len(recent_events(journal, limit=2)) == 2


def test_a8_overview_spend_db_corruption(site):
    """spend.sqlite3 hỏng (không phải SQLite, bảng thiếu cột, dòng lạ) ->
    overview/cards/summary trả 0 sạch hoặc dòng tốt, không 500."""
    headers = signed_in(site)
    spend_path = site["path"] / "spend.sqlite3"
    spend_path.write_bytes(b"khong phai sqlite")
    for route in ("/api/overview", "/api/overview/cards", "/api/overview/summary",
                  "/api/overview/spend-by-brand", "/api/overview/activity"):
        _ok(site["client"].get(route, headers=headers))
    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert cards["spend_today_usd"] == 0

    spend_path.unlink()
    conn = sqlite3.connect(spend_path)
    conn.execute("CREATE TABLE spend (worker TEXT, usd REAL, ts REAL, at TEXT, kind TEXT, hours REAL)")
    conn.executemany("INSERT INTO spend VALUES (?,?,?,?,?,?)", [
        (RELAY, 2.0, NOW, _iso(NOW), None, None),
        (RELAY, None, NOW, _iso(NOW), None, None),
        (RELAY, 9e999, NOW, _iso(NOW), None, None),
        (RELAY, -3.0, NOW, _iso(NOW), None, None),
        (None, 5.0, NOW, _iso(NOW), None, None),
        (RELAY, 5.0, "abc", _iso(NOW), None, None),
        (RELAY, 5.0, 9e999, _iso(NOW), None, None),
        (RELAY, 5.0, NOW, "không-phải-ngày", None, None),
        (POD, 1.0, NOW, _iso(NOW), "pod", 9e999),
    ])
    conn.commit()
    conn.close()
    # Dòng tốt: 2.0 + (-3 kẹp 0) + 5.0 (at hỏng nhưng ts tốt — ts là mốc
    # xếp ngày của store) + pod 1.0 = 8.0; dòng hỏng còn lại bị bỏ. State
    # overview dùng stale-while-revalidate 2s: chờ bản mới thay vì đọc bản cũ.
    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    for _ in range(60):
        if cards["spend_today_usd"] == 8.0:
            break
        time.sleep(0.5)
        cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert cards["spend_today_usd"] == 8.0
    monitor = _ok(site["client"].get("/api/monitor", headers=headers))
    pod_row = next(w for w in monitor["workers"] if w["id"] == POD)
    assert pod_row["runpod"]["running_hours_month"] == 0.0
    brand = _ok(site["client"].get("/api/overview/spend-by-brand", headers=headers))
    assert sum(b["today_usd"] for b in brand["brands"]) == 8.0


def test_a8_overview_tasks_and_gateway_failures(site):
    """Ops list_tasks sập/lạ và gateway sập: tasks rỗng có ghi chú, office
    hàng đợi 0, không 500."""
    headers = signed_in(site)
    site["ops"].tasks_exc = RuntimeError("scheduler down")
    tasks = _ok(site["client"].get("/api/overview/recent-tasks", headers=headers))
    assert tasks == {"tasks": []}
    overview = _ok(site["client"].get("/api/overview", headers=headers))
    assert overview["tasks"] == {"counts": {}, "recent": []}
    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert cards["running_tasks"] == 0 and cards["queued_tasks"] == 0
    site["ops"].tasks_exc = None
    site["ops"].tasks = [{"task_id": "x"}, "rác", 42]
    tasks = _ok(site["client"].get("/api/overview/recent-tasks", headers=headers))
    assert isinstance(tasks["tasks"], list)
    cards = _ok(site["client"].get("/api/overview/cards", headers=headers))
    assert cards["running_tasks"] == 0

    site["gateway"].status_exc = RuntimeError("gateway exploded")
    overview = _ok(site["client"].get("/api/overview", headers=headers))
    assert overview["queued_jobs"] == 0 and overview["running_jobs"] == 0
    assert overview["gateway_up"] is False
    office = _ok(site["client"].get("/api/overview/office", headers=headers))
    # Gateway sập: hàng đợi "không rõ" (null), không bịa 0.
    assert office["queue"] == {"queued_jobs": None, "running_jobs": None, "gateway_up": False}


def test_a8_ledger_units_reject_non_finite(site):
    """Sổ chi (relay.SpendLedger): ts NaN/Infinity/huge và usd bool bị bỏ,
    không ném OverflowError/ValueError vào đường Monitor."""
    ledger = SpendLedger([
        {"worker": RELAY, "usd": 1.0, "ts": NOW},
        {"worker": RELAY, "usd": 2.0, "ts": float("nan")},
        {"worker": RELAY, "usd": 2.0, "ts": float("inf")},
        {"worker": RELAY, "usd": 2.0, "ts": 1e30},
        {"worker": RELAY, "usd": True, "ts": NOW},
        {"worker": RELAY, "usd": -1.0, "ts": NOW},
    ], clock=lambda: NOW)
    assert ledger.spent(RELAY) == (1.0, 1.0)


# ================================================================== Mảnh 4: System
def test_a8_health_contract(site):
    """Health không cần đăng nhập, đúng {"ok": true}; sai method 405;
    các đường health/usage vắng mặt trả 404 sạch khi đã đăng nhập."""
    assert site["client"].get("/api/health").json() == {"ok": True}
    assert site["client"].post("/api/health").status_code == 405
    headers = signed_in(site)
    assert site["client"].get("/api/health", headers=headers).json() == {"ok": True}
    for absent in ("/api/system/health", "/api/system/backup", "/api/usage",
                   "/api/usage/spend", "/api/monitor/graph", "/api/monitor/nodes",
                   "/api/monitor/history", "/api/monitor/thresholds",
                   "/api/overview/unknown", "/api/system/unknown"):
        _error(site["client"].get(absent, headers=headers), 404)
        _error(site["client"].get(absent), 404)   # đường không tồn tại: 404 trước cả auth


def test_a8_doctor_contract_and_failures(site):
    """Doctor: báo cáo nguyên hình; cache 60s (refresh=1 tính lại); ops sập
    lạ -> báo cáo lỗi 200 không traceback; ConfigError -> 400 sạch."""
    headers = signed_in(site)
    body = _ok(site["client"].get("/api/system/doctor", headers=headers))
    assert body == site["ops"].doctor_report
    assert site["ops"].doctor_calls == 1
    _ok(site["client"].get("/api/system/doctor", headers=headers))
    assert site["ops"].doctor_calls == 1                      # cache
    _ok(site["client"].get("/api/system/doctor?refresh=1", headers=headers))
    assert site["ops"].doctor_calls == 2
    _ok(site["client"].get("/api/system/doctor?refresh=0", headers=headers))
    assert site["ops"].doctor_calls == 2                      # cache còn hạn
    _error(site["client"].get("/api/system/doctor?refresh=abc", headers=headers), 422)

    site["ops"].doctor_exc = RuntimeError(f"boom {WORKER_TOKEN}")
    body = _ok(site["client"].get("/api/system/doctor?refresh=1", headers=headers))
    assert body["status"] == "lỗi" and body["fail"] == 1 and body["ok"] == []
    assert "RuntimeError" in body["problems"][0]["detail"]
    _no_secrets(site, json.dumps(body), _audit_text(site))

    site["ops"].doctor_exc = GatewayDown("down")
    _error(site["client"].get("/api/system/doctor?refresh=1", headers=headers), 502)

    site["ops"].doctor_exc = KiteToolError("config hỏng có chủ đích")
    _error(site["client"].get("/api/system/doctor?refresh=1", headers=headers), 400)


def test_a8_update_plan_and_run_contract(site):
    """Update: GET kế hoạch (refresh đi qua), POST chạy -> 202 queued;
    task đang chạy -> 409; store hỏng -> 409 fail-closed; lỗi lạ -> 502;
    báo cáo lạ hình -> 502; audit không chứa secret."""
    headers = signed_in(site)
    plan = _ok(site["client"].get("/api/system/update", headers=headers))
    assert plan == site["ops"].update_plan
    _ok(site["client"].get("/api/system/update?refresh=1", headers=headers))
    assert site["ops"].update_calls[-1] == (False, True)

    started = _ok(site["client"].post("/api/system/update", json={}, headers=headers))
    assert started["started"] is True
    assert site["ops"].update_calls[-1] == (True, False)

    running = KiteToolError("đang có task chạy (chat-1) — chờ task xong rồi cập nhật")
    running.code = "task_running"
    site["ops"].update_exc = running
    _error(site["client"].post("/api/system/update", json={}, headers=headers), 409)
    site["ops"].update_exc = StoreError("database is locked")
    _error(site["client"].post("/api/system/update", json={}, headers=headers), 409)
    site["ops"].update_exc = RuntimeError(f"git died {API_KEY}")
    _error(site["client"].post("/api/system/update", json={}, headers=headers), 502)
    _no_secrets(site, _audit_text(site))
    site["ops"].update_exc = None
    site["ops"].update_run = ["không", "phải", "dict"]
    _error(site["client"].post("/api/system/update", json={}, headers=headers), 502)

    site["ops"].update_exc = RuntimeError("fetch boom")
    plan = _ok(site["client"].get("/api/system/update", headers=headers))
    assert set(plan) == {"error"} and "RuntimeError" in plan["error"]
    assert "fetch boom" not in plan["error"]


def test_a8_update_plan_git_failures_unit(site, monkeypatch):
    """update.plan thật: git thiếu/timeout là {"error": ...}, không ném;
    stderr chứa userinfo URL được che trước khi ra báo cáo."""
    def missing_git(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.setattr(update_mod.subprocess, "run", missing_git)
    assert "error" in update_mod.plan(site["path"])

    def timed_out(*args, **kwargs):
        raise update_mod.subprocess.TimeoutExpired("git", 30)
    monkeypatch.setattr(update_mod.subprocess, "run", timed_out)
    assert "error" in update_mod.plan(site["path"])

    safe = update_mod._safe_output("fatal: https://user:s3cret@github.com/x.git denied")
    assert "s3cret" not in safe and "***@" in safe
    assert len(update_mod._safe_output("x" * 5000)) <= 320


def test_a8_cleanup_days_matrix(site):
    """Cleanup: days kẹp 1..3650 và báo số đã chạy; NaN/Infinity -> 400
    (ops thật từ chối), sai kiểu -> 422 (Pydantic/FastAPI), khóa lạ bị bỏ
    qua theo hợp đồng Pydantic hiện tại; GET là xem trước."""
    headers = signed_in(site)
    preview = _ok(site["client"].get("/api/system/cleanup", headers=headers))
    assert preview["removed"] is False and site["ops"].cleanup_calls[-1] == (False, 7.0)
    for query, ran in (("days=30", 30.0), ("days=0", 1.0), ("days=-5", 1.0),
                       ("days=99999", 3650.0), ("days=1.5", 1.5)):
        body = _ok(site["client"].get(f"/api/system/cleanup?{query}", headers=headers))
        assert body["days"] == ran, query
    for query in ("days=nan", "days=inf", "days=-inf"):
        _error(site["client"].get(f"/api/system/cleanup?{query}", headers=headers), 400)
    for query in ("days=abc", "days="):
        _error(site["client"].get(f"/api/system/cleanup?{query}", headers=headers), 422)

    done = _ok(site["client"].post("/api/system/cleanup", json={"days": 3}, headers=headers))
    assert done["removed"] is True and done["days"] == 3.0
    for bad in ({"days": "abc"}, {"days": None}, [], "x"):
        _error(site["client"].post("/api/system/cleanup", json=bad, headers=headers), 422)
    coerced = _ok(site["client"].post("/api/system/cleanup", json={"days": True}, headers=headers))
    assert coerced["days"] == 1.0          # Pydantic ép bool -> 1.0, ops kẹp 1..3650
    for raw in (b'{"days":NaN}', b'{"days":Infinity}'):
        _error(_raw_post(site, "/api/system/cleanup", headers, raw), 400)
    ignored = _ok(site["client"].post("/api/system/cleanup", headers=headers,
                                      json={"days": 3, "la": 1}))
    assert ignored["days"] == 3.0
    site["ops"].cleanup_exc = RuntimeError("disk gone")
    _error(site["client"].get("/api/system/cleanup", headers=headers), 502)
    _error(site["client"].post("/api/system/cleanup", json={}, headers=headers), 502)
    site["ops"].cleanup_exc = None
    site["ops"].cleanup_report = ["không", "phải", "dict"]
    _error(site["client"].get("/api/system/cleanup", headers=headers), 502)
    _error(site["client"].post("/api/system/cleanup", json={}, headers=headers), 502)


def _seed_scheduler(site: dict, leased: int = 0) -> Path:
    """Kho scheduler thật: ``leased`` task LEASED cũ nhất + task mới hơn đã
    xong, để cổng 409 phải đọc toàn kho như bench đọc (leased_tasks)."""
    from poc.kaggle_worker.store import ScheduledTask
    db_path = site["path"] / "scheduler.sqlite3"
    with SQLiteSchedulerStore(db_path) as store:
        def add(task_id: str, created_at: float):
            store.enqueue(ScheduledTask(
                task_id=task_id, role="coding", model_id=None, repo_head="abc1234",
                branch="main", payload_json='{"goal": "kiểm thử A8"}',
                estimated_gpu_seconds=60, priority=1, created_at=created_at))
        for i in range(leased):
            add(f"leased-{i}", 1_000.0 + i)
        add("task-moi-xong", 9_000.0)
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET state='LEASED' WHERE task_id LIKE 'leased-%'")
        db.execute("UPDATE tasks SET state='COMPLETED' WHERE task_id='task-moi-xong'")
    site["ops"].db_path = db_path
    return db_path


def test_a8_restart_gate_recheck_and_matrix(site):
    """Cổng restart (A4, kiểm lại không thoái cấp): task LEASED cũ hơn cửa
    sổ list vẫn chặn 409 trên toàn kho; force đi qua; services lạ/rỗng
    400, sai kiểu 422, trùng 100 lần chạy một lần; máy restart sập/lạ
    hình là báo cáo 200 ok=false (hợp đồng A4), khóa lạ bị whitelist loại."""
    headers = signed_in(site)
    restart = lambda body: site["client"].post("/api/system/restart", json=body, headers=headers)  # noqa: E731
    db_path = _seed_scheduler(site, leased=3)
    blocked = restart({"services": ["kite-gateway"]})
    assert blocked.status_code == 409, blocked.text
    assert "leased-0" in blocked.json()["error"]
    assert site["restart"].calls == []
    forced = _ok(restart({"services": ["kite-gateway"], "force": True}))
    assert forced["ok"] is True and site["restart"].calls == [["kite-gateway"]]

    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET state='COMPLETED' WHERE state='LEASED'")
    for bad, status in (({"services": []}, 400), ({"services": ["unknown"]}, 400),
                        ({"services": ["gateway"]}, 400), ({"services": [""]}, 400),
                        ({"services": ["kite-gateway", "unknown"]}, 400),
                        ({"services": "kite-gateway"}, 422), ({"services": [42]}, 422),
                        ({"services": None}, 422), ({"force": "abc"}, 422),
                        ([], 422), ("x", 422), (None, 422)):
        _error(restart(bad), status)
    assert site["restart"].calls == [["kite-gateway"]]     # không lần nào chạm máy
    coerced = _ok(restart({"services": ["kite-gateway"], "force": "yes"}))
    assert coerced["ok"] is True                            # Pydantic ép "yes" -> True

    defaulted = _ok(restart({}))                            # RestartIn mặc định gateway
    assert defaulted["services"] == ["kite-gateway"]
    done = _ok(restart({"services": ["kite-gateway"] * 100}))
    assert done == {"ok": True, "services": ["kite-gateway"], "error": None}
    assert site["restart"].calls[-1] == ["kite-gateway"]
    both = _ok(restart({"services": ["kite-workflow-worker", "kite-gateway", "kite-gateway"]}))
    assert both["services"] == ["kite-workflow-worker", "kite-gateway"]

    site["restart"].result = {"ok": False, "services": ["kite-gateway"],
                              "error": "gateway không lên", "queued": True, "request": "req-1",
                              "detail": {"mode": "systemd", "unknown": ["x"],
                                         "services": {"kite-gateway": {"mode": "systemd",
                                                                       "returncode": 1,
                                                                       "stderr": "boom"}}},
                              "api_key": API_KEY, "evil": {"k": 1}}
    failed = _ok(restart({"services": ["kite-gateway"]}))
    assert failed["ok"] is False and failed["error"] == "gateway không lên"
    assert failed["queued"] is True and failed["request"] == "req-1"
    assert failed["detail"]["services"]["kite-gateway"]["stderr"] == "boom"
    assert "api_key" not in failed and "evil" not in failed
    _no_secrets(site, json.dumps(failed), _audit_text(site))

    site["restart"].exc = RuntimeError("restart engine died")
    failed = _ok(restart({"services": ["kite-gateway"]}))
    assert failed["ok"] is False and "restart engine died" in failed["error"]
    site["restart"].exc = None
    site["restart"].result = "không-phải-dict"
    failed = _ok(restart({"services": ["kite-gateway"]}))
    assert failed["ok"] is False and failed["error"]

    # Đường dự phòng list_tasks (ops không có db_path): LEASED chặn 409,
    # hàng lạ không chặn, list sập fail-closed 409.
    del site["ops"].db_path
    _error(restart({"services": ["kite-gateway"]}), 409)     # A8Ops mặc định có chat-1 LEASED
    site["ops"].tasks = [{"task_id": "x", "state": "COMPLETED"}, "rác", 42]
    _ok(restart({"services": ["kite-gateway"]}))
    site["ops"].tasks_exc = RuntimeError("kho hỏng")
    _error(restart({"services": ["kite-gateway"]}), 409)
    _ok(restart({"services": ["kite-gateway"], "force": True}))


def test_a8_backup_redaction_and_broken_config(site):
    """Backup: JSON cấu hình đã redact mọi secret (giá trị + đường dẫn file
    secret), giữ cấu trúc; config hỏng mọi dạng -> 400 sạch không snippet,
    và toàn bộ mặt Monitor/System degrade đúng mã thay vì 500."""
    headers = signed_in(site)
    response = site["client"].get("/api/settings/backup", headers=headers)
    backup = _ok(response)
    assert "kite-config-redacted.json" in response.headers.get("content-disposition", "")
    text = json.dumps(backup)
    for marker in MARKERS:
        assert marker not in text, f"secret lọt trong backup: {marker[:12]}..."
    assert "secrets/" not in text and "file:" not in text
    providers = {p["id"]: p for p in backup["providers"]}
    assert providers[RELAY]["secrets"] == {"api_key": "<reference-redacted>"}
    assert providers[KAGGLE]["secrets"]["worker_token"] == "<reference-redacted>"
    assert providers[KAGGLE]["launch"]["token"] in ("per-launch", "kaggle-secret")
    assert backup["notify"] == {"configured": True, "near_cap_pct": 80}
    assert str(site["path"]) not in text

    broken = site["path"] / "broken.yaml"
    cases = {
        "yaml-syntax": "providers: [unclosed\n",
        "yaml-tabs": "a:\n\tb: 1\n",
        "json-syntax": "{invalid json",
        "not-a-mapping": "- just\n- a\n- list\n",
        "empty": "",
    }
    for name, content in cases.items():
        broken.write_text(content, encoding="utf-8")
        site["ctx"].config_path = broken
        site["ctx"]._config = None
        message = _error(site["client"].get("/api/settings/backup", headers=headers), 400)
        assert str(site["path"]) not in message and "unclosed" not in message, name
        _error(site["client"].get("/api/monitor", headers=headers), 400)
        _error(site["client"].get("/api/monitor-page", headers=headers), 400)
        _error(site["client"].get("/api/overview", headers=headers), 400)
        _error(site["client"].get("/api/system/doctor?refresh=1", headers=headers), 400)
        _ok(site["client"].get("/api/overview/cards", headers=headers))
        _ok(site["client"].get("/api/overview/summary", headers=headers))
        _ok(site["client"].get("/api/health", headers=headers))

    site["ctx"].config_path = site["path"] / "missing-config.json"
    site["ctx"]._config = None
    _error(site["client"].get("/api/settings/backup", headers=headers), 400)
    site["ctx"].config_path = site["path"]
    site["ctx"]._config = None
    _error(site["client"].get("/api/settings/backup", headers=headers), 400)
    site["ctx"].config_path = site["config"]
    site["ctx"]._config = None
    _ok(site["client"].get("/api/settings/backup", headers=headers))


def test_a8_load_config_errors_are_clean(site, tmp_path):
    """load_config: mọi lỗi đọc/parse là ConfigError một dòng sạch — không
    đường dẫn, không snippet nội dung, có dòng/cột để sửa."""
    from poc.kaggle_worker.config import ConfigError
    cases = {
        "bad.yaml": "providers: [unclosed\n",
        "bad.json": "{invalid",
        "list.yaml": "- a\n",
        "empty.json": "",
    }
    for name, content in cases.items():
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ConfigError) as caught:
            load_config(path)
        message = str(caught.value)
        assert str(tmp_path) not in message and "unclosed" not in message, name
        assert "\n" not in message, name
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.json")
    with pytest.raises(ConfigError):
        load_config(tmp_path)
    binary = tmp_path / "binary.json"
    binary.write_bytes(b"\xff\xfe{}")
    with pytest.raises(ConfigError):
        load_config(binary)


# ================================================================== Mảnh 5: Quét chéo
def test_a8_auth_method_csrf_sweep(site):
    """Mọi route đọc: chưa đăng nhập 401 (thân {"error"}), sai method 405;
    route ghi: thiếu CSRF 403, Origin lạ 403; auth chạy trước validate."""
    client = site["client"]
    for route in GET_ROUTES:
        _error(client.get(route), 401)
        assert client.post(route, json={}).status_code in (401, 405), route
    assert client.post("/api/monitor/alerts", json={}).status_code == 401
    assert client.delete("/api/monitor/alerts/x").status_code == 401
    assert client.post("/api/monitor/alerts/check", json={}).status_code == 401
    assert client.post("/api/system/restart", json={"services": ["x"]}).status_code == 401
    assert client.post("/api/system/update", json={}).status_code == 401
    assert client.post("/api/system/cleanup", json={}).status_code == 401

    headers = signed_in(site)
    postable = {"/api/monitor/alerts", "/api/system/update", "/api/system/cleanup"}
    for route in GET_ROUTES:
        if route not in postable:
            assert client.post(route, json={}, headers=headers).status_code == 405, route
        assert client.delete(route, headers=headers).status_code == 405, route
    _error(client.post("/api/monitor/alerts", json={}, headers=headers), 400)
    for path, body in (("/api/monitor/alerts", {}), ("/api/monitor/alerts/check", {}),
                       ("/api/system/restart", {"services": ["kite-gateway"]}),
                       ("/api/system/update", {}), ("/api/system/cleanup", {})):
        _error(client.post(path, json=body), 403)                       # thiếu CSRF
        _error(client.post(path, json=body, headers={**headers, "Origin": "https://evil.test"}), 403)
    _error(client.delete("/api/monitor/alerts/x"), 403)
    # Sai method trên route ghi có phiên: 405, không chạy tác vụ phụ.
    assert client.get("/api/system/restart", headers=headers).status_code == 405
    assert client.put("/api/monitor/alerts", json={}, headers=headers).status_code == 405
    assert site["restart"].calls == [] and site["ops"].update_calls == []


def test_a8_no_500_and_no_secret_sweep(site):
    """Quét toàn bề mặt với dữ liệu hợp lệ + dữ liệu hỏng đã gieo: không
    response nào 500, mọi thân JSON chặt, không marker secret/đường dẫn
    file secret trong bất kỳ response hay audit nào."""
    headers = signed_in(site)
    _journal(site, "spend", [_spend_record(RELAY, 1.5), _spend_record(RELAY, float("nan"))])
    _journal(site, "gateway", [{"worker": KAGGLE, "run_s": float("inf"), "ts": NOW,
                                "outcome": "error", "error": "boom", "at": _iso(NOW)}])
    _alerts_file(site, {"rules": [{"id": "r1", "worker_id": RELAY, "metric": "cost_day_pct",
                                   "threshold": "abc", "enabled": True}],
                        "history": [{"id": "h1", "value": float("nan")}],
                        "last_alerted": {}})
    (site["path"] / "spend.sqlite3").write_bytes(b"hong")
    site["gateway"].status_payload = {"workers": [{"worker_id": KAGGLE, "alive": True,
                                                   "running": "x", "slots": float("nan"),
                                                   "switch": {"on": True, "api_key": API_KEY}}],
                                      "queued_jobs": "x", "running_jobs": None}
    responses = []
    for route in GET_ROUTES:
        response = site["client"].get(route, headers=headers)
        assert response.status_code != 500, (route, response.text)
        _strict(response)
        responses.append(response.text)
    for path, body in (("/api/monitor/alerts/check", {}),
                       ("/api/system/update", {}), ("/api/system/cleanup", {}),
                       ("/api/system/restart", {"services": ["kite-gateway"], "force": True})):
        response = site["client"].post(path, json=body, headers=headers)
        assert response.status_code != 500, (path, response.text)
        _strict(response)
        responses.append(response.text)
    blob = "\n".join(responses)
    for marker in MARKERS:
        assert marker not in blob, f"secret lọt: {marker[:12]}..."
    assert "secrets/" not in blob
    audit = _audit_text(site)
    for marker in MARKERS:
        assert marker not in audit, f"secret lọt trong audit: {marker[:12]}..."
