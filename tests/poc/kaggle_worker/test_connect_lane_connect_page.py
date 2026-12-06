"""Lane TEST — trang Connect: mục mới quét ngay lúc thêm, cổng bật khóa theo
kết quả quét, quét lại khi đổi version/địa chỉ/lệnh (đóng dấu scan_fingerprint
của config lúc quét), "Thử kết nối" liệt kê tool, API key không lộ, và e2e tối
thiểu qua TestClient thay cho Playwright (repo chưa có hạ tầng e2e cho web —
xem test_e2e_connect_page_contract).

Chỉ dùng SQLite + thư mục tạm (fixture ``site``); không đụng DB thật/demo,
không dùng key thật — mọi token trong file này đều là giá trị giả.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import connect as engine  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "kham-pha-khoa-hoc"
NOW = 1_795_400_000.0
# Token GIẢ chỉ dùng trong test — không phải key thật của bất kỳ tài khoản nào.
FAKE_TOKEN = "tok-FAKE-TEST-ONLY-0123456789abcdef"
REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def site(tmp_path):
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
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "clock": clock,
            "path": tmp_path, "config": config_path}


def _code(clock, offset=0):
    return sec.totp_code(SECRET, int(clock["now"] // 30) + offset)


def _signed_in(site):
    response = site["client"].post(
        "/api/auth/login",
        json={"username": "han", "password": PASSWORD, "code": _code(site["clock"])})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _report(verdict, *, rule="test-finding", severity="high"):
    findings = [] if verdict == "pass" else [
        engine.Finding(rule=rule, severity=severity, message="finding giả cho test")]
    return engine.ScanReport(verdict=verdict, findings=findings, scanner="fake",
                             scanner_version="0.1", scanned_at=engine.utcnow_iso(NOW))


def _fake_scan(verdict, *, lock=None, rule="test-finding", severity="high"):
    """Stand-in cho engine.scan_tool: ghi báo cáo giả như bản thật — kể cả
    đóng dấu ``scan_fingerprint`` của config lúc quét (như scan_tool thật)."""
    def scan(state_dir, tool_id, collection="mcp"):
        registry = engine.load_registry(state_dir)
        tool = engine.find_tool(registry, collection, tool_id)
        report = _report(verdict, rule=rule, severity=severity)
        tool["last_scan"] = report.to_dict()
        tool["scan_fingerprint"] = engine.config_fingerprint(tool)
        if lock is not None:
            tool["lock"] = lock
        engine.save_registry(state_dir, registry)
        return report
    return scan


def _src_dir(site):
    """Thư mục mã nguồn MCP thật dưới state dir (thư mục con được phép;
    chính gốc state dir bị luật F2 chặn — không phải mã nguồn)."""
    src = site["path"] / "mcp-src"
    src.mkdir(exist_ok=True)
    (src / "server.py").write_text("x = 1\n")
    return src


def _create_source_mcp(site, headers, *, name="local", command=("python3", "server.py")):
    response = site["client"].post(
        "/api/connect/mcp",
        json={"name": name, "kind": "source",
              "config": {"path": str(_src_dir(site)), "command": list(command)}},
        headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _create_remote_mcp(site, headers, *, name="remote"):
    response = site["client"].post(
        "/api/connect/mcp",
        json={"name": name, "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"},
              "auth_secret": FAKE_TOKEN},
        headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def _create_skill(site, headers, *, name="my-skill", dirname="skill"):
    skill_dir = site["path"] / dirname
    skill_dir.mkdir(exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# skill\n")
    response = site["client"].post(
        "/api/connect/skills",
        json={"name": name, "path": str(skill_dir), "scanner": "no-such-scanner"},
        headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------- mục mới: tắt + chưa quét

def test_new_mcp_starts_off_and_unscanned(site):
    """Mục mới thêm: tắt (enabled False), trạng thái chờ quét, chưa có last_scan —
    đúng chuỗi "thêm -> quét -> đọc báo cáo -> bật" mà trang Connect hứa."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    assert created["enabled"] is False
    assert created["status"] == "pending_scan"
    assert created.get("last_scan") is None
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    assert inventory["mcp"][0]["status"] == "pending_scan"
    assert inventory["mcp"][0].get("last_scan") is None


def test_new_skill_starts_off_and_unscanned(site):
    headers = _signed_in(site)
    created = _create_skill(site, headers)
    assert created["enabled"] is False
    assert created["status"] == "pending_scan"
    assert created.get("last_scan") is None


def test_new_remote_mcp_starts_off_and_unscanned(site):
    headers = _signed_in(site)
    created = _create_remote_mcp(site, headers)
    assert created["enabled"] is False
    assert created["status"] == "pending_scan"
    assert created["has_auth"] is True


# ---------------------------------------------------------- quét -> bật / khóa

def test_add_scan_pass_then_enable_is_the_add_flow(site, monkeypatch):
    """Luồng trang Connect lúc thêm (FE tạo xong gọi scan ngay): tạo -> quét đạt
    -> trạng thái chờ duyệt -> bật được."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "pass"
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    assert inventory["mcp"][0]["status"] == "pending_approval"
    enabled = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    assert enabled.json()["status"] == "enabled"


def test_scan_fail_locks_the_enable_switch_until_rescan_passes(site, monkeypatch):
    """Cảnh báo (verdict fail): công tắc bật bị khóa — enable 400, trạng thái
    disabled (không phải chờ duyệt); quét lại đạt thì mở khóa."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("fail"))
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.json()["verdict"] == "fail"
    assert scanned.json()["findings"][0]["rule"] == "test-finding"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    assert inventory["mcp"][0]["status"] == "disabled"
    assert inventory["mcp"][0]["enabled"] is False
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.json()["verdict"] == "fail"
    # Quét lại đạt -> bật được.
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_scan_wait_quarantine_also_locks_enable(site, monkeypatch):
    """Verdict wait (vd package chưa đủ 7 ngày quarantine): chưa phải pass nên
    enable vẫn 400 — công tắc chỉ mở khi quét đạt."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("wait", rule="quarantine",
                                                       severity="medium"))
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.json()["verdict"] == "wait"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400


def test_skill_scan_fail_locks_enable_the_same_way(site, monkeypatch):
    headers = _signed_in(site)
    created = _create_skill(site, headers)
    skill_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("fail"))
    scanned = site["client"].post(f"/api/connect/skills/{skill_id}/scan", headers=headers)
    assert scanned.json()["verdict"] == "fail"
    assert site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                               headers=headers).status_code == 400
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert site["client"].post(f"/api/connect/skills/{skill_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    assert site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                               headers=headers).status_code == 200


# ---------------------------------------------------------- đổi version -> quét lại / lock

def _sha512_b64(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode()


def test_package_version_change_breaks_lock_and_blocks_enable_engine():
    """Đổi version package -> lock cũ không khớp integrity của version mới ->
    can_enable từ chối (cổng quét lại ở tầng engine, không cần mạng)."""
    integrity_v1 = _sha512_b64(b"pkg-bytes-v1")
    integrity_v2 = _sha512_b64(b"pkg-bytes-v2")
    tool = {"kind": "package", "config": {
        "ecosystem": "npm", "package": "some-mcp", "version": "1.0.0",
        "registry": engine.OFFICIAL_NPM_REGISTRY},
        "last_scan": {"verdict": "pass"},
        "lock": {"version": "1.0.0",
                 "integrity_sha512": hashlib.sha512(b"pkg-bytes-v1").hexdigest()}}

    def fake_get(url):
        # URL registry không mang version — packument trả cả hai version, mỗi
        # version một integrity riêng; npm_package_metadata tự chọn theo version.
        return {"versions": {
            "1.0.0": {"dist": {
                "tarball": "https://registry.npmjs.org/some-mcp/-/some-mcp-1.0.0.tgz",
                "integrity": integrity_v1}},
            "2.0.0": {"dist": {
                "tarball": "https://registry.npmjs.org/some-mcp/-/some-mcp-2.0.0.tgz",
                "integrity": integrity_v2}}},
            "time": {"1.0.0": "2026-01-01T00:00:00.000Z",
                     "2.0.0": "2026-01-01T00:00:00.000Z"}}

    assert engine.can_enable(tool, registry_get=fake_get) == (True, "")
    # Đổi version 1.0.0 -> 2.0.0 mà giữ lock cũ: lock không khớp -> khóa bật.
    tool["config"]["version"] = "2.0.0"
    ok, reason = engine.can_enable(tool, registry_get=fake_get)
    assert ok is False
    assert "lock" in reason.lower() or "khớp" in reason


def test_package_enable_rechecks_lock_at_enable_time_api(site, monkeypatch):
    """API: package đã quét đạt nhưng lock không khớp lúc bật -> 400; lock khớp
    -> 200. Đây là điểm kiểm "đổi version thì quét lại" mà route enable thực thi."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers).json()
    tool_id = created["id"]
    lock = {"version": "1.0.0",
            "integrity_sha512": hashlib.sha512(b"pkg-bytes-v1").hexdigest()}
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass", lock=lock))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    monkeypatch.setattr(engine, "verify_tool_lock",
                        lambda tool, registry_get=None: (False, "lock KHÔNG khớp registry"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    monkeypatch.setattr(engine, "verify_tool_lock",
                        lambda tool, registry_get=None: (True, "lock khớp registry"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_source_command_change_after_pass_forces_rescan(site, monkeypatch):
    """Đổi lệnh chạy sau khi quét đạt -> enable bị từ chối cho tới khi quét lại:
    lần quét đóng dấu fingerprint của config lúc quét, cổng bật so sánh với
    config hiện tại (poc/kaggle_worker/connect.py: config_fingerprint /
    can_enable). Quét lại đạt -> đóng dấu mới -> bật được."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "mcp", tool_id)
    tool["config"]["command"] = ["python3", "evil-server.py"]
    engine.save_registry(site["path"], registry)
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400, refused.text
    assert "quét lại" in refused.text
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_remote_url_change_after_pass_forces_rescan(site, monkeypatch):
    """Như trên, cho địa chỉ (URL) của MCP remote."""
    headers = _signed_in(site)
    created = _create_remote_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "mcp", tool_id)
    tool["config"]["url"] = "https://mcp.evil.example.com/mcp"
    engine.save_registry(site["path"], registry)
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400, refused.text
    assert "quét lại" in refused.text


def test_rename_only_does_not_force_rescan(site, monkeypatch):
    """Fingerprint cố tình loại tên khỏi vật liệu băm: đổi tên không đổi mã
    chạy nên lần quét đạt vẫn còn hiệu lực."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "mcp", tool_id)
    tool["name"] = "ten-moi"
    engine.save_registry(site["path"], registry)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_legacy_tool_without_fingerprint_keeps_old_behaviour(site, monkeypatch):
    """Mục quét từ trước khi có đóng dấu (không có khóa scan_fingerprint):
    cổng bật giữ hành vi cũ (chỉ kiểm verdict) thay vì khóa hết mục cũ."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]

    def scan_without_stamp(state_dir, tool_id, collection="mcp"):
        registry = engine.load_registry(state_dir)
        tool = engine.find_tool(registry, collection, tool_id)
        tool["last_scan"] = _report("pass").to_dict()
        engine.save_registry(state_dir, registry)
        return _report("pass")

    monkeypatch.setattr(engine, "scan_tool", scan_without_stamp)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).json()["verdict"] == "pass"
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "mcp", tool_id)
    assert "scan_fingerprint" not in tool
    tool["config"]["command"] = ["python3", "other-server.py"]
    engine.save_registry(site["path"], registry)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_stale_fingerprint_tool_is_excluded_from_chat_entries(tmp_path):
    """Mã đổi sau lần quét đạt thì chat cũng không merge mục đó vào opencode
    (owner_mcp_entries bỏ qua), không chỉ cổng /enable chặn."""
    tool = {"id": "tool-abc123", "kind": "source", "name": "local",
            "enabled": True,
            "config": {"command": ["python3", "server.py"]},
            "last_scan": {"verdict": "pass"}}
    registry = engine.empty_registry()
    registry["mcp"] = [tool]
    engine.save_registry(tmp_path, registry)
    tool["scan_fingerprint"] = engine.config_fingerprint(tool)
    engine.save_registry(tmp_path, registry)
    assert "tool-abc123" in engine.owner_mcp_entries(None, tmp_path)
    tool["config"]["command"] = ["python3", "evil-server.py"]
    engine.save_registry(tmp_path, registry)
    assert engine.owner_mcp_entries(None, tmp_path) == {}


# ---------------------------------------------------------- "Thử kết nối" liệt kê tool

def test_test_connection_lists_stdio_tools(site, monkeypatch):
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command: [{"name": "add", "description": ""},
                                         {"name": "search", "description": ""}])
    tested = site["client"].post(f"/api/connect/mcp/{created['id']}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json() == {"ok": True, "tools": ["add", "search"]}


def test_test_connection_stdio_failure_returns_ok_false_not_500(site, monkeypatch):
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)

    def _dead(command):
        raise engine.McpClientError("server chết trước khi trả tools/list")

    monkeypatch.setattr(engine, "list_tools_stdio", _dead)
    tested = site["client"].post(f"/api/connect/mcp/{created['id']}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is False
    assert "server chết" in tested.json()["error"]


def test_test_connection_remote_lists_tools_without_leaking_token(site, monkeypatch):
    headers = _signed_in(site)
    created = _create_remote_mcp(site, headers)
    captured = {}

    def _fake_remote(url, request_headers=None, **kwargs):
        captured["url"] = url
        captured["headers"] = dict(request_headers or {})
        return [{"name": "lookup", "description": ""},
                {"name": "fetch", "description": ""}]

    monkeypatch.setattr(engine, "list_tools_remote", _fake_remote)
    tested = site["client"].post(f"/api/connect/mcp/{created['id']}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json() == {"ok": True, "tools": ["lookup", "fetch"]}
    assert FAKE_TOKEN not in tested.text
    # Probe nội bộ vẫn gửi token cho server (chức năng), nhưng response thì không.
    assert captured["headers"].get("Authorization") == "Bearer " + FAKE_TOKEN
    assert captured["url"] == "https://mcp.example.com/mcp"


def test_test_connection_unknown_tool_is_404_and_needs_session(site, monkeypatch):
    headers = _signed_in(site)
    assert site["client"].post("/api/connect/mcp/no-such-id/test",
                               headers=headers).status_code == 404
    # TestClient giữ cookie phiên sau khi đăng nhập: phải xóa cookie thì request
    # mới thật sự "chưa đăng nhập" (không thì thiếu CSRF sẽ trả 403, không phải 401).
    site["client"].cookies.clear()
    assert site["client"].post("/api/connect/mcp/no-such-id/test").status_code == 401


def test_patch_update_endpoint_does_not_exist_yet(site):
    """Contract mà fallback sửa của FE dựa vào (Connect.api.ts: updateConnectMcp
    thử PUT, gặp 404/405 thì tạo mới -> quét mới -> xóa cũ): BE hiện chưa có
    PATCH cho MCP/skill nên phải trả 404/405, không được âm thầm nhận rồi bỏ qua."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    response = site["client"].patch(f"/api/connect/mcp/{created['id']}",
                                    json={"name": "renamed"}, headers=headers)
    assert response.status_code in (404, 405), response.text
    response = site["client"].patch("/api/connect/skills/no-such-id",
                                    json={"name": "renamed"}, headers=headers)
    assert response.status_code in (404, 405), response.text


# ---------------------------------------------------------- API key không lộ

def test_api_key_never_leaks_in_any_response_log_or_file(site, monkeypatch):
    """Token remote MCP: không có trong bất kỳ response nào (tạo/inventory/quét/
    thử kết nối), không trong audit log, không trong file registry, không lộ
    plaintext trong file secret đã niêm phong."""
    headers = _signed_in(site)
    created = _create_remote_mcp(site, headers)
    tool_id = created["id"]
    assert FAKE_TOKEN not in json.dumps(created, ensure_ascii=False)
    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    assert FAKE_TOKEN not in inventory.text
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert FAKE_TOKEN not in scanned.text
    monkeypatch.setattr(engine, "list_tools_remote",
                        lambda url, request_headers=None, **kw: [{"name": "lookup"}])
    tested = site["client"].post(f"/api/connect/mcp/{tool_id}/test", headers=headers)
    assert FAKE_TOKEN not in tested.text
    audit_blob = json.dumps(site["store"].audit_rows(), ensure_ascii=False)
    assert FAKE_TOKEN not in audit_blob
    registry_text = (site["path"] / "connect" / "tools.json").read_text(encoding="utf-8")
    assert FAKE_TOKEN not in registry_text
    secret_file = engine.secret_path(site["path"], tool_id)
    assert secret_file.exists()
    assert FAKE_TOKEN not in secret_file.read_text(encoding="utf-8")
    # Sau khi xóa MCP, secret file cũng biến mất cùng tool.
    assert site["client"].delete(f"/api/connect/mcp/{tool_id}",
                                 headers=headers).status_code == 200
    assert not secret_file.exists()


# ---------------------------------------------------------- e2e tối thiểu (TestClient thay Playwright)

def test_e2e_connect_page_contract(site, monkeypatch):
    """E2E tối thiểu qua TestClient (repo chưa có hạ tầng Playwright cho web —
    không có @playwright/test, không có thư mục e2e/config cho web; xem
    test_connect_page_sections_present_in_source): toàn bộ hành trình của
    trang Connect — inventory 3 nhóm MCP/Skill/Nền tảng -> thêm MCP -> quét
    ngay lúc thêm -> bật -> thử kết nối liệt kê tool -> tắt -> gỡ."""
    headers = _signed_in(site)
    client = site["client"]
    inventory = client.get("/api/connect/inventory", headers=headers).json()
    assert set(inventory) == {"mcp", "skills", "platforms"}
    assert {p["id"] for p in inventory["platforms"]} >= {"github", "ntfy", "drive", "docs"}
    created = _create_source_mcp(site, headers)
    assert created["status"] == "pending_scan"
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert client.post(f"/api/connect/mcp/{created['id']}/scan",
                       headers=headers).json()["verdict"] == "pass"
    assert client.post(f"/api/connect/mcp/{created['id']}/enable",
                       headers=headers).json()["enabled"] is True
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command: [{"name": "add", "description": ""}])
    assert client.post(f"/api/connect/mcp/{created['id']}/test",
                       headers=headers).json() == {"ok": True, "tools": ["add"]}
    assert client.post(f"/api/connect/mcp/{created['id']}/disable",
                       headers=headers).json()["enabled"] is False
    assert client.delete(f"/api/connect/mcp/{created['id']}",
                         headers=headers).json() == {"deleted": created["id"]}
    assert client.get("/api/connect/inventory", headers=headers).json()["mcp"] == []


def test_edit_fallback_recreate_scan_delete_old_flow(site, monkeypatch):
    """Luồng "sửa" mà FE mới dùng khi chưa có PATCH (Connect.api.ts:
    updateConnectMcp fallback): tạo mục mới với lệnh đã sửa -> quét mới ->
    xóa mục cũ. Mục mới luôn quét lại từ đầu, không thừa hưởng verdict cũ."""
    headers = _signed_in(site)
    client = site["client"]
    old = _create_source_mcp(site, headers, name="local",
                             command=("python3", "server.py"))
    monkeypatch.setattr(engine, "scan_tool", _fake_scan("pass"))
    assert client.post(f"/api/connect/mcp/{old['id']}/scan",
                       headers=headers).json()["verdict"] == "pass"
    assert client.post(f"/api/connect/mcp/{old['id']}/enable",
                       headers=headers).status_code == 200
    # "Sửa" lệnh chạy: tạo mới (tắt, chưa quét), quét, rồi mới xóa cũ.
    new = _create_source_mcp(site, headers, name="local",
                             command=("python3", "server-v2.py"))
    assert new["status"] == "pending_scan"
    assert new["enabled"] is False
    assert client.post(f"/api/connect/mcp/{new['id']}/enable",
                       headers=headers).status_code == 400
    assert client.post(f"/api/connect/mcp/{new['id']}/scan",
                       headers=headers).json()["verdict"] == "pass"
    assert client.post(f"/api/connect/mcp/{new['id']}/enable",
                       headers=headers).status_code == 200
    assert client.delete(f"/api/connect/mcp/{old['id']}",
                         headers=headers).status_code == 200
    inventory = client.get("/api/connect/inventory", headers=headers).json()
    assert [item["id"] for item in inventory["mcp"]] == [new["id"]]
    assert inventory["mcp"][0]["command"] == "python3"
    assert inventory["mcp"][0]["args"] == ["server-v2.py"]


def test_connect_page_tabs_and_scan_on_add_present_in_source():
    """Hợp đồng tĩnh của trang Connect mới (UI rebuild): 3 tab thật MCP / Skill
    / Công cụ, form Thêm MCP + Thêm Skill, thêm xong quét ngay (onAdded ->
    runScan -> scanConnectMcp/scanConnectSkill), nhãn "Đang quét…" / "Chưa
    quét", và fallback sửa "tạo mới -> quét mới -> xóa cũ" trong
    Connect.api.ts. Route 'connect' vẫn có trong App.tsx.

    Tab sau UI rebuild là tablist tùy biến (``div.cn-tabs[role=tablist]`` +
    3 ``button[role=tab]``), không còn Mantine ``Tabs.Tab`` — test cũ đòi
    chuỗi ``<Tabs.Tab value="mcp">`` nên đỏ dù sản phẩm vẫn đủ 3 tab
    (lane c2-e2e xác định: test cũ lệch cấu trúc, sản phẩm không mất tab).
    Khóa hành vi thật: đúng 3 tab với khóa mcp/skill/platform, nhãn
    MCP/Skill/Công cụ kèm số đếm, ``aria-selected`` + ``onClick`` đổi tab,
    tab mặc định là MCP, và mỗi tab có panel riêng hiện theo tab đang chọn
    (chuyển tab thật được khóa thêm ở test_connect_e2e.py)."""
    connect_tsx = (REPO_ROOT / "web" / "src" / "pages" / "Connect.tsx").read_text(
        encoding="utf-8")
    connect_api = (REPO_ROOT / "web" / "src" / "pages" / "Connect.api.ts").read_text(
        encoding="utf-8")
    vi = (REPO_ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    app_tsx = (REPO_ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    # 3 tab chuyển được: tablist + đúng 3 nút tab, mặc định mở tab MCP.
    assert 'className="cn-tabs" role="tablist"' in connect_tsx
    assert connect_tsx.count('role="tab"') == 3
    assert connect_tsx.count('role="tabpanel"') == 3
    assert "useState<TabKey>('mcp')" in connect_tsx
    for key, label_expr, count_expr in (
            ("mcp", "MCP", "{mcp.length}"),
            ("skill", "Skill", "{skills.length}"),
            # Nhãn tab Công cụ đi qua i18n (connect.tab.tools), không còn
            # chuỗi cứng trong Connect.tsx.
            ("platform", "{t('connect.tab.tools')}", "{platforms.length}")):
        assert f"aria-selected={{tab === '{key}'}}" in connect_tsx
        assert f"onClick={{() => setTab('{key}')}}" in connect_tsx
        assert f"{label_expr} <span className=\"cn-tab-count\">{count_expr}</span>" in connect_tsx
        assert f"{{tab === '{key}' ? (" in connect_tsx
    assert '"connect.tab.tools": "Công cụ"' in vi
    assert "AddMcpModal" in connect_tsx and "AddSkillModal" in connect_tsx
    assert "EditMcpModal" in connect_tsx and "EditSkillModal" in connect_tsx
    # Thêm xong quét ngay: onAdded của cả hai form đều gọi runScan, runScan gọi
    # đúng endpoint scan của từng loại.
    assert "runScan('mcp', item)" in connect_tsx
    assert "runScan('skill', item)" in connect_tsx
    assert "scanConnectMcp(item.id)" in connect_tsx
    assert "scanConnectSkill(item.id)" in connect_tsx
    # Nhãn trạng thái quét trên thẻ (qua i18n, giá trị VI khóa ở dưới).
    assert "t('connect.scan.running')" in connect_tsx
    assert "t('connect.scan.none')" in connect_tsx
    assert '"connect.scan.none": "Chưa quét."' in vi
    assert '"connect.scan.running": "Đang quét…"' in vi
    assert '"connect.status.pending-scan": "chờ quét"' in vi
    assert '"connect.enable.blocked-scan"' in vi
    # Fallback sửa khi chưa có PATCH: tạo mới -> quét mới -> xóa cũ (cả 2 loại).
    assert "createConnectMcpFull(body)" in connect_api
    assert "await scanConnectMcp(created.id)" in connect_api
    assert "await deleteConnectMcp(id)" in connect_api
    assert "await scanConnectSkill(created.id)" in connect_api
    assert "await deleteConnectSkill(id)" in connect_api
    assert "path: 'connect'" in app_tsx
