"""Trang Worker: mirror runtime-state (workers_store) — chay tren file/SQLite that
trong thu muc tam, khong dung state demo nao."""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from poc.kaggle_worker.config import validate_config
from poc.kaggle_worker.web.workers_store import (
    CLIPROXY_CONFIG_VERSION,
    CLIPROXY_DEFAULT_BASE_URL,
    CLIPROXY_DEFAULT_PORT,
    CLIPROXY_UPSTREAM,
    MIN_TOKEN_LENGTH,
    WorkersStore,
    WorkersStoreError,
    cap_exceeded,
    cap_usage,
    is_ready_row,
    new_worker_token,
    price_for,
    spend_cap,
    token_digest,
    token_file_name,
    verify_worker_token,
)
from tests.poc.kaggle_worker.test_launcher import raw_config

NOW = 1_795_400_000.0


def _relay_raw(provider_id: str, **relay: object) -> dict:
    return {
        "id": provider_id, "adapter": "relay", "enabled": True,
        "model": "deepseek-chat", "capabilities": ["coding"],
        "quota": {"gpu_seconds": 0, "concurrency": 2},
        "secrets": {}, "relay": relay,
    }


def _config_with(*providers: dict) -> object:
    base = {
        "schema_version": 1,
        "temporal": {"endpoint": "127.0.0.1:7233", "task_queue": "q"},
        "opencode": {"executable": "opencode", "server": {"host": "127.0.0.1", "port": 4096}},
        "harness2": {"checkout": "/tmp/h2", "cli": "/tmp/h2/cli"},
        "providers": list(providers),
        "gateway": {"public_url": "https://1-2-3-4.sslip.io:8443"},
    }
    return validate_config(base)


def _kaggle_config(tmp_path) -> object:
    return validate_config(raw_config(tmp_path, launch={"kernel": "han/kite-worker"}))


def _api_config() -> object:
    return _config_with(_relay_raw(
        "deepseek-main", kind="openai", base_url="https://api.deepseek.com/v1",
        price={"input": 0.27, "output": 1.1, "cached": 0.07},
        caps={"daily_usd": 5.0, "monthly_usd": 50.0}))


def _runpod_config(price_hour: object = 0.5) -> object:
    pod: dict = {"provider": "runpod", "id": "abcd1234", "port": 8000, "idle_minutes": 30}
    if price_hour is not None:
        pod["price_hour"] = price_hour
    provider = _relay_raw("runpod-qwen", kind="openai", pod=pod, caps={"monthly_usd": 100.0})
    provider["model"] = "qwen3.6"
    provider["secrets"] = {"runpod_api_key": "file:/tmp/runpod-key",
                           "api_key": "file:/tmp/pod-key"}
    return _config_with(provider)


# ------------------------------------------------------------------ store / migrate
def test_fresh_store_creates_schema_v1_and_reopen_is_idempotent(tmp_path):
    path = tmp_path / "workers.sqlite3"
    store = WorkersStore(path)
    assert store.schema_version == 1
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    store.close()
    again = WorkersStore(path)  # mo lai: khong mat hang, khong doi version
    assert again.schema_version == 1
    assert [w["worker_id"] for w in again.list_workers()] == ["kaggle-han"]
    again.close()


def test_sync_covers_relay_and_runpod_kinds(tmp_path):
    # worker_kind: relay khong pod -> relay.kind; relay co pod -> runpod.
    api_raw = _relay_raw(
        "deepseek-main", kind="openai", base_url="https://api.deepseek.com/v1",
        price={"input": 0.27, "output": 1.1, "cached": 0.07},
        caps={"daily_usd": 5.0, "monthly_usd": 50.0})
    api_raw["enabled"] = False
    pod = {"provider": "runpod", "id": "abcd1234", "port": 8000, "idle_minutes": 30,
           "price_hour": 0.5}
    runpod_raw = _relay_raw("runpod-qwen", kind="openai", pod=pod, caps={"monthly_usd": 100.0})
    runpod_raw["model"] = "qwen3.6"
    runpod_raw["secrets"] = {"runpod_api_key": "file:/tmp/runpod-key",
                             "api_key": "file:/tmp/pod-key"}
    store = WorkersStore(tmp_path / "workers.sqlite3")
    summary = store.sync_from_config(_config_with(api_raw, runpod_raw), now=NOW)
    assert [s["worker_id"] for s in summary] == ["deepseek-main", "runpod-qwen"]
    assert all(s["new"] is True for s in summary)
    api = store.get_worker("deepseek-main")
    assert api["kind"] == "openai" and api["enabled"] is False
    assert api["models"] == ["deepseek-chat"] and api["ready"] is False
    pod_row = store.get_worker("runpod-qwen")
    assert pod_row["kind"] == "runpod" and pod_row["enabled"] is True
    assert pod_row["models"] == ["qwen3.6"]
    store.close()


def test_sync_new_worker_is_not_ready_until_first_heartbeat(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    summary = store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    assert summary == [{"worker_id": "kaggle-han", "provider_id": "kaggle-han",
                        "kind": "kaggle", "enabled": True, "new": True}]
    row = store.get_worker("kaggle-han")
    assert row["ready"] is False and row["last_seen"] is None
    assert store.is_ready("kaggle-han", now=NOW) is False
    assert store.get_worker("khong-co") is None
    store.close()


def test_sync_again_preserves_heartbeat_state(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    config = _kaggle_config(tmp_path)
    store.sync_from_config(config, now=NOW)
    store.record_heartbeat("kaggle-han", {"ready": True, "loaded_model": "qwen3.6"}, now=NOW)
    summary = store.sync_from_config(config, now=NOW + 60)
    assert summary[0]["new"] is False
    row = store.get_worker("kaggle-han")
    assert row["ready"] is True and row["last_seen"] == NOW  # khong bi sync ghi de
    assert row["loaded_model"] == "qwen3.6"
    store.close()


def test_sync_skips_non_pull_relay_adapters(tmp_path):
    raw = raw_config(tmp_path)
    raw["providers"].append({"id": "stub-one", "adapter": "opencode", "enabled": True,
                             "model": "qwen3.6", "capabilities": ["coding"],
                             "quota": {"gpu_seconds": 0, "concurrency": 1}, "secrets": {}})
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(validate_config(raw), now=NOW)
    assert [w["worker_id"] for w in store.list_workers()] == ["kaggle-han"]
    store.close()


# ------------------------------------------------------------------ heartbeat / ready
def test_record_heartbeat_validates_like_gateway(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    row = store.record_heartbeat("kaggle-han", {
        "ready": True, "draining": False, "loaded_model": "qwen3.6",
        "cached_models": ["gemma4-26b", 42], "slots": 99, "version": "v" * 50,
    }, now=NOW)
    assert row["ready"] is True and row["slots"] == 8  # kep 1..8
    assert row["cached_models"] == ["gemma4-26b"]  # chi chuoi
    assert row["version"] == "v" * 40  # cat 40 ky tu
    assert store.is_ready("kaggle-han", now=NOW + 89) is True
    assert store.is_ready("kaggle-han", now=NOW + 91) is False  # qua 90s
    store.close()


def test_record_heartbeat_unknown_worker_raises(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    with pytest.raises(WorkersStoreError, match="chua co trong mirror"):
        store.record_heartbeat("chua-sync", {"ready": True}, now=NOW)
    store.close()


def test_record_gateway_status_mirrors_alive_busy_and_last_seen(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    count = store.record_gateway_status({"workers": [
        {"worker_id": "kaggle-han", "alive": True, "busy": True, "running": 1,
         "slots": 2, "loaded_model": "qwen3.6", "version": "abc",
         "seconds_since_heartbeat": 5.0},
        {"worker_id": "la", "alive": True},  # chua sync: bo qua, khong chet
    ]}, now=NOW)
    assert count == 1
    row = store.get_worker("kaggle-han")
    assert row["ready"] is True and row["busy"] is True and row["running"] == 1
    assert row["last_seen"] == pytest.approx(NOW - 5.0)
    assert store.is_ready("kaggle-han", now=NOW) is True
    store.close()


def test_status_for_ui_has_booleans_not_an_enum(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    store.record_heartbeat("kaggle-han", {"ready": True}, now=NOW)
    ui = store.status_for_ui("kaggle-han", now=NOW + 10)
    assert ui is not None
    assert ui["ready"] is True and ui["alive"] is True and ui["busy"] is False
    assert ui["seconds_since_heartbeat"] == 10.0
    # Gateway khong co enum OFFLINE/BUSY/ERROR: khong gia tri nao mang ten do.
    assert "OFFLINE" not in json.dumps(ui) and "ERROR" not in json.dumps(ui)
    assert not any(v in ("BUSY", "OFFLINE", "ERROR") for v in ui.values())
    assert is_ready_row({"ready": False, "last_seen": NOW}, NOW) is False
    assert is_ready_row({"ready": True, "last_seen": None}, NOW) is False
    assert store.status_for_ui("khong-co", now=NOW) is None
    store.close()


# ------------------------------------------------------------------ cap (1 muc theo loai)
def test_spend_cap_kaggle_is_gpu_hours_free(tmp_path):
    provider = _kaggle_config(tmp_path).providers[0]
    cap = spend_cap(provider)
    assert cap == {"kind": "kaggle", "unit": "gpu_hours", "period": "weekly",
                   "cap": 30.0, "cap_gpu_seconds": 108000, "price_usd": 0.0,
                   "note": "Kaggle mien phi; ton quota GPU tuan"}
    assert cap_exceeded(29.9, cap) is False and cap_exceeded(30.0, cap) is True
    assert cap_usage(15.0, cap) == {"spent": 15.0, "cap": 30.0, "pct": 50.0,
                                    "exceeded": False, "unit": "gpu_hours"}


def test_spend_cap_api_prefers_monthly_over_daily():
    provider = _api_config().providers[0]
    cap = spend_cap(provider)
    assert cap["kind"] == "api" and cap["unit"] == "usd"
    assert cap["cap"] == 50.0 and cap["period"] == "monthly"  # 1 muc: thang thang
    assert cap_exceeded(49.99, cap) is False and cap_exceeded(50.0, cap) is True


def test_spend_cap_api_without_caps_has_no_cap():
    provider = _config_with(_relay_raw(
        "free-api", kind="openai", base_url="https://localhost:8080/v1")).providers[0]
    cap = spend_cap(provider)
    assert cap["cap"] is None and cap["period"] is None
    assert cap_exceeded(999.0, cap) is None
    assert cap_usage(999.0, cap)["pct"] is None


def test_spend_cap_runpod_is_usd_plus_price_hour():
    provider = _runpod_config().providers[0]
    cap = spend_cap(provider)
    assert cap["kind"] == "runpod" and cap["unit"] == "usd"
    assert cap["cap"] == 100.0 and cap["period"] == "monthly"
    assert cap["price_hour"] == 0.5


# ------------------------------------------------------------------ price (read-only)
def test_price_for_api_is_per_million_tokens_from_config():
    provider = _api_config().providers[0]
    price = price_for(provider)
    assert price["unit"] == "usd_per_million_tokens"
    assert (price["price_in"], price["price_out"], price["price_cached"]) == (0.27, 1.1, 0.07)
    assert price["source"] == "config.yaml" and price["vendor_fetched"] is False


def test_price_for_kaggle_is_zero_and_runpod_is_per_hour(tmp_path):
    kaggle = price_for(_kaggle_config(tmp_path).providers[0])
    assert kaggle["price_in"] == kaggle["price_out"] == kaggle["price_cached"] == 0.0
    assert kaggle["vendor_fetched"] is False
    pod = price_for(_runpod_config().providers[0])
    assert pod["unit"] == "usd_per_hour" and pod["price_hour"] == 0.5
    pod_unknown = price_for(_runpod_config(price_hour=None).providers[0])
    assert pod_unknown["price_hour"] is None  # provider bao, Kite khong tu lay


# ------------------------------------------------------------------ worker token
def test_new_token_is_long_and_digest_matches_sha256():
    token = new_worker_token()
    assert len(token) >= MIN_TOKEN_LENGTH >= 24
    assert token_digest(token) == hashlib.sha256(token.encode()).hexdigest()
    assert verify_worker_token(token, token_digest(token)) is True
    assert verify_worker_token(token + "x", token_digest(token)) is False
    assert verify_worker_token(None, token_digest(token)) is False
    assert token_file_name("kaggle-han") == "worker_token_kaggle-han"


def test_token_digest_only_is_stored_never_plaintext(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    token = new_worker_token()
    digest = store.set_token_digest("kaggle-han", token, now=NOW)
    assert digest == token_digest(token)
    assert store.verify_stored_token("kaggle-han", token) is True
    assert store.verify_stored_token("kaggle-han", "sai-token-du-dai-123456") is False
    assert store.verify_stored_token("khong-co", token) is False
    raw = sqlite3.connect(tmp_path / "workers.sqlite3").execute(
        "SELECT token_digest FROM worker_tokens").fetchone()[0]
    assert raw == digest and token not in raw
    # Grep toan bo file DB: plaintext khong nam dau trong do.
    assert token.encode() not in (tmp_path / "workers.sqlite3").read_bytes()
    with pytest.raises(WorkersStoreError, match="it nhat 24"):
        store.set_token_digest("kaggle-han", "ngan", now=NOW)
    with pytest.raises(WorkersStoreError, match="chua co trong mirror"):
        store.set_token_digest("chua-sync", token, now=NOW)
    store.close()


def test_rotating_a_token_invalidates_the_old_one(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    store.sync_from_config(_kaggle_config(tmp_path), now=NOW)
    first = new_worker_token()
    store.set_token_digest("kaggle-han", first, now=NOW)
    assert store.verify_stored_token("kaggle-han", first) is True
    second = new_worker_token()
    assert second != first
    store.set_token_digest("kaggle-han", second, now=NOW + 60)
    assert store.verify_stored_token("kaggle-han", second) is True
    assert store.verify_stored_token("kaggle-han", first) is False  # token cu het hieu luc
    created_at, rotated_at = sqlite3.connect(tmp_path / "workers.sqlite3").execute(
        "SELECT created_at, rotated_at FROM worker_tokens WHERE worker_id='kaggle-han'").fetchone()
    assert created_at == NOW and rotated_at == NOW + 60
    # Ca hai plaintext deu khong nam trong file DB (chi digest).
    blob = (tmp_path / "workers.sqlite3").read_bytes()
    assert first.encode() not in blob and second.encode() not in blob
    store.close()


# ------------------------------------------------------------------ CLIProxyAPI sidecar
def test_sidecar_defaults_are_pinned_v8_on_8317(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    sidecar = store.get_sidecar_status()
    assert sidecar["config_version"] == CLIPROXY_CONFIG_VERSION == 8
    assert sidecar["port"] == CLIPROXY_DEFAULT_PORT == 8317
    assert sidecar["base_url"] == CLIPROXY_DEFAULT_BASE_URL
    assert sidecar["pinned_release"] is None and sidecar["binary_sha256"] is None
    assert sidecar["running"] is False and sidecar["meta_email"] is None
    assert sidecar["models"] == ["muse-spark-1.3", "muse-wonder-1.0"]
    assert sidecar["upstream"] == CLIPROXY_UPSTREAM == "router-for-me/CLIProxyAPI"
    store.close()


def test_sidecar_pinned_release_and_hash_must_be_real(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    with pytest.raises(WorkersStoreError):
        store.record_sidecar_pinned("", "a" * 64, now=NOW)
    with pytest.raises(WorkersStoreError):
        store.record_sidecar_pinned("v1.0.0", "khong-phai-sha256", now=NOW)
    pinned = store.record_sidecar_pinned("v1.2.3", "B" * 64, now=NOW)
    assert pinned["pinned_release"] == "v1.2.3"
    assert pinned["binary_sha256"] == "b" * 64  # chuan hoa chu thuong
    assert store.record_sidecar_status(running=True, now=NOW)["running"] is True
    assert store.get_sidecar_status()["last_checked"] == NOW
    store.close()


def test_meta_email_only_from_token_never_typed_by_hand(tmp_path):
    store = WorkersStore(tmp_path / "workers.sqlite3")
    with pytest.raises(WorkersStoreError, match='source="token"'):
        store.set_meta_email("han@example.com", source="manual", now=NOW)
    with pytest.raises(WorkersStoreError):
        store.set_meta_email("khong-phai-email", source="token", now=NOW)
    ok = store.set_meta_email("han@example.com", source="token", now=NOW)
    assert ok["meta_email"] == "han@example.com" and ok["email_source"] == "token"
    store.close()
