"""Muse sidecar security review (Việc 3 vòng 3, V3-10): the client key and the
device code must stay inside their audited, owner-only channels.

Pins, per the review checklist:
(a) the sidecar client key never reaches a log, an audit detail, or an error
    response — including when an upstream error body echoes it back;
(b) GET .../muse/sidecar/key serves only this machine's key (the sidecar
    config's key, or a Muse worker's own ``secrets/api_key_<id>`` file), only
    to an authenticated session, audited; no other route carries the key
    (the one designed exception is the worker-create response, which issues
    the key once to the session that created the worker — the audit rows,
    the worker list, the config and its backup stay key-free);
(c) the sidecar config stands 0600 in a 0700 folder and align forces the
    loopback/management safety fields back — also for a hand-edited config,
    also on a bare ``start()``, also when the content already matches but
    the file modes were loosened;
(d) the Meta device code/link live only in the 0600 login state the form
    polls — never in the sidecar log, never in an audit detail;
(e) a Muse worker's key lands in ``secrets/api_key_<id>`` at 0600 (sealed
    when the web sealer is present), like every other brand's key.

Hermetic like test_workers_muse.py: fake binaries on isolated ports, canned
HTTP answers, no network, no real sidecar.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from poc.kaggle_worker import relay
from poc.kaggle_worker.config import load_config
from poc.kaggle_worker.web import workers as wk
from poc.kaggle_worker.web import workers_api
from poc.kaggle_worker.web.muse_sidecar import BASE_URL, SidecarError, SidecarManager
from tests.poc.kaggle_worker.test_launcher import raw_config
from tests.poc.kaggle_worker.test_workers_muse import _FakeSession, _isolated_port, _listening_binary

KEY = "k" * 32


def _config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    return path


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def _client(tmp_path: Path, manager, audits: list | None = None, *, auth=lambda request: None):
    config_path = _config_file(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _FakeSession(
                              {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]})}),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(
        app, ctx, auth=auth,
        audit=(lambda session, action, target, ok, detail=None:
               audits.append((action, target, ok, detail))) if audits is not None else None,
        manager_factory=lambda _ctx: manager)
    return TestClient(app, raise_server_exceptions=False), config_path


# ------------------------------------------------------------------ (a) key never in logs / audit / error responses
def test_check_login_error_detail_never_echoes_the_sidecar_key(tmp_path):
    # A sidecar (or anything answering on its port) that echoes the presented
    # key in its error body must not put the key into the health response.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config(KEY)
    routes = {("GET", BASE_URL + "/models"): (500, f"boom: bad key {KEY} presented")}
    result = asyncio.run(manager.check_login(session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is False and result["reachable"] is True
    assert KEY not in json.dumps(result)
    assert "***" in result["detail"]


def test_login_failure_detail_never_stores_the_sidecar_key(tmp_path, monkeypatch):
    # --meta-login output is untrusted text: if the binary ever prints the
    # client key on its way out, the stored failure detail (login.json, then
    # the GET login response) must not keep it.
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, stdout=f"Open https://auth.meta.com/device\nUser code: ABCD-1234\n"
                           f"config api-key: {KEY}\nlogin failed\n", stderr="")

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=fake_run)
    manager.ensure_config(KEY)
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    state = manager.login_state()
    assert state["state"] == "failed" and state["user_code"] == "ABCD-1234"
    assert KEY not in json.dumps(state)
    assert KEY not in manager.login_file.read_text(encoding="utf-8")
    assert manager.stop()["running"] is False


def test_connection_error_details_never_echo_the_key():
    listing = {("GET", BASE_URL + "/models"): (500, f"upstream saw {KEY}")}
    result = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": KEY}, session_factory=lambda: _FakeSession(listing)))
    assert result["ok"] is False and KEY not in json.dumps(result)
    probe = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
             ("POST", BASE_URL + "/chat/completions"): (500, f"upstream saw {KEY}")}
    probed = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": KEY, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(probe)))
    assert probed["model_ok"] is False and KEY not in json.dumps(probed)


def test_relay_http_error_never_echoes_the_provider_key():
    err = relay.http_error(401, f'{{"error": {{"message": "bad key {KEY}"}}}}', {}, redact=[KEY])
    assert KEY not in str(err)
    assert "***" in str(err)


def test_login_audit_detail_redacts_a_key_in_the_start_error(tmp_path):
    # The login route records a best-effort sidecar start failure in the audit
    # detail: a start error that somehow carries the key must be redacted.
    class _Stub:
        config_path = tmp_path / "muse-sidecar" / "config.yaml"

        def begin_login(self):
            return {"state": "waiting", "login_url": None, "user_code": None}

        def start(self, api_key=None, *, api_keys=None):
            raise RuntimeError(f"start failed holding {KEY}")

        def config_api_keys(self):
            return [KEY]

        def config_api_key(self):
            return KEY

    audits: list = []
    client, _config_path = _client(tmp_path, _Stub(), audits)
    assert client.post("/api/workers/muse/login").status_code == 202
    assert audits[-1][0] == "muse_login" and audits[-1][2] is True
    assert KEY not in json.dumps(audits)


def test_sidecar_key_never_in_argv_or_the_sidecar_log(tmp_path, monkeypatch):
    import sys

    port = _isolated_port(monkeypatch)
    script = tmp_path / "cli-proxy-api"
    script.write_text(
        f"#!{sys.executable}\n"
        "import socket, sys, time\n"
        "print('argv:', ' '.join(sys.argv), flush=True)\n"
        "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        f"s.bind(('127.0.0.1', {port})); s.listen(1); time.sleep(30)\n")
    script.chmod(0o755)
    manager = SidecarManager(tmp_path, binary_path=script)
    manager.ensure_config(KEY)
    assert manager.start()["running"] is True
    assert manager.stop()["running"] is False
    assert KEY not in manager.log_file.read_text(encoding="utf-8")


# ------------------------------------------------------------------ (b) the key route: authed, audited, this machine only
def test_muse_routes_fail_closed_without_an_auth_callback(tmp_path):
    # Mounted without the app's auth closure (and its session middleware),
    # the routes must refuse rather than serve the key / device code open.
    manager = SidecarManager(tmp_path)
    manager.ensure_config(KEY)
    client, _config_path = _client(tmp_path, manager, auth=None)
    key = client.get("/api/workers/muse/sidecar/key")
    assert key.status_code == 401 and KEY not in key.text
    assert client.get("/api/workers/muse/login").status_code == 401
    assert client.get("/api/workers/muse/sidecar").status_code == 401
    assert client.post("/api/workers/muse/sidecar/start", json={}).status_code == 401
    assert client.post("/api/workers/muse/login").status_code == 401


def test_key_route_refuses_a_secret_reference_outside_the_secrets_dir(tmp_path):
    # A hand-edited config pointing a Muse worker's api_key at an arbitrary
    # file must not turn the key route (or align) into a file reader: only
    # secrets/api_key_<worker_id> is a Muse worker's key.
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE-SECRET-VALUE\n")
    audits: list = []
    manager = SidecarManager(tmp_path)
    client, config_path = _client(tmp_path, manager, audits)
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han", "api_key": "w" * 32})
    raw = json.loads(config_path.read_text())
    raw["providers"][-1]["secrets"]["api_key"] = f"file:{outside}"
    config_path.write_text(json.dumps(raw))
    refused = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "muse-han"})
    assert refused.status_code == 409 and "OUTSIDE-SECRET-VALUE" not in refused.text
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 409 and "OUTSIDE-SECRET-VALUE" not in started.text
    assert "OUTSIDE-SECRET-VALUE" not in json.dumps(audits)


def test_failed_key_read_is_audited_without_the_key(tmp_path):
    audits: list = []
    manager = SidecarManager(tmp_path)
    manager.ensure_config(KEY)
    client, _config_path = _client(tmp_path, manager, audits)
    assert client.get("/api/workers/muse/sidecar/key",
                      params={"worker_id": "khong-co"}).status_code == 409
    assert audits[-1][0] == "muse_sidecar_key_read" and audits[-1][2] is False
    assert KEY not in json.dumps(audits)


def test_no_other_surface_carries_the_muse_key(tmp_path):
    # The create response issues the key once to its creator (designed); the
    # config, its backup, and the worker list must never carry the value.
    config_path = _config_file(tmp_path)
    report = wk.add_worker(config_path, {"type": "muse", "id": "muse-han", "api_key": KEY})
    assert report["api_key"] == KEY
    assert KEY not in config_path.read_text(encoding="utf-8")
    assert KEY not in Path(report["backup"]).read_text(encoding="utf-8")
    rows = wk.worker_rows(load_config(config_path), None, None, lambda wid: False)
    assert KEY not in json.dumps(rows)


# ------------------------------------------------------------------ (c) config perms + safety fields, hand-edited included
def test_align_tightens_loose_perms_even_when_content_is_aligned(tmp_path):
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config(KEY)
    os.chmod(manager.dir, 0o755)
    os.chmod(manager.config_path, 0o644)  # hand edit / editor rewrite loosened both
    assert manager.align_config([KEY]) is False  # content already aligned: no rewrite
    assert _mode(manager.config_path) == 0o600
    assert _mode(manager.dir) == 0o700


def test_ensure_config_tightens_perms_of_a_standing_config(tmp_path):
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config(KEY)
    os.chmod(manager.dir, 0o755)
    os.chmod(manager.config_path, 0o644)
    assert manager.ensure_config("j" * 32) == (manager.config_path, False)
    assert _mode(manager.config_path) == 0o600 and _mode(manager.dir) == 0o700
    assert manager.config_api_key() == KEY  # the standing key still stands


def test_config_write_is_0600_even_when_the_temp_file_preexists_loose(tmp_path):
    # os.open's mode only applies to a newly created file: a leftover (or
    # planted) config.yaml.tmp at 0644 must not become a 0644 config.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.dir.mkdir(parents=True)
    temp = manager.config_path.with_name(manager.config_path.name + ".tmp")
    temp.write_text("leftover")
    os.chmod(temp, 0o644)
    manager.ensure_config(KEY)
    assert _mode(manager.config_path) == 0o600 and _mode(manager.dir) == 0o700


def test_bare_start_forces_safety_fields_on_a_hand_edited_config(tmp_path, monkeypatch):
    import yaml

    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config(KEY)
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"].update({"host": "0.0.0.0", "port": 9999, "discovery": {"enabled": True}})
    data["management"].update({"allow-remote": True, "secret-key": "x",
                               "disable-control-panel": False})
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    os.chmod(manager.config_path, 0o644)
    started = manager.start()  # bare start: stored keys stand, safety must still be forced
    assert started["running"] is True
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["host"] == "127.0.0.1" and kept["server"]["port"] == port
    assert kept["server"]["discovery"] == {"enabled": False}
    assert kept["management"] == {"allow-remote": False, "secret-key": "",
                                  "disable-control-panel": True}
    assert kept["access"]["api-keys"] == [KEY]
    assert _mode(manager.config_path) == 0o600
    assert manager.stop()["running"] is False


def test_bare_start_refuses_a_keyless_standing_config(tmp_path, monkeypatch):
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)))
    manager.dir.mkdir(parents=True)
    manager.config_path.write_text("access: chuoi\n")
    with pytest.raises(SidecarError):
        manager.start()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ------------------------------------------------------------------ (d) device code: login state only, never a log or audit
def test_login_state_file_is_0600_and_the_code_never_reaches_the_sidecar_log(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Open https://auth.meta.com/device\nUser code: ABCD-1234\n", stderr="")

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=fake_run)
    manager.ensure_config(KEY)
    os.chmod(manager.dir, 0o755)
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["user_code"] == "ABCD-1234"
    assert _mode(manager.login_file) == 0o600
    assert _mode(manager.dir) == 0o700
    assert _mode(manager.log_file) == 0o600
    log_text = manager.log_file.read_text(encoding="utf-8")
    assert "ABCD-1234" not in log_text and "auth.meta.com" not in log_text
    assert manager.stop()["running"] is False


def test_device_code_never_in_an_audit_detail(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Open https://auth.meta.com/device\nUser code: ABCD-1234\n", stderr="")

    audits: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=fake_run)
    client, _config_path = _client(tmp_path, manager, audits)
    assert client.post("/api/workers/muse/login").status_code == 202
    manager._login_thread.join(timeout=5)
    assert client.get("/api/workers/muse/login").json()["user_code"] == "ABCD-1234"
    assert "ABCD-1234" not in json.dumps(audits)
    assert "auth.meta.com" not in json.dumps(audits)
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_a_model_id_equal_to_the_key_never_comes_back(tmp_path):
    # Whatever answers on the sidecar port controls the model list: a model
    # id carrying the key must not ride the health/probe answer back out.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config(KEY)
    routes = {("GET", BASE_URL + "/models"):
              (200, {"data": [{"id": KEY}, {"id": "muse-spark-1.3"}]})}
    health = asyncio.run(manager.check_login(session_factory=lambda: _FakeSession(routes)))
    assert health["logged_in"] is True and KEY not in json.dumps(health)
    probe = {("GET", BASE_URL + "/models"):
             (200, {"data": [{"id": KEY}, {"id": "muse-spark-1.3"}]}),
             ("POST", BASE_URL + "/chat/completions"):
             (200, {"choices": [{"message": {"content": "pong"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}})}
    probed = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": KEY, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(probe)))
    assert probed["ok"] is True and KEY not in json.dumps(probed)


def test_start_tightens_the_auth_dir(tmp_path, monkeypatch):
    # The auth dir holds the Meta credential the sidecar mints: after a
    # start it stands owner-only even when it pre-existed looser.
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    os.chmod(auth_dir, 0o755)
    manager = SidecarManager(tmp_path, auth_dir=auth_dir,
                             binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)))
    manager.ensure_config(KEY)
    assert manager.start()["running"] is True
    assert _mode(auth_dir) == 0o700
    assert manager.stop()["running"] is False


def test_a_refused_muse_create_never_echoes_the_key(tmp_path):
    # The worker_add audit detail and the error answer carry str(exc): a
    # refused create (short key, foreign gateway) must not echo the key.
    from poc.kaggle_worker.config import ConfigError

    config_path = _config_file(tmp_path)
    for body in ({"type": "muse", "id": "m1", "api_key": "short"},
                 {"type": "muse", "id": "m2", "api_key": KEY,
                  "base_url": "http://127.0.0.1:1412/v1"},
                 {"type": "muse", "id": "m3", "api_key": KEY, "models": ["gpt-5"]}):
        with pytest.raises(ConfigError) as caught:
            wk.add_worker(config_path, body)
        assert KEY not in str(caught.value) and "short" not in str(caught.value)


# ------------------------------------------------------------------ (e) the worker key at rest, like every other brand
class _FakeSealer:
    def seal(self, text: str) -> str:
        return text[::-1]

    def unseal(self, text: str) -> str:
        return text[::-1]


def test_muse_secret_file_is_0600_sealed_and_the_folder_0700(tmp_path):
    config_path = _config_file(tmp_path)
    sealed_key = "muse-sidecar-key-0123456789ab"  # reversed by the fake sealer: never plaintext
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han", "api_key": sealed_key},
                  sealer=_FakeSealer())
    key_file = tmp_path / "secrets" / "api_key_muse-han"
    assert _mode(key_file) == 0o600 and _mode(key_file.parent) == 0o700
    assert key_file.read_text().startswith(wk.SEALED_PREFIX)
    assert sealed_key not in key_file.read_text()
    assert wk.read_secret(key_file, sealer=_FakeSealer()) == sealed_key


def test_write_secret_is_0600_even_when_the_temp_file_preexists_loose(tmp_path):
    target = tmp_path / "secrets" / "api_key_x"
    target.parent.mkdir(parents=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_text("leftover")
    os.chmod(temp, 0o644)
    wk.write_secret(target, KEY)
    assert _mode(target) == 0o600 and _mode(target.parent) == 0o700

# ------------------------------------------------------------------ (f) no filesystem paths in muse answers (Pha 3 Viec 3-A)
def test_status_answer_carries_no_filesystem_path(tmp_path, monkeypatch):
    # The status answer is served to the browser: the binary's absolute
    # path (and any other local path) must not ride it — the form needs
    # installed/running, never where on disk the binary stands.
    _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    payload = json.dumps(manager.status())
    assert str(manager.binary) not in payload
    assert str(tmp_path) not in payload
    client, _cfg = _client(tmp_path, manager)
    body = client.get("/api/workers/muse/sidecar").json()
    assert str(tmp_path) not in json.dumps(body)


def test_os_error_reasons_in_sidecar_errors_carry_no_path(tmp_path, monkeypatch):
    # A filesystem failure (full disk, permission) surfaces as a 409 with
    # its reason — the reason must name the failure, not the local file
    # path the OSError was raised with.
    _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             auth_dir=tmp_path / "auth")
    secret_path = str(tmp_path / "muse-sidecar" / "config.yaml")

    def _boom_oserror(*_args, **_kwargs):
        raise OSError(28, "No space left on device", secret_path)

    monkeypatch.setattr(manager, "_start", _boom_oserror)
    with pytest.raises(SidecarError) as caught:
        manager.start(api_keys=[KEY])
    assert secret_path not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert "No space left on device" in str(caught.value)

    monkeypatch.setattr(manager, "_ensure_login_prerequisites", _boom_oserror)
    with pytest.raises(SidecarError) as caught:
        manager.begin_login()
    assert secret_path not in str(caught.value) and str(tmp_path) not in str(caught.value)
    assert "No space left on device" in str(caught.value)


def test_failed_login_detail_carries_no_local_path_or_key(tmp_path, monkeypatch):
    # --meta-login's output tail becomes the failed login's detail (login.json
    # + the login API answer): a binary echoing its config path or the client
    # key there must not put either into the answer.
    _isolated_port(monkeypatch)

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr=f"fatal: cannot read {tmp_path}/muse-sidecar/config.yaml (key {KEY})")

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             auth_dir=tmp_path / "auth", run_fn=fake_run)
    manager.ensure_config(KEY)
    manager.begin_login()
    manager._login_thread.join(timeout=10)
    final = manager.login_state()
    assert final["state"] == "failed"
    assert KEY not in final["detail"] and str(tmp_path) not in final["detail"]
    assert KEY not in manager.login_file.read_text()
    assert str(tmp_path) not in manager.login_file.read_text()
