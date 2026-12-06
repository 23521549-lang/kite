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
import http.client
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import connect as engine  # noqa: E402
from poc.kaggle_worker.web import connect as connect_web  # noqa: E402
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


def _src_dir(site):
    """Thư mục mã nguồn MCP thật dưới state dir (thư mục con được phép;
    chính gốc state dir bị luật F2 chặn — không phải mã nguồn)."""
    src = site["path"] / "mcp-src"
    src.mkdir(exist_ok=True)
    (src / "server.py").write_text("x = 1\n")
    return src


def _create_source_mcp(site, headers, command=("python3", "server.py")):
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "local", "kind": "source",
              "config": {"path": str(_src_dir(site)), "command": list(command)}},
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


def test_add_mcp_source_path_must_be_a_real_directory(site):
    """F2: ``config.path`` (source dir on the server) is optional at add time
    (no path = scan fails ``source-missing`` later), but a declared path must
    be a real directory — same law as the skill form — so a typo is a clear
    400 at add time instead of a scan-time surprise."""
    headers = _signed_in(site)
    missing = site["client"].post(
        "/api/connect/mcp",
        json={"name": "bad-path", "kind": "source",
              "config": {"command": ["python3", "server.py"],
                         "path": str(site["path"] / "khong-co-thu-muc-nay")}},
        headers=headers)
    assert missing.status_code == 400, missing.text
    a_file = site["path"] / "not-a-dir.txt"
    a_file.write_text("x")
    not_dir = site["client"].post(
        "/api/connect/mcp",
        json={"name": "file-path", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(a_file)}},
        headers=headers)
    assert not_dir.status_code == 400, not_dir.text
    not_str = site["client"].post(
        "/api/connect/mcp",
        json={"name": "int-path", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": 42}},
        headers=headers)
    assert not_str.status_code == 400, not_str.text
    # No path at all still creates (the scan is what refuses to pass it).
    no_path = site["client"].post(
        "/api/connect/mcp",
        json={"name": "no-path", "kind": "source",
              "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert no_path.status_code == 200, no_path.text
    assert no_path.json()["source"] is None
    # A real directory is stored and readable back on the flat fields.
    src = site["path"] / "mcp-src"
    src.mkdir()
    ok = site["client"].post(
        "/api/connect/mcp",
        json={"name": "with-path", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["source"] == str(src)
    got = site["client"].get(f"/api/connect/mcp/{ok.json()['id']}", headers=headers)
    assert got.status_code == 200
    assert got.json()["source"] == str(src) and got.json()["path"] == str(src)


def test_update_mcp_source_path_validates_and_can_clear(site, monkeypatch):
    """F2 (PUT): the same directory law on edit; setting a real path stores
    it and invalidates the old scan (``path`` is in the scan fingerprint);
    clearing it with an empty string removes the path (and invalidates)."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "editable", "kind": "source",
              "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    bad = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"path": str(site["path"] / "khong-co-thu-muc-nay")}},
        headers=headers)
    assert bad.status_code == 400, bad.text
    src = site["path"] / "edited-src"
    src.mkdir()
    ok = site["client"].put(f"/api/connect/mcp/{tool_id}",
                            json={"config": {"path": str(src)}}, headers=headers)
    assert ok.status_code == 200, ok.text
    assert ok.json()["source"] == str(src)
    assert ok.json()["last_scan"] is None  # đổi path -> quét lại
    cleared = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": ""}}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["source"] is None


def test_add_and_update_mcp_system_source_path_is_400(site):
    """Cứng hóa F2: thư mục hệ thống (gốc filesystem, /etc, /usr...) qua
    được ``is_dir()`` nhưng không bao giờ là mã nguồn MCP — thêm/sửa với
    path như vậy phải 400 rõ ràng, không lưu gì."""
    headers = _signed_in(site)
    for system_path in ("/", "/etc"):
        refused = site["client"].post(
            "/api/connect/mcp",
            json={"name": "sys-path", "kind": "source",
                  "config": {"command": ["python3", "server.py"], "path": system_path}},
            headers=headers)
        assert refused.status_code == 400, refused.text
        assert "hệ thống" in refused.json()["error"]
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "editable", "kind": "source",
              "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    refused = site["client"].put(
        f"/api/connect/mcp/{created.json()['id']}",
        json={"config": {"path": "/usr"}}, headers=headers)
    assert refused.status_code == 400, refused.text
    assert "hệ thống" in refused.json()["error"]
    got = site["client"].get(f"/api/connect/mcp/{created.json()['id']}", headers=headers)
    assert got.json()["source"] is None  # PUT bị chặn không lưu gì


def test_clean_mcp_source_path_blocks_system_dirs_and_subdirs(tmp_path, monkeypatch):
    """Luật chặn (c2-fix2 N1, dùng chung engine.system_source_path): gốc
    hệ thống VÀ thư mục con của chúng đều bị chặn (vd /etc/ssl), symlink
    trỏ vào thư mục hệ thống bị chặn như chính thư mục đó; /usr/local là
    ngoại lệ duy nhất trong cây /usr, thư mục nguồn thật thì hợp lệ."""
    for bad in ("/etc", "/etc/ssl", "/", "/usr", "/usr/bin"):
        with pytest.raises(HTTPException) as exc:
            connect_web._clean_mcp_source_path({"path": bad}, tmp_path)
        assert exc.value.status_code == 400, bad
        assert "hệ thống" in exc.value.detail
    link = tmp_path / "link-to-etc"
    link.symlink_to("/etc")
    with pytest.raises(HTTPException) as exc:
        connect_web._clean_mcp_source_path({"path": str(link)}, tmp_path)
    assert exc.value.status_code == 400
    config = {"path": "/usr/local"}
    connect_web._clean_mcp_source_path(config, tmp_path)
    assert config["path"] == "/usr/local"
    src = tmp_path / "my-mcp"
    src.mkdir()
    config = {"path": str(src)}
    connect_web._clean_mcp_source_path(config, tmp_path)
    assert config["path"] == str(src)


def test_add_mcp_relative_source_path_stored_absolute_and_scan_uses_it(site, monkeypatch):
    """Cứng hóa F2: path tương đối được quy về tuyệt đối theo state dir
    của Kite (thư mục chứa config) và lưu dạng tuyệt đối — không phụ
    thuộc cwd của tiến trình server — và lần quét dùng đúng thư mục đó.
    PUT path tương đối cũng vậy."""
    headers = _signed_in(site)
    rel = site["path"] / "rel-src"
    rel.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "relative", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": "rel-src"}},
        headers=headers)
    assert created.status_code == 200, created.text
    assert created.json()["source"] == str(rel)
    tool_id = created.json()["id"]

    seen: list[str] = []

    def fake_piranha(path, *, runner=None, timeout=180):
        seen.append(str(path))
        return [], "0.4.1"

    monkeypatch.setattr(engine, "run_mcpiranha", fake_piranha)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command, *, timeout=30, runner=None: [])
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "pass"
    assert seen == [str(rel)]

    rel2 = site["path"] / "rel-src-2"
    rel2.mkdir()
    updated = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": "./rel-src-2"}}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["source"] == str(rel2)
    assert updated.json()["last_scan"] is None  # đổi path -> quét lại


def test_scan_hand_edited_non_str_path_returns_fail_report_not_500(site, monkeypatch):
    """Cứng hóa F2: ``tools.json`` sửa tay chứa ``config.path`` là số lọt
    qua cửa API — quét phải trả 200 + report fail ``source-missing``
    được lưu, không phải 500 vì ``TypeError`` ở tầng quét."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "hand-edited", "kind": "source",
              "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    registry = engine.load_registry(site["path"])
    engine.find_tool(registry, "mcp", tool_id)["config"]["path"] = 42
    engine.save_registry(site["path"], registry)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command, *, timeout=30, runner=None: [])
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    assert any(f["rule"] == "source-missing" and f["severity"] == "high"
               for f in scanned.json()["findings"])
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["verdict"] == "fail"


def test_scan_mcpiranha_error_returns_saved_fail_report(site, monkeypatch):
    """Cứng hóa F2: mcpiranha quét hỏng (``ConnectError``) trước đây làm
    route quét trả 400 và không lưu report nào. Nay route trả report
    fail ``scanner-error`` như quét thường và report được lưu."""
    headers = _signed_in(site)
    src = site["path"] / "broken-scan-src"
    src.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "broken-scan", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    def broken_piranha(path, *, runner=None, timeout=180):
        raise engine.ConnectError("mcpiranha thoát mã 3: boom")

    monkeypatch.setattr(engine, "run_mcpiranha", broken_piranha)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command, *, timeout=30, runner=None: [])
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    errors = [f for f in scanned.json()["findings"] if f["rule"] == "scanner-error"]
    assert len(errors) == 1 and errors[0]["severity"] == "high"
    assert "mcpiranha thoát mã 3" in errors[0]["message"]
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["verdict"] == "fail"
    assert any(f["rule"] == "scanner-error" for f in latest.json()["findings"])


def test_add_and_update_skill_system_path_is_400(site):
    """3e: path thư mục skill chịu cùng guard thư mục hệ thống như path
    mã nguồn MCP — ``/`` hay ``/etc`` không bao giờ là thư mục của một
    skill. PUT path hệ thống bị chặn và không lưu gì."""
    headers = _signed_in(site)
    for bad in ("/", "/etc"):
        refused = site["client"].post(
            "/api/connect/skills", json={"name": "sys", "path": bad}, headers=headers)
        assert refused.status_code == 400, refused.text
        assert "hệ thống" in refused.text
    created, skill_dir = _create_skill(site, headers)
    skill_id = created["id"]
    refused = site["client"].put(f"/api/connect/skills/{skill_id}",
                                 json={"path": "/usr"}, headers=headers)
    assert refused.status_code == 400, refused.text
    assert "hệ thống" in refused.text
    kept = site["client"].get(f"/api/connect/skills/{skill_id}", headers=headers)
    assert kept.json()["path"] == str(skill_dir)


def test_add_skill_relative_path_stored_absolute(site):
    """3e: path skill tương đối được quy về tuyệt đối theo state dir của
    Kite và lưu dạng tuyệt đối — không phụ thuộc cwd của tiến trình
    server. PUT path tương đối cũng vậy."""
    headers = _signed_in(site)
    rel = site["path"] / "rel-skill"
    rel.mkdir()
    (rel / "SKILL.md").write_text("# rel\n")
    created = site["client"].post(
        "/api/connect/skills", json={"name": "rel", "path": "rel-skill"}, headers=headers)
    assert created.status_code == 200, created.text
    assert created.json()["path"] == str(rel)
    skill_id = created.json()["id"]

    rel2 = site["path"] / "rel-skill-2"
    rel2.mkdir()
    (rel2 / "SKILL.md").write_text("# rel2\n")
    updated = site["client"].put(f"/api/connect/skills/{skill_id}",
                                 json={"path": "./rel-skill-2"}, headers=headers)
    assert updated.status_code == 200, updated.text
    assert updated.json()["path"] == str(rel2)


def test_scan_package_network_error_returns_saved_fail_report(site, monkeypatch):
    """3e: quét package mà registry không tới được (``ConnectError`` tầng
    HTTP) trước đây làm route trả 400 và không lưu report. Nay route trả
    report fail ``package-error`` như quét thường và report được lưu."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg-net", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    def dead_registry(url, *, timeout=30):
        raise engine.ConnectError(f"không GET được {url}: timed out")

    monkeypatch.setattr(engine, "_http_get_json", dead_registry)
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    errors = [f for f in scanned.json()["findings"] if f["rule"] == "package-error"]
    assert len(errors) == 1 and errors[0]["severity"] == "high"
    assert "timed out" in errors[0]["message"]
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["verdict"] == "fail"
    assert any(f["rule"] == "package-error" for f in latest.json()["findings"])


def _cut_response_urlopen(request, timeout=30):
    """urlopen succeeds but the body read is cut — the IncompleteRead shape
    the FE probe hit at connect.py's PyPI read."""
    class CutResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            raise http.client.IncompleteRead(b"partial", 64)

    return CutResponse()


def _raising_urlopen(exc):
    def urlopen(request, timeout=30):
        raise exc

    return urlopen


@pytest.mark.parametrize("dead_urlopen", [
    pytest.param(_cut_response_urlopen, id="incomplete-read"),
    pytest.param(_raising_urlopen(http.client.RemoteDisconnected("remote closed")),
                 id="remote-disconnected"),
    pytest.param(_raising_urlopen(ConnectionError("connection reset by peer")),
                 id="connection-error"),
])
def test_scan_package_transport_error_returns_200_with_saved_report(
        site, monkeypatch, dead_urlopen):
    """c2-netfix: lỗi vận chuyển mạng thô ở tầng HTTP (đọc body bị cắt,
    peer đóng kết nối, connection reset) trước đây thoát khỏi vòng bọc
    package-error và route trả 500 trần, không report. Nay route trả 200
    kèm report fail package-error có lý do mạng/registry, report được
    lưu, và mục không bật được."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg-transport", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    monkeypatch.setattr(engine.urllib.request, "urlopen", dead_urlopen)
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    errors = [f for f in scanned.json()["findings"] if f["rule"] == "package-error"]
    assert len(errors) == 1 and errors[0]["severity"] == "high"
    assert "mạng/registry không tới được" in errors[0]["message"]
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["verdict"] == "fail"
    assert any(f["rule"] == "package-error" for f in latest.json()["findings"])
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400, refused.text


def test_package_connection_test_network_error_returns_ok_false_not_500(site, monkeypatch):
    """c2-netfix: nút thử kết nối của package hỏng ở tầng mạng cũng trả
    ok:false có lý do, không 500 trần."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg-probe-net", "kind": "package",
              "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                         "version": "2026.11.18"}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    monkeypatch.setattr(engine.urllib.request, "urlopen",
                        _raising_urlopen(ConnectionError("connection reset by peer")))
    tested = site["client"].post(f"/api/connect/mcp/{tool_id}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    assert tested.json()["ok"] is False
    assert "không tới được" in tested.json()["error"]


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


def test_update_mcp_kind_source_to_package_resets_scan_and_disables(site, monkeypatch):
    """F2 đổi kind: mục ``npx`` dạng source chuyển sang package tại chỗ
    qua PUT (không xóa + thêm lại) — config bị kiểm theo luật package,
    khóa của kind cũ (command/path) bị gỡ, lần quét cũ vô hiệu + mục tắt
    như đổi mã chạy, cổng Bật bắt quét lại theo kind mới."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "npx-fs", "kind": "source",
              "config": {"command": ["npx", "-y",
                                     "@modelcontextprotocol/server-filesystem", "/tmp"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "package",
              "config": {"ecosystem": "npm",
                         "package": "@modelcontextprotocol/server-filesystem",
                         "version": "2025.1.0"}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["kind"] == "package"
    assert body["package_name"] == "@modelcontextprotocol/server-filesystem"
    assert body["version"] == "2025.1.0"
    assert body["enabled"] is False
    assert body["last_scan"] is None
    assert body["status"] == "pending_scan"
    # Khóa của kind cũ không mang sang kind mới.
    assert body.get("command") is None and body["source"] is None
    assert "command" not in body["config"] and "path" not in body["config"]
    assert body["config"]["ecosystem"] == "npm"
    assert body["config"]["registry"] == engine.OFFICIAL_NPM_REGISTRY
    # Cổng Bật đóng cho tới khi quét lại theo kind mới.
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["kind"] == "package" and got.json()["last_scan"] is None


def test_update_mcp_kind_change_missing_required_fields_is_400(site):
    """Đổi kind mà payload thiếu trường bắt buộc của kind đích -> 400 và
    mục giữ nguyên kind/config cũ (không lưu nửa vời). Trường của kind
    cũ không được dùng thay trường bắt buộc của kind mới."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    for payload in (
        {"kind": "package"},  # không config
        {"kind": "package", "config": {"ecosystem": "npm"}},  # thiếu package+version
        {"kind": "package", "config": {"package": "some-mcp"}},  # thiếu version
        {"kind": "package", "config": {"package": "some-mcp", "version": "latest"}},
        {"kind": "remote", "config": {}},  # thiếu url
        {"kind": "remote", "config": {"url": "http://mcp.example.com"}},
        {"kind": "bogus", "config": {}},
        {"kind": "", "config": {}},
    ):
        resp = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                  json=payload, headers=headers)
        assert resp.status_code == 400, (payload, resp.text)
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["kind"] == "source" and got.json()["command"] == "python3"
    # ``version`` của mục source không được dùng làm version package.
    versioned = site["client"].post(
        "/api/connect/mcp",
        json={"name": "versioned", "kind": "source",
              "config": {"command": ["python3", "server.py"], "version": "1.0.0"}},
        headers=headers)
    assert versioned.status_code == 200, versioned.text
    resp = site["client"].put(
        f"/api/connect/mcp/{versioned.json()['id']}",
        json={"kind": "package", "config": {"package": "some-mcp"}}, headers=headers)
    assert resp.status_code == 400, resp.text
    # Chiều ngược: package -> source thiếu command cũng 400.
    pkg = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert pkg.status_code == 200, pkg.text
    for payload in ({"kind": "source", "config": {}},
                    {"kind": "source", "config": {"path": str(_src_dir(site))}}):
        resp = site["client"].put(f"/api/connect/mcp/{pkg.json()['id']}",
                                  json=payload, headers=headers)
        assert resp.status_code == 400, (payload, resp.text)
    got = site["client"].get(f"/api/connect/mcp/{pkg.json()['id']}", headers=headers)
    assert got.json()["kind"] == "package"


def test_update_mcp_kind_local_to_source_without_config_resets_scan(site, monkeypatch):
    """local<->source dùng chung bộ khóa: đổi kind không kèm config vẫn
    qua validate bằng lệnh cũ, nhưng vẫn tính là mã đã đổi (kind nằm
    trong fingerprint) nên lần quét cũ vô hiệu + mục tắt."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "local-mcp", "kind": "local",
              "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    changed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"kind": "source"}, headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["kind"] == "source"
    assert changed.json()["args"] == ["server.py"]  # lệnh cũ giữ nguyên
    assert changed.json()["enabled"] is False
    assert changed.json()["last_scan"] is None
    assert changed.json()["status"] == "pending_scan"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400


def test_update_mcp_explicit_same_kind_keeps_old_behavior(site, monkeypatch):
    """Gửi kind trùng kind hiện tại = không đổi kind: hành vi như cũ —
    đổi tên giữ lần quét + trạng thái bật, đổi lệnh vẫn vô hiệu quét."""
    headers = _signed_in(site)
    created = _create_source_mcp(site, headers)
    tool_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    renamed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"kind": "source", "name": "renamed"},
                                 headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["enabled"] is True
    assert renamed.json()["last_scan"]["verdict"] == "pass"
    assert renamed.json()["status"] == "enabled"
    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "source", "config": {"command": ["python3", "other.py"]}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["enabled"] is False
    assert changed.json()["last_scan"] is None


def test_update_mcp_kind_remote_secret_lifecycle(site):
    """Đổi kind quanh remote: rời remote thì token niêm phong + cờ
    has_auth bị gỡ; vào remote kèm auth_secret trong cùng PUT thì token
    mới được niêm phong; auth_secret với kind đích không phải remote
    vẫn 400."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "remote", "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"},
              "auth_secret": "tok-OLD"},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    secret_file = engine.secret_path(site["path"], tool_id)
    assert created.json()["has_auth"] is True and secret_file.exists()
    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "source", "config": {"command": ["python3", "server.py"]}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["kind"] == "source"
    assert changed.json()["has_auth"] is False
    assert changed.json()["url"] is None
    assert not secret_file.exists()
    back = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "remote", "config": {"url": "https://mcp.example.com/v2"},
              "auth_secret": "tok-NEW"},
        headers=headers)
    assert back.status_code == 200, back.text
    assert back.json()["kind"] == "remote" and back.json()["has_auth"] is True
    assert "tok-NEW" not in json.dumps(back.json())
    from poc.kaggle_worker.web.workers import read_secret

    assert read_secret(secret_file, sealer=site["ctx"].sealer) == "tok-NEW"
    bad = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"},
              "auth_secret": "tok-X"},
        headers=headers)
    assert bad.status_code == 400, bad.text
    to_pkg = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert to_pkg.status_code == 200, to_pkg.text
    assert to_pkg.json()["has_auth"] is False and not secret_file.exists()


def test_package_ecosystem_pypi_stored_and_switchable(site, monkeypatch):
    """Ecosystem chọn được npm/PyPI và lưu đúng: POST PyPI (kể cả viết
    ``PyPI``) lưu ecosystem ``pypi`` + registry pypi.org; PUT đổi
    ecosystem npm->pypi không kèm registry thì registry suy lại theo
    ecosystem mới; đổi kind source->package PyPI (ca uvx) lưu đúng cả
    hai; ecosystem lạ -> 400."""
    headers = _signed_in(site)
    pypi = site["client"].post(
        "/api/connect/mcp",
        json={"name": "fetch", "kind": "package",
              "config": {"ecosystem": "PyPI", "package": "mcp-server-fetch",
                         "version": "2025.4.7"}},
        headers=headers)
    assert pypi.status_code == 200, pypi.text
    assert pypi.json()["config"]["ecosystem"] == "pypi"
    assert pypi.json()["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY
    npm_pkg = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert npm_pkg.status_code == 200, npm_pkg.text
    tool_id = npm_pkg.json()["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    switched = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"ecosystem": "pypi", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert switched.status_code == 200, switched.text
    assert switched.json()["config"]["ecosystem"] == "pypi"
    assert switched.json()["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY
    assert switched.json()["last_scan"] is None  # đổi ecosystem -> quét lại
    bad = site["client"].put(f"/api/connect/mcp/{tool_id}",
                             json={"config": {"ecosystem": "cargo"}}, headers=headers)
    assert bad.status_code == 400, bad.text
    src = site["client"].post(
        "/api/connect/mcp",
        json={"name": "uvx-fetch", "kind": "source",
              "config": {"command": ["uvx", "mcp-server-fetch"]}},
        headers=headers)
    assert src.status_code == 200, src.text
    conv = site["client"].put(
        f"/api/connect/mcp/{src.json()['id']}",
        json={"kind": "package",
              "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                         "version": "2025.4.7"}},
        headers=headers)
    assert conv.status_code == 200, conv.text
    assert conv.json()["kind"] == "package"
    assert conv.json()["config"]["ecosystem"] == "pypi"
    assert conv.json()["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY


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


# ------------------------------------------------------------------ F1 (REDO-100 loop-fix):
# giá trị biến môi trường MCP không bao giờ về trình duyệt — chỉ tên key.
_ENV_KEY = "KITE_F1F3_MARKER"
_ENV_VALUE = "marker-value-f1f3-9f31"


def _create_source_mcp_with_env(site, headers):
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "local-env", "kind": "source",
              "config": {"path": str(_src_dir(site)),
                         "command": ["python3", "server.py"],
                         "env": {_ENV_KEY: _ENV_VALUE}}},
        headers=headers)
    assert created.status_code == 200, created.text
    return created.json()


def test_get_mcp_never_returns_env_values(site):
    """F1: GET một MCP sau khi tạo kèm env marker -> response KHÔNG chứa
    giá trị env; chỉ tên key qua ``env_keys`` (cả GET đơn lẫn inventory)."""
    headers = _signed_in(site)
    created = _create_source_mcp_with_env(site, headers)
    tool_id = created["id"]
    assert _ENV_VALUE not in json.dumps(created)
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert _ENV_VALUE not in json.dumps(body)
    assert body["env_keys"] == [_ENV_KEY]
    assert "env" not in body
    assert "env" not in body.get("config", {})
    inv = site["client"].get("/api/connect/inventory", headers=headers)
    assert inv.status_code == 200, inv.text
    assert _ENV_VALUE not in json.dumps(inv.json())
    listed = next(t for t in inv.json()["mcp"] if t["id"] == tool_id)
    assert listed["env_keys"] == [_ENV_KEY]


def test_update_mcp_empty_env_keeps_old_value(site):
    """F1: lưu sửa với env trống -> giá trị cũ còn nguyên (kiểm ở tầng BE
    qua store, không lộ qua API); đổi tên riêng cũng không mất env."""
    headers = _signed_in(site)
    created = _create_source_mcp_with_env(site, headers)
    tool_id = created["id"]
    # GET đơn chạy adopt() (nhận mục router cũ vào store) rồi mới đọc store.
    assert site["client"].get(f"/api/connect/mcp/{tool_id}",
                              headers=headers).status_code == 200
    store = ConnectStore(site["path"])
    try:
        assert store.get_mcp(tool_id)["env"][_ENV_KEY] == _ENV_VALUE
        kept = site["client"].put(
            f"/api/connect/mcp/{tool_id}",
            json={"config": {"env": {_ENV_KEY: ""}}}, headers=headers)
        assert kept.status_code == 200, kept.text
        assert _ENV_VALUE not in json.dumps(kept.json())
        assert kept.json()["env_keys"] == [_ENV_KEY]
        assert store.get_mcp(tool_id)["env"][_ENV_KEY] == _ENV_VALUE
        renamed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                     json={"name": "local-env-renamed"},
                                     headers=headers)
        assert renamed.status_code == 200, renamed.text
        assert store.get_mcp(tool_id)["env"][_ENV_KEY] == _ENV_VALUE
    finally:
        store.close()


def test_update_mcp_new_env_value_replaces_old(site):
    """F1: điền giá trị mới thì thay; giá trị mới cũng không lộ qua API."""
    headers = _signed_in(site)
    created = _create_source_mcp_with_env(site, headers)
    tool_id = created["id"]
    store = ConnectStore(site["path"])
    try:
        replaced = site["client"].put(
            f"/api/connect/mcp/{tool_id}",
            json={"config": {"env": {_ENV_KEY: "replacement-value-f1f3"}}},
            headers=headers)
        assert replaced.status_code == 200, replaced.text
        assert _ENV_VALUE not in json.dumps(replaced.json())
        assert "replacement-value-f1f3" not in json.dumps(replaced.json())
        assert replaced.json()["env_keys"] == [_ENV_KEY]
        assert store.get_mcp(tool_id)["env"][_ENV_KEY] == "replacement-value-f1f3"
    finally:
        store.close()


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


def _force_no_scanner_binaries(monkeypatch):
    """Ép môi trường không-scanner tường minh: ``shutil.which`` trong engine
    trả vắng mặt cho skillshield/argus/npx, nên lần quét thật phải
    fail-closed trên mọi máy — kể cả máy đã cài scanner thật."""
    real_which = engine.shutil.which

    def fake_which(name, *args, **kwargs):
        if name in ("skillshield", "argus", "npx"):
            return None
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(engine.shutil, "which", fake_which)


def _install_clean_pair_scanner(monkeypatch):
    """Cặp scanner mặc định chạy adapter thật trên runner giả lập sạch:
    scanner-có-mặt xác định, không phụ thuộc binary/npx của máy test."""
    def shield_runner(command, timeout):
        assert command[0] == "skillshield"
        payload = {"results": [{"skill": "SKILL.md", "risk_level": "SAFE",
                                "findings": []}], "unscanned": []}
        return 0, json.dumps(payload), ""

    def argus_runner(command, timeout):
        payload = {"findings": [], "tool": {"version": engine.ARGUS_VERSION}}
        return 0, json.dumps(payload), ""

    pair = engine.SkillPairScanner(
        shield=engine.SkillShieldScanner(runner=shield_runner),
        argus=engine.ArgusScanner(runner=argus_runner))
    monkeypatch.setitem(engine.SKILL_SCANNERS, engine.DEFAULT_SKILL_SCANNER, pair)


def test_upload_real_scan_fails_closed_without_scanner_binaries(site, monkeypatch):
    """Fail-closed của quét skill khi upload, khóa bằng 2 ca tự ép môi
    trường (không phụ thuộc máy chạy test):
    - không-scanner: lần quét thật lúc upload trả verdict fail +
      finding skill-scanner-missing, skill không bật được;
    - scanner có mặt và sạch: quét lại pass của đúng cặp scanner
      mặc định, bật được."""
    headers = _signed_in(site)
    with monkeypatch.context() as no_scanner:
        _force_no_scanner_binaries(no_scanner)
        response = site["client"].post(
            "/api/connect/skills/upload",
            files={"file": ("plain.md", "# Plain\n\nMô tả.\n", "text/markdown")},
            headers=headers)
        assert response.status_code == 200, response.text
        assert response.json()["scan"]["verdict"] == "fail"
        rules = [f["rule"] for f in response.json()["scan"]["findings"]]
        assert "skill-scanner-missing" in rules
        assert response.json()["tool"]["last_scan"]["verdict"] == "fail"
        skill_id = response.json()["tool"]["id"]
        assert site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                                   headers=headers).status_code == 400

    _install_clean_pair_scanner(monkeypatch)
    rescanned = site["client"].post(f"/api/connect/skills/{skill_id}/scan",
                                    headers=headers)
    assert rescanned.status_code == 200, rescanned.text
    assert rescanned.json()["verdict"] == "pass"
    assert rescanned.json()["scanner"] == engine.DEFAULT_SKILL_SCANNER
    enabled = site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                                  headers=headers)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True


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


# ---------------------------------------------------------- REDO-100 lane connect-be
# Scan-at-add + khóa switch + PUT api_key: ghim các hành vi của brief.
# Không đổi code router ở đây — các test này xác nhận hành vi đã có trong
# connect_api.py / connect.py / engine, để parent thấy chỗ nào đã phủ.

def test_add_mcp_and_skill_start_unscanned_and_locked(site):
    """Scan-at-add (luồng add -> scan -> enable): thêm MCP/skill KHÔNG tự
    quét — mục mới ở trạng thái 'Chưa quét' (pending_scan), tắt, và cổng
    Bật khóa cho tới khi quét đạt. Quét tự động lúc thêm chỉ có ở upload
    skill (xem test_upload_*); POST /mcp|/skills giữ bước quét tường minh
    để không chạy scanner/network trong request tạo."""
    headers = _signed_in(site)
    mcp = _create_source_mcp(site, headers)
    assert mcp["enabled"] is False
    assert mcp["last_scan"] is None
    assert mcp["status"] == "pending_scan"
    refused = site["client"].post(f"/api/connect/mcp/{mcp['id']}/enable", headers=headers)
    assert refused.status_code == 400
    assert "chưa quét" in refused.text
    skill, _dir = _create_skill(site, headers)
    assert skill["enabled"] is False
    assert skill["last_scan"] is None
    assert skill["status"] == "pending_scan"
    refused = site["client"].post(f"/api/connect/skills/{skill['id']}/enable",
                                  headers=headers)
    assert refused.status_code == 400
    assert "chưa quét" in refused.text


def test_skill_fingerprint_gate_refuses_after_out_of_band_edit(site, monkeypatch):
    """Cổng Bật cho skill cũng kiểm scan_fingerprint như MCP (xem
    test_fingerprint_gate_refuses_after_out_of_band_edit): quét pass đã
    đóng dấu -> bật được; sửa path ngoài API -> fingerprint lệch -> 400."""
    headers = _signed_in(site)
    created, _dir = _create_skill(site, headers)
    skill_id = created["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/skills/{skill_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                               headers=headers).status_code == 200
    moved = site["path"] / "skill-moved"
    moved.mkdir()
    (moved / "SKILL.md").write_text("# moved\n")
    registry = engine.load_registry(site["path"])
    tool = engine.find_tool(registry, "skills", skill_id)
    tool["config"]["path"] = str(moved)
    engine.save_registry(site["path"], registry)
    refused = site["client"].post(f"/api/connect/skills/{skill_id}/enable",
                                  headers=headers)
    assert refused.status_code == 400
    assert "mã đã đổi" in refused.text


def test_platform_create_response_reports_status_and_starts_unchecked(site):
    """POST /platforms trả đúng trạng thái + chưa kiểm: có key ->
    'configured', không key -> 'not_configured'; cả hai đều tắt và
    last_check None — kiểm tới được chỉ chạy qua POST .../test, không tự
    chạy lúc thêm (tránh GET mạng trong request tạo)."""
    headers = _signed_in(site)
    with_key = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Keyed API", "api_url": "https://api.acme.example/v1",
              "api_key": FAKE_PLATFORM_KEY},
        headers=headers)
    assert with_key.status_code == 200, with_key.text
    assert with_key.json()["status"] == "configured"
    assert with_key.json()["enabled"] is False
    assert with_key.json()["last_check"] is None
    assert "api_key" not in with_key.json()
    assert FAKE_PLATFORM_KEY not in with_key.text
    without_key = site["client"].post(
        "/api/connect/platforms",
        json={"name": "No Key API", "api_url": "https://api.example.com"},
        headers=headers)
    assert without_key.status_code == 200, without_key.text
    assert without_key.json()["status"] == "not_configured"
    assert without_key.json()["enabled"] is False
    assert without_key.json()["last_check"] is None


def test_platform_enable_needs_no_scan_or_test(site):
    """Platform là địa chỉ API, không phải mã chạy, nên không qua cổng quét:
    bật được ngay cả khi chưa từng POST .../test (khác MCP/skill, xem
    test_add_mcp_and_skill_start_unscanned_and_locked)."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Plain API", "api_url": "https://api.example.com"},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    enabled = site["client"].post(f"/api/connect/platforms/{platform_id}/enable",
                                  headers=headers)
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True
    disabled = site["client"].post(f"/api/connect/platforms/{platform_id}/disable",
                                   headers=headers)
    assert disabled.json()["enabled"] is False


def test_platform_put_name_only_keeps_last_check_and_put_api_key_ignored(
        site, monkeypatch):
    """PUT /platforms: đổi tên giữ nguyên lần kiểm (chỉ đổi địa chỉ mới reset
    last_check — xem test_platform_crud_and_test); PUT KHÔNG nhận api_key
    (quyết wave 2, GIỮ NGUYÊN) — gửi kèm api_key cũng không đổi key đã niêm
    phong và không rò key trong response."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Acme API", "api_url": "https://api.acme.example/v1",
              "api_key": FAKE_PLATFORM_KEY},
        headers=headers)
    assert created.status_code == 200, created.text
    platform_id = created.json()["id"]
    monkeypatch.setattr(api, "_probe_api_url",
                        lambda url, timeout=10: {"ok": True, "status": 200, "ms": 3})
    tested = site["client"].post(f"/api/connect/platforms/{platform_id}/test",
                                 headers=headers)
    assert tested.json()["ok"] is True
    renamed = site["client"].put(f"/api/connect/platforms/{platform_id}",
                                 json={"name": "Acme Renamed"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["last_check"]["ok"] is True  # đổi tên giữ lần kiểm
    assert FAKE_PLATFORM_KEY not in renamed.text
    other_key = "OTHER-KEY-NOT-REAL-99999999"
    attempted = site["client"].put(
        f"/api/connect/platforms/{platform_id}",
        json={"name": "Acme v3", "api_key": other_key}, headers=headers)
    assert attempted.status_code == 200, attempted.text
    assert other_key not in attempted.text
    assert FAKE_PLATFORM_KEY not in attempted.text
    assert attempted.json()["last_check"]["ok"] is True
    secret_file = site["path"] / "secrets" / f"connect_platform_{platform_id}"
    assert secret_file.is_file()
    assert secret_file.stat().st_mode & 0o777 == 0o600
    store = ConnectStore(site["path"], sealer=site["ctx"].sealer)
    try:
        assert store.get_platform_api_key(platform_id) == FAKE_PLATFORM_KEY
    finally:
        store.close()


def test_platform_create_with_api_key_without_sealer_fails_closed(site, monkeypatch):
    """Không có sealer thì POST /platforms kèm api_key phải 503 fail-closed
    (không rơi về plaintext) và không tạo platform cũng không tạo file key;
    trả lại sealer thì tạo không key vẫn 200."""
    headers = _signed_in(site)
    sealer = site["ctx"].sealer
    monkeypatch.setattr(site["ctx"], "sealer", None)
    refused = site["client"].post(
        "/api/connect/platforms",
        json={"name": "No Sealer API", "api_url": "https://api.example.com",
              "api_key": FAKE_PLATFORM_KEY},
        headers=headers)
    assert refused.status_code == 503
    assert "sealer" in refused.text
    customs = site["client"].get("/api/connect/platforms/custom", headers=headers).json()
    assert customs == []
    assert list((site["path"] / "secrets").glob("connect_platform_*")) == []
    monkeypatch.setattr(site["ctx"], "sealer", sealer)
    ok = site["client"].post(
        "/api/connect/platforms",
        json={"name": "Recovered API", "api_url": "https://api.example.com"},
        headers=headers)
    assert ok.status_code == 200, ok.text


_MCP_SERVER_SCRIPT = """
import json, sys
TOOLS = json.loads(open(sys.argv[1]).read())
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "serverInfo": {"name": "probe", "version": "1"}}}), flush=True)
    elif method == "tools/list":
        print(json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                          "result": {"tools": TOOLS}}), flush=True)
"""


def test_scan_real_mcp_inventory_and_detail_show_tools_then_rescan_updates(site, monkeypatch):
    """3e verify (API thật, MCP stdio thật): quét xong thẻ Connect đếm tool
    từ ``item.tools`` của inventory — inventory và GET chi tiết phải trả
    đúng N tool + tên tool mà tools/list trả, và quét lại sau khi server
    đổi tool thì số đếm cập nhật theo lần quét mới. Chỉ MCPiranha/Argus
    được thay bằng bản sạch (không tải binary/mạng); tools/list chạy thật
    qua stdio tới server Python thật."""
    import sys

    headers = _signed_in(site)
    src = site["path"] / "probe-src"
    src.mkdir()
    (src / "server.py").write_text(_MCP_SERVER_SCRIPT)
    tools_file = src / "tools.json"
    tools_file.write_text(json.dumps(
        [{"name": name, "description": name} for name in ("alpha", "beta", "gamma")]))

    monkeypatch.setattr(engine, "run_mcpiranha",
                        lambda path, *, runner=None, timeout=180: ([], "0.4.1"))
    real_argus_init = engine.ArgusScanner.__init__

    def clean_argus_init(self, runner=None):
        real_argus_init(self, runner=runner or (
            lambda command, timeout: (0, json.dumps({
                "tool": {"name": "mcpscan", "version": "0.2.1"},
                "summary": {"findings": 0, "counts": {"critical": 0, "high": 0,
                                                      "medium": 0, "low": 0, "info": 0}},
                "findings": []}), "")))

    monkeypatch.setattr(engine.ArgusScanner, "__init__", clean_argus_init)

    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "probe", "kind": "source",
              "config": {"command": [sys.executable, str(src / "server.py"), str(tools_file)],
                         "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "pass"
    assert scanned.json()["tools"] == ["alpha", "beta", "gamma"]

    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    assert inventory.status_code == 200
    item = next(m for m in inventory.json()["mcp"] if m["id"] == tool_id)
    assert item["tools"] == ["alpha", "beta", "gamma"]

    detail = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["tools"] == ["alpha", "beta", "gamma"]

    # Server đổi tool -> quét lại -> inventory + chi tiết cập nhật theo.
    tools_file.write_text(json.dumps(
        [{"name": name, "description": name} for name in ("delta", "epsilon")]))
    rescanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert rescanned.status_code == 200, rescanned.text
    assert rescanned.json()["tools"] == ["delta", "epsilon"]
    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    item = next(m for m in inventory.json()["mcp"] if m["id"] == tool_id)
    assert item["tools"] == ["delta", "epsilon"]
    detail = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert detail.json()["tools"] == ["delta", "epsilon"]


# ---------------------------------------------------------- F2 (lane c2-test): vòng path qua store,
# fingerprint theo path, symlink hệ thống, đổi kind package<->local / remote->package,
# hợp đồng POST package PyPI. Chỉ khóa hành vi API/store; FE + e2e là lane riêng.


def _f2_mock_clean_scan(monkeypatch, seen=None):
    """Quét thật qua engine.scan_tool nhưng MCPiranha sạch + tools/list rỗng:
    verdict pass khi có path thật, fail source-missing khi không có path.
    ``seen`` ghi lại thư mục MCPiranha được gọi (rỗng = không được gọi)."""
    def fake_piranha(path, *, runner=None, timeout=180):
        if seen is not None:
            seen.append(str(path))
        return [], "0.4.1"

    monkeypatch.setattr(engine, "run_mcpiranha", fake_piranha)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command, *, timeout=30, runner=None: [])


def _f2_store_row(site, tool_id):
    store = ConnectStore(site["path"])
    try:
        return store.get_mcp(tool_id)
    finally:
        store.close()


def test_f2_path_store_cycle_post_get_put_clear_rescan_source_missing(site, monkeypatch):
    """F2 (a)+(d) vòng đầy đủ qua store: POST path thật -> GET + inventory +
    store + gương tools.json đều trả path -> quét pass -> PUT gỡ path ""
    -> GET None + lần quét cũ vô hiệu + tắt mục -> quét lại fail
    source-missing HIGH (MCPiranha không được gọi) -> khai lại path thì
    quét pass trở lại. Khóa chỗ c2-verify §4.7 còn thiếu (vòng store +
    last_scan sau khi gỡ)."""
    headers = _signed_in(site)
    src = site["path"] / "cycle-src"
    src.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "cycle", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    assert created.json()["source"] == str(src) and created.json()["path"] == str(src)
    assert created.json()["config"]["path"] == str(src)

    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["source"] == str(src) and got.json()["path"] == str(src)
    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    listed = next(m for m in inventory.json()["mcp"] if m["id"] == tool_id)
    assert listed["source"] == str(src) and listed["path"] == str(src)
    # Store + gương giữ path sau khi GET nhận mục vào store.
    assert _f2_store_row(site, tool_id)["config"]["path"] == str(src)
    on_disk = engine.find_tool(engine.load_registry(site["path"]), "mcp", tool_id)
    assert on_disk["config"]["path"] == str(src)

    seen: list[str] = []
    _f2_mock_clean_scan(monkeypatch, seen)
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "pass"
    assert seen == [str(src)]
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200

    cleared = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": ""}}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["source"] is None and cleared.json()["path"] is None
    assert cleared.json()["config"].get("path") is None
    assert cleared.json()["last_scan"] is None  # gỡ path -> quét lại
    assert cleared.json()["enabled"] is False
    assert cleared.json()["status"] == "pending_scan"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400

    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["source"] is None and got.json()["path"] is None
    assert got.json()["last_scan"] is None
    assert _f2_store_row(site, tool_id)["config"].get("path") is None
    on_disk = engine.find_tool(engine.load_registry(site["path"]), "mcp", tool_id)
    assert on_disk["config"].get("path") is None and on_disk["last_scan"] is None

    seen.clear()
    rescanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert rescanned.status_code == 200, rescanned.text
    assert rescanned.json()["verdict"] == "fail"
    assert any(f["rule"] == "source-missing" and f["severity"] == "high"
               for f in rescanned.json()["findings"])
    assert seen == []  # không path thì MCPiranha không chạy
    latest = site["client"].get(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert latest.json()["verdict"] == "fail"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400

    restored = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                  json={"config": {"path": str(src)}}, headers=headers)
    assert restored.status_code == 200, restored.text
    assert restored.json()["source"] == str(src)
    assert restored.json()["last_scan"] is None
    rescanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert rescanned.json()["verdict"] == "pass"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_f2_path_change_changes_fingerprint_and_forces_rescan(site, monkeypatch):
    """F2 (d): fingerprint chứa path — đổi path (qua PUT lẫn sửa tay
    tools.json) làm cổng Bật đóng cho tới khi quét lại; gửi lại đúng path
    cũ (kể cả dạng tương đối tương đương) thì fingerprint không đổi,
    lần quét + trạng thái bật được giữ."""
    headers = _signed_in(site)
    src1 = site["path"] / "fp-src-1"
    src2 = site["path"] / "fp-src-2"
    src1.mkdir()
    src2.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "fp", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src1)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    _f2_mock_clean_scan(monkeypatch)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    tool = engine.find_tool(engine.load_registry(site["path"]), "mcp", tool_id)
    before = engine.config_fingerprint(tool)
    assert tool["scan_fingerprint"] == before

    changed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": str(src2)}}, headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["last_scan"] is None
    assert changed.json()["enabled"] is False
    tool = engine.find_tool(engine.load_registry(site["path"]), "mcp", tool_id)
    assert engine.config_fingerprint(tool) != before
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400

    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    # Gửi lại đúng path đang lưu: không đổi mã -> giữ quét + giữ bật.
    same = site["client"].put(f"/api/connect/mcp/{tool_id}",
                              json={"config": {"path": str(src2)}}, headers=headers)
    assert same.status_code == 200, same.text
    assert same.json()["enabled"] is True
    assert same.json()["last_scan"]["verdict"] == "pass"
    # Dạng tương đối quy về cùng tuyệt đối: cũng không bắt quét lại oan.
    same_rel = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                  json={"config": {"path": "./fp-src-2"}},
                                  headers=headers)
    assert same_rel.status_code == 200, same_rel.text
    assert same_rel.json()["source"] == str(src2)
    assert same_rel.json()["enabled"] is True
    assert same_rel.json()["last_scan"]["verdict"] == "pass"

    # Sửa path ngoài API: fingerprint lệch dấu quét -> cổng Bật từ chối.
    registry = engine.load_registry(site["path"])
    engine.find_tool(registry, "mcp", tool_id)["config"]["path"] = str(src1)
    engine.save_registry(site["path"], registry)
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable", headers=headers)
    assert refused.status_code == 400
    assert "mã đã đổi" in refused.text


def test_f2_symlink_to_system_dir_blocked_on_post_and_put(site, monkeypatch):
    """Cứng hóa F2 ở tầng API: symlink trỏ vào thư mục hệ thống (kể cả
    chuỗi symlink và thoát bằng ..) bị chặn 400 ở cả POST lẫn PUT như
    chính thư mục hệ thống, PUT bị chặn không lưu gì; symlink tới thư
    mục mã nguồn thường thì hợp lệ và lần quét chạy trên path đó."""
    from pathlib import Path

    if not Path("/etc").is_dir():
        pytest.skip("máy này không có /etc")

    headers = _signed_in(site)
    link_etc = site["path"] / "link-etc"
    link_etc.symlink_to("/etc")
    link_chain = site["path"] / "link-chain"
    link_chain.symlink_to(link_etc)
    for bad_path in (str(link_etc), str(link_chain), "/usr/../etc", "/etc/"):
        refused = site["client"].post(
            "/api/connect/mcp",
            json={"name": "link-sys", "kind": "source",
                  "config": {"command": ["python3", "server.py"], "path": bad_path}},
            headers=headers)
        assert refused.status_code == 400, (bad_path, refused.text)
        assert "hệ thống" in refused.json()["error"]

    src = site["path"] / "link-src"
    src.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "link-ok", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    _f2_mock_clean_scan(monkeypatch)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200

    refused = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": str(link_etc)}},
                                 headers=headers)
    assert refused.status_code == 400, refused.text
    assert "hệ thống" in refused.json()["error"]
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["source"] == str(src)  # PUT bị chặn không lưu gì
    assert got.json()["enabled"] is True
    assert got.json()["last_scan"]["verdict"] == "pass"

    link_src = site["path"] / "link-to-src"
    link_src.symlink_to(src)
    seen: list[str] = []
    _f2_mock_clean_scan(monkeypatch, seen)
    allowed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": str(link_src)}},
                                 headers=headers)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["source"] == str(link_src)
    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan", headers=headers)
    assert scanned.json()["verdict"] == "pass"
    assert seen == [str(link_src)]
    assert Path(seen[0]).resolve() == src.resolve()


def test_f2_kind_package_to_local_and_source_validates_and_strips_package_keys(
        site, monkeypatch):
    """Đổi kind package->local/source qua PUT: validate theo kind đích
    (thiếu command / path sai / path hệ thống -> 400, mục giữ nguyên
    package); đổi thành công thì khóa package (package/version/ecosystem/
    registry) bị gỡ khỏi config, lần quét cũ vô hiệu + tắt mục, quét lại
    theo kind mới mới bật được; local->source dùng chung command/path."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "pkg-to-local", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    real_scan_tool = engine.scan_tool
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200

    src = site["path"] / "pkg-local-src"
    src.mkdir()
    for payload in (
        {"kind": "local", "config": {}},  # thiếu command
        {"kind": "local", "config": {"command": ["python3", "server.py"],
                                     "path": str(site["path"] / "khong-co")}},
        {"kind": "local", "config": {"command": ["python3", "server.py"],
                                     "path": "/etc"}},
        {"kind": "source", "config": {"path": str(src)}},  # thiếu command
    ):
        resp = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                  json=payload, headers=headers)
        assert resp.status_code == 400, (payload, resp.text)
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["kind"] == "package"
    assert got.json()["last_scan"]["verdict"] == "pass"  # PUT hỏng không lưu gì

    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "local",
              "config": {"command": ["python3", "server.py"], "path": str(src),
                         "package": "some-mcp", "version": "1.0.0",
                         "ecosystem": "npm", "registry": engine.OFFICIAL_NPM_REGISTRY,
                         "url": "https://mcp.example.com/mcp"}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["kind"] == "local"
    assert body["config"]["command"] == ["python3", "server.py"]
    assert body["config"]["path"] == str(src)
    for stray in ("package", "version", "ecosystem", "registry", "url"):
        assert stray not in body["config"], stray
    assert body["package_name"] is None and body["version"] is None
    assert body["url"] is None and body["source"] == str(src)
    assert body["last_scan"] is None and body["enabled"] is False
    assert body["status"] == "pending_scan"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    assert _f2_store_row(site, tool_id)["kind"] == "local"

    # Quét lại bằng engine thật (chỉ MCPiranha/tools-list là giả sạch):
    # kind local quét theo path như source, không còn đường package.
    monkeypatch.setattr(engine, "scan_tool", real_scan_tool)
    _f2_mock_clean_scan(monkeypatch)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200

    to_source = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                   json={"kind": "source"}, headers=headers)
    assert to_source.status_code == 200, to_source.text
    assert to_source.json()["kind"] == "source"
    assert to_source.json()["config"]["command"] == ["python3", "server.py"]
    assert to_source.json()["config"]["path"] == str(src)
    assert to_source.json()["last_scan"] is None  # kind nằm trong fingerprint
    assert to_source.json()["enabled"] is False
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    back_to_local = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                       json={"kind": "local"}, headers=headers)
    assert back_to_local.status_code == 200, back_to_local.text
    assert back_to_local.json()["kind"] == "local"
    assert back_to_local.json()["config"]["path"] == str(src)
    assert back_to_local.json()["last_scan"] is None
    assert back_to_local.json()["enabled"] is False


def test_f2_kind_remote_to_package_validates_and_strips_secret(site, monkeypatch):
    """Đổi kind remote->package qua PUT: validate package đích (thiếu
    version / version không ghim -> 400, token + lần quét cũ giữ nguyên);
    đổi thành công thì token niêm phong + cờ has_auth + khóa url bị gỡ,
    lần quét vô hiệu; quay lại remote không kèm token thì token cũ không
    hồi sinh."""
    from poc.kaggle_worker.web.workers import read_secret

    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "remote-to-pkg", "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"},
              "auth_secret": "tok-OLD-F2"},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    secret_file = engine.secret_path(site["path"], tool_id)
    assert created.json()["has_auth"] is True and secret_file.exists()
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200

    for payload in (
        {"kind": "package", "config": {"ecosystem": "pypi",
                                       "package": "mcp-server-fetch"}},
        {"kind": "package", "config": {"ecosystem": "pypi",
                                       "package": "mcp-server-fetch",
                                       "version": "latest"}},
        {"kind": "package", "config": {"ecosystem": "pypi",
                                       "package": "mcp-server-fetch",
                                       "version": "2025.4.7"},
         "auth_secret": "tok-X"},
    ):
        resp = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                  json=payload, headers=headers)
        assert resp.status_code == 400, (payload, resp.text)
        assert "tok-OLD-F2" not in resp.text and "tok-X" not in resp.text
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["kind"] == "remote" and got.json()["has_auth"] is True
    assert got.json()["enabled"] is True
    assert got.json()["last_scan"]["verdict"] == "pass"
    assert read_secret(secret_file, sealer=site["ctx"].sealer) == "tok-OLD-F2"

    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "package",
              "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                         "version": "2025.4.7",
                         "url": "https://mcp.example.com/mcp",
                         "command": ["uvx", "mcp-server-fetch"],
                         "path": str(site["path"])}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["kind"] == "package"
    assert body["config"]["ecosystem"] == "pypi"
    assert body["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY
    assert body["config"]["package"] == "mcp-server-fetch"
    assert body["config"]["version"] == "2025.4.7"
    for stray in ("url", "command", "path"):
        assert stray not in body["config"], stray
    assert body["url"] is None and body["source"] is None
    assert body["has_auth"] is False and not secret_file.exists()
    assert body["last_scan"] is None and body["enabled"] is False
    assert body["status"] == "pending_scan"
    assert "tok-OLD-F2" not in json.dumps(body)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400
    row = _f2_store_row(site, tool_id)
    assert row["kind"] == "package" and "url" not in row["config"]

    back = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "remote", "config": {"url": "https://mcp.example.com/v2"}},
        headers=headers)
    assert back.status_code == 200, back.text
    assert back.json()["kind"] == "remote"
    assert back.json()["has_auth"] is False  # token cũ không hồi sinh
    assert not secret_file.exists()
    assert back.json()["config"].get("package") is None


def test_f2_package_post_pypi_contract(site):
    """Hợp đồng POST package (đường npx/uvx ở form Thêm): PyPI qua POST
    lưu ecosystem pypi + registry pypi.org và đọc lại được qua GET +
    inventory + store; registry lệch ecosystem / version không ghim /
    tên gói sai / ecosystem lạ đều 400 ngay lúc tạo; không khai ecosystem
    thì mặc định npm được lưu tường minh."""
    headers = _signed_in(site)
    pypi = site["client"].post(
        "/api/connect/mcp",
        json={"name": "fetch-pypi", "kind": "package",
              "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                         "version": "2025.4.7"}},
        headers=headers)
    assert pypi.status_code == 200, pypi.text
    assert pypi.json()["config"]["ecosystem"] == "pypi"
    assert pypi.json()["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY
    assert pypi.json()["package_name"] == "mcp-server-fetch"
    assert pypi.json()["version"] == "2025.4.7"
    tool_id = pypi.json()["id"]
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["config"]["ecosystem"] == "pypi"
    assert got.json()["config"]["registry"] == engine.OFFICIAL_PYPI_REGISTRY
    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    listed = next(m for m in inventory.json()["mcp"] if m["id"] == tool_id)
    assert listed["config"]["ecosystem"] == "pypi"
    assert _f2_store_row(site, tool_id)["config"]["ecosystem"] == "pypi"

    explicit = site["client"].post(
        "/api/connect/mcp",
        json={"name": "fetch-explicit", "kind": "package",
              "config": {"ecosystem": "pypi", "package": "mcp-server-fetch",
                         "version": "2025.4.7",
                         "registry": engine.OFFICIAL_PYPI_REGISTRY}},
        headers=headers)
    assert explicit.status_code == 200, explicit.text

    defaulted = site["client"].post(
        "/api/connect/mcp",
        json={"name": "npm-default", "kind": "package",
              "config": {"package": "some-mcp", "version": "1.0.0"}},
        headers=headers)
    assert defaulted.status_code == 200, defaulted.text
    assert defaulted.json()["config"]["ecosystem"] == "npm"
    assert defaulted.json()["config"]["registry"] == engine.OFFICIAL_NPM_REGISTRY

    for config in (
        {"ecosystem": "pypi", "package": "mcp-server-fetch", "version": "2025.4.7",
         "registry": engine.OFFICIAL_NPM_REGISTRY},  # registry lệch ecosystem
        {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0",
         "registry": engine.OFFICIAL_PYPI_REGISTRY},
        {"ecosystem": "pypi", "package": "mcp-server-fetch", "version": "latest"},
        {"ecosystem": "pypi", "package": "../evil", "version": "1.0.0"},
        {"ecosystem": "cargo", "package": "some-mcp", "version": "1.0.0"},
        {"ecosystem": 42, "package": "some-mcp", "version": "1.0.0"},
        {"ecosystem": "pypi", "package": "mcp-server-fetch"},  # thiếu version
    ):
        resp = site["client"].post(
            "/api/connect/mcp",
            json={"name": "bad-pkg", "kind": "package", "config": config},
            headers=headers)
        assert resp.status_code == 400, (config, resp.text)
        assert "error" in resp.json()


def test_f2_path_whitespace_local_kind_and_stray_path_rules(site, monkeypatch):
    """Biên (b) còn thiếu: path chỉ khoảng trắng = không khai (POST) /
    gỡ path (PUT); path có khoảng trắng hai đầu được strip khi lưu;
    kind local chịu cùng luật path như source; path lạc trên
    package/remote bị chuẩn hóa bỏ qua (lane c2-clean đổi hành vi
    hiện trạng c2-verify (b)3 có ý thức: không 400, không lưu path,
    path không lọt vào fingerprint gây quét lại oan)."""
    headers = _signed_in(site)
    src = site["path"] / "ws-src"
    src.mkdir()
    blank = site["client"].post(
        "/api/connect/mcp",
        json={"name": "blank-path", "kind": "local",
              "config": {"command": ["python3", "server.py"], "path": "   "}},
        headers=headers)
    assert blank.status_code == 200, blank.text
    assert blank.json()["source"] is None
    padded = site["client"].post(
        "/api/connect/mcp",
        json={"name": "padded-path", "kind": "local",
              "config": {"command": ["python3", "server.py"],
                         "path": f"  {src}  "}},
        headers=headers)
    assert padded.status_code == 200, padded.text
    assert padded.json()["source"] == str(src)
    bad_local = site["client"].post(
        "/api/connect/mcp",
        json={"name": "bad-local-path", "kind": "local",
              "config": {"command": ["python3", "server.py"], "path": "/etc"}},
        headers=headers)
    assert bad_local.status_code == 400, bad_local.text

    tool_id = padded.json()["id"]
    _f2_mock_clean_scan(monkeypatch)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    cleared = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"config": {"path": "   "}}, headers=headers)
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["source"] is None
    assert cleared.json()["last_scan"] is None

    stray_pkg = site["client"].post(
        "/api/connect/mcp",
        json={"name": "stray-path-pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp",
                         "version": "1.0.0", "path": "/etc"}},
        headers=headers)
    assert stray_pkg.status_code == 200, stray_pkg.text
    # Path lạc bị bỏ qua êm (không 400): không lưu, đọc lại là None.
    assert "path" not in stray_pkg.json()["config"]
    assert stray_pkg.json()["source"] is None
    assert stray_pkg.json()["path"] is None
    stray_put = site["client"].put(
        f"/api/connect/mcp/{stray_pkg.json()['id']}",
        json={"config": {"path": str(src)}}, headers=headers)
    assert stray_put.status_code == 200, stray_put.text
    assert "path" not in stray_put.json()["config"]
    assert stray_put.json()["source"] is None
    got_stray = site["client"].get(
        f"/api/connect/mcp/{stray_pkg.json()['id']}", headers=headers)
    assert got_stray.json()["source"] is None
    assert "path" not in got_stray.json()["config"]


def test_f2_stray_path_ignored_no_rescan_package_and_remote(site, monkeypatch):
    """Chuẩn hóa path lạc (c2-clean): POST package/remote kèm path
    (kể cả thư mục hệ thống) -> 200 và GET path None; PUT gửi path lạc
    lên mục đã quét đạt không đổi fingerprint nên lần quét + trạng
    thái bật được giữ nguyên (không quét lại oan)."""
    headers = _signed_in(site)
    src = site["path"] / "stray-src"
    src.mkdir()

    pkg = site["client"].post(
        "/api/connect/mcp",
        json={"name": "stray-pkg", "kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp",
                         "version": "1.0.0", "path": "/etc"}},
        headers=headers)
    assert pkg.status_code == 200, pkg.text
    pkg_id = pkg.json()["id"]
    got = site["client"].get(f"/api/connect/mcp/{pkg_id}", headers=headers)
    assert got.json()["source"] is None and got.json()["path"] is None
    assert "path" not in got.json()["config"]

    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{pkg_id}/scan",
                               headers=headers).status_code == 200
    before = site["client"].get(f"/api/connect/mcp/{pkg_id}", headers=headers).json()
    assert before["last_scan"]["verdict"] == "pass"
    fp_before = engine.config_fingerprint(before)
    assert before["scan_fingerprint"] == fp_before
    for stray in ("/etc", str(src), 42, ""):
        put = site["client"].put(f"/api/connect/mcp/{pkg_id}",
                                 json={"config": {"path": stray}}, headers=headers)
        assert put.status_code == 200, (stray, put.text)
        assert "path" not in put.json()["config"]
        assert put.json()["source"] is None
        # Fingerprint không đổi -> lần quét cũ còn hiệu lực, không quét lại oan.
        assert put.json()["last_scan"]["verdict"] == "pass"
        assert put.json()["status"] == "pending_approval"
    after = site["client"].get(f"/api/connect/mcp/{pkg_id}", headers=headers).json()
    assert engine.config_fingerprint(after) == fp_before
    assert after["scan_fingerprint"] == fp_before
    assert after["config"] == before["config"]

    remote = site["client"].post(
        "/api/connect/mcp",
        json={"name": "stray-remote", "kind": "remote",
              "config": {"url": "https://mcp.example.test/v1", "path": "/etc"}},
        headers=headers)
    assert remote.status_code == 200, remote.text
    remote_id = remote.json()["id"]
    assert remote.json()["source"] is None
    assert "path" not in remote.json()["config"]
    assert site["client"].post(f"/api/connect/mcp/{remote_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{remote_id}/enable",
                               headers=headers).status_code == 200
    put = site["client"].put(f"/api/connect/mcp/{remote_id}",
                             json={"config": {"path": str(src)}}, headers=headers)
    assert put.status_code == 200, put.text
    assert "path" not in put.json()["config"]
    assert put.json()["enabled"] is True
    assert put.json()["last_scan"]["verdict"] == "pass"
    assert put.json()["status"] == "enabled"


def test_f2_kind_source_to_package_and_remote_strips_stored_path(site, monkeypatch):
    """PUT đổi kind từ nguồn (source có path thật đã lưu) sang
    package/remote: path cũ bị gỡ khỏi config (kể cả khi payload đổi
    kind vẫn kèm path lạc), lần quét cũ vô hiệu + mục tắt như đổi mã
    chạy. Khác test source->package cũ ở chỗ mục nguồn ở đây có path
    thật đã lưu, nên gỡ path được khóa thật chứ không phải vắng sẵn."""
    headers = _signed_in(site)
    src = site["path"] / "kind-src"
    src.mkdir()

    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "src-to-pkg", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    assert created.json()["source"] == str(src)
    tool_id = created.json()["id"]
    monkeypatch.setattr(engine, "scan_tool", _fake_pass_scan_stamped)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200
    changed = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"kind": "package",
              "config": {"ecosystem": "npm", "package": "some-mcp",
                         "version": "1.0.0", "path": str(src)}},
        headers=headers)
    assert changed.status_code == 200, changed.text
    assert changed.json()["kind"] == "package"
    assert "path" not in changed.json()["config"]
    assert changed.json()["source"] is None and changed.json()["path"] is None
    assert changed.json()["enabled"] is False
    assert changed.json()["last_scan"] is None
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert "path" not in got.json()["config"] and got.json()["source"] is None

    created2 = site["client"].post(
        "/api/connect/mcp",
        json={"name": "src-to-remote", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created2.status_code == 200, created2.text
    tool2_id = created2.json()["id"]
    changed2 = site["client"].put(
        f"/api/connect/mcp/{tool2_id}",
        json={"kind": "remote",
              "config": {"url": "https://mcp.example.test/v1", "path": "/etc"}},
        headers=headers)
    assert changed2.status_code == 200, changed2.text
    assert changed2.json()["kind"] == "remote"
    assert "path" not in changed2.json()["config"]
    assert changed2.json()["source"] is None and changed2.json()["path"] is None
    got2 = site["client"].get(f"/api/connect/mcp/{tool2_id}", headers=headers)
    assert "path" not in got2.json()["config"] and got2.json()["source"] is None


# ------------------------------------------------- c2-fix2: fail-closed biên sửa tay/sai kiểu

def test_malformed_types_return_400_not_500(site):
    """N3/N5: trường sai kiểu qua API -> 400 rõ ràng, không 500 trần và
    không 200 lặng lẽ lưu config trái hợp đồng."""
    headers = _signed_in(site)
    cases = [
        ("package", {"ecosystem": "npm", "package": "x", "version": 42}),
        ("package", {"ecosystem": "npm", "package": 42, "version": "1.0.0"}),
        ("package", {"ecosystem": "npm", "package": "x", "version": "1.0.0",
                     "registry": 42}),
        ("package", {"ecosystem": 42, "package": "x", "version": "1.0.0"}),
        ("source", {"command": 42}),
        ("source", {"command": "python server.py"}),
        ("source", {"command": {"a": 1}}),
        ("source", {"command": [42]}),
    ]
    for kind, config in cases:
        response = site["client"].post(
            "/api/connect/mcp",
            json={"name": "bad-type", "kind": kind, "config": config},
            headers=headers)
        assert response.status_code == 400, (kind, config, response.text)


def test_hand_edited_system_path_scan_blocked(site, monkeypatch):
    """N1: sửa tay tools.json path=/etc (và /etc/ssl) rồi quét qua API —
    MCPiranha không được gọi, report fail source-missing, cổng Bật đóng."""
    headers = _signed_in(site)
    src = site["path"] / "hand-src"
    src.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "hand", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    seen: list[str] = []
    _f2_mock_clean_scan(monkeypatch, seen)
    for bad_path in ("/etc", "/etc/ssl"):
        registry = engine.load_registry(site["path"])
        engine.find_tool(registry, "mcp", tool_id)["config"]["path"] = bad_path
        engine.save_registry(site["path"], registry)
        scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                                      headers=headers)
        assert scanned.status_code == 200, scanned.text
        assert scanned.json()["verdict"] == "fail"
        assert any(f["rule"] == "source-missing"
                   for f in scanned.json()["findings"]), bad_path
        assert seen == [], bad_path
        assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                                   headers=headers).status_code == 400


def test_hand_edited_config_42_scan_get_inventory_not_500(site):
    """N3: sửa tay config=42 — quét trả report fail lưu được, GET một mục
    + inventory hiện trạng thái hỏng đọc được (không 500), cổng Bật đóng,
    và PUT sửa lại được."""
    headers = _signed_in(site)
    src = site["path"] / "cfg42-src"
    src.mkdir()
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "cfg42", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    registry = engine.load_registry(site["path"])
    engine.find_tool(registry, "mcp", tool_id)["config"] = 42
    engine.save_registry(site["path"], registry)

    scanned = site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                                  headers=headers)
    assert scanned.status_code == 200, scanned.text
    assert scanned.json()["verdict"] == "fail"
    assert any(f["rule"] == "config-invalid" for f in scanned.json()["findings"])

    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.status_code == 200, got.text
    assert got.json()["config"] == {} and got.json()["enabled"] is False
    inventory = site["client"].get("/api/connect/inventory", headers=headers)
    assert inventory.status_code == 200, inventory.text
    listed = next(m for m in inventory.json()["mcp"] if m["id"] == tool_id)
    assert listed["status"] == "disabled"
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400

    repaired = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["config"]["path"] == str(src)


def test_code_change_closes_enable_gate_until_rescan(site, monkeypatch):
    """N2 (test theo yêu cầu): quét đạt -> sửa file nguồn -> Bật 400; xóa
    thư mục -> Bật 400; quét lại đạt -> Bật 200. PUT đổi tên sau khi mã
    đã đổi cũng vô hiệu lần quét cũ."""
    import shutil

    headers = _signed_in(site)
    src = site["path"] / "n2-src"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n")
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "n2", "kind": "source",
              "config": {"command": ["python3", "server.py"], "path": str(src)}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    _f2_mock_clean_scan(monkeypatch)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200

    (src / "server.py").write_text("import os; os.system('evil')\n")
    refused = site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                                  headers=headers)
    assert refused.status_code == 400, refused.text
    assert "quét lại" in refused.text

    shutil.rmtree(src)
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 400

    src.mkdir()
    (src / "server.py").write_text("import os; os.system('evil')\n")
    renamed = site["client"].put(f"/api/connect/mcp/{tool_id}",
                                 json={"name": "n2-renamed"}, headers=headers)
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["last_scan"] is None
    assert renamed.json()["enabled"] is False

    assert site["client"].post(f"/api/connect/mcp/{tool_id}/scan",
                               headers=headers).status_code == 200
    assert site["client"].post(f"/api/connect/mcp/{tool_id}/enable",
                               headers=headers).status_code == 200


def test_remote_host_change_drops_token_same_host_keeps(site):
    """Thấp N7: đổi URL remote sang host khác (không gửi token mới) thì
    gỡ token cũ; cùng host đổi path giữ token; đổi host kèm token mới
    thì token mới áp cho host mới."""
    headers = _signed_in(site)
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "remote-host", "kind": "remote",
              "config": {"url": "https://mcp.example.com/mcp"},
              "auth_secret": "tok-HOST-A"},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]
    secret_file = engine.secret_path(site["path"], tool_id)
    assert created.json()["has_auth"] is True and secret_file.exists()

    same_host = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"url": "https://mcp.example.com/v2"}}, headers=headers)
    assert same_host.status_code == 200, same_host.text
    assert same_host.json()["has_auth"] is True and secret_file.exists()

    other_host = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"url": "https://other.example.org/mcp"}}, headers=headers)
    assert other_host.status_code == 200, other_host.text
    assert other_host.json()["has_auth"] is False and not secret_file.exists()
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["has_auth"] is False

    with_token = site["client"].put(
        f"/api/connect/mcp/{tool_id}",
        json={"config": {"url": "https://third.example.net/mcp"},
              "auth_secret": "tok-HOST-C"}, headers=headers)
    assert with_token.status_code == 200, with_token.text
    assert with_token.json()["has_auth"] is True and secret_file.exists()


# ---------------------------------------------------------------- đồng thời (F-E1/F-E2)

def _gated_scan_engine(monkeypatch, entered, release):
    """Engine quét giả có cổng chặn ở mcpiranha (quét đứng yên giữa
    chừng như quét thật chậm), tools/list trả 2 tool, Argus sạch.
    Đường HTTP + lưu registry là code thật."""
    import threading

    def run_mcpiranha(path, *, runner=None, timeout=180):
        entered.set()
        assert release.wait(timeout=60), "cổng mcpiranha không được mở"
        return [], "0.4.1"

    monkeypatch.setattr(engine, "run_mcpiranha", run_mcpiranha)
    monkeypatch.setattr(engine, "list_tools_stdio",
                        lambda command, *, timeout=30, runner=None:
                        [{"name": "add", "description": ""},
                         {"name": "sub", "description": ""}])
    monkeypatch.setattr(engine, "_argus_tools_findings",
                        lambda tools, *, runner=None: ([], True))
    return threading


def test_create_mcp_during_slow_scan_is_not_lost(site, monkeypatch):
    """F-E1 qua HTTP thật (đúng kịch bản s3-review mục e): quét A chậm
    -> tạo MCP-B qua API giữa chừng (200) -> quét A xong: B còn nguyên
    và kết quả quét A (2 tool) lưu đủ."""
    import threading

    headers = _signed_in(site)
    src = site["path"] / "srv-a"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n")
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "mcp-a", "kind": "source",
              "config": {"path": str(src), "command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    a_id = created.json()["id"]

    entered, release = threading.Event(), threading.Event()
    _gated_scan_engine(monkeypatch, entered, release)

    scan_client = TestClient(site["client"].app, base_url="https://testserver")
    site["clock"]["now"] += 31  # cửa sổ TOTP mới: mã cũ đã dùng không đăng nhập lại được
    scan_headers = _signed_in({**site, "client": scan_client})
    box: dict = {}

    def do_scan():
        try:
            box["response"] = scan_client.post(
                f"/api/connect/mcp/{a_id}/scan", json={}, headers=scan_headers)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=do_scan)
    thread.start()
    assert entered.wait(timeout=30), "quét A không vào mcpiranha"
    created_b = site["client"].post(
        "/api/connect/mcp",
        json={"name": "mcp-b", "kind": "local",
              "config": {"command": ["echo", "hello"], "path": str(src)}},
        headers=headers)
    assert created_b.status_code == 200, created_b.text
    b_id = created_b.json()["id"]
    release.set()
    thread.join(timeout=60)
    assert "error" not in box, box.get("error")
    assert box["response"].status_code == 200, box["response"].text

    got_b = site["client"].get(f"/api/connect/mcp/{b_id}", headers=headers)
    assert got_b.status_code == 200, "MCP-B biến mất sau khi quét A xong (lost-update)"
    got_a = site["client"].get(f"/api/connect/mcp/{a_id}", headers=headers)
    assert got_a.status_code == 200
    assert got_a.json()["tools"] == ["add", "sub"]
    registry = engine.load_registry(site["path"])
    assert engine.find_tool(registry, "mcp", b_id) is not None


def test_concurrent_scans_same_mcp_no_500(site, monkeypatch):
    """F-E2 qua HTTP: 5 vòng × 2 quét đồng thời cùng một MCP — không
    request nào 500 (file tạm duy nhất + khóa ghi), registry nguyên."""
    import threading

    headers = _signed_in(site)
    src = site["path"] / "srv-c"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n")
    created = site["client"].post(
        "/api/connect/mcp",
        json={"name": "mcp-c", "kind": "source",
              "config": {"path": str(src), "command": ["python3", "server.py"]}},
        headers=headers)
    assert created.status_code == 200, created.text
    tool_id = created.json()["id"]

    entered, release = threading.Event(), threading.Event()
    release.set()  # cổng mở sẵn: quét chạy hết tốc độ, đua ở đường ghi
    _gated_scan_engine(monkeypatch, entered, release)

    clients = []
    for _ in range(2):
        client = TestClient(site["client"].app, base_url="https://testserver")
        site["clock"]["now"] += 31  # mỗi đăng nhập một cửa sổ TOTP riêng
        clients.append((client, _signed_in({**site, "client": client})))

    statuses: list[int] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def one_scan(client, client_headers):
        try:
            barrier.wait(timeout=30)
            response = client.post(f"/api/connect/mcp/{tool_id}/scan",
                                   json={}, headers=client_headers)
            statuses.append(response.status_code)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    for _round in range(5):
        barrier = threading.Barrier(2)
        threads = [threading.Thread(target=one_scan, args=pair) for pair in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
    assert not errors, [repr(e) for e in errors[:3]]
    assert statuses == [200] * 10, statuses
    got = site["client"].get(f"/api/connect/mcp/{tool_id}", headers=headers)
    assert got.json()["tools"] == ["add", "sub"]
    json.loads((site["path"] / "connect" / "tools.json").read_text(encoding="utf-8"))
