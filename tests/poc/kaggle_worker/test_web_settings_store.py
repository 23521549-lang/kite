"""Settings-page state: account, notifications, limits & cost, backup/rollback.

All state is real (a SQLite web store and a real config file in tmp_path),
all secrets are test-only values that never leave the tmp folder.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat

import pytest

pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")
pytest.importorskip("cryptography")
pytest.importorskip("yaml")

from poc.kaggle_worker.config import ConfigError, load_config  # noqa: E402
from poc.kaggle_worker.relay import RelaySpec, SpendLedger  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web import settings_store as ss  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXP"
PASSWORD = "correct horse battery staple"
NOW = 1_795_400_000.0
NTFY_URL = "https://ntfy.sh/kite-test-topic-abcdef"


def _relay_provider(tmp_path: Path) -> dict:
    return {
        "id": "relay-openai", "adapter": "relay", "enabled": True, "model": "gpt-x",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {"api_key": f"file:{tmp_path / 'secrets' / 'api_key_relay-openai'}"},
        "relay": {"kind": "openai", "base_url": "https://api.example.com/v1", "upstream": {},
                  "price": {"input": 1, "output": 2},
                  "caps": {"daily_usd": 5, "monthly_usd": 50}},
    }


@pytest.fixture()
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    raw["providers"].append(_relay_provider(tmp_path))
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    (tmp_path / "secrets" / "api_key_relay-openai").write_text("sk-test-only\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: NOW)
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    user_id = store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    return {"path": tmp_path, "config": config_path, "store": store,
            "sealer": sealer, "user_id": user_id}


def _user(site):
    return site["store"].user(site["user_id"])


def _code(site, offset=0):
    return sec.totp_code(SECRET, int(NOW // 30) + offset)


# ------------------------------------------------------------------ account
def test_set_password_rejects_weak_and_stores_argon2(site):
    with pytest.raises(ss.SettingsError):
        ss.set_password(site["store"], site["user_id"], "short")
    assert sec.verify_password(_user(site).password_hash, PASSWORD)
    ss.set_password(site["store"], site["user_id"], "a brand new password phrase", now=NOW)
    assert sec.verify_password(_user(site).password_hash, "a brand new password phrase")
    assert not sec.verify_password(_user(site).password_hash, PASSWORD)


def test_totp_rotation_needs_the_pending_code_and_retires_old_recovery_codes(site):
    store, sealer, uid = site["store"], site["sealer"], site["user_id"]
    old_codes = ss.regenerate_recovery_codes(store, uid)
    assert len(old_codes) == 10 and store.recovery_codes_left(uid) == 10
    secret, uri = ss.begin_totp_rotation(store, uid, sealer, "han")
    assert uri.startswith("otpauth://totp/Kite:han?secret=") and secret not in _user(site).totp_pending
    assert sealer.unseal(_user(site).totp_pending) == secret
    assert sec.verify_totp(sealer.unseal(_user(site).totp_secret), _code(site), now=NOW) is not None
    assert ss.confirm_totp_rotation(store, uid, sealer, "000000", now=NOW) is None
    assert _user(site).totp_pending is not None  # a wrong code changes nothing
    fresh = ss.confirm_totp_rotation(
        store, uid, sealer, sec.totp_code(secret, int(NOW // 30)), now=NOW)
    assert fresh is not None and len(fresh) == 10
    assert sealer.unseal(_user(site).totp_secret) == secret
    assert _user(site).totp_pending is None
    # Single-use: the confirmed code's counter is recorded, so presenting
    # the same code again is refused (it was already spent).
    assert _user(site).totp_last == int(NOW // 30)
    assert sec.verify_totp(secret, sec.totp_code(secret, int(NOW // 30)),
                           now=NOW, last_counter=_user(site).totp_last) is None
    assert store.recovery_codes_left(uid) == 10
    assert ss.use_recovery_code(store, uid, fresh[0]) is True
    assert ss.use_recovery_code(store, uid, fresh[0]) is False  # spent once
    assert ss.use_recovery_code(store, uid, old_codes[0]) is False  # retired with the old key
    assert store.recovery_codes_left(uid) == 9


def test_promote_totp_pending_is_compare_and_swap(site):
    """promote_totp_pending only promotes the exact pending value the caller
    verified: after a cancel clears the slot (or a fresh begin replaces it)
    the stale promotion loses and the live key is untouched."""
    store, sealer, uid = site["store"], site["sealer"], site["user_id"]
    secret, _uri = ss.begin_totp_rotation(store, uid, sealer, "han")
    pending_sealed = _user(site).totp_pending
    store.update_user(uid, totp_pending=None)  # a cancel landed first
    assert store.promote_totp_pending(uid, pending_sealed, int(NOW // 30)) is False
    assert sealer.unseal(_user(site).totp_secret) == SECRET
    secret2, _uri = ss.begin_totp_rotation(store, uid, sealer, "han")
    assert store.promote_totp_pending(uid, pending_sealed, int(NOW // 30)) is False  # stale value
    assert sealer.unseal(_user(site).totp_secret) == SECRET
    assert store.promote_totp_pending(uid, _user(site).totp_pending, int(NOW // 30)) is True
    assert sealer.unseal(_user(site).totp_secret) == secret2
    assert _user(site).totp_pending is None and _user(site).totp_last == int(NOW // 30)


def test_recovery_regeneration_keeps_only_the_acting_session(site):
    """r6-review 2.2 at the store: regenerating recovery codes revokes
    every session except the acting one; with no acting session (the
    CLI/store path) all sessions are revoked."""
    store, uid = site["store"], site["user_id"]
    for sid in ("sid-a", "sid-b", "sid-c"):
        store.add_session(sid, uid, f"csrf-{sid}", "127.0.0.1", "test")
    codes = ss.regenerate_recovery_codes(store, uid, keep_session="sid-b")
    assert len(codes) == 10 and store.recovery_codes_left(uid) == 10
    assert store.session("sid-b") is not None
    assert store.session("sid-a") is None and store.session("sid-c") is None
    ss.regenerate_recovery_codes(store, uid)
    assert store.session("sid-b") is None and store.list_sessions(uid) == []


def test_totp_rotation_confirm_keeps_only_the_acting_session(site):
    """Confirming a TOTP rotation revokes sessions opened under the old
    key except the acting one; a wrong code revokes nothing; confirming
    with no acting session revokes all."""
    store, sealer, uid = site["store"], site["sealer"], site["user_id"]
    for sid in ("sid-a", "sid-b"):
        store.add_session(sid, uid, f"csrf-{sid}", "127.0.0.1", "test")
    secret, _uri = ss.begin_totp_rotation(store, uid, sealer, "han")
    assert ss.confirm_totp_rotation(store, uid, sealer, "000000", now=NOW,
                                    keep_session="sid-b") is None
    assert store.session("sid-a") is not None and store.session("sid-b") is not None
    fresh = ss.confirm_totp_rotation(store, uid, sealer, sec.totp_code(secret, int(NOW // 30)),
                                     now=NOW, keep_session="sid-b")
    assert fresh is not None and len(fresh) == 10
    assert store.session("sid-a") is None and store.session("sid-b") is not None
    secret2, _uri = ss.begin_totp_rotation(store, uid, sealer, "han")
    fresh2 = ss.confirm_totp_rotation(store, uid, sealer,
                                      sec.totp_code(secret2, int(NOW // 30) + 1), now=NOW + 30)
    assert fresh2 is not None and len(fresh2) == 10
    assert store.list_sessions(uid) == []


def test_lockout_decays_after_expiry_and_clears_on_success(site):
    store, uid = site["store"], site["user_id"]
    assert ss.register_failure(store, _user(site), now=NOW) is False
    assert _user(site).failed == 1 and _user(site).locked_until == 0.0
    store.update_user(uid, failed=4)
    assert ss.register_failure(store, _user(site), now=NOW) is True
    assert _user(site).failed == 5 and _user(site).locked_until == NOW + 900
    assert ss.is_locked(_user(site), NOW + 60) is True
    # The lock has expired: the next failure counts from zero again, not 5.
    assert ss.register_failure(store, _user(site), now=NOW + 901) is False
    assert _user(site).failed == 1 and _user(site).locked_until == 0.0
    ss.clear_failures(store, uid)
    assert _user(site).failed == 0 and not ss.is_locked(_user(site), NOW + 901)


def test_account_summary_shows_no_secret_material(site):
    summary = ss.account_summary(site["store"], site["user_id"])
    assert summary == {"username": "han", "totp_enabled": True, "totp_rotation_pending": False,
                       "failed_attempts": 0, "locked_until": 0.0, "recovery_codes_left": 0}
    blob = json.dumps(summary)
    assert SECRET not in blob and PASSWORD not in blob
    assert "password_hash" not in summary and "totp_secret" not in summary
    with pytest.raises(ss.SettingsError):
        ss.account_summary(site["store"], 9999)


# ------------------------------------------------------------------ notifications
def test_notify_enable_disable_and_reenable_without_retyping(site):
    config_path, secrets = site["config"], site["path"] / "secrets"
    with pytest.raises(ValueError):
        ss.set_notify(config_path, secrets, enabled=True, url="not a url")
    assert load_config(config_path).notify.ntfy is None  # a bad URL changes nothing
    with pytest.raises(ss.SettingsError):
        ss.set_notify(config_path, secrets, enabled=True)  # nothing stored yet
    out = ss.set_notify(config_path, secrets, enabled=True, url=NTFY_URL,
                        near_cap_pct=90, sealer=site["sealer"])
    assert out["enabled"] is True and out["near_cap_pct"] == 90
    assert Path(out["backup"]).is_file()
    config = load_config(config_path)
    assert config.notify.ntfy == f"file:{secrets / 'ntfy_url'}"
    assert config.notify.near_cap_pct == 90
    assert ss.notify_status(config) == {"enabled": True, "near_cap_pct": 90}
    secret_file = secrets / "ntfy_url"
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600
    assert site["sealer"].unseal(secret_file.read_text().strip()[len("kite-sealed:v1:"):]) == NTFY_URL
    assert NTFY_URL not in json.dumps(ss.notify_status(config))
    ss.set_notify(config_path, secrets, enabled=False, sealer=site["sealer"])
    assert load_config(config_path).notify.ntfy is None
    assert ss.notify_status(load_config(config_path))["enabled"] is False
    ss.set_notify(config_path, secrets, enabled=True, sealer=site["sealer"])  # stored URL reused
    assert load_config(config_path).notify.ntfy == f"file:{secrets / 'ntfy_url'}"
    # near_cap_pct = 0 saves end to end (U10 vòng 3 phán xử: 0 is valid —
    # "warn as soon as any spend happens" — and config._validate_notify now
    # uses the same inclusive 0..100 range as the router and this store;
    # the old split, where 0 passed the store but died at config save, was
    # the e2e 400). The save keeps ntfy on and stores the 0 threshold.
    out = ss.set_notify(config_path, secrets, enabled=True, near_cap_pct=0)
    assert out["near_cap_pct"] == 0
    assert load_config(config_path).notify.ntfy == f"file:{secrets / 'ntfy_url'}"
    assert load_config(config_path).notify.near_cap_pct == 0
    with pytest.raises(ss.SettingsError):
        ss.set_notify(config_path, secrets, enabled=True, near_cap_pct=101)


# ------------------------------------------------------------------ limits & cost
def test_notify_disable_keeps_threshold_and_ignores_url_while_off(site):
    """Disabling removes only the ntfy reference: a custom near_cap_pct
    survives turning notifications off and back on (it used to be lost
    silently with the whole ``notify`` section, resetting to 80). A URL
    given while disabling is ignored and no secret file is written. The
    secret file itself stays, so re-enabling needs no retyped URL. A
    ``notify`` section with nothing custom left in it goes away entirely."""
    config_path, secrets = site["config"], site["path"] / "secrets"
    out = ss.set_notify(config_path, secrets, enabled=False, url=NTFY_URL,
                        sealer=site["sealer"])
    assert out == {"enabled": False, "near_cap_pct": 80, "backup": out["backup"]}
    assert not (secrets / "ntfy_url").exists()
    assert "notify" not in json.loads(config_path.read_text())  # nothing custom: no section
    assert load_config(config_path).notify.near_cap_pct == 80
    ss.set_notify(config_path, secrets, enabled=True, url=NTFY_URL,
                  near_cap_pct=90, sealer=site["sealer"])
    assert load_config(config_path).notify.near_cap_pct == 90
    out = ss.set_notify(config_path, secrets, enabled=False, sealer=site["sealer"])
    assert out["enabled"] is False and out["near_cap_pct"] == 90  # kept, not reset to 80
    assert json.loads(config_path.read_text())["notify"] == {"near_cap_pct": 90}
    assert load_config(config_path).notify.ntfy is None
    assert ss.notify_status(load_config(config_path)) == {"enabled": False, "near_cap_pct": 90}
    ss.set_notify(config_path, secrets, enabled=True, sealer=site["sealer"])  # stored URL reused
    assert load_config(config_path).notify.near_cap_pct == 90  # still 90 after re-enable


def test_notify_never_touches_system_limits_file(site):
    """The system-wide ``warn_pct`` (settings-limits.json, owned by the
    router) and ``notify.near_cap_pct`` (config.yaml, owned here) are two
    independent numbers: changing one never rewrites the other's file."""
    config_path, secrets = site["config"], site["path"] / "secrets"
    limits_file = site["path"] / "settings-limits.json"
    limits_file.write_text(json.dumps({"daily_usd": 10, "monthly_usd": 150,
                                       "kaggle_quota_hours": 30, "warn_pct": 60}))
    before = limits_file.read_bytes()
    ss.set_notify(config_path, secrets, enabled=True, url=NTFY_URL,
                  near_cap_pct=90, sealer=site["sealer"])
    ss.set_notify(config_path, secrets, enabled=False, sealer=site["sealer"])
    assert limits_file.read_bytes() == before  # warn_pct still 60, file untouched
    assert json.loads(before)["warn_pct"] == 60
    assert load_config(config_path).notify.near_cap_pct == 90  # and the two differ


def test_set_limits_rejects_null_quota_and_quota_without_launch(site):
    """Router standard: a null Kaggle quota is a 400, not gpu_seconds=0;
    only a pull worker with a launch (one that runs on Kaggle) takes a
    quota — a relay worker or a launch-less pull worker is refused."""
    config_path = site["config"]
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=None)
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=None, provider_id="kaggle-han")
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=10, provider_id="relay-openai")
    raw = json.loads(config_path.read_text())
    (site["path"] / "secrets" / "worker_token_kaggle-no-launch").write_text("w" * 32 + "\n")
    raw["providers"].append({
        "id": "kaggle-no-launch", "adapter": "pull", "enabled": True,
        "model": "qwen3.6", "capabilities": ["coding"],
        "quota": {"gpu_seconds": 108000, "concurrency": 1},
        "secrets": {"worker_token":
                    f"file:{site['path'] / 'secrets' / 'worker_token_kaggle-no-launch'}"}})
    config_path.write_text(json.dumps(raw))
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=10, provider_id="kaggle-no-launch")
    # Bulk: the launch-less pull worker is skipped, the launched one is set.
    out = ss.set_limits(config_path, kaggle_quota_hours=20)
    assert out["changed"]["kaggle_quota_hours"] == {"kaggle-han": 20}
    assert "kaggle-no-launch" not in ss.limits_view(load_config(config_path))["kaggle_quota_hours"]
    assert load_config(config_path).providers[0].quota_gpu_seconds == 20 * 3600


def test_set_limits_writes_config_and_is_idempotent(site):
    config_path = site["config"]
    out = ss.set_limits(config_path, daily_cap_usd=2.5, monthly_cap_usd=40,
                        kaggle_quota_hours=20)
    assert out["changed"]["relay_caps"] == {"relay-openai": {"daily_usd": 2.5, "monthly_usd": 40}}
    assert out["changed"]["kaggle_quota_hours"] == {"kaggle-han": 20}
    view = ss.limits_view(load_config(config_path))
    assert view == {"relay_caps": {"relay-openai": {"daily_usd": 2.5, "monthly_usd": 40}},
                    "kaggle_quota_hours": {"kaggle-han": 20.0}}
    before = config_path.read_bytes()
    ss.set_limits(config_path, daily_cap_usd=2.5, monthly_cap_usd=40, kaggle_quota_hours=20)
    assert config_path.read_bytes() == before  # same values: byte-identical file
    ss.set_limits(config_path, daily_cap_usd=None)  # None removes the cap
    assert ss.limits_view(load_config(config_path))["relay_caps"]["relay-openai"]["daily_usd"] is None
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, daily_cap_usd=-1)
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=200)
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, daily_cap_usd=1, provider_id="no-such-worker")
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, daily_cap_usd=1, provider_id="kaggle-han")  # pull, not relay
    with pytest.raises(ss.SettingsError):
        ss.set_limits(config_path, kaggle_quota_hours=10, provider_id="relay-openai")
    assert load_config(config_path) is not None  # invalid attempts left a valid config


def test_reserve_enforces_the_saved_caps(site):
    ss.set_limits(site["config"], daily_cap_usd=2.5, monthly_cap_usd=40)
    view = ss.limits_view(load_config(site["config"]))
    caps = view["relay_caps"]["relay-openai"]
    spec = RelaySpec(worker_id="relay-openai", kind="openai", base_url="https://api.example.com/v1",
                     api_key=None, models=("gpt-x",), daily_cap=caps["daily_usd"],
                     monthly_cap=caps["monthly_usd"])
    ledger = SpendLedger(clock=lambda: NOW)
    assert ss.reserve_for_estimate(ledger, spec, 2.0, now=NOW) is not None
    assert ss.reserve_for_estimate(ledger, spec, 1.0, now=NOW) is None  # 2.0 held + 1.0 > 2.5
    ledger.release("r1")
    assert ss.reserve_for_estimate(ledger, spec, 2.5, now=NOW) is not None  # exactly at the cap


# ------------------------------------------------------------------ backup & rollback
def test_snapshot_is_redacted_and_rollback_restores_the_backup(site):
    config_path = site["config"]
    original = config_path.read_bytes()
    ss.set_limits(config_path, daily_cap_usd=2.5, monthly_cap_usd=40)
    assert config_path.read_bytes() != original
    backups = ss.list_backups(config_path)
    assert len(backups) >= 1 and backups[0].read_bytes() == original
    snapshot = ss.snapshot_config(config_path, site["path"] / "snapshots", now=NOW)
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o600
    payload = json.loads(snapshot.read_text())
    assert payload["source_sha256"] == hashlib.sha256(config_path.read_bytes()).hexdigest()
    assert payload["config"]["providers"][1]["secrets"] == {"api_key": "<reference-redacted>"}
    assert "sk-test-only" not in snapshot.read_text() and "w" * 32 not in snapshot.read_text()
    restored = ss.rollback_config(config_path, backups[0])
    assert Path(restored).is_file()
    # The backup's content is restored; the bytes differ only because _save
    # rewrites JSON pretty-printed while the fixture wrote it compact.
    assert json.loads(config_path.read_text()) == json.loads(original)
    with pytest.raises(ss.SettingsError):
        ss.rollback_config(config_path, site["path"] / "elsewhere.json")
    with pytest.raises(ss.SettingsError):
        ss.rollback_config(config_path, site["path"] / "config.json.bak-20990102-000000")
    damaged = site["path"] / "config.json.bak-20990101-000000"
    damaged.write_text("{not valid json")
    with pytest.raises(Exception):
        ss.rollback_config(config_path, damaged)
    assert json.loads(config_path.read_text()) == json.loads(original)  # damaged backup never overwrites
    invalid = site["path"] / "config.json.bak-20990102-000000"
    invalid.write_text(json.dumps({"schema_version": 2}))
    with pytest.raises(ConfigError):
        ss.rollback_config(config_path, invalid)
    assert json.loads(config_path.read_text()) == json.loads(original)
