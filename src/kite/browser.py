"""Kite's own browser for kaggle.com: a Chromium on the gateway machine, shown to the owner.

Kaggle starts a run at once when "Save Version" is pressed on kaggle.com, while a run pushed
through its API can wait in a queue for hours (22 Nov: version 11 queued 200+ minutes, version 12
saved by hand at the same moment ran at once). kaggle.com cannot be put in a frame of Kite's web
page, so Kite runs the browser itself (Playwright) and streams its screen:

* ``GET /kite/browser`` (loopback only; reach it through ``ssh -L``, later through Kite's web) shows
  the screen and sends the owner's mouse and keyboard back. The screen comes from Chromium's
  screencast (CDP ``Page.startScreencast``): JPEG frames over a WebSocket, no VNC server.
* The owner signs in to Kaggle once, by typing email and password into the Kaggle page itself
  (Google's sign-in may refuse a browser that runs on a server). Kite never sees or stores the
  password: only the session Chromium saves (cookies, local storage) is kept, encrypted with a
  key in a 0600 file; Chromium keeps no profile on disk. "Quên đăng nhập" deletes that saved
  session, so the next open starts signed out.
* Only kaggle.com pages (and Google's sign-in page) open in the main frame: any other address is
  refused, so the browser is no general proxy.
* "Kite tự bấm" (off by default, per worker): with it on, Kite presses Save Version -> Save & Run All
  -> Save itself when a worker must start. Kaggle's terms forbid automated access outside its API;
  switching it on is the owner's decision. With it off, Kite only opens the notebook's editor and
  the owner presses the buttons.
* The browser runs on in the background: closing the window only hides it (``hide`` stops the
  screencast, Chromium and the saved session keep running, and the idle timer no longer closes
  it). Only an explicit stop (``stop`` / ``close``) closes Chromium for real (~0.5 GB RAM freed).
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
from pathlib import Path
import re
import secrets as token_secrets
import shutil
import sys
import tempfile
import time
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlsplit

VIEWPORT = (1280, 800)
KAGGLE_HOSTS = ("kaggle.com",)
SIGN_IN_HOSTS = ("accounts.google.com",)
KEY_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]{0,19}$")
BUTTONS = ("left", "middle", "right")


def allowed_url(url: str) -> bool:
    """Pages the browser may open in its main frame: https kaggle.com (any subdomain) and Google sign-in."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme == "about":
        return url == "about:blank"
    if parts.scheme != "https" or not host:
        return False
    if parts.username is not None or parts.password is not None:
        # No Kaggle/Google page needs credentials in its address; userinfo
        # only ever confuses which host is meant and would ride into the
        # status the page shows and the log line a failed goto writes.
        return False
    return any(host == h or host.endswith("." + h) for h in KAGGLE_HOSTS) or host in SIGN_IN_HOSTS


def editor_url(kernel: str) -> str:
    return f"https://www.kaggle.com/code/{kernel}/edit"


def needs_sign_in(url: str) -> bool:
    return "/account/login" in url or (urlsplit(url).hostname or "") in SIGN_IN_HOSTS


# ---------------------------------------------------------------- "Kite tự bấm" switch
def _auto_file(state_dir: Path) -> Path:
    return Path(state_dir) / "browser" / "auto_click.json"


def auto_click_on(state_dir: Path, worker: str) -> bool:
    """The owner's "Kite tự bấm" switch for ``worker``; off unless switched on."""
    try:
        saved = json.loads(_auto_file(state_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return isinstance(saved, dict) and saved.get(worker) is True


def set_auto_click(state_dir: Path, worker: str, on: bool) -> None:
    path = _auto_file(state_dir)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        saved = {}
    saved = saved if isinstance(saved, dict) else {}
    saved[worker] = bool(on)
    _write_private(path, json.dumps(saved, indent=1).encode("utf-8"))


def _write_private(path: Path, data: bytes) -> None:
    if path.parent.is_symlink():
        raise OSError(f"{path.parent} is a symlink; refusing to write private files through it")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    # Unique temp (mkstemp: O_EXCL, 0600 from birth): a planted "<name>.tmp"
    # symlink is never written through and writers never share a temp.
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------- the saved session
class Vault:
    """The browser session (Playwright storage state) encrypted with AES-GCM; the key is a 0600 file."""

    def __init__(self, key_file: Path, data_file: Path) -> None:
        self.key_file, self.data_file = Path(key_file), Path(data_file)
        self.error: str | None = None

    def _key(self, create: bool) -> bytes | None:
        # A symlinked key file is never used: it would decrypt the saved
        # session under a key somebody else chose (and chmod its target).
        # It counts as damaged — sign in again under a fresh key.
        if not self.key_file.is_symlink():
            try:
                key = base64.b64decode(self.key_file.read_text(encoding="ascii").strip())
                if len(key) == 32:
                    if os.stat(self.key_file).st_mode & 0o077:
                        os.chmod(self.key_file, 0o600)  # a loose key file (copied in by hand) is tightened on use
                    return key
            except (OSError, ValueError):
                pass
        if not create:
            return None
        key = token_secrets.token_bytes(32)          # none yet, or damaged: a new key (sign in again)
        _write_private(self.key_file, base64.b64encode(key) + b"\n")
        return key

    @staticmethod
    def _aes(key: bytes):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            return None
        return AESGCM(key)

    def save(self, state: dict) -> bool:
        aes = self._aes(self._key(create=True) or b"")
        if aes is None:
            self.error = "thiếu gói cryptography nên phiên đăng nhập không được lưu — cài thêm gói còn thiếu trên máy Kite rồi thử lại"
            return False
        nonce = token_secrets.token_bytes(12)
        blob = aes.encrypt(nonce, json.dumps(state).encode("utf-8"), b"kite-browser")
        _write_private(self.data_file, nonce + blob)
        # A session just saved cleanly supersedes any earlier load failure:
        # the status must not keep reporting a damaged session the owner
        # has already replaced by signing in again.
        self.error = None
        return True

    def load(self) -> dict | None:
        key = self._key(create=False)
        if not self.data_file.exists():
            return None
        if key is None:
            self.error = "không đọc được khóa của phiên đăng nhập đã lưu; đăng nhập lại"
            return None
        aes = self._aes(key)
        if aes is None:
            return None
        raw = self.data_file.read_bytes()
        try:
            state = json.loads(aes.decrypt(raw[:12], raw[12:], b"kite-browser"))
        except Exception:                      # another key, a damaged file: start signed out
            self.error = "không đọc được phiên đăng nhập đã lưu; đăng nhập lại"
            return None
        if isinstance(state, dict):
            self.error = None                  # the saved session read cleanly again
            return state
        return None

    def forget(self) -> None:
        self.data_file.unlink(missing_ok=True)


# ---------------------------------------------------------------- viewers
class Viewer:
    """One open page of the owner: gets the newest frame and status, never a backlog."""

    def __init__(self, send: Callable[[str], Awaitable[Any]]) -> None:
        self.send = send
        self.pending: dict[str, str] = {}
        self.event = asyncio.Event()
        self.task: asyncio.Task | None = None

    def offer(self, kind: str, message: str) -> None:
        self.pending[kind] = message
        self.event.set()

    async def pump(self) -> None:
        while True:
            await self.event.wait()
            self.event.clear()
            for kind in ("note", "status", "frame"):
                message = self.pending.pop(kind, None)
                if message is not None:
                    try:
                        await self.send(message)
                    except Exception:          # the socket is gone: end quietly
                        return                 # (remove_viewer drops this viewer)


BROWSER_EXECUTABLE_ENV = "KITE_BROWSER_EXECUTABLE"


def browser_executable() -> str:
    """The Chromium binary named by ``KITE_BROWSER_EXECUTABLE`` ("" when unset).

    Unset keeps Playwright's own Chromium (the Docker image installs it at build
    time). Set it where Playwright's download is unavailable but a Chromium is
    already on the machine, e.g. ``/opt/hatch/bin/hatch-chromium-sandbox``.
    A usable value wins absolutely; a missing or unusable one falls through
    to the fallback chain in ``resolve_browser_executable``.
    """
    return os.environ.get(BROWSER_EXECUTABLE_ENV, "").strip()


def _executable_file(path: str | Path) -> bool:
    return bool(path) and Path(path).is_file() and os.access(path, os.X_OK)


def browser_executable_ready() -> bool:
    """True when ``KITE_BROWSER_EXECUTABLE`` names a file that can be executed."""
    return _executable_file(browser_executable())


def _version_key(name: str) -> tuple[tuple[int, ...], str]:
    """Numeric-aware sort key for a versioned directory name (newest last)."""
    return tuple(int(n) for n in re.findall(r"\d+", name)), name


def _home() -> Path | None:
    """The home directory, or None when it cannot be determined (no HOME, no
    passwd entry): discovery then relies on explicit env roots and PATH
    instead of crashing the launch."""
    try:
        return Path.home()
    except RuntimeError:
        return None


def _playwright_browsers_roots() -> list[Path]:
    raw = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip()
    if raw:
        # "0" keeps browsers inside the Playwright package (see
        # _playwright_chromium_executable); any other value replaces the
        # default cache, exactly as Playwright itself resolves it.
        return [] if raw == "0" else [Path(raw)]
    home = _home()
    if home is None:
        return []
    if sys.platform == "darwin":
        return [home / "Library" / "Caches" / "ms-playwright"]
    if sys.platform.startswith("win"):
        return [home / "AppData" / "Local" / "ms-playwright"]
    return [home / ".cache" / "ms-playwright"]


_PLAYWRIGHT_CHROMIUM_GLOBS = (
    "chromium-*/chrome-linux*/chrome",
    "chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium",
    "chromium-*/chrome-win*/chrome.exe",
    "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell*",
    "chromium_headless_shell-*/chrome-*/headless_shell*",
    "chromium-*/chrome-*/headless_shell*",
)


def _playwright_chromium_executable() -> str:
    """Playwright's bundled Chromium binary on disk ("" when not installed).

    Only an executable binary counts: a ``chromium-*`` directory left by a
    half-finished ``playwright install`` is not a Chromium. The full build
    is preferred over the headless shell, newest revision first — the same
    order ``launch_chromium`` asks Playwright for (channel, then default).
    ``PLAYWRIGHT_BROWSERS_PATH=0`` keeps browsers inside the Playwright
    package, where only Playwright knows the layout: the sentinel
    ``playwright-package`` tells the resolver to trust Playwright's launch.
    """
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "").strip() == "0":
        return "playwright-package"
    found: list[Path] = []
    for root in _playwright_browsers_roots():
        for pattern in _PLAYWRIGHT_CHROMIUM_GLOBS:
            try:
                found.extend(root.glob(pattern))
            except OSError:
                continue
    usable = [path for path in found if _executable_file(path)]
    if not usable:
        return ""

    def revision(path: Path) -> tuple[tuple[int, ...], str]:
        for part in path.parts:
            if part.startswith("chromium"):
                return _version_key(part)
        return ((), "")

    usable.sort(key=revision, reverse=True)
    usable.sort(key=lambda path: "headless" in path.name)   # full build before headless shell
    return str(usable[0])


def _puppeteer_chromium_executable() -> str:
    """The newest puppeteer Chrome in the standard cache ("" when none).

    ``~/.cache/puppeteer/chrome/<version>/chrome-linux64/chrome`` (or under
    ``PUPPETEER_CACHE_DIR`` when set), newest version directory first, and
    only when the binary is executable.
    """
    raw = os.environ.get("PUPPETEER_CACHE_DIR", "").strip()
    if raw:
        root = Path(raw)
    else:
        home = _home()
        if home is None:
            return ""
        root = home / ".cache" / "puppeteer"
    try:
        candidates = list(root.glob("chrome/*/chrome-linux64/chrome"))
    except OSError:
        return ""
    usable = [path for path in candidates if _executable_file(path)]
    if not usable:
        return ""
    usable.sort(key=lambda path: _version_key(path.parent.parent.name), reverse=True)
    return str(usable[0])


_PATH_CHROMIUM_NAMES = ("chromium", "chromium-browser", "google-chrome")


def _path_chromium_executable() -> str:
    """A Chromium installed on PATH ("" when none), in the listed order."""
    for name in _PATH_CHROMIUM_NAMES:
        found = shutil.which(name)
        if found and _executable_file(found):
            return found
    return ""


def resolve_browser_executable() -> tuple[str, str]:
    """The Chromium ``launch_chromium`` will use: ``(executable_path, source)``.

    ``source`` is ``env`` (a usable ``KITE_BROWSER_EXECUTABLE``),
    ``playwright`` (Playwright's own Chromium is installed; the path is ""
    because Playwright launches it itself), ``puppeteer`` or ``path`` (a
    fallback binary), or ``none`` (nothing usable anywhere). A usable env
    binary wins absolutely. An env naming a missing or non-executable file
    — or no env at all — falls through to Playwright's Chromium, then the
    puppeteer cache, then PATH, instead of failing the launch while a
    working Chromium sits on the machine (04/12: the web started without
    the env, Playwright's headless shell was absent, a puppeteer Chrome was
    present and unused). Only paths that exist and are executable are ever
    returned.
    """
    env = browser_executable()
    if env and _executable_file(env):
        return env, "env"
    if _playwright_chromium_executable():
        return "", "playwright"
    puppeteer = _puppeteer_chromium_executable()
    if puppeteer:
        return puppeteer, "puppeteer"
    on_path = _path_chromium_executable()
    if on_path:
        return on_path, "path"
    return "", "none"


def _log_browser_choice(source: str, path: str) -> None:
    """Log which Chromium the launch picked (paths only, nothing sensitive)."""
    env = browser_executable()
    if env and source != "env":
        print(f"kite browser: KITE_BROWSER_EXECUTABLE={env} không thực thi được; "
              "thử Chromium dự phòng", file=sys.stderr)
    if source == "env":
        detail = f"KITE_BROWSER_EXECUTABLE={path}"
    elif source == "playwright":
        found = _playwright_chromium_executable()
        detail = (f"Chromium của Playwright ({found})"
                  if found and found != "playwright-package" else "Chromium của Playwright")
    elif source == "puppeteer":
        detail = f"Chromium dự phòng puppeteer: {path}"
    elif source == "path":
        detail = f"Chromium dự phòng trên PATH: {path}"
    else:
        detail = ("không tìm thấy Chromium dự phòng (Playwright/puppeteer/PATH); "
                  "thử Chromium mặc định của Playwright")
    print(f"kite browser: {detail}", file=sys.stderr)


_PROXY_ENV_NAMES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_NO_PROXY_ENV_NAMES = ("NO_PROXY", "no_proxy")


def browser_proxy() -> dict | None:
    """The Playwright proxy for Chromium from the environment (None when unset).

    Machines whose only egress is an HTTP proxy (``curl`` works, a direct
    Chromium connection fails) need the browser told about it: Playwright
    does not read proxy variables itself. Read at launch time, in order
    ``HTTPS_PROXY``/``https_proxy`` then ``HTTP_PROXY``/``http_proxy`` (a
    blank value counts as unset); ``NO_PROXY``/``no_proxy`` becomes the
    Playwright ``bypass`` list. Credentials in the proxy URL are split into
    ``username``/``password`` (percent-decoded) so ``server`` never carries
    them and no log line built from ``server`` can leak them.
    """
    raw = ""
    for name in _PROXY_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            raw = value
            break
    if not raw:
        return None
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parts = urlsplit(candidate)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        # A malformed proxy (e.g. a non-numeric or out-of-range port): hand
        # it to Playwright so the launch fails loudly instead of silently
        # going direct — but with any credentials stripped first, so the
        # ``server`` handed over (and anything built from it) never carries
        # them even on this path.
        return {"server": _CREDENTIAL_IN_URL.sub("://", candidate)}
    if not hostname:
        return {"server": _CREDENTIAL_IN_URL.sub("://", candidate)}
    host = f"[{hostname}]" if ":" in hostname else hostname
    # ``port is not None``, not truthiness: port 0 is invalid for a proxy and
    # must fail loudly as written, never silently become the default port.
    server = f"{(parts.scheme or 'http').lower()}://{host}:{port}" if port is not None else \
        f"{(parts.scheme or 'http').lower()}://{host}"
    proxy: dict[str, str] = {"server": server}
    if parts.username:
        proxy["username"] = unquote(parts.username)
    if parts.password:
        proxy["password"] = unquote(parts.password)
    for name in _NO_PROXY_ENV_NAMES:
        bypass = os.environ.get(name, "").strip()
        if bypass:
            proxy["bypass"] = bypass
            break
    return proxy


LAUNCH_TIMEOUT_SECONDS = 90.0
# A cold start (Playwright driver + Chromium + fontconfig/NSS not yet in the
# page cache, e.g. the first open after the machine restarts) measured
# 31-39 s on a weak machine — past a 30 s budget. 90 s leaves real headroom
# over that, and ensure() retries a timed-out launch once (the retry runs
# with a warm cache); a binary that truly hangs still fails, bounded, after
# the second attempt.
LAUNCH_ATTEMPTS = 2


async def launch_chromium(headless: bool = True, *, timeout: float = LAUNCH_TIMEOUT_SECONDS):
    """Start Playwright and Chromium.

    The binary comes from ``resolve_browser_executable``: a usable
    ``KITE_BROWSER_EXECUTABLE`` wins absolutely; otherwise Playwright's
    Chromium when installed (the full build in new headless mode, else the
    headless shell), then the puppeteer cache, then a Chromium on PATH.
    With nothing usable anywhere the Playwright default launch still runs
    and fails with the same clear error as before. The choice is logged.

    When the environment names a proxy (see ``browser_proxy``), every launch
    attempt gets it, so a machine whose egress goes through a proxy can
    still reach kaggle.com; with no proxy in the environment the launch is
    exactly as before.

    Every step is bounded by ``timeout``: a binary that hangs instead of
    starting (a script that sleeps, a wedged driver) must fail with a clear
    TimeoutError, not hold ``KiteBrowser.ensure``'s lock forever. Playwright's
    own launch timeout did not rescue a hanging binary within 100 s in the
    v4 review probe, so the bound is enforced here with ``asyncio.wait_for``;
    on timeout the driver is stopped, which takes the browser process down
    with it.
    """
    from playwright.async_api import async_playwright

    manager = async_playwright()
    try:
        playwright = await asyncio.wait_for(manager.start(), timeout)
    except asyncio.TimeoutError:
        # A cancelled start leaves the driver subprocess ownerless; kill it
        # so neither the process nor the loop is left wedged on it.
        await _kill_driver(manager)
        raise TimeoutError(f"Playwright không khởi động trong {timeout:g} giây") from None
    except BaseException:
        await _kill_driver(manager)
        raise
    args = ["--disable-dev-shm-usage"]

    async def _launch(**kwargs):
        try:
            return await asyncio.wait_for(playwright.chromium.launch(**kwargs), timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"Chromium không khởi động trong {timeout:g} giây") from None

    proxy = browser_proxy()
    proxy_kwargs = {"proxy": proxy} if proxy else {}
    try:
        executable, source = resolve_browser_executable()
        _log_browser_choice(source, executable)
        if executable:
            return playwright, await _launch(
                headless=headless, executable_path=executable, args=args, **proxy_kwargs)
        try:
            browser = await _launch(headless=headless, channel="chromium", args=args, **proxy_kwargs)
        except Exception:
            browser = await _launch(headless=headless, args=args, **proxy_kwargs)
    except Exception:
        await _stop_playwright(playwright)
        raise
    return playwright, browser


def _driver_process(playwright):
    """Playwright's driver subprocess, when its internals expose one (else None)."""
    impl = getattr(playwright, "_impl_obj", playwright)
    transport = getattr(getattr(impl, "_connection", None), "_transport", None)
    return getattr(transport, "_proc", None)


async def _kill_driver(playwright) -> None:
    """Kill Playwright's driver subprocess if it is still alive, and reap it."""
    proc = _driver_process(playwright)
    if proc is None or proc.returncode is not None:
        return
    try:
        proc.kill()
    except Exception:
        return
    wait_task = asyncio.ensure_future(proc.wait())
    await asyncio.wait({wait_task}, timeout=5)


async def _stop_playwright(playwright, timeout: float = 10.0) -> None:
    """Stop Playwright without ever wedging on it.

    ``playwright.stop()`` must not be cancelled mid-flight: a cancelled stop
    leaves the driver waiting on the hung browser's pipes indefinitely
    (measured in the v4-fix probe: loop shutdown stuck >240 s). So the stop
    is awaited with ``asyncio.wait`` — which never cancels it — and if it
    still has not finished, the driver process is killed so the stop can
    complete; only as a last resort is the stop task cancelled, unawaited.
    """
    if playwright is None:
        return
    try:
        stop_task = asyncio.ensure_future(playwright.stop())
    except Exception:
        return
    done, _ = await asyncio.wait({stop_task}, timeout=timeout)
    if not done:
        await _kill_driver(playwright)
        done, _ = await asyncio.wait({stop_task}, timeout=5)
        if not done:
            stop_task.cancel()
            return
    if not stop_task.cancelled():
        stop_task.exception()  # retrieve, so a failed stop is not "never retrieved"


_CREDENTIAL_IN_URL = re.compile(r"://[^/\s]*@")   # to the LAST @ of the authority: userinfo ends there


def _log_browser_error(what: str, exc: BaseException) -> None:
    """The technical detail of a browser failure goes to the Kite machine's log only:
    the owner sees the short friendly sentence, never a raw Playwright exception.

    URL credentials (a proxy URL echoed by a launch failure) are redacted:
    the log must never carry a proxy password."""
    message = f"kite browser: {what}: {type(exc).__name__}: {exc}"
    print(_CREDENTIAL_IN_URL.sub("://***@", message)[:2000], file=sys.stderr)


def friendly_open_error(exc: BaseException) -> str:
    """A navigation failure in words the owner can act on (the raw exception is logged)."""
    detail = f"{type(exc).__name__}: {exc}".lower()
    if "timeout" in detail:
        return "Không mở được trang — Kaggle phản hồi quá chậm, thử lại sau ít phút"
    if "net::" in detail or "err_" in detail or "connection" in detail:
        return "Không mở được trang — kiểm tra kết nối mạng của máy Kite rồi thử lại"
    return "Không mở được trang — thử lại sau ít phút (chi tiết trong nhật ký máy Kite)"


class KiteBrowser:
    def __init__(self, state_dir: Path, *, kernels: dict[str, str] | None = None,
                 start: Callable[[], Awaitable[tuple[Any, Any]]] | None = None,
                 allowed: Callable[[str], bool] = allowed_url, viewport: tuple[int, int] = VIEWPORT,
                 idle_close_seconds: float = 600.0, clock: Callable[[], float] = time.time,
                 launch_timeout_seconds: float = LAUNCH_TIMEOUT_SECONDS) -> None:
        self.state_dir = Path(state_dir)
        self.kernels = dict(kernels or {})          # worker id -> "<user>/<slug>" of its notebook
        self.editor = editor_url                    # kernel -> the notebook editor's address
        self.vault = Vault(self.state_dir / "secrets" / "browser_key", self.state_dir / "browser" / "kaggle.bin")
        self._start = start or launch_chromium
        self.allowed = allowed
        self.viewport = viewport
        self.idle_close_seconds = idle_close_seconds
        self.launch_timeout_seconds = launch_timeout_seconds
        self.clock = clock
        self.token = token_secrets.token_urlsafe(24)   # the WebSocket needs it: only the page Kite served has it
        self.viewers: set[Viewer] = set()
        self.lock = asyncio.Lock()
        self._open_lock = asyncio.Lock()   # one navigation at a time (see open)
        self.busy = 0
        self._hidden = False           # hide() was called: the idle timer must not close it
        self.last_used = clock()
        self.url, self.title, self.blocked, self.error = "", "", "", ""
        self._target_url = ""          # the address the owner asked for (shown when the page fails)
        self._pw = self._browser = self.context = self.page = self._cdp = None
        self._casting = False
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ lifecycle
    @property
    def is_open(self) -> bool:
        return self.page is not None

    @property
    def background(self) -> bool:
        """Running with nobody watching it: Chromium is up and either the window was
        hidden (``hide``) or no viewer is connected. A viewer coming back
        (``add_viewer``) makes it False again; a stopped browser is never background."""
        return self.page is not None and (self._hidden or not self.viewers)

    async def ensure(self):
        async with self.lock:
            if self.page is not None:
                return self.page
            # Bounded: a hanging launch must release this lock with a clear
            # error, never wedge ensure()/close() behind it. A launch that
            # times out is retried once: the first start after the machine
            # restarts runs with a cold page cache and can exceed the budget
            # while the retry (warm cache) starts fine. A binary that truly
            # hangs times out again, so the total wait stays bounded at
            # LAUNCH_ATTEMPTS x the budget. Only timeouts retry — any other
            # launch failure fails at once, as before.
            last_timeout: asyncio.TimeoutError | None = None
            for attempt in range(1, LAUNCH_ATTEMPTS + 1):
                try:
                    self._pw, self._browser = await asyncio.wait_for(
                        self._start(), timeout=self.launch_timeout_seconds)
                    break
                except asyncio.TimeoutError as exc:
                    last_timeout = exc
                    _log_browser_error(
                        f"Chromium launch timed out (attempt {attempt}/{LAUNCH_ATTEMPTS})", exc)
                except Exception as exc:
                    _log_browser_error("could not start Chromium (install: pip install -e .[browser] "
                                       "then playwright install --with-deps chromium; or set "
                                       "KITE_BROWSER_EXECUTABLE=<path to an existing Chromium>; "
                                       "fallbacks searched: Playwright Chromium, puppeteer cache, "
                                       "PATH chromium)", exc)
                    self.error = ("Không bật được Chromium trên máy Kite — kiểm tra cài đặt trình duyệt "
                                  "của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)")
                    raise RuntimeError(self.error) from exc
            else:
                self.error = (f"Không bật được Chromium trên máy Kite: đã thử khởi động "
                              f"{LAUNCH_ATTEMPTS} lần, mỗi lần quá "
                              f"{self.launch_timeout_seconds:g} giây không khởi động được — "
                              "kiểm tra cài đặt trình duyệt của Kite rồi thử lại "
                              "(chi tiết trong nhật ký máy Kite)")
                raise RuntimeError(self.error) from last_timeout
            width, height = self.viewport
            try:
                self.context = await self._browser.new_context(
                    viewport={"width": width, "height": height}, storage_state=self.vault.load(), locale="en-US",
                    service_workers="block")
                await self.context.route("**/*", self._guard)
                self.page = await self.context.new_page()
                self.page.on("framenavigated", self._navigated)
                self.page.on("popup", self._popup)
                if self.viewers:
                    await self._cast(True)
            except Exception as exc:
                # Chromium started but the browser could not be set up (the
                # process died at once, a saved session Playwright refuses):
                # stop the driver instead of leaking it behind a half-set
                # state, and fail with the same clear sentence as a launch
                # failure so the next ensure() retries from a clean slate.
                _log_browser_error("could not set up the browser after launch", exc)
                await _stop_playwright(self._pw)
                self._pw = self._browser = self.context = self.page = self._cdp = None
                self._casting = False
                self.error = ("Không bật được Chromium trên máy Kite — kiểm tra cài đặt trình duyệt "
                              "của Kite rồi thử lại (chi tiết trong nhật ký máy Kite)")
                raise RuntimeError(self.error) from exc
            self.error = ""
            self._hidden = False       # a fresh browser is shown, not hidden
            return self.page

    async def close(self) -> None:
        """Stop the browser for real: save the session, then close Chromium. This is the only
        call that stops it; closing the window calls ``hide`` instead."""
        async with self.lock:
            self._hidden = False
            # A stopped browser carries no page error: the sign-in card must not
            # keep showing the last navigation failure after the stop.
            self.error = self.blocked = ""
            self._target_url = ""
            if self.page is None:
                self.url = self.title = ""
                await self._broadcast_status()
                return
            await self.save_state()
            await self._cast(False)
            for closing in (self.context, self._browser):
                try:
                    await closing.close()
                except Exception:
                    pass
            await _stop_playwright(self._pw)
            self._pw = self._browser = self.context = self.page = self._cdp = None
            self.url = self.title = ""
        await self._broadcast_status()

    async def hide(self) -> dict[str, Any]:
        """Hide the window without stopping the browser: the screencast stops, Chromium and the
        saved Kaggle session keep running in the background, and the idle timer no longer
        closes it. A later viewer (or ``open``) shows the same page again."""
        async with self.lock:
            self._hidden = True
            if self.page is not None:
                await self._cast(False)
                await self.save_state()
        await self._broadcast_status()
        return self.status()

    async def save_state(self) -> None:
        if self.context is None:
            return
        try:
            self.vault.save(await self.context.storage_state())
        except Exception as exc:
            print(f"kite browser: could not save the session: {type(exc).__name__}", file=sys.stderr)

    async def watch(self, every: float = 30.0) -> None:
        """Keep the session saved; close Chromium once nobody watches and nothing runs for a while."""
        while True:
            await asyncio.sleep(every)
            try:
                if self.page is None:
                    continue
                if not self.viewers and not self.busy and not self._hidden \
                        and self.clock() - self.last_used >= self.idle_close_seconds:
                    await self.close()
                else:
                    await self.save_state()
            except Exception as exc:
                print(f"kite browser: {exc}", file=sys.stderr)

    # ------------------------------------------------------------------ page events
    async def _guard(self, route, request) -> None:
        try:
            main = request.is_navigation_request() and request.frame.parent_frame is None
        except Exception:                     # a service worker's request has no frame
            main = False
        if main and not self.allowed(request.url):
            self.blocked = request.url[:200]
            # 204 No Content: the browser stays on the page it shows (an abort would show an error page).
            await route.fulfill(status=204, body="")
            self._spawn(self._broadcast_status())
            return
        await route.continue_()

    def _navigated(self, frame) -> None:
        if self.page is None or frame != self.page.main_frame:
            return
        if frame.url.startswith(("chrome-error://", "chrome://")):
            # Chromium's own error page: the address bar keeps the address the
            # owner asked for, never the browser-internal error URL.
            self.url = self._target_url or self.url
            self.title = ""
            self._spawn(self._broadcast_status())
            return
        self.url = frame.url

        async def refresh() -> None:
            try:
                self.title = (await self.page.title())[:200] if self.page is not None else ""
            except Exception:
                pass
            await self._broadcast_status()

        self._spawn(refresh())

    def _popup(self, popup) -> None:
        # One tab only: a link that opens a new tab opens in this one instead (when allowed).
        async def fold() -> None:
            url = popup.url
            try:
                await popup.close()
            except Exception:
                pass
            if url and url != "about:blank" and self.allowed(url) and self.page is not None:
                self._target_url = url
                try:
                    await self.page.goto(url, wait_until="domcontentloaded")
                except Exception as exc:
                    _log_browser_error(f"goto {url} failed", exc)
                    self.error = friendly_open_error(exc)
                    await self._broadcast_status()

        self._spawn(fold())

    def _spawn(self, coroutine) -> None:
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------------ screen
    async def _cast(self, on: bool) -> None:
        if on and not self._casting and self.page is not None:
            self._cdp = await self.context.new_cdp_session(self.page)
            self._cdp.on("Page.screencastFrame", lambda params: self._spawn(self._frame(params)))
            width, height = self.viewport
            await self._cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 70,
                                                          "maxWidth": width, "maxHeight": height})
            self._casting = True
        elif not on and self._casting:
            self._casting = False
            try:
                await self._cdp.send("Page.stopScreencast")
            except Exception:
                pass

    async def _frame(self, params: dict) -> None:
        try:
            await self._cdp.send("Page.screencastFrameAck", {"sessionId": params["sessionId"]})
        except Exception:
            pass
        meta = params.get("metadata") or {}
        message = json.dumps({"t": "frame", "d": params.get("data", ""),
                              "w": meta.get("deviceWidth") or self.viewport[0],
                              "h": meta.get("deviceHeight") or self.viewport[1]})
        for viewer in list(self.viewers):
            viewer.offer("frame", message)

    def status(self) -> dict[str, Any]:
        return {"t": "status", "open": self.is_open, "background": self.background, "url": self.url,
                "title": self.title, "blocked": self.blocked, "busy": bool(self.busy),
                "error": self.error or self.vault.error or "",
                "workers": [{"id": wid, "kernel": kernel, "auto": auto_click_on(self.state_dir, wid)}
                            for wid, kernel in sorted(self.kernels.items())]}

    async def _broadcast_status(self) -> None:
        message = json.dumps(self.status(), ensure_ascii=False)
        for viewer in list(self.viewers):
            viewer.offer("status", message)

    def _note(self, viewer: Viewer | None, text: str) -> None:
        message = json.dumps({"t": "note", "s": text}, ensure_ascii=False)
        for target in ([viewer] if viewer is not None else list(self.viewers)):
            target.offer("note", message)

    async def add_viewer(self, send: Callable[[str], Awaitable[Any]]) -> Viewer:
        viewer = Viewer(send)
        viewer.task = asyncio.ensure_future(viewer.pump())
        self.viewers.add(viewer)
        self._hidden = False           # someone is watching again: no longer background
        self.last_used = self.clock()
        viewer.offer("status", json.dumps(self.status(), ensure_ascii=False))
        if self.page is not None:
            await self._cast(True)
        return viewer

    async def remove_viewer(self, viewer: Viewer) -> None:
        self.viewers.discard(viewer)
        if viewer.task is not None:
            viewer.task.cancel()
        self.last_used = self.clock()
        if not self.viewers:
            await self._cast(False)

    # ------------------------------------------------------------------ actions
    async def open(self, url: str) -> dict[str, Any]:
        if len(url) > 2000:
            raise ValueError("địa chỉ quá dài (tối đa 2000 ký tự)")
        if not self.allowed(url):
            # Record the refusal in status like _guard does for an in-page
            # blocked navigation: the page reads status.blocked to show
            # "Đã chặn trang ngoài kaggle.com: …" and to pull its
            # optimistic tab back to the page still on screen. Raising
            # alone stranded the tab on the refused address (the keyword
            # search URL) with no readable reason.
            self.blocked = url[:200]
            await self._broadcast_status()
            raise ValueError("trình duyệt Kite chỉ mở trang kaggle.com")
        # One navigation at a time: two opens racing on the same page (the
        # page mounting twice, a double retry) make Chromium interrupt the
        # first goto, and the loser would leave a navigation error on a
        # page that loaded fine. Serialized, the second open simply lands
        # on the same page again.
        async with self._open_lock:
            page = await self.ensure()
            self.last_used = self.clock()
            self.blocked = ""
            self.error = ""
            self._target_url = url
            self.url = url                 # the address bar shows the target while it loads (and if it fails)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            except Exception as exc:                  # a slow page is still shown; the owner sees it
                _log_browser_error(f"goto {url} failed", exc)
                # A stop that landed mid-navigation already cleared the
                # error for the stopped browser; do not resurrect one.
                if self.page is not None:
                    self.error = friendly_open_error(exc)
            else:
                self.error = ""            # the page loaded: no stale error survives it
            # An explicit open shows the browser again: a hide that raced
            # ahead of this open must not leave a watched screen frozen
            # with the screencast off.
            self._hidden = False
            if self.viewers:
                await self._cast(True)
            await self.save_state()
            await self._broadcast_status()
            return self.status()

    async def open_worker(self, worker: str) -> dict[str, Any]:
        if worker not in self.kernels:
            raise ValueError(f"worker {worker} chưa có notebook — cấu hình tự bật cho worker này ở trang Worker")
        return await self.open(self.editor(self.kernels[worker]))

    async def save_version(self, kernel: str, *, step_seconds: float = 60.0) -> dict[str, Any]:
        """Press Save Version -> Save & Run All -> Save in the notebook's editor. Only the launcher calls
        this, and only while the owner's "Kite tự bấm" switch is on for that worker."""
        import re as regex

        self.busy += 1
        await self._broadcast_status()
        ms = step_seconds * 1000
        try:
            page = await self.ensure()
            url = self.editor(kernel)
            if not page.url.startswith(url):
                await page.goto(url, wait_until="domcontentloaded", timeout=120_000)
            if needs_sign_in(page.url):
                return {"ok": False, "step": "login", "detail": "Kaggle đòi đăng nhập"}

            async def save_button() -> None:
                await page.get_by_role("button", name=regex.compile(r"save version", regex.I)).first.click(timeout=ms)

            async def run_all() -> None:
                await page.get_by_text(regex.compile(r"save\s*&\s*run all", regex.I)).first.click(timeout=ms / 2)

            async def save() -> None:
                exact = regex.compile(r"^\s*save\s*$", regex.I)
                dialog = page.get_by_role("dialog")
                try:
                    await dialog.get_by_role("button", name=exact).last.click(timeout=5000)
                except Exception:
                    await page.get_by_role("button", name=exact).last.click(timeout=ms / 2)
                try:
                    await dialog.first.wait_for(state="hidden", timeout=30_000)
                except Exception:
                    pass

            for name, step in (("save-version", save_button), ("save-run-all", run_all), ("save", save)):
                try:
                    await step()
                except Exception as exc:
                    if needs_sign_in(page.url):
                        return {"ok": False, "step": "login", "detail": "Kaggle đòi đăng nhập"}
                    return {"ok": False, "step": name, "detail": f"{type(exc).__name__}: {exc}"[:300]}
            return {"ok": True}
        finally:
            self.busy -= 1
            self.last_used = self.clock()
            await self.save_state()
            await self._broadcast_status()

    async def command(self, message: dict, viewer: Viewer | None = None) -> None:
        """One message from the owner's page: mouse, keyboard, navigation, switches."""
        kind = message.get("t")
        self.last_used = self.clock()
        try:
            if kind == "open":
                await self.open_worker(str(message.get("worker")))
            elif kind == "goto":
                await self.open(str(message.get("u", ""))[:2000])
            elif kind == "hide":
                await self.hide()               # window closed: keep running in the background
            elif kind == "close" or kind == "stop":
                await self.close()              # explicit stop only: Chromium closes for real
            elif kind == "logout":
                await self.close()
                self.vault.forget()
                self._note(viewer, "đã xóa phiên đăng nhập Kaggle đã lưu")
            elif kind == "auto":
                worker = str(message.get("worker"))
                if worker in self.kernels:
                    set_auto_click(self.state_dir, worker, bool(message.get("on")))
                    await self._broadcast_status()
            elif kind == "resize":
                await self._resize(message.get("h"))
            elif self.page is not None:
                await self._input(kind, message)
        except ValueError as exc:
            self._note(viewer, str(exc))
        except Exception as exc:
            _log_browser_error(f"command {kind} failed", exc)
            self._note(viewer, "Có lỗi khi điều khiển trình duyệt Kite — thử lại; "
                               "chi tiết trong nhật ký máy Kite")

    async def _resize(self, raw_height: Any) -> None:
        """Fit the remote viewport height to the owner's frame aspect (width
        stays 1280) so the page fills the frame like the demo, instead of a
        fixed 1280x800 leaving a black band. Height is clamped; a resize to
        the current height is a no-op. The screencast restarts so frames
        carry the new height."""
        if self.page is None:
            return
        if isinstance(raw_height, bool) or not isinstance(raw_height, (int, float)):
            return
        height = max(400, min(2000, int(raw_height)))
        width, current = self.viewport
        if height == current:
            return
        await self.page.set_viewport_size({"width": width, "height": height})
        self.viewport = (width, height)
        if self._casting:
            await self._cast(False)
            await self._cast(True)

    async def _input(self, kind: Any, message: dict) -> None:
        page = self.page
        width, height = self.viewport

        def number(key: str, high: float) -> float:
            value = message.get(key, 0)
            value = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0
            return max(-high, min(high, value))

        x, y = max(0.0, number("x", width)), max(0.0, number("y", height))
        if kind == "mouse":
            action = message.get("a")
            button = message.get("b") if message.get("b") in BUTTONS else "left"
            count = max(1, int(number("c", 3)))   # a click count is never negative
            if action == "move":
                await page.mouse.move(x, y)
            elif action == "down":
                await page.mouse.move(x, y)
                await page.mouse.down(button=button, click_count=count)
            elif action == "up":
                await page.mouse.move(x, y)
                await page.mouse.up(button=button, click_count=count)
            elif action == "wheel":
                await page.mouse.move(x, y)
                await page.mouse.wheel(number("dx", 5000), number("dy", 5000))
        elif kind == "key":
            key = str(message.get("k", ""))
            if KEY_NAME.fullmatch(key):
                await (page.keyboard.down(key) if message.get("a") == "down" else page.keyboard.up(key))
        elif kind == "text":
            text = str(message.get("s", ""))[:5000]
            if text:
                await page.keyboard.insert_text(text)
        elif kind == "nav":
            action = message.get("a")
            if action == "back":
                await page.go_back()
            elif action == "forward":
                await page.go_forward()
            elif action == "reload":
                await page.reload()


# ---------------------------------------------------------------- HTTP routes (gateway, loopback only)
def add_routes(app, browser: KiteBrowser, local_only: Callable[[Any], None]) -> None:
    from aiohttp import WSMsgType, web

    async def page(request: web.Request) -> web.Response:
        local_only(request)
        return web.Response(text=PAGE.replace("__TOKEN__", browser.token), content_type="text/html",
                            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                     "Referrer-Policy": "no-referrer",
                                     "Content-Security-Policy": "default-src 'none'; img-src data:; "
                                     "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                     "connect-src ws://127.0.0.1:* ws://localhost:* ws://[::1]:*"})

    async def socket(request: web.Request) -> web.StreamResponse:
        local_only(request)               # a browser always sends Origin on a WebSocket: other sites fail here
        # Compare as bytes: a query value with non-ASCII characters is a
        # str compare_digest rejects with TypeError — a wrong token is a
        # 403, never a 500.
        if not hmac.compare_digest(request.query.get("k", "").encode("utf-8", "surrogatepass"),
                                   browser.token.encode("utf-8", "surrogatepass")):
            raise web.HTTPForbidden(text="open /kite/browser first")
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1 << 20)
        await ws.prepare(request)
        viewer = await browser.add_viewer(ws.send_str)
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    await browser.command(data, viewer)
        finally:
            await browser.remove_viewer(viewer)
        return ws

    async def status_page(request: web.Request) -> web.Response:
        local_only(request)
        return web.json_response(browser.status())

    async def open_page(request: web.Request) -> web.Response:
        local_only(request)
        try:
            body = await request.json() if request.can_read_body else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            # A garbled body must not silently open kaggle.com (A4, Pha 4):
            # every other gateway route answers 400 here, and the web/CLI
            # callers of this route always send a JSON object (or no body).
            return web.json_response({"error": "body must be JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be a JSON object"}, status=400)
        for flag in ("hide", "stop", "close", "forget"):
            if flag in body and not isinstance(body[flag], bool):
                # A truthy string ("false") must never hide/stop/forget:
                # the flags are booleans, everything else is a garbled call.
                return web.json_response({"error": f"{flag} must be true or false"}, status=400)
        try:
            if body.get("hide"):
                return web.json_response(await browser.hide())
            if body.get("stop") or body.get("close"):
                await browser.close()
                return web.json_response(browser.status())
            if body.get("forget"):
                # "Quên đăng nhập": stop Chromium and delete the saved Kaggle session
                # (the password itself was typed into the Kaggle page and never stored).
                await browser.close()
                browser.vault.forget()
                return web.json_response(browser.status())
            report = (await browser.open_worker(str(body["worker"])) if body.get("worker")
                      else await browser.open(str(body.get("url") or "https://www.kaggle.com/")))
        except (ValueError, RuntimeError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(report)

    app.router.add_get("/kite/browser", page)
    app.router.add_get("/kite/browser/ws", socket)
    app.router.add_get("/kite/browser/status", status_page)
    app.router.add_post("/kite/browser/open", open_page)


PAGE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><title>Trình duyệt Kite</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{margin:0;font:14px system-ui,sans-serif;background:#16181d;color:#e6e6e6}
header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:8px 12px;background:#20232a}
button,select{background:#2d313a;color:#e6e6e6;border:1px solid #3d424d;border-radius:6px;padding:4px 10px;cursor:pointer}
button:hover{background:#3a3f4a}#where{flex:1;min-width:200px;color:#9aa0aa;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
#screen{display:block;margin:8px auto;max-width:calc(100vw - 16px);max-height:calc(100vh - 110px);background:#000;outline:none}
#screen:focus{box-shadow:0 0 0 2px #4c8bf5}#note{padding:0 12px;color:#f0b85a;min-height:18px}
label{display:flex;gap:4px;align-items:center}.off{color:#9aa0aa;text-align:center;padding:60px}
</style></head><body>
<header>
<button id="back" title="Lùi">◀</button><button id="reload" title="Tải lại">⟳</button>
<select id="worker"></select><button id="open">Mở notebook</button>
<label title="Kite tự bấm Save Version khi cần bật worker. Điều khoản Kaggle cấm thao tác tự động; bật là bạn chấp nhận rủi ro."><input type="checkbox" id="auto"> Kite tự bấm</label>
<span id="where">Trình duyệt Kite đang tắt</span>
<button id="close">Tắt trình duyệt</button>
</header>
<div id="note">Đăng nhập Kaggle bằng email và mật khẩu. Bật worker: Save Version → Save &amp; Run All → Save.</div>
<canvas id="screen" tabindex="0" width="1280" height="800"></canvas>
<script>
const ws = new WebSocket(`ws://${location.host}/kite/browser/ws?k=__TOKEN__`);
const cv = document.getElementById('screen'), g = cv.getContext('2d'), img = new Image();
let W = 1280, H = 800, workers = [], lastMove = 0;
const $ = id => document.getElementById(id);
const send = o => { if (ws.readyState === 1) ws.send(JSON.stringify(o)); };
img.onload = () => { if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; } g.drawImage(img, 0, 0, W, H); };
ws.onmessage = e => {
  const m = JSON.parse(e.data);
  if (m.t === 'frame') { W = m.w || W; H = m.h || H; img.src = 'data:image/jpeg;base64,' + m.d; }
  else if (m.t === 'note') { $('note').textContent = m.s; }
  else if (m.t === 'status') {
    $('where').textContent = m.open ? ((m.busy ? '[Kite đang bấm] ' : '') + (m.title || '') + ' — ' + (m.url || ''))
                                    : 'Trình duyệt Kite đang tắt: bấm "Mở notebook"';
    if (m.blocked) $('note').textContent = 'Đã chặn trang ngoài kaggle.com: ' + m.blocked;
    else if (m.error) $('note').textContent = m.error;
    else if (!m.open) $('note').textContent = 'Đăng nhập Kaggle bằng email và mật khẩu. Bật worker: Save Version → Save & Run All → Save.';
    const keep = $('worker').value; workers = m.workers || [];
    const sel = $('worker'); sel.textContent = '';
    workers.forEach(w => { const o = document.createElement('option'); o.value = w.id; o.textContent = w.id; sel.appendChild(o); });
    if (keep) $('worker').value = keep;
    syncAuto();
    if (!m.open) { g.fillStyle = '#000'; g.fillRect(0, 0, cv.width, cv.height); }
  }
};
ws.onclose = () => { $('note').textContent = 'Mất kết nối với Kite: tải lại trang.'; };
function syncAuto() { const w = workers.find(x => x.id === $('worker').value); $('auto').checked = !!(w && w.auto); $('auto').disabled = !w; }
$('worker').onchange = syncAuto;
$('open').onclick = () => { send({t: 'open', worker: $('worker').value}); cv.focus(); };
$('auto').onchange = () => {
  if ($('auto').checked && !confirm('Bật "Kite tự bấm"? Điều khoản Kaggle cấm thao tác tự động ngoài API; bạn chịu rủi ro tài khoản.')) { $('auto').checked = false; return; }
  send({t: 'auto', worker: $('worker').value, on: $('auto').checked});
};
$('back').onclick = () => send({t: 'nav', a: 'back'});
$('reload').onclick = () => send({t: 'nav', a: 'reload'});
$('close').onclick = () => send({t: 'close'});
const pos = e => { const r = cv.getBoundingClientRect(); return {x: (e.clientX - r.left) * W / r.width, y: (e.clientY - r.top) * H / r.height}; };
const BTN = ['left', 'middle', 'right'];
cv.addEventListener('mousemove', e => { const t = performance.now(); if (t - lastMove < 40) return; lastMove = t; send({t: 'mouse', a: 'move', ...pos(e)}); });
cv.addEventListener('mousedown', e => { e.preventDefault(); cv.focus(); send({t: 'mouse', a: 'down', b: BTN[e.button] || 'left', c: e.detail || 1, ...pos(e)}); });
cv.addEventListener('mouseup', e => send({t: 'mouse', a: 'up', b: BTN[e.button] || 'left', c: e.detail || 1, ...pos(e)}));
cv.addEventListener('wheel', e => { e.preventDefault(); send({t: 'mouse', a: 'wheel', dx: e.deltaX, dy: e.deltaY, ...pos(e)}); }, {passive: false});
cv.addEventListener('contextmenu', e => e.preventDefault());
const printable = e => e.key.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey;
cv.addEventListener('keydown', e => { if ((e.ctrlKey || e.metaKey) && e.key === 'v') return; e.preventDefault(); send(printable(e) ? {t: 'text', s: e.key} : {t: 'key', a: 'down', k: e.key}); });
cv.addEventListener('keyup', e => { if (!printable(e)) { e.preventDefault(); send({t: 'key', a: 'up', k: e.key}); } });
document.addEventListener('paste', e => { if (document.activeElement === cv) { e.preventDefault(); send({t: 'text', s: e.clipboardData.getData('text')}); } });
</script></body></html>
"""
