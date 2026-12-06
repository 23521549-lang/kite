"""Muse worker (type "muse") and the CLIProxyAPI sidecar: config, worker CRUD, routes.

Nothing here touches the network or a real sidecar binary: the sidecar is a fake shell
script or canned HTTP answers, and a real run is still an open job (see
web/muse_sidecar.py). The web-level test reuses test_web's logged-in ``site`` fixture.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from poc.kaggle_worker.config import ConfigError, load_config
from poc.kaggle_worker.web import muse_sidecar
from poc.kaggle_worker.web import workers as wk
from poc.kaggle_worker.web import workers_api
from poc.kaggle_worker.web.muse_sidecar import (
    BASE_URL,
    PINNED_LINUX_AMD64_SHA256,
    PINNED_VERSION,
    SidecarError,
    SidecarManager,
    build_config,
    download_archive,
    download_url,
    install_archive,
    parse_login_output,
)
from tests.poc.kaggle_worker.test_launcher import raw_config
from tests.poc.kaggle_worker.test_web import signed_in, site  # noqa: F401  (fixture reuse)


# ------------------------------------------------------------------ fakes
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
    """aiohttp-shaped stand-in: canned answers keyed by (method, exact URL)."""

    def __init__(self, routes):
        self.routes = routes

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, timeout=None):
        status, payload = self.routes[("GET", url)]
        return _FakeResponse(status, payload)

    def post(self, url, headers=None, json=None, timeout=None):
        status, payload = self.routes[("POST", url)]
        return _FakeResponse(status, payload)


class _DownSession(_FakeSession):
    def get(self, url, headers=None, timeout=None):
        raise aiohttp.ClientError("boom")

    def post(self, url, headers=None, json=None, timeout=None):
        raise aiohttp.ClientError("boom")


def _free_port() -> int:
    """A loopback port nothing listens on right now (bind port 0, read it back, release).

    Tests point the sidecar at this port instead of the machine's real 8317, so a
    live sidecar on the dev machine can neither answer their probes nor refuse
    their fake binary's bind — the tests stay hermetic with the real sidecar up.
    """
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _isolated_port(monkeypatch) -> int:
    """Point the sidecar manager's port probe/bind checks at a free port for one test."""
    port = _free_port()
    monkeypatch.setattr(muse_sidecar, "DEFAULT_PORT", port)
    return port


def _config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    return path


def _fake_binary(tmp_path: Path) -> Path:
    script = tmp_path / "cli-proxy-api"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    return script


def _fake_tarball(tmp_path: Path, content: bytes = b"fake-binary") -> tuple[Path, str]:
    archive = tmp_path / "cli.tar.gz"
    member = tarfile.TarInfo("cli-proxy-api")
    member.size = len(content)
    with tarfile.open(archive, "w:gz") as bundle:
        bundle.addfile(member, io.BytesIO(content))
    return archive, hashlib.sha256(archive.read_bytes()).hexdigest()


# ------------------------------------------------------------------ sidecar: config + install
def test_muse_config_is_the_v8_nested_layout():
    assert build_config("k" * 32) == {
        "config-version": 8,
        "server": {"host": "127.0.0.1", "port": 8317, "discovery": {"enabled": False}},
        "management": {"allow-remote": False, "secret-key": "", "disable-control-panel": True},
        "access": {"api-keys": ["k" * 32]},
        "oauth": {"auth-dir": "~/.cli-proxy-api"},
    }
    with pytest.raises(SidecarError):
        build_config("short")


def test_download_url_uses_the_pinned_release_naming():
    assert download_url(PINNED_VERSION) == (
        "https://github.com/router-for-me/CLIProxyAPI/releases/download/v8.1.8/"
        "CLIProxyAPI_8.1.8_linux_amd64.tar.gz")
    assert PINNED_LINUX_AMD64_SHA256 == "3043da238fe86cd336dc8d30eed727a0ce3e0d30c7f9ee014a50576b2f11c6c8"


def test_install_verifies_the_hash_and_refuses_a_wrong_binary(tmp_path):
    archive, sha = _fake_tarball(tmp_path)
    with pytest.raises(SidecarError, match="SHA-256 không khớp"):
        install_archive(archive, tmp_path / "dest", "0" * 64)
    binary = install_archive(archive, tmp_path / "dest", sha)
    assert binary.read_bytes() == b"fake-binary" and binary.stat().st_mode & 0o111
    empty = tmp_path / "empty.tar.gz"
    with tarfile.open(empty, "w:gz") as bundle:
        bundle.addfile(tarfile.TarInfo("other"), io.BytesIO(b"x"))
    with pytest.raises(SidecarError, match="không có binary"):
        install_archive(empty, tmp_path / "dest2", hashlib.sha256(empty.read_bytes()).hexdigest())


def test_download_refuses_an_unpinned_version_without_its_published_hash(tmp_path):
    with pytest.raises(SidecarError, match="hash"):
        download_archive("9.9.9", tmp_path)


def test_parse_login_output_only_trusts_a_labelled_code():
    parsed = parse_login_output("Open https://auth.meta.com/device\nUser code: ABCD-1234\nwaiting…\n")
    assert parsed["login_url"] == "https://auth.meta.com/device" and parsed["user_code"] == "ABCD-1234"
    unparsed = parse_login_output("something happened\nhttps://example.com/x\n")
    assert unparsed["user_code"] is None and "something happened" in unparsed["raw_tail"]


# ------------------------------------------------------------------ sidecar: manager
def test_manager_config_is_0600_and_never_overwritten(tmp_path):
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    path, created = manager.ensure_config("k" * 32)
    assert created and path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert manager.config_api_key() == "k" * 32
    assert manager.ensure_config("j" * 32) == (path, False)  # the first key stands
    assert manager.config_api_key() == "k" * 32


def test_manager_status_without_a_binary(tmp_path, monkeypatch):
    _isolated_port(monkeypatch)  # never probe the machine's real 8317
    status = SidecarManager(tmp_path).status()
    assert status == {"installed": False, "pinned_version": PINNED_VERSION,
                      "running": False, "pid": None, "port_open": False,
                      "config_exists": False, "auth_dir_exists": False,
                      "login": "unknown", "base_url": BASE_URL}


def test_manager_start_and_stop_with_a_fake_binary(tmp_path):
    manager = SidecarManager(tmp_path, binary_path=_fake_binary(tmp_path))
    with pytest.raises(SidecarError, match="chưa có cấu hình"):
        manager.start()
    manager.ensure_config("k" * 32)
    started = manager.start(wait_port=False)
    assert started["running"] and started["pid"]
    assert manager.start(wait_port=False)["pid"] == started["pid"]  # already up: no second process
    assert manager.stop()["running"] is False and manager._pid() is None


def test_manager_start_refuses_without_a_binary(tmp_path):
    with pytest.raises(SidecarError, match="chưa cài sidecar"):
        SidecarManager(tmp_path).start()


def test_begin_login_records_the_code_then_done(tmp_path, monkeypatch):
    def fake_run(cmd, **kwargs):
        assert "--meta-login" in cmd
        return subprocess.CompletedProcess(cmd, 0,
                                           stdout="Open https://auth.meta.com/device\n"
                                                  "User code: ABCD-1234\n",
                                           stderr="")

    # begin_login starts the sidecar first, so the fake binary must listen.
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=fake_run)
    manager.ensure_config("k" * 32)
    assert manager.begin_login()["state"] in ("waiting", "done")  # a fast fake may finish already
    manager._login_thread.join(timeout=5)
    state = manager.login_state()
    assert state["state"] == "done" and state["login_url"] == "https://auth.meta.com/device"
    assert state["user_code"] == "ABCD-1234"
    assert manager.config_api_key() == "k" * 32  # a standing key is reused, never rotated
    assert manager.status()["running"] is True
    assert manager.stop()["running"] is False


def test_begin_login_refuses_without_a_binary(tmp_path):
    manager = SidecarManager(tmp_path)
    with pytest.raises(SidecarError, match="chưa cài sidecar"):
        manager.begin_login()
    assert not manager.config_path.exists()  # no binary: nothing is bootstrapped


def test_begin_login_bootstraps_key_config_and_sidecar_on_first_use(tmp_path, monkeypatch):
    # First press of "Đăng nhập Meta" on a fresh machine: no config, no key, no
    # Muse worker yet. begin_login must mint the sidecar key, write the v8
    # config, start the sidecar, and only then run --meta-login — refusing
    # with "chưa có cấu hình" here was a dead end (the config only appeared
    # after a worker existed, and the form needs the login before that).
    import yaml

    port = _isolated_port(monkeypatch)

    def fake_run(cmd, **kwargs):
        assert "--meta-login" in cmd
        assert Path(cmd[cmd.index("--config") + 1]).is_file()  # config stands before login
        return subprocess.CompletedProcess(cmd, 0,
                                           stdout="Open https://auth.meta.com/device\n"
                                                  "User code: ABCD-1234\n",
                                           stderr="")

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=fake_run)
    popen_calls: list[list[str]] = []
    real_popen = manager._popen

    def spy_popen(cmd, **kwargs):
        popen_calls.append(list(cmd))
        return real_popen(cmd, **kwargs)

    manager._popen = spy_popen
    assert not manager.config_path.exists() and manager.config_api_key() is None
    state = manager.begin_login()
    assert state["state"] in ("waiting", "done")  # a fast fake may finish already
    manager._login_thread.join(timeout=5)
    final = manager.login_state()
    assert final["state"] == "done" and final["user_code"] == "ABCD-1234"
    # The v8 config and its key now stand, with the usual protections.
    assert manager.config_path.stat().st_mode & 0o777 == 0o600
    assert manager.config_path.parent.stat().st_mode & 0o777 == 0o700
    key = manager.config_api_key()
    assert key is not None and len(key) >= 24
    data = yaml.safe_load(manager.config_path.read_text())
    assert data["config-version"] == 8
    assert data["server"] == {"host": "127.0.0.1", "port": port, "discovery": {"enabled": False}}
    assert data["management"] == {"allow-remote": False, "secret-key": "",
                                  "disable-control-panel": True}
    assert data["access"]["api-keys"] == [key]
    assert data["oauth"]["auth-dir"] == str(manager.auth_dir)
    # The sidecar was started (one server spawn, no --meta-login) and is up.
    server_spawns = [c for c in popen_calls if "--meta-login" not in c]
    assert len(server_spawns) == 1
    status = manager.status()
    assert status["running"] is True and status["pid"] and status["port_open"] is True
    assert status["config_exists"] is True
    # The minted key is never handed back or recorded in the login state.
    assert key not in json.dumps(state) and key not in json.dumps(final)
    # A second press reuses the standing key and the running sidecar.
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.config_api_key() == key
    assert len([c for c in popen_calls if "--meta-login" not in c]) == 1
    assert manager.stop()["running"] is False


def test_begin_login_regenerates_a_keyless_config(tmp_path, monkeypatch):
    # A config file that stands but holds no client key (hand-edited, or an
    # unsafe host) must not dead-end the login either: the bootstrap mints a
    # key and regenerates the config with the safety fields forced back.
    import yaml

    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_fake_login_run)
    manager.dir.mkdir(parents=True)
    manager.config_path.write_text(yaml.safe_dump(
        {"config-version": 8, "server": {"host": "0.0.0.0", "port": 9999},
         "access": {"api-keys": []}}, sort_keys=False))
    assert manager.config_api_key() is None
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    key = manager.config_api_key()
    assert key is not None and len(key) >= 24
    data = yaml.safe_load(manager.config_path.read_text())
    assert data["server"]["host"] == "127.0.0.1" and data["server"]["port"] == port
    assert data["server"]["discovery"] == {"enabled": False}
    assert data["management"] == {"allow-remote": False, "secret-key": "",
                                  "disable-control-panel": True}
    assert data["access"]["api-keys"] == [key]
    assert manager.stop()["running"] is False


def test_begin_login_forces_safety_fields_on_a_standing_config(tmp_path, monkeypatch):
    # begin_login auto-starts the sidecar now, so a hand-edited unsafe config
    # (host 0.0.0.0, discovery on) must not be started as-is: the aligned
    # start forces the safety fields back without rotating the standing key.
    import yaml

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=_fake_login_run)
    manager.ensure_config("k" * 32)
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"]["host"] = "0.0.0.0"
    data["server"]["discovery"] = {"enabled": True}
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.config_api_key() == "k" * 32  # key stands, only safety was forced
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["host"] == "127.0.0.1"
    assert kept["server"]["discovery"] == {"enabled": False}
    assert manager.stop()["running"] is False


def test_begin_login_publishes_the_code_before_the_process_exits(tmp_path, monkeypatch):
    # --meta-login prints its code and then waits for the owner: the code must
    # reach login_state while the process is still running, not only at exit.
    read_fd, write_fd = os.pipe()
    snapshots: list[dict] = []

    class _StreamingProc:
        def __init__(self):
            self.stdout = os.fdopen(read_fd, "rb", buffering=0)
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode or 0

        def kill(self):
            self.returncode = -9

    # begin_login starts the sidecar first: the server spawn goes to the real
    # listening binary, only the --meta-login spawn is the streaming stub.
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)))

    def fake_popen(cmd, **kwargs):
        if "--meta-login" not in cmd:
            return subprocess.Popen(cmd, **kwargs)
        proc = _StreamingProc()

        def feed():
            with os.fdopen(write_fd, "w", buffering=1) as stream:
                stream.write("Open https://auth.meta.com/device\n")
                stream.write("User code: WXYZ-9876\n")
                time.sleep(1.0)  # the owner is typing the code; process still running
                snapshots.append(manager.login_state())
                proc.returncode = 0

        threading.Thread(target=feed, daemon=True).start()
        return proc

    manager._popen = fake_popen
    manager.ensure_config("k" * 32)
    manager.begin_login()
    manager._login_thread.join(timeout=10)
    assert snapshots and snapshots[0]["state"] == "code_ready"
    assert snapshots[0]["user_code"] == "WXYZ-9876"
    assert snapshots[0]["login_url"] == "https://auth.meta.com/device"
    assert manager.login_state()["state"] == "done"
    assert manager.stop()["running"] is False


def _streaming_login_binary(tmp_path: Path, port: int) -> Path:
    """A fake sidecar binary with both modes begin_login drives: without
    --meta-login it listens on ``port`` like the server; with --meta-login it
    records its argv, prints the real device-code wording, then waits (like
    the real flow waiting for the owner) before exiting 0."""
    import sys

    script = tmp_path / "cli-proxy-api"
    script.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "*--meta-login*)\n"
        "printf '%s' \"$*\" > \"$(dirname \"$0\")/login-argv.txt\"\n"
        "echo 'Open https://auth.meta.com/oauth/device/?code=STRM-4242'\n"
        "echo 'Then enter this code: STRM-4242'\n"
        "sleep 4\n"
        "echo 'login complete'\n"
        ";;\n"
        "*)\n"
        f"exec {sys.executable} -c \"import socket, time; s = socket.socket(); "
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
        f"s.bind(('127.0.0.1', {port})); s.listen(1); time.sleep(30)\"\n"
        ";;\n"
        "esac\n")
    script.chmod(0o755)
    return script


def test_begin_login_streams_the_code_from_a_real_binary_script(tmp_path, monkeypatch):
    # No injected popen/run_fn: the manager spawns the script through the real
    # subprocess path (server first, then --meta-login) and must publish
    # code_ready while the login process is still waiting.
    manager = SidecarManager(tmp_path, binary_path=_streaming_login_binary(tmp_path, _isolated_port(monkeypatch)))
    manager.ensure_config("k" * 32)
    manager.begin_login()
    deadline = time.monotonic() + 5
    snapshot: dict = {}
    while time.monotonic() < deadline:
        snapshot = manager.login_state()
        if snapshot.get("state") == "code_ready":
            break
        time.sleep(0.05)
    assert snapshot.get("state") == "code_ready", snapshot
    assert snapshot["user_code"] == "STRM-4242"
    assert snapshot["login_url"] == "https://auth.meta.com/oauth/device/?code=STRM-4242"
    assert manager._login_thread.is_alive()  # the code arrived before the process exited
    manager._login_thread.join(timeout=10)
    assert manager.login_state()["state"] == "done"
    assert "--meta-login" in (tmp_path / "login-argv.txt").read_text()
    assert manager.stop()["running"] is False


def test_begin_login_rotates_the_code_after_the_rotate_interval(tmp_path, monkeypatch):
    # The binary's code lives 600 s; the manager rotates it every 60 s by
    # restarting --meta-login (here the interval is shortened for the test).
    spawns: list[str] = []

    def make_proc(code, finish):
        read_fd, write_fd = os.pipe()

        class _Proc:
            def __init__(self):
                self.stdout = os.fdopen(read_fd, "rb", buffering=0)
                self.returncode = None

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode or 0

            def kill(self):
                self.returncode = -9

        proc = _Proc()

        def feed():
            with os.fdopen(write_fd, "w", buffering=1) as stream:
                stream.write("Open https://auth.meta.com/oauth/device/?code=" + code + "\n")
                stream.write(f"Then enter this code: {code}\n")
                if finish:
                    proc.returncode = 0
                else:
                    time.sleep(30)  # still waiting for the owner when rotation kills it

        threading.Thread(target=feed, daemon=True).start()
        return proc

    queue = [("AAAA-1111", False), ("BBBB-2222", True)]

    def fake_popen(cmd, **kwargs):
        if "--meta-login" not in cmd:
            # begin_login starts the sidecar first: real spawn of the listener.
            return subprocess.Popen(cmd, **kwargs)
        code, finish = queue.pop(0)
        spawns.append(code)
        return make_proc(code, finish)

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             popen=fake_popen, code_rotate_seconds=0.3)
    manager.ensure_config("k" * 32)
    manager.begin_login()
    deadline = time.monotonic() + 10
    seen_first = False
    while time.monotonic() < deadline:
        state = manager.login_state()
        if state.get("user_code") == "AAAA-1111":
            seen_first = True
        if state.get("state") == "done":
            break
        time.sleep(0.05)
    manager._login_thread.join(timeout=10)
    assert seen_first  # the first code was published before rotation
    assert spawns == ["AAAA-1111", "BBBB-2222"]  # rotation spawned a fresh login
    final = manager.login_state()
    assert final["state"] == "done" and final["user_code"] == "BBBB-2222"
    assert manager.stop()["running"] is False


def _models_routes(status=200, models=("muse-spark-1.3",)):
    return {("GET", BASE_URL + "/models"):
            (status, {"data": [{"id": m} for m in models]})}


def test_published_code_carries_its_rotation_expiry(tmp_path, monkeypatch):
    # The form counts the code down from the server's expiry when one is
    # published (metaLoginLogic.codeExpiryFromState). Without it the form
    # counts 60 s from when IT first sees the code, so closing/reopening
    # the modal or reloading the page restarts the countdown at ~60 while
    # the server rotates the code on its own clock — the owner can type a
    # code that dies seconds later (Pha 3 Viec 3-A attacks 3/4).
    manager = SidecarManager(tmp_path, binary_path=_streaming_login_binary(tmp_path, _isolated_port(monkeypatch)),
                             code_rotate_seconds=45.0)
    manager.ensure_config("k" * 32)
    before = time.time()
    manager.begin_login()
    deadline = time.monotonic() + 5
    snapshot: dict = {}
    while time.monotonic() < deadline:
        snapshot = manager.login_state()
        if snapshot.get("state") == "code_ready":
            break
        time.sleep(0.05)
    after = time.time()
    assert snapshot.get("state") == "code_ready", snapshot
    expires = snapshot.get("code_expires_at")
    assert isinstance(expires, (int, float)), snapshot
    assert before + 45 - 2 <= expires <= after + 45 + 2
    assert expires > time.time() + 40  # a reopened form still sees most of the window
    manager._login_thread.join(timeout=10)
    assert manager.stop()["running"] is False


def test_login_state_reports_a_stale_session_as_failed(tmp_path):
    # Kite restarted mid-login: login.json still says code_ready/waiting
    # but this manager never started a login thread — the session is dead.
    # Reporting it as live leaves the form polling a corpse forever (the
    # code never rotates, health never confirms); report it failed with
    # the reason so the form offers Lấy mã mới (Pha 3 Viec 3-A).
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    for stale in ("code_ready", "waiting"):
        manager._write_login_state({"state": stale, "login_url": "https://auth.meta.com/device",
                                    "user_code": "ABCD-1234"})
        fresh = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")  # a restarted Kite
        state = fresh.login_state()
        assert state["state"] == "failed", state
        assert "khởi động lại" in state["detail"]
        assert fresh.status()["login"] == "failed"


def test_begin_login_kills_a_stale_login_process(tmp_path, monkeypatch):
    # A --meta-login process orphaned by a Kite restart keeps polling Meta
    # for a code nobody displays. A new login must retire it first, so
    # exactly one login process stands (Pha 3 Viec 3-A attack 7).
    import sys as _sys

    port = _isolated_port(monkeypatch)
    script = tmp_path / "cli-proxy-api"
    script.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in\n"
        "*--meta-login*)\n"
        "echo 'Open https://auth.meta.com/oauth/device/?code=ORPH-9999'\n"
        "echo 'Then enter this code: ORPH-9999'\n"
        "sleep 30\n"
        ";;\n"
        "*)\n"
        f"exec {_sys.executable} -c \"import socket, time; s = socket.socket(); "
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
        f"s.bind(('127.0.0.1', {port})); s.listen(1); time.sleep(30)\"\n"
        ";;\n"
        "esac\n")
    script.chmod(0o755)
    monkeypatch.setattr(muse_sidecar, "LOGIN_TIMEOUT_SECONDS", 3.0)
    manager = SidecarManager(tmp_path, binary_path=script, code_rotate_seconds=60.0)
    manager.ensure_config("k" * 32)
    orphan = subprocess.Popen([str(script), "--config", str(manager.config_path), "--meta-login"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert orphan.poll() is None
        manager.begin_login()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline and orphan.poll() is None:
            time.sleep(0.05)
        assert orphan.poll() is not None, "stale --meta-login process still stands"
        assert orphan.returncode != 0  # retired by the manager, not exited on its own
        manager._login_thread.join(timeout=10)
        assert manager.login_state()["state"] == "failed"  # the shortened session timed out
    finally:
        if orphan.poll() is None:
            orphan.kill()
        manager.stop()


def test_check_login_reports_logged_in_401_and_down(tmp_path):
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    logged_in = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes())))
    assert logged_in["logged_in"] is True and logged_in["email"] is None
    assert logged_in["models"] == ["muse-spark-1.3"]
    denied = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(status=401, models=()))))
    assert denied == {"ok": False, "logged_in": False, "reachable": True, "email": None,
                      "detail": "sidecar từ chối khóa — khóa không khớp cấu hình sidecar"}
    down = asyncio.run(manager.check_login(session_factory=lambda: _DownSession({})))
    assert down["logged_in"] is False and down["reachable"] is False and down["email"] is None


def test_check_login_returns_the_meta_email_from_the_token_store(tmp_path):
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    (auth_dir / "meta.json").write_text(json.dumps({"account": {"email": "han@example.com"}}))
    manager = SidecarManager(tmp_path, auth_dir=auth_dir)
    manager.ensure_config("k" * 32)
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes())))
    assert result["logged_in"] is True and result["email"] == "han@example.com"
    # A token store without an email reads as "no email", not a guessed one.
    (auth_dir / "meta.json").write_text(json.dumps({"account": {"user": "han"}}))
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes())))
    assert result["email"] is None
    # A malformed address is not an email either.
    (auth_dir / "meta.json").write_text(json.dumps({"email": "khong-phai-email"}))
    assert SidecarManager(tmp_path, auth_dir=auth_dir).account_email() is None


def test_check_login_empty_model_list_means_not_logged_in(tmp_path):
    # The live sidecar answers 200 {"data":[]} before any Meta login (checked
    # 2026-12-02): an empty list is not a login.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(models=()))))
    assert result["logged_in"] is False and result["ok"] is False and result["reachable"] is True
    assert result["models"] == [] and result["email"] is None
    assert "chưa đăng nhập Meta" in result["detail"]
    # Models that are not Muse models are not login evidence either.
    other = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(models=("gpt-5",)))))
    assert other["logged_in"] is False and "chưa đăng nhập Meta" in other["detail"]


def test_check_login_credential_in_auth_dir_means_logged_in(tmp_path):
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    (auth_dir / "kv.db").write_bytes(b"not-a-credential")  # pre-login the dir holds only kv.db
    manager = SidecarManager(tmp_path, auth_dir=auth_dir)
    manager.ensure_config("k" * 32)
    empty = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(models=()))))
    assert empty["logged_in"] is False  # kv.db alone proves nothing
    (auth_dir / "meta.json").write_text(json.dumps({"access_token": "t" * 16}))
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(models=()))))
    assert result["logged_in"] is True and result["ok"] is True and result["email"] is None
    # A credential document that also carries the account email: logged in, email read.
    (auth_dir / "meta.json").write_text(json.dumps(
        {"access_token": "t" * 16, "account": {"email": "han@example.com"}}))
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _FakeSession(_models_routes(models=()))))
    assert result["logged_in"] is True and result["email"] == "han@example.com"


def test_check_login_unrelated_json_in_auth_dir_is_not_a_meta_login(tmp_path):
    # A JSON document counts as a Meta credential only when it holds a token/key
    # field and identifies as Meta's (by identity field, meta-named key, or file
    # name): an unrelated settings file or another provider's credential sharing
    # the auth dir must not read as a Meta login.
    auth_dir = tmp_path / "auth"
    auth_dir.mkdir()
    manager = SidecarManager(tmp_path, auth_dir=auth_dir)
    manager.ensure_config("k" * 32)

    def logged_in():
        return asyncio.run(manager.check_login(
            session_factory=lambda: _FakeSession(_models_routes(models=()))))["logged_in"]

    (auth_dir / "settings.json").write_text(json.dumps({"theme": "dark"}))
    assert logged_in() is False
    (auth_dir / "meta.json").write_text(json.dumps({"access_token": "short"}))  # too short to be a token
    assert logged_in() is False
    (auth_dir / "claude.json").write_text(json.dumps({"type": "claude", "access_token": "t" * 16}))
    assert logged_in() is False  # another provider's credential, same auth dir
    (auth_dir / "claude.json").write_text(json.dumps({"type": "meta", "access_token": "t" * 16}))
    assert logged_in() is True  # identity field says Meta, even in a non-meta-named file


def test_check_login_survives_a_malformed_models_answer(tmp_path):
    # A reachable sidecar answering non-JSON (or JSON of another shape) must be
    # reported safely, never raised into the health route.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    for payload in ("not json at all", ["muse-spark-1.3"]):
        result = asyncio.run(manager.check_login(
            session_factory=lambda: _FakeSession({("GET", BASE_URL + "/models"): (200, payload)})))
        assert result["logged_in"] is False and result["ok"] is False and result["reachable"] is True
        assert "không đọc được" in result["detail"] and result["models"] == []


def test_manager_default_auth_dir_lives_inside_the_sidecar_dir(tmp_path):
    import yaml

    manager = SidecarManager(tmp_path)
    assert manager.auth_dir == tmp_path / "muse-sidecar" / "auth"
    path, created = manager.ensure_config("k" * 32)
    assert created
    assert yaml.safe_load(path.read_text())["oauth"]["auth-dir"] == str(tmp_path / "muse-sidecar" / "auth")
    assert manager.status()["auth_dir_exists"] is False
    (tmp_path / "muse-sidecar" / "auth").mkdir()
    (tmp_path / "muse-sidecar" / "auth" / "meta.json").write_text(
        json.dumps({"account": {"email": "han@example.com"}}))
    assert manager.status()["auth_dir_exists"] is True
    assert manager.account_email() == "han@example.com"  # no explicit auth_dir needed


def test_manager_auth_dir_follows_the_config_on_disk(tmp_path):
    custom = tmp_path / "elsewhere" / "auth"
    SidecarManager(tmp_path, auth_dir=custom).ensure_config("k" * 32)
    # A later manager without an override reads oauth.auth-dir back from the config.
    assert SidecarManager(tmp_path).auth_dir == custom


def test_align_config_rewrites_a_stale_key_and_keeps_other_settings(tmp_path):
    import yaml

    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("o" * 32)  # independent install-time key, no worker yet
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"]["server-id"] = "sidecar-added-this"
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    assert manager.align_config(["k" * 32]) is True
    assert manager.config_api_keys() == ["k" * 32] and manager.config_api_key() == "k" * 32
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["server-id"] == "sidecar-added-this"
    assert kept["oauth"]["auth-dir"] == str(tmp_path / "auth")
    assert manager.align_config(["k" * 32]) is False  # already aligned: no rewrite
    assert manager.align_config(["k" * 32, "j" * 32]) is True
    assert manager.config_api_keys() == ["k" * 32, "j" * 32]
    with pytest.raises(SidecarError):
        manager.align_config([])
    with pytest.raises(SidecarError):
        manager.align_config(["short"])


def test_start_with_worker_keys_restarts_a_sidecar_holding_a_stale_key(tmp_path):
    manager = SidecarManager(tmp_path, binary_path=_fake_binary(tmp_path))
    manager.ensure_config("o" * 32)
    first = manager.start(wait_port=False)
    assert first["running"] and manager.config_api_keys() == ["o" * 32]
    aligned = manager.start(api_keys=["k" * 32], wait_port=False)
    assert aligned["running"] and aligned["pid"] != first["pid"]  # restarted on the new key
    assert manager.config_api_keys() == ["k" * 32]
    again = manager.start(api_keys=["k" * 32], wait_port=False)
    assert again["pid"] == aligned["pid"]  # aligned already: no second restart
    assert manager.stop()["running"] is False


def test_pid_file_pointing_at_another_process_is_not_the_sidecar(tmp_path):
    # After a crash the sidecar's pid can be reused by an unrelated process:
    # the pid file alone must not make status report "running" or stop()
    # kill the stranger. Only a cmdline naming cli-proxy-api counts.
    stranger = subprocess.Popen(["sleep", "30"])
    try:
        manager = SidecarManager(tmp_path)
        manager.dir.mkdir(parents=True, exist_ok=True)
        manager.pid_file.write_text(str(stranger.pid))
        status = manager.status()
        assert status["running"] is False and status["pid"] is None
        assert status["port_open"] is False
        assert manager.stop()["running"] is False
        assert stranger.poll() is None  # stop() did not kill the reused pid
    finally:
        stranger.terminate()
        stranger.wait(timeout=5)


def test_start_refuses_when_another_instance_holds_the_port(tmp_path, monkeypatch):
    # The port is machine-global: another instance holding it must make
    # start() fail clearly, never report the stranger's listener as ours.
    import socket

    port = _isolated_port(monkeypatch)
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    holder.bind(("127.0.0.1", port))
    holder.listen(1)
    try:
        manager = SidecarManager(tmp_path, binary_path=_fake_binary(tmp_path))
        manager.ensure_config("k" * 32)
        with pytest.raises(SidecarError, match="đang bị tiến trình khác"):
            manager.start()
        assert manager._proc is None and not manager.pid_file.exists()
        status = manager.status()
        assert status["running"] is False and status["port_open"] is False
    finally:
        holder.close()


def test_start_reports_a_sidecar_that_dies_during_startup(tmp_path, monkeypatch):
    _isolated_port(monkeypatch)
    script = tmp_path / "cli-proxy-api"
    script.write_text("#!/bin/sh\nexit 1\n")
    script.chmod(0o755)
    manager = SidecarManager(tmp_path, binary_path=script)
    manager.ensure_config("k" * 32)
    with pytest.raises(SidecarError, match="đã thoát ngay"):
        manager.start(timeout=5)
    assert manager._proc is None and not manager.pid_file.exists()
    assert manager.status()["running"] is False


def test_align_config_regenerates_a_malformed_config(tmp_path):
    # The docstring promise: a malformed config is regenerated, never raised
    # on (the start route only handles SidecarError).
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("o" * 32)
    manager.config_path.write_text("access: [unclosed\n  bad: : :\n")
    assert manager.config_api_keys() == []  # broken YAML reads as no keys
    assert manager.align_config(["k" * 32]) is True
    assert manager.config_api_keys() == ["k" * 32]
    manager.config_path.write_text("access: chuoi\n")  # access is not a mapping
    assert manager.config_api_keys() == []
    assert manager.align_config(["k" * 32]) is True
    assert manager.config_api_keys() == ["k" * 32]
    assert manager.align_config(["k" * 32]) is False  # regenerated config is aligned


def test_align_config_forces_the_safety_fields_back(tmp_path):
    # Align is the only place Kite rewrites this config: a hand-edited
    # host 0.0.0.0 / allow-remote / control panel must not survive it, even
    # when the keys already match.
    import yaml

    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"]["host"] = "0.0.0.0"
    data["server"]["discovery"] = {"enabled": True}
    data["management"].update({"allow-remote": True, "secret-key": "x",
                               "disable-control-panel": False})
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    assert manager.align_config(["k" * 32]) is True  # keys match, safety does not: rewrite
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["host"] == "127.0.0.1" and kept["server"]["port"] == 8317
    assert kept["server"]["discovery"]["enabled"] is False
    assert kept["management"] == {"allow-remote": False, "secret-key": "",
                                  "disable-control-panel": True}
    assert kept["access"]["api-keys"] == ["k" * 32]
    assert manager.align_config(["k" * 32]) is False  # safe and aligned: no rewrite


# ------------------------------------------------------------------ workers.py: the muse type
def test_adding_a_muse_worker_writes_a_0600_key_and_a_sidecar_relay(tmp_path):
    path = _config_file(tmp_path)
    report = wk.add_worker(path, {"type": "muse", "id": "muse-han"})
    assert report["added"] == "muse-han" and report["type"] == "muse"
    assert report["restart_needed"] is True and len(report["api_key"]) >= 32
    assert str(path.with_name("config.json.bak-" )) in str(report["backup"])
    key_file = tmp_path / "secrets" / "api_key_muse-han"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert wk.read_secret(key_file) == report["api_key"]
    provider = load_config(path).providers[-1]
    assert provider.relay.kind == "openai" and provider.relay.base_url == BASE_URL
    assert (provider.relay.price_in, provider.relay.price_out) == (0, 0)
    assert list(provider.model_ids) == ["muse-spark-1.3", "muse-wonder-1.0"]
    assert wk.brand_for(provider) == "Meta (Muse)"


def test_muse_create_honors_the_supplied_sidecar_key_and_address(tmp_path):
    # Form Meta điền sẵn key sidecar + địa chỉ gateway: key gửi kèm thành key
    # của worker (sidecar đã chấp nhận key đó), địa chỉ đúng 8317 được nhận,
    # key ngắn hơn 24 ký tự và gateway lạ đều bị từ chối kèm lý do.
    path = _config_file(tmp_path)
    supplied = "s" * 32
    report = wk.add_worker(path, {"type": "muse", "id": "muse-han",
                                  "api_key": supplied, "base_url": BASE_URL + "/"})
    assert report["api_key"] == supplied
    assert wk.read_secret(tmp_path / "secrets" / "api_key_muse-han") == supplied
    assert load_config(path).providers[-1].relay.base_url == BASE_URL
    with pytest.raises(ConfigError, match="ít nhất 24 ký tự"):
        wk.add_worker(path, {"type": "muse", "id": "m2", "api_key": "ngan"})
    with pytest.raises(ConfigError, match="địa chỉ gateway phải là địa chỉ sidecar"):
        wk.add_worker(path, {"type": "muse", "id": "m3", "base_url": "http://127.0.0.1:1412/v1"})


def test_connection_muse_uses_the_gateway_address_from_the_form():
    # "Thử kết nối" của form Meta gửi địa chỉ + key + model trong form: probe
    # phải gọi đúng địa chỉ đó, không ép về 8317 khi form ghi địa chỉ khác.
    custom = "http://127.0.0.1:9999/v1"
    routes = {("GET", custom + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
              ("POST", custom + "/chat/completions"):
              (200, {"choices": [{"message": {"content": "pong"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}})}
    result = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": "k" * 32, "base_url": custom, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is True and result["model_ok"] is True


def test_muse_worker_rejects_contributor_unknown_and_duplicate_ids(tmp_path):
    path = _config_file(tmp_path)
    with pytest.raises(ConfigError, match="chỉ dùng model Standard"):
        wk.add_worker(path, {"type": "muse", "id": "m1", "models": ["muse-spark-1.3-contributor"]})
    with pytest.raises(ConfigError, match="chỉ dùng model Standard"):
        wk.add_worker(path, {"type": "muse", "id": "m1", "models": ["gpt-5"]})
    wk.add_worker(path, {"type": "muse", "id": "muse-han"})
    with pytest.raises(ConfigError, match="đã có"):
        wk.add_worker(path, {"type": "muse", "id": "muse-han"})
    assert not (tmp_path / "secrets" / "api_key_m1").exists()  # a refused worker writes no key


def test_updating_a_muse_worker_keeps_the_sidecar_address_and_price(tmp_path):
    path = _config_file(tmp_path)
    wk.add_worker(path, {"type": "muse", "id": "muse-han"})
    assert wk.update_worker(path, "muse-han", {"label": "Muse của Thuận"})["updated"] == "muse-han"
    assert wk.update_worker(path, "muse-han", {"models": ["muse-wonder-1.0"]})["updated"] == "muse-han"
    assert list(load_config(path).providers[-1].model_ids) == ["muse-wonder-1.0"]
    for forbidden in ({"base_url": "https://api.meta.ai/v1"}, {"price_in": 1.25},
                      {"price_out": 4.25}, {"api_key": "k" * 32}, {"owner": "x"}):
        with pytest.raises(ConfigError):
            wk.update_worker(path, "muse-han", forbidden)


def test_removing_a_muse_worker_removes_its_key_file(tmp_path):
    path = _config_file(tmp_path)
    wk.add_worker(path, {"type": "muse", "id": "muse-han"})
    key_file = tmp_path / "secrets" / "api_key_muse-han"
    assert wk.remove_worker(path, "muse-han")["restart_needed"] is True
    assert not key_file.exists() and len(load_config(path).providers) == 1


def test_provider_types_still_lists_only_the_four_generic_form_types():
    # Pinned by test_web.py: the Muse form is its own sidecar flow, not the API-key form.
    assert [t["type"] for t in wk.PROVIDER_TYPES] == ["kaggle", "openai", "anthropic", "runpod"]
    assert "muse" in wk.TYPES


def test_connection_probes_the_sidecar_models_then_one_chat_token():
    routes = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
              ("POST", BASE_URL + "/chat/completions"):
              (200, {"choices": [{"message": {"content": "pong"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}})}
    result = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": "k" * 32}, session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is True and result["model_ok"] is True and result["usage_reported"] is True
    assert result["model_tested"] == "muse-spark-1.3"
    assert asyncio.run(wk.test_connection({"type": "muse"})) == {
        "ok": False,
        "detail": "chưa có khóa sidecar (khóa do Kite sinh khi đăng nhập Meta lần đầu "
                  "qua sidecar) — đăng nhập Meta ở hộp hướng dẫn trước khi thử kết nối; "
                  "đã đăng nhập rồi thì mở lại form để đọc khóa mới"}
    down = asyncio.run(wk.test_connection({"type": "muse", "api_key": "k" * 32},
                                          session_factory=lambda: _DownSession({})))
    assert down == {"ok": False,
                    "detail": f"sidecar chưa chạy hoặc không trả lời: không nối được sidecar "
                              f"CLIProxyAPI ở {BASE_URL} (ClientError) — khởi động sidecar "
                              "rồi thử lại"}


def test_chat_probe_reports_latency_and_usage_and_never_echoes_the_key():
    key = "k" * 32
    routes = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
              ("POST", BASE_URL + "/chat/completions"):
              (200, {"choices": [{"message": {"content": "pong"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}})}
    result = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": key, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(routes)))
    assert result["ok"] is True and result["model_ok"] is True
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    assert result["usage_reported"] is True and result["model_tested"] == "muse-spark-1.3"
    assert key not in json.dumps(result)  # the probe answer never carries the key back
    # A failed probe never undoes the successful listing: still ok, with the reason kept.
    failing = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
               ("POST", BASE_URL + "/chat/completions"): (500, "boom")}
    failed = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": key, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(failing)))
    assert failed["ok"] is True and failed["model_ok"] is False
    assert isinstance(failed["latency_ms"], int) and failed["latency_ms"] >= 0
    assert "chat_detail" in failed and key not in json.dumps(failed)
    # A model that answers without a usage figure: ok, but cost can only be estimated.
    no_usage = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]}),
                ("POST", BASE_URL + "/chat/completions"):
                (200, {"choices": [{"message": {"content": "pong"}}]})}
    answered = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": key, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _FakeSession(no_usage)))
    assert answered["ok"] is True and answered["model_ok"] is True
    assert answered["usage_reported"] is False


# ------------------------------------------------------------------ test_connection: muse states (V3-8)
class _RecordingSession:
    """aiohttp-shaped stand-in that records calls: canned answers keyed by
    (method, exact URL); a missing route answers 404, so a test proves no
    chat call was made by asserting on ``calls`` (not by a KeyError)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple[str, str]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url))
        status, payload = self.routes.get(("GET", url), (404, {"error": "no route"}))
        return _FakeResponse(status, payload)

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url))
        status, payload = self.routes.get(("POST", url), (404, {"error": "no route"}))
        return _FakeResponse(status, payload)


class _TimeoutSession(_RecordingSession):
    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url))
        raise asyncio.TimeoutError()


def _muse_probe(routes, **body):
    session = _RecordingSession(routes)
    body.setdefault("type", "muse")
    body.setdefault("api_key", "k" * 32)
    return asyncio.run(wk.test_connection(body, session_factory=lambda: session)), session


def test_muse_test_without_a_key_names_the_login_mint_and_calls_nothing():
    # Chưa có khóa = chưa đăng nhập Meta lần đầu (khóa do Kite sinh lúc đăng
    # nhập đầu qua sidecar, muse_sidecar._ensure_login_prerequisites): BE
    # phải nói đúng cơ chế đó và không gọi sidecar khi chưa có khóa để trình.
    def factory():
        raise AssertionError("no key: the sidecar must not be called")

    result = asyncio.run(wk.test_connection(
        {"type": "muse", "models": ["muse-spark-1.3"]}, session_factory=factory))
    assert result["ok"] is False
    assert "chưa có khóa sidecar" in result["detail"]
    assert "đăng nhập Meta lần đầu" in result["detail"]
    assert "khóa Kite đã tạo khi thêm worker" not in result["detail"]  # cơ chế cũ đã bỏ


def test_muse_test_sidecar_down_says_sidecar_not_running():
    down = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": "k" * 32, "models": ["muse-spark-1.3"]},
        session_factory=lambda: _DownSession({})))
    assert down["ok"] is False
    assert "sidecar chưa chạy" in down["detail"] and BASE_URL in down["detail"]
    assert "chưa đăng nhập Meta" not in down["detail"] and "key sai" not in down["detail"]
    timeout_session = _TimeoutSession({})
    timed_out = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": "k" * 32, "models": ["muse-spark-1.3"]},
        session_factory=lambda: timeout_session))
    assert timed_out["ok"] is False and "sidecar chưa chạy" in timed_out["detail"]
    assert timeout_session.calls == [("GET", BASE_URL + "/models")]


def test_muse_test_wrong_key_says_key_refused_not_down_or_logged_out():
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (401, {"error": "Invalid API key"})},
        models=["muse-spark-1.3"])
    assert result["ok"] is False
    assert "key sai" in result["detail"] and "từ chối khóa" in result["detail"]
    assert "sidecar chưa chạy" not in result["detail"] and "chưa đăng nhập" not in result["detail"]
    assert session.calls == [("GET", BASE_URL + "/models")]


def test_muse_test_empty_listing_means_not_logged_in_and_never_probes_chat():
    # Sidecar thật trả 200 {"data":[]} trước khi đăng nhập Meta (kiểm thật
    # 2026-12-02, muse_sidecar.check_login): liệt kê rỗng là chưa đăng nhập,
    # không phải "kết nối được; 0 model", và không được gọi chat thử.
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (200, {"data": []})}, models=["muse-spark-1.3"])
    assert result["ok"] is False and result["models"] == []
    assert "chưa đăng nhập Meta" in result["detail"]
    assert "sidecar chưa chạy" not in result["detail"] and "key sai" not in result["detail"]
    assert session.calls == [("GET", BASE_URL + "/models")]
    assert "model_ok" not in result


def test_muse_test_listing_without_any_muse_model_means_not_logged_in():
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "gpt-5"}]})},
        models=["muse-spark-1.3"])
    assert result["ok"] is False and "chưa đăng nhập Meta" in result["detail"]
    assert session.calls == [("GET", BASE_URL + "/models")]


def test_muse_test_typed_model_missing_from_listing_is_model_not_ok_without_a_chat_call():
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-wonder-1.0"}]})},
        models=["muse-spark-1.3"])
    # Liệt kê + khóa + đăng nhập đều đúng nên ok giữ True (contract _chat_probe);
    # chỉ model đã gõ là không dùng được.
    assert result["ok"] is True and result["models"] == ["muse-wonder-1.0"]
    assert result["model_tested"] == "muse-spark-1.3" and result["model_ok"] is False
    assert "không có trong danh sách" in result["chat_detail"]
    assert "muse-wonder-1.0" in result["chat_detail"]
    assert session.calls == [("GET", BASE_URL + "/models")]  # không gọi chat cho model không có


def test_muse_test_unreadable_listing_is_not_ok_and_not_a_login():
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (200, "not json at all")}, models=["muse-spark-1.3"])
    assert result["ok"] is False and "không đọc được" in result["detail"]
    assert session.calls == [("GET", BASE_URL + "/models")]


def test_muse_test_without_a_typed_model_probes_the_first_listed_muse_model():
    routes = {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "gpt-5"},
                                                             {"id": "muse-wonder-1.0"}]}),
              ("POST", BASE_URL + "/chat/completions"):
              (200, {"choices": [{"message": {"content": "pong"}}],
               "usage": {"prompt_tokens": 1, "completion_tokens": 1}})}
    result, session = _muse_probe(routes)
    assert result["ok"] is True and result["model_tested"] == "muse-wonder-1.0"
    assert result["model_ok"] is True
    assert session.calls == [("GET", BASE_URL + "/models"), ("POST", BASE_URL + "/chat/completions")]


class _HeaderValueErrorSession(_RecordingSession):
    """aiohttp raises ValueError (not ClientError) when a header value carries
    a control character — a key pasted with a newline is a header-injection
    attempt as far as aiohttp is concerned. The probe must answer ok:false,
    never let the ValueError escape as a 500 (Pha 3 Viec 3-A, checked live
    against a reachable server: test_connection raised ValueError)."""

    def get(self, url, headers=None, timeout=None):
        self.calls.append(("GET", url))
        raise ValueError("Forbidden control character detected in headers. "
                         "Potential header injection attack.")

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url))
        raise ValueError("Forbidden control character detected in headers. "
                         "Potential header injection attack.")


def test_muse_test_key_with_a_control_char_is_refused_before_any_call():
    # A key carrying a newline/CR can never be sent as a header: refuse it
    # with the real reason and call nothing, instead of aiohttp's ValueError
    # escaping the route as a 500.
    result, session = _muse_probe(
        {("GET", BASE_URL + "/models"): (200, {"data": [{"id": "muse-spark-1.3"}]})},
        api_key="k" * 30 + "\nInjected: 1", models=["muse-spark-1.3"])
    assert result["ok"] is False and "ký tự điều khiển" in result["detail"]
    assert session.calls == []


def test_other_brand_test_key_with_a_control_char_is_refused_before_any_call():
    result, session = _muse_probe(
        {("GET", "https://api.example/v1/models"): (200, {"data": [{"id": "m1"}]})},
        type="openai", base_url="https://api.example/v1",
        api_key="k\r\nInjected: 1", models=["m1"])
    assert result["ok"] is False and "ký tự điều khiển" in result["detail"]
    assert session.calls == []


def test_test_connection_survives_a_header_value_error_from_the_session():
    # Belt and braces: even with a clean-looking key, a ValueError out of
    # the HTTP layer (aiohttp header validation) is an ok:false answer.
    session = _HeaderValueErrorSession({})
    muse = asyncio.run(wk.test_connection(
        {"type": "muse", "api_key": "k" * 32, "models": ["muse-spark-1.3"]},
        session_factory=lambda: session))
    assert muse["ok"] is False and "ValueError" in muse["detail"]
    other = asyncio.run(wk.test_connection(
        {"type": "openai", "base_url": "https://api.example/v1", "api_key": "k", "models": ["m1"]},
        session_factory=lambda: _HeaderValueErrorSession({})))
    assert other["ok"] is False and "ValueError" in other["detail"]


def test_check_login_survives_a_header_value_error(tmp_path):
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 32)
    result = asyncio.run(manager.check_login(
        session_factory=lambda: _HeaderValueErrorSession({})))
    assert result["ok"] is False and result["logged_in"] is False
    assert result["email"] is None


def test_check_login_refuses_a_config_key_with_a_control_char(tmp_path):
    # A config key carrying a newline (hand-edited config, a worker key
    # pasted with a stray newline) must read as a refused key with the real
    # reason — not a ValueError escaping the health route as a 500.
    manager = SidecarManager(tmp_path, auth_dir=tmp_path / "auth")
    manager.ensure_config("k" * 30 + "\nInjected: 1")
    session = _RecordingSession(_models_routes())
    result = asyncio.run(manager.check_login(session_factory=lambda: session))
    assert result["ok"] is False and result["logged_in"] is False
    assert "ký tự điều khiển" in result["detail"]
    assert session.calls == []


def test_other_brands_listing_contract_and_the_unusable_verdict():
    # V3-8 chỉ đổi đường Meta: hãng khác giữ nguyên câu HTTP chung cho 401
    # và không nối được. Riêng model đã gõ vắng mặt trong danh sách không
    # bị cắt thì theo quyết 05/12/2026 là unusable ngay, không gọi probe
    # (bản cũ vẫn probe vì sợ API liệt kê thiếu; nay chỉ probe khi danh
    # sách bị cắt ở 50 — xem test_workers_model_verdict.py).
    denied, _ = _muse_probe(
        {("GET", "https://api.example/v1/models"): (401, {"error": "bad key"})},
        type="openai", base_url="https://api.example/v1", models=["m1"])
    assert denied == {"ok": False, "detail": 'HTTP 401: {"error": "bad key"}'}
    down = asyncio.run(wk.test_connection(
        {"type": "openai", "base_url": "https://api.example/v1", "api_key": "k", "models": ["m1"]},
        session_factory=lambda: _DownSession({})))
    assert down == {"ok": False, "detail": "không kết nối được (ClientError)"}
    unlisted, session = _muse_probe(
        {("GET", "https://api.example/v1/models"): (200, {"data": [{"id": "m1"}]}),
         ("POST", "https://api.example/v1/chat/completions"):
         (200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1}})},
        type="openai", base_url="https://api.example/v1", models=["mX"])
    assert unlisted["ok"] is True and unlisted["model_tested"] == "mX"
    assert unlisted["model_ok"] is False and unlisted["model_verdict"] == "unusable"
    assert "không có trong danh sách" in unlisted["chat_detail"]
    assert session.calls == [("GET", "https://api.example/v1/models")]


# ------------------------------------------------------------------ routes (bare app, no create_app)
def _router_client(tmp_path, manager, *, auth=None):
    config_path = _config_file(tmp_path)
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han"})
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _FakeSession(_models_routes()),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(app, ctx, auth=auth,
                                     manager_factory=lambda _ctx: manager)
    return TestClient(app, raise_server_exceptions=False), ctx


def _fake_login_run(cmd, **kwargs):
    assert "--meta-login" in cmd
    return subprocess.CompletedProcess(cmd, 0,
                                       stdout="Open https://auth.meta.com/device\n"
                                              "User code: ABCD-1234\n",
                                       stderr="")


def _listening_binary(tmp_path: Path, port: int) -> Path:
    """A fake sidecar that really opens TCP ``port`` (so start()'s port wait passes) and
    sleeps; the HTTP answers still come from the fake session factory, not from this
    socket. The port is the test's isolated free port (see ``_isolated_port``), never
    the machine's real 8317, so a live sidecar cannot make the bind fail."""
    import sys

    script = tmp_path / "cli-proxy-api"
    script.write_text(
        f"#!{sys.executable}\n"
        "import socket, time\n"
        "s = socket.socket()\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        f"s.bind(('127.0.0.1', {port}))\n"
        "s.listen(1)\n"
        "time.sleep(30)\n")
    script.chmod(0o755)
    return script


def test_router_status_start_health_login_stop(tmp_path, monkeypatch):
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=_fake_login_run)
    client, _ctx = _router_client(tmp_path, manager, auth=lambda request: None)
    assert client.get("/api/workers/muse/sidecar").json()["installed"] is True
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200, started.text
    assert started.json()["running"] is True
    health = client.get("/api/workers/muse/health")
    assert health.json()["logged_in"] is True  # the fake sidecar lists the model
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202
    manager._login_thread.join(timeout=5)
    assert client.get("/api/workers/muse/login").json()["state"] == "done"
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_router_start_without_a_muse_worker_is_409(tmp_path):
    manager = SidecarManager(tmp_path, binary_path=_fake_binary(tmp_path))
    config_path = _config_file(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _FakeSession(_models_routes()),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(app, ctx, auth=lambda request: None,
                                     manager_factory=lambda _ctx: manager)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.post("/api/workers/muse/sidecar/start", json={}).status_code == 409


def test_router_login_bootstraps_on_first_use_without_a_worker(tmp_path, monkeypatch):
    # The form's first "Đăng nhập Meta" press: no Muse worker, no sidecar
    # config. POST login must bootstrap key + config + sidecar and answer 202
    # (before the fix it refused 409 "chưa có cấu hình" — a dead end, because
    # the start route also refuses without a worker or a config).
    audits: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=_fake_login_run)
    config_path = _config_file(tmp_path)  # no Muse worker is added
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _FakeSession(_models_routes()),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(
        app, ctx, auth=lambda request: None,
        audit=lambda session, action, target, ok, detail=None: audits.append((action, target, ok, detail)),
        manager_factory=lambda _ctx: manager)
    client = TestClient(app, raise_server_exceptions=False)
    assert manager.config_api_key() is None
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202, login.text
    manager._login_thread.join(timeout=5)
    state = client.get("/api/workers/muse/login").json()
    assert state["state"] == "done" and state["user_code"] == "ABCD-1234"
    assert client.get("/api/workers/muse/health").json()["logged_in"] is True
    # The minted key is now the one the form prefills, and it never reaches audit.
    key_payload = client.get("/api/workers/muse/sidecar/key").json()
    assert key_payload["configured"] is True
    assert key_payload["api_key"] == manager.config_api_key()
    login_audits = [a for a in audits if a[0] == "muse_login"]
    assert login_audits and login_audits[-1][2] is True
    assert login_audits[-1][3] == {"sidecar_start": "ok"}  # route's aligned start, no key in it
    assert key_payload["api_key"] not in json.dumps(audits)
    # With the config standing, the start route answers too (sidecar already up).
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200, started.text
    assert started.json()["running"] is True
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_router_muse_routes_reject_malformed_bodies(tmp_path, monkeypatch):
    # A malformed body is a 400, never a silent {} that starts the sidecar
    # or a login anyway (and never a 500). An empty body and a JSON object
    # stay accepted — the form sends {}, older callers send nothing.
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)),
                             run_fn=_fake_login_run)
    client, _ctx = _router_client(tmp_path, manager, auth=lambda request: None)
    headers = {"Content-Type": "application/json"}
    for path in ("/api/workers/muse/login", "/api/workers/muse/sidecar/start",
                 "/api/workers/muse/sidecar/stop"):
        assert client.post(path, content="{nope", headers=headers).status_code == 400, path
        assert client.post(path, content="[1,2]", headers=headers).status_code == 400, path
        assert client.post(path, content='"text"', headers=headers).status_code == 400, path
    # The malformed login attempts started nothing.
    assert manager.login_state()["state"] == "unknown"
    assert manager.config_api_key() is None
    # Empty and object bodies still work exactly as before.
    assert client.post("/api/workers/muse/login").status_code == 202
    manager._login_thread.join(timeout=5)
    assert client.post("/api/workers/muse/sidecar/start", json={}).status_code == 200
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_router_start_without_a_binary_is_409(tmp_path):
    manager = SidecarManager(tmp_path)  # no binary under tmp_path
    client, _ctx = _router_client(tmp_path, manager, auth=lambda request: None)
    assert client.post("/api/workers/muse/sidecar/start", json={}).status_code == 409


class _KeyCheckingSession(_FakeSession):
    """Answers /v1/models like the real sidecar: 401 unless the Bearer key is accepted."""

    def __init__(self, accepted_keys):
        super().__init__({})
        self.accepted = set(accepted_keys)

    def get(self, url, headers=None, timeout=None):
        key = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        if key not in self.accepted:
            return _FakeResponse(401, {"error": "Invalid API key"})
        return _FakeResponse(200, {"data": [{"id": "muse-spark-1.3"}]})


def test_router_start_aligns_the_stale_install_key_to_the_worker_keys(tmp_path, monkeypatch):
    config_path = _config_file(tmp_path)
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han"})
    wk.add_worker(config_path, {"type": "muse", "id": "muse-hai"})
    worker_keys = [wk.read_secret(tmp_path / "secrets" / f"api_key_{wid}")
                   for wid in ("muse-han", "muse-hai")]
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, _isolated_port(monkeypatch)))
    manager.ensure_config("o" * 32)  # config written at install time, before any worker

    def gateway_status(key):
        # What the gateway presents: the worker's own key, against the keys the
        # sidecar config currently accepts.
        session = _KeyCheckingSession(manager.config_api_keys())
        return session.get(BASE_URL + "/models",
                           headers={"Authorization": f"Bearer {key}"}).status

    assert gateway_status(worker_keys[0]) == 401  # stale install key: gateway refused
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _KeyCheckingSession(manager.config_api_keys()),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(app, ctx, auth=lambda request: None,
                                     manager_factory=lambda _ctx: manager)
    client = TestClient(app, raise_server_exceptions=False)
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200, started.text
    # The config now accepts exactly the workers' keys — a gateway call can no
    # longer be refused for key mismatch, for either worker.
    assert manager.config_api_keys() == worker_keys
    assert [gateway_status(k) for k in worker_keys] == [200, 200]
    health = client.get("/api/workers/muse/health")
    assert health.json()["logged_in"] is True
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_router_auth_is_enforced(tmp_path):
    def _deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    manager = SidecarManager(tmp_path)
    client, _ctx = _router_client(tmp_path, manager, auth=_deny)
    assert client.get("/api/workers/muse/sidecar").status_code == 401
    assert client.get("/api/workers/muse/health").status_code == 401
    assert client.get("/api/workers/muse/sidecar/key").status_code == 401


def _key_client(tmp_path, manager, audits):
    config_path = _config_file(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=lambda: _FakeSession(_models_routes()),
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(
        app, ctx, auth=lambda request: None,
        audit=lambda session, action, target, ok, detail=None: audits.append((action, target, ok, detail)),
        manager_factory=lambda _ctx: manager)
    return TestClient(app, raise_server_exceptions=False), config_path


def test_router_sidecar_key_returns_the_config_key_and_audits_without_it(tmp_path):
    manager = SidecarManager(tmp_path)
    manager.ensure_config("c" * 32)  # key sidecar đã có từ lúc cài
    audits: list = []
    client, _config_path = _key_client(tmp_path, manager, audits)
    payload = client.get("/api/workers/muse/sidecar/key").json()
    assert payload == {"api_key": "c" * 32, "base_url": BASE_URL, "configured": True}
    # Lần đọc key được ghi audit nhưng giá trị key không bao giờ vào audit.
    assert audits and audits[-1][0] == "muse_sidecar_key_read"
    assert "c" * 32 not in json.dumps(audits)


def test_router_sidecar_key_is_null_before_any_config_or_worker(tmp_path):
    manager = SidecarManager(tmp_path)
    client, _config_path = _key_client(tmp_path, manager, [])
    payload = client.get("/api/workers/muse/sidecar/key").json()
    assert payload == {"api_key": None, "base_url": BASE_URL, "configured": False}


def test_router_sidecar_key_for_a_worker_returns_its_own_key(tmp_path):
    manager = SidecarManager(tmp_path)
    client, config_path = _key_client(tmp_path, manager, [])
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han", "api_key": "w" * 32})
    payload = client.get("/api/workers/muse/sidecar/key", params={"worker_id": "muse-han"}).json()
    assert payload["api_key"] == "w" * 32 and payload["configured"] is True
    # Không kèm worker_id: chưa có config sidecar thì lấy key của worker Muse đầu tiên.
    assert client.get("/api/workers/muse/sidecar/key").json()["api_key"] == "w" * 32
    assert client.get("/api/workers/muse/sidecar/key",
                      params={"worker_id": "khong-co"}).status_code == 409


# ------------------------------------------------------------------ kaggle token: minted before the worker exists
def test_kaggle_token_route_mints_once_and_auth_is_enforced(tmp_path):
    config_path = _config_file(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_kaggle_token_route(app, ctx, auth=lambda request: None)
    client = TestClient(app, raise_server_exceptions=False)
    minted = client.post("/api/workers/kaggle/token", json={})
    assert minted.status_code == 200, minted.text
    token = minted.json()["worker_token"]
    assert len(token) >= 32
    # Digest-only: the pending file holds the SHA-256, never the token itself.
    pending = json.loads((tmp_path / "kaggle_pending_tokens.json").read_text())
    assert len(pending) == 1
    assert pending[0]["digest"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in (tmp_path / "kaggle_pending_tokens.json").read_text()

    def _deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    app2 = FastAPI()
    workers_api.register_kaggle_token_route(app2, ctx, auth=_deny)
    assert TestClient(app2, raise_server_exceptions=False).post(
        "/api/workers/kaggle/token", json={}).status_code == 401


# ------------------------------------------------------------------ presets: the brand grid's Meta entry (gap 4.3)
def test_workers_presets_route_returns_the_meta_preset():
    app = FastAPI()
    workers_api.register_worker_presets_route(app, None, auth=lambda request: None)
    client = TestClient(app, raise_server_exceptions=False)
    body = client.get("/api/workers/presets").json()
    assert [p["brand"] for p in body["presets"]] == [
        "openai", "deepseek", "xai", "groq", "openrouter", "together", "mistral", "gemini",
        "anthropic", "meta"]
    meta = next(p for p in body["presets"] if p["brand"] == "meta")
    assert meta["label"] == "Meta (Muse)" and meta["type"] == "openai"
    assert meta["base_url"] == "https://api.meta.ai/v1"
    assert {m["id"] for m in meta["models"]} == {"muse-spark-1.3", "muse-wonder-1.0"}
    assert not any(m["id"].endswith("-contributor") for m in meta["models"])
    # Secret-free: the catalog holds reference prices and model ids only, never keys.
    text = json.dumps(body)
    assert "api_key" not in text and "secret" not in text and "password" not in text

    def _deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    app2 = FastAPI()
    workers_api.register_worker_presets_route(app2, None, auth=_deny)
    assert TestClient(app2, raise_server_exceptions=False).get(
        "/api/workers/presets").status_code == 401


def test_workers_presets_route_on_the_real_app(site):  # noqa: F811 — the imported fixture, used as a parameter
    client = site["client"]
    # No session yet (fresh client, no login cookie): the real auth closure refuses.
    assert client.get("/api/workers/presets").status_code == 401
    headers = signed_in(site)
    # Live on the real app via create_app: the alias rides register_muse_routes,
    # which create_app calls before its /{path:path} catch-all.
    body = client.get("/api/workers/presets", headers=headers).json()
    assert "meta" in [p["brand"] for p in body["presets"]]
    meta = next(p for p in body["presets"] if p["brand"] == "meta")
    assert {m["id"] for m in meta["models"]} == {"muse-spark-1.3", "muse-wonder-1.0"}
    # The form's live path serves the same catalog: the two endpoints agree.
    live = client.get("/api/provider-presets", headers=headers).json()
    assert live["presets"] == body["presets"]


# ------------------------------------------------------------------ through the real web app
def test_adding_a_muse_worker_through_the_web(site):  # noqa: F811 — the imported fixture, used as a parameter
    headers = signed_in(site)
    client = site["client"]
    added = client.post("/api/workers", headers=headers,
                        json={"type": "muse", "id": "muse-han", "models": ["muse-spark-1.3"]})
    assert added.status_code == 200, added.text
    key = added.json()["api_key"]
    assert len(key) >= 32 and added.json()["restart_needed"] is True
    key_file = site["path"] / "secrets" / "api_key_muse-han"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert wk.read_secret(key_file, site["ctx"].sealer) == key
    assert key not in key_file.read_text()  # sealed at rest, like every web-written key
    rows = client.get("/api/workers").json()["workers"]
    row = next(r for r in rows if r["id"] == "muse-han")
    assert row["brand"] == "Meta (Muse)" and row["type"] == "openai"
    assert row["api"]["price"] == {"input": 0, "output": 0, "cached": None}
    assert key not in json.dumps(rows) and key not in json.dumps(site["store"].audit_rows())
    assert client.patch("/api/workers/muse-han", headers=headers,
                        json={"base_url": "https://api.meta.ai/v1"}).status_code == 400
    edited = client.patch("/api/workers/muse-han", headers=headers, json={"label": "Muse của Thuận"})
    assert edited.status_code == 200
    removed = client.delete("/api/workers/muse-han", headers=headers)
    assert removed.status_code == 200 and not key_file.exists()


def test_provider_test_for_muse_needs_the_key_and_a_running_sidecar(site, monkeypatch):  # noqa: F811 — see above
    # Probe a port with no sidecar on it, not the machine's real 8317: the real
    # aiohttp path must meet a refused connection, hermetic with a live sidecar up.
    monkeypatch.setattr(wk, "MUSE_BASE_URL", f"http://127.0.0.1:{_free_port()}/v1")
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/providers/test", headers=headers,
                       json={"type": "muse"}).json() == {
        "ok": False,
        "detail": "chưa có khóa sidecar (khóa do Kite sinh khi đăng nhập Meta lần đầu "
                  "qua sidecar) — đăng nhập Meta ở hộp hướng dẫn trước khi thử kết nối; "
                  "đã đăng nhập rồi thì mở lại form để đọc khóa mới"}
    down = client.post("/api/providers/test", headers=headers,
                       json={"type": "muse", "api_key": "k" * 32}).json()
    assert down["ok"] is False and "sidecar chưa chạy" in down["detail"]
    assert "chưa đăng nhập" not in down["detail"] and "key sai" not in down["detail"]


def test_muse_routes_are_mounted_on_the_real_app(site):  # noqa: F811 — see above
    client = site["client"]
    # No session yet (fresh client, no login cookie): the real auth closure refuses.
    assert client.get("/api/workers/muse/sidecar").status_code == 401
    headers = signed_in(site)
    status = client.get("/api/workers/muse/sidecar", headers=headers).json()
    assert status["installed"] is False and status["running"] is False
    assert status["base_url"] == BASE_URL and status["pinned_version"] == PINNED_VERSION
    # No binary in this state dir: start/login refuse 409 — the routes answer.
    assert client.post("/api/workers/muse/sidecar/start", headers=headers, json={}).status_code == 409
    assert client.post("/api/workers/muse/sidecar/stop", headers=headers).json()["running"] is False
    assert client.post("/api/workers/muse/login", headers=headers).status_code == 409
    assert client.get("/api/workers/muse/login", headers=headers).json() == {"state": "unknown"}
    health = client.get("/api/workers/muse/health", headers=headers).json()
    assert health == {"ok": False, "logged_in": False, "reachable": False, "email": None,
                      "detail": "chưa có cấu hình sidecar"}


def test_muse_worker_patch_and_delete_report_restart_needed(site):  # noqa: F811 — see above
    headers = signed_in(site)
    client = site["client"]
    added = client.post("/api/workers", headers=headers,
                        json={"type": "muse", "id": "muse-han"})
    assert added.status_code == 200 and added.json()["restart_needed"] is True
    patched = client.patch("/api/workers/muse-han", headers=headers, json={"label": "Muse của Thuận"})
    assert patched.status_code == 200 and patched.json()["restart_needed"] is True
    removed = client.delete("/api/workers/muse-han", headers=headers)
    assert removed.status_code == 200 and removed.json()["restart_needed"] is True
