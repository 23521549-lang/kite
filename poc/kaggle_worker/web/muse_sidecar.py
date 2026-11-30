"""Muse through a CLIProxyAPI sidecar: Kite manages the binary's life, never its code.

The sidecar is the upstream CLIProxyAPI binary (Go, MIT, router-for-me/CLIProxyAPI) run
beside Kite — Kite does not vendor or re-implement it. Kite only writes its v8 config,
starts/stops it, checks its health, and launches its Meta device-code login.

Pinned release (checked 2026-11-29 against the upstream release notes):
``8.1.8`` (2026-11-27), Linux x86_64 asset ``CLIProxyAPI_8.1.8_linux_amd64.tar.gz``,
SHA-256 ``3043da238fe86cd336dc8d30eed727a0ce3e0d30c7f9ee014a50576b2f11c6c8`` as published
by GitHub. ``install_archive`` re-verifies that hash and refuses a mismatch; a different
version needs its own published hash passed in — never reuse this one.

Config is the v8 nested layout from the release's own ``config.example.yaml`` (the old flat
v5 layout is not used): ``config-version: 8``; server 127.0.0.1:8317, discovery off;
management remote off, empty secret, control panel off; one Kite-generated client key in
``access.api-keys``; ``oauth.auth-dir`` ``~/.cli-proxy-api``. The login is the device-code
flow (``--meta-login``): the sidecar prints a link and a code, the owner opens it in a
browser, Meta mints the subscription key into the auth dir.

Pricing: calls through the sidecar ride the owner's Muse subscription, so the worker's
price is 0/token (see ``workers._build_muse_provider``). Whether 0 or Meta's reference
prices belong in the worker is still an open question for Huỳnh Ngọc Thuận — this module
records the subscription reading and does not decide it.

NOT RUN LIVE HERE: no real CLIProxyAPI binary has been downloaded or started in this
environment (the install/start/login paths are implemented and unit-tested against fakes
in tests/poc/kaggle_worker/test_workers_muse.py). The first real run has to happen on the
owner's machine, with the hash check above, before anyone reports the sidecar as working.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import tarfile
import threading
import time
from typing import Any, Callable
import urllib.request

UPSTREAM_REPO = "router-for-me/CLIProxyAPI"
PINNED_VERSION = "8.1.8"
PINNED_RELEASE_DATE = "2026-11-27"
PINNED_LINUX_AMD64_SHA256 = "3043da238fe86cd336dc8d30eed727a0ce3e0d30c7f9ee014a50576b2f11c6c8"
PINNED_LINUX_ARM64_SHA256 = "e0e3da2c044b26639165970d4486650477fd39ec492351542c3dc354944f8b41"
DEFAULT_PORT = 8317
BASE_URL = "http://127.0.0.1:8317/v1"
MODELS = ("muse-spark-1.3", "muse-wonder-1.0")
LOGIN_TIMEOUT_SECONDS = 300.0
START_WAIT_SECONDS = 10.0


class SidecarError(RuntimeError):
    """The sidecar cannot be installed, started, or reached (message is safe to show)."""


def download_url(version: str, system: str = "linux", arch: str = "amd64",
                 no_plugin: bool = False) -> str:
    """The upstream release asset URL (the ``CLIProxyAPI_<version>_<system>_<arch>.tar.gz``
    naming the release notes publish)."""
    suffix = "_no-plugin" if no_plugin else ""
    return (f"https://github.com/{UPSTREAM_REPO}/releases/download/v{version}/"
            f"CLIProxyAPI_{version}_{system}_{arch}{suffix}.tar.gz")


def build_config(api_key: str, auth_dir: str = "~/.cli-proxy-api") -> dict:
    """The v8 nested config, exactly as the pinned release's config.example.yaml lays it out.
    ``api_key`` is Kite's own client key: it authenticates Kite's gateway to the sidecar and
    is never the owner's Meta credential (that lives in the auth dir, minted by --meta-login)."""
    if not api_key or len(api_key) < 24:
        raise SidecarError("khóa sidecar phải dài ít nhất 24 ký tự")
    return {
        "config-version": 8,
        "server": {"host": "127.0.0.1", "port": DEFAULT_PORT, "discovery": {"enabled": False}},
        "management": {"allow-remote": False, "secret-key": "", "disable-control-panel": True},
        "access": {"api-keys": [api_key]},
        "oauth": {"auth-dir": auth_dir},
    }


def default_auth_dir() -> Path:
    return Path.home() / ".cli-proxy-api"


def server_command(binary: Path, config_path: Path) -> list[str]:
    return [str(binary), "--config", str(config_path)]


def login_command(binary: Path, config_path: Path) -> list[str]:
    """The Meta device-code login: prints a link and a code, then waits for the owner."""
    return [str(binary), "--config", str(config_path), "--meta-login"]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_archive(path: Path, sha256: str) -> None:
    """Refuse an archive whose hash is not the published one — a wrong binary never runs."""
    actual = _sha256(path)
    if actual.lower() != sha256.lower():
        raise SidecarError(f"SHA-256 không khớp (muốn {sha256[:16]}…, được {actual[:16]}…): "
                           "không cài file này")


def install_archive(archive_path: Path, dest_dir: Path, sha256: str) -> Path:
    """Verify, unpack the single ``cli-proxy-api`` binary from the release tarball, chmod +x.
    Anything else in the tarball is ignored; a tarball without the binary is refused."""
    verify_archive(archive_path, sha256)
    dest_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
    binary = dest_dir / "cli-proxy-api"
    with tarfile.open(archive_path, "r:gz") as archive:
        members = [m for m in archive.getmembers() if m.isfile()]
        member = next((m for m in members if Path(m.name).name == "cli-proxy-api"), None)
        if member is None:
            names = ", ".join(m.name for m in members[:10])
            raise SidecarError(f"file tải về không có binary cli-proxy-api (có: {names or 'trống'})")
        member.name = "cli-proxy-api"  # never trust the tarball's own path
        archive.extract(member, dest_dir, filter="data")
    os.chmod(binary, 0o755)
    return binary


def download_archive(version: str, dest_dir: Path, *, sha256: str | None = None,
                     system: str = "linux", arch: str = "amd64", no_plugin: bool = False,
                     urlopen: Callable | None = None) -> Path:
    """Fetch the pinned release asset and verify it. The pinned version's hash is built in;
    any other version must bring its own published hash, or the download is refused."""
    if sha256 is None:
        if version != PINNED_VERSION or (system, arch, no_plugin) != ("linux", "amd64", False):
            raise SidecarError("chỉ bản ghim sẵn mới có hash kèm theo; bản khác phải đưa hash đã công bố")
        sha256 = PINNED_LINUX_AMD64_SHA256
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"CLIProxyAPI_{version}_{system}_{arch}.tar.gz"
    opener = urlopen or urllib.request.urlopen
    with opener(download_url(version, system, arch, no_plugin)) as response, target.open("wb") as out:
        shutil.copyfileobj(response, out)
    verify_archive(target, sha256)
    return target


_URL = re.compile(r"https?://[^\s\"'<>]+")
_CODE = re.compile(r"(?im)^.*\b(?:user\s+)?code\b[^A-Za-z0-9]*([A-Za-z0-9][A-Za-z0-9\-]{3,})\s*$")
_EMAIL = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _find_email(data: Any) -> str | None:
    """First plausible "email" value in a parsed JSON document (depth-first)."""
    if isinstance(data, dict):
        for key, value in data.items():
            if isinstance(key, str) and key.lower() == "email" and isinstance(value, str) \
                    and _EMAIL.fullmatch(value.strip()):
                return value.strip()
            found = _find_email(value)
            if found is not None:
                return found
    elif isinstance(data, list):
        for item in data:
            found = _find_email(item)
            if found is not None:
                return found
    return None


def _email_from_auth_dir(auth_dir: Path, *, _max_files: int = 50) -> str | None:
    """First plausible "email" value in the auth dir's JSON files, else None.

    The exact layout of the pinned release's auth dir has NOT been verified against a real
    --meta-login run yet, so this only trusts a JSON field literally named "email" holding a
    well-formed address; anything else (a missing file, an unexpected layout, a malformed
    address) reads as "no email found", never a guessed one.
    """
    try:
        files = sorted(p for p in Path(auth_dir).rglob("*.json") if p.is_file())[:_max_files]
    except OSError:
        return None
    for path in files:
        try:
            if path.stat().st_size > 1 << 20:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        found = _find_email(data)
        if found is not None:
            return found
    return None


def parse_login_output(text: str) -> dict:
    """Best-effort read of --meta-login's output: the link to open and the code to type.

    The exact wording of the pinned release's output has NOT been verified against a real
    run yet, so this only trusts two shapes — a URL (preferring one on meta.com) and a line
    that literally labels a code — and otherwise returns the raw tail for the owner to read.
    A missing code is reported as missing, never guessed.
    """
    urls = _URL.findall(text or "")
    url = next((u.rstrip(".,)") for u in urls if "meta.com" in u),
               next((u.rstrip(".,)") for u in urls), None))
    code = next((m.group(1) for line in (text or "").splitlines()
                 if (m := _CODE.match(line))), None)
    tail = "\n".join((text or "").splitlines()[-20:])
    return {"login_url": url, "user_code": code, "raw_tail": tail}


class SidecarManager:
    """The sidecar's life on this machine: config, binary, process, login state.

    All state lives under ``state_dir/muse-sidecar`` (config.yaml 0600, sidecar.pid,
    sidecar.log, login.json); the Meta credentials stay in the auth dir the config points
    at. ``popen``/``run_fn`` are injectable so tests can stand in a fake binary.
    """

    def __init__(self, state_dir: Path, *, binary_path: Path | None = None,
                 auth_dir: Path | str | None = None, popen: Callable | None = None,
                 run_fn: Callable | None = None) -> None:
        self.dir = Path(state_dir) / "muse-sidecar"
        self.binary = Path(binary_path) if binary_path is not None else self.dir / "cli-proxy-api"
        self.config_path = self.dir / "config.yaml"
        self.auth_dir = Path(auth_dir) if auth_dir is not None else default_auth_dir()
        self.pid_file = self.dir / "sidecar.pid"
        self.log_file = self.dir / "sidecar.log"
        self.login_file = self.dir / "login.json"
        self._popen = popen or subprocess.Popen
        self._run = run_fn or subprocess.run
        self._proc: subprocess.Popen | None = None
        self._login_thread: threading.Thread | None = None

    # ------------------------------------------------------------------ files
    @property
    def installed(self) -> bool:
        return self.binary.is_file() and os.access(self.binary, os.X_OK)

    def ensure_config(self, api_key: str) -> tuple[Path, bool]:
        """Write the v8 config (0600, folder 0700) if there is none; an existing config is
        never overwritten — rotating the key means rewriting it on purpose, not by starting."""
        import yaml

        if self.config_path.is_file():
            return self.config_path, False
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        text = yaml.safe_dump(build_config(api_key, str(self.auth_dir)),
                              sort_keys=False, allow_unicode=True)
        temp = self.config_path.with_name(self.config_path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temp, self.config_path)
        return self.config_path, True

    def config_api_key(self) -> str | None:
        """The client key the sidecar config holds (the key Kite's gateway must present)."""
        import yaml

        if not self.config_path.is_file():
            return None
        keys = (yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}).get("access") or {}
        found = keys.get("api-keys") or []
        return str(found[0]) if found else None

    def account_email(self) -> str | None:
        """The Meta account's email, read from the sidecar's own token store — never typed in.

        Best-effort (see _email_from_auth_dir): the auth dir's file layout is not yet verified
        against a real run, so this returns None when the token store carries no email. A None
        here means "no email found in the token store", not "nobody is logged in".
        """
        return _email_from_auth_dir(self.auth_dir)

    # ------------------------------------------------------------------ process
    def _pid(self) -> int | None:
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        try:  # a zombie still answers kill(pid, 0) but is already dead (Linux)
            if Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].startswith("Z"):
                return None
        except (OSError, IndexError):
            pass
        return pid

    def _port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", DEFAULT_PORT), timeout=1):
                return True
        except OSError:
            return False

    def status(self) -> dict:
        pid = self._pid()
        login = self.login_state()
        return {"installed": self.installed, "pinned_version": PINNED_VERSION,
                "binary": str(self.binary), "running": pid is not None, "pid": pid,
                "port_open": self._port_open(), "config_exists": self.config_path.is_file(),
                "auth_dir_exists": self.auth_dir.is_dir(), "login": login.get("state", "unknown"),
                "base_url": BASE_URL}

    def start(self, api_key: str | None = None, *, wait_port: bool = True,
              timeout: float = START_WAIT_SECONDS) -> dict:
        """Start the sidecar (no-op if it is already up). Without a config, ``api_key`` is
        required so one can be written first; with a config, the stored key stands."""
        if self._pid() is not None:
            return self.status()
        if not self.installed:
            raise SidecarError("chưa cài sidecar CLIProxyAPI (tải bản ghim "
                               f"{PINNED_VERSION} rồi kiểm SHA-256 trước khi cài)")
        if not self.config_path.is_file():
            if not api_key:
                raise SidecarError("chưa có cấu hình sidecar: đưa khóa client của worker Muse để tạo")
            self.ensure_config(api_key)
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("ab") as log:
            proc = self._popen(server_command(self.binary, self.config_path),
                               stdout=log, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, start_new_session=True)
        self._proc = proc
        self.pid_file.write_text(str(proc.pid), encoding="utf-8")
        if wait_port:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self._port_open():
                    return self.status()
                time.sleep(0.2)
            # Do not leave a half-started process behind: stop what start() just launched.
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except OSError:
                    pass
            self._proc = None
            self.pid_file.unlink(missing_ok=True)
            raise SidecarError(f"sidecar đã chạy (pid {proc.pid}) nhưng cổng {DEFAULT_PORT} "
                               "không mở — xem muse-sidecar/sidecar.log")
        return self.status()

    def stop(self) -> dict:
        pid = self._pid()
        if pid is None:
            self.pid_file.unlink(missing_ok=True)
            return self.status()
        proc, self._proc = self._proc, None
        if proc is not None and proc.pid == pid:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
                time.sleep(0.1)
            else:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        self.pid_file.unlink(missing_ok=True)
        return self.status()

    # ------------------------------------------------------------------ login
    def login_state(self) -> dict:
        try:
            state = json.loads(self.login_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"state": "unknown"}
        return state if isinstance(state, dict) else {"state": "unknown"}

    def _write_login_state(self, state: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temp = self.login_file.with_name(self.login_file.name + ".tmp")
        temp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, self.login_file)

    def begin_login(self) -> dict:
        """Start --meta-login in the background and return at once: the owner completes the
        device-code flow in a browser while the front end polls GET .../muse/login. A login
        already running is not started twice."""
        if not self.installed:
            raise SidecarError("chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài")
        if not self.config_path.is_file():
            raise SidecarError("chưa có cấu hình sidecar: khởi động sidecar trước để tạo")
        current = self.login_state()
        if current.get("state") in ("waiting", "code_ready") and self._login_thread is not None \
                and self._login_thread.is_alive():
            return current
        self._write_login_state({"state": "waiting", "login_url": None, "user_code": None})

        def _run() -> None:
            try:
                done = self._run(login_command(self.binary, self.config_path),
                                 capture_output=True, text=True,
                                 timeout=LOGIN_TIMEOUT_SECONDS)
                parsed = parse_login_output((done.stdout or "") + "\n" + (done.stderr or ""))
                if done.returncode == 0:
                    self._write_login_state({"state": "done", "login_url": parsed["login_url"],
                                             "user_code": parsed["user_code"]})
                else:
                    self._write_login_state({"state": "failed", "login_url": parsed["login_url"],
                                             "user_code": parsed["user_code"],
                                             "detail": parsed["raw_tail"][-500:]})
            except Exception as exc:  # noqa: BLE001 — the login thread must record, not die silent
                self._write_login_state({"state": "failed", "login_url": None, "user_code": None,
                                         "detail": str(exc)[:500]})

        self._login_thread = threading.Thread(target=_run, name="kite-muse-login", daemon=True)
        self._login_thread.start()
        return self.login_state()

    # ------------------------------------------------------------------ health
    async def check_login(self, *, session_factory: Callable | None = None) -> dict:
        """Ask the sidecar who it serves: GET /v1/models with the client key. 200 lists the
        models the logged-in Meta account can use (logged in); 401 means the key is refused
        or nobody is logged in; unreachable means the sidecar is down. Never invents a login.
        When logged in, ``email`` carries the Meta account's address read from the sidecar's
        token store (``account_email``) — None when the token store carries no email."""
        import aiohttp

        factory = session_factory or aiohttp.ClientSession
        api_key = self.config_api_key()
        if api_key is None:
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": "chưa có cấu hình sidecar"}
        timeout = aiohttp.ClientTimeout(total=10)
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with factory() as session:
                async with session.get(BASE_URL + "/models", headers=headers,
                                       timeout=timeout) as response:
                    text = await response.text()
                    if response.status == 401:
                        return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                                "detail": "sidecar từ chối khóa — chưa đăng nhập Meta hoặc khóa đã đổi"}
                    if response.status != 200:
                        return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                                "detail": f"HTTP {response.status}: {text[:200]}"}
                    data = json.loads(text) if text.strip() else {}
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": f"không nối được sidecar ở {BASE_URL} (chưa chạy?)"}
        models = [m.get("id") for m in data.get("data") or [] if isinstance(m, dict)]
        return {"ok": True, "logged_in": True, "reachable": True,
                "email": self.account_email(),
                "detail": f"đã đăng nhập Meta; sidecar liệt kê {len(models)} model",
                "models": models}
