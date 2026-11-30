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
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from poc.kaggle_worker.config import ConfigError, load_config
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


def test_manager_status_without_a_binary(tmp_path):
    status = SidecarManager(tmp_path).status()
    assert status == {"installed": False, "pinned_version": PINNED_VERSION,
                      "binary": str(tmp_path / "muse-sidecar" / "cli-proxy-api"),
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


def test_begin_login_records_the_code_then_done(tmp_path):
    def fake_run(cmd, **kwargs):
        assert "--meta-login" in cmd
        return subprocess.CompletedProcess(cmd, 0,
                                           stdout="Open https://auth.meta.com/device\n"
                                                  "User code: ABCD-1234\n",
                                           stderr="")

    manager = SidecarManager(tmp_path, binary_path=_fake_binary(tmp_path), run_fn=fake_run)
    manager.ensure_config("k" * 32)
    assert manager.begin_login()["state"] in ("waiting", "done")  # a fast fake may finish already
    manager._login_thread.join(timeout=5)
    state = manager.login_state()
    assert state["state"] == "done" and state["login_url"] == "https://auth.meta.com/device"
    assert state["user_code"] == "ABCD-1234"


def test_begin_login_refuses_without_a_binary(tmp_path):
    with pytest.raises(SidecarError, match="chưa cài sidecar"):
        SidecarManager(tmp_path).begin_login()


def _models_routes(status=200, models=("muse-spark-1.3",)):
    return {("GET", BASE_URL + "/models"):
            (status, {"data": [{"id": m} for m in models]})}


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
                      "detail": "sidecar từ chối khóa — chưa đăng nhập Meta hoặc khóa đã đổi"}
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
        "ok": False, "detail": "worker Muse cần khóa sidecar (khóa Kite đã tạo khi thêm worker)"}
    down = asyncio.run(wk.test_connection({"type": "muse", "api_key": "k" * 32},
                                          session_factory=lambda: _DownSession({})))
    assert down == {"ok": False, "detail": "không kết nối được (ClientError)"}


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


def _listening_binary(tmp_path: Path) -> Path:
    """A fake sidecar that really opens TCP 8317 (so start()'s port wait passes) and sleeps;
    the HTTP answers still come from the fake session factory, not from this socket."""
    import sys

    script = tmp_path / "cli-proxy-api"
    script.write_text(
        f"#!{sys.executable}\n"
        "import socket, time\n"
        "s = socket.socket()\n"
        "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "s.bind(('127.0.0.1', 8317))\n"
        "s.listen(1)\n"
        "time.sleep(30)\n")
    script.chmod(0o755)
    return script


def test_router_status_start_health_login_stop(tmp_path):
    manager = SidecarManager(tmp_path, binary_path=_listening_binary(tmp_path),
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


def test_router_start_without_a_binary_is_409(tmp_path):
    manager = SidecarManager(tmp_path)  # no binary under tmp_path
    client, _ctx = _router_client(tmp_path, manager, auth=lambda request: None)
    assert client.post("/api/workers/muse/sidecar/start", json={}).status_code == 409


def test_router_auth_is_enforced(tmp_path):
    def _deny(request):
        raise HTTPException(401, "chưa đăng nhập")

    manager = SidecarManager(tmp_path)
    client, _ctx = _router_client(tmp_path, manager, auth=_deny)
    assert client.get("/api/workers/muse/sidecar").status_code == 401
    assert client.get("/api/workers/muse/health").status_code == 401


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


def test_provider_test_for_muse_needs_the_key_and_a_running_sidecar(site):  # noqa: F811 — see above
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/providers/test", headers=headers,
                       json={"type": "muse"}).json() == {
        "ok": False, "detail": "worker Muse cần khóa sidecar (khóa Kite đã tạo khi thêm worker)"}
    down = client.post("/api/providers/test", headers=headers,
                       json={"type": "muse", "api_key": "k" * 32}).json()
    assert down["ok"] is False and "không kết nối được" in down["detail"]
