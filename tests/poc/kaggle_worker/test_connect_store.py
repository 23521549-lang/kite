"""Connect page state (trang Connect): the SQLite store — MCP / skills / platforms /
scan history with code hashes, sealed platform API keys, snapshot + rollback.

All secrets below are fake fixture values (``test-...``), never real keys: the sealed
file must hold the Sealer blob, not the value, and no public view or snapshot may
contain a key value. State lives in ``tmp_path`` only; no demo or repo state is touched.
"""

from __future__ import annotations

import json
import stat

import pytest

pytest.importorskip("sqlalchemy")  # the web package imports it via workers/app paths
pytest.importorskip("cryptography")

from poc.kaggle_worker import connect as engine  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.connect_store import (  # noqa: E402
    ConnectStore, ConnectStoreError, compute_code_hash, compute_dir_hash,
    map_engine_verdict,
)

NOW = 1_795_400_000.0
FAKE_API_KEY = "test-platform-key-not-real-0123456789"
FAKE_MCP_TOKEN = "test-mcp-token-not-real-0123456789"


@pytest.fixture
def store(tmp_path):
    clock = {"now": NOW}
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    made = ConnectStore(tmp_path, sealer=sealer, clock=lambda: clock["now"])
    yield {"store": made, "path": tmp_path, "clock": clock, "sealer": sealer}
    made.close()


@pytest.fixture
def bare_store(tmp_path):
    """A store without a sealer: key writes must fail closed, never fall back to plaintext."""
    clock = {"now": NOW}
    made = ConnectStore(tmp_path, sealer=None, clock=lambda: clock["now"])
    yield {"store": made, "path": tmp_path, "clock": clock}
    made.close()


# --------------------------------------------------------------------- schema

def test_schema_is_idempotent(store):
    assert store["store"].ensure_schema() == 1
    assert store["store"].ensure_schema() == 1
    reopened = ConnectStore(store["path"], sealer=store["sealer"])
    try:
        assert reopened.ensure_schema() == 1
        assert reopened.list_mcp() == []
    finally:
        reopened.close()


def test_db_file_lives_under_connect_dir(store):
    assert (store["path"] / "connect" / "connect.sqlite3").is_file()


# --------------------------------------------------------------------- MCP

def test_upsert_mcp_local_round_trips_and_is_idempotent(store):
    db = store["store"]
    first = db.upsert_mcp("FS", "local", {"command": ["npx", "-y", "mcp-fs"]},
                          item_id="tool-test1",
                          env={"FS_ROOT": "/tmp", "FS_TOKEN": "test-token-value"},
                          tools=["read", "write"])
    assert first["id"] == "tool-test1"
    assert first["connection_status"] == "unknown"
    assert first["enabled"] is False
    assert first["status"] == "pending_scan"
    assert first["tools"] == ["read", "write"]
    assert first["env"] == {"FS_ROOT": "/tmp", "FS_TOKEN": "test-token-value"}
    again = db.upsert_mcp("FS", "local", {"command": ["npx", "-y", "mcp-fs"]},
                          item_id="tool-test1",
                          env={"FS_ROOT": "/tmp", "FS_TOKEN": "test-token-value"},
                          tools=["read", "write"])
    assert again["id"] == first["id"]
    assert len(db.list_mcp()) == 1


def test_public_mcp_hides_secret_values_and_env_values(store):
    db = store["store"]
    row = db.upsert_mcp("Remote", "remote", {"url": "https://mcp.example.test/v1",
                                             "auth_secret": FAKE_MCP_TOKEN},
                        item_id="tool-test2", env={"API_KEY": "test-env-secret"})
    public = db.public_mcp(row)
    assert "auth_secret" not in public["config"]
    assert public["config"]["url"] == "https://mcp.example.test/v1"
    assert "env" not in public
    assert public["env_keys"] == ["API_KEY"]
    assert FAKE_MCP_TOKEN not in json.dumps(public)
    assert "test-env-secret" not in json.dumps(public)


def test_upsert_mcp_rejects_bad_kinds_and_remote_http(store):
    db = store["store"]
    with pytest.raises(ConnectStoreError):
        db.upsert_mcp("X", "telepathic", {})
    with pytest.raises(ConnectStoreError):
        db.upsert_mcp("X", "remote", {"url": "http://mcp.example.test/v1"})
    with pytest.raises(ConnectStoreError):
        db.upsert_mcp("X", "local", {"command": []})
    with pytest.raises(ConnectStoreError):
        db.upsert_mcp("X", "package",
                      {"ecosystem": "npm", "package": "some-mcp", "version": "latest"})


def test_mcp_connection_status_and_enable_toggle(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test3")
    after = db.set_mcp_connection("tool-test3", "ok", tools=["read"], error="")
    assert after["connection_status"] == "ok"
    assert after["tools"] == ["read"]
    assert after["last_checked_at"] == NOW
    # Trạng thái hiển thị theo cổng bật (như tool_status): chưa quét thì
    # cờ bật thô không hiện "enabled"; quét đạt → chờ duyệt → bật → enabled.
    assert db.set_mcp_enabled("tool-test3", True)["status"] == "pending_scan"
    db.record_scan("mcp", "tool-test3", verdict="pass", code_hash="c" * 64,
                   scanned_at="2026-11-29T00:00:00Z")
    assert db.get_mcp("tool-test3")["status"] == "enabled"
    enabled = db.set_mcp_enabled("tool-test3", True)
    assert enabled["enabled"] is True and enabled["status"] == "enabled"
    with pytest.raises(ConnectStoreError):
        db.set_mcp_connection("tool-nope", "ok")
    with pytest.raises(ConnectStoreError):
        db.set_mcp_connection("tool-test3", "maybe")


def test_delete_mcp_removes_item_and_scans(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test4")
    db.record_scan("mcp", "tool-test4", verdict="pass", scanner="mcpiranha",
                   scanner_version="0.4.1", scanned_version="1.0.0",
                   code_hash="a" * 64, scanned_at="2026-11-29T00:00:00Z")
    assert db.delete_mcp("tool-test4") is True
    assert db.get_mcp("tool-test4") is None
    assert db.scan_history("mcp", "tool-test4") == []
    assert db.delete_mcp("tool-test4") is False


# --------------------------------------------------------------------- skills

def test_skill_upsert_status_follows_scan_then_enable(store):
    db = store["store"]
    skill = db.upsert_skill("Kite skill", "/tmp/skills/demo", item_id="tool-skill1",
                            description="demo skill", version="1.2.0")
    assert skill["status"] == "pending_scan"
    assert skill["source_path"] == "/tmp/skills/demo"
    assert skill["version"] == "1.2.0"
    db.record_scan("skill", "tool-skill1", verdict="pass", scanner="skillshield+argus",
                   scanner_version="1.3.0+0.2.1", scanned_version="1.2.0",
                   code_hash="b" * 64, scanned_at="2026-11-29T00:00:00Z")
    assert db.get_skill("tool-skill1")["status"] == "pending_approval"
    assert db.set_skill_enabled("tool-skill1", True)["status"] == "enabled"
    assert db.upsert_skill("Kite skill", "/tmp/skills/demo", item_id="tool-skill1",
                           description="demo skill", version="1.2.0")["id"] == "tool-skill1"
    assert len(db.list_skills()) == 1
    assert db.delete_skill("tool-skill1") is True


def test_skill_requires_name_and_source_path(store):
    db = store["store"]
    with pytest.raises(ConnectStoreError):
        db.upsert_skill("", "/tmp/x")
    with pytest.raises(ConnectStoreError):
        db.upsert_skill("S", "")


# --------------------------------------------------------------------- platforms + sealed API keys

def test_platform_api_key_is_sealed_not_plaintext(store):
    db = store["store"]
    db.upsert_platform("github", "GitHub", "https://api.github.com", status="not_configured")
    after = db.set_platform_api_key("github", FAKE_API_KEY)
    assert after["has_api_key"] is True
    assert after["status"] == "not_configured"
    secret_file = store["path"] / "secrets" / "connect_platform_github"
    assert secret_file.is_file()
    raw = secret_file.read_text(encoding="utf-8")
    assert FAKE_API_KEY not in raw
    assert raw.startswith("kite-sealed:v1:")
    assert db.get_platform_api_key("github") == FAKE_API_KEY
    public = db.public_platform(after)
    assert FAKE_API_KEY not in json.dumps(public)
    assert "api_key_ref" not in public
    cleared = db.clear_platform_api_key("github")
    assert cleared["has_api_key"] is False
    assert not secret_file.exists()
    with pytest.raises(ConnectStoreError):
        db.get_platform_api_key("github")


def test_platform_api_key_fails_closed_without_sealer(bare_store):
    db = bare_store["store"]
    db.upsert_platform("ntfy", "ntfy", "https://ntfy.sh", status="configured")
    with pytest.raises(ConnectStoreError, match="sealer"):
        db.set_platform_api_key("ntfy", FAKE_API_KEY)
    assert not (bare_store["path"] / "secrets" / "connect_platform_ntfy").exists()
    assert db.get_platform("ntfy")["has_api_key"] is False


def test_platform_rejects_bad_status(store):
    with pytest.raises(ConnectStoreError):
        store["store"].upsert_platform("x", "X", status="shiny")


# --------------------------------------------------------------------- scans + code hash

def test_verdict_mapping():
    assert map_engine_verdict("pass") == "safe"
    assert map_engine_verdict("fail") == "warning"
    assert map_engine_verdict("wait") == "warning"
    assert map_engine_verdict("safe") == "safe"
    with pytest.raises(ConnectStoreError):
        map_engine_verdict("maybe")


def test_record_scan_dedups_replay_and_keeps_history(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test5")
    kwargs = dict(verdict="pass", scanner="mcpiranha", scanner_version="0.4.1",
                  scanned_version="1.0.0", code_hash="c" * 64,
                  details={"findings": []}, scanned_at="2026-11-29T00:00:00Z")
    first = db.record_scan("mcp", "tool-test5", **kwargs)
    again = db.record_scan("mcp", "tool-test5", **kwargs)
    assert again["id"] == first["id"]
    assert first["verdict"] == "safe" and first["raw_verdict"] == "pass"
    assert first["scanner_version"] == "0.4.1"
    second = db.record_scan("mcp", "tool-test5", verdict="fail", scanner="mcpiranha",
                            scanner_version="0.4.1", scanned_version="1.0.0",
                            code_hash="d" * 64,
                            details={"findings": [{"rule": "MCP-SRC-002", "severity": "high"}]},
                            scanned_at="2026-11-29T01:00:00Z")
    assert second["verdict"] == "warning"
    history = db.scan_history("mcp", "tool-test5")
    assert [h["verdict"] for h in history] == ["warning", "safe"]
    assert db.latest_scan("mcp", "tool-test5")["id"] == second["id"]
    with pytest.raises(ConnectStoreError):
        db.record_scan("mcp", "tool-nope", verdict="pass")


def test_scan_is_stale_detects_code_change(tmp_path, store):
    db = store["store"]
    skill_dir = tmp_path / "skill-src"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    db.upsert_skill("S", str(skill_dir), item_id="tool-skill2", version="0.1.0")
    assert db.scan_is_stale("skill", "tool-skill2", "x" * 64) is None  # never scanned
    code_hash = compute_dir_hash(skill_dir)
    db.record_scan("skill", "tool-skill2", verdict="pass", scanner="skillshield",
                   scanner_version="1.3.0", scanned_version="0.1.0",
                   code_hash=code_hash, scanned_at="2026-11-29T00:00:00Z")
    assert db.scan_is_stale("skill", "tool-skill2", code_hash) is False
    (skill_dir / "SKILL.md").write_text("# demo — changed\n", encoding="utf-8")
    assert compute_dir_hash(skill_dir) != code_hash
    assert db.scan_is_stale("skill", "tool-skill2", compute_dir_hash(skill_dir)) is True


def test_compute_code_hash_variants(tmp_path):
    pkg = compute_code_hash(kind="package",
                            config={"ecosystem": "npm", "package": "x", "version": "1.0.0",
                                    "lock": {"integrity_sha512": "deadbeef"}})
    assert pkg == compute_code_hash(
        kind="package", config={"ecosystem": "npm", "package": "x", "version": "1.0.0",
                                "lock": {"integrity_sha512": "deadbeef"}})
    remote = compute_code_hash(kind="remote", config={"url": "https://mcp.example.test/v1"})
    assert remote != pkg
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.py").write_text("print(1)\n", encoding="utf-8")
    assert compute_code_hash(kind="source", config={"path": str(src)}) == compute_dir_hash(src)


# --------------------------------------------------------------------- snapshot / restore / rollback

def test_snapshot_restore_round_trip_keeps_rows_and_no_key_values(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test6",
                  env={"FS_ROOT": "/tmp"})
    db.upsert_skill("S", "/tmp/skills/s", item_id="tool-skill3", version="2.0.0")
    db.upsert_platform("github", "GitHub", "https://api.github.com")
    db.set_platform_api_key("github", FAKE_API_KEY)
    db.record_scan("mcp", "tool-test6", verdict="pass", scanner="mcpiranha",
                   scanner_version="0.4.1", scanned_version="1.0.0", code_hash="e" * 64,
                   scanned_at="2026-11-29T00:00:00Z")
    snap = db.snapshot(label="before-delete")
    assert snap.is_file()
    assert FAKE_API_KEY not in snap.read_text(encoding="utf-8")
    assert json.loads(snap.read_text(encoding="utf-8"))["schema_version"] == 1
    assert db.delete_mcp("tool-test6") is True
    assert db.delete_skill("tool-skill3") is True
    result = db.restore(snap)
    assert result["mcp"] == 1 and result["skills"] == 1 and result["scans"] == 1
    assert result["pre_restore_snapshot"]
    restored = db.get_mcp("tool-test6")
    assert restored is not None and restored["env"] == {"FS_ROOT": "/tmp"}
    assert db.get_skill("tool-skill3")["version"] == "2.0.0"
    assert db.get_platform("github")["has_api_key"] is True
    assert db.get_platform_api_key("github") == FAKE_API_KEY  # secret file untouched
    assert db.latest_scan("mcp", "tool-test6")["code_hash"] == "e" * 64


def test_restore_same_snapshot_twice_is_identical(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test7")
    snap = db.snapshot()
    db.restore(snap)
    first = db.export_state()
    db.restore(snap)
    assert db.export_state() == first


def test_rollback_restores_newest_snapshot(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test8")
    db.snapshot()
    db.delete_mcp("tool-test8")
    assert db.list_mcp() == []
    db.rollback()
    assert [m["id"] for m in db.list_mcp()] == ["tool-test8"]


def test_rollback_without_snapshot_fails(store):
    with pytest.raises(ConnectStoreError, match="không có snapshot"):
        store["store"].rollback()


def test_restore_rejects_bad_snapshot(store, tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"schema_version": 99, "mcp": [], "skills": [],
                               "platforms": [], "scans": []}), encoding="utf-8")
    with pytest.raises(ConnectStoreError):
        store["store"].restore(bad)
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConnectStoreError):
        store["store"].restore(corrupt)


# --------------------------------------------------------------------- registry adoption

def test_sync_from_registry_is_idempotent(store):
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-reg1", "kind": "local", "name": "Reg MCP",
                            "enabled": False, "config": {"command": ["mcp-reg"]},
                            "lock": None,
                            "last_scan": {"verdict": "pass", "scanner": "mcpiranha",
                                          "scanner_version": "0.4.1",
                                          "scanned_at": "2026-11-29T00:00:00Z",
                                          "findings": [], "code_hash": "f" * 64}})
    registry["skills"].append({"id": "tool-reg2", "kind": "skill", "name": "Reg skill",
                               "enabled": False, "config": {"path": "/tmp/skills/reg"},
                               "lock": None, "last_scan": None})
    registry["platforms"].append({"id": "github", "name": "GitHub",
                                  "api_url": "https://api.github.com",
                                  "status": "configured"})
    engine.save_registry(store["path"], registry)
    counts = db.sync_from_registry()
    assert counts == {"mcp": 1, "skills": 1, "platforms": 1}
    assert db.get_mcp("tool-reg1")["status"] == "pending_approval"
    assert db.latest_scan("mcp", "tool-reg1")["verdict"] == "safe"
    assert db.get_skill("tool-reg2")["source_path"] == "/tmp/skills/reg"
    assert db.get_platform("github")["status"] == "configured"
    assert db.sync_from_registry() == counts
    assert len(db.list_mcp()) == 1 and len(db.list_skills()) == 1
    assert len(db.scan_history("mcp", "tool-reg1")) == 1  # no duplicate scan rows


# --------------------------------------------------------------------- registry mirror (WAVE 2)

def test_clear_scans_invalidates_latest_scan(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-test9")
    db.record_scan("mcp", "tool-test9", verdict="pass", scanner="mcpiranha",
                   scanner_version="0.4.1", scanned_version="1.0.0",
                   code_hash="a" * 64, scanned_at="2026-11-29T00:00:00Z")
    assert db.latest_scan("mcp", "tool-test9") is not None
    assert db.clear_scans("mcp", "tool-test9") == 1
    assert db.latest_scan("mcp", "tool-test9") is None
    assert db.scan_is_stale("mcp", "tool-test9", "a" * 64) is None
    assert db.clear_scans("mcp", "tool-test9") == 0


def test_delete_platform_removes_row_scans_and_key_file(store):
    db = store["store"]
    db.upsert_platform("acme", "Acme", "https://api.acme.example/v1",
                       status="configured")
    db.set_platform_api_key("acme", FAKE_API_KEY)
    db.record_scan("platform", "acme", verdict="pass", scanner="probe",
                   scanner_version="1", scanned_version="",
                   code_hash="b" * 64, scanned_at="2026-11-29T00:00:00Z")
    secret_file = store["path"] / "secrets" / "connect_platform_acme"
    assert secret_file.is_file()
    assert db.delete_platform("acme") is True
    assert db.get_platform("acme") is None
    assert db.scan_history("platform", "acme") == []
    assert not secret_file.exists()
    assert db.delete_platform("acme") is False


def test_sync_from_registry_strips_secret_keys_from_config(store):
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-sec", "kind": "remote", "name": "Remote",
                            "enabled": False,
                            "config": {"url": "https://mcp.example.test/v1",
                                       "auth_secret": FAKE_MCP_TOKEN},
                            "lock": None, "last_scan": None})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    row = db.get_mcp("tool-sec")
    assert "auth_secret" not in row["config"]
    assert row["config"]["url"] == "https://mcp.example.test/v1"
    merged = db.merged_registry()
    assert "auth_secret" not in merged["mcp"][0]["config"]


def test_sync_from_registry_adopts_config_env_into_env_keys(store):
    """F1: FE tạo MCP ghi env trong ``config.env`` (không có top-level
    ``env``) — sync phải nhận giá trị đó vào env của store để public view
    liệt kê đúng tên key mà không lộ giá trị."""
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-cfgenv", "kind": "source", "name": "Local",
                            "enabled": False,
                            "config": {"command": ["python3", "server.py"],
                                       "env": {"API_KEY": "test-env-secret"}},
                            "lock": None, "last_scan": None})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    row = db.get_mcp("tool-cfgenv")
    assert row["env"] == {"API_KEY": "test-env-secret"}
    public = db.public_mcp(row)
    assert public["env_keys"] == ["API_KEY"]
    assert "test-env-secret" not in json.dumps(public)


def test_merged_registry_preserves_unmodelled_fields_and_clears_on_invalidate(store):
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-m1", "kind": "package", "name": "Pkg",
                            "enabled": False,
                            "config": {"ecosystem": "npm", "package": "some-mcp",
                                       "version": "1.0.0",
                                       "registry": engine.OFFICIAL_NPM_REGISTRY},
                            "lock": {"version": "1.0.0",
                                     "integrity_sha512": "deadbeef"},
                            "scan_fingerprint": "a" * 64,
                            "last_scan": {"verdict": "pass", "scanner": "mcpiranha",
                                          "scanner_version": "0.4.1",
                                          "scanned_at": "2026-11-29T00:00:00Z",
                                          "findings": [], "code_hash": "f" * 64}})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    merged = db.merged_registry()["mcp"][0]
    assert merged["lock"] == {"version": "1.0.0", "integrity_sha512": "deadbeef"}
    assert merged["scan_fingerprint"] == "a" * 64
    assert merged["last_scan"]["verdict"] == "pass"  # từ vựng engine, không phải "safe"
    assert merged["last_scan"]["code_hash"] == "f" * 64
    db.clear_scans("mcp", "tool-m1")
    merged = db.merged_registry()["mcp"][0]
    assert merged["last_scan"] is None
    assert "scan_fingerprint" not in merged
    assert merged["lock"] == {"version": "1.0.0", "integrity_sha512": "deadbeef"}


def test_sync_to_registry_mirrors_store_platforms_and_drops_deleted_custom(store):
    db = store["store"]
    db.upsert_platform("acme", "Acme", "https://api.acme.example/v1",
                       status="configured")
    merged = db.sync_to_registry()
    assert any(p["id"] == "acme" for p in merged["platforms"])
    on_disk = engine.load_registry(store["path"])
    assert any(p["id"] == "acme" for p in on_disk["platforms"])
    # Catalogue không có row trong store thì gương vẫn giữ nguyên.
    on_disk["platforms"].append({"id": "github", "kind": "platform", "name": "GitHub",
                                 "enabled": False, "config": {}, "last_check": None})
    engine.save_registry(store["path"], on_disk)
    catalogue = {"github", "ntfy", "drive", "docs"}
    assert any(p["id"] == "github"
               for p in db.merged_registry(catalogue_ids=catalogue)["platforms"])
    assert db.delete_platform("acme") is True
    merged = db.sync_to_registry(catalogue_ids=catalogue)
    assert all(p["id"] != "acme" for p in merged["platforms"])
    assert any(p["id"] == "github" for p in merged["platforms"])


def test_set_platform_runtime_creates_catalogue_entry_without_store_row(store):
    db = store["store"]
    entry = db.set_platform_runtime(
        "github", enabled=True,
        template={"id": "github", "name": "GitHub", "kind": "platform"})
    assert entry["enabled"] is True
    assert db.get_platform("github") is None  # runtime-only: không tạo row store
    with pytest.raises(ConnectStoreError):
        db.set_platform_runtime("no-such", enabled=True)
    entry = db.set_platform_runtime("github", last_check={"ok": True, "status": 200})
    assert entry["enabled"] is True
    assert entry["last_check"] == {"ok": True, "status": 200}


# --------------------------------------------------------------------- REDO-100 lane connect-db
# Các hành vi brief giao cho lane store: key niêm phong 0600; reset lần kiểm
# khi sửa mã chạy; mục mới chưa quét thì khóa switch; scan legacy không dấu.

def test_platform_api_key_file_is_0600_and_dir_0700(store):
    db = store["store"]
    db.upsert_platform("github", "GitHub", "https://api.github.com")
    db.set_platform_api_key("github", FAKE_API_KEY)
    secret_file = store["path"] / "secrets" / "connect_platform_github"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert stat.S_IMODE((store["path"] / "secrets").stat().st_mode) == 0o700
    assert FAKE_API_KEY not in secret_file.read_text(encoding="utf-8")


def test_upsert_mcp_code_change_resets_connection_probe(store):
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-probe1")
    db.set_mcp_connection("tool-probe1", "ok", tools=["read"])
    assert db.get_mcp("tool-probe1")["last_checked_at"] == NOW
    # Đổi tên thôi: lần kiểm cũ vẫn có giá trị (tên không nằm trong fingerprint).
    renamed = db.upsert_mcp("FS renamed", "local", {"command": ["mcp-fs"]},
                            item_id="tool-probe1", connection_status="ok",
                            tools=["read"])
    assert renamed["connection_status"] == "ok"
    assert renamed["last_checked_at"] == NOW
    # Đổi lệnh chạy: lần kiểm cũ hết giá trị, phải Thử kết nối lại trên mã mới.
    edited = db.upsert_mcp("FS renamed", "local", {"command": ["mcp-fs", "--v2"]},
                           item_id="tool-probe1", connection_status="ok",
                           tools=["read"])
    assert edited["connection_status"] == "unknown"
    assert edited["last_error"] == ""
    assert edited["last_checked_at"] is None
    # Đổi địa chỉ remote cũng reset.
    db.upsert_mcp("R", "remote", {"url": "https://mcp.example.test/v1"},
                  item_id="tool-probe2")
    db.set_mcp_connection("tool-probe2", "ok")
    assert db.get_mcp("tool-probe2")["last_checked_at"] == NOW
    moved = db.upsert_mcp("R", "remote", {"url": "https://mcp.example.test/v2"},
                          item_id="tool-probe2", connection_status="ok")
    assert moved["connection_status"] == "unknown"
    assert moved["last_checked_at"] is None
    # Đổi version package cũng reset.
    db.upsert_mcp("P", "package",
                  {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0",
                   "registry": engine.OFFICIAL_NPM_REGISTRY}, item_id="tool-probe3")
    db.set_mcp_connection("tool-probe3", "ok")
    bumped = db.upsert_mcp(
        "P", "package",
        {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.1",
         "registry": engine.OFFICIAL_NPM_REGISTRY}, item_id="tool-probe3",
        connection_status="ok")
    assert bumped["connection_status"] == "unknown"
    assert bumped["last_checked_at"] is None


def test_upsert_mcp_never_persists_secret_config_keys(store):
    """Lớp chặn cuối ở biên store: caller có đưa auth_secret vào config thì DB
    cũng không giữ nó — key chỉ sống trong file niêm phong riêng."""
    db = store["store"]
    row = db.upsert_mcp("Remote", "remote", {"url": "https://mcp.example.test/v1",
                                             "auth_secret": FAKE_MCP_TOKEN,
                                             "token": FAKE_MCP_TOKEN},
                        item_id="tool-leak0")
    assert "auth_secret" not in row["config"]
    assert "token" not in row["config"]
    assert row["config"]["url"] == "https://mcp.example.test/v1"


def test_fresh_items_mirror_as_pending_scan_and_cannot_enable(store):
    """Mục mới thêm chưa quét: gương vẫn báo pending_scan và cổng Bật
    (engine.can_enable) từ chối — switch bị khóa cho tới khi quét đạt."""
    db = store["store"]
    db.upsert_mcp("FS", "local", {"command": ["mcp-fs"]}, item_id="tool-fresh1")
    db.upsert_skill("S", "/tmp/skills/fresh", item_id="tool-fresh2")
    merged = db.sync_to_registry()
    mcp = next(t for t in merged["mcp"] if t["id"] == "tool-fresh1")
    skill = next(t for t in merged["skills"] if t["id"] == "tool-fresh2")
    assert engine.tool_status(mcp) == "pending_scan"
    assert engine.tool_status(skill) == "pending_scan"
    assert engine.can_enable(mcp)[0] is False
    assert engine.can_enable(skill)[0] is False


def test_mirror_legacy_scan_without_fingerprint_keeps_can_enable(store):
    """Bản scan pass legacy (không đóng dấu scan_fingerprint, như router test
    test_fingerprint_gate_refuses_after_out_of_band_edit ghim): gương giữ
    last_scan pass, không bịa fingerprint, cổng Bật vẫn mở theo verdict."""
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-leg1", "kind": "local", "name": "Legacy",
                            "enabled": False, "config": {"command": ["mcp-leg"]},
                            "lock": None,
                            "last_scan": {"verdict": "pass", "scanner": "mcpiranha",
                                          "scanner_version": "0.4.1",
                                          "scanned_at": "2026-11-29T00:00:00Z",
                                          "findings": [], "code_hash": "f" * 64}})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    merged = db.merged_registry()["mcp"][0]
    assert merged["last_scan"]["verdict"] == "pass"
    assert "scan_fingerprint" not in merged
    assert engine.can_enable(merged)[0] is True


def test_no_secret_value_leaks_into_store_surfaces(store):
    """Probe rò rỉ: key platform + token MCP không có trong bất kỳ mặt nào của
    store — export, gương, snapshot, tools.json, kể cả bytes thô của SQLite
    (cả file -wal khi có). Giá trị biến môi trường thì theo thiết kế vẫn ở
    trong DB/gương (runtime cần để chạy MCP) nhưng không lọt ra public view."""
    db = store["store"]
    db.upsert_mcp("Remote", "remote", {"url": "https://mcp.example.test/v1",
                                       "auth_secret": FAKE_MCP_TOKEN},
                  item_id="tool-leak1", env={"API_KEY": "test-env-secret"})
    db.upsert_platform("github", "GitHub", "https://api.github.com")
    db.set_platform_api_key("github", FAKE_API_KEY)
    db.record_scan("mcp", "tool-leak1", verdict="pass", scanner="mcpiranha",
                   scanner_version="0.4.1", scanned_version="1.0.0",
                   code_hash="a" * 64, scanned_at="2026-11-29T00:00:00Z")
    snap = db.snapshot()
    merged = db.sync_to_registry()
    connect_dir = store["path"] / "connect"
    db_bytes = (connect_dir / "connect.sqlite3").read_bytes()
    wal = connect_dir / "connect.sqlite3-wal"
    if wal.is_file():
        db_bytes += wal.read_bytes()
    surfaces = {
        "export_state": json.dumps(db.export_state()),
        "merged_registry": json.dumps(merged),
        "snapshot": snap.read_text(encoding="utf-8"),
        "tools.json": (connect_dir / "tools.json").read_text(encoding="utf-8"),
        "sqlite_bytes": db_bytes.decode("utf-8", errors="ignore"),
    }
    for name, text in surfaces.items():
        assert FAKE_API_KEY not in text, name
        assert FAKE_MCP_TOKEN not in text, name
    assert "test-env-secret" not in json.dumps(db.export_state())
    assert "test-env-secret" not in json.dumps(db.public_mcp(db.get_mcp("tool-leak1")))


# --------------------------------------------------------------------- F2 (lane c2-test):
# vòng path MCP qua store (registry -> store -> gương), path lái code hash +
# reset lần kiểm kết nối, đổi kind ở biên store.

def test_mcp_source_path_round_trips_registry_store_mirror(store, tmp_path):
    """F2 (a) tầng store: ``config.path`` của MCP source đi trọn vòng
    registry -> store -> public view -> gương tools.json không mất;
    đổi path reset lần kiểm kết nối (path nằm trong fingerprint) còn
    đổi tên thì giữ; gỡ path + xóa scan thì gương hết last_scan/
    fingerprint và cổng Bật đóng; code hash bám cây thư mục tại path
    nên sửa file trong path làm scan thành stale."""
    db = store["store"]
    src = tmp_path / "store-src"
    src.mkdir()
    (src / "server.py").write_text("x = 1\n", encoding="utf-8")
    registry = engine.empty_registry()
    registry["mcp"].append({
        "id": "tool-path1", "kind": "source", "name": "Path MCP",
        "enabled": False,
        "config": {"command": ["python3", "server.py"], "path": str(src)},
        "lock": None,
        "last_scan": {"verdict": "pass", "scanner": "mcpiranha",
                      "scanner_version": "0.4.1",
                      "scanned_at": "2026-11-29T00:00:00Z",
                      "findings": [], "code_hash": compute_dir_hash(src)}})
    engine.save_registry(store["path"], registry)
    assert db.sync_from_registry()["mcp"] == 1
    row = db.get_mcp("tool-path1")
    assert row["config"]["path"] == str(src)
    assert db.public_mcp(row)["config"]["path"] == str(src)
    merged = db.merged_registry()["mcp"][0]
    assert merged["config"]["path"] == str(src)
    assert engine.public_tool(merged)["source"] == str(src)
    on_disk = engine.find_tool(db.sync_to_registry(), "mcp", "tool-path1")
    assert on_disk["config"]["path"] == str(src)

    # Code hash của source = hash cây thư mục tại path; sửa file -> stale.
    code_hash = compute_code_hash(kind="source", config=row["config"])
    assert code_hash == compute_dir_hash(src)
    assert db.scan_is_stale("mcp", "tool-path1", code_hash) is False
    (src / "server.py").write_text("x = 2\n", encoding="utf-8")
    assert db.scan_is_stale(
        "mcp", "tool-path1",
        compute_code_hash(kind="source", config=row["config"])) is True

    # Đổi tên giữ lần kiểm; đổi path reset lần kiểm (fingerprint đổi).
    db.set_mcp_connection("tool-path1", "ok", tools=["read"])
    renamed = db.upsert_mcp("Path MCP renamed", "source",
                            {"command": ["python3", "server.py"], "path": str(src)},
                            item_id="tool-path1", connection_status="ok",
                            tools=["read"])
    assert renamed["connection_status"] == "ok"
    assert renamed["last_checked_at"] == NOW
    src2 = tmp_path / "store-src-2"
    src2.mkdir()
    moved = db.upsert_mcp("Path MCP renamed", "source",
                          {"command": ["python3", "server.py"], "path": str(src2)},
                          item_id="tool-path1", connection_status="ok",
                          tools=["read"])
    assert moved["config"]["path"] == str(src2)
    assert moved["connection_status"] == "unknown"
    assert moved["last_checked_at"] is None and moved["last_error"] == ""
    with_path_fp = engine.config_fingerprint(
        {"kind": "source", "config": moved["config"]})

    # Gỡ path + xóa scan: gương mất last_scan/fingerprint, cổng Bật đóng.
    db.clear_scans("mcp", "tool-path1")
    cleared = db.upsert_mcp("Path MCP renamed", "source",
                            {"command": ["python3", "server.py"]},
                            item_id="tool-path1")
    assert "path" not in cleared["config"]
    assert engine.config_fingerprint(
        {"kind": "source", "config": cleared["config"]}) != with_path_fp
    merged = db.merged_registry()["mcp"][0]
    assert "path" not in merged["config"]
    assert merged["last_scan"] is None and "scan_fingerprint" not in merged
    assert engine.public_tool(merged)["source"] is None
    assert engine.can_enable(merged)[0] is False
    assert compute_code_hash(kind="source", config=cleared["config"]) != \
        compute_dir_hash(src2)

    # Path sửa tay không phải chuỗi lọt qua sync/store cũng không làm
    # tầng quét crash: engine trả fail source-missing trên gương.
    db.upsert_mcp("Hand edited", "source",
                  {"command": ["echo", "hello"], "path": 42},
                  item_id="tool-path42")
    merged42 = next(t for t in db.merged_registry()["mcp"]
                    if t["id"] == "tool-path42")
    assert merged42["config"]["path"] == 42
    report = engine.scan_tool_config(merged42, state_dir=store["path"], now=NOW)
    assert report.verdict == "fail"
    assert any(f.rule == "source-missing" and f.severity == "high"
               for f in report.findings)


def test_store_kind_change_via_upsert_validates_and_resets_probe(store, tmp_path):
    """Đổi kind ở biên store (đường PUT đi qua): validate kind đích chạy
    trong upsert (remote http / package version không ghim -> lỗi, row
    giữ nguyên); đổi kind thành công reset lần kiểm kết nối; secret
    trong config bị lọc ở mọi kind; đổi kind local->source cùng config
    vẫn reset vì kind nằm trong fingerprint."""
    db = store["store"]
    src = tmp_path / "kind-src"
    src.mkdir()
    db.upsert_mcp("Kinds", "package",
                  {"ecosystem": "npm", "package": "some-mcp", "version": "1.0.0",
                   "registry": engine.OFFICIAL_NPM_REGISTRY},
                  item_id="tool-kind1")
    db.set_mcp_connection("tool-kind1", "ok")
    changed = db.upsert_mcp("Kinds", "local",
                            {"command": ["python3", "server.py"], "path": str(src)},
                            item_id="tool-kind1", connection_status="ok")
    assert changed["kind"] == "local"
    assert set(changed["config"]) == {"command", "path"}
    assert changed["connection_status"] == "unknown"
    assert changed["last_checked_at"] is None

    for kind, config in (
        ("remote", {"url": "http://mcp.example.test/v1"}),
        ("package", {"ecosystem": "npm", "package": "some-mcp",
                     "version": "latest"}),
        ("package", {"ecosystem": "pypi", "package": "some-mcp",
                     "version": "1.0.0",
                     "registry": engine.OFFICIAL_NPM_REGISTRY}),
        ("local", {"command": []}),
        ("telepathic", {}),
    ):
        with pytest.raises(ConnectStoreError):
            db.upsert_mcp("Kinds", kind, config, item_id="tool-kind1")
        row = db.get_mcp("tool-kind1")
        assert row["kind"] == "local" and row["config"]["path"] == str(src)

    remote = db.upsert_mcp("Kinds", "remote",
                           {"url": "https://mcp.example.test/v1",
                            "auth_secret": FAKE_MCP_TOKEN,
                            "token": FAKE_MCP_TOKEN},
                           item_id="tool-kind1")
    assert remote["kind"] == "remote"
    assert remote["config"] == {"url": "https://mcp.example.test/v1"}
    assert FAKE_MCP_TOKEN not in json.dumps(db.merged_registry())

    db.upsert_mcp("Kinds2", "local", {"command": ["mcp-fs"]},
                  item_id="tool-kind2")
    db.set_mcp_connection("tool-kind2", "ok")
    same_code = db.upsert_mcp("Kinds2", "source", {"command": ["mcp-fs"]},
                              item_id="tool-kind2", connection_status="ok")
    assert same_code["kind"] == "source"
    assert same_code["connection_status"] == "unknown"
    assert same_code["last_checked_at"] is None


def test_store_stray_path_dropped_for_package_and_remote(store, tmp_path):
    """Chuẩn hóa path lạc ở biên store (c2-clean): upsert package/
    remote kèm ``path`` thì path không vào DB/gương (lớp chặn cuối
    như lọc secret, kể cả đường ``sync_from_registry``); đổi kind
    source->package qua upsert cũng gỡ path đã lưu; fingerprint vì
    thế không đổi khi chỉ gửi thêm path lạc."""
    db = store["store"]
    src = tmp_path / "stray-store-src"
    src.mkdir()
    pkg = db.upsert_mcp("StrayPkg", "package",
                        {"ecosystem": "npm", "package": "some-mcp",
                         "version": "1.0.0",
                         "registry": engine.OFFICIAL_NPM_REGISTRY,
                         "path": "/etc"},
                        item_id="tool-stray-pkg")
    assert "path" not in pkg["config"]
    remote = db.upsert_mcp("StrayRemote", "remote",
                           {"url": "https://mcp.example.test/v1",
                            "path": str(src)},
                           item_id="tool-stray-remote")
    assert remote["config"] == {"url": "https://mcp.example.test/v1"}

    db.upsert_mcp("SrcToPkg", "source",
                  {"command": ["python3", "server.py"], "path": str(src)},
                  item_id="tool-src-to-pkg")
    assert db.get_mcp("tool-src-to-pkg")["config"]["path"] == str(src)
    moved = db.upsert_mcp("SrcToPkg", "package",
                          {"ecosystem": "npm", "package": "some-mcp",
                           "version": "1.0.0",
                           "registry": engine.OFFICIAL_NPM_REGISTRY,
                           "path": str(src)},
                          item_id="tool-src-to-pkg")
    assert "path" not in moved["config"]

    fp_before = engine.config_fingerprint(
        {"kind": "package", "config": dict(pkg["config"])})
    again = db.upsert_mcp("StrayPkg", "package",
                          {**pkg["config"], "path": "/usr"},
                          item_id="tool-stray-pkg")
    assert "path" not in again["config"]
    assert engine.config_fingerprint(
        {"kind": "package", "config": again["config"]}) == fp_before
    merged = next(t for t in db.merged_registry()["mcp"]
                  if t["id"] == "tool-stray-pkg")
    assert "path" not in merged["config"]


# ------------------------------------------------- c2-fix2: store fail-closed

def test_upsert_mcp_system_path_rejected(store, tmp_path):
    """N1 tầng store: upsert local/source với path hệ thống (gốc + thư mục
    con + symlink) bị chặn; /usr/local vẫn hợp lệ."""
    db = store["store"]
    link = tmp_path / "link-etc"
    link.symlink_to("/etc")
    for bad in ("/etc", "/etc/ssl", "/", "/usr/bin", str(link)):
        with pytest.raises(ConnectStoreError):
            db.upsert_mcp("Bad", "source",
                          {"command": ["python3", "server.py"], "path": bad},
                          item_id="tool-badpath")
    ok = db.upsert_mcp("Ok", "source",
                       {"command": ["python3", "server.py"], "path": "/usr/local"},
                       item_id="tool-okpath")
    assert ok["config"]["path"] == "/usr/local"


def test_upsert_mcp_command_wrong_type_rejected(store):
    """N3/N5 tầng store: command chuỗi/dict/số bị chặn (trước đây lặp qua
    ký tự/khóa nên lọt thành 200)."""
    db = store["store"]
    for bad in ("python server.py", {"a": 1}, 42, [42], []):
        with pytest.raises(ConnectStoreError):
            db.upsert_mcp("BadCmd", "source", {"command": bad},
                          item_id="tool-badcmd")


def test_sync_hand_edited_system_path_adopted_broken(store):
    """N1: tools.json sửa tay path=/etc + enabled + scan pass — sync không
    adopted nguyên trạng: path bị gỡ, mục tắt, lần quét cũ bị xóa, cổng
    Bật đóng."""
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({
        "id": "tool-etc1", "kind": "source", "name": "Etc MCP", "enabled": True,
        "config": {"command": ["python3", "server.py"], "path": "/etc"},
        "lock": None,
        "last_scan": {"verdict": "pass", "scanner": "mcpiranha",
                      "scanner_version": "0.4.1",
                      "scanned_at": "2026-11-29T00:00:00Z", "findings": []}})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    row = db.get_mcp("tool-etc1")
    assert row is not None and "path" not in row["config"]
    assert row["config"]["command"] == ["python3", "server.py"]
    assert row["enabled"] is False
    merged = db.merged_registry()["mcp"][0]
    assert merged["last_scan"] is None and "scan_fingerprint" not in merged
    assert engine.can_enable(merged, state_dir=store["path"])[0] is False


def test_sync_config_42_and_weird_kind_adopted_broken_readable(store):
    """N3: config=42 / kind lạ sửa tay — sync nhận thành mục hỏng đọc
    được (config {}, tắt, không scan) thay vì crash mọi đường đọc."""
    db = store["store"]
    registry = engine.empty_registry()
    registry["mcp"].append({"id": "tool-cfg42", "kind": "source", "name": "Cfg42",
                            "enabled": True, "config": 42, "lock": None,
                            "last_scan": None})
    registry["mcp"].append({"id": "tool-weird", "kind": "weird", "name": "Weird",
                            "enabled": True, "config": {"command": ["x"]},
                            "lock": None, "last_scan": None})
    engine.save_registry(store["path"], registry)
    db.sync_from_registry()
    row = db.get_mcp("tool-cfg42")
    assert row is not None and row["config"] == {} and row["enabled"] is False
    weird = db.get_mcp("tool-weird")
    assert weird is not None and weird["config"] == {} and weird["enabled"] is False
    merged = {t["id"]: t for t in db.merged_registry()["mcp"]}
    assert engine.public_tool(merged["tool-cfg42"])["status"] == "disabled"
    assert engine.can_enable(merged["tool-cfg42"], state_dir=store["path"])[0] is False
    # Sửa lại qua upsert hợp lệ thì mục sống lại bình thường.
    fixed = db.upsert_mcp("Cfg42", "source", {"command": ["python3", "server.py"]},
                          item_id="tool-cfg42")
    assert fixed["config"]["command"] == ["python3", "server.py"]


# ---------------------------------------------------------------- đồng thời (F-E1 gương)

def _seed_scanned_mcp(store, *, scanned_at="2026-11-25T00:00:00Z"):
    """Một MCP nguồn trong registry + store đã adopt; trả (db, tool_id, config)."""
    db = store["store"]
    src = store["path"] / "srv"
    src.mkdir(exist_ok=True)
    (src / "server.py").write_text("x = 1\n")
    config = {"path": str(src), "command": ["python3", "server.py"]}
    tool = {"id": "tool-sync1", "kind": "source", "name": "sync-mcp", "enabled": False,
            "config": dict(config), "lock": None, "last_scan": None, "tools": []}
    engine.save_registry(store["path"], {"mcp": [tool], "skills": [], "platforms": []})
    db.sync_from_registry()
    return db, "tool-sync1", config


def _engine_scan_lands(store, tool_id, *, scanned_at="2026-11-26T00:00:00Z"):
    """Mô phỏng engine.scan_tool ghi kết quả vào registry (last_scan +
    fingerprint + tools) sau khi store đã adopt lần cuối."""
    registry = engine.load_registry(store["path"])
    entry = engine.find_tool(registry, "mcp", tool_id)
    entry["last_scan"] = {"verdict": "pass", "findings": [], "scanner": "mcpiranha",
                          "scanner_version": "0.4.1", "scanned_at": scanned_at,
                          "code_hash": engine.tool_code_hash(entry, store["path"])}
    entry["scan_fingerprint"] = engine.config_fingerprint(entry)
    entry["tools"] = ["add", "sub"]
    engine.save_registry(store["path"], registry)


def test_sync_to_registry_adopts_scan_landed_after_store_adopt(store):
    """F-E1 phía gương: scan của engine ghi registry sau lần adopt cuối
    của store; một lần ghi gương sau đó (đổi tên qua store) không được
    đè mất kết quả quét — sync_to_registry nhận scan tươi trước khi
    gộp, dưới cùng khóa registry."""
    db, tool_id, config = _seed_scanned_mcp(store)
    _engine_scan_lands(store, tool_id)
    db.upsert_mcp("tên-mới", "source", dict(config), item_id=tool_id, tools=[])
    merged = db.sync_to_registry()
    entry = engine.find_tool(merged, "mcp", tool_id)
    assert entry["name"] == "tên-mới"
    assert entry["tools"] == ["add", "sub"], "gương đè mất danh sách tool của lần quét"
    assert entry["last_scan"]["verdict"] == "pass"
    on_disk = engine.find_tool(engine.load_registry(store["path"]), "mcp", tool_id)
    assert on_disk["tools"] == ["add", "sub"]
    assert db.get_mcp(tool_id)["tools"] == ["add", "sub"]


def test_sync_to_registry_keeps_scan_invalidated_by_code_change(store):
    """Chiều ngược: store đã vô hiệu lần quét vì mã đổi (clear_scans +
    config mới) thì ghi gương giữ nguyên trạng thái vô hiệu — scan cũ
    trong registry không được nhận lại làm scan của mã mới."""
    db, tool_id, config = _seed_scanned_mcp(store)
    _engine_scan_lands(store, tool_id)
    db.sync_from_registry()
    assert db.latest_scan("mcp", tool_id) is not None
    db.clear_scans("mcp", tool_id)
    db.upsert_mcp("sync-mcp", "source",
                  {"path": config["path"], "command": ["python3", "other.py"]},
                  item_id=tool_id)
    merged = db.sync_to_registry()
    entry = engine.find_tool(merged, "mcp", tool_id)
    assert entry["last_scan"] is None
    assert "scan_fingerprint" not in entry
    assert db.latest_scan("mcp", tool_id) is None
