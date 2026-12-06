"""Muse first-run routes (Việc 3 vòng 3, V3-2): the empty state must not dead-end.

First visit to the Meta form: no Muse worker and no sidecar config exist yet.
The login path is the way out of that state, so it must never answer a 409
that sends the owner to create a worker first (the worker needs the login).
V3-1 (muse_sidecar.py) makes ``begin_login`` ensure the sidecar config +
client key on that first call; these tests pin the route half of the
contract in workers_api.py:

- POST /api/workers/muse/login in the empty state answers 202 and leaves a
  reachable sidecar behind (best-effort start, aligned to the Muse
  workers' keys when workers exist), because GET .../muse/health can only
  confirm a login through a running sidecar;
- after that first login call, GET /api/workers/muse/sidecar/key returns
  the ensured key (``configured=true``);
- the read routes (status, login poll, health, key) answer usable 200
  payloads in the empty state, and sidecar/start works with only the
  login-ensured config (still 409 with neither worker nor config).

The stub manager below carries V3-1's first-run contract so the route tests
pin the route behaviour on its own; the composed test at the end runs the
same first press against the real SidecarManager (V3-1 landed during this
lane: ``begin_login`` mints the key, writes the config and starts the
sidecar before --meta-login).
"""

from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from poc.kaggle_worker.config import load_config
from poc.kaggle_worker.web import muse_sidecar
from poc.kaggle_worker.web import workers as wk
from poc.kaggle_worker.web import workers_api
from poc.kaggle_worker.web.muse_sidecar import BASE_URL, SidecarError, SidecarManager
from tests.poc.kaggle_worker.test_launcher import raw_config


def _config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    return path


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _listening_binary(tmp_path: Path, port: int) -> Path:
    """A fake sidecar that really opens TCP ``port`` and sleeps (start()'s port
    wait passes); the port is an isolated free port, never the real 8317."""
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


class _FirstRunManager:
    """SidecarManager stand-in carrying V3-1's first-run contract: the first
    ``begin_login`` ensures the sidecar config + client key when none exists."""

    def __init__(self, tmp_path: Path, *, start_error: str | None = None,
                 login_error: str | None = None) -> None:
        self.config_path = tmp_path / "muse-sidecar" / "config.yaml"
        self._key: str | None = None
        self._state: dict = {"state": "unknown"}
        self.running = False
        self.start_calls: list = []
        self._start_error = start_error
        self._login_error = login_error

    def config_api_key(self) -> str | None:
        return self._key

    def begin_login(self) -> dict:
        if self._login_error is not None:
            raise SidecarError(self._login_error)
        if self._key is None:  # V3-1: first login ensures config + key
            self._key = "k" * 32
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text("ensured-by-first-login")
        self._state = {"state": "waiting", "login_url": None, "user_code": None}
        return dict(self._state)

    def login_state(self) -> dict:
        return dict(self._state)

    def start(self, api_key: str | None = None, *, api_keys: list[str] | None = None) -> dict:
        self.start_calls.append(api_keys)
        if self._start_error is not None:
            raise SidecarError(self._start_error)
        self.running = True
        return self.status()

    def stop(self) -> dict:
        self.running = False
        return self.status()

    def status(self) -> dict:
        return {"installed": True, "running": self.running,
                "config_exists": self.config_path.is_file(), "base_url": BASE_URL}

    async def check_login(self, *, session_factory=None) -> dict:
        if self._key is None:
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": "chưa có cấu hình sidecar"}
        if not self.running:
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": f"không nối được sidecar ở {BASE_URL} (chưa chạy?)"}
        return {"ok": True, "logged_in": True, "reachable": True, "email": None,
                "detail": "đã đăng nhập Meta", "models": ["muse-spark-1.3"]}


def _client(tmp_path: Path, manager, audits: list | None = None):
    config_path = _config_file(tmp_path)
    ctx = SimpleNamespace(state_dir=tmp_path, config_path=config_path, sealer=None,
                          http_factory=None,
                          config=lambda: load_config(config_path))
    app = FastAPI()
    workers_api.register_muse_routes(
        app, ctx, auth=lambda request: None,
        audit=(lambda session, action, target, ok, detail=None:
               audits.append((action, target, ok, detail))) if audits is not None else None,
        manager_factory=lambda _ctx: manager)
    return TestClient(app, raise_server_exceptions=False), config_path


# ------------------------------------------------------------------ login: the way out of the empty state
def test_first_run_login_ensures_key_and_starts_sidecar(tmp_path):
    manager = _FirstRunManager(tmp_path)
    client, _config_path = _client(tmp_path, manager)
    before = client.get("/api/workers/muse/sidecar/key").json()
    assert before == {"api_key": None, "base_url": BASE_URL, "configured": False}

    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202, login.text
    assert login.json()["state"] == "waiting"

    # The login left a running sidecar behind (stored config keys: no worker
    # exists yet), so health can confirm the login once the owner finishes
    # the device-code flow — no "create a worker first" dead end.
    assert manager.start_calls == [None]
    health = client.get("/api/workers/muse/health").json()
    assert health["reachable"] is True and health["logged_in"] is True

    # After the first login call the key route returns the ensured key.
    after = client.get("/api/workers/muse/sidecar/key").json()
    assert after == {"api_key": "k" * 32, "base_url": BASE_URL, "configured": True}


def test_first_run_login_survives_sidecar_start_failure(tmp_path):
    manager = _FirstRunManager(
        tmp_path, start_error="cổng 8317 đang bị tiến trình khác giữ")
    audits: list = []
    client, _config_path = _client(tmp_path, manager, audits)
    login = client.post("/api/workers/muse/login")
    # The device-code login needs no server: a start failure must not fail it.
    assert login.status_code == 202, login.text
    assert manager.start_calls == [None]
    health = client.get("/api/workers/muse/health").json()
    assert health["reachable"] is False and health["logged_in"] is False
    # The failed start is on the audit record (without any key value).
    action, _target, ok, detail = audits[-1]
    assert (action, ok) == ("muse_login", True)
    assert "cổng 8317" in (detail or {}).get("sidecar_start_error", "")


def test_login_aligns_sidecar_to_worker_keys_when_workers_exist(tmp_path):
    manager = _FirstRunManager(tmp_path)
    manager._key = "o" * 32  # login-ensured install key, stale vs the worker's
    manager.config_path.parent.mkdir(parents=True, exist_ok=True)
    manager.config_path.write_text("ensured-by-first-login")
    client, config_path = _client(tmp_path, manager)
    wk.add_worker(config_path, {"type": "muse", "id": "muse-han", "api_key": "w" * 32})

    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202, login.text
    # Starting on login aligns to the worker's key, like sidecar/start does,
    # so the gateway is never refused 401 for key mismatch afterwards.
    assert manager.start_calls == [["w" * 32]]


def test_login_refusal_does_not_start_sidecar(tmp_path):
    manager = _FirstRunManager(
        tmp_path, login_error="chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài")
    audits: list = []
    client, _config_path = _client(tmp_path, manager, audits)
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 409
    assert "chưa cài sidecar" in login.json()["detail"]
    assert manager.start_calls == []
    assert audits[-1][0] == "muse_login" and audits[-1][2] is False


# ------------------------------------------------------------------ empty-state reads stay usable
def test_first_run_empty_state_reads_are_usable(tmp_path):
    manager = SidecarManager(tmp_path)  # no binary, no config, no worker
    client, _config_path = _client(tmp_path, manager)
    status = client.get("/api/workers/muse/sidecar")
    assert status.status_code == 200
    assert status.json()["installed"] is False
    assert status.json()["config_exists"] is False
    assert client.get("/api/workers/muse/login").json() == {"state": "unknown"}
    health = client.get("/api/workers/muse/health").json()
    assert health == {"ok": False, "logged_in": False, "reachable": False, "email": None,
                      "detail": "chưa có cấu hình sidecar"}
    assert client.get("/api/workers/muse/sidecar/key").json() == {
        "api_key": None, "base_url": BASE_URL, "configured": False}
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


def test_start_with_only_login_config_starts_pre_worker(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(muse_sidecar, "DEFAULT_PORT", port)
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port))
    manager.ensure_config("c" * 32)  # what the first login call leaves behind
    client, _config_path = _client(tmp_path, manager)
    started = client.post("/api/workers/muse/sidecar/start", json={})
    assert started.status_code == 200, started.text
    assert started.json()["running"] is True
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False


# ------------------------------------------------------------------ composed with the real manager (V3-1)
def test_first_run_login_with_real_manager(tmp_path, monkeypatch):
    port = _free_port()
    monkeypatch.setattr(muse_sidecar, "DEFAULT_PORT", port)

    def fake_login_run(cmd, **kwargs):
        assert "--meta-login" in cmd
        return subprocess.CompletedProcess(
            cmd, 0, stdout="Open https://auth.meta.com/device\nUser code: ABCD-1234\n",
            stderr="")

    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path, port),
                             run_fn=fake_login_run)
    client, _config_path = _client(tmp_path, manager)
    login = client.post("/api/workers/muse/login")
    assert login.status_code == 202, login.text
    manager._login_thread.join(timeout=5)
    assert client.get("/api/workers/muse/login").json()["state"] == "done"
    key = client.get("/api/workers/muse/sidecar/key").json()
    assert key["configured"] is True and len(key["api_key"]) >= 24
    assert client.post("/api/workers/muse/sidecar/stop").json()["running"] is False
