"""Security S9 (Pha 4, vòng 3): secrets at rest.

Attack tests for the S9 scope: ``secrets/`` 0700 / files 0600 with atomic
writes that never write through a planted symlink temp, ``config.yaml``
holding only ``env:``/``file:`` references (no secret smuggled in a URL
query, a public URL's userinfo, alias params or an endpoint), config
backups at 0600 and never leaking through the backup/export APIs, the
``web_key`` Sealer (AES-256-GCM nonce never reused, any tamper refused at
every reading layer), no canary secret in log/audit/journal/doctor output,
config temp files never left loose, and symlinks inside ``secrets/``
refused or resolved safely. Also re-checks S2's light hole #3
(``resolve_secret`` must tighten a loose secret file on read).

Every secret below is a canary invented by this file, never a real one.
"""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import tarfile

import pytest

from poc.kaggle_worker import journal as journal_mod
from poc.kaggle_worker import stack
from poc.kaggle_worker.browser import Vault
from poc.kaggle_worker.config import ConfigError, resolve_secret, validate_config
from poc.kaggle_worker.gateway import issue_sandbox_client_token
from poc.kaggle_worker.web import security as sec
from poc.kaggle_worker.web import workers as wk
from tests.poc.kaggle_worker.test_launcher import raw_config

CANARY = "CANARY-S9-7f3a91c2-do-not-leak"
MARKER = "outside-marker-do-not-touch"


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _plant_symlink_temp(path, target) -> None:
    """A planted ``<name>.tmp`` symlink pointing at ``target`` (0644, marker)."""
    target.write_text(MARKER + "\n", encoding="utf-8")
    os.chmod(target, 0o644)
    temp = path.with_name(path.name + ".tmp")
    temp.unlink(missing_ok=True)
    temp.symlink_to(target)


def _assert_target_untouched(target) -> None:
    assert target.read_text(encoding="utf-8") == MARKER + "\n"
    assert _mode(target) == 0o644
    assert CANARY not in target.read_text(encoding="utf-8")


def _scan_tree_for_canary(root) -> list[str]:
    hits = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            if CANARY.encode() in path.read_bytes():
                hits.append(str(path.relative_to(root)))
    return hits


def _write_config(tmp_path, raw=None):
    raw = raw_config(tmp_path) if raw is None else raw
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    return config_path, raw


# ------------------------------------------------------------------ write_secret / read_secret
def test_write_secret_temp_symlink_never_writes_through(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    target = tmp_path / "outside.txt"
    secret = secrets / "api_key_w1"
    _plant_symlink_temp(secret, target)
    wk.write_secret(secret, CANARY)
    _assert_target_untouched(target)
    assert not secret.is_symlink() and _mode(secret) == 0o600 and _mode(secrets) == 0o700
    assert wk.read_secret(secret) == CANARY


def test_write_secret_sealed_temp_symlink_never_writes_through(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    sealer = sec.Sealer(secrets / "web_key")
    target = tmp_path / "outside.txt"
    secret = secrets / "api_key_w1"
    _plant_symlink_temp(secret, target)
    wk.write_secret(secret, CANARY, sealer=sealer)
    _assert_target_untouched(target)
    assert CANARY not in secret.read_text(encoding="utf-8")  # sealed at rest
    assert wk.read_secret(secret, sealer) == CANARY


def test_write_secret_secret_path_symlink_replaced_not_followed(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text(MARKER + "\n", encoding="utf-8")
    os.chmod(target, 0o644)
    secret = secrets / "api_key_w1"
    secret.symlink_to(target)
    wk.write_secret(secret, CANARY)
    _assert_target_untouched(target)
    assert not secret.is_symlink() and _mode(secret) == 0o600
    assert wk.read_secret(secret) == CANARY


def test_write_secret_secrets_dir_symlink_refused(tmp_path):
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    os.chmod(outside, 0o755)
    (tmp_path / "secrets").symlink_to(outside, target_is_directory=True)
    with pytest.raises((ConfigError, OSError)):
        wk.write_secret(tmp_path / "secrets" / "api_key_w1", CANARY)
    assert _mode(outside) == 0o755  # never chmodded through the link
    assert list(outside.iterdir()) == []  # nothing written into the target dir


def test_write_secret_temp_is_0600_during_write_and_none_left_after(tmp_path, monkeypatch):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    secret = secrets / "api_key_w1"
    seen = {}
    real_replace = os.replace

    def spy_replace(src, dst):
        seen["mode"] = _mode(src)
        return real_replace(src, dst)

    monkeypatch.setattr(wk.os, "replace", spy_replace)
    wk.write_secret(secret, CANARY)
    assert seen["mode"] == 0o600
    assert [p.name for p in secrets.iterdir() if p.name.endswith(".tmp")] == []

    def boom_replace(src, dst):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(wk.os, "replace", boom_replace)
    with pytest.raises(OSError):
        wk.write_secret(secret, CANARY + "-2")
    leftovers = [p for p in secrets.iterdir() if p.name != secret.name]
    for leftover in leftovers:  # a temp left by a crash is never loose
        assert _mode(leftover) == 0o600
    assert _mode(secrets) == 0o700


def test_read_secret_symlink_refused_and_target_not_migrated(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    sealer = sec.Sealer(secrets / "web_key")
    target = tmp_path / "outside.txt"
    target.write_text(CANARY + "\n", encoding="utf-8")
    secret = secrets / "api_key_w1"
    secret.symlink_to(target)
    with pytest.raises(ConfigError):
        wk.read_secret(secret)
    with pytest.raises(ConfigError):  # the sealed-migration rewrite must not hit the target
        wk.read_secret(secret, sealer)
    assert target.read_text(encoding="utf-8") == CANARY + "\n"


def test_read_secret_tampered_sealed_file_refused_cleanly(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    sealer = sec.Sealer(secrets / "web_key")
    secret = secrets / "api_key_w1"
    wk.write_secret(secret, CANARY, sealer=sealer)
    blob = secret.read_text(encoding="utf-8").strip()[len(wk.SEALED_PREFIX):]
    raw = bytearray(base64.b64decode(blob))
    raw[-1] ^= 0x01
    secret.write_text(wk.SEALED_PREFIX + base64.b64encode(bytes(raw)).decode() + "\n",
                      encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        wk.read_secret(secret, sealer)
    assert CANARY not in str(caught.value)


# ------------------------------------------------------------------ resolve_secret
def test_resolve_secret_symlink_in_secrets_to_outside_refused(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    outside = tmp_path / "ssh-key-like.txt"
    outside.write_text(CANARY + "\n", encoding="utf-8")
    link = secrets / "api_key_w1"
    link.symlink_to(outside)
    with pytest.raises(ConfigError):
        resolve_secret(f"file:{link}")
    # control: a link that stays inside the same secrets folder resolves
    real = secrets / "real_key"
    real.write_text(CANARY + "\n", encoding="utf-8")
    inner = secrets / "alias_key"
    inner.symlink_to(real)
    assert resolve_secret(f"file:{inner}") == CANARY


def test_resolve_secret_tightens_loose_file_on_read(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    loose = secrets / "api_key_w1"
    loose.write_text(CANARY + "\n", encoding="utf-8")
    os.chmod(loose, 0o644)
    assert resolve_secret(f"file:{loose}") == CANARY
    assert _mode(loose) == 0o600  # S2 light hole #3, closed
    outside = tmp_path / "hand-placed-key"
    outside.write_text(CANARY + "\n", encoding="utf-8")
    os.chmod(outside, 0o640)
    assert resolve_secret(f"file:{outside}") == CANARY
    assert _mode(outside) == 0o600


def test_resolve_secret_sealed_with_symlinked_web_key_refused(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    sealer = sec.Sealer(secrets / "web_key")
    secret = secrets / "api_key_w1"
    wk.write_secret(secret, CANARY, sealer=sealer)
    real_key = (secrets / "web_key").read_bytes()
    (secrets / "web_key").unlink()
    attacker_key = tmp_path / "attacker-web-key"
    attacker_key.write_bytes(real_key)
    os.chmod(attacker_key, 0o644)
    (secrets / "web_key").symlink_to(attacker_key)
    with pytest.raises(ConfigError):
        resolve_secret(f"file:{secret}")
    assert _mode(attacker_key) == 0o644  # never tightened through the link


# ------------------------------------------------------------------ Sealer / Vault crypto
def test_sealer_nonce_never_reused(tmp_path):
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    blobs = [sealer.seal(CANARY) for _ in range(300)]
    assert len(set(blobs)) == 300
    nonces = {base64.b64decode(b)[:12] for b in blobs}
    assert len(nonces) == 300
    assert all(sealer.unseal(b) == CANARY for b in blobs[:5])


def test_sealer_any_tamper_refused(tmp_path):
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    blob = sealer.seal(CANARY)
    raw = base64.b64decode(blob)
    variants = []
    for index in (0, 5, 12, len(raw) - 1):  # nonce byte, nonce byte, first ct byte, tag byte
        mutated = bytearray(raw)
        mutated[index] ^= 0x01
        variants.append(base64.b64encode(bytes(mutated)).decode())
    variants.append(base64.b64encode(raw[:20]).decode())  # truncated
    variants.append("!!!not-base64!!!")
    variants.append("")
    for variant in variants:
        with pytest.raises(Exception) as caught:  # noqa: B017 — any refusal is a refusal
            sealer.unseal(variant)
        assert CANARY not in str(caught.value)
    other = sec.Sealer(tmp_path / "other" / "web_key")
    with pytest.raises(Exception):  # noqa: B017
        other.unseal(blob)


def test_seal_with_passphrase_tamper_and_wrong_passphrase_refused():
    blobs = {sec.seal_with_passphrase(CANARY, "correct horse battery") for _ in range(50)}
    assert len(blobs) == 50  # fresh salt+nonce every time
    blob = blobs.pop()
    assert sec.unseal_with_passphrase(blob, "correct horse battery") == CANARY
    raw = bytearray(base64.b64decode(blob))
    raw[-1] ^= 0x01
    with pytest.raises(ValueError):
        sec.unseal_with_passphrase(base64.b64encode(bytes(raw)).decode(), "correct horse battery")
    with pytest.raises(ValueError):
        sec.unseal_with_passphrase(blob, "wrong passphrase")


def test_sealer_symlinked_key_file_refused(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    attacker_key = tmp_path / "attacker-web-key"
    attacker_key.write_text(base64.b64encode(b"A" * 32).decode() + "\n", encoding="ascii")
    os.chmod(attacker_key, 0o644)
    (secrets / "web_key").symlink_to(attacker_key)
    sealer = sec.Sealer(secrets / "web_key")
    with pytest.raises(RuntimeError):
        sealer.seal(CANARY)
    assert _mode(attacker_key) == 0o644  # not chmodded through the link


def test_sealer_damaged_key_file_fails_closed(tmp_path):
    key_file = tmp_path / "secrets" / "web_key"
    key_file.parent.mkdir(parents=True)
    key_file.write_text("garbage-not-a-key\n", encoding="ascii")
    with pytest.raises(RuntimeError):
        sec.Sealer(key_file).seal(CANARY)
    assert key_file.read_text(encoding="ascii") == "garbage-not-a-key\n"  # never silently replaced


def test_sealer_first_key_creation_race_uses_the_winning_key(tmp_path, monkeypatch):
    key_file = tmp_path / "secrets" / "web_key"
    winner = base64.b64encode(b"W" * 32).decode() + "\n"
    real_open = os.open
    state = {"raced": False}

    def racing_open(path, flags, mode=0o777, **kwargs):
        if str(path) == str(key_file) and flags & os.O_EXCL and not state["raced"]:
            state["raced"] = True
            key_file.parent.mkdir(parents=True, exist_ok=True)
            fd = real_open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.write(fd, winner.encode("ascii"))
            os.close(fd)
            raise FileExistsError(path)
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(sec.os, "open", racing_open)
    sealer = sec.Sealer(key_file)
    blob = sealer.seal(CANARY)  # must adopt the winner's key, not crash
    assert sealer.unseal(blob) == CANARY
    assert key_file.read_text(encoding="ascii") == winner


def test_vault_symlinked_key_never_used(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    data_file = tmp_path / "browser" / "kaggle.bin"
    vault = Vault(secrets / "browser_key", data_file)
    assert vault.save({"cookies": [{"name": "x", "value": CANARY}]}) is True
    real_key = (secrets / "browser_key").read_bytes()
    (secrets / "browser_key").unlink()
    outside_key = tmp_path / "outside-browser-key"
    outside_key.write_bytes(real_key)
    os.chmod(outside_key, 0o644)
    (secrets / "browser_key").symlink_to(outside_key)
    assert vault.load() is None  # the outside key must not open the saved session
    assert vault.save({"cookies": []}) is True  # a fresh key replaces the link
    assert not (secrets / "browser_key").is_symlink()
    assert _mode(outside_key) == 0o644
    assert vault.load() == {"cookies": []}


def test_browser_write_private_temp_symlink_never_writes_through(tmp_path):
    from poc.kaggle_worker.browser import _write_private

    target = tmp_path / "outside.bin"
    data_file = tmp_path / "browser" / "kaggle.bin"
    data_file.parent.mkdir(parents=True)
    _plant_symlink_temp(data_file, target)
    _write_private(data_file, CANARY.encode())
    _assert_target_untouched(target)
    assert _mode(data_file) == 0o600


# ------------------------------------------------------------------ config writers
def test_workers_save_config_backup_and_temp_0600(tmp_path, monkeypatch):
    config_path, raw = _write_config(tmp_path)
    os.chmod(config_path, 0o644)
    old_bytes = config_path.read_bytes()
    seen = {}
    real_replace = os.replace

    def spy_replace(src, dst):
        seen[str(dst)] = _mode(src)
        return real_replace(src, dst)

    monkeypatch.setattr(wk.os, "replace", spy_replace)
    raw["gateway"] = {"public_url": "https://example.test"}
    backup = wk._save(config_path, raw)
    assert _mode(config_path) == 0o600
    assert _mode(backup) == 0o600
    assert backup.read_bytes() == old_bytes
    assert seen and all(mode == 0o600 for mode in seen.values())  # temp never loose
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []


def test_workers_save_temp_symlink_never_writes_through(tmp_path):
    config_path, raw = _write_config(tmp_path)
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(config_path, target)
    raw["gateway"] = {"public_url": "https://example.test"}
    wk._save(config_path, raw)
    _assert_target_untouched(target)
    assert _mode(config_path) == 0o600
    assert json.loads(config_path.read_text(encoding="utf-8"))["gateway"]["public_url"] \
        == "https://example.test"


def test_cli_save_config_atomic_0600_backup_0600_temp_symlink_safe(tmp_path):
    from poc.kaggle_worker import cli

    config_path, raw = _write_config(tmp_path)
    os.chmod(config_path, 0o644)
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(config_path, target)
    raw["gateway"] = {"public_url": "https://example.test"}
    backup = cli._save_config(config_path, raw)
    _assert_target_untouched(target)
    assert _mode(config_path) == 0o600 and _mode(backup) == 0o600
    # microsecond suffix: two saves in one second keep two distinct backups
    assert backup.name.rsplit("-", 1)[-1].isdigit() and len(backup.name.rsplit("-", 1)[-1]) == 6
    backup2 = cli._save_config(config_path, raw)
    assert backup2 != backup and backup.exists() and backup2.exists()


def test_cli_worker_add_writes_config_0600_and_backup_0600(tmp_path):
    import argparse

    from poc.kaggle_worker import cli

    config_path, _raw = _write_config(tmp_path)
    os.chmod(config_path, 0o644)
    args = argparse.Namespace(config=config_path, worker_id="kaggle-new", owner="han", like=None)
    assert cli._worker_add(args) == 0
    assert _mode(config_path) == 0o600
    backups = list(tmp_path.glob("config.json.bak-*"))
    assert backups and all(_mode(b) == 0o600 for b in backups)


def test_stack_config_writers_0600_and_temp_symlink_safe(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    config_path = state / "config.yaml"
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(config_path, target)
    # home mặc định là /var/lib/kite/home — CI chạy không phải root nên truyền home tạm
    report = stack.init_config(config_path, public="https://example.test", home=tmp_path / "home")
    assert report["written"] is True
    _assert_target_untouched(target)
    assert _mode(config_path) == 0o600
    assert _mode(state / "secrets") == 0o700
    target2 = tmp_path / "outside2.txt"
    _plant_symlink_temp(config_path, target2)
    assert stack.set_public_url(config_path, "https://moved.example.test") is True
    _assert_target_untouched(target2)
    assert _mode(config_path) == 0o600


def test_bootstrap_config_0600_and_temp_symlink_safe(tmp_path):
    from poc.kaggle_worker import bootstrap

    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("", encoding="utf-8")
    (repo / "deploy" / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    data_dir = tmp_path / "data"
    state = data_dir / "kite"
    state.mkdir(parents=True)
    config_path = state / "config.yaml"
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(config_path, target)
    bootstrap.bootstrap(repo, data_dir, command_runner=lambda cmd, cwd: None)
    _assert_target_untouched(target)
    assert _mode(config_path) == 0o600
    assert _mode(repo / "deploy" / ".env") == 0o600


def test_stack_request_temp_symlink_never_writes_through(tmp_path):
    """stack.request's old temp name was a predictable timestamp: a planted
    ".<stamp>-update.tmp" symlink received the request JSON. Now mkstemp."""
    data_dir = tmp_path / "data"
    requests = data_dir / "stack" / "requests"
    requests.mkdir(parents=True)
    target = tmp_path / "outside.txt"
    target.write_text(MARKER + "\n", encoding="utf-8")
    os.chmod(target, 0o644)
    (requests / ".1796342400-123-update.tmp").symlink_to(target)
    report = stack.request("update", data_dir, clock=lambda: 1796342400.123)
    _assert_target_untouched(target)
    final = requests / report["request"]
    assert json.loads(final.read_text(encoding="utf-8"))["action"] == "update"
    assert _mode(final) == 0o600


def test_muse_sidecar_config_temp_symlink_never_writes_through(tmp_path):
    from poc.kaggle_worker.web.muse_sidecar import SidecarManager

    sidecar = SidecarManager(tmp_path)
    target = tmp_path / "outside.txt"
    sidecar.dir.mkdir(parents=True)
    _plant_symlink_temp(sidecar.config_path, target)
    sidecar._write_config_text(f"access:\n  api-keys: [{CANARY}]\n")
    _assert_target_untouched(target)
    assert _mode(sidecar.config_path) == 0o600 and _mode(sidecar.dir) == 0o700


def test_gateway_sandbox_token_temp_symlink_never_writes_through(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    token_file = secrets / "sandbox_client_token"
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(token_file, target)
    digest = issue_sandbox_client_token(token_file)
    _assert_target_untouched(target)
    assert _mode(token_file) == 0o600 and not token_file.is_symlink()
    token = token_file.read_text(encoding="utf-8").strip()
    assert len(token) >= 32 and token not in digest


def test_pending_kaggle_tokens_temp_symlink_and_digest_only(tmp_path):
    target = tmp_path / "outside.txt"
    pending = tmp_path / wk.PENDING_KAGGLE_TOKENS_FILE
    _plant_symlink_temp(pending, target)
    token = wk.mint_kaggle_token(tmp_path)
    _assert_target_untouched(target)
    assert _mode(pending) == 0o600
    assert token not in pending.read_text(encoding="utf-8")  # digest only at rest
    assert wk.has_pending_kaggle_token(tmp_path, token) is True


def test_snapshot_config_temp_symlink_and_dest_symlink_refused(tmp_path):
    from poc.kaggle_worker.web.settings_store import SettingsError, snapshot_config

    config_path, _raw = _write_config(tmp_path)
    dest = tmp_path / "snaps"
    dest.mkdir()
    target = tmp_path / "outside.txt"
    planted = dest / "config-snapshot-20261204-000000.json"
    _plant_symlink_temp(planted, target)
    snapshot = snapshot_config(config_path, dest, now=1796342400.0)
    _assert_target_untouched(target)
    assert _mode(snapshot) == 0o600
    payload = json.loads(snapshot.read_text(encoding="utf-8"))
    assert payload["config"]["providers"][0]["secrets"]["worker_token"] == "<reference-redacted>"
    linked_dest = tmp_path / "linked-snaps"
    real_dest = tmp_path / "real-snaps"
    real_dest.mkdir()
    os.chmod(real_dest, 0o755)
    linked_dest.symlink_to(real_dest, target_is_directory=True)
    with pytest.raises((SettingsError, OSError)):
        snapshot_config(config_path, linked_dest, now=1796342400.0)
    assert _mode(real_dest) == 0o755


def test_system_limits_temp_and_backup_symlinks_never_write_through(tmp_path):
    from types import SimpleNamespace

    from poc.kaggle_worker.web.settings_api import _save_system_limits

    ctx = SimpleNamespace(state_dir=tmp_path)
    _save_system_limits(ctx, {"daily_usd": 1.0})
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(tmp_path / "settings-limits.json", target)
    backup_target = tmp_path / "outside-backup.txt"
    backup_target.write_text(MARKER + "\n", encoding="utf-8")
    os.chmod(backup_target, 0o644)
    (tmp_path / "settings-limits.json.bak").symlink_to(backup_target)
    _save_system_limits(ctx, {"daily_usd": 2.0})
    _assert_target_untouched(target)
    _assert_target_untouched(backup_target)
    assert _mode(tmp_path / "settings-limits.json") == 0o600
    assert _mode(tmp_path / "settings-limits.json.bak") == 0o600


def test_knowledge_and_browser_store_temp_symlinks_never_write_through(tmp_path):
    from poc.kaggle_worker.web import knowledge
    from poc.kaggle_worker.web.browser_store import _write_private as browser_write
    from poc.kaggle_worker.web.knowledge_api import _write_text_atomic

    target = tmp_path / "outside.txt"
    doc_dir = tmp_path / "doc"
    doc_dir.mkdir()
    _plant_symlink_temp(doc_dir / "meta.json", target)
    knowledge.write_meta(doc_dir, {"title": CANARY})
    _assert_target_untouched(target)
    assert _mode(doc_dir / "meta.json") == 0o600

    target2 = tmp_path / "outside2.txt"
    state_file = tmp_path / "browser" / "browser_state.json"
    state_file.parent.mkdir()
    _plant_symlink_temp(state_file, target2)
    browser_write(state_file, CANARY.encode())
    _assert_target_untouched(target2)
    assert _mode(state_file) == 0o600

    target3 = tmp_path / "outside3.txt"
    note = tmp_path / "notes" / "note.md"
    note.parent.mkdir()
    _plant_symlink_temp(note, target3)
    _write_text_atomic(note, CANARY)
    _assert_target_untouched(target3)
    assert _mode(note) == 0o600


def test_secretary_report_and_starters_temp_symlinks_never_write_through(tmp_path):
    from datetime import date

    from poc.kaggle_worker import secretary
    from poc.kaggle_worker.starters import Switches

    report = secretary.reports_dir(tmp_path) / "2026-12-04.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "outside.txt"
    _plant_symlink_temp(report, target)
    secretary.save_report(tmp_path, date(2026, 12, 4), f"# Báo cáo\n{CANARY}\n")
    _assert_target_untouched(target)
    assert _mode(report) == 0o600

    switches_path = tmp_path / "starters.json"
    target2 = tmp_path / "outside2.txt"
    _plant_symlink_temp(switches_path, target2)
    switches = Switches(switches_path)
    switches.set("kaggle-han", on=True)
    _assert_target_untouched(target2)
    assert _mode(switches_path) == 0o600


def test_bench_restore_temp_symlink_never_writes_through(tmp_path):
    from poc.kaggle_worker.web.bench_store import BenchStore

    store = BenchStore(tmp_path / "bench.sqlite3")
    backup = store.backup()
    target = tmp_path / "outside.bin"
    target.write_bytes(b"marker")
    os.chmod(target, 0o644)
    (tmp_path / "bench.sqlite3.tmp-restore").symlink_to(target)
    store.restore(backup)
    assert target.read_bytes() == b"marker" and _mode(target) == 0o644
    store.close()


# ------------------------------------------------------------------ config holds references only
def _relay_raw(tmp_path, **relay_overrides):
    raw = raw_config(tmp_path)
    relay = {"kind": "openai", "base_url": "https://api.example.test/v1",
             "price": {"input": 1.0, "output": 2.0}}
    relay.update(relay_overrides)
    raw["providers"] = [{"id": "relay-1", "adapter": "relay", "enabled": True, "owner": "self",
                         "model": "m1", "capabilities": ["coding"],
                         "quota": {"gpu_seconds": 0, "concurrency": 1},
                         "secrets": {"api_key": "file:/tmp/kite-s9-key"}, "relay": relay}]
    return raw


def test_validate_rejects_plaintext_secret_values(tmp_path):
    raw = _relay_raw(tmp_path)
    raw["providers"][0]["secrets"]["api_key"] = CANARY
    with pytest.raises(ConfigError):
        validate_config(raw)
    raw = _relay_raw(tmp_path)
    raw["notify"] = {"ntfy": f"https://ntfy.sh/kite-{CANARY}"}
    with pytest.raises(ConfigError):
        validate_config(raw)
    raw = _relay_raw(tmp_path, base_url=f"https://user:{CANARY}@api.example.test/v1")
    with pytest.raises(ConfigError):
        validate_config(raw)


def test_validate_rejects_secret_in_base_url_query_or_fragment(tmp_path):
    for base_url in (f"https://api.example.test/v1?api_key={CANARY}",
                     f"https://api.example.test/v1?key={CANARY}",
                     f"https://api.example.test/v1#{CANARY}"):
        with pytest.raises(ConfigError):
            validate_config(_relay_raw(tmp_path, base_url=base_url))
    validate_config(_relay_raw(tmp_path))  # control: clean base_url still passes


def test_validate_rejects_public_url_credentials_query_fragment(tmp_path):
    for public_url in (f"https://user:{CANARY}@host.example.test",
                       f"https://host.example.test?token={CANARY}",
                       f"https://host.example.test#{CANARY}",
                       "https://"):
        raw = raw_config(tmp_path)
        raw["gateway"] = {"public_url": public_url}
        with pytest.raises(ConfigError):
            validate_config(raw)
    raw = raw_config(tmp_path)
    raw["gateway"] = {"public_url": "https://host.example.test:8443"}
    validate_config(raw)  # control


def test_validate_rejects_alias_params_secret_keys(tmp_path):
    for params in ({"api_key": CANARY}, {"Authorization": f"Bearer {CANARY}"},
                   {"x-api-key": CANARY}, {"access_token": CANARY}, {"client_secret": CANARY}):
        raw = raw_config(tmp_path)
        raw["gateway"] = {"aliases": {"fast": {"model": "qwen3.6", "params": params}}}
        with pytest.raises(ConfigError):
            validate_config(raw)
    raw = raw_config(tmp_path)
    raw["gateway"] = {"aliases": {"fast": {"model": "qwen3.6",
                                           "params": {"temperature": 0.5, "max_tokens": 100}}}}
    validate_config(raw)  # control: ordinary request params still pass


def test_validate_rejects_endpoint_userinfo(tmp_path):
    raw = raw_config(tmp_path)
    raw["temporal"] = {"endpoint": f"user:{CANARY}@127.0.0.1:7233", "task_queue": "q"}
    with pytest.raises(ConfigError):
        validate_config(raw)
    raw = raw_config(tmp_path)
    raw["opencode"] = {"executable": "opencode",
                       "server": {"host": f"user:{CANARY}@127.0.0.1", "port": 4096}}
    with pytest.raises(ConfigError):
        validate_config(raw)


def test_redact_config_never_carries_the_secret_value(tmp_path):
    from poc.kaggle_worker.config import redact_config

    raw = _relay_raw(tmp_path)
    raw["gateway"] = {"public_url": "https://host.example.test",
                      "aliases": {"fast": {"model": "m1", "params": {"temperature": 0.5}}}}
    payload = json.dumps(redact_config(validate_config(raw)))
    assert CANARY not in payload
    assert "<reference-redacted>" in payload
    assert "api.example.test" not in payload  # relay block is not exported at all


# ------------------------------------------------------------------ export / import
def _make_state_with_sealed_secret(tmp_path):
    state = tmp_path / "state"
    secrets = state / "secrets"
    secrets.mkdir(parents=True)
    sealer = sec.Sealer(secrets / "web_key")
    wk.write_secret(secrets / "api_key_relay-1", CANARY, sealer=sealer)
    raw = _relay_raw(tmp_path)
    raw["providers"][0]["secrets"]["api_key"] = f"file:{secrets / 'api_key_relay-1'}"
    (state / "config.yaml").write_text(json.dumps(raw), encoding="utf-8")
    return state


def test_export_state_0600_from_creation_and_no_plaintext_canary(tmp_path, monkeypatch):
    state = _make_state_with_sealed_secret(tmp_path)
    out = tmp_path / "export.tar.gz"
    out.write_bytes(b"stale")
    os.chmod(out, 0o644)
    seen = {}
    real_open = tarfile.open

    def spy_open(name=None, mode="r", fileobj=None, **kwargs):
        seen["mode_at_open"] = _mode(out)
        return real_open(name, mode, fileobj, **kwargs)

    monkeypatch.setattr(stack.tarfile, "open", spy_open)
    report = stack.export_state(state, out, home=tmp_path / "home", repos=[])
    assert seen["mode_at_open"] == 0o600  # never a loose window holding every secret
    assert _mode(out) == 0o600
    assert CANARY.encode() not in out.read_bytes()  # sealed inside; plaintext nowhere
    assert report["bytes"] > 0


def test_export_state_refuses_symlink_output(tmp_path):
    state = _make_state_with_sealed_secret(tmp_path)
    target = tmp_path / "outside.bin"
    target.write_bytes(b"marker")
    os.chmod(target, 0o644)
    out = tmp_path / "export.tar.gz"
    out.symlink_to(target)
    with pytest.raises(OSError):
        stack.export_state(state, out, home=tmp_path / "home", repos=[])
    assert target.read_bytes() == b"marker" and _mode(target) == 0o644


def test_import_state_backup_0600_and_secrets_tightened(tmp_path):
    state = _make_state_with_sealed_secret(tmp_path)
    out = tmp_path / "export.tar.gz"
    stack.export_state(state, out, home=tmp_path / "home", repos=[])
    dest = tmp_path / "dest-state"
    dest.mkdir()
    (dest / "config.yaml").write_text('{"old": true}\n', encoding="utf-8")
    os.chmod(dest / "config.yaml", 0o644)
    report = stack.import_state(out, dest, home=tmp_path / "dest-home")
    backup = dest / "config.yaml.before-import-20000101-000000"
    backups = list(dest.glob("config.yaml.before-import-*"))
    assert backups and all(_mode(b) == 0o600 for b in backups)
    assert report["config_backup"] == str(backups[0])
    assert _mode(dest / "secrets") == 0o700
    assert _mode(dest / "secrets" / "api_key_relay-1") == 0o600
    assert _mode(dest / "config.yaml") == 0o600
    assert resolve_secret(f"file:{dest / 'secrets' / 'api_key_relay-1'}") == CANARY
    assert backup.name  # (name pattern only; the glob above is the assertion)


def _craft_archive(tmp_path, members: dict[str, bytes], links: dict[str, str] | None = None):
    archive = tmp_path / "crafted.tar.gz"
    manifest = {"format": 1, "created": "2026-12-04 00:00:00", "state_dir": "/old/state",
                "home": "/old/home", "version": "test", "repos": []}
    with tarfile.open(archive, "w:gz") as tar:
        data = json.dumps(manifest).encode()
        info = tarfile.TarInfo("manifest.json")
        info.size, info.mode = len(data), 0o600
        tar.addfile(info, io.BytesIO(data))
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(content), 0o644
            tar.addfile(info, io.BytesIO(content))
        for name, linkname in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mode = tarfile.SYMTYPE, linkname, 0o777
            tar.addfile(info)
    return archive


def test_import_state_escaping_symlink_in_archive_refused(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text(MARKER + "\n", encoding="utf-8")
    archive = _craft_archive(
        tmp_path,
        {"state/config.yaml": b'{"schema_version": 1}\n'},
        links={"state/secrets/evil": "../../outside.txt"})
    dest = tmp_path / "dest-state"
    dest.mkdir()
    with pytest.raises(Exception):  # noqa: B017 — the data filter must refuse the escape
        stack.import_state(archive, dest, home=tmp_path / "dest-home")
    assert outside.read_text(encoding="utf-8") == MARKER + "\n"


def test_import_state_never_merges_through_dest_symlink(tmp_path):
    archive = _craft_archive(tmp_path, {
        "state/config.yaml": b'{"schema_version": 1}\n',
        "state/secrets/api_key_relay-1": (CANARY + "\n").encode(),
    })
    dest = tmp_path / "dest-state"
    dest.mkdir()
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    os.chmod(outside_dir, 0o755)
    (dest / "secrets").symlink_to(outside_dir, target_is_directory=True)
    stack.import_state(archive, dest, home=tmp_path / "dest-home")
    assert list(outside_dir.iterdir()) == []  # nothing merged through the link
    assert _mode(outside_dir) == 0o755
    assert not (dest / "secrets").is_symlink() and _mode(dest / "secrets") == 0o700
    assert (dest / "secrets" / "api_key_relay-1").read_text(encoding="utf-8").strip() == CANARY


def test_import_state_secrets_symlink_not_chmodded_through(tmp_path):
    archive = _craft_archive(
        tmp_path,
        {"state/config.yaml": b'{"schema_version": 1}\n',
         "state/marker.txt": b"marker\n"},
        links={"state/secrets/linked": "../marker.txt"})
    dest = tmp_path / "dest-state"
    dest.mkdir()
    stack.import_state(archive, dest, home=tmp_path / "dest-home")
    assert _mode(dest / "marker.txt") == 0o644  # the secrets chmod loop must not follow the link
    with pytest.raises(ConfigError):  # and the link itself is refused as a secret
        resolve_secret(f"file:{dest / 'secrets' / 'linked'}")


# ------------------------------------------------------------------ journal / DB / doctor at rest
def test_journal_append_creates_0600_and_tightens_loose_file(tmp_path):
    path = tmp_path / "journal" / "gateway.jsonl"
    assert journal_mod.append_jsonl(path, {"job_id": "j1", "error": "boom"}) is True
    assert _mode(path) == 0o600
    os.chmod(path, 0o644)
    assert journal_mod.append_jsonl(path, {"job_id": "j2"}) is True
    assert _mode(path) == 0o600
    # a symlinked journal file is refused, never appended through
    target = tmp_path / "outside.jsonl"
    target.write_text(MARKER + "\n", encoding="utf-8")
    linked = tmp_path / "journal" / "tasks.jsonl"
    linked.symlink_to(target)
    assert journal_mod.append_jsonl(linked, {"job_id": "j3"}) is False
    assert target.read_text(encoding="utf-8") == MARKER + "\n"


def test_web_sqlite_db_0600_and_loose_db_tightened(tmp_path):
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url

    db_path = tmp_path / "web.sqlite3"
    store = Store(connect(sqlite_url(db_path)))
    store.migrate()
    assert _mode(db_path) == 0o600
    for suffix in ("-wal", "-shm"):
        side = tmp_path / f"web.sqlite3{suffix}"
        if side.exists():
            assert _mode(side) == 0o600
    store.engine.dispose()
    os.chmod(db_path, 0o644)
    store2 = Store(connect(sqlite_url(db_path)))
    store2.migrate()
    assert _mode(db_path) == 0o600
    store2.engine.dispose()


def test_connect_store_db_0600_and_dir_symlink_refused(tmp_path):
    from poc.kaggle_worker.web.connect_store import ConnectStore, ConnectStoreError

    store = ConnectStore(tmp_path)
    assert _mode(store.path) == 0o600
    assert _mode(store.dir) == 0o700
    store.close()
    outside = tmp_path / "outside-connect"
    outside.mkdir()
    os.chmod(outside, 0o755)
    linked_state = tmp_path / "linked-state"
    linked_state.mkdir()
    (linked_state / "connect").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ConnectStoreError):
        ConnectStore(linked_state)
    assert _mode(outside) == 0o755
    assert list(outside.iterdir()) == []


def test_doctor_report_carries_no_secret_and_flags_symlink(tmp_path):
    from poc.kaggle_worker.doctor import Probes, render, run_checks, summary

    config_path, raw = _write_config(tmp_path)
    secret = tmp_path / "secrets" / "worker_token_kaggle-han"
    secret.write_text(CANARY + "\n", encoding="utf-8")
    os.chmod(secret, 0o600)
    config = validate_config(raw)
    probes = Probes(run=lambda cmd, timeout: (127, ""), http_json=lambda url, timeout: (_ for _ in ()).throw(OSError("down")),
                    tcp=lambda host, port, timeout: False, disk_free=lambda path: 100.0,
                    which=lambda name: None, has_module=lambda name: False)
    checks = run_checks(config, config_path, probes)
    rendered = render(checks, config_path) + json.dumps(summary(checks))
    assert CANARY not in rendered
    token_checks = [c for c in checks if c.name == "secret kaggle-han.worker_token"]
    assert token_checks and token_checks[0].status == "ok"
    # now the secret file is a symlink to an outside file: doctor must flag it, not bless it
    secret.unlink()
    outside = tmp_path / "outside-token"
    outside.write_text(CANARY + "\n", encoding="utf-8")
    os.chmod(outside, 0o600)
    secret.symlink_to(outside)
    checks = run_checks(config, config_path, probes)
    token_checks = [c for c in checks if c.name == "secret kaggle-han.worker_token"]
    assert token_checks and token_checks[0].status in ("warn", "fail")
    assert "symlink" in (token_checks[0].detail + token_checks[0].fix).lower()
    assert CANARY not in render(checks, config_path)


def test_cli_secret_reuse_refuses_symlink(tmp_path, monkeypatch):
    import argparse

    from poc.kaggle_worker import cli

    config_path, _raw = _write_config(tmp_path)
    secrets = tmp_path / "secrets"
    outside = tmp_path / "outside-key"
    outside.write_text(CANARY + "\n", encoding="utf-8")
    os.chmod(outside, 0o644)
    (secrets / "api_key_relay-9").symlink_to(outside)
    args = argparse.Namespace(
        config=config_path, worker_id="relay-9", kind="openai", model=["m1"],
        price_in=1.0, price_out=2.0, price_cached=None, max_tokens=None, stream=None,
        fast=False, responses=False, base_url="https://api.example.test/v1",
        daily_cap=None, monthly_cap=None, concurrency=1, context=None, no_key=False)
    with pytest.raises(ConfigError):
        cli._worker_add_api(args)
    assert _mode(outside) == 0o644  # never chmodded through the link


# ------------------------------------------------------------------ app level: canary everywhere
from tests.poc.kaggle_worker.test_web import signed_in, site  # noqa: E402,F401  (fixture reuse)


def test_route_worker_create_success_canary_only_sealed(site):  # noqa: F811
    headers = signed_in(site)
    client = site["client"]
    response = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "relay-s9", "base_url": "https://api.example.test/v1",
        "models": ["m1"], "api_key": CANARY})
    assert response.status_code == 200, response.text
    assert CANARY not in response.text
    secret = site["path"] / "secrets" / "api_key_relay-s9"
    assert _mode(secret) == 0o600 and _mode(secret.parent) == 0o700
    assert CANARY not in secret.read_text(encoding="utf-8")  # sealed
    assert wk.read_secret(secret, site["ctx"].sealer) == CANARY
    config_text = site["config"].read_text(encoding="utf-8")
    assert CANARY not in config_text and f"file:{secret}" in config_text
    for url in ("/api/workers", "/api/audit", "/api/settings/backup"):
        got = client.get(url, headers=headers)
        assert got.status_code == 200 and CANARY not in got.text, url
    backups = list(site["path"].glob("config.json.bak-*"))
    assert backups and all(_mode(b) == 0o600 for b in backups)
    assert _scan_tree_for_canary(site["path"]) == []  # config, backups, DB, journal: nowhere


def test_route_backup_requires_login_and_stays_redacted(site):  # noqa: F811
    anonymous = site["client"].get("/api/settings/backup")
    assert anonymous.status_code == 401
    headers = signed_in(site)
    response = site["client"].get("/api/settings/backup", headers=headers)
    assert response.status_code == 200
    assert "<reference-redacted>" in response.text
    assert "worker_token_kaggle-han" not in response.text  # not even the file paths


def test_route_ntfy_canary_url_never_in_audit_config_or_backup(site):  # noqa: F811
    headers = signed_in(site)
    client = site["client"]
    response = client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": f"https://ntfy.sh/kite-{CANARY}", "near_cap_pct": 80})
    assert response.status_code == 200, response.text
    assert CANARY not in response.text
    secret = site["path"] / "secrets" / "ntfy_url"
    assert _mode(secret) == 0o600
    assert CANARY not in secret.read_text(encoding="utf-8")  # sealed under the web key
    assert wk.read_secret(secret, site["ctx"].sealer) == f"https://ntfy.sh/kite-{CANARY}"
    for url in ("/api/settings/notifications", "/api/audit", "/api/settings/backup", "/api/workers"):
        got = client.get(url, headers=headers)
        assert got.status_code == 200 and CANARY not in got.text, url
    assert _scan_tree_for_canary(site["path"]) == []
