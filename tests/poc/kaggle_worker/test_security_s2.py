"""Security S2 (Pha 4, vòng 3): secret storage, D2 confirmation codes, worker tokens.

Attack tests for the S2 scope: secrets at rest (config refs only, 0600 files even
when a loose temp file pre-exists, AES-256-GCM sealing), no secret in error
responses/logs of the round-3 routes (browser open, muse, bench, workers), the
one-time D2 codes (reuse / cross-patch / missing / expired all refused), and the
gateway worker tokens (>=24 chars, SHA-256 only, second session refused).

Every secret below is a sentinel invented by this file, never a real one.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess

import pytest

from poc.kaggle_worker import confirm
from poc.kaggle_worker.config import ConfigError, resolve_secret, validate_config
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth, issue_sandbox_client_token
from poc.kaggle_worker.web import security as sec
from poc.kaggle_worker.web import workers as wk
from tests.poc.kaggle_worker.test_launcher import raw_config

SENTINEL = "SENTINEL-SECRET-9f27c1d4-do-not-leak"
TOKEN = "t" * 43


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _plant_loose_temp(path) -> None:
    """A pre-existing temp file with loose permissions (0644) next to ``path``."""
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("stale\n", encoding="utf-8")
    os.chmod(temp, 0o644)


# ------------------------------------------------------------------ D2 codes
def test_d2_code_is_token_urlsafe_18_and_stored_hashed_0600(tmp_path):
    code = confirm.issue_code(tmp_path, "apply", "task-1", "hash-a")
    assert len(code) == 24  # token_urlsafe(18): 18 bytes -> 24 urlsafe chars
    stored_path = tmp_path / "confirmations.json"
    assert _mode(stored_path) == 0o600
    stored = stored_path.read_text(encoding="utf-8")
    assert code not in stored
    assert hashlib.sha256(code.encode("utf-8")).hexdigest() in stored


def test_d2_reuse_cross_patch_cross_action_missing_expired_all_refused(tmp_path):
    patch_a = confirm.patch_sha256(b"patch A bytes")
    patch_b = confirm.patch_sha256(b"patch B bytes")
    code = confirm.issue_code(tmp_path, "apply", "task-1", patch_a, clock=lambda: 1000.0)
    # cross-patch: the code for patch A must not bless patch B
    with pytest.raises(confirm.ConfirmError, match="không khớp"):
        confirm.check_code(tmp_path, "apply", "task-1", patch_b, code, clock=lambda: 1001.0)
    # cross-action: an apply code is not a commit code
    with pytest.raises(confirm.ConfirmError, match="không khớp"):
        confirm.check_code(tmp_path, "commit", "task-1", patch_a, code, clock=lambda: 1001.0)
    # missing code
    with pytest.raises(confirm.ConfirmError, match="thiếu mã"):
        confirm.check_code(tmp_path, "apply", "task-1", patch_a, "", clock=lambda: 1001.0)
    # expired: check and consume both refuse
    late = lambda: 1000.0 + confirm.CODE_TTL_SECONDS + 1  # noqa: E731
    with pytest.raises(confirm.ConfirmError, match="hết hạn"):
        confirm.check_code(tmp_path, "apply", "task-1", patch_a, code, clock=late)
    with pytest.raises(confirm.ConfirmError, match="hết hạn"):
        confirm.consume_code(tmp_path, "apply", "task-1", patch_a, code, clock=late)
    # first real use burns it; the second use is refused
    confirm.consume_code(tmp_path, "apply", "task-1", patch_a, code, clock=lambda: 1002.0)
    with pytest.raises(confirm.ConfirmError, match="đã được dùng"):
        confirm.consume_code(tmp_path, "apply", "task-1", patch_a, code, clock=lambda: 1003.0)


def test_d2_patch_swapped_after_issue_is_refused_and_code_survives(tmp_path):
    """Ops level: the patch file changes after the owner minted the code (the
    swap attack) — apply refuses, the tree is untouched, and restoring the
    exact patch makes the same code work again (it was not burned)."""
    from tests.poc.kaggle_worker.test_mcp_server import (
        _dead_temporal_completed_task,
        make_repo,
        owner_code,
    )
    from poc.kaggle_worker.backend import task_slug
    from poc.kaggle_worker.mcp_server import KiteToolError

    repo, head = make_repo(tmp_path)
    ops, task_id = _dead_temporal_completed_task(tmp_path, repo, head)
    code = owner_code(ops, "apply", task_id)
    patch_path = ops.state_dir / "tasks" / task_slug(task_id) / "result.patch"
    original = patch_path.read_bytes()
    # Swap in a different (still applicable) patch after the code was minted.
    (repo / "calc.py").write_text("x = 3\n")
    swapped = subprocess.run(["git", "-C", str(repo), "diff"], capture_output=True,
                             text=True, check=True).stdout
    subprocess.run(["git", "-C", str(repo), "checkout", "--", "calc.py"], check=True)
    patch_path.write_text(swapped, encoding="utf-8")
    with pytest.raises(KiteToolError, match="không khớp"):
        asyncio.run(ops.apply_result(task_id, code))
    assert (repo / "calc.py").read_text() == "x = 1\n"  # nothing was applied
    # The exact patch the owner approved: the same code now works, once.
    patch_path.write_bytes(original)
    applied = asyncio.run(ops.apply_result(task_id, code))
    assert applied["files"] == ["calc.py"] and (repo / "calc.py").read_text() == "x = 2\n"
    with pytest.raises(KiteToolError, match="đã được dùng"):
        asyncio.run(ops.apply_result(task_id, code))


def test_d2_commit_refuses_apply_code_and_reused_commit_code(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import (
        _dead_temporal_completed_task,
        make_repo,
        owner_code,
    )
    from poc.kaggle_worker.mcp_server import KiteToolError

    repo, head = make_repo(tmp_path)
    for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    ops, task_id = _dead_temporal_completed_task(tmp_path, repo, head)
    apply_code = owner_code(ops, "apply", task_id)
    commit_code = owner_code(ops, "commit", task_id)
    asyncio.run(ops.apply_result(task_id, apply_code))
    # commit without a code, then with the (burned) apply code: both refused
    with pytest.raises(KiteToolError, match="thiếu mã"):
        asyncio.run(ops.commit_result(task_id, "sua calc", ""))
    with pytest.raises(KiteToolError, match="không khớp|đã được dùng"):
        asyncio.run(ops.commit_result(task_id, "sua calc", apply_code))
    committed = asyncio.run(ops.commit_result(task_id, "sua calc", commit_code))
    assert committed["committed"] is True and committed["pushed"] is False
    head_after = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
    # the same commit code again: refused (the patch no longer reverse-applies
    # and the code is burned) and no second commit lands
    with pytest.raises(KiteToolError):
        asyncio.run(ops.commit_result(task_id, "sua calc", commit_code))
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip() == head_after


# ------------------------------------------------------------------ secret storage
def test_write_secret_0600_even_with_loose_temp_and_loose_dir(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    os.chmod(secrets, 0o755)
    target = secrets / "api_key_w1"
    _plant_loose_temp(target)
    wk.write_secret(target, SENTINEL)
    assert _mode(target) == 0o600 and _mode(secrets) == 0o700
    assert wk.read_secret(target) == SENTINEL


def test_write_secret_sealed_at_rest_and_read_secret_migrates(tmp_path):
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    target = tmp_path / "secrets" / "github_pat_env1"
    wk.write_secret(target, SENTINEL, sealer=sealer)
    on_disk = target.read_text(encoding="utf-8")
    assert on_disk.startswith(wk.SEALED_PREFIX) and SENTINEL not in on_disk
    assert wk.read_secret(target, sealer=sealer) == SENTINEL
    with pytest.raises(ConfigError):
        wk.read_secret(target)  # sealed file without the web key: refused, no plaintext fallback
    # legacy plaintext read through the web layer is rewritten sealed
    legacy = tmp_path / "secrets" / "api_key_old"
    legacy.write_text(SENTINEL + "\n", encoding="utf-8")
    assert wk.read_secret(legacy, sealer=sealer) == SENTINEL
    assert legacy.read_text(encoding="utf-8").startswith(wk.SEALED_PREFIX)


def test_sealer_aes256gcm_roundtrip_tamper_and_wrong_key(tmp_path):
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    blob = sealer.seal(SENTINEL)
    assert SENTINEL not in blob and sealer.unseal(blob) == SENTINEL
    raw = bytearray(__import__("base64").b64decode(blob))
    raw[-1] ^= 1
    with pytest.raises(Exception):
        sealer.unseal(__import__("base64").b64encode(bytes(raw)).decode())
    other = sec.Sealer(tmp_path / "other" / "web_key")
    with pytest.raises(Exception):
        other.unseal(blob)


def test_sealer_key_file_created_0600_dir_0700_and_loose_key_tightened(tmp_path):
    key_file = tmp_path / "secrets" / "web_key"
    sealer = sec.Sealer(key_file)
    sealer.seal("x")
    assert _mode(key_file) == 0o600 and _mode(key_file.parent) == 0o700
    # a pre-existing loose key file (copied in by hand, restored from a tarball)
    # must be tightened on use, not silently kept world-readable
    os.chmod(key_file, 0o644)
    sealer.seal("y")
    assert _mode(key_file) == 0o600


def test_gateway_sandbox_token_file_0600_even_with_loose_temp(tmp_path):
    target = tmp_path / "secrets" / "sandbox_token"
    target.parent.mkdir()
    _plant_loose_temp(target)
    digest = issue_sandbox_client_token(target)
    assert _mode(target) == 0o600
    token = target.read_text(encoding="utf-8").strip()
    assert len(token) >= 24 and hashlib.sha256(token.encode()).hexdigest() == digest


def test_browser_vault_key_and_state_0600_even_with_loose_temp(tmp_path):
    from poc.kaggle_worker.browser import Vault, _write_private

    key_file = tmp_path / "browser" / "vault_key"
    data_file = tmp_path / "browser" / "session.json"
    key_file.parent.mkdir()
    _plant_loose_temp(key_file)
    vault = Vault(key_file, data_file)
    assert vault.save({"cookies": [{"name": "n", "value": SENTINEL}]}) is True
    assert _mode(key_file) == 0o600 and _mode(data_file) == 0o600
    assert SENTINEL.encode() not in data_file.read_bytes()  # sealed at rest (binary blob)
    # a loose pre-existing key file is tightened on use
    os.chmod(key_file, 0o644)
    assert vault.save({"cookies": []}) is True
    assert _mode(key_file) == 0o600
    _write_private(key_file, key_file.read_bytes())
    assert _mode(key_file) == 0o600


def test_launcher_launch_token_digest_file_0600_even_with_loose_temp(tmp_path):
    from poc.kaggle_worker.launcher import KaggleLauncher

    launcher = object.__new__(KaggleLauncher)
    launcher.state_dir = tmp_path
    launcher.clock = lambda: 1000.0
    seen = {}
    launcher.gateway = type("G", (), {"set_launch_token": lambda self, w, d, e: seen.update(w=w, d=d)})()
    target = tmp_path / "secrets" / "launch_token_w1.json"
    target.parent.mkdir()
    _plant_loose_temp(target)
    token = launcher._new_launch_token("w1", 1.0)
    assert _mode(target) == 0o600
    saved = json.loads(target.read_text(encoding="utf-8"))
    assert token not in target.read_text(encoding="utf-8")  # digest only
    assert saved["digest"] == hashlib.sha256(token.encode()).hexdigest() == seen["d"]


def test_config_yaml_holds_refs_only_after_worker_create(tmp_path):
    raw = raw_config(tmp_path)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    report = wk.add_worker(config_path, {
        "type": "openai", "id": "relay-1", "base_url": "https://api.example.test/v1",
        "models": ["m1"], "api_key": SENTINEL, "price_in": 1, "price_out": 2,
        "daily_cap": 5,
    }, sealer=sealer)
    assert report["added"] == "relay-1"
    config_text = config_path.read_text(encoding="utf-8")
    assert SENTINEL not in config_text
    saved = json.loads(config_text)
    provider = next(p for p in saved["providers"] if p["id"] == "relay-1")
    assert provider["secrets"] == {"api_key": f"file:{tmp_path / 'secrets' / 'api_key_relay-1'}"}
    secret_file = tmp_path / "secrets" / "api_key_relay-1"
    assert _mode(secret_file) == 0o600
    assert SENTINEL not in secret_file.read_text(encoding="utf-8")  # sealed
    assert resolve_secret(provider["secrets"]["api_key"]) == SENTINEL
    # the worker list the browser sees carries no secret either
    from poc.kaggle_worker.config import load_config

    rows = wk.worker_rows(load_config(config_path), None, None, lambda wid: False)
    assert SENTINEL not in json.dumps(rows)


def test_config_rejects_plaintext_secret_values(tmp_path):
    raw = raw_config(tmp_path)
    raw["providers"][0]["secrets"]["worker_token"] = SENTINEL  # not an env:/file: ref
    with pytest.raises(ConfigError, match="env:NAME or file:PATH"):
        validate_config(raw)
    with pytest.raises(ConfigError, match="env:NAME or file:PATH"):
        resolve_secret(SENTINEL)
    # a sealed file whose web key is gone fails closed, never plaintext
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    sealed = tmp_path / "secrets" / "api_key_x"
    wk.write_secret(sealed, SENTINEL, sealer=sealer)
    (tmp_path / "secrets" / "web_key").unlink()
    with pytest.raises(ConfigError, match="sealed"):
        resolve_secret(f"file:{sealed}")


def test_pending_kaggle_token_digest_only_single_use_and_expiry(tmp_path):
    token = wk.mint_kaggle_token(tmp_path)
    stored = (tmp_path / wk.PENDING_KAGGLE_TOKENS_FILE).read_text(encoding="utf-8")
    assert token not in stored and _mode(tmp_path / wk.PENDING_KAGGLE_TOKENS_FILE) == 0o600
    assert wk.has_pending_kaggle_token(tmp_path, token) is True
    assert wk.consume_pending_kaggle_token(tmp_path, token) is True
    assert wk.consume_pending_kaggle_token(tmp_path, token) is False  # one use
    assert wk.has_pending_kaggle_token(tmp_path, token) is False
    # an expired mint no longer redeems
    token2 = wk.mint_kaggle_token(tmp_path)
    entries = json.loads((tmp_path / wk.PENDING_KAGGLE_TOKENS_FILE).read_text(encoding="utf-8"))
    entries[-1]["created_at"] -= wk.PENDING_KAGGLE_TOKEN_TTL_SECONDS + 1
    (tmp_path / wk.PENDING_KAGGLE_TOKENS_FILE).write_text(json.dumps(entries), encoding="utf-8")
    assert wk.has_pending_kaggle_token(tmp_path, token2) is False


# ------------------------------------------------------------------ worker tokens
def test_gateway_refuses_short_and_duplicate_worker_tokens():
    with pytest.raises(ValueError, match="at least 24"):
        ModelGateway([WorkerAuth("w1", "x" * 23, ("m",))])
    with pytest.raises(ValueError, match="own token"):
        ModelGateway([WorkerAuth("w1", TOKEN, ("m",)), WorkerAuth("w2", TOKEN, ("m",))])


def test_gateway_authenticate_digest_only_and_launch_token_expiry():
    now = {"t": 1000.0}
    gateway = ModelGateway([WorkerAuth("w1", TOKEN, ("m",))], clock=lambda: now["t"])
    assert gateway.authenticate(f"Bearer {TOKEN}") == "w1"
    assert gateway.authenticate(f"Bearer {'x' * 43}") is None
    assert gateway.authenticate(TOKEN) is None
    assert gateway.authenticate(None) is None
    # the gateway keeps digests, never the plaintext token
    assert TOKEN not in repr(gateway._tokens)
    launch = "L" * 43
    gateway.set_launch_token("w1", hashlib.sha256(launch.encode()).hexdigest(), 2000.0)
    assert gateway.authenticate(f"Bearer {launch}") == "w1"
    now["t"] = 2001.0
    assert gateway.authenticate(f"Bearer {launch}") is None  # expired
    # replacing the launch token kills the old digest at once
    now["t"] = 1500.0
    gateway.set_launch_token("w1", hashlib.sha256(b"new-launch").hexdigest(), 3000.0)
    assert gateway.authenticate(f"Bearer {launch}") is None


def test_gateway_second_session_refused_while_first_is_live():
    now = {"t": 1000.0}
    gateway = ModelGateway([WorkerAuth("w1", TOKEN, ("m",))], clock=lambda: now["t"],
                           heartbeat_timeout_seconds=90.0)
    assert gateway.claim_session("w1", "session-a") is True
    asyncio.run(gateway.heartbeat("w1", {"ready": True}))
    assert gateway.claim_session("w1", "session-b") is False  # second session: refused
    assert gateway.claim_session("w1", "session-a") is True   # the holder keeps it
    now["t"] += 91  # holder silent past the heartbeat timeout: handover
    assert gateway.claim_session("w1", "session-b") is True


def test_workers_store_keeps_digest_only_and_refuses_short_tokens(tmp_path):
    from poc.kaggle_worker.web.workers_store import WorkersStore, WorkersStoreError

    store = WorkersStore(tmp_path / "workers.sqlite3")
    store._db.execute(
        "INSERT INTO worker_state (worker_id, updated_at) VALUES ('w1', 0)")
    store._db.commit()
    with pytest.raises(WorkersStoreError, match="24"):
        store.set_token_digest("w1", "x" * 23, now=1000.0)
    digest = store.set_token_digest("w1", TOKEN, now=1000.0)
    assert digest == hashlib.sha256(TOKEN.encode()).hexdigest()
    assert store.verify_stored_token("w1", TOKEN) is True
    assert store.verify_stored_token("w1", "x" * 43) is False
    store.close()
    assert TOKEN.encode() not in (tmp_path / "workers.sqlite3").read_bytes()


# ------------------------------------------------------------------ no secret in error responses
class _FakeResponse:
    def __init__(self, status, payload):
        self.status = status
        self._text = payload if isinstance(payload, str) else json.dumps(payload)

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, routes):
        self.routes = routes

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, timeout=None):
        return _FakeResponse(*self.routes[("GET", url)])

    def post(self, url, headers=None, json=None, timeout=None):
        return _FakeResponse(*self.routes[("POST", url)])

    def request(self, method, url, json=None, headers=None, timeout=None):
        return _FakeResponse(*self.routes[(method, url)])


def test_test_connection_error_body_echoing_key_is_redacted():
    routes = {("GET", "https://api.example.test/v1/models"):
              (500, f"upstream exploded; your key was {SENTINEL}")}
    result = asyncio.run(wk.test_connection(
        {"type": "openai", "base_url": "https://api.example.test/v1", "api_key": SENTINEL},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is False and SENTINEL not in json.dumps(result)


def test_test_connection_model_list_and_chat_probe_echoes_are_redacted():
    routes = {
        ("GET", "https://api.example.test/v1/models"):
            (200, {"data": [{"id": "m1"}, {"id": f"leak-{SENTINEL}"}]}),
        ("POST", "https://api.example.test/v1/chat/completions"):
            (500, f"bad key {SENTINEL}"),
    }
    result = asyncio.run(wk.test_connection(
        {"type": "openai", "base_url": "https://api.example.test/v1", "api_key": SENTINEL,
         "models": ["m1"]},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is True and result["models"] == ["m1"]
    assert SENTINEL not in json.dumps(result)


def test_muse_probe_error_echo_is_redacted():
    routes = {("GET", wk.MUSE_BASE_URL + "/models"): (500, f"sidecar says {SENTINEL}")}
    result = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": SENTINEL, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is False and SENTINEL not in json.dumps(result)


def test_runpod_error_echoing_key_is_redacted():
    routes = {("GET", "https://api.runpod.io/v2/pods/pod-1"):
              (401, f"unauthorized: Bearer {SENTINEL}")}
    result = asyncio.run(wk.test_connection(
        {"type": "runpod", "runpod_api_key": SENTINEL, "pod_id": "pod-1"},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is False and SENTINEL not in json.dumps(result)


def test_kaggle_probe_output_echoing_token_is_redacted():
    def runner(command, env, timeout):
        return 1, f"kaggle cli failed with token {SENTINEL} in env"

    result = wk._kaggle_test({"kernel": "han/kite", "kaggle_api_token": SENTINEL}, runner=runner)
    assert result["ok"] is False and SENTINEL not in json.dumps(result)


def test_browser_report_strips_secret_keys_at_any_depth():
    from poc.kaggle_worker.web.browser_api import _require_report, _strip_secret_keys

    report = {"open": True, "token": SENTINEL, "url": "https://www.kaggle.com/",
              "nested": {"api_key": SENTINEL, "workers": [{"cookie": SENTINEL, "id": "w1"}]}}
    cleaned = _require_report(report)
    assert SENTINEL not in json.dumps(cleaned)
    assert cleaned["nested"]["workers"] == [{"id": "w1"}]
    assert _strip_secret_keys({"error": "boom"}) == {"error": "boom"}


def test_bench_url_credentials_never_reach_errors_or_store(tmp_path, monkeypatch):
    import http.client
    import urllib.error

    from poc.kaggle_worker.web import bench_api

    url = f"https://user:{SENTINEL}@files.example.test/bench.zip"
    assert bench_api._redact_url_credentials(url) == "https://files.example.test/bench.zip"

    # _download fetches through build_opener(...).open, not urlopen — patch
    # the real seam so the test never touches the network or a proxy.
    failures = [
        urllib.error.URLError(f"cannot open {url}"),
        # a proxy-tunnel / malformed-host failure carries the raw host,
        # userinfo included — it must be redacted like every other error
        http.client.InvalidURL(f"nonnumeric port: 'user:{SENTINEL}@files.example.test'"),
    ]
    for failure in failures:
        class _BoomOpener:
            def open(self, *args, **kwargs):
                raise failure

        monkeypatch.setattr(bench_api.urllib.request, "build_opener",
                            lambda *a, **k: _BoomOpener())
        with pytest.raises(ValueError) as caught:
            bench_api._download(url)
        assert SENTINEL not in str(caught.value)


def test_worker_create_errors_never_echo_the_secret(tmp_path):
    raw = raw_config(tmp_path)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    body = {"type": "openai", "id": "kaggle-han",  # duplicate id -> refused
            "base_url": "https://api.example.test/v1", "models": ["m1"], "api_key": SENTINEL}
    with pytest.raises(ConfigError) as caught:
        wk.add_worker(config_path, body)
    assert SENTINEL not in str(caught.value)
    body["id"] = "relay-9"
    body["price_in"] = "not-a-number"
    with pytest.raises(ConfigError) as caught:
        wk.add_worker(config_path, body)
    assert SENTINEL not in str(caught.value)
    # nothing was written for the refused creates
    assert not (tmp_path / "secrets" / "api_key_relay-9").exists()


# ------------------------------------------------------------------ route level (real app)
from tests.poc.kaggle_worker.test_web import signed_in, site  # noqa: E402,F401  (fixture reuse)


def test_route_validation_errors_never_echo_submitted_secrets(site):  # noqa: F811 — pytest fixture injection shadows the import
    client = site["client"]
    # login body missing the code field: pydantic's default 422 carries the
    # whole submitted body as "input" — the password must not ride it back
    response = client.post("/api/auth/login", json={"username": "han", "password": SENTINEL})
    assert response.status_code == 422 and SENTINEL not in response.text
    headers = signed_in(site)
    # an over-long confirmation code fails validation; the code must not echo
    response = client.post("/api/tasks/chat-1/commit", headers=headers,
                           json={"message": "x", "confirmation_code": SENTINEL * 30})
    assert response.status_code == 422 and SENTINEL not in response.text


def test_route_apply_without_body_reaches_ops_with_empty_code(site):  # noqa: F811 — pytest fixture injection shadows the import
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/chat-1/apply", headers=headers)
    assert response.status_code == 200, response.text
    # the route passes "" (fail-closed at ops), never invents or skips the code
    assert ("apply_result", "chat-1", "") in site["ops"].calls


def test_route_worker_create_failure_response_and_audit_carry_no_secret(site):  # noqa: F811 — pytest fixture injection shadows the import
    headers = signed_in(site)
    response = site["client"].post("/api/workers", headers=headers, json={
        "type": "openai", "id": "kaggle-han", "base_url": "https://api.example.test/v1",
        "models": ["m1"], "api_key": SENTINEL})
    assert response.status_code == 409 and SENTINEL not in response.text
    audit = site["client"].get("/api/audit", headers=headers)
    assert audit.status_code == 200 and SENTINEL not in audit.text
    workers = site["client"].get("/api/workers", headers=headers)
    assert workers.status_code == 200 and SENTINEL not in workers.text


def test_route_browser_open_strips_gateway_secret_keys(site):  # noqa: F811 — pytest fixture injection shadows the import
    headers = signed_in(site)
    original = site["ctx"].gateway

    async def leaky(method, path, body):
        if path == "/kite/browser/open":
            return {"open": True, "error": "", "url": "https://www.kaggle.com/",
                    "screen_token": SENTINEL, "nested": {"api_key": SENTINEL}}
        return await original(method, path, body)

    site["ctx"].gateway = leaky
    response = site["client"].post("/api/browser/open", headers=headers, json={})
    assert response.status_code == 200, response.text
    assert SENTINEL not in response.text
    assert response.json()["open"] is True


def test_route_muse_key_needs_login_and_audit_never_holds_the_key(site):  # noqa: F811 — pytest fixture injection shadows the import
    anonymous = site["client"].get("/api/workers/muse/sidecar/key")
    assert anonymous.status_code == 401 and SENTINEL not in anonymous.text
    headers = signed_in(site)
    response = site["client"].get("/api/workers/muse/sidecar/key", headers=headers)
    assert response.status_code == 200
    audit = site["client"].get("/api/audit", headers=headers)
    key = response.json().get("api_key")
    if key:
        assert key not in audit.text  # the read is audited, the key value never is


def test_other_private_writers_0600_even_with_loose_temp(tmp_path):
    """The same pre-existing-loose-temp attack on the remaining 0600 writers
    (knowledge docs, browser state, settings limits/snapshot)."""
    from types import SimpleNamespace

    from poc.kaggle_worker.web import knowledge
    from poc.kaggle_worker.web.browser_store import _write_private as browser_write
    from poc.kaggle_worker.web.settings_api import _save_system_limits
    from poc.kaggle_worker.web.settings_store import snapshot_config

    doc = tmp_path / "doc" / "original.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("old\n", encoding="utf-8")
    os.chmod(doc, 0o644)
    knowledge._write_file_0600(doc, b"new\n")
    assert _mode(doc) == 0o600

    state = tmp_path / "browser" / "browser_state.json"
    state.parent.mkdir()
    _plant_loose_temp(state)
    browser_write(state, b"{}\n")
    assert _mode(state) == 0o600

    ctx = SimpleNamespace(state_dir=tmp_path)
    limits_tmp = tmp_path / "settings-limits.json.tmp"
    limits_tmp.write_text("stale\n", encoding="utf-8")
    os.chmod(limits_tmp, 0o644)
    _save_system_limits(ctx, {"max": 1})
    assert _mode(tmp_path / "settings-limits.json") == 0o600

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw_config(tmp_path)), encoding="utf-8")
    target = snapshot_config(config_path, tmp_path / "snapshots", now=1_700_000_000.0)
    assert _mode(target) == 0o600
    assert SENTINEL not in target.read_text(encoding="utf-8")


def test_knowledge_index_loose_file_tightened_on_use(tmp_path):
    """The knowledge index holds the full text of the 0600 documents, so a
    pre-existing loose index file (copied in by hand) is tightened to 0600
    when the index is opened — same tighten-on-use as the Sealer/Vault keys."""
    from poc.kaggle_worker import knowledge_index

    index_path = tmp_path / knowledge_index.INDEX_NAME
    index_path.write_bytes(b"")
    os.chmod(index_path, 0o644)
    conn = knowledge_index._connect(tmp_path)
    try:
        assert _mode(index_path) == 0o600
    finally:
        conn.close()
