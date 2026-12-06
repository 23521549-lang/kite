"""Muse sidecar lifecycle under attack (Việc 3 vòng 3, V3-7): the manager's seams.

Five hostile cases against ``SidecarManager`` (web/muse_sidecar.py):

- (a) port 8317 held by a foreign process: start/login refuse with a clear
  reason, never kill the foreign process, never wedge — a retry after the
  port frees works and reuses the key minted during the refused attempt;
- (b) the sidecar dies mid-flight (SIGKILL, not stop()): status/health report
  it down honestly and a later start brings it back; a login in flight
  survives the server's death;
- (c) two concurrent login presses / starts: one key, one server process,
  one login run;
- (d) a hand-edited config (host 0.0.0.0, discovery on, management open) is
  forced back to loopback by every start path, including a start without
  worker keys and a start while the sidecar is already running;
- (e) stop() then login again: the sidecar restarts, the key stands, and a
  login still in flight is not duplicated.

Hermetic like test_workers_muse.py: fake binaries listen on an isolated free
port (never the machine's real 8317) and HTTP answers come from fake sessions.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from types import SimpleNamespace

import aiohttp
import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from poc.kaggle_worker.config import load_config
from poc.kaggle_worker.web import muse_sidecar, workers_api
from poc.kaggle_worker.web.muse_sidecar import BASE_URL, SidecarError, SidecarManager
from tests.poc.kaggle_worker.test_launcher import raw_config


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


class _ModelsSession:
    """Answers /v1/models like a live sidecar that lists one Muse model."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, timeout=None):
        assert url == BASE_URL + "/models"
        return _FakeResponse(200, {"data": [{"id": "muse-spark-1.3"}]})


class _DownSession:
    """The sidecar is unreachable (process dead / port closed)."""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, headers=None, timeout=None):
        raise aiohttp.ClientError("boom")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _isolated_port(monkeypatch) -> int:
    port = _free_port()
    monkeypatch.setattr(muse_sidecar, "DEFAULT_PORT", port)
    return port


def _listening_binary(tmp_path: Path, port: int) -> Path:
    """A fake sidecar that really opens TCP ``port`` and sleeps."""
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


def _sleep_binary(tmp_path: Path) -> Path:
    script = tmp_path / "cli-proxy-api"
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    return script


def _dying_binary(tmp_path: Path) -> Path:
    script = tmp_path / "cli-proxy-api"
    script.write_text("#!/bin/sh\nexit 1\n")
    script.chmod(0o755)
    return script


def _foreign_listener(port: int) -> subprocess.Popen:
    """A real foreign process holding ``port`` (not the sidecar, not Kite's)."""
    proc = subprocess.Popen(
        [sys.executable, "-c",
         "import socket, time; s = socket.socket(); "
         "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
         f"s.bind(('127.0.0.1', {port})); s.listen(1); time.sleep(30)"])
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return proc
        except OSError:
            time.sleep(0.05)
    proc.kill()
    raise AssertionError("foreign listener never came up")


def _login_run(calls: list, *, block_on: threading.Event | None = None):
    def fake_run(cmd, **kwargs):
        assert "--meta-login" in cmd
        calls.append(list(cmd))
        if block_on is not None and len(calls) == 1:
            assert block_on.wait(timeout=60)  # generous: a loaded VM must not time the login out
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Open https://auth.meta.com/device\nUser code: ABCD-1234\n",
            stderr="")
    return fake_run


def _wait_down(manager: SidecarManager, timeout: float = 5) -> dict:
    deadline = time.monotonic() + timeout
    status = manager.status()
    while status["running"] and time.monotonic() < deadline:
        time.sleep(0.05)
        status = manager.status()
    return status


# ------------------------------------------------------------------ (a) foreign process holds the port
def test_begin_login_refuses_clearly_when_a_foreign_process_holds_the_port(tmp_path, monkeypatch):
    # Fresh machine (no config/key yet) + port held by a stranger: the first
    # login press must fail with the reason, leave the stranger untouched,
    # write no login state, and not wedge — once the port frees, the retry
    # succeeds and reuses the key minted during the refused attempt.
    port = _isolated_port(monkeypatch)
    foreign = _foreign_listener(port)
    try:
        manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                                 run_fn=_login_run([]))
        with pytest.raises(SidecarError, match="đang bị tiến trình khác") as caught:
            manager.begin_login()
        assert str(foreign.pid) in str(caught.value)  # the reason names the holder
        assert foreign.poll() is None  # the stranger was not killed
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass  # ... and still holds the port
        assert manager._proc is None and not manager.pid_file.exists()
        assert manager._login_thread is None
        assert manager.login_state() == {"state": "unknown"}  # no fake "waiting"
        minted = manager.config_api_key()  # the bootstrap key stands for the retry
        assert minted is not None and len(minted) >= 24
        assert manager.status()["running"] is False
        assert manager.status()["port_open"] is False  # the stranger's port is not ours
    finally:
        foreign.terminate()
        foreign.wait(timeout=5)
    # Port free now: the retry starts the sidecar on the same key and logs in.
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.config_api_key() == minted  # one key, not a second mint
    assert manager.status()["running"] is True and manager.status()["port_open"] is True
    assert manager.stop()["running"] is False


def test_start_reports_a_foreign_bind_during_spawn_and_leaves_it_untouched(tmp_path, monkeypatch):
    # Race: the port is free at start()'s pre-check, a stranger binds it
    # before our sidecar does, and our sidecar dies on bind. start() must
    # name the port conflict (not a generic startup death), clean up only
    # its own process, and leave the stranger listening.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_dying_binary(tmp_path))
    manager.ensure_config("k" * 32)
    holder = socket.socket()
    holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    real_popen = manager._popen

    def racing_popen(cmd, **kwargs):
        holder.bind(("127.0.0.1", port))  # the stranger wins the bind race
        holder.listen(1)
        return real_popen(cmd, **kwargs)

    manager._popen = racing_popen
    try:
        with pytest.raises(SidecarError, match="đang bị tiến trình khác"):
            manager.start(timeout=5)
        assert manager._proc is None and not manager.pid_file.exists()
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass  # the stranger still listens: start() killed only its own child
    finally:
        holder.close()
    # Not wedged: with the port free, a healthy binary starts normally.
    manager.binary = _listening_binary(tmp_path, port)
    manager._popen = real_popen
    assert manager.start()["running"] is True
    assert manager.stop()["running"] is False


# ------------------------------------------------------------------ (b) sidecar dies mid-flight
def test_sidecar_killed_midway_reports_down_and_restarts(tmp_path, monkeypatch):
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    first = manager.start()
    assert first["running"] is True and first["port_open"] is True
    os.kill(first["pid"], signal.SIGKILL)  # a crash, not a stop()
    status = _wait_down(manager)
    assert status["running"] is False and status["pid"] is None
    assert status["port_open"] is False
    # Health reports the death honestly: unreachable, never a claimed login —
    # even with a Meta credential standing in the auth dir.
    manager.auth_dir.mkdir(parents=True, exist_ok=True)
    (manager.auth_dir / "meta.json").write_text(json.dumps({"access_token": "t" * 16}))
    down = asyncio.run(manager.check_login(session_factory=lambda: _DownSession()))
    assert down["reachable"] is False and down["logged_in"] is False and down["ok"] is False
    assert "không nối được" in down["detail"]
    # A later start brings it back on a fresh pid, and health confirms again.
    second = manager.start()
    assert second["running"] is True and second["pid"] != first["pid"]
    assert second["port_open"] is True
    up = asyncio.run(manager.check_login(session_factory=lambda: _ModelsSession()))
    assert up["logged_in"] is True and up["reachable"] is True
    assert manager.stop()["running"] is False


def test_sidecar_killed_during_login_login_still_completes_and_relogin_restarts(tmp_path, monkeypatch):
    # The --meta-login process is independent of the server: killing the
    # server mid-login must not lose the login, and the next login press
    # must restart the server.
    port = _isolated_port(monkeypatch)
    release = threading.Event()
    calls: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_login_run(calls, block_on=release))
    manager.ensure_config("k" * 32)
    manager.begin_login()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.05)
    assert calls  # the login run is in flight
    first_pid = manager.status()["pid"]
    assert first_pid
    os.kill(first_pid, signal.SIGKILL)
    assert _wait_down(manager)["running"] is False
    assert manager._login_thread.is_alive()  # the login survived the server
    release.set()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.status()["running"] is False  # login done, server still down
    manager.begin_login()  # the next press restarts the server, then logs in again
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    status = manager.status()
    assert status["running"] is True and status["pid"] != first_pid
    assert manager.stop()["running"] is False


# ------------------------------------------------------------------ (c) concurrent presses
def test_concurrent_begin_login_mints_one_key_one_server_one_login(tmp_path, monkeypatch):
    port = _isolated_port(monkeypatch)
    release = threading.Event()
    calls: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_login_run(calls, block_on=release))
    server_spawns: list = []
    real_popen = manager._popen

    def spy_popen(cmd, **kwargs):
        if "--meta-login" not in cmd:
            server_spawns.append(list(cmd))
        return real_popen(cmd, **kwargs)

    manager._popen = spy_popen
    barrier = threading.Barrier(2)
    results: list = []
    errors: list = []

    def press():
        barrier.wait(timeout=5)
        try:
            results.append(manager.begin_login())
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            errors.append(exc)

    threads = [threading.Thread(target=press) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors, errors
    assert len(results) == 2
    assert all(r["state"] in ("waiting", "code_ready") for r in results)
    assert len(calls) == 1  # one --meta-login run, not two
    assert len(server_spawns) == 1  # one sidecar process
    keys = manager.config_api_keys()
    assert len(keys) == 1 and len(keys[0]) >= 24  # one minted key
    release.set()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.config_api_keys() == keys
    assert manager.stop()["running"] is False


def test_concurrent_start_spawns_one_process(tmp_path, monkeypatch):
    # Two start() calls racing (e.g. the login route's best-effort start in a
    # worker thread against a sidecar/start press): exactly one process may
    # spawn, both callers see it running under the same pid, and neither
    # clobbers the other's pid file on a bind failure.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    spawns: list = []
    real_popen = manager._popen

    def slow_popen(cmd, **kwargs):
        spawns.append(list(cmd))
        time.sleep(0.3)  # widen the race: both callers pass their checks first
        return real_popen(cmd, **kwargs)

    manager._popen = slow_popen
    barrier = threading.Barrier(2)
    results: list = []
    errors: list = []

    def press():
        barrier.wait(timeout=5)
        try:
            results.append(manager.start())
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            errors.append(exc)

    threads = [threading.Thread(target=press) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors, errors
    assert len(results) == 2
    assert all(r["running"] is True for r in results)
    assert results[0]["pid"] == results[1]["pid"]
    assert len(spawns) == 1
    assert manager.status()["running"] is True
    assert manager.stop()["running"] is False


# ------------------------------------------------------------------ (d) hand-edited config
def test_start_without_keys_forces_loopback_on_a_hand_edited_config(tmp_path):
    # The pre-worker start path (no worker keys to align to) must not run a
    # hand-edited unsafe config as-is: the standing keys align, safety forced.
    manager = SidecarManager(tmp_path, binary_path=_sleep_binary(tmp_path))
    manager.ensure_config("k" * 32)
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"]["host"] = "0.0.0.0"
    data["server"]["discovery"] = {"enabled": True}
    data["management"].update({"allow-remote": True, "secret-key": "x",
                               "disable-control-panel": False})
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    started = manager.start(wait_port=False)
    assert started["running"] is True
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["host"] == "127.0.0.1"
    assert kept["server"]["discovery"] == {"enabled": False}
    assert kept["management"] == {"allow-remote": False, "secret-key": "",
                                  "disable-control-panel": True}
    assert kept["access"]["api-keys"] == ["k" * 32]  # key stands, only safety forced
    assert manager.stop()["running"] is False


def test_start_with_a_keyless_config_refuses_instead_of_spawning(tmp_path):
    # A config file standing with no client key (hand-edited): a plain start
    # must refuse clearly rather than spawn a keyless sidecar. (begin_login
    # regenerates such a config with a minted key — covered elsewhere.)
    manager = SidecarManager(tmp_path, binary_path=_sleep_binary(tmp_path))
    manager.dir.mkdir(parents=True)
    manager.config_path.write_text(yaml.safe_dump(
        {"config-version": 8, "server": {"host": "0.0.0.0", "port": 9999},
         "access": {"api-keys": []}}, sort_keys=False))
    spawns: list = []
    real_popen = manager._popen
    manager._popen = lambda cmd, **kwargs: (spawns.append(list(cmd)), real_popen(cmd, **kwargs))[1]
    with pytest.raises(SidecarError, match="không có khóa"):
        manager.start(wait_port=False)
    assert spawns == [] and manager._proc is None
    assert manager.status()["running"] is False


def test_hand_edit_while_running_is_forced_and_restarted_on_the_next_start(tmp_path, monkeypatch):
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    first = manager.start()
    assert first["running"] is True
    data = yaml.safe_load(manager.config_path.read_text())
    data["server"]["host"] = "0.0.0.0"  # hand edit under the running sidecar
    manager.config_path.write_text(yaml.safe_dump(data, sort_keys=False))
    second = manager.start(api_keys=["k" * 32])  # same keys: safety alone changed
    assert second["running"] is True and second["pid"] != first["pid"]  # restarted
    kept = yaml.safe_load(manager.config_path.read_text())
    assert kept["server"]["host"] == "127.0.0.1" and kept["server"]["port"] == port
    assert manager.stop()["running"] is False


# ------------------------------------------------------------------ (e) stop, then login again
def test_stop_then_login_again_restarts_the_sidecar_with_the_same_key(tmp_path, monkeypatch):
    port = _isolated_port(monkeypatch)
    calls: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_login_run(calls))
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    key = manager.config_api_key()
    first_pid = manager.status()["pid"]
    assert first_pid
    assert manager.stop()["running"] is False
    manager.begin_login()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert len(calls) == 2  # a fresh login run after the stop
    status = manager.status()
    assert status["running"] is True and status["pid"] != first_pid
    assert manager.config_api_key() == key  # stop/login never rotates the key
    assert manager.stop()["running"] is False


def test_stop_during_a_waiting_login_then_login_again_keeps_one_login(tmp_path, monkeypatch):
    # stop() stops the server, not a login already waiting for the owner.
    # Pressing login again restarts the server and returns the in-flight
    # login instead of spawning a second --meta-login.
    port = _isolated_port(monkeypatch)
    release = threading.Event()
    calls: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_login_run(calls, block_on=release))
    manager.ensure_config("k" * 32)
    manager.begin_login()
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.05)
    assert calls and manager._login_thread.is_alive()
    first_pid = manager.status()["pid"]
    assert manager.stop()["running"] is False
    assert manager._login_thread.is_alive()  # the login outlives the stop
    state = manager.begin_login()
    assert state["state"] in ("waiting", "code_ready")
    assert len(calls) == 1  # still the same login run
    status = manager.status()
    assert status["running"] is True and status["pid"] != first_pid  # server restarted
    release.set()
    manager._login_thread.join(timeout=5)
    assert manager.login_state()["state"] == "done"
    assert manager.stop()["running"] is False


# ------------------------------------------------------------------ V3-7c: vòng đời dưới tấn công (chạy lại lần 3)
# Các ca còn hở sau V3-7 (a)-(e) + V3-10: binary hỏng không exec được, pid file
# bị xóa/ghi đè khi sidecar đang chạy, pid tái sử dụng bởi cli-proxy-api lạ,
# tiến trình không chết theo SIGTERM/SIGKILL-wait, spawn hỏng giữa chừng, và
# stop/start lặp ở tầng route kèm audit.
def _broken_binary(tmp_path: Path) -> Path:
    """Executable on paper (file + X bit) but the interpreter does not exist:
    Popen raises OSError instead of spawning a process that dies."""
    script = tmp_path / "cli-proxy-api"
    script.write_text("#!/nonexistent/kite-test-interpreter\nsleep 1\n")
    script.chmod(0o755)
    return script


def _sleep_script(tmp_path: Path) -> Path:
    """A python script named cli-proxy-api that only sleeps (binds nothing)."""
    script = tmp_path / "cli-proxy-api"
    script.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
    script.chmod(0o755)
    return script


class _StubbornProc:
    """A process whose wait() never returns: SIGTERM and SIGKILL both time out."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.terminated = False
        self.killed = False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True

    def wait(self, timeout=None):
        raise subprocess.TimeoutExpired(cmd="cli-proxy-api", timeout=timeout)


def _route_client(tmp_path: Path, manager, audits: list):
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw_config(tmp_path)))
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=None, config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(
        app, ctx, auth=lambda request: None,
        audit=lambda session, action, target, ok, detail=None:
            audits.append((action, target, ok, detail)),
        manager_factory=lambda _ctx: manager)
    return TestClient(app, raise_server_exceptions=False)


def _port_closed(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return False
    except OSError:
        return True


def test_broken_binary_exec_failure_is_a_sidecar_error_not_a_crash(tmp_path, monkeypatch):
    # Binary present + executable bit, but exec itself fails (bad interpreter):
    # start/login must refuse with a clear SidecarError (the routes turn only
    # SidecarError into 409 + audit; a raw OSError would be a 500), leave no
    # process/pid/state behind, and recover once a healthy binary stands.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_broken_binary(tmp_path),
                             run_fn=_login_run([]))
    assert manager.installed is True  # the trap: installed, yet not runnable
    manager.ensure_config("k" * 32)
    with pytest.raises(SidecarError, match="không chạy được"):
        manager.start(timeout=5)
    assert manager._proc is None and not manager.pid_file.exists()
    assert manager.status()["running"] is False
    with pytest.raises(SidecarError, match="không chạy được"):
        manager.begin_login()
    assert manager._login_thread is None
    assert manager.login_state() == {"state": "unknown"}  # no fake "waiting"
    assert _port_closed(port)
    manager.binary = _listening_binary(tmp_path, port)  # healthy binary: recovery
    manager.begin_login()
    manager._login_thread.join(timeout=10)
    assert manager.login_state()["state"] == "done"
    assert manager.status()["running"] is True
    assert manager.stop()["running"] is False


def test_pid_file_deleted_while_running_status_start_and_stop_still_work(tmp_path, monkeypatch):
    # The pid file is clobbered (deleted) under a running sidecar this manager
    # spawned: identity (_proc) must still answer "running", a second start
    # must stay a no-op (not report our own sidecar as a foreign port holder),
    # and stop() must really kill the process instead of orphaning it on the port.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    spawns: list = []
    real_popen = manager._popen
    manager._popen = lambda cmd, **kw: (spawns.append(list(cmd)), real_popen(cmd, **kw))[1]
    first = manager.start()
    assert first["running"] is True
    manager.pid_file.unlink()  # external clobber
    status = manager.status()
    assert status["running"] is True and status["pid"] == first["pid"]
    assert status["port_open"] is True
    again = manager.start()
    assert again["pid"] == first["pid"] and len(spawns) == 1  # no-op, no foreign-port lie
    assert manager.pid_file.read_text().strip() == str(first["pid"])  # pid file healed
    assert manager.stop()["running"] is False
    assert _port_closed(port)  # the process really died, not orphaned
    with pytest.raises(OSError):
        os.kill(first["pid"], 0)
    assert manager.start()["running"] is True  # and the lifecycle continues
    assert manager.stop()["running"] is False


def test_bare_cli_proxy_api_pid_reuse_is_not_ours(tmp_path):
    # Pid reused by a cli-proxy-api started without --config (not by Kite):
    # the name alone must not make it "our" sidecar — status stays down and
    # stop() must not kill the stranger's sidecar.
    stranger = subprocess.Popen([str(_sleep_script(tmp_path))])
    try:
        manager = SidecarManager(tmp_path)
        manager.dir.mkdir(parents=True, exist_ok=True)
        manager.pid_file.write_text(str(stranger.pid))
        status = manager.status()
        assert status["running"] is False and status["pid"] is None
        assert manager.stop()["running"] is False
        assert stranger.poll() is None  # stop() did not kill the reused pid
    finally:
        stranger.terminate()
        stranger.wait(timeout=5)


def test_cli_proxy_api_with_another_config_pid_is_not_ours(tmp_path):
    # Pid reused by a cli-proxy-api serving a different --config: not ours,
    # and our own start/stop cycle must leave it untouched.
    script = _sleep_script(tmp_path)
    stranger = subprocess.Popen([str(script), "--config", str(tmp_path / "other" / "config.yaml")])
    try:
        manager = SidecarManager(tmp_path, binary_path=script)
        manager.dir.mkdir(parents=True, exist_ok=True)
        manager.pid_file.write_text(str(stranger.pid))
        assert manager.status()["running"] is False
        assert manager.stop()["running"] is False
        assert stranger.poll() is None
        manager.ensure_config("k" * 32)
        started = manager.start(wait_port=False)
        assert started["running"] is True and started["pid"] != stranger.pid
        assert manager.stop()["running"] is False
        assert stranger.poll() is None  # our stop killed only our own process
    finally:
        stranger.terminate()
        stranger.wait(timeout=5)


def test_start_cleanup_survives_a_process_whose_waits_time_out(tmp_path, monkeypatch):
    # Startup timeout cleanup: terminate() and kill() both fail to reap within
    # their waits. start() must still answer with its SidecarError (the routes
    # handle only that), never leak a TimeoutExpired into a 500.
    _isolated_port(monkeypatch)
    stubborn = _StubbornProc(pid=999999)
    manager = SidecarManager(tmp_path, binary_path=_sleep_binary(tmp_path),
                             popen=lambda cmd, **kw: stubborn)
    manager.ensure_config("k" * 32)
    with pytest.raises(SidecarError, match="không mở"):
        manager.start(timeout=0.6)
    assert stubborn.terminated and stubborn.killed
    assert manager._proc is None and not manager.pid_file.exists()
    assert manager.status()["running"] is False


def test_stop_survives_a_process_whose_wait_times_out(tmp_path):
    # stop() must never raise into the route (a 500 on "stop" is the worst
    # answer): even when both waits time out, it cleans up and reports status.
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        stubborn = _StubbornProc(pid=sleeper.pid)
        manager = SidecarManager(tmp_path)
        manager.dir.mkdir(parents=True, exist_ok=True)
        manager.pid_file.write_text(str(sleeper.pid))
        manager._proc = stubborn
        result = manager.stop()
        assert result["running"] is False
        assert stubborn.terminated and stubborn.killed
        assert not manager.pid_file.exists()
        assert manager.stop()["running"] is False  # and a second stop stays quiet
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_spawn_failure_after_popen_leaves_no_orphan(tmp_path, monkeypatch):
    # The pid write fails right after a successful spawn (disk error): start()
    # must kill what it just launched and refuse clearly — an orphaned sidecar
    # holding the port with no pid file would wedge every later start.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    spawned: list = []
    real_popen = manager._popen

    def spy_popen(cmd, **kwargs):
        proc = real_popen(cmd, **kwargs)
        spawned.append(proc)
        return proc

    manager._popen = spy_popen
    real_write = manager._write_private_text

    def flaky_write(path, text):
        if path == manager.pid_file:
            raise OSError("đĩa đầy (test)")
        return real_write(path, text)

    manager._write_private_text = flaky_write
    try:
        with pytest.raises(SidecarError, match="không chạy được"):
            manager.start(timeout=5)
        assert spawned and spawned[0].poll() is not None  # killed, not orphaned
        assert manager._proc is None
        assert _port_closed(port)
    finally:
        for proc in spawned:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    manager._write_private_text = real_write
    assert manager.start()["running"] is True  # recovered, not wedged
    assert manager.stop()["running"] is False


def test_sequential_double_start_spawns_once_and_keeps_the_key(tmp_path, monkeypatch):
    # Case "start hai lần / start khi đang chạy": one spawn, same pid, same key,
    # whether the repeat carries the same keys or none.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    spawns: list = []
    real_popen = manager._popen
    manager._popen = lambda cmd, **kw: (spawns.append(list(cmd)), real_popen(cmd, **kw))[1]
    first = manager.start()
    second = manager.start()
    third = manager.start(api_keys=["k" * 32])
    assert first["pid"] == second["pid"] == third["pid"]
    assert len(spawns) == 1
    assert manager.config_api_keys() == ["k" * 32]  # key never rotated by a repeat start
    assert manager.stop()["running"] is False


def test_stop_when_never_started_and_stop_twice_never_fail(tmp_path, monkeypatch):
    # Manager and route: stop before any start, and stop twice, answer
    # running=false — never an exception, never a 500.
    port = _isolated_port(monkeypatch)
    audits: list = []
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    assert manager.stop()["running"] is False  # never started
    client = _route_client(tmp_path, manager, audits)
    stopped = client.post("/api/workers/muse/sidecar/stop")
    assert stopped.status_code == 200 and stopped.json()["running"] is False
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200 and started.json()["running"] is True
    for _ in range(2):
        stopped = client.post("/api/workers/muse/sidecar/stop")
        assert stopped.status_code == 200 and stopped.json()["running"] is False
    assert manager.stop()["running"] is False
    assert _port_closed(port)


def test_dead_pid_and_garbage_pid_file_are_ignored(tmp_path, monkeypatch):
    # Stale pid file contents — a reaped pid, non-numeric garbage, an empty
    # file — read as "not running", stop stays quiet, and start still works.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    dead = subprocess.Popen(["sleep", "0.1"])
    dead.wait(timeout=5)
    for content in (str(dead.pid), "khong-phai-so", "", "  \n"):
        manager.dir.mkdir(parents=True, exist_ok=True)
        manager.pid_file.write_text(content)
        status = manager.status()
        assert status["running"] is False and status["pid"] is None, content
        assert manager.stop()["running"] is False, content
    assert manager.start()["running"] is True
    assert manager.stop()["running"] is False


def test_concurrent_start_and_stop_leave_a_consistent_state(tmp_path, monkeypatch):
    # Starts and stops racing each other serialize on the lifecycle lock: no
    # caller errors, the final status matches reality (a reported pid is
    # alive; a reported stop means the port is free), and the lifecycle
    # continues normally afterwards.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    barrier = threading.Barrier(4)
    errors: list = []

    def press(action):
        barrier.wait(timeout=10)
        try:
            action()
        except Exception as exc:  # noqa: BLE001 — recorded, asserted below
            errors.append(exc)

    threads = [threading.Thread(target=press, args=(action,))
               for action in (manager.start, manager.stop, manager.start, manager.stop)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors, errors
    status = manager.status()
    if status["running"]:
        os.kill(status["pid"], 0)  # a reported pid is a live process
        assert status["port_open"] is True
    else:
        assert _port_closed(port)  # a reported stop really freed the port
    assert manager.start()["running"] is True
    assert manager.stop()["running"] is False
    assert _port_closed(port)


def test_router_broken_binary_start_and_login_are_409_and_audited(tmp_path, monkeypatch):
    # Route half of the broken-binary case: 409 with the reason (never 500),
    # the failure audited without the key, state not stuck "running", and the
    # same routes recover once the binary is healthy.
    port = _isolated_port(monkeypatch)
    audits: list = []
    manager = SidecarManager(tmp_path, binary_path=_broken_binary(tmp_path),
                             run_fn=_login_run([]))
    manager.ensure_config("k" * 32)
    client = _route_client(tmp_path, manager, audits)
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 409, started.text
    assert "không chạy được" in started.json()["detail"]
    start_audits = [a for a in audits if a[0] == "muse_sidecar_start"]
    assert start_audits and start_audits[-1][2] is False
    assert "không chạy được" in start_audits[-1][3]["error"]
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 409, login.text
    login_audits = [a for a in audits if a[0] == "muse_login"]
    assert login_audits and login_audits[-1][2] is False
    assert "k" * 32 not in json.dumps(audits)  # the key never reaches audit
    assert client.get("/api/workers/muse/sidecar").json()["running"] is False
    assert client.get("/api/workers/muse/login").json() == {"state": "unknown"}
    manager.binary = _listening_binary(tmp_path, port)  # healthy binary: recovery
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202, login.text
    manager._login_thread.join(timeout=10)
    assert client.get("/api/workers/muse/login").json()["state"] == "done"
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_router_dying_binary_start_is_409_audited_and_recovers(tmp_path, monkeypatch):
    # A sidecar that dies during startup: the start route answers 409 naming
    # the death, audits it, reports not-running, and a later start with a
    # healthy binary succeeds (state never wedges on "running").
    port = _isolated_port(monkeypatch)
    audits: list = []
    manager = SidecarManager(tmp_path, binary_path=_dying_binary(tmp_path))
    manager.ensure_config("k" * 32)
    client = _route_client(tmp_path, manager, audits)
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 409, started.text
    assert "đã thoát ngay" in started.json()["detail"]
    start_audits = [a for a in audits if a[0] == "muse_sidecar_start"]
    assert start_audits and start_audits[-1][2] is False
    assert "đã thoát ngay" in start_audits[-1][3]["error"]
    assert client.get("/api/workers/muse/sidecar").json()["running"] is False
    manager.binary = _listening_binary(tmp_path, port)
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200 and started.json()["running"] is True
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_config_write_failure_during_align_is_a_sidecar_error(tmp_path, monkeypatch):
    # A filesystem failure while start() aligns the config (full disk) is a
    # refused start with a reason — never a raw OSError escaping as a 500.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("k" * 32)
    real_write = manager._write_config_text
    manager._write_config_text = lambda text: (_ for _ in ()).throw(OSError("đĩa đầy (test)"))
    with pytest.raises(SidecarError, match="không khởi động được"):
        manager.start(api_keys=["n" * 32])  # new keys force an align rewrite
    assert manager.status()["running"] is False
    assert manager.config_api_keys() == ["k" * 32]  # the standing config was not half-rewritten
    manager._write_config_text = real_write
    assert manager.start(api_keys=["n" * 32])["running"] is True
    assert manager.stop()["running"] is False


def test_config_write_failure_during_login_bootstrap_is_a_sidecar_error(tmp_path, monkeypatch):
    # Same refusal shape on the login path: the first-press bootstrap cannot
    # write its config -> SidecarError (route: 409 + audit), no login state,
    # and the press recovers once the write works again.
    port = _isolated_port(monkeypatch)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=_login_run([]))
    real_write = manager._write_config_text
    manager._write_config_text = lambda text: (_ for _ in ()).throw(OSError("đĩa đầy (test)"))
    with pytest.raises(SidecarError, match="không chuẩn bị được"):
        manager.begin_login()
    assert manager._login_thread is None
    assert manager.login_state() == {"state": "unknown"}
    assert not manager.config_path.exists()
    manager._write_config_text = real_write
    manager.begin_login()
    manager._login_thread.join(timeout=10)
    assert manager.login_state()["state"] == "done"
    assert manager.stop()["running"] is False
