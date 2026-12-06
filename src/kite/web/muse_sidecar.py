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
management remote off, empty secret, control panel off; the Muse workers' client keys in
``access.api-keys``; ``oauth.auth-dir`` ``<state_dir>/muse-sidecar/auth`` (beside the
config; a config already on disk wins — ``SidecarManager.auth_dir`` reads it back, so
status and the token-store email never look at a stale default). The login is the
device-code flow (``--meta-login``): the sidecar prints a link and a code, the owner
opens it in a browser, Meta mints the subscription key into the auth dir. The login
path bootstraps itself on a fresh machine (``SidecarManager._ensure_login_prerequisites``):
with no config standing it mints the sidecar's client key (``token_urlsafe(32)``,
never logged), writes the v8 config, and starts the sidecar before ``--meta-login``
runs, so the first "Đăng nhập Meta" press works before any Muse worker exists. The
minted install-time key is what the form prefills from GET .../muse/sidecar/key and
the worker then adopts into its own 0600 secret file; once workers exist, ``start``
realigns the config to the workers' keys, so the bootstrap key never locks a worker out.

Pricing: calls through the sidecar ride the owner's Muse subscription, so the worker's
price is 0/token (see ``workers._build_muse_provider``). Whether 0 or Meta's reference
prices belong in the worker is still an open question for Huỳnh Ngọc Thuận — this module
records the subscription reading and does not decide it.

RUN LIVE 2026-12-02 (lane v4-sidecar-install): the pinned binary was installed with the
hash check above and started on 127.0.0.1:8317; key checks answered as designed (401
without/with a wrong key, 200 with the client key) and the not-logged-in sidecar listed
zero models (log: ``0 Meta API keys``, auth dir holding only ``kv.db``). The Meta login
itself has NOT been completed (the owner declined it), so the token store's exact layout
is still unverified — ``check_login`` therefore trusts two independent evidences (a
listed Muse model, or a credential document in the auth dir) and reports an empty model
list as not logged in, never as a login.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets as token_secrets
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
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
# The pinned binary issues one device code valid for 600 s (checked live
# 2026-12-02: "This will timeout in 600 seconds if not authorized"). The form's
# approved behaviour is a code that refreshes every 60 s, so the manager
# rotates: after 60 s it restarts --meta-login for a fresh code and publishes
# it over the old one.
CODE_ROTATE_SECONDS = 60.0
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
    """The pre-2026-12-02 auth-dir default. ``SidecarManager`` no longer defaults
    to it (see ``SidecarManager.auth_dir``); kept so a config written with the
    old default still resolves through the config read-back."""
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


def _redact(text: str, keys: Any) -> str:
    """``text`` with every client key replaced by ``***``.

    Upstream text (a sidecar error body, --meta-login's output tail) is
    untrusted: whatever answered could echo the key Kite presented, and that
    text lands in health/login responses and the login state file. The key
    itself is only ever served by the audited key route.
    """
    redacted = str(text)
    for key in keys or ():
        if key:
            redacted = redacted.replace(str(key), "***")
    return redacted


def _os_error_reason(exc: OSError) -> str:
    """An OSError's reason without its filename: ``str(exc)`` appends the
    local path the error was raised with, and these reasons land in 409
    answers and audit details — name the failure, not the file."""
    reason = exc.strerror or type(exc).__name__
    return f"{reason} (errno {exc.errno})" if exc.errno is not None else reason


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


# Field names a Meta credential document is expected to carry. HYPOTHESIS (no
# real --meta-login has completed yet, so the token store's exact layout is
# unverified): the pinned sidecar mints a subscription key into the auth dir
# (its pre-login log reads "0 Meta API keys"), so a credential document should
# hold a token/key field and identify itself as Meta's — by a type/provider
# field, a meta-named key, or a meta-named file. Re-verify against the real
# layout at the first completed login; until then a missed layout cannot hide
# a working login, because check_login also accepts a listed Muse model.
_META_TOKEN_KEYS = {"access_token", "refresh_token", "id_token", "api_key", "apikey",
                    "api-key", "subscription_key", "meta_api_key", "meta-api-key", "token"}
_META_IDENTITY_KEYS = {"type", "provider", "platform", "service", "kind", "brand"}


def _credential_evidence(data: Any) -> tuple[bool, bool]:
    """(names Meta, holds a token) for one parsed JSON document, searched recursively."""
    names_meta = holds_token = False
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(key, str):
                    lowered = key.lower()
                    if isinstance(value, str) and len(value.strip()) >= 8 and (
                            lowered in _META_TOKEN_KEYS or "token" in lowered
                            or "api_key" in lowered or "apikey" in lowered):
                        holds_token = True
                    if "meta" in lowered and isinstance(value, str) and value.strip():
                        names_meta = True
                    if lowered in _META_IDENTITY_KEYS and isinstance(value, str) \
                            and "meta" in value.lower():
                        names_meta = True
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
    return names_meta, holds_token


def _has_meta_credential(auth_dir: Path, *, _max_files: int = 50) -> bool:
    """True when the sidecar's token store holds a Meta credential document.

    Checked live 2026-12-02 against the pinned release before any login: the
    auth dir held only ``kv.db`` and the sidecar logged ``0 Meta API keys`` —
    so ``kv.db`` alone is not login evidence. A JSON document counts only
    when it both identifies as Meta's and holds a token/key field (see
    ``_META_TOKEN_KEYS``): an unrelated JSON file (``{"theme": "dark"}``) or
    another provider's credential sharing the auth dir must not read as a
    Meta login. The exact token layout is still unverified against a
    completed login — this is the documented hypothesis above, and
    ``check_login`` also accepts a listed Muse model as independent
    evidence, so a layout this helper misses cannot hide a working login.
    """
    try:
        files = sorted(p for p in Path(auth_dir).rglob("*.json") if p.is_file())[:_max_files]
    except OSError:
        return False
    for path in files:
        try:
            if path.stat().st_size > 1 << 20:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not data:
            continue
        names_meta, holds_token = _credential_evidence(data)
        if holds_token and (names_meta or "meta" in path.stem.lower()):
            return True
    return False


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
                 run_fn: Callable | None = None,
                 code_rotate_seconds: float = CODE_ROTATE_SECONDS) -> None:
        self.dir = Path(state_dir) / "muse-sidecar"
        self.binary = Path(binary_path) if binary_path is not None else self.dir / "cli-proxy-api"
        self.config_path = self.dir / "config.yaml"
        self._auth_dir = Path(auth_dir) if auth_dir is not None else None
        self.pid_file = self.dir / "sidecar.pid"
        self.log_file = self.dir / "sidecar.log"
        self.login_file = self.dir / "login.json"
        self._popen = popen or subprocess.Popen
        self._code_rotate_seconds = code_rotate_seconds
        self._run_fn = run_fn
        self._run = run_fn or subprocess.run
        self._proc: subprocess.Popen | None = None
        self._login_thread: threading.Thread | None = None
        self._login_lock = threading.Lock()
        # Serializes start()/stop(): without it two racing starts both pass
        # the "not running" check, both spawn, and the loser dies on bind,
        # reports our own winner as a foreign port holder, and unlinks the
        # winner's pid file. Re-entrant: start() restarts via stop().
        self._lifecycle_lock = threading.RLock()

    @property
    def auth_dir(self) -> Path:
        """The auth dir the sidecar actually uses: the explicit override when one
        was given, else ``oauth.auth-dir`` read back from the config on disk, else
        ``muse-sidecar/auth`` beside the config (what ``ensure_config`` writes).
        Reading the config keeps ``status``/``account_email`` honest when the
        config was written elsewhere — the pre-2026-12-02 default
        ``~/.cli-proxy-api`` reported ``auth_dir_exists=False`` and email None
        while the sidecar ran with ``muse-sidecar/auth``."""
        if self._auth_dir is not None:
            return self._auth_dir
        configured = self._config_auth_dir()
        return configured if configured is not None else self.dir / "auth"

    def _config_auth_dir(self) -> Path | None:
        import yaml

        if not self.config_path.is_file():
            return None
        try:
            data = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001 — status must not crash on a malformed config
            return None
        if not isinstance(data, dict):
            return None
        value = (data.get("oauth") or {}).get("auth-dir") if isinstance(data.get("oauth"), dict) else None
        return Path(str(value)).expanduser() if value else None

    # ------------------------------------------------------------------ files
    @property
    def installed(self) -> bool:
        return self.binary.is_file() and os.access(self.binary, os.X_OK)

    def _atomic_write(self, path: Path, text: str) -> None:
        """Atomically replace ``path`` at 0600 in the 0700 sidecar folder.

        The temp is unique per write (mkstemp: O_EXCL, 0600 from birth), so
        a planted ``<name>.tmp`` symlink is never written through — the
        config holds the client api key — and writers never share a temp."""
        if self.dir.is_symlink():
            raise SidecarError(f"{self.dir} là symlink; thư mục sidecar phải là thư mục thật")
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        fd, temp_name = tempfile.mkstemp(dir=self.dir, prefix=f".{path.name}.", suffix=".tmp")
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
            os.replace(temp, path)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise

    def _write_config_text(self, text: str) -> None:
        """Atomically replace config.yaml (0600, folder 0700)."""
        self._atomic_write(self.config_path, text)

    def _tighten_auth_dir(self) -> None:
        """The auth dir holds the Meta credential: owner-only once it stands."""
        if self.auth_dir.is_dir():
            os.chmod(self.auth_dir, 0o700)

    def _tighten_config_perms(self) -> None:
        """Force the config folder 0700 and the config file 0600 in place.

        A hand edit (or an editor rewriting the file) can loosen both modes
        without changing a byte of content; align/ensure must still leave the
        key unreadable to other local users, rewrite or not.
        """
        if self.dir.is_dir() and not self.dir.is_symlink():
            os.chmod(self.dir, 0o700)
        if self.config_path.is_file() and not self.config_path.is_symlink():
            os.chmod(self.config_path, 0o600)

    def _write_private_text(self, path: Path, text: str) -> None:
        """Atomically write a small state file (0600, folder 0700)."""
        self._atomic_write(path, text)

    def ensure_config(self, api_key: str) -> tuple[Path, bool]:
        """Write the v8 config (0600, folder 0700) if there is none; an existing config is
        never overwritten — rotating the key means rewriting it on purpose, not by starting.
        The on-purpose rewrite is ``align_config``, called from ``start`` with the Muse
        workers' keys."""
        import yaml

        if self.config_path.is_file() and not self.config_path.is_symlink():
            self._tighten_config_perms()  # content stands; loosened modes do not
            return self.config_path, False
        self._write_config_text(yaml.safe_dump(build_config(api_key, str(self.auth_dir)),
                                               sort_keys=False, allow_unicode=True))
        return self.config_path, True

    def _load_config(self) -> dict:
        """The config on disk as a dict; {} when missing or malformed (never raises)."""
        import yaml

        if not self.config_path.is_file() or self.config_path.is_symlink():
            return {}  # a symlinked config is not Kite's: align regenerates a real one
        try:
            data = yaml.safe_load(self.config_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 — a malformed config reads as "no config" here;
            return {}       # align_config regenerates it, status must not crash on it
        return data if isinstance(data, dict) else {}

    def config_api_keys(self) -> list[str]:
        """Every client key the sidecar config accepts (``access.api-keys``).

        A malformed config (broken YAML, ``access`` not a mapping, ``api-keys``
        not a list) reads as no keys rather than raising: ``align_config``
        regenerates such a config, and ``check_login`` reports it as missing.
        """
        access = self._load_config().get("access")
        keys = access.get("api-keys") if isinstance(access, dict) else None
        if not isinstance(keys, list):
            return []
        return [str(k) for k in keys if str(k)]

    def config_api_key(self) -> str | None:
        """The first client key the sidecar config holds (the key ``check_login`` presents)."""
        keys = self.config_api_keys()
        return keys[0] if keys else None

    def align_config(self, api_keys: list[str]) -> bool:
        """Make the sidecar accept exactly the Muse workers' client keys.

        The workers' secret files are the single key source (the gateway presents
        each worker's own key), so a config written before any worker existed —
        with an independent install-time key — must be rewritten to the workers'
        keys or every gateway call answers 401. A malformed config is
        regenerated, not kept and not raised on. Aligning also forces the
        safety fields back to ``build_config``'s values (loopback host and
        port, discovery off, management remote off with no secret and the
        control panel off): align is the only place Kite rewrites this
        config, so a hand-edited ``host: 0.0.0.0`` must not survive it.
        Every other setting is kept (including the ``server-id`` the sidecar
        adds itself and the configured ``oauth.auth-dir``). Returns True when
        the config was (re)written.
        """
        import yaml

        desired = [k for k in dict.fromkeys(api_keys) if k]
        if not desired:
            raise SidecarError("cần ít nhất một khóa client để căn cấu hình sidecar")
        for key in desired:
            if len(key) < 24:
                raise SidecarError("khóa sidecar phải dài ít nhất 24 ký tự")
        data = self._load_config()
        if not data:  # missing or malformed: regenerate the whole v8 config
            data = build_config(desired[0], str(self.auth_dir))
            data["access"]["api-keys"] = desired
            self._write_config_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
            return True
        aligned = self._forced_safe(data, desired)
        if aligned == data and set(self.config_api_keys()) == set(desired):
            self._tighten_config_perms()  # content stands; loosened modes do not
            return False  # keys already match and every safety field already stands
        self._write_config_text(yaml.safe_dump(aligned, sort_keys=False, allow_unicode=True))
        return True

    def _forced_safe(self, data: dict, desired: list[str]) -> dict:
        """``data`` with the keys replaced and the safety fields forced to build_config's."""
        import copy

        aligned = copy.deepcopy(data)
        aligned["config-version"] = 8
        server = aligned.get("server") if isinstance(aligned.get("server"), dict) else {}
        server.update({"host": "127.0.0.1", "port": DEFAULT_PORT})
        discovery = server.get("discovery") if isinstance(server.get("discovery"), dict) else {}
        discovery["enabled"] = False
        server["discovery"] = discovery
        aligned["server"] = server
        management = aligned.get("management") if isinstance(aligned.get("management"), dict) else {}
        management.update({"allow-remote": False, "secret-key": "", "disable-control-panel": True})
        aligned["management"] = management
        access = aligned.get("access") if isinstance(aligned.get("access"), dict) else {}
        access["api-keys"] = desired
        aligned["access"] = access
        oauth = aligned.get("oauth") if isinstance(aligned.get("oauth"), dict) else {}
        oauth.setdefault("auth-dir", str(self.auth_dir))
        aligned["oauth"] = oauth
        return aligned

    def account_email(self) -> str | None:
        """The Meta account's email, read from the sidecar's own token store — never typed in.

        Best-effort (see _email_from_auth_dir): the auth dir's file layout is not yet verified
        against a real run, so this returns None when the token store carries no email. A None
        here means "no email found in the token store", not "nobody is logged in".
        """
        return _email_from_auth_dir(self.auth_dir)

    # ------------------------------------------------------------------ process
    def _pid(self) -> int | None:
        """The pid in the pid file, but only while it still is this sidecar.

        A pid alone proves nothing: after a crash the number can be reused by
        an unrelated process, and trusting it would report a false "running"
        and make ``stop()`` kill a stranger. So the process must still answer
        kill(pid, 0), not be a zombie, and its command line must name the
        ``cli-proxy-api`` binary running with this manager's ``--config``.
        A process this manager spawned itself (``self._proc``) is known by
        identity and needs no cmdline read — that also covers the brief
        fork-before-exec window, and identity wins over the pid file: a pid
        file deleted or clobbered under the running sidecar must not make
        status report "down", start report our own sidecar as a foreign
        port holder, or stop orphan the process on the port.
        """
        if self._proc is not None and self._proc.poll() is None:
            return self._proc.pid
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return None
        if self._proc is not None and self._proc.pid == pid:
            return pid if self._proc.poll() is None else None
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        try:  # a zombie still answers kill(pid, 0) but is already dead (Linux)
            if Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].startswith("Z"):
                return None
        except (OSError, IndexError):
            pass
        return pid if self._cmdline_is_sidecar(pid) else None

    def _cmdline_is_sidecar(self, pid: int) -> bool:
        """True when /proc/<pid>/cmdline names cli-proxy-api running with our --config.

        Where /proc does not exist the check cannot run and the live pid is
        trusted as before; where it exists but the cmdline cannot be read or
        does not match, the pid is not ours.
        """
        if not Path("/proc").is_dir():
            return True
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
        args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        if not any(Path(arg).name == "cli-proxy-api" for arg in args):
            return False
        for index, arg in enumerate(args):
            if arg == "--config" and index + 1 < len(args):
                return Path(args[index + 1]) == self.config_path
            if arg.startswith("--config="):
                return Path(arg.split("=", 1)[1]) == self.config_path
        # No --config argument: Kite always spawns with one, so a bare
        # cli-proxy-api is somebody else's process, never ours.
        return False

    def _port_open(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", DEFAULT_PORT), timeout=1):
                return True
        except OSError:
            return False

    def _listener_pid(self) -> int | None:
        """The pid listening on 127.0.0.1:DEFAULT_PORT, or None when unknown.

        Reads the LISTEN socket's inode from /proc/net/tcp and finds its
        owner under /proc/<pid>/fd. None means "could not tell" (no /proc,
        no listener, owner not visible) — callers fall back to ``_port_open``
        plus process liveness rather than guessing.
        """
        inode = None
        try:
            rows = Path("/proc/net/tcp").read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            return None
        for row in rows:
            fields = row.split()
            if len(fields) < 10 or fields[3] != "0A":  # state 0A = LISTEN
                continue
            local = fields[1]
            if local.rpartition(":")[2] == f"{DEFAULT_PORT:04X}" \
                    and local.rpartition(":")[0] in ("0100007F", "00000000"):
                inode = fields[9]
                break
        if inode is None:
            return None
        target = f"socket:[{inode}]"
        try:
            proc_dirs = [entry for entry in Path("/proc").iterdir() if entry.name.isdigit()]
        except OSError:
            return None
        for proc_dir in proc_dirs:
            try:
                for fd in (proc_dir / "fd").iterdir():
                    try:
                        if os.readlink(fd) == target:
                            return int(proc_dir.name)
                    except OSError:
                        continue
            except OSError:
                continue
        return None

    def _own_port_open(self, pid: int | None) -> bool:
        """True only when this manager's sidecar (``pid``) is the one listening.

        The port is machine-global: another instance holding it must not
        make this manager report its own sidecar as up.
        """
        if pid is None:
            return False
        listener = self._listener_pid()
        if listener is not None:
            return listener == pid
        return self._port_open()

    def status(self) -> dict:
        pid = self._pid()
        login = self.login_state()
        # No filesystem paths in this answer: it is served to the browser,
        # and the form needs installed/running — never where on disk the
        # binary stands.
        return {"installed": self.installed, "pinned_version": PINNED_VERSION,
                "running": pid is not None, "pid": pid,
                "port_open": self._own_port_open(pid), "config_exists": self.config_path.is_file(),
                "auth_dir_exists": self.auth_dir.is_dir(), "login": login.get("state", "unknown"),
                "base_url": BASE_URL}

    def start(self, api_key: str | None = None, *, api_keys: list[str] | None = None,
              wait_port: bool = True, timeout: float = START_WAIT_SECONDS) -> dict:
        """Start the sidecar (no-op if it is already up with the right keys).

        With ``api_keys`` (the Muse workers' client keys; ``api_key`` is the
        one-key shorthand) the config is aligned first (``align_config``): a
        running sidecar whose accepted keys changed is restarted so the gateway
        never presents a worker key the sidecar refuses. Without keys, the
        stored config keys stand but are still aligned, so a hand-edited
        unsafe config (``host: 0.0.0.0``) is never run as-is; a config file
        standing with no key at all refuses here instead of spawning a
        keyless sidecar (the login path regenerates it with a minted key).
        The whole start runs under the lifecycle lock: concurrent starts
        serialize into one spawn and one no-op, never two processes."""
        with self._lifecycle_lock:
            try:
                return self._start(api_key, api_keys=api_keys, wait_port=wait_port,
                                   timeout=timeout)
            except OSError as exc:
                # A filesystem failure anywhere in the start (config write,
                # log open, pid write) is a refused start with a reason —
                # never a raw OSError escaping the routes as a 500.
                raise SidecarError(f"không khởi động được sidecar: {_os_error_reason(exc)}") from exc

    def _start(self, api_key: str | None = None, *, api_keys: list[str] | None = None,
               wait_port: bool = True, timeout: float = START_WAIT_SECONDS) -> dict:
        desired = list(api_keys) if api_keys else ([api_key] if api_key else None)
        if desired is not None:
            if not self.installed:
                raise SidecarError("chưa cài sidecar CLIProxyAPI (tải bản ghim "
                                   f"{PINNED_VERSION} rồi kiểm SHA-256 trước khi cài)")
            if self.align_config(desired) and self._pid() is not None:
                self.stop()
        elif self.config_path.is_file():
            # No keys handed in: the stored keys stand, but align them so
            # the safety fields are forced back before anything spawns —
            # this path (the pre-worker start) must not run a hand-edited
            # host 0.0.0.0 config as-is. A keyless file refuses clearly.
            standing = self.config_api_keys()
            if not standing:
                raise SidecarError("cấu hình sidecar không có khóa client — "
                                   "đăng nhập Meta để Kite tạo lại cấu hình")
            if self.align_config(standing) and self._pid() is not None:
                self.stop()
        pid = self._pid()
        if pid is not None:
            # Heal a pid file deleted/clobbered under the running sidecar so
            # a restarted Kite still finds its sidecar (best-effort: identity
            # already answers for this manager).
            try:
                standing = self.pid_file.read_text(encoding="utf-8").strip()
            except OSError:
                standing = ""
            if standing != str(pid):
                try:
                    self._write_private_text(self.pid_file, str(pid))
                except OSError:
                    pass
            return self.status()
        if not self.installed:
            raise SidecarError("chưa cài sidecar CLIProxyAPI (tải bản ghim "
                               f"{PINNED_VERSION} rồi kiểm SHA-256 trước khi cài)")
        if not self.config_path.is_file():
            if not api_key:
                raise SidecarError("chưa có cấu hình sidecar: đưa khóa client của worker Muse để tạo")
            self.ensure_config(api_key)
        if wait_port:
            # The port is machine-global: if another instance already holds
            # it, spawning would only die on bind — and reporting the open
            # port as our own "running" would lie about whose keys answer.
            listener = self._listener_pid()
            if listener is not None:
                raise SidecarError(f"cổng {DEFAULT_PORT} đang bị tiến trình khác (pid {listener}) "
                                   "giữ — dừng tiến trình đó trước khi khởi động sidecar này")
            if self._port_open():
                raise SidecarError(f"cổng {DEFAULT_PORT} đang bị tiến trình khác giữ — "
                                   "dừng tiến trình đó trước khi khởi động sidecar này")
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        proc = None
        try:
            # The sidecar's own stdout lands in sidecar.log: keep it owner-only
            # (0600) whatever the binary chooses to print there.
            log_fd = os.open(self.log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.fchmod(log_fd, 0o600)
            with os.fdopen(log_fd, "ab") as log:
                proc = self._popen(server_command(self.binary, self.config_path),
                                   stdout=log, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
            self._proc = proc
            self._write_private_text(self.pid_file, str(proc.pid))
        except OSError as exc:
            # Exec itself failed (broken interpreter, exec-format error) or
            # the pid write failed right after spawn: refuse clearly and
            # kill whatever was just launched — an orphaned sidecar holding
            # the port with no pid file would wedge every later start, and a
            # raw OSError would escape the routes as a 500 instead of a 409.
            if proc is not None:
                self._reap(proc)
            self._proc = None
            self._unlink_pid()
            raise SidecarError(f"sidecar không chạy được (binary hỏng hoặc không "
                               f"thực thi được): {_os_error_reason(exc)}") from exc
        if wait_port:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break  # died during startup (e.g. bind failed): never report it running
                if self._own_port_open(proc.pid):
                    self._tighten_auth_dir()
                    return self.status()
                time.sleep(0.2)
            # Do not leave a half-started process behind: stop what start() just launched.
            died = proc.poll() is not None
            listener = self._listener_pid()
            self._reap(proc)
            self._proc = None
            self._unlink_pid()
            if listener is not None and listener != proc.pid:
                raise SidecarError(f"cổng {DEFAULT_PORT} đang bị tiến trình khác (pid {listener}) "
                                   "giữ — dừng tiến trình đó trước khi khởi động sidecar này")
            if died:
                raise SidecarError(f"sidecar (pid {proc.pid}) đã thoát ngay khi khởi động — "
                                   "xem muse-sidecar/sidecar.log")
            raise SidecarError(f"sidecar đã chạy (pid {proc.pid}) nhưng cổng {DEFAULT_PORT} "
                               "không mở — xem muse-sidecar/sidecar.log")
        self._tighten_auth_dir()
        return self.status()

    @staticmethod
    def _reap(proc) -> None:
        """Terminate a spawned process, escalating to SIGKILL; never raises.

        Cleanup paths (startup timeout, stop) must always reach their own
        SidecarError/status answer — a TimeoutExpired escaping from here
        would turn "stop" or a refused start into a 500."""
        try:
            proc.terminate()
            proc.wait(timeout=5)
            return
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _unlink_pid(self) -> None:
        try:
            self.pid_file.unlink(missing_ok=True)
        except OSError:
            pass

    def stop(self) -> dict:
        with self._lifecycle_lock:
            return self._stop()

    def _stop(self) -> dict:
        pid = self._pid()
        if pid is None:
            self._unlink_pid()
            return self.status()
        proc, self._proc = self._proc, None
        if proc is not None and proc.pid == pid:
            self._reap(proc)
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
        self._unlink_pid()
        return self.status()

    # ------------------------------------------------------------------ login
    def login_state(self) -> dict:
        try:
            state = json.loads(self.login_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"state": "unknown"}
        if not isinstance(state, dict):
            return {"state": "unknown"}
        if state.get("state") in ("waiting", "code_ready") and (
                self._login_thread is None or not self._login_thread.is_alive()):
            # A waiting/code_ready file with no login thread behind it is a
            # corpse: Kite restarted mid-login (or the thread died without
            # recording). The code in it will never rotate and health will
            # never confirm, so reporting it live would leave the form
            # polling forever — report the session failed with its reason.
            return {**state, "state": "failed",
                    "detail": "phiên đăng nhập Meta đã dừng trước khi hoàn tất (máy chủ có "
                              "thể đã khởi động lại) — bấm Lấy mã mới để lấy mã mới"}
        return state

    def _login_proc_pids(self) -> list[int]:
        """Pids of --meta-login processes running with this manager's config.

        Read from /proc cmdlines (the same identity check ``_pid`` uses for
        the server): the binary name, our ``--config``, and ``--meta-login``
        must all stand, so another instance's login is never touched.
        Empty where /proc does not exist."""
        if not Path("/proc").is_dir():
            return []
        pids = []
        try:
            proc_dirs = [entry for entry in Path("/proc").iterdir() if entry.name.isdigit()]
        except OSError:
            return []
        for proc_dir in proc_dirs:
            pid = int(proc_dir.name)
            if pid == os.getpid():
                continue
            try:
                raw = (proc_dir / "cmdline").read_bytes()
            except OSError:
                continue
            args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
            if "--meta-login" not in args:
                continue
            if not any(Path(arg).name == "cli-proxy-api" for arg in args):
                continue
            for index, arg in enumerate(args):
                if arg == "--config" and index + 1 < len(args):
                    if Path(args[index + 1]) == self.config_path:
                        pids.append(pid)
                    break
                if arg.startswith("--config="):
                    if Path(arg.split("=", 1)[1]) == self.config_path:
                        pids.append(pid)
                    break
        return pids

    def _kill_stale_login_procs(self) -> None:
        """Retire --meta-login processes orphaned by a Kite restart.

        The login process is Kite's child; when Kite dies it keeps polling
        Meta for a code nobody displays, and a fresh login would leave two
        device flows standing. Called before a new login spawns (never
        while this manager's own login thread runs — that thread's process
        is the live one). SIGTERM, a short grace, then SIGKILL."""
        pids = self._login_proc_pids()
        if not pids:
            return
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + 2
        survivors = list(pids)
        while survivors and time.monotonic() < deadline:
            survivors = [pid for pid in survivors if self._proc_alive(pid)]
            if survivors:
                time.sleep(0.05)
        for pid in survivors:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    @staticmethod
    def _proc_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:  # a zombie is already dead (Linux)
            if Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].startswith("Z"):
                return False
        except (OSError, IndexError):
            pass
        return True

    def _redact_local(self, text: str) -> str:
        """``text`` with the client keys and this install's local paths
        replaced: --meta-login's output tail lands in login.json and the
        login API answer, and the binary can echo its config path there —
        the answer names the failure, not the filesystem."""
        paths = [str(self.dir), str(self.config_path), str(self.binary),
                 str(self.auth_dir), str(self.login_file), str(self.log_file),
                 str(self.pid_file)]
        return _redact(text, [*self.config_api_keys(), *paths])

    def _safe_login_fields(self, parsed: dict) -> tuple[str | None, str | None]:
        """(login_url, user_code) from parsed --meta-login output, key-safe.

        The output is untrusted upstream text: a binary erroring with its
        config in hand can echo the client key into the link or the code
        line, and both fields land in login.json and the login API answer.
        The URL keeps its shape with the key replaced; a "code" carrying
        the key is no device code at all, so it reads as missing."""
        keys = self.config_api_keys()
        url = parsed.get("login_url")
        code = parsed.get("user_code")
        if url is not None:
            url = _redact(url, keys)
        if code is not None and any(key and key in code for key in keys):
            code = None
        return url, code

    def _write_login_state(self, state: dict) -> None:
        # The state carries the live device code/link: owner-only (0600 in
        # the 0700 folder), like the config that holds the client key.
        self._write_private_text(self.login_file, json.dumps(state, ensure_ascii=False))

    def _ensure_login_prerequisites(self) -> None:
        """Make the login possible: a client key, the v8 config, a running sidecar.

        On a fresh machine there is no config yet — it used to appear only
        once a Muse worker existed, so the form's first "Đăng nhập Meta"
        press dead-ended on "chưa có cấu hình" (the start route refuses
        without a worker or a config, too, and the form needs the login
        before it can create the worker). Here the login path mints the
        sidecar's client key itself (``token_urlsafe(32)``, the same mint as
        a Muse worker's key), writes the pinned v8 config through
        ``ensure_config`` (0600 in a 0700 folder; the key is never logged or
        returned), and starts the sidecar, so the device-code login and the
        health poll that follows it both have a sidecar to talk to. A config
        file that stands but holds no key (malformed, or hand-edited) is
        regenerated through ``align_config`` instead, safety fields forced
        back. The minted key is the install-time key the form prefills from
        GET .../muse/sidecar/key: creating the worker with it stores the
        same key in the worker's 0600 secret file, and ``start`` with worker
        keys realigns the config to the workers' keys, so the bootstrap key
        never locks a later worker out. The start goes through
        ``start(api_keys=...)`` so the config is aligned on the way: the
        safety fields (loopback host/port, discovery off, management locked)
        are forced back and a running sidecar whose config changed is
        restarted — auto-starting a hand-edited ``host: 0.0.0.0`` config
        as-is would be worse than the old standalone login. With a safe
        config and the sidecar already up, the start no-ops.
        """
        keys = self.config_api_keys()
        if not keys:
            key = token_secrets.token_urlsafe(32)
            keys = [key]
            if not self.config_path.is_file():
                _path, created = self.ensure_config(key)
                if created and self._pid() is not None:
                    # A server is running on keys from a config that was
                    # deleted under it; the fresh config's key must take
                    # over, not the deleted one's.
                    self.stop()
            # A keyless file standing on disk is regenerated by start's
            # alignment below (align_config), safety fields forced back.
        self.start(api_keys=keys)

    def begin_login(self) -> dict:
        """Start --meta-login in the background and return at once: the owner completes the
        device-code flow in a browser while the front end polls GET .../muse/login. A login
        already running is not started twice.

        The login path ensures its own prerequisites first
        (``_ensure_login_prerequisites``): on a fresh machine it mints the
        sidecar key, writes the v8 config, and starts the sidecar before the
        device-code flow begins, so the first "Đăng nhập Meta" press works
        before any Muse worker exists. A sidecar that cannot start refuses
        here with its reason, before any login state is written. The
        ensure-and-spawn section runs under a lock, so two concurrent first
        presses mint one key and start one login, not two.

        The login process prints its link/code and then waits for the owner, so its
        output is streamed: the moment a code is parsed, the state becomes
        ``code_ready`` with that code (a later re-issued code replaces it), long
        before the process exits. Capturing output only at exit would hide the
        code for the whole window in which the owner needs it."""
        if not self.installed:
            raise SidecarError("chưa cài sidecar CLIProxyAPI — đăng nhập Meta cần binary đã cài")

        def _finish(returncode: int, text: str) -> None:
            parsed = parse_login_output(text)
            login_url, user_code = self._safe_login_fields(parsed)
            if returncode == 0:
                self._write_login_state({"state": "done", "login_url": login_url,
                                         "user_code": user_code})
            else:
                self._write_login_state({"state": "failed", "login_url": login_url,
                                         "user_code": user_code,
                                         "detail": self._redact_local(parsed["raw_tail"])[-500:]})

        def _run() -> None:
            try:
                if self._run_fn is not None:
                    # Injected runner (tests): one completed-process answer, no stream.
                    done = self._run(login_command(self.binary, self.config_path),
                                     capture_output=True, text=True,
                                     timeout=LOGIN_TIMEOUT_SECONDS)
                    _finish(done.returncode, (done.stdout or "") + "\n" + (done.stderr or ""))
                    return
                self._stream_login(_finish)
            except Exception as exc:  # noqa: BLE001 — the login thread must record, not die silent
                self._write_login_state({"state": "failed", "login_url": None, "user_code": None,
                                         "detail": self._redact_local(str(exc))[:500]})

        with self._login_lock:
            try:
                self._ensure_login_prerequisites()
            except OSError as exc:
                # Bootstrap filesystem failure (config write on a full disk):
                # a refused login with a reason, never a raw 500.
                raise SidecarError(f"không chuẩn bị được sidecar cho đăng nhập: {_os_error_reason(exc)}") from exc
            current = self.login_state()
            if current.get("state") in ("waiting", "code_ready") and self._login_thread is not None \
                    and self._login_thread.is_alive():
                return current
            if self._run_fn is None and self._popen is subprocess.Popen:
                # No live login thread stands (checked above): retire any
                # --meta-login process a previous Kite left behind, so the
                # new login is the only device flow standing.
                self._kill_stale_login_procs()
            self._write_login_state({"state": "waiting", "login_url": None, "user_code": None})
            self._login_thread = threading.Thread(target=_run, name="kite-muse-login", daemon=True)
            self._login_thread.start()
            return self.login_state()

    def _stream_login(self, finish: Callable[[int, str], None]) -> None:
        """Run --meta-login, publishing each parsed device code as it appears.

        A published code is rotated after ``code_rotate_seconds``: the login
        process is restarted for a fresh code, which replaces the published
        one as soon as it is parsed (the old code stays on screen until then).
        The whole login session is capped at ``LOGIN_TIMEOUT_SECONDS``; the
        form restarts the login when it sees the failure, so an open form
        keeps a fresh code indefinitely."""
        import codecs
        import select

        deadline = time.monotonic() + LOGIN_TIMEOUT_SECONDS
        published: tuple[str | None, str | None] = (None, None)
        while True:
            proc = self._popen(login_command(self.binary, self.config_path),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, bufsize=0)
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            text = ""
            rotate_at: float | None = None
            fd = proc.stdout.fileno() if proc.stdout is not None else -1
            outcome = ""
            while True:
                if fd < 0:
                    time.sleep(0.05)  # no stdout to select on: poll, never spin
                if fd >= 0:
                    ready, _, _ = select.select([fd], [], [], 1.0)
                    if ready:
                        chunk = os.read(fd, 65536)
                        if chunk:
                            text += decoder.decode(chunk)
                            parsed = parse_login_output(text)
                            if parsed["user_code"]:
                                if rotate_at is None:
                                    rotate_at = time.monotonic() + self._code_rotate_seconds
                                current = self._safe_login_fields(parsed)
                                if current != published:
                                    published = current
                                    # Publish the rotation deadline with the code: the
                                    # form counts down from it, so closing/reopening
                                    # the modal or reloading the page keeps the true
                                    # remaining window instead of restarting at 60 s
                                    # while this manager rotates on its own clock.
                                    self._write_login_state({"state": "code_ready",
                                                             "login_url": current[0],
                                                             "user_code": current[1],
                                                             "code_expires_at": time.time()
                                                             + self._code_rotate_seconds})
                if proc.poll() is not None:
                    if fd >= 0:
                        while True:  # drain what is left after exit
                            ready, _, _ = select.select([fd], [], [], 0)
                            if not ready:
                                break
                            chunk = os.read(fd, 65536)
                            if not chunk:
                                break
                            text += decoder.decode(chunk)
                    outcome = "exit"
                    break
                now = time.monotonic()
                if now > deadline:
                    outcome = "timeout"
                    break
                if rotate_at is not None and now >= rotate_at:
                    outcome = "rotate"
                    break
            if outcome == "exit":
                finish(int(proc.wait(timeout=5)), text + decoder.decode(b"", final=True))
                return
            try:
                proc.kill()
                proc.wait(timeout=5)
            except OSError:
                pass
            if outcome == "timeout":
                login_url, user_code = self._safe_login_fields(parse_login_output(text))
                self._write_login_state(
                    {"state": "failed", "login_url": login_url,
                     "user_code": user_code,
                     "detail": f"đăng nhập Meta quá thời gian chờ ({int(LOGIN_TIMEOUT_SECONDS)} giây) — "
                               "mở lại form để lấy mã mới"})
                return
            # rotate: fall through and spawn a fresh --meta-login

    # ------------------------------------------------------------------ health
    async def check_login(self, *, session_factory: Callable | None = None) -> dict:
        """Ask the sidecar who it serves: GET /v1/models with the client key.

        A 200 alone is NOT a login: checked live 2026-12-02, the pinned sidecar
        answers ``200 {"data":[]}`` before any Meta login. ``logged_in`` is True
        only with real evidence — the sidecar lists at least one Muse model, or
        the auth dir holds a Meta credential (``_has_meta_credential``). An empty
        (or Muse-less) list with no credential reports ``chưa đăng nhập Meta``.
        401 means the key is refused; unreachable means the sidecar is down.
        Never invents a login. When logged in, ``email`` carries the Meta
        account's address read from the sidecar's token store
        (``account_email``) — None when the token store carries no email."""
        import aiohttp

        factory = session_factory or aiohttp.ClientSession
        api_key = self.config_api_key()
        if api_key is None:
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": "chưa có cấu hình sidecar"}
        if any(ord(char) < 32 or ord(char) == 127 for char in api_key):
            # A key carrying a newline/CR can never ride the Authorization
            # header (aiohttp raises ValueError, not ClientError): report
            # the refused key with its reason, never a 500 from the route.
            return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                    "detail": "khóa sidecar trong cấu hình chứa ký tự điều khiển (vd xuống "
                              "dòng) nên không gửi được — tạo lại khóa sidecar"}
        timeout = aiohttp.ClientTimeout(total=10)
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            async with factory() as session:
                async with session.get(BASE_URL + "/models", headers=headers,
                                       timeout=timeout) as response:
                    text = await response.text()
                    if response.status == 401:
                        return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                                "detail": "sidecar từ chối khóa — khóa không khớp cấu hình sidecar"}
                    if response.status != 200:
                        return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                                "detail": f"HTTP {response.status}: "
                                          f"{_redact(text, [api_key])[:200]}"}
                    try:
                        data = json.loads(text) if text.strip() else {}
                    except ValueError:
                        data = None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return {"ok": False, "logged_in": False, "reachable": False, "email": None,
                    "detail": f"không nối được sidecar ở {BASE_URL} (chưa chạy?)"}
        except ValueError:
            # aiohttp's header/URL validation: the request itself could not
            # be built — an answer with the reason, never a 500.
            return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                    "detail": "không gửi được khóa sidecar (ký tự không hợp lệ trong khóa "
                              "cấu hình)"}
        if not isinstance(data, dict):
            # Reachable, but the answer is not the model list this check
            # understands (not JSON, or JSON of another shape): report that
            # safely instead of raising into the health route.
            return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                    "detail": "sidecar trả dữ liệu không đọc được — chưa xác nhận được đăng nhập Meta",
                    "models": []}
        rows = data.get("data")
        # The model list is upstream text: an id carrying the presented key
        # must not ride this answer back out.
        models = [m["id"] for m in rows
                  if isinstance(m, dict) and isinstance(m.get("id"), str)
                  and api_key not in m["id"]] \
            if isinstance(rows, list) else []
        muse_models = [m for m in models if m in MODELS]
        if muse_models or _has_meta_credential(self.auth_dir):
            detail = (f"đã đăng nhập Meta; sidecar liệt kê {len(models)} model" if muse_models
                      else "đã đăng nhập Meta (auth-dir có credential Meta); "
                           "sidecar chưa liệt kê model Muse nào")
            return {"ok": True, "logged_in": True, "reachable": True,
                    "email": self.account_email(), "detail": detail, "models": models}
        return {"ok": False, "logged_in": False, "reachable": True, "email": None,
                "detail": "chưa đăng nhập Meta: sidecar không liệt kê model Muse nào "
                          "và auth-dir chưa có credential Meta",
                "models": models}
