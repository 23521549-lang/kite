"""Connect API (router riêng, đợt rebuild UI) — sửa MCP/skill, upload skill,
platform tự thêm + thử kết nối, cổng Bật bằng fingerprint mã đã quét.

Harness: app thật từ ``create_app`` (middleware session 401 + route Gói 5) +
router mới mount thêm. Vì ``app.py`` chưa được sửa trong lane này (wave tích
hợp sẽ mount router mới TRƯỚC catch-all ``/{path:path}``), fixture ở đây
chuyển route catch-all về cuối danh sách để giữ đúng thứ tự mount đó.
``auth`` dùng trong test là bản sao logic session/CSRF của ``create_app``
(đọc session từ store); production dùng ``auth`` thật của ``create_app``.
"""

from __future__ import annotations

import hmac
import io
import json
import shutil
import zipfile
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import connect as engine  # noqa: E402
from poc.kaggle_worker.web import connect_api as api  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.connect_store import ConnectStore  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "kham-pha-khoa-hoc"
NOW = 1_795_400_000.0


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

    def test_auth(request):
        # Bản sao logic auth của create_app (session + CSRF) cho router mới.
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
    # Giữ đúng thứ tự mount của production: router mới đứng TRƯỚC catch-all.
    routes = list(app.router.routes)
    catch = next(i for i, r in enumerate(routes) if getattr(r, "path", None) == "/{path:path}")
    routes.append(routes.pop(catch))
    app.router.routes = routes
    client = TestClient(app, base_url="https://testserver")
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


def _fake_pass_scan(state_dir, tool_id, collection="mcp"):
    """Bản scan pass giả, KHÔNG đóng dấu fingerprint (hành vi legacy)."""
    registry = engine.load_registry(state_dir)
    tool = engine.find_tool(registry, collection, tool_id)
    report = engine.ScanReport(verdict="pass", findings=[], scanner="fake",
                               scanner_version="0.1", scanned_at=engine.utcnow_iso(NOW))
    tool["last_scan"] = report.to_dict()
    engine.save_registry(state_dir, registry)
    return report


def _fake_pass_scan_stamped(state_dir, tool_id, collection="mcp"):
    """Bản scan pass giả, CÓ đóng dấu fingerprint như scan thật (engine.scan_tool)."""
    report = _fake_pass_scan(state_dir, tool_id, collection)
    registry = engine.load_registry(state_dir)
    tool = engine.find_tool(registry, collection, tool_id)
    tool["scan_fingerprint"] = engine.config_fingerprint(tool)
    engine.save_registry(state_dir, registry)
    return report


def _create_source_mcp(site, headers, command=("python3", "server.py")):
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "local", "kind": "source",
              "config": {"path": str(site["path"]), "command": list(command)}},
        headers=headers)
    assert created.status_code == 200, created.text
    return created.json()


def _create_skill(site, headers, name="my-skill", dirname="skill"):
    skill_dir = site["path"] / dirname
    skill_dir.mkdir(exist_ok=True)
    (skill_dir / "SKILL.md").write_text("# skill\n")
    created = site["client"].post(
        "/api/connect/skills",
        json={"name": name, "path": str(skill_dir)}, headers=headers)
    assert created.status_code == 200, created.text
    return created.json(), skill_dir


def test_new_routes_need_a_session(site):
    assert site["client"].get("/api/connect/mcp/nope").status_code == 401
    assert site["client"].put("/api/connect/mcp/nope", json={}).status_code == 401
    assert site["client"].post("/api/connect/platforms",
                               json={"name": "x",
                                     "api_url": "https://api.example.com"}).status_code == 401
    assert site["client"].post("/api/connect/skills/upload").status_code == 401


def test_get_single_mcp_and_404(site):
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    got = site["client"].get(f"/api/connect/mcp/{created['id']}", headers=headers)
    assert got.status_code == 200
    assert got.json()["command"] == "python3" and got.json()["status"] == "pending_scan"
    assert site["client"].get("/api/connect/mcp/no-such", headers=headers).status_code == 404
    assert site["client"].get("/api/connect/skills/no-such", headers=headers).status_code == 404


def test_update_mcp_name_only_keeps_scan_command_change_invalidates(site, monkeypatch):
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    renamed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"name": "local-renamed"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "local-renamed"
    assert renamed.json()["enabled"] is True
    assert renamed.json()["last_scan"]["verdict"] == "pass"
    assert renamed.json()["status"] == "enabled"
    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"command": ["python3", "other.py"]}}, headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["enabled"] is False
    assert changed.json()["last_scan"] is None
    assert changed.json()["status"] == "pending_scan"
    assert changed.json()["args"] == ["other.py"]
    # Cổng Bật bắt quét lại sau khi đổi lệnh chạy.
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400


def test_update_mcp_package_version_revalidates_and_invalidates(site, monkeypatch):
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers).json()
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan)
    site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400  # chưa có lock
    bad = site["client"].put(f"/api/connect/mcp/{tool_id}",
                             json={"config": {"version": "latest"}}, headers=headers)
    assert bad.status_code == 400
    evil = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"registry": "https://evil.example.com"}}, headers=headers)
    assert evil.status_code == 400
    ok = site["client"].put(f"/api/connect/mcp/{tool_id}",
                            json={"config": {"version": "1.0.1"}}, headers=headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == "1.0.1"
    assert ok.json()["last_scan"] is None  # đổi version -> quét lại


def test_update_mcp_remote_auth_reseals_and_never_leaks(site):
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "remote", "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"},
              "auth_secret": "tok-OLD"},
        headers=headers).json()
    tool_id = created["id"]
    updated = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"auth_secret": "tok-NEW-SECRET"}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert "tok-NEW-SECRET" not in json.dumps(updated.json())
    assert updated.json()["has_auth"] is True
    from poc.kaggle_worker.web.workers import read_secret

    assert read_secret(engine.secret_path(site["path"], tool_id),
                       sealer=site["ctx"].sealer) == "tok-NEW-SECRET"
    # auth_secret không dùng cho MCP local.
    local = _create_source_mcp(site, headers)
    bad = site["client"].put(f"/api/connect/mcp/{local['id']}",
                             json={"auth_secret": "tok-X"}, headers=headers)
    assert bad.status_code == 400


def test_update_skill_path_and_scanner_change_invalidate_scan(site, monkeypatch):
    headers = _signed_in(site)
    created, _dir = _create_skill(site, headers)
    skill_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan)
    site["client"].post(f"/api/connect/skills/{skill_id}/scan", headers=headers)
    other = site["path"] / "skill-other"
    other.mkdir()
    (other / "SKILL.md").write_text("# other\n")
    changed = site["client"].put(f"/api/connect/skills/{skill_id}",
                                 json={"path": str(other)}, headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["last_scan"] is None
    assert changed.json()["path"] == str(other)
    site["client"].post(f"/api/connect/skills/{skill_id}/scan", headers=headers)
    renamed = site["client"].put(f"/api/connect/skills/{skill_id}",
                                 json={"name": "renamed"}, headers=headers)
    assert renamed.json()["last_scan"]["verdict"] == "pass"  # đổi tên giữ scan
    rescanner = site["client"].put(f"/api/connect/skills/{skill_id}",
                                   json={"scanner": "argus"}, headers=headers)
    assert rescanner.json()["last_scan"] is None  # đổi scanner -> quét lại
    missing = site["client"].put(f"/api/connect/skills/{skill_id}",
                                 json={"path": str(site["path"] / "no-such")},
                                 headers=headers)
    assert missing.status_code == 400
    assert site["client"].put("/api/connect/skills/no-such", json={"name": "x"},
                              headers=headers).status_code == 404


def test_fingerprint_gate_refuses_after_out_of_band_edit(site, monkeypatch):
    """Cổng Bật (engine.can_enable): mã đổi sau lần quét đã đóng dấu thì bị chặn,
    kể cả khi sửa ngoài API; mục chưa từng đóng dấu (legacy) giữ hành vi cũ."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    # Sửa ngoài API (trực tiếp registry): đổi lệnh chạy, không qua PUT.
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "mcp", tool_id)
    tool["config"]["command"] = ["python3", "evil.py"]
    engine.save_registry(site["path"], registry)
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400
    assert "mã đã đổi" in refused.text
    # Legacy: mục quét pass nhưng chưa có dấu thì vẫn bật được như trước.
    legacy = {"id": "t", "kind": "source", "last_scan": {"verdict": "pass", "findings": []}}
    assert engine.can_enable(legacy)[0] is True
    stamped = dict(legacy, scan_fingerprint="0" * 64,
                   config={"command": ["python3", "server.py"]})
    assert engine.can_enable(stamped)[0] is False


def test_upload_md_skill_extracts_metadata_and_scans(site, monkeypatch):
    headers = _signed_in(site)
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    content = ("---\nname: Helper Skill\ndescription: Giúp việc vặt\nversion: 2.3.1\n---\n"
               "# Helper Skill\n\nNội dung skill.\n")
    response = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("helper.md", content, "text/markdown")}, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    tool, scan = body["tool"], body["scan"]
    assert tool["name"] == "Helper Skill"
    assert tool["config"]["description"] == "Giúp việc vặt"
    assert tool["config"]["version"] == "2.3.1"
    assert tool["config"]["source"] == "upload"
    assert scan["verdict"] == "pass"
    assert tool["last_scan"]["verdict"] == "pass"
    skill_file = site["path"] / "connect" / "skills" / tool["id"] / "SKILL.md"
    assert skill_file.read_text(encoding="utf-8") == content


def test_upload_md_without_frontmatter_uses_heading_and_no_version(site, monkeypatch):
    headers = _signed_in(site)
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    content = "# Ghi Chép\n\nTóm tắt cuộc họp hằng tuần.\n"
    response = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("notes.md", content, "text/markdown")}, headers=headers)
    assert response.status_code == 200, response.text
    tool = response.json()["tool"]
    assert tool["name"] == "Ghi Chép"
    assert "Tóm tắt cuộc họp" in tool["config"]["description"]
    assert tool["config"].get("version") is None  # không bịa version


def test_upload_rejects_wrong_suffix_and_bad_zip(site):
    headers = _signed_in(site)
    bad = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("skill.txt", "x", "text/plain")}, headers=headers)
    assert bad.status_code == 400
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README.txt", "không có file md nào")
    no_md = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("skill.zip", buf.getvalue(), "application/zip")}, headers=headers)
    assert no_md.status_code == 400
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../evil.md", "# evil\n")
        zf.writestr("SKILL.md", "# ok\n")
    traversal = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("skill.zip", buf.getvalue(), "application/zip")}, headers=headers)
    assert traversal.status_code == 400
    assert not (site["path"] / "evil.md").exists()


def test_upload_zip_extracts_skill_and_metadata(site, monkeypatch):
    headers = _signed_in(site)
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", "---\nname: Zip Skill\nversion: 0.2.0\n---\n# Zip Skill\n\nMô tả.\n")
        zf.writestr("helper.py", "print('hi')\n")
    response = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("my-skill.zip", buf.getvalue(), "application/zip")}, headers=headers)
    assert response.status_code == 200, response.text
    tool = response.json()["tool"]
    assert tool["name"] == "Zip Skill"
    assert tool["config"]["version"] == "0.2.0"
    skill_dir = site["path"] / "connect" / "skills" / tool["id"]
    assert (skill_dir / "SKILL.md").exists()
    assert (skill_dir / "helper.py").exists()


def test_upload_real_scan_fails_closed_without_scanner_binaries(site):
    """Máy này không có binary skillshield/argus nên lần quét thật phải fail-closed
    (finding skill-scanner-missing), không bao giờ tự cho qua. Đây là kiểm chứng
    hành vi 'chưa kiểm trên scanner thật' — bỏ qua nếu máy có scanner."""
    if shutil.which("skillshield") or shutil.which("argus"):
        pytest.skip("máy này có scanner thật — kiểm chứng fail-closed không áp dụng")
    headers = _signed_in(site)
    response = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("plain.md", "# Plain\n\nMô tả.\n", "text/markdown")},
        headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["scan"]["verdict"] == "fail"
    rules = [f["rule"] for f in response.json()["scan"]["findings"]]
    assert "skill-scanner-missing" in rules
    assert response.json()["tool"]["last_scan"]["verdict"] == "fail"


def test_platform_crud_and_test(site, monkeypatch):
    headers = _signed_in(site)
    http = site["client"].post(
        "/api/connect/platforms",
        json={"name": "x", "api_url": "http://api.example.com"}, headers=headers)
    assert http.status_code == 400  # địa chỉ API phải https
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Acme API", "api_url": "https://api.acme.example/v1"},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    assert created.json()["enabled"] is False
    listed = site["client"].get("/api/connect/platforms/custom", headers=headers).json()
    assert [p["id"] for p in listed] == [platform_id]
    monkeypatch.setattr(api, "_probe_api_url",
                        lambda url, timeout=10: {"ok": True, "status": 200, "ms": 3})
    tested = site["client"].post(f"/api/connect/platforms/{platform_id}/test",
                                 headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is True
    assert tested.json()["url"] == "https://api.acme.example/v1"
    got = site["client"].get(f"/api/connect/platforms/{platform_id}", headers=headers).json()
    assert got["last_check"]["ok"] is True
    assert got["last_check"]["status"] == 200
    changed = site["client"].put(
        f"/api/connect/platforms/{platform_id}",
        json={"api_url": "https://api.acme.example/v2"}, headers=headers)
    assert changed.json()["last_check"] is None  # đổi địa chỉ -> kiểm cũ hết giá trị
    enabled = site["client"].post(f"/api/connect/platforms/{platform_id}/enable",
                                  headers=headers)
    assert enabled.json()["enabled"] is True
    disabled = site["client"].post(f"/api/connect/platforms/{platform_id}/disable",
                                   headers=headers)
    assert disabled.json()["enabled"] is False
    deleted = site["client"].delete(f"/api/connect/platforms/{platform_id}",
                                    headers=headers)
    assert deleted.json() == {"deleted": platform_id}
    assert site["client"].get(f"/api/connect/platforms/{platform_id}",
                              headers=headers).status_code == 404


def test_platform_test_catalogue_github_and_ntfy_unconfigured(site, monkeypatch):
    headers = _signed_in(site)
    seen = {}

    def _fake_probe(url, timeout=10):
        seen["url"] = url
        return {"ok": True, "status": 200, "ms": 2}

    monkeypatch.setattr(api, "_probe_api_url", _fake_probe)
    tested = site["client"].post("/api/connect/platforms/github/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert seen["url"] == "https://api.github.com"
    assert tested.json()["ok"] is True
    assert "không kiểm credential" in tested.json()["note"]
    assert site["client"].get("/api/connect/platforms/github", headers=headers).json()["id"] == "github"
    # ntfy chưa cấu hình trong config test -> 400, không đoán địa chỉ.
    ntfy = site["client"].post("/api/connect/platforms/ntfy/test", headers=headers)
    assert ntfy.status_code == 400
    # Platform catalogue không sửa/xóa được ở đây.
    assert site["client"].put("/api/connect/platforms/github", json={"name": "x"},
                              headers=headers).status_code == 400
    assert site["client"].delete("/api/connect/platforms/github",
                                 headers=headers).status_code == 400
    assert site["client"].post("/api/connect/platforms/no-such/test",
                               headers=headers).status_code == 404


def test_platform_probe_reports_unreachable_honestly(site, monkeypatch):
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Down API", "api_url": "https://down.example.invalid"},
        headers=headers).json()
    monkeypatch.setattr(api, "_probe_api_url",
                        lambda url, timeout=10: {"ok": False, "status": None, "ms": 5,
                                                 "error": "[Errno -2] Name or service not known"})
    tested = site["client"].post(f"/api/connect/platforms/{created['id']}/test",
                                 headers=headers)
    assert tested.json()["ok"] is False
    assert "Errno" in tested.json()["error"]


# ---------------------------------------------------------- WAVE 2: store là nguồn + API key platform

# Key GIẢ chỉ dùng trong test — không phải key thật của bất kỳ tài khoản nào.
FAKE_PLATFORM_KEY = "test-platform-key-NOT-REAL-0123456789abcdef"


def test_platform_create_with_api_key_is_sealed_and_never_leaks(site):
    """POST /platforms nhận api_key: niêm phong vào file riêng 0600, store chỉ
    giữ ref + cờ; key không lộ trong response/DB/tools.json/audit/inventory,
    không lộ plaintext trong file đã niêm phong. PUT giữ nguyên key đã lưu;
    DELETE xóa cả file key."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Acme API", "api_url": "https://api.acme.example/v1",
              "api_key": FAKE_PLATFORM_KEY},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    assert FAKE_PLATFORM_KEY not in created.text
    assert "api_key" not in created.json()
    secret_file = site["path"] / "secrets" / f"connect_platform_{platform_id}"
    assert secret_file.is_file()
    assert secret_file.stat().st_mode & 0o777 == 0o600
    raw = secret_file.read_text(encoding="utf-8")
    assert FAKE_PLATFORM_KEY not in raw
    assert raw.startswith("kite-sealed:v1:")
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        row = store.get_platform(platform_id)
        assert row is not None and row["has_api_key"] is True
        assert row["status"] == "configured"
        assert store.get_platform_api_key(platform_id) == FAKE_PLATFORM_KEY
    finally:
        store.close()
    db_bytes = (site["path"] / "connect" / "connect.sqlite3").read_bytes()
    assert FAKE_PLATFORM_KEY.encode() not in db_bytes
    registry_text = (site["path"] / "connect" / "tools.json").read_text(encoding="utf-8")
    assert FAKE_PLATFORM_KEY not in registry_text
    assert FAKE_PLATFORM_KEY not in json.dumps(site["store"].audit_rows(),
                                               ensure_ascii=False)
    assert FAKE_PLATFORM_KEY not in site["client"].get(
        f"/api/connect/platforms/{platform_id}", headers=headers).text
    assert FAKE_PLATFORM_KEY not in site["client"].get(
        "/api/connect/platforms/custom", headers=headers).text
    assert FAKE_PLATFORM_KEY not in site["client"].get(
        "/api/connect/inventory", headers=headers).text
    # PUT đổi tên/địa chỉ không đụng key đã niêm phong.
    changed = site["client"].put(
        f"/api/connect/platforms/{platform_id}",
        json={"name": "Acme API v2"}, headers=headers)
    assert changed.status_code == 200, changed.text
    assert FAKE_PLATFORM_KEY not in changed.text
    assert secret_file.is_file()
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        assert store.get_platform_api_key(platform_id) == FAKE_PLATFORM_KEY
    finally:
        store.close()
    # DELETE xóa cả file key + row store + mục gương.
    assert site["client"].delete(f"/api/connect/platforms/{platform_id}",
                                 headers=headers).status_code == 200
    assert not secret_file.exists()
    assert site["client"].get(f"/api/connect/platforms/{platform_id}",
                              headers=headers).status_code == 404


def test_platform_create_without_api_key_stores_no_secret(site):
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "No Key API", "api_url": "https://api.example.com"},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    assert not (site["path"] / "secrets" / f"connect_platform_{platform_id}").exists()
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        row = store.get_platform(platform_id)
        assert row is not None and row["has_api_key"] is False
        assert row["status"] == "not_configured"
    finally:
        store.close()
    blank = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Blank", "api_url": "https://api.example.com",
              "api_key": "   "}, headers=headers)
    assert blank.status_code == 400


def test_new_router_and_old_routes_share_state_via_store(site, monkeypatch):
    """Store là nguồn, gương giữ đồng bộ hai chiều: PUT qua router mới thì
    route cũ (inventory) + store đều thấy; quét qua route cũ thì GET mới thấy
    last_scan (store nhận lại từ gương); xóa qua route cũ thì GET mới 404 và
    ghi gương sau đó không hồi sinh mục đã xóa."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    renamed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"name": "renamed-via-store"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    assert inventory["mcp"][0]["name"] == "renamed-via-store"
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        assert store.get_mcp(tool_id)["name"] == "renamed-via-store"
    finally:
        store.close()
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["last_scan"]["verdict"] == "pass"
    assert site["client"].delete(f"/api/connect/mcp/{tool_id}",
                                 headers=headers).status_code == 200
    assert site["client"].get(f"/api/connect/mcp/{tool_id}",
                              headers=headers).status_code == 404
    site["client"].post("/api/connect/platforms",
                        json={"name": "Acme", "api_url": "https://api.acme.example/v1"},
                        headers=headers)
    assert site["client"].get("/api/connect/inventory", headers=headers).json()["mcp"] == []
    assert site["client"].get(f"/api/connect/mcp/{tool_id}",
                              headers=headers).status_code == 404


def test_custom_platform_appears_in_old_inventory_and_upload_lands_in_store(site, monkeypatch):
    """Platform tự thêm (ghi qua store) xuất hiện trong inventory cũ + danh
    sách /platforms; skill upload qua router mới có row trong store và cũng
    hiện trong inventory cũ."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Acme API", "api_url": "https://api.acme.example/v1"},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    by_id = {p["id"]: p for p in inventory["platforms"]}
    assert platform_id in by_id
    assert by_id[platform_id]["status"] == "not_configured"
    assert {p["id"] for p in inventory["platforms"]} >= {"github", "ntfy", "drive", "docs"}
    platforms = site["client"].get("/api/connect/platforms", headers=headers).json()
    assert [p["id"] for p in platforms] == [p["id"] for p in inventory["platforms"]]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    response = site["client"].post(
        "/api/connect/skills/upload",
        files={"file": ("helper.md", "# Helper\n\nMô tả.\n", "text/markdown")},
        headers=headers)
    assert response.status_code == 200, response.text
    skill_id = response.json()["tool"]["id"]
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        row = store.get_skill(skill_id)
        assert row is not None and row["name"] == "Helper"
        assert store.latest_scan("skill", skill_id)["raw_verdict"] == "pass"
    finally:
        store.close()
    inventory = site["client"].get("/api/connect/inventory", headers=headers).json()
    assert [s["id"] for s in inventory["skills"]] == [skill_id]
