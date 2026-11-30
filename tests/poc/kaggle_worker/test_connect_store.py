"""Connect page state (trang Connect): the SQLite store — MCP / skills / platforms /
scan history with code hashes, sealed platform API keys, snapshot + rollback.

All secrets below are fake fixture values (``test-...``), never real keys: the sealed
file must hold the Sealer blob, not the value, and no public view or snapshot may
contain a key value. State lives in ``tmp_path`` only; no demo or repo state is touched.
"""

from __future__ import annotations

import json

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
