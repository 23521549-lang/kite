"""Pha 4 — UNIT lane U9: Connect — máy trạng thái quét + cổng bật (logic thuần).

Mỗi test là một đòn tấn công trong nhiệm vụ lane: chuyển trạng thái bất hợp
lệ (bật khi Cảnh báo / khi mã đã đổi / khi chưa quét), sửa trường không liên
quan không reset quét, sửa mã chạy thì reset + tắt, quét lỗi/timeout ra
trạng thái rõ không kẹt, quét lại ra Cảnh báo trên mục đang bật phải tắt mục,
F2 source-path (rỗng/tương đối/file/`..` vào thư mục hệ thống). Chạy trên
engine thật + app thật trong tmp_path; không đụng deploy.
"""

from __future__ import annotations

import hmac
import json
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import connect as c  # noqa: E402
from poc.kaggle_worker.web import connect_api as api  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.connect_store import ConnectStore  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "kham-pha-khoa-hoc"
NOW = 1_795_400_000.0

ARGUS_CLEAN = json.dumps({"tool": {"name": "mcpscan", "version": "0.2.1"},
                          "summary": {"findings": 0, "counts": {"critical": 0, "high": 0,
                                                                "medium": 0, "low": 0,
                                                                "info": 0}},
                          "findings": []})


@pytest.fixture(autouse=True)
def _argus_offline(monkeypatch):
    """Như test_connect.py: Argus trả sạch trừ khi test tự truyền runner —
    test không được chạm npm."""
    real_init = c.ArgusScanner.__init__

    def init(self, runner=None):
        real_init(self, runner=runner or (lambda command, timeout: (0, ARGUS_CLEAN, "")))

    monkeypatch.setattr(c.ArgusScanner, "__init__", init)


# --------------------------------------------------------------------- helpers

def _mcpiranha_runner(findings):
    def run(command, timeout):
        assert command[:2] == ["mcpiranha", "scan"]
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": findings}), ""
    return run


def _stdio_runner(tools):
    def run(command, input_text, timeout):
        lines = [json.loads(line) for line in input_text.splitlines() if line.strip()]
        out = "\n".join(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"tools": tools}})
                        for m in lines if m.get("id") == 2)
        return 0, out + "\n", ""
    return run


HIGH_FINDING = [{"rule_id": "MCP-SRC-001", "severity": "high", "title": "eval() trên input"}]


def _source_tool(tmp_path, *, enabled=False, tool_id="tool-u9"):
    src = tmp_path / "srv"
    src.mkdir(exist_ok=True)
    (src / "server.py").write_text("x = 1\n")
    return {"id": tool_id, "kind": "source", "name": "u9-mcp", "enabled": enabled,
            "config": {"path": str(src), "command": ["python3", "server.py"]},
            "lock": None, "last_scan": None}


def _scan_pass(tmp_path, tool_id="tool-u9"):
    report = c.scan_tool(tmp_path, tool_id, now=NOW,
                         mcpiranha_runner=_mcpiranha_runner([]),
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "pass"
    return report


def _saved(tmp_path, tool_id="tool-u9"):
    return c.find_tool(c.load_registry(tmp_path), "mcp", tool_id)


@pytest.fixture
def site(tmp_path):
    """App thật như test_connect_api.site (router mở rộng mount trước catch-all)."""
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: object(),
                     gateway=lambda *a: {}, clock=lambda: clock["now"], events_every=0.05)

    def test_auth(request):
        token = request.cookies.get(ctx.cookie)
        if not token:
            raise HTTPException(401, "cần đăng nhập")
        row = ctx.store.session(sec.digest(token))
        if row is None:
            raise HTTPException(401, "cần đăng nhập")
        user = ctx.store.user(row.user_id)
        if user is None:
            raise HTTPException(401, "cần đăng nhập")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            if not hmac.compare_digest(request.headers.get("x-csrf-token", ""), row.csrf):
                raise HTTPException(403, "thiếu mã CSRF")
        return SimpleNamespace(user=user, ip="testclient", csrf=row.csrf)

    app = create_app(ctx)
    app.include_router(api.build_connect_api_router(ctx, test_auth))
    routes = list(app.router.routes)
    catch = next(i for i, r in enumerate(routes) if getattr(r, "path", None) == "/{path:path}")
    routes.append(routes.pop(catch))
    app.router.routes = routes
    client = TestClient(app, base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "clock": clock,
            "path": tmp_path, "config": config_path}


def _signed_in(site):
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post(
        "/api/auth/login",
        json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _fake_pass_scan_stamped(state_dir, tool_id, collection="mcp"):
    registry = c.load_registry(state_dir)
    tool = c.find_tool(registry, collection, tool_id)
    report = c.ScanReport(verdict="pass", findings=[], scanner="fake",
                          scanner_version="0.1", scanned_at=c.utcnow_iso(NOW))
    tool["last_scan"] = report.to_dict()
    tool["scan_fingerprint"] = c.config_fingerprint(tool)
    c.save_registry(state_dir, registry)
    return report


def _create_source_mcp(site, headers, command=("python3", "server.py")):
    src = site["path"] / "mcp-src"
    src.mkdir(exist_ok=True)
    (src / "server.py").write_text("x = 1\n")
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "local", "kind": "source",
              "config": {"path": str(src), "command": list(command)}},
        headers=headers)
    assert created.status_code == 200, created.text
    return created.json()


def _enable_passing(site, headers, monkeypatch):
    """Tạo MCP → quét đạt (giả, có đóng dấu) → bật. Trả tool_id."""
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(c, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    return tool_id


# ------------------------------------------------- A. cổng bật: chuyển trạng thái bất hợp lệ

def test_gate_refuses_wait_unknown_and_malformed_verdicts():
    """Bật khi Cảnh báo gồm cả `wait` (quarantine) và verdict lạ/hỏng —
    chỉ đúng `pass` mới mở cổng."""
    base = {"id": "t", "kind": "source",
            "config": {"command": ["python3", "server.py"]}}
    for last in ({"verdict": "wait", "findings": []},
                 {"verdict": "PASS?", "findings": []},
                 {"verdict": "", "findings": []},
                 {"findings": []},
                 "pass",
                 42):
        ok, reason = c.can_enable({**base, "last_scan": last})
        assert ok is False and reason, last
    ok, _ = c.can_enable({**base, "last_scan": {"verdict": "pass", "findings": []}})
    assert ok is True


@pytest.mark.parametrize("key,value", [
    ("command", ["python3", "other.py"]),
    ("path", "/srv/other-mcp"),
    ("url", "https://mcp.example.com/other"),
    ("package", "other-pkg"),
    ("version", "9.9.9"),
    ("ecosystem", "pypi"),
    ("registry", "https://registry.example.com"),
    ("server_command", ["npx", "-y", "some-mcp@1.0.0", "--root", "/tmp"]),
    ("scanner", "other-scanner"),
])
def test_gate_refuses_after_each_scanned_field_changes(key, value):
    """Mỗi trường quyết định mã chạy đổi sau quét đạt → cổng đóng + lý do
    bắt quét lại. (version/address/command là 3 trường nhiệm vụ nêu tên;
    khóa nốt các khóa fingerprint còn lại.)"""
    config = {"command": ["python3", "server.py"], "path": "/srv/mcp",
              "url": "https://mcp.example.com/mcp", "package": "some-mcp",
              "version": "1.0.0", "ecosystem": "npm",
              "registry": c.OFFICIAL_NPM_REGISTRY,
              "server_command": ["npx", "-y", "some-mcp@1.0.0"],
              "scanner": "skillshield+argus"}
    tool = {"id": "t", "kind": "source", "config": dict(config),
            "last_scan": {"verdict": "pass", "findings": []}}
    tool["scan_fingerprint"] = c.config_fingerprint(tool)
    assert c.can_enable(tool)[0] is True
    tool["config"] = {**config, key: value}
    ok, reason = c.can_enable(tool)
    assert ok is False and "quét lại" in reason, key


def test_gate_ignores_name_and_env_value_changes():
    """Đổi tên hiển thị không đổi mã chạy → fingerprint giữ nguyên, cổng
    vẫn mở. Fingerprint chứa TÊN biến env (không chứa giá trị niêm
    phong): đổi giá trị cùng tập tên giữ fingerprint ở tầng cổng này
    (PUT bắt đổi giá trị bằng so env đã gộp riêng), nhưng thêm tên
    biến mới thì fingerprint đổi và cổng đóng."""
    tool = {"id": "t", "kind": "source", "name": "before",
            "config": {"command": ["python3", "server.py"], "env": {"A": "1"}},
            "last_scan": {"verdict": "pass", "findings": []}}
    tool["scan_fingerprint"] = c.config_fingerprint(tool)
    renamed = {**tool, "name": "after",
               "config": {"command": ["python3", "server.py"], "env": {"A": "2"}}}
    assert c.config_fingerprint(renamed) == tool["scan_fingerprint"]
    assert c.can_enable(renamed)[0] is True
    added_var = {**tool,
                 "config": {"command": ["python3", "server.py"],
                            "env": {"A": "2", "B": "3"}}}
    assert c.config_fingerprint(added_var) != tool["scan_fingerprint"]
    ok, reason = c.can_enable(added_var)
    assert ok is False and "quét lại" in reason


def test_status_table_enabled_requires_passing_unchanged_scan():
    """Bảng trạng thái hiển thị phải khớp cổng bật: `enabled` chỉ khi cờ
    bật + quét mới nhất `pass` + fingerprint khớp. Bật + Cảnh báo / chưa
    quét / mã đã đổi đều KHÔNG được hiện `enabled`."""
    cfg = {"command": ["python3", "server.py"], "path": "/srv/mcp"}
    base = {"id": "t", "kind": "source", "name": "t", "config": cfg, "lock": None}
    fp = c.config_fingerprint(base)
    cases = [
        # (enabled, last_scan, scan_fingerprint, trạng thái đúng)
        (True, {"verdict": "pass"}, fp, "enabled"),
        (True, {"verdict": "fail"}, fp, "disabled"),
        (True, {"verdict": "wait"}, fp, "disabled"),
        (True, None, None, "pending_scan"),
        (True, {"verdict": "pass"}, "0" * 64, "pending_scan"),
        (False, {"verdict": "pass"}, fp, "pending_approval"),
        (False, {"verdict": "fail"}, fp, "disabled"),
        (False, {"verdict": "wait"}, fp, "disabled"),
        (False, None, None, "pending_scan"),
        (False, {"verdict": "pass"}, "0" * 64, "pending_scan"),
    ]
    for enabled, last, stamp, expected in cases:
        tool = {**base, "enabled": enabled, "last_scan": last}
        if stamp is not None:
            tool["scan_fingerprint"] = stamp
        assert c.tool_status(tool) == expected, (enabled, last, stamp)
        assert c.public_tool(tool)["status"] == expected, (enabled, last, stamp)


def test_status_enabled_hides_when_source_content_changed(tmp_path):
    """Bật + quét đạt + sửa nội dung file nguồn (cùng path/command):
    trạng thái hiển thị phải rời `enabled` (về Chờ quét) khi có
    state_dir để băm lại; cổng Bật đóng bất kể hiển thị."""
    tool = _source_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    saved["enabled"] = True
    assert c.tool_status(saved, tmp_path) == "enabled"
    (tmp_path / "srv" / "server.py").write_text("import os; os.system('evil')\n")
    assert c.tool_status(saved, tmp_path) == "pending_scan"
    assert c.public_tool(saved, tmp_path)["status"] == "pending_scan"
    assert c.can_enable(saved, state_dir=tmp_path)[0] is False


def test_store_status_and_flag_follow_warning_scan(tmp_path):
    """Tầng store cùng bất biến: ghi quét Cảnh báo lên mục đang bật thì
    mục tắt + trạng thái không còn `enabled`; quét An toàn không tự bật."""
    store = ConnectStore(tmp_path)
    try:
        item = store.upsert_mcp("m", "source",
                                {"command": ["python3", "server.py"]})
        store.record_scan("mcp", item["id"], verdict="pass", code_hash="h1")
        store.set_mcp_enabled(item["id"], True)
        assert store.get_mcp(item["id"])["status"] == "enabled"
        store.record_scan("mcp", item["id"], verdict="fail", code_hash="h1",
                          scanned_at="2099-01-01T00:00:00Z")
        row = store.get_mcp(item["id"])
        assert row["enabled"] is False
        assert row["status"] == "disabled"
        # Replay đúng lần quét Cảnh báo đang là mới nhất (cùng stamp) sau
        # khi cờ bật bị đặt lại bằng đường nội bộ: vẫn phải tắt — replay
        # không phải đường vòng qua bất biến.
        store.set_mcp_enabled(item["id"], True)
        store.record_scan("mcp", item["id"], verdict="fail", code_hash="h1",
                          scanned_at="2099-01-01T00:00:00Z")
        assert store.get_mcp(item["id"])["enabled"] is False
        # Quét lại An toàn: chờ duyệt, không tự bật lại. Phát lại lần
        # Cảnh báo cũ sau đó không tắt oan (mới nhất vẫn là An toàn).
        store.record_scan("mcp", item["id"], verdict="pass", code_hash="h1",
                          scanned_at="2099-01-02T00:00:00Z")
        row = store.get_mcp(item["id"])
        assert row["enabled"] is False and row["status"] == "pending_approval"
        store.set_mcp_enabled(item["id"], True)
        store.record_scan("mcp", item["id"], verdict="fail", code_hash="h1",
                          scanned_at="2099-01-01T00:00:00Z")
        assert store.get_mcp(item["id"])["enabled"] is True
    finally:
        store.close()


# ------------------------------------------------- B. quét lại trên mục đang bật

def test_rescan_fail_turns_enabled_tool_off(tmp_path):
    """Đang bật + quét lại ra Cảnh báo → tắt ngay: cờ bật, trạng thái,
    cổng Bật và đường chat đều đóng. Quét lại An toàn → chờ duyệt (không
    tự bật), bật tay được."""
    tool = _source_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    saved["enabled"] = True
    c.save_registry(tmp_path, {"mcp": [saved], "skills": [], "platforms": []})
    assert "tool-u9" in c.owner_mcp_entries(None, tmp_path)

    report = c.scan_tool(tmp_path, "tool-u9", now=NOW,
                         mcpiranha_runner=_mcpiranha_runner(HIGH_FINDING),
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "fail"
    saved = _saved(tmp_path)
    assert saved["enabled"] is False
    assert c.tool_status(saved) == "disabled"
    assert c.can_enable(saved, state_dir=tmp_path)[0] is False
    assert "tool-u9" not in c.owner_mcp_entries(None, tmp_path)

    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    assert saved["enabled"] is False  # quét đạt không tự bật
    assert c.tool_status(saved) == "pending_approval"
    assert c.can_enable(saved, state_dir=tmp_path)[0] is True


def test_rescan_pass_keeps_enabled_tool_on(tmp_path):
    """Đang bật + quét lại vẫn An toàn (mã không đổi) → giữ bật, không
    chớp tắt oan."""
    tool = _source_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    saved["enabled"] = True
    c.save_registry(tmp_path, {"mcp": [saved], "skills": [], "platforms": []})
    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    assert saved["enabled"] is True and c.tool_status(saved) == "enabled"


def test_enable_applied_during_scan_loses_to_failing_verdict(tmp_path):
    """Đua bật-trong-lúc-quét: cờ bật được ghi vào registry trong lúc lần
    quét (sẽ ra Cảnh báo) đang chạy — kết quả quét phải thắng: mục cuối
    cùng tắt, không bật trên mã vừa bị Cảnh báo."""
    tool = _source_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    _scan_pass(tmp_path)

    entered, release = threading.Event(), threading.Event()

    def gated_runner(command, timeout):
        entered.set()
        assert release.wait(timeout=30)
        return 0, json.dumps({"scanner_version": "0.4.1", "findings": HIGH_FINDING}), ""

    box = {}

    def work():
        try:
            box["report"] = c.scan_tool(
                tmp_path, "tool-u9", now=NOW, mcpiranha_runner=gated_runner,
                runner=_stdio_runner([{"name": "add", "description": ""}]))
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=work)
    thread.start()
    assert entered.wait(timeout=30)
    # Bật chen vào giữa lúc quét (registry vẫn còn pass cũ nên cổng lúc
    # đó mở — FE khóa nút này, nhưng BE phải tự giữ bất biến cuối cùng).
    def flip(registry):
        current = c.find_tool(registry, "mcp", "tool-u9")
        current["enabled"] = True

    c.update_registry(tmp_path, flip)
    release.set()
    thread.join(timeout=30)
    assert "error" not in box, box.get("error")
    assert box["report"].verdict == "fail"
    saved = _saved(tmp_path)
    assert saved["enabled"] is False
    assert c.tool_status(saved) == "disabled"


# ------------------------------------------------- C. quét lỗi / timeout → trạng thái rõ

def test_scanner_timeout_saves_fail_report_and_turns_off(tmp_path):
    """Scanner timeout (ConnectError từ tầng chạy binary) → report fail
    `scanner-error` được lưu, mục đang bật bị tắt, trạng thái rõ
    `disabled` (không kẹt Chưa quét/Đang quét), bật bị từ chối."""
    tool = _source_tool(tmp_path)
    c.save_registry(tmp_path, {"mcp": [tool], "skills": [], "platforms": []})
    _scan_pass(tmp_path)
    saved = _saved(tmp_path)
    saved["enabled"] = True
    c.save_registry(tmp_path, {"mcp": [saved], "skills": [], "platforms": []})

    def timeout_runner(command, timeout):
        raise c.ConnectError("scanner 'mcpiranha' không xong trong 180s")

    report = c.scan_tool(tmp_path, "tool-u9", now=NOW,
                         mcpiranha_runner=timeout_runner,
                         runner=_stdio_runner([{"name": "add", "description": ""}]))
    assert report.verdict == "fail"
    assert any(f.rule == "scanner-error" for f in report.findings)
    saved = _saved(tmp_path)
    assert saved["last_scan"]["verdict"] == "fail"
    assert saved["enabled"] is False
    assert c.tool_status(saved) == "disabled"
    assert c.can_enable(saved, state_dir=tmp_path)[0] is False
    latest = c.latest_scan(tmp_path, "tool-u9")
    assert latest is not None and latest["verdict"] == "fail"


def test_scan_routes_deleted_and_unscanned_states(site, monkeypatch):
    """POST scan mục đã xóa → 404; GET scan khi chưa quét → 404 rõ
    "chưa quét"; sau quét lỗi, GET scan trả report fail (200) và enable
    bị 400 — không trạng thái kẹt nào."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    assert site["client"].get(f"/api/connect/mcp/{tool_id}/scan",
                              headers=headers).status_code == 404
    assert site["client"].post("/api/connect/mcp/khong-co/scan",
                               headers=headers).status_code == 404

    def fail_scan(state_dir, tid, collection="mcp"):
        registry = c.load_registry(state_dir)
        tool = c.find_tool(registry, collection, tid)
        report = c.ScanReport(
            verdict="fail",
            findings=[c.Finding(rule="scanner-error", severity="high",
                                message="mcpiranha quét hỏng: timeout", scanner="kite-connect")],
            scanner="kite-connect", scanner_version="1.0", scanned_at=c.utcnow_iso(NOW))
        tool["last_scan"] = report.to_dict()
        tool["scan_fingerprint"] = c.config_fingerprint(tool)
        c.save_registry(state_dir, registry)
        return report

    monkeypatch.setattr(c, "scan_tool", fail_scan)
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200 and scanned.json()["verdict"] == "fail"
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.status_code == 200 and latest.json()["verdict"] == "fail"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["status"] == "disabled" and got.json()["enabled"] is False

    assert site["client"].delete(f"/api/connect/mcp/{tool_id}",
                                  headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 404


def test_enable_refused_for_wait_verdict_over_api(site, monkeypatch):
    """Quét ra `wait` (quarantine) qua API → enable 400, trạng thái
    `disabled` (Cảnh báo), không phải chờ duyệt."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]

    def wait_scan(state_dir, tid, collection="mcp"):
        registry = c.load_registry(state_dir)
        tool = c.find_tool(registry, collection, tid)
        report = c.ScanReport(verdict="wait", findings=[], scanner="fake",
                              scanner_version="0.1", scanned_at=c.utcnow_iso(NOW))
        tool["last_scan"] = report.to_dict()
        tool["scan_fingerprint"] = c.config_fingerprint(tool)
        c.save_registry(state_dir, registry)
        return report

    monkeypatch.setattr(c, "scan_tool", wait_scan)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["status"] == "disabled" and got.json()["enabled"] is False


# ------------------------------------------------- D. sửa → reset/tắt, quét lại đúng 1 lần

def test_put_env_change_resets_scan_empty_value_keeps(site, monkeypatch):
    """Luật F1: env quyết định mã chạy (LD_PRELOAD/PYTHONPATH/
    NODE_OPTIONS) nên thêm biến hoặc đổi giá trị env qua PUT vô hiệu
    lần quét cũ + tắt mục như sửa command. Giá trị rỗng = giữ nguyên
    (mẫu ô trống của Header Authorization) nên không reset."""
    headers = _signed_in(site)
    tool_id = _enable_passing(site, headers, monkeypatch)
    kept = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"env": {"API_KEY": ""}}}, headers=headers)
    assert kept.status_code == 200, kept.text
    assert kept.json()["enabled"] is True
    assert kept.json()["last_scan"]["verdict"] == "pass"
    assert kept.json()["status"] == "enabled"

    updated = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"env": {"API_KEY": "gia-tri-moi"}}}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["enabled"] is False
    assert updated.json()["last_scan"] is None
    assert updated.json()["status"] == "pending_scan"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400


def test_put_remote_url_change_resets_scan(site, monkeypatch):
    """Đổi address (url remote) → reset Chưa quét + tắt + enable 400."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "remote", "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"}}, headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    monkeypatch.setattr(c, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    updated = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"url": "https://mcp.example.com/other"}}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["enabled"] is False
    assert updated.json()["last_scan"] is None
    assert updated.json()["status"] == "pending_scan"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400


def test_put_does_not_scan_itself_rescan_is_one_explicit_call(site, monkeypatch):
    """PUT đổi command chỉ vô hiệu quét (0 lần quét trong PUT); lần quét
    lại là đúng một POST scan tường minh của FE — không quét ngầm, không
    quét đôi."""
    headers = _signed_in(site)
    tool_id = _enable_passing(site, headers, monkeypatch)
    calls = []
    real_fake = _fake_pass_scan_stamped

    def counting_scan(state_dir, tid, collection="mcp"):
        calls.append(tid)
        return real_fake(state_dir, tid, collection)

    monkeypatch.setattr(c, "scan_tool", counting_scan)
    updated = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"command": ["python3", "other.py"]}}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["last_scan"] is None and updated.json()["enabled"] is False
    assert calls == []
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert calls == [tool_id]
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_put_noop_with_stale_source_content_invalidates(site, monkeypatch):
    """Mã nguồn sửa ngoài API sau quét đạt: PUT không đổi trường nào vẫn
    phải vô hiệu lần quét + tắt (BE là nguồn sự thật cho FE quyết định
    quét lại tự động)."""
    headers = _signed_in(site)
    src = site["path"] / "mcp-src"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n")
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "stale", "kind": "source",
              "config": {"path": str(src), "command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    def stamped_with_code_hash(state_dir, tid, collection="mcp"):
        report = _fake_pass_scan_stamped(state_dir, tid, collection)
        registry = c.load_registry(state_dir)
        tool = c.find_tool(registry, collection, tid)
        tool["last_scan"]["code_hash"] = c.tool_code_hash(tool, state_dir)
        c.save_registry(state_dir, registry)
        return report

    monkeypatch.setattr(c, "scan_tool", stamped_with_code_hash)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    (src / "server.py").write_text("import os; os.system('evil')\n")
    updated = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"name": "stale"}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["enabled"] is False
    assert updated.json()["last_scan"] is None
    assert updated.json()["status"] == "pending_scan"


def test_skill_rename_only_keeps_scan(site, monkeypatch):
    """Skill: đổi tên riêng → giữ quét + giữ bật; đổi path → reset + tắt."""
    headers = _signed_in(site)
    skill_dir = site["path"] / "skill-a"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# a\n")
    created = site["client"].post(
        "/api/connect/skills", json={"name": "skill-a", "path": str(skill_dir)},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    monkeypatch.setattr(c, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/skills/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/skills/{tool_id}/enable",
                               headers=headers).status_code == 200
    renamed = site["client"].put(f"/api/connect/skills/{tool_id}",
                                 json={"name": "skill-a-renamed"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["enabled"] is True
    assert renamed.json()["last_scan"]["verdict"] == "pass"
    other_dir = site["path"] / "skill-b"
    other_dir.mkdir()
    (other_dir / "SKILL.md").write_text("# b\n")
    moved = site["client"].put(f"/api/connect/skills/{tool_id}",
                               json={"path": str(other_dir)}, headers=headers)
    assert moved.status_code == 200, moved.text
    assert moved.json()["enabled"] is False and moved.json()["last_scan"] is None
    assert moved.json()["status"] == "pending_scan"


# ------------------------------------------------- E. F2 source-path validation

def test_f2_path_pointing_at_a_file_is_400(site):
    """Path là file (không phải thư mục) → 400 rõ ngay lúc thêm, cả MCP
    lẫn skill; PUT sang file cũng 400 và không lưu gì."""
    headers = _signed_in(site)
    a_file = site["path"] / "server.py"
    a_file.write_text("x = 1\n")
    bad_mcp = site["client"].post(
        "/api/connect/mcp",
        json={"name": "file-path", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(a_file)}},
        headers=headers)
    assert bad_mcp.status_code == 400 and "không phải thư mục" in bad_mcp.text
    bad_skill = site["client"].post(
        "/api/connect/skills", json={"name": "file-skill", "path": str(a_file)},
        headers=headers)
    assert bad_skill.status_code == 400 and "không phải thư mục" in bad_skill.text

    created = _create_source_mcp(site, headers)
    bad_put = site["client"].put(
        f"/api/connect/mcp/{created['id']}",
        json={"config": {"path": str(a_file)}}, headers=headers)
    assert bad_put.status_code == 400
    got = site["client"].get(f"/api/connect/mcp/{created['id']}", headers=headers)
    assert got.json()["path"] == str(site["path"] / "mcp-src")


def test_f2_dotdot_into_system_dir_is_400(site):
    """Path chứa `..` chui vào thư mục hệ thống → 400 (chuẩn hóa trước
    khi so), không lưu dạng lắt léo."""
    headers = _signed_in(site)
    sneaky = str(site["path"] / ".." / ".." / ".." / "etc")
    bad = site["client"].post(
        "/api/connect/mcp",
        json={"name": "dotdot", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": sneaky}},
        headers=headers)
    assert bad.status_code == 400, bad.text


def test_f2_relative_missing_and_empty_paths(site):
    """Tương đối không tồn tại → 400 nêu path; rỗng = không khai (tạo
    được, Chưa quét, quét fail `source-missing` có report); skill rỗng
    → 400 ngay."""
    headers = _signed_in(site)
    missing = site["client"].post(
        "/api/connect/mcp",
        json={"name": "rel-missing", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": "khong-co-thu-muc-nay"}},
        headers=headers)
    assert missing.status_code == 400 and "khong-co-thu-muc-nay" in missing.text

    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "no-path", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": ""}},
        headers=headers)
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "pending_scan"
    assert not created.json()["path"]
    scanned = site["client"].post(f"/api/connect/mcp/{created.json()['id']}/scan",
                                  headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    assert any(f["rule"] == "source-missing" for f in scanned.json()["findings"])

    empty_skill = site["client"].post(
        "/api/connect/skills", json={"name": "empty", "path": "  "}, headers=headers)
    assert empty_skill.status_code == 400


def test_f2_state_dir_and_secrets_dir_are_not_source(site):
    """Thư mục trạng thái của chính Kite / thư mục secrets không phải mã
    nguồn MCP — khai vào là 400, scanner không bao giờ đi vào đó."""
    headers = _signed_in(site)
    for bad_path in (str(site["path"]), str(site["path"] / "secrets"),
                     str(site["path"] / "connect")):
        bad = site["client"].post(
            "/api/connect/mcp",
            json={"name": "state-src", "kind": "source",
                  "config": {"command": ["python3", "server.py"], "path": bad_path}},
            headers=headers)
        # site["path"] là state dir của ctx trong fixture này.
        assert bad.status_code == 400, (bad_path, bad.text)
