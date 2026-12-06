"""P3: the web back end. One owner account with password + TOTP, sessions and CSRF, every route behind
the session, the audit log, workers edited through config.yaml, tasks through KiteOps, the event feed."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.routing import APIRoute, APIWebSocketRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker import cli  # noqa: E402
from poc.kaggle_worker.mcp_server import KiteToolError  # noqa: E402
from poc.kaggle_worker.protocol import ScheduledTask  # noqa: E402
from poc.kaggle_worker.store import SQLiteSchedulerStore  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import GatewayDown, WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import SCHEMA_VERSION, Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402

SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
PASSWORD = "dai-va-kho-doan-123"
NOW = 1_795_400_000.0


class FakeOps:
    """KiteOps as the routes use it; records each call."""

    def __init__(self, scheduler_db: Path | None = None):
        self.calls: list[tuple] = []
        self.allowed_roots = [Path("/home/han")]
        self._scheduler_db = scheduler_db

    def _store(self):
        # DELETE /api/repos runs the guarded environment delete, which
        # needs the scheduler store like the chat-session routes do.
        # Sites that never seeded a scheduler DB get an empty in-memory
        # one instead of a TypeError on Path(None).
        return SQLiteSchedulerStore(self._scheduler_db or ":memory:")

    async def logged(self, tool, method, *args, **kwargs):
        self.calls.append(("logged", tool))
        return await method(*args, **kwargs)

    def resolve(self, task_id):
        if task_id == "missing":
            raise KiteToolError("không có task missing")
        return "chat-1"

    async def list_tasks(self, limit=10):
        return [{"task_id": "chat-1", "state": "LEASED", "task_type": "coding", "goal": "sửa lỗi", "created": "x"},
                {"task_id": "chat-0", "state": "COMPLETED", "task_type": "coding", "goal": "cũ", "created": "x"}]

    async def task_log(self, task_id="", limit=30):
        return {"task_id": self.resolve(task_id), "progress": ["xong chạy test"]}

    async def task_status(self, task_id=""):
        return {"task_id": self.resolve(task_id), "workflow": "COMPLETED",
                "environment_id": "env-1", "chat_session_id": "sess-1",
                "last_apply_error": {"code": "apply_conflict", "head": "abc1234", "failed_files": ["a.py"],
                                     "at": NOW, "task_id": "chat-1"}}

    async def rerun_task(self, task_id=""):
        if task_id == "missing":
            raise KiteToolError("không có task missing")
        self.calls.append(("rerun_task", task_id))
        return {"task_id": "chat-9"}

    async def dismiss_apply_error(self, task_id=""):
        if task_id == "missing":
            raise KiteToolError("không có task missing")
        self.calls.append(("dismiss_apply_error", task_id))
        return {"ok": True, "task_id": task_id}

    async def task_result(self, task_id=""):
        return {"task_id": "chat-1", "ready": True, "status": "READY_FOR_REVIEW"}

    async def start_task(self, repo, goal, task_type="coding", model=None, continue_from="", ignore_uncommitted=False):
        self.calls.append(("start_task", repo, goal))
        return {"task_id": "chat-2", "started": True}

    async def apply_result(self, task_id="", confirmation_code=""):
        self.calls.append(("apply_result", task_id, confirmation_code))
        return {"task_id": "chat-1", "applied": True}

    async def commit_result(self, task_id, message, confirmation_code=""):
        self.calls.append(("commit_result", task_id, message, confirmation_code))
        return {"task_id": "chat-1", "committed": True}

    async def cancel_task(self, task_id):
        if task_id == "missing":
            raise KiteToolError("không có task missing")
        return {"task_id": task_id, "cancelled": True}

    async def pause_task(self, task_id):
        return {"task_id": task_id}

    async def resume_task(self, task_id):
        return {"task_id": task_id}

    async def send_instruction(self, task_id, instruction):
        self.calls.append(("send_instruction", task_id, instruction))
        return {"task_id": task_id}

    async def note_task(self, task_id, verdict, reason=""):
        return {"task_id": task_id, "verdict": verdict}

    async def memory_show(self, repo=""):
        return {"chat": ["1. trả lời bằng tiếng Việt"], "repo": repo}

    async def remember(self, text, repo=""):
        return {"saved": "chat"}

    async def memory_forget(self, number, repo=""):
        return {"removed": "x"}

    async def repo_config(self, repo, config="", owner_direct=False):
        return {"repo": repo, "config": config}

    async def repo_status(self, repo):
        if "outside" in repo:
            raise KiteToolError(f"{repo} nằm ngoài các thư mục được phép")
        return {"repo": repo, "clean": True}

    async def doctor(self):
        return {"status": "ok"}

    async def update_kite(self, confirm=False, refresh=False):
        return {"behind": 0} if not confirm else {"started": True, "log": "/tmp/update.log"}

    async def cleanup(self, confirm=False, days=7):
        return {"removed": confirm, "freed": "1 GB" if confirm else None}

    async def bench_start(self, confirm=False, label="", suites="code", models="", repo_source="", polyglot="",
                          polyglot_count=0, worker="", network_hosts=None, network_ack=False,
                          bench_root=""):
        return {"started": confirm, "out": f"/bench/{label}"}


class FakeGateway:
    """The gateway as the web routes use it; records each call.

    The browser paths mirror the real gateway contract (``KiteBrowser`` in
    ``poc/kaggle_worker/browser.py``): ``GET /kite/browser/status`` and
    ``POST /kite/browser/open`` answer the status shape ``{t, open,
    background, url, title, blocked, busy, error, workers}`` and move one
    shared browser state — open (no worker -> kaggle.com, ``worker`` -> that
    notebook's editor, ``url`` -> that page), hide (keeps running, nobody
    watching), stop/close (Chromium closes, page error cleared), forget
    (stop + saved session deleted). The Trình duyệt page opens the browser
    on mount (``GET /api/browser/status`` then ``POST /api/browser/open``),
    so a fake that answered these with the generic ``{"ok": ...}`` shape
    left the page believing the browser never opened. A refusal raises
    ``ValueError`` with the gateway's own words, exactly what the real
    gateway call raises on HTTP 400 (``cli.py``'s gateway closure)."""

    BROWSER_KERNELS = {"kaggle-han": "hanle/kite-worker"}

    def __init__(self):
        self.calls: list[tuple] = []
        self.down = False
        self._browser_open = False
        self._browser_hidden = False
        self._browser_viewers = 0
        self._browser_url = ""
        self._browser_title = ""
        self._browser_blocked = ""
        self._browser_error = ""
        self._browser_upstreams: set = set()   # live screen sockets (status broadcast)

    # ---------------------------------------------------------- browser state
    def browser_status(self) -> dict:
        """``KiteBrowser.status()``: a stopped browser is never background and
        carries no page error; an open one is background while hidden or
        while no screen viewer is connected."""
        return {"t": "status", "open": self._browser_open,
                "background": self._browser_open and (self._browser_hidden or not self._browser_viewers),
                "url": self._browser_url if self._browser_open else "",
                "title": self._browser_title if self._browser_open else "",
                "blocked": self._browser_blocked if self._browser_open else "",
                "busy": False, "error": self._browser_error,
                "workers": [{"id": wid, "kernel": kernel, "auto": False}
                            for wid, kernel in sorted(self.BROWSER_KERNELS.items())]}

    def _browser_open_page(self, url: str) -> None:
        from poc.kaggle_worker.browser import allowed_url

        if not allowed_url(url):
            raise ValueError("trình duyệt Kite chỉ mở trang kaggle.com")
        if not self._browser_open:
            self._browser_hidden = False       # a fresh browser is shown, not hidden
        self._browser_open = True
        self._browser_url = url
        self._browser_title = url.rsplit("/", 2)[-2] if url.endswith("/edit") else "Kaggle"
        self._browser_blocked = ""
        self._browser_error = ""

    def _browser_close(self) -> None:
        self._browser_open = False
        self._browser_hidden = False
        self._browser_url = self._browser_title = ""
        self._browser_blocked = self._browser_error = ""

    def _browser_broadcast(self) -> None:
        """``KiteBrowser._broadcast_status``: every connected screen viewer
        gets the fresh status after the browser state moves (a REST open
        reaches a viewer that connected before it, too)."""
        frame = json.dumps(self.browser_status())
        for upstream in list(self._browser_upstreams):
            upstream.queue.put_nowait(frame)

    def browser_command(self, message: dict) -> None:
        """One screen-socket message, as ``KiteBrowser.command`` applies it:
        hide keeps Chromium running, close/stop stops it for real, logout
        also forgets the saved session, goto/open navigate. Input (mouse,
        keyboard) moves nothing the status can see."""
        kind = message.get("t")
        if kind == "hide":
            self._browser_hidden = True
        elif kind in ("close", "stop", "logout"):
            self._browser_close()
        elif kind == "goto":
            url = str(message.get("u", ""))[:2000]
            try:
                self._browser_open_page(url)
            except ValueError:
                self._browser_blocked = url[:200]
        elif kind == "open":
            worker = str(message.get("worker"))
            if worker in self.BROWSER_KERNELS:
                self._browser_open_page(f"https://www.kaggle.com/code/{self.BROWSER_KERNELS[worker]}/edit")
        else:
            return
        self._browser_broadcast()

    def browser_call(self, path, body) -> dict | None:
        """The gateway's browser REST paths (``add_routes`` in browser.py),
        or None when ``path`` is not one of them. Subclass fakes that
        override ``__call__`` route through here so every e2e double answers
        the browser contract the same way."""
        if path == "/kite/browser/token":
            return {"token": "t"}
        if path == "/kite/browser/status":
            return self.browser_status()
        if path != "/kite/browser/open":
            return None
        body = body if isinstance(body, dict) else {}
        if body.get("hide"):
            self._browser_hidden = True
        elif body.get("stop") or body.get("close") or body.get("forget"):
            self._browser_close()
        elif body.get("worker"):
            worker = str(body["worker"])
            if worker not in self.BROWSER_KERNELS:
                raise ValueError(f"worker {worker} chưa có notebook "
                                 f"(kite worker autostart {worker} --kernel ...)")
            self._browser_open_page(f"https://www.kaggle.com/code/{self.BROWSER_KERNELS[worker]}/edit")
        else:
            self._browser_open_page(str(body.get("url") or "https://www.kaggle.com/"))
        self._browser_broadcast()
        return self.browser_status()

    async def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.down:
            raise GatewayDown("ConnectionRefused")
        if path == "/status":
            return {"workers": [{"worker_id": "kaggle-han", "alive": True, "busy": True, "running": 1, "slots": 2,
                                 "loaded_model": "qwen3.6", "version": "abc", "switch": {"on": True, "auto": True},
                                 "launch": {"state": "alive"}}],
                    "queued_jobs": 2, "running_jobs": 1}
        browser = self.browser_call(path, body)
        if browser is not None:
            return browser
        return {"ok": True, "path": path, "body": body}


class _FakeBrowserUpstream:
    """The gateway's screen socket (``/kite/browser/ws``) for page e2e: the
    first frame is the browser status, each page command moves the
    ``FakeGateway`` browser state (``browser_command``) and a fresh status
    frame follows — one state behind both the REST and the socket side,
    like the real gateway's single ``KiteBrowser``. No JPEG frames: the
    fake has no Chromium to screencast (real frames stay BLOCKED in e2e)."""

    def __init__(self, gateway: FakeGateway):
        self.gateway = gateway
        self.queue: asyncio.Queue = asyncio.Queue()
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        from types import SimpleNamespace

        from aiohttp import WSMsgType

        message = await self.queue.get()
        if message is None:
            raise StopAsyncIteration
        return SimpleNamespace(type=WSMsgType.TEXT, data=message)

    async def send_str(self, text: str) -> None:
        self.sent.append(text)
        try:
            message = json.loads(text)
        except ValueError:
            return
        if isinstance(message, dict):
            self.gateway.browser_command(message)   # broadcasts the fresh status


class _FakeBrowserUpstreamContext:
    """``ws_connect``'s async context manager: joining counts as a viewer
    (``KiteBrowser.add_viewer`` — no longer background), leaving drops it."""

    def __init__(self, gateway: FakeGateway):
        self.gateway = gateway
        self.upstream = _FakeBrowserUpstream(gateway)

    async def __aenter__(self):
        self.gateway._browser_viewers += 1
        self.gateway._browser_hidden = False
        self.gateway._browser_upstreams.add(self.upstream)
        self.upstream.queue.put_nowait(json.dumps(self.gateway.browser_status()))
        return self.upstream

    async def __aexit__(self, *exc):
        self.gateway._browser_viewers = max(0, self.gateway._browser_viewers - 1)
        self.gateway._browser_upstreams.discard(self.upstream)
        return False


class _FakeBrowserSession:
    """An ``aiohttp.ClientSession`` stand-in whose screen socket is the fake
    upstream; every other call (the OpenCode proxy, provider tests) still
    goes to a real session, so swapping the factory in changes only the
    browser screen."""

    def __init__(self, gateway: FakeGateway):
        self._gateway = gateway
        self._real = None

    def _real_session(self):
        if self._real is None:
            import aiohttp

            self._real = aiohttp.ClientSession()
        return self._real

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        if self._real is not None:
            await self._real.close()
            self._real = None
        return False

    def ws_connect(self, *args, **kwargs):
        return _FakeBrowserUpstreamContext(self._gateway)

    def __getattr__(self, name):
        return getattr(self._real_session(), name)


def browser_http_factory(gateway: FakeGateway):
    """``WebContext.http_factory`` for page e2e: the browser screen socket
    reaches ``gateway``'s fake upstream instead of a gateway that is not
    running (which closed every screen socket 4503 in e2e)."""
    return lambda: _FakeBrowserSession(gateway)


@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(tmp_path / "scheduler.sqlite3"), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway, "clock": clock,
            "path": tmp_path, "config": config_path}


def code(clock, offset=0):
    return sec.totp_code(SECRET, int(clock["now"] // 30) + offset)


def login(site, *, client=None, password=PASSWORD, offset=0):
    client = client or site["client"]
    return client.post("/api/auth/login", json={"username": "han", "password": password,
                                                "code": code(site["clock"], offset)})


def signed_in(site):
    response = login(site)
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


# ---------------------------------------------------------------- security primitives
def test_totp_matches_rfc_6238_and_a_used_code_cannot_come_back():
    rfc = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"                       # RFC 6238 test key, SHA-1
    assert sec.totp_code(rfc, 59 // 30)[-6:] == "287082" and sec.totp_code(rfc, 1111111109 // 30) == "081804"
    counter = sec.verify_totp(SECRET, sec.totp_code(SECRET, 1000), now=1000 * 30 + 5)
    assert counter == 1000
    assert sec.verify_totp(SECRET, sec.totp_code(SECRET, 1000), now=1000 * 30 + 5, last_counter=1000) is None
    assert sec.verify_totp(SECRET, sec.totp_code(SECRET, 999), now=1000 * 30 + 5) == 999      # 30 s drift
    assert sec.verify_totp(SECRET, sec.totp_code(SECRET, 997), now=1000 * 30 + 5) is None
    assert sec.verify_totp(SECRET, "12345", now=0) is None
    assert sec.otpauth_uri(SECRET, "han").startswith("otpauth://totp/Kite:han?secret=")


def test_passwords_are_argon2_and_the_totp_secret_is_sealed(site):
    user = site["store"].user_by_name("han")
    assert user.password_hash.startswith("$argon2id$") and sec.verify_password(user.password_hash, PASSWORD)
    assert not sec.verify_password(user.password_hash, "wrong") and not sec.verify_password(None, PASSWORD)
    assert SECRET not in user.totp_secret and site["ctx"].sealer.unseal(user.totp_secret) == SECRET
    assert (site["path"] / "secrets" / "web_key").stat().st_mode & 0o777 == 0o600
    assert sec.password_problem("short") and sec.password_problem("aaaaaaaaaaaaaaaa")
    assert sec.password_problem(PASSWORD) is None


# ---------------------------------------------------------------- signing in
def test_every_api_route_needs_a_session(site):
    app, client = site["client"].app, site["client"]
    checked = 0
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith("/api/") and route.path not in ("/api/auth/login",
                                                                                               "/api/health"):
            path = route.path.replace("{path:path}", "session").replace("{", "").replace("}", "")
            for method in route.methods:
                response = client.request(method, path)
                assert response.status_code == 401, (method, path, response.status_code)
                checked += 1
        if isinstance(route, APIWebSocketRoute):
            with pytest.raises(Exception):
                with client.websocket_connect(route.path, headers={"origin": "https://testserver"}) as ws:
                    ws.receive_json()
    assert checked > 40


def test_browser_open_needs_a_session_and_csrf(site):
    """POST /api/browser/open (open kaggle.com before any worker exists) is a
    mutating route like the others: no session -> 401, a session without the
    CSRF token -> 403, both -> the gateway opens and the open is audited."""
    client, gateway = site["client"], site["gateway"]
    assert client.post("/api/browser/open", json={}).status_code == 401
    headers = signed_in(site)
    assert client.post("/api/browser/open", json={}).status_code == 403
    assert gateway.calls == []
    opened = client.post("/api/browser/open", headers=headers, json={})
    assert opened.status_code == 200, opened.text
    assert gateway.calls == [("POST", "/kite/browser/open", {})]
    assert "kaggle_browser_open" in {r["action"] for r in site["store"].audit_rows()}
    assert client.get("/api/health").json() == {"ok": True}       # the container's health check, nothing else


def test_fake_gateway_browser_paths_follow_the_real_gateway_contract():
    """The shared e2e double answers the browser REST paths with the real
    gateway's status contract (browser.py ``KiteBrowser.status`` /
    ``open_page``), statefully: closed -> open kaggle.com -> hide keeps it
    running in the background -> stop closes it for real -> a worker opens
    its notebook editor -> forget stops it; a page outside kaggle.com is
    refused with the gateway's own words. The Trình duyệt page opens on
    mount through exactly these paths (V2-10)."""

    async def scenario():
        gateway = FakeGateway()
        closed = await gateway("GET", "/kite/browser/status", None)
        assert closed == {"t": "status", "open": False, "background": False, "url": "", "title": "",
                          "blocked": "", "busy": False, "error": "",
                          "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]}
        opened = await gateway("POST", "/kite/browser/open", {})
        assert opened["open"] is True and opened["url"] == "https://www.kaggle.com/"
        assert opened["background"] is True          # open, nobody watching yet
        hidden = await gateway("POST", "/kite/browser/open", {"hide": True})
        assert hidden["open"] is True and hidden["background"] is True
        stopped = await gateway("POST", "/kite/browser/open", {"stop": True})
        assert stopped["open"] is False and stopped["background"] is False and stopped["url"] == ""
        notebook = await gateway("POST", "/kite/browser/open", {"worker": "kaggle-han"})
        assert notebook["open"] is True
        assert notebook["url"] == "https://www.kaggle.com/code/hanle/kite-worker/edit"
        forgotten = await gateway("POST", "/kite/browser/open", {"forget": True})
        assert forgotten["open"] is False
        with pytest.raises(ValueError, match="chỉ mở trang kaggle.com"):
            await gateway("POST", "/kite/browser/open", {"url": "https://example.com/"})
        assert (await gateway("GET", "/kite/browser/status", None))["open"] is False
        with pytest.raises(ValueError, match="chưa có notebook"):
            await gateway("POST", "/kite/browser/open", {"worker": "nobody"})
        return gateway.calls

    calls = asyncio.run(scenario())
    assert ("POST", "/kite/browser/open", {"worker": "kaggle-han"}) in calls


def test_browser_screen_socket_streams_the_fake_gateway_state(site):
    """The e2e screen-socket double (``browser_http_factory``) through the
    real app: the socket connects (no 4503 — the fake upstream answers),
    the first frame is the closed status, a REST open reaches the already
    connected viewer as a fresh status frame (the real gateway broadcasts
    it), and a stop command on the socket closes the fake browser."""
    ctx = WebContext(site["path"] / "config.json", site["store"],
                     sec.Sealer(site["path"] / "secrets" / "web_key"),
                     ops_factory=lambda _config: site["ops"], gateway=site["gateway"],
                     clock=lambda: site["clock"]["now"], events_every=0.05,
                     http_factory=browser_http_factory(site["gateway"]))
    client = TestClient(create_app(ctx), base_url="https://testserver")
    response = login({"client": client, "clock": site["clock"]})
    assert response.status_code == 200, response.text
    headers = {"X-CSRF-Token": response.json()["csrf"]}
    cookie = response.headers["set-cookie"].split(";")[0]
    with client.websocket_connect("/api/browser/ws", headers={"origin": "https://testserver",
                                                              "cookie": cookie}) as ws:
        first = ws.receive_json()
        assert first["t"] == "status" and first["open"] is False
        opened = client.post("/api/browser/open", headers=headers, json={})
        assert opened.status_code == 200 and opened.json()["open"] is True
        pushed = ws.receive_json()
        assert pushed["t"] == "status" and pushed["open"] is True
        assert pushed["url"] == "https://www.kaggle.com/" and pushed["background"] is False
        ws.send_text(json.dumps({"t": "close"}))
        stopped = ws.receive_json()
        assert stopped["t"] == "status" and stopped["open"] is False
    assert site["gateway"].browser_status()["open"] is False


def test_a_machine_without_an_account_serves_and_signing_in_says_how_to_make_one(site):
    from sqlalchemy import delete

    from poc.kaggle_worker.web.db import users

    with site["store"].engine.begin() as conn:
        conn.execute(delete(users))
    response = login(site)
    assert response.status_code == 409 and "kite-stack admin" in response.json()["error"]


def test_signing_in_needs_password_and_code_and_sets_a_strict_cookie(site):
    client = site["client"]
    wrong_password = login(site, password="khong-phai-mat-khau")
    wrong_code = client.post("/api/auth/login", json={"username": "han", "password": PASSWORD, "code": "000000"})
    nobody = client.post("/api/auth/login", json={"username": "nobody", "password": PASSWORD, "code": "000000"})
    assert {wrong_password.status_code, wrong_code.status_code, nobody.status_code} == {401}
    assert wrong_password.json() == wrong_code.json() == nobody.json()     # nothing tells which part was wrong
    ok = login(site)
    assert ok.status_code == 200 and ok.json()["username"] == "han"
    cookie = ok.headers["set-cookie"]
    assert cookie.startswith("__Host-kite=") and "HttpOnly" in cookie and "Secure" in cookie
    assert "SameSite=strict" in cookie and "Path=/" in cookie and "Domain" not in cookie
    assert client.get("/api/auth/me").json()["username"] == "han"
    replay = login(site, client=TestClient(client.app, base_url="https://testserver"))
    assert replay.status_code == 401                                        # that code was used
    actions = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("login", True) in actions and ("login", False) in actions


def test_five_wrong_tries_lock_the_account_and_twenty_block_the_address(site):
    for _ in range(5):
        assert login(site, password="sai-mat-khau-roi").status_code == 401
    locked = login(site)
    assert locked.status_code == 429 and "khóa" in locked.json()["error"]
    site["clock"]["now"] += 901
    assert login(site).status_code == 200                                   # unlocked after 15 minutes
    site["clock"]["now"] += 60
    for _ in range(20):
        site["client"].post("/api/auth/login", json={"username": "ai-do", "password": "x", "code": "1"})
    assert login(site, offset=0).status_code == 429


def test_writes_need_the_csrf_token_and_a_same_site_origin(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/workers/kaggle-han/stop").status_code == 403
    assert client.post("/api/workers/kaggle-han/stop", headers={"X-CSRF-Token": "x"}).status_code == 403
    assert client.post("/api/workers/kaggle-han/stop",
                       headers={**headers, "Origin": "https://evil.example"}).status_code == 403
    ok = client.post("/api/workers/kaggle-han/stop", headers={**headers, "Origin": "https://testserver"})
    assert ok.status_code == 200 and site["gateway"].calls[-1][1] == "/kite/stop"


def test_sessions_end_after_12_idle_hours_or_7_days_and_on_logout(site):
    headers = signed_in(site)
    client = site["client"]
    site["clock"]["now"] += 11 * 3600
    assert client.get("/api/auth/me").status_code == 200
    site["clock"]["now"] += 12 * 3600 + 1
    assert client.get("/api/auth/me").status_code == 401
    headers = signed_in(site)
    for _ in range(7):
        site["clock"]["now"] += 86400
        client.get("/api/auth/me")
    assert client.get("/api/auth/me").status_code == 401
    headers = signed_in(site)
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/auth/me").status_code == 401


def test_changing_the_password_needs_both_factors_and_signs_other_browsers_out(site):
    headers = signed_in(site)
    other = TestClient(site["client"].app, base_url="https://testserver")
    site["clock"]["now"] += 30
    assert login(site, client=other).status_code == 200
    site["clock"]["now"] += 30
    bad = site["client"].post("/api/auth/password", headers=headers,
                              json={"current": "sai", "new": "mat-khau-moi-rat-dai", "code": code(site["clock"])})
    assert bad.status_code == 403
    weak = site["client"].post("/api/auth/password", headers=headers,
                               json={"current": PASSWORD, "new": "ngan", "code": code(site["clock"])})
    assert weak.status_code == 400
    site["clock"]["now"] += 30
    ok = site["client"].post("/api/auth/password", headers=headers,
                             json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": code(site["clock"])})
    assert ok.status_code == 200 and ok.json()["other_sessions_closed"] == 1
    assert other.get("/api/auth/me").status_code == 401 and site["client"].get("/api/auth/me").status_code == 200
    site["clock"]["now"] += 30
    assert login(site, client=other, password="mat-khau-moi-rat-dai").status_code == 200


def test_a_new_2fa_key_counts_only_after_its_first_code(site):
    headers = signed_in(site)
    site["clock"]["now"] += 30
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                                json={"password": PASSWORD, "code": code(site["clock"])})
    new_secret = begin.json()["secret"]
    assert begin.status_code == 200 and new_secret != SECRET
    assert site["client"].post("/api/auth/totp/confirm", headers=headers, json={"code": "000000"}).status_code == 400
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                  json={"code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirm.status_code == 200
    assert site["ctx"].sealer.unseal(site["store"].user_by_name("han").totp_secret) == new_secret


def test_answers_carry_strict_headers_and_there_is_no_api_explorer(site):
    page = site["client"].get("/")
    assert page.status_code == 200 and "Đăng nhập" in page.text and "<script src=\"/kite-mini.js\">" in page.text
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-eval" not in csp
    assert page.headers["x-frame-options"] == "DENY" and page.headers["x-content-type-options"] == "nosniff"
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert "swagger" not in site["client"].get(path).text.lower()
    assert site["client"].get("/api/nothing").status_code == 401             # unknown API routes are closed too
    signed_in(site)
    assert site["client"].get("/api/nothing").status_code == 404


# ---------------------------------------------------------------- workers
def test_the_worker_list_merges_config_gateway_and_spend(site):
    signed_in(site)
    (site["path"] / "journal").mkdir()
    (site["path"] / "journal" / "spend.jsonl").write_text(json.dumps(
        {"ts": NOW, "at": "2026-11-23T10:00:00", "worker": "kaggle-han", "usd": 0.5}) + "\n")
    rows = site["client"].get("/api/workers").json()["workers"]
    assert rows[0]["id"] == "kaggle-han" and rows[0]["type"] == "kaggle" and rows[0]["alive"] and rows[0]["busy"]
    assert rows[0]["kaggle"]["kernel"] == "hanle/kite-worker" and rows[0]["kaggle"]["auto_click"] is False
    overview = site["client"].get("/api/overview").json()
    assert overview["queued_jobs"] == 2 and overview["tasks"]["counts"] == {"LEASED": 1, "COMPLETED": 1}
    site["gateway"].down = True
    assert site["client"].get("/api/workers").json()["gateway_up"] is False


def test_task_activity_includes_running_tasks(tmp_path):
    """A RUNNING row counts as running for the Overview's activity feed.

    RUNNING is not a store state (the store only writes QUEUED -> LEASED ->
    COMPLETED/FAILED/CANCELLED) but a seeded/demo row may carry it (workflow
    state written by hand); the feed must show it with its worker and step,
    like QUEUED/LEASED, and still skip finished tasks.
    """
    from types import SimpleNamespace

    from poc.kaggle_worker.backend import task_slug
    from poc.kaggle_worker.web.app import task_activity

    ctx = SimpleNamespace(state_dir=tmp_path)
    running_id = "task-20251126-050012-8823"
    trace_dir = tmp_path / "tasks" / task_slug(running_id)
    trace_dir.mkdir(parents=True)
    (trace_dir / "trace.jsonl").write_text(
        json.dumps({"event": "run_start", "worker": "deepseek-main", "ts": NOW}) + "\n"
        + json.dumps({"event": "step_start", "step": "setup/agent", "ts": NOW + 10}) + "\n")
    tasks = [{"task_id": running_id, "state": "RUNNING", "goal": "sửa giỏ hàng"},
             {"task_id": "task-leased", "state": "LEASED", "goal": "việc đang chạy"},
             {"task_id": "task-queued", "state": "QUEUED", "goal": "việc đang chờ"},
             {"task_id": "task-done", "state": "COMPLETED", "goal": "việc xong"}]
    out = task_activity(ctx, tasks)
    assert [entry["task_id"] for entry in out] == [running_id, "task-leased", "task-queued"]
    running = out[0]
    assert running["state"] == "RUNNING" and running["worker"] == "deepseek-main"
    assert running["step"] == "setup/agent" and running["goal"] == "sửa giỏ hàng"


def test_adding_an_api_worker_keeps_its_key_in_a_private_file_and_out_of_answers(site):
    headers = signed_in(site)
    client = site["client"]
    bad = client.post("/api/workers", headers=headers, json={"type": "openai", "id": "Bad Id", "models": ["gpt"],
                                                             "api_key": "sk-never-written"})
    assert bad.status_code == 400 and not list((site["path"] / "secrets").glob("api_key_*"))
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "openrouter", "base_url": "https://openrouter.ai/api/v1",
        "models": ["gpt=openai/gpt-5-mini"], "api_key": "sk-very-secret", "price_in": 0.25, "price_out": 2,
        "price_cached": 0.025, "daily_cap": 1})
    assert added.status_code == 200 and added.json()["restart_needed"]
    key = site["path"] / "secrets" / "api_key_openrouter"
    from poc.kaggle_worker.web import workers as wk

    raw_key = key.read_text()
    assert raw_key.startswith(wk.SEALED_PREFIX) and "sk-very-secret" not in raw_key   # sealed at rest
    assert wk.read_secret(key, site["ctx"].sealer) == "sk-very-secret"
    assert key.stat().st_mode & 0o777 == 0o600
    raw = json.loads(site["config"].read_text())
    relay = raw["providers"][-1]["relay"]
    assert relay["upstream"] == {"gpt": "openai/gpt-5-mini"} and relay["caps"] == {"daily_usd": 1}
    assert relay["price"] == {"input": 0.25, "output": 2.0, "cached": 0.025}
    rows = client.get("/api/workers").json()["workers"]
    assert any(r["id"] == "openrouter" and r["type"] == "openai" for r in rows)
    edited = client.patch("/api/workers/openrouter", headers=headers, json={"daily_cap": 3, "api_key": "sk-new",
                                                                             "price_cached": None})
    assert edited.status_code == 200 and wk.read_secret(key, site["ctx"].sealer) == "sk-new"
    assert "cached" not in json.loads(site["config"].read_text())["providers"][-1]["relay"]["price"]
    assert client.patch("/api/workers/openrouter", headers=headers, json={"owner": "x"}).status_code == 400
    removed = client.delete("/api/workers/openrouter", headers=headers)
    assert removed.status_code == 200 and not key.exists()
    everything = json.dumps(site["store"].audit_rows()) + json.dumps([added.json(), edited.json(), removed.json()])
    assert "sk-very-secret" not in everything and "sk-new" not in everything
    assert [r["action"] for r in site["store"].audit_rows()][:4] == ["worker_remove", "worker_update",
                                                                    "worker_add", "worker_add"]


def test_unknown_worker_patch_and_delete_are_404_not_400(site):
    """Lane E9: PATCH/DELETE /api/workers/{id la} -> 404, nhu start/stop (worker_kind)
    va nhu DELETE /api/repos/{id la}; khong phai 400 cua ConfigError."""
    headers = signed_in(site)
    assert site["client"].patch("/api/workers/worker-khong-ton-tai", headers=headers,
                                json={"daily_cap": 1}).status_code == 404
    assert site["client"].delete("/api/workers/worker-khong-ton-tai", headers=headers).status_code == 404
    # Truong khong sua duoc tren worker CO that van 400 (khong bi doi thanh 404).
    assert site["client"].patch("/api/workers/kaggle-han", headers=headers,
                                json={"owner": "x"}).status_code == 400


def test_a_new_kaggle_worker_gets_a_token_to_paste_into_kaggle_secrets(site):
    headers = signed_in(site)
    added = site["client"].post("/api/workers", headers=headers, json={
        "type": "kaggle", "id": "kaggle-an", "owner": "an", "kernel": "an/kite-worker",
        "kaggle_api_token": "KGAT_an", "via": "browser"})
    assert added.status_code == 200, added.text
    token = added.json()["worker_token"]
    from poc.kaggle_worker.web import workers as wk

    token_file = site["path"] / "secrets" / "worker_token_kaggle-an"
    assert token not in token_file.read_text()                       # sealed at rest, like every web-written key
    assert wk.read_secret(token_file, site["ctx"].sealer) == token
    provider = json.loads(site["config"].read_text())["providers"][-1]
    assert provider["launch"] == {"kernel": "an/kite-worker", "idle_minutes": 30, "token": "per-launch",
                                  "via": "browser"}
    assert provider["model"] == "qwen3.6"                                    # copied from the existing worker
    assert token not in json.dumps(site["store"].audit_rows())


def test_start_and_stop_go_to_the_gateway_by_kind(site):
    headers = signed_in(site)
    client = site["client"]
    client.post("/api/workers", headers=headers, json={"type": "openai", "id": "groq", "models": ["llama"],
                                                       "base_url": "https://api.groq.com/openai/v1", "api_key": "k"})
    client.post("/api/workers/groq/stop", headers=headers)
    client.post("/api/workers/groq/start", headers=headers)
    client.post("/api/workers/kaggle-han/start", headers=headers, json={"model": "qwen3.6"})
    client.post("/api/workers/kaggle-han/auto", headers=headers, json={"on": False})
    calls = [(path, body) for _m, path, body in site["gateway"].calls]
    assert ("/kite/switch", {"worker": "groq", "on": False}) in calls
    assert ("/kite/switch", {"worker": "groq", "on": True}) in calls
    assert ("/kite/wake", {"worker": "kaggle-han", "model": "qwen3.6", "reason": "web", "force": False}) in calls
    assert ("/kite/switch", {"worker": "kaggle-han", "auto": False}) in calls
    assert client.post("/api/workers/nobody/start", headers=headers).status_code == 404
    on = client.post("/api/workers/kaggle-han/auto-click", headers=headers, json={"on": True})
    assert on.json()["auto_click"] is True
    assert client.post("/api/workers/groq/auto-click", headers=headers, json={"on": True}).status_code == 400
    assert {"worker_start", "worker_stop", "worker_autostart", "kaggle_auto_click"} <= {
        r["action"] for r in site["store"].audit_rows()}


# ---------------------------------------------------------------- tasks, repos, journal, system
def test_task_routes_call_kite_and_the_sensitive_ones_are_audited(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/tasks").json()["tasks"][0]["task_id"] == "chat-1"
    detail = client.get("/api/tasks/chat-1").json()
    assert detail["status"]["workflow"] == "COMPLETED" and detail["result"]["ready"]
    started = client.post("/api/tasks", headers=headers, json={"repo": "/home/han/app", "goal": "sửa test"})
    assert started.json()["task_id"] == "chat-2"
    client.post("/api/tasks/chat-1/apply", headers=headers, json={"confirmation_code": "ma-ap"})
    client.post("/api/tasks/chat-1/commit", headers=headers,
                json={"message": "Fix the parser", "confirmation_code": "ma-commit"})
    client.post("/api/tasks/chat-1/instruct", headers=headers, json={"text": "thêm test"})
    missing = client.post("/api/tasks/missing/cancel", headers=headers)
    assert missing.status_code == 400 and "missing" in missing.json()["error"]
    assert ("apply_result", "chat-1", "ma-ap") in site["ops"].calls
    assert ("commit_result", "chat-1", "Fix the parser", "ma-commit") in site["ops"].calls
    audited = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("task_start", True) in audited and ("apply_result", True) in audited
    assert ("commit_result", True) in audited and ("cancel_task", False) in audited


def test_apply_and_commit_forward_the_code_and_fail_closed_without_it(site):
    # Endpoint web phải chuyển mã xác nhận xuống ops y nguyên; thiếu mã hoặc mã
    # sai thì vẫn rớt 400 (fail-closed) thay vì áp/commit. Stub bắt chước đúng
    # luật kiểm của KiteOps._check_confirmation: mã rỗng → thiếu mã, mã khác
    # mã đã cấp → không đúng; đường mã thật đã có ở test_mcp_server
    # (owner_code) và test_aicontrol.
    async def checked_apply(task_id="", confirmation_code=""):
        if not confirmation_code:
            raise KiteToolError("thiếu mã xác nhận")
        if confirmation_code != "ma-dung":
            raise KiteToolError("mã xác nhận không đúng")
        site["ops"].calls.append(("apply_result", task_id, confirmation_code))
        return {"task_id": task_id, "applied": True}

    async def checked_commit(task_id, message, confirmation_code=""):
        if not confirmation_code:
            raise KiteToolError("thiếu mã xác nhận")
        if confirmation_code != "ma-dung":
            raise KiteToolError("mã xác nhận không đúng")
        site["ops"].calls.append(("commit_result", task_id, message, confirmation_code))
        return {"task_id": task_id, "committed": True}

    site["ops"].apply_result = checked_apply
    site["ops"].commit_result = checked_commit
    headers = signed_in(site)
    client = site["client"]
    # Không body (đường cũ) và body rỗng đều tới được ops và rớt thiếu mã,
    # không bị 422 chặn trước.
    assert client.post("/api/tasks/chat-1/apply", headers=headers).status_code == 400
    assert "thiếu mã xác nhận" in client.post(
        "/api/tasks/chat-1/apply", headers=headers, json={}).json()["error"]
    assert "không đúng" in client.post(
        "/api/tasks/chat-1/apply", headers=headers, json={"confirmation_code": "ma-sai"}).json()["error"]
    applied = client.post("/api/tasks/chat-1/apply", headers=headers,
                          json={"confirmation_code": "ma-dung"})
    assert applied.status_code == 200 and applied.json()["applied"] is True
    assert ("apply_result", "chat-1", "ma-dung") in site["ops"].calls
    # Commit: thiếu mã rớt, mã sai rớt, mã đúng chạy; message vẫn đi kèm.
    assert "thiếu mã xác nhận" in client.post(
        "/api/tasks/chat-1/commit", headers=headers, json={"message": "Fix"}).json()["error"]
    assert "không đúng" in client.post(
        "/api/tasks/chat-1/commit", headers=headers,
        json={"message": "Fix", "confirmation_code": "ma-sai"}).json()["error"]
    committed = client.post("/api/tasks/chat-1/commit", headers=headers,
                            json={"message": "Fix", "confirmation_code": "ma-dung"})
    assert committed.status_code == 200 and committed.json()["committed"] is True
    assert ("commit_result", "chat-1", "Fix", "ma-dung") in site["ops"].calls


def test_apply_commit_end_to_end_with_real_codes(tmp_path):
    """Hợp nhất web + ops thật: mã do `kite tasks confirm` cấp (issue_code) và mã
    trang web cấp sau mật khẩu + 2FA đi qua endpoint web rồi áp/commit được;
    mã thiếu/sai/dùng lại đều rớt 400.
    Đây là test duy nhất đi hết đường UI → endpoint → _check_confirmation
    với mã thật (test trên chỉ bắt chước luật kiểm bằng stub)."""
    from tests.poc.kaggle_worker.test_mcp_server import FakeClient, finished_task, make_ops, make_repo, owner_code

    repo, head = make_repo(tmp_path)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    client = FakeClient()
    ops = make_ops(tmp_path, client)
    task_id = finished_task(tmp_path, client, ops, repo, head)
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    raw["web"] = {"confirm_codes": True}
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = ops.state_dir / "config.json"          # as on the machine: the state folder holds the config
    config_path.write_text(json.dumps(raw))
    clock = {"now": time.time()}            # the real ops check codes against the real clock
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    live = {"client": TestClient(create_app(ctx), base_url="https://testserver"), "clock": clock}
    headers = signed_in(live)
    web = live["client"]
    apply_url = f"/api/tasks/{task_id}/apply"
    commit_url = f"/api/tasks/{task_id}/commit"
    # Thiếu mã và mã sai đều rớt 400 qua endpoint web với ops thật.
    assert web.post(apply_url, headers=headers).status_code == 400
    wrong = web.post(apply_url, headers=headers, json={"confirmation_code": "sai"})
    assert wrong.status_code == 400 and "không đúng" in wrong.json()["error"]
    # Mã thật cấp bằng issue_code (đúng đường `kite tasks confirm`) thì áp được.
    apply_code = owner_code(ops, "apply", task_id)
    applied = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert applied.status_code == 200 and applied.json()["applied"] is True
    assert (repo / "calc.py").read_text() == "x = 2\n"
    # Mã đã dùng không dùng lại được.
    reused = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert reused.status_code == 400 and "đã được dùng" in reused.json()["error"]
    # Mã commit (khác mã áp), lấy trên web sau mật khẩu + 2FA, thì commit được đúng các file của patch.
    clock["now"] += 30
    minted = web.post(f"/api/tasks/{task_id}/confirm-codes", headers=headers,
                      json={"password": PASSWORD, "code": code(clock)})
    assert minted.status_code == 200, minted.text
    committed = web.post(commit_url, headers=headers,
                         json={"message": "Apply calc fix", "confirmation_code": minted.json()["commit_code"]})
    assert committed.status_code == 200 and committed.json()["committed"] is True
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip() != head


def finished_patch(site, task_id="chat-1"):          # FakeOps resolves every task to chat-1
    from poc.kaggle_worker.backend import task_slug

    root = site["path"] / "tasks" / task_slug(task_id)
    root.mkdir(parents=True)
    (root / "result.patch").write_text("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
                                       "@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    return task_id, root / "result.patch"


def test_the_web_mints_apply_commit_codes_only_when_turned_on_and_behind_both_factors(site, capsys):
    from poc.kaggle_worker import confirm

    headers = signed_in(site)
    client, clock, state = site["client"], site["clock"], site["path"]
    task_id, patch = finished_patch(site)
    url = f"/api/tasks/{task_id}/confirm-codes"
    clock["now"] += 30
    off = client.post(url, headers=headers, json={"password": PASSWORD, "code": code(clock)})
    assert off.status_code == 403 and "web-codes on" in off.json()["error"]
    assert not (state / "confirmations.json").exists()
    assert cli.main(["--config", str(site["config"]), "tasks", "web-codes", "on"]) == 0
    assert json.loads(capsys.readouterr().out)["web_confirm_codes"] == "on"
    assert client.get("/api/settings").json()["confirm_codes_on_web"] is True
    bad = client.post(url, headers=headers, json={"password": PASSWORD, "code": code(clock, 5)})
    assert bad.status_code == 403 and not (state / "confirmations.json").exists()
    ok = client.post(url, headers=headers, json={"password": PASSWORD, "code": code(clock)})
    assert ok.status_code == 200, ok.text
    shown, digest, now = ok.json(), confirm.patch_sha256(patch.read_bytes()), lambda: clock["now"]
    assert shown["patch_sha256"] == digest and shown["files"] == ["calc.py"] and shown["lines"] == "+1/-1"
    confirm.check_code(state, "apply", task_id, digest, shown["apply_code"], clock=now)
    confirm.check_code(state, "commit", task_id, digest, shown["commit_code"], clock=now)
    with pytest.raises(confirm.ConfirmError, match="không khớp"):
        confirm.check_code(state, "commit", task_id, digest, shown["apply_code"], clock=now)
    with pytest.raises(confirm.ConfirmError, match="hết hạn"):
        confirm.check_code(state, "apply", task_id, digest, shown["apply_code"], clock=lambda: clock["now"] + 901)
    # The 2FA code is spent: the same one mints nothing more.
    assert client.post(url, headers=headers, json={"password": PASSWORD, "code": code(clock)}).status_code == 403
    rows = [r for r in site["store"].audit_rows() if r["action"] == "confirm_codes"]
    assert len(rows) == 4 and [r["detail"] for r in rows if r["ok"]] == [{"patch_sha256": digest}]
    audit_text = json.dumps(site["store"].audit_rows())
    assert shown["apply_code"] not in audit_text and shown["commit_code"] not in audit_text
    assert cli.main(["--config", str(site["config"]), "tasks", "web-codes", "off"]) == 0
    clock["now"] += 30
    assert client.post(url, headers=headers, json={"password": PASSWORD, "code": code(clock)}).status_code == 403


def test_wrong_guesses_for_the_web_codes_lock_the_account(site):
    headers = signed_in(site)
    task_id, _patch = finished_patch(site)
    assert cli.main(["--config", str(site["config"]), "tasks", "web-codes", "on"]) == 0
    url = f"/api/tasks/{task_id}/confirm-codes"
    for _ in range(5):
        site["clock"]["now"] += 30
        assert site["client"].post(url, headers=headers,
                                   json={"password": "sai-mat-khau", "code": code(site["clock"])}).status_code == 403
    site["clock"]["now"] += 30
    assert site["client"].post(url, headers=headers,
                               json={"password": PASSWORD, "code": code(site["clock"])}).status_code == 429
    assert not (site["path"] / "confirmations.json").exists()


def test_task_detail_returns_trace_and_persistent_apply_error(site):
    headers = signed_in(site)
    detail = site["client"].get("/api/tasks/chat-1", headers=headers).json()
    assert detail["environment_id"] == "env-1" and detail["chat_session_id"] == "sess-1"
    assert detail["last_apply_error"] == {"code": "apply_conflict", "head": "abc1234",
                                          "failed_files": ["a.py"], "at": NOW, "task_id": "chat-1"}


def test_task_detail_parses_the_stored_apply_error_string(site):
    # Regression (F1): the scheduler store keeps last_apply_error as a JSON string;
    # the detail endpoint used to hand that raw string over, so the front end's
    # `.code === 'apply_conflict'` gate never matched and the rerun button never showed.
    # The previous test stayed green because FakeOps has no scheduler store, so the
    # row overwrite never ran there.
    db_path = site["path"] / "scheduler.sqlite3"
    store = SQLiteSchedulerStore(db_path)
    store.enqueue(ScheduledTask(task_id="chat-1", role="coding", model_id=None, repo_head="abc1234",
                                branch="main", payload_json='{"goal": "sửa lỗi"}',
                                estimated_gpu_seconds=1, priority=0, created_at=NOW,
                                chat_session_id="sess-1", environment_id="env-1",
                                main_repo="/home/han/app"))
    store.set_last_apply_error("chat-1", {"code": "apply_conflict", "head": "abc1234",
                                          "failed_files": ["a.py"], "at": NOW, "task_id": "chat-1"})
    store.close()
    site["ops"]._store = lambda: SQLiteSchedulerStore(db_path)
    headers = signed_in(site)
    detail = site["client"].get("/api/tasks/chat-1", headers=headers).json()
    assert detail["last_apply_error"] == {"code": "apply_conflict", "head": "abc1234",
                                          "failed_files": ["a.py"], "at": NOW, "task_id": "chat-1"}
    assert detail["environment_id"] == "env-1" and detail["chat_session_id"] == "sess-1"
    # A corrupt stored string degrades to None instead of leaking raw text to the UI.
    con = sqlite3.connect(db_path)
    con.execute("UPDATE tasks SET last_apply_error=? WHERE task_id=?", ("not-json{", "chat-1"))
    con.commit()
    con.close()
    assert site["client"].get("/api/tasks/chat-1", headers=headers).json()["last_apply_error"] is None


def test_rerun_returns_the_new_task_id_and_is_audited(site):
    headers = signed_in(site)
    client = site["client"]
    rerun = client.post("/api/tasks/chat-1/rerun", headers=headers)
    assert rerun.json() == {"task_id": "chat-9"}
    assert ("rerun_task", "chat-1") in site["ops"].calls
    audited = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("rerun_task", True) in audited
    missing = client.post("/api/tasks/missing/rerun", headers=headers)
    assert missing.status_code == 400 and "missing" in missing.json()["error"]
    assert ("rerun_task", False) in [(r["action"], r["ok"]) for r in site["store"].audit_rows()]


def test_rerun_tolerates_the_fallback_shape(site):
    # _continue_patch lỗi thì rerun_task (worker (a)) tự rơi về task mới từ đầu; endpoint
    # chỉ cần trả task_id mới, không quan tâm task mới có phải bản tiếp nối hay không.
    async def fallback(task_id=""):
        return {"task_id": "chat-10", "fallback": True,
                "note": "Lưu ý: patch cũ không gộp được lên HEAD mới nên chạy lại từ đầu."}

    site["ops"].rerun_task = fallback
    headers = signed_in(site)
    assert site["client"].post("/api/tasks/chat-1/rerun", headers=headers).json() == {"task_id": "chat-10"}


def test_dismiss_apply_error_calls_ops_and_is_audited(site):
    headers = signed_in(site)
    client = site["client"]
    dismissed = client.post("/api/tasks/chat-1/apply-error/dismiss", headers=headers)
    assert dismissed.json() == {"ok": True, "task_id": "chat-1"}
    assert ("dismiss_apply_error", "chat-1") in site["ops"].calls
    audited = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("dismiss_apply_error", True) in audited
    missing = client.post("/api/tasks/missing/apply-error/dismiss", headers=headers)
    assert missing.status_code == 400 and "missing" in missing.json()["error"]


def test_structured_tool_error_carries_code_head_and_failed_files(site):
    # ApplyConflictError (worker (a)) mang 3 thuộc tính cấu trúc; lỗi thường thì không.
    async def conflict(task_id="", confirmation_code=""):
        err = KiteToolError("patch không áp được (repo đã đổi so với lúc chạy task?)")
        err.code = "apply_conflict"
        err.head = "abc1234"
        err.failed_files = ["a.py", "b/c.py"]
        raise err

    site["ops"].apply_result = conflict
    headers = signed_in(site)
    response = site["client"].post("/api/tasks/chat-1/apply", headers=headers)
    assert response.status_code == 400
    assert response.json() == {"error": "patch không áp được (repo đã đổi so với lúc chạy task?)",
                               "code": "apply_conflict", "head": "abc1234",
                               "failed_files": ["a.py", "b/c.py"]}
    plain = site["client"].post("/api/tasks/missing/cancel", headers=headers)
    assert plain.status_code == 400 and set(plain.json()) == {"error"}


def test_repos_must_be_git_repositories_inside_the_allowed_folders(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/repos", headers=headers,
                       json={"name": "x", "path": "/outside/x"}).status_code == 400
    assert client.post("/api/repos", headers=headers, json={"name": "bad name", "path": "/home/han/a"}).status_code == 400
    added = client.post("/api/repos", headers=headers, json={"name": "app", "path": "/home/han/app",
                                                             "url": "https://github.com/han/app"})
    assert added.status_code == 200
    listed = client.get("/api/repos").json()
    assert listed["repos"][0]["name"] == "app" and listed["memory"]["chat"]
    assert client.delete(f"/api/repos/{added.json()['id']}", headers=headers).status_code == 200


def test_journal_routes_read_the_journal_files(site):
    signed_in(site)
    journal = site["path"] / "journal"
    journal.mkdir()
    lines = [{"ts": NOW - 100, "at": "2026-11-23T10:00:00", "tag": "chat", "outcome": "ok", "run_s": 3,
              "prompt_tokens": 100, "completion_tokens": 20, "worker": "kaggle-han", "model": "qwen3.6"},
             {"ts": NOW - 50, "at": "2026-11-23T10:01:00", "tag": "chat-1", "outcome": "error", "run_s": 1,
              "worker": "kaggle-han", "model": "qwen3.6"}]
    (journal / "gateway.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))
    events = site["client"].get("/api/journal/events?file=gateway&limit=10").json()["records"]
    assert [e["outcome"] for e in events] == ["error", "ok"]                # newest first
    assert site["client"].get("/api/journal/events?file=gateway&tag=chat-1").json()["records"][0]["tag"] == "chat-1"
    assert site["client"].get("/api/journal/events?file=secrets").status_code == 400
    day = site["client"].get("/api/journal/daily?days=7").json()["days"][0]
    assert day == {"day": "2026-11-23", "requests": 2, "errors": 1, "prompt_tokens": 100, "completion_tokens": 20,
                   "gpu_seconds": 4.0, "tasks": 0, "tasks_ok": 0, "usd": 0.0}
    assert "gateway" in site["client"].get("/api/journal/summary?days=7").json()


def test_system_routes_restart_only_kite_services_and_not_under_a_running_task(site):
    headers = signed_in(site)
    client = site["client"]
    restarted = []

    async def restart(services):
        restarted.append(services)
        return {"ok": True}

    site["ctx"].restart = restart
    assert client.post("/api/system/restart", headers=headers, json={"services": ["sshd"]}).status_code == 400
    busy = client.post("/api/system/restart", headers=headers, json={"services": ["kite-gateway"]})
    assert busy.status_code == 409 and "chat-1" in busy.json()["error"]
    forced = client.post("/api/system/restart", headers=headers, json={"services": ["kite-gateway"], "force": True})
    assert forced.json()["ok"] and restarted == [["kite-gateway"]]
    assert client.post("/api/system/update", headers=headers).json()["started"]
    assert client.get("/api/system/doctor").json()["status"] == "ok"
    assert client.post("/api/bench/run", headers=headers, json={"label": "v7"}).json()["started"]
    rows = client.get("/api/audit").json()["rows"]
    assert {"restart", "update", "bench_start"} <= {r["action"] for r in rows}


def test_system_restart_passes_a_failed_run_through_instead_of_pretending_success(site):
    """A restart runner that fails (e.g. a missing systemd unit) is reported as HTTP 200
    with ok:false + the runner's error — the UI shows that error instead of a success
    toast, so the endpoint must keep passing the report through verbatim."""
    headers = signed_in(site)

    async def restart(services):
        return {"ok": False, "services": services,
                "error": "Failed to restart kite-gateway.service: Unit kite-gateway.service not found."}

    site["ctx"].restart = restart
    res = site["client"].post("/api/system/restart", headers=headers,
                              json={"services": ["kite-gateway"], "force": True})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is False
    assert body["services"] == ["kite-gateway"]
    assert "not found" in body["error"]


# ---------------------------------------------------------------- live events and the chat proxy
def test_the_event_feed_needs_a_session_and_a_same_site_origin(site):
    signed_in(site)
    client = site["client"]
    cookie = f"__Host-kite={client.cookies.get('__Host-kite')}"
    with pytest.raises(Exception):
        with client.websocket_connect("/api/ws", headers={"origin": "https://evil.example", "cookie": cookie}) as ws:
            ws.receive_json()
    journal = site["path"] / "journal"
    journal.mkdir()
    (journal / "launches.jsonl").write_text("")
    from poc.kaggle_worker.backend import task_slug

    trace = site["path"] / "tasks" / task_slug("chat-1")
    trace.mkdir(parents=True)
    (trace / "trace.jsonl").write_text(json.dumps({"ts": NOW, "event": "step_start", "step": "test"}) + "\n")
    # The test client opens ws:// and so leaves the Secure cookie out; a browser on https (wss) sends it.
    cookie = f"__Host-kite={client.cookies.get('__Host-kite')}"
    with client.websocket_connect("/api/ws", headers={"origin": "https://testserver", "cookie": cookie}) as ws:
        first = ws.receive_json()
        assert first["t"] == "status" and first["gateway_up"]
        tasks = ws.receive_json()
        assert tasks["t"] == "tasks" and tasks["tasks"][0]["step"] == "test" and tasks["tasks"][0]["state"] == "LEASED"
        with (journal / "launches.jsonl").open("a") as stream:
            stream.write(json.dumps({"event": "alive", "worker": "kaggle-han"}) + "\n")
        ws.send_text("ping")
        event = ws.receive_json()
        assert event == {"t": "event", "file": "launches", "record": {"event": "alive", "worker": "kaggle-han"}}


class OpenCodeStub(BaseHTTPRequestHandler):
    """OpenCode 2's server, as far as the Chat tab uses it."""
    seen: list = []

    def _answer(self, status, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        self.seen.append((self.command, self.path, self.headers.get("Authorization"), body))
        return body

    def do_GET(self):
        self._record()
        if self.path == "/api/info":
            return self._answer(200, {"version": "2.4.0", "urls": ["http://127.0.0.1"]})
        self._answer(200, {"data": [{"id": "ses_1", "time": {"created": 1, "updated": 5, "busy": 5, "idle": 4}},
                                    {"id": "ses_0", "time": {"created": 1, "updated": 3, "busy": 2, "idle": 3}},
                                    {"id": "ses_9", "parentID": "ses_1", "time": {"created": 1, "updated": 5, "busy": 5}}]})

    def do_POST(self):
        body = self._record()
        self._answer(200, {"data": {"id": "ses_2", "echo": json.loads(body or "{}")}})

    def do_PATCH(self):
        self.do_POST()

    def do_DELETE(self):
        self._record()
        self._answer(204)

    def log_message(self, *args):
        pass


@pytest.fixture
def opencode(site, tmp_path):
    OpenCodeStub.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenCodeStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    chat = tmp_path / "kite-chat"
    chat.mkdir()
    (chat / "opencode.json").write_text("{}")
    site["ctx"].chat_dir = chat
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{server.server_port}", "oc-pass")
    yield {"seen": OpenCodeStub.seen, "chat": chat}
    server.shutdown()


def test_the_chat_goes_to_the_opencode_server_behind_the_session(site, opencode):
    client = site["client"]
    assert client.get("/api/opencode/api/session").status_code == 401           # no session: nothing reaches it
    headers = signed_in(site)
    listed = client.get("/api/opencode/api/session?directory=/home/han&limit=5")
    assert listed.status_code == 200 and [item["id"] for item in listed.json()["data"]] == ["ses_1", "ses_0", "ses_9"]
    assert client.post("/api/opencode/api/session/ses_1/prompt", json={"text": "x"}).status_code == 403   # no CSRF
    sent = client.post("/api/opencode/api/session/ses_1/prompt", headers=headers, json={"text": "chào"})
    assert sent.status_code == 200
    method, path, authorization, body = opencode["seen"][0]
    assert path in ("/api/session?directory=%2Fhome%2Fhan&limit=5", "/api/session?directory=/home/han&limit=5")
    assert authorization.startswith("Basic ")
    assert opencode["seen"][1][:2] == ("POST", "/api/session/ses_1/prompt") and json.loads(opencode["seen"][1][3]) == {"text": "chào"}
    assert any(r["action"] == "chat_message" for r in site["store"].audit_rows())
    info = client.get("/api/chat/info").json()
    assert info["ready"] and info["opencode"] == {"reachable": True, "version": "2.4.0", "error": None}
    assert info["busy"] == 1                       # ses_1 works now; ses_0 is idle; ses_9 is a sub-agent
    # Việc 8: /api/info and /api/session are fetched concurrently, so their
    # arrival order at the server is not fixed — both must be the last two.
    last_two = [seen[1] for seen in opencode["seen"][-2:]]
    assert any(p.startswith("/api/session?directory=") for p in last_two)
    assert any(p == "/api/info" for p in last_two)


def test_the_web_reaches_only_the_chat_routes_of_opencode_and_only_with_chat_fields(site, opencode):
    client, headers = site["client"], signed_in(site)
    # Its shell, terminal, files, credentials and session moves are not the Chat tab's.
    for method, path in (("POST", "api/session/ses_1/shell"), ("GET", "api/pty"), ("POST", "api/pty"),
                         ("GET", "api/fs/read/etc/passwd"), ("POST", "api/experimental/fs/write"),
                         ("GET", "api/credential"), ("POST", "api/session/ses_1/move"), ("GET", "doc"),
                         ("GET", "session"), ("POST", "api/session/ses_1/prompt_async")):
        assert client.request(method, f"/api/opencode/{path}", headers=headers, json={}).status_code == 403, path
    # A prompt is text: no host files attached, no permission rules slipped in.
    assert client.post("/api/opencode/api/session/ses_1/prompt", headers=headers,
                       json={"text": "x", "files": [{"path": "/etc/shadow"}]}).status_code == 400
    assert client.post("/api/opencode/api/session", headers=headers,
                       json={"permissions": [{"action": "*", "effect": "allow"}]}).status_code == 400
    assert client.patch("/api/opencode/api/session/ses_1", headers=headers,
                        json={"permissions": []}).status_code == 400
    # "Always allow" outlives the chat folder's rules: once or reject only.
    assert client.post("/api/opencode/api/session/ses_1/permission/per_1/reply", headers=headers,
                       json={"decision": "always"}).status_code == 400
    assert client.post("/api/opencode/api/session/ses_1/permission/per_1/reply", headers=headers,
                       json={"decision": "once"}).status_code == 200
    assert not any("shell" in s[1] or "pty" in s[1] or "/fs/" in s[1] for s in opencode["seen"])
    # A new session is always in Kite's chat folder, whatever the browser says.
    made = client.post("/api/opencode/api/session", headers=headers, json={})
    assert made.json()["data"]["echo"] == {"location": {"directory": str(opencode["chat"])}}
    renamed = client.patch("/api/opencode/api/session/ses_1", headers=headers, json={"title": "Sửa parser"})
    assert renamed.json()["data"]["echo"] == {"title": "Sửa parser"}
    assert client.delete("/api/opencode/api/session/ses_1", headers=headers).status_code == 204
    assert client.post("/api/opencode/api/session/ses_1/interrupt", headers=headers).status_code == 200
    answered = client.post("/api/opencode/api/session/ses_1/form/frm_1/reply", headers=headers,
                           json={"answer": {"q0": "kite"}})
    assert answered.json()["data"]["echo"] == {"answer": {"q0": "kite"}}
    # V1-3: thư mục chat legacy mất file nhưng config vẫn có worker phục vụ
    # model thì tạo session tự dựng lại file (không còn 409 "chạy kite chat
    # setup"); 409 chỉ còn khi không có worker nào phục vụ model — xem
    # test_chat_ready.py.
    (opencode["chat"] / "opencode.json").unlink()
    healed = client.post("/api/opencode/api/session", headers=headers, json={})
    assert healed.status_code == 200, healed.text
    assert (opencode["chat"] / "opencode.json").is_file()


def test_the_opencode_service_is_found_where_opencode_2_writes_it(tmp_path):
    from poc.kaggle_worker.web.app import find_opencode

    home = tmp_path
    assert find_opencode(home, "http://127.0.0.1:4096", "from-secret") == ("http://127.0.0.1:4096", "from-secret")
    state = home / ".local" / "state" / "opencode"
    state.mkdir(parents=True)
    (state / "service.json").write_text(json.dumps({"url": "http://127.0.0.1:49374", "password": "p1"}))
    assert find_opencode(home, "http://127.0.0.1:4096", None) == ("http://127.0.0.1:49374", "p1")
    (state / "service.json").write_text(json.dumps({"url": "http://127.0.0.1:49374/"}))
    config = home / ".config" / "opencode"
    config.mkdir(parents=True)
    (config / "service.json").write_text(json.dumps({"password": "p2"}))
    assert find_opencode(home, "http://127.0.0.1:4096", None) == ("http://127.0.0.1:49374", "p2")
    # Only a loopback address: a file pointing elsewhere is not followed.
    (state / "service.json").write_text(json.dumps({"url": "http://10.0.0.9:49374", "password": "p1"}))
    assert find_opencode(home, "http://127.0.0.1:4096", "s") == ("http://127.0.0.1:4096", "s")
    (state / "service.json").write_text("not json")
    assert find_opencode(home, "http://127.0.0.1:4096", "s") == ("http://127.0.0.1:4096", "s")


def test_the_built_page_is_served_with_cache_rules_and_a_fallback_for_every_tab(site, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "assets" / "index-abc.js").write_text("console.log(1)")
    (dist / ".kite-source").write_text("hash")
    client = site["client"]
    assert "Kite" in client.get("/").text                     # not built yet: the small login page
    site["ctx"].dist = dist
    page = client.get("/chat/ses_1")
    assert page.status_code == 200 and "id=root" in page.text and page.headers["cache-control"] == "no-cache"
    assert "script-src 'self'" in page.headers["content-security-policy"]
    asset = client.get("/assets/index-abc.js")
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert client.get("/assets/missing.js").status_code == 404
    assert "id=root" in client.get("/.kite-source").text      # dot files are never served
    assert client.get("/../config.json").status_code in (200, 404) and "providers" not in client.get("/../config.json").text


def test_large_assets_and_json_are_gzipped_but_the_opencode_proxy_is_not(site, tmp_path):
    """Việc 8: the 1.18MB JS bundle went over the wire raw. Big text assets
    are served precompressed (once, cached), big JSON bodies are gzipped by
    the middleware, and the OpenCode proxy path is never compressed."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    bundle = ("console.log('kite');\n" * 400).encode()          # ~9KB, compressible
    (dist / "assets" / "index-big.js").write_bytes(bundle)
    (dist / "assets" / "index-small.js").write_text("console.log(1)")
    site["ctx"].dist = dist
    client = site["client"]
    asset = client.get("/assets/index-big.js", headers={"Accept-Encoding": "gzip"})
    assert asset.status_code == 200
    assert asset.headers.get("content-encoding") == "gzip"
    assert "accept-encoding" in asset.headers.get("vary", "").lower()
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert asset.content == bundle                              # httpx decoded the gzip body
    plain = client.get("/assets/index-big.js", headers={"Accept-Encoding": "identity"})
    assert plain.headers.get("content-encoding") is None and plain.content == bundle
    small = client.get("/assets/index-small.js", headers={"Accept-Encoding": "gzip"})
    assert small.headers.get("content-encoding") is None        # under the 1024-byte floor

    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from poc.kaggle_worker.web.app import _GZipMiddleware

    probe = FastAPI()
    probe.add_middleware(_GZipMiddleware, minimum_size=1024, compresslevel=6)

    @probe.get("/api/big")
    async def big():
        return JSONResponse({"rows": ["x" * 40] * 100})

    @probe.get("/api/opencode/big")
    async def proxied():
        return JSONResponse({"rows": ["x" * 40] * 100})

    with TestClient(probe) as probe_client:
        body = probe_client.get("/api/big", headers={"Accept-Encoding": "gzip"})
        assert body.headers.get("content-encoding") == "gzip"
        assert body.json() == {"rows": ["x" * 40] * 100}
        proxied_body = probe_client.get("/api/opencode/big", headers={"Accept-Encoding": "gzip"})
        assert proxied_body.headers.get("content-encoding") is None


# ---------------------------------------------------------------- kite web admin
def test_kite_web_admin_creates_the_account_once_with_a_confirmed_2fa(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    monkeypatch.setattr(sec, "new_totp_secret", lambda: SECRET)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": PASSWORD)
    monkeypatch.setattr("builtins.input", lambda prompt="": sec.totp_now(SECRET))
    assert cli.main(["--config", str(path), "web", "admin", "--username", "han"]) == 0
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")))
    user = store.user_by_name("han")
    assert user is not None and sec.verify_password(user.password_hash, PASSWORD)
    assert SECRET in capsys.readouterr().err                                  # shown once, on this machine
    assert cli.main(["--config", str(path), "web", "admin"]) != 0              # a second account: refused
    monkeypatch.setattr("builtins.input", lambda prompt="": "000000")
    assert cli.main(["--config", str(path), "web", "admin", "--reset"]) != 0   # wrong code: nothing changes
    assert store.user_by_name("han").password_hash == user.password_hash


# ---------------------------------------------------------------- the same tables on Postgres
@pytest.mark.skipif(not (shutil.which("initdb") or Path("/usr/lib/postgresql/16/bin/initdb").exists()),
                    reason="no Postgres binaries on this machine")
def test_the_tables_work_on_postgres(tmp_path):
    pytest.importorskip("psycopg")
    bin_dir = Path(shutil.which("initdb")).parent if shutil.which("initdb") else Path("/usr/lib/postgresql/16/bin")
    data, sock = tmp_path / "pg", tmp_path / "sock"
    sock.mkdir()
    user = {} if os.geteuid() else {"user": "nobody"}
    if user:
        pytest.skip("initdb refuses to run as root")
    subprocess.run([str(bin_dir / "initdb"), "-D", str(data), "-U", "kite", "--auth=trust"], check=True,
                   capture_output=True)
    port = 55432
    # -l: the server writes its log to a file. Without it the server keeps pg_ctl's stdout open and the
    # captured run waits for that pipe forever (a hang wherever Postgres binaries exist, e.g. CI runners).
    subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-l", str(tmp_path / "pg.log"),
                    "-o", f"-p {port} -k {sock} -c listen_addresses=''", "-w", "start"],
                   check=True, capture_output=True, timeout=120)
    try:
        subprocess.run([str(bin_dir / "createdb"), "-h", str(sock), "-p", str(port), "-U", "kite", "kite_web"],
                       check=True, capture_output=True)
        store = Store(connect(f"postgresql+psycopg://kite@/kite_web?host={sock}&port={port}"))
        assert store.migrate() == SCHEMA_VERSION and store.migrate() == SCHEMA_VERSION   # twice: idempotent
        uid = store.create_user("han", "h", "s")
        store.add_session("sid", uid, "csrf", "1.2.3.4", "ua")
        store.attempt("1.2.3.4", "han", False)
        store.audit("han", "1.2.3.4", "login", "han", True, {"x": 1})
        store.set_setting("theme", {"dark": True})
        store.set_setting("theme", {"dark": False})
        assert store.session("sid").csrf == "csrf" and store.failures_from("1.2.3.4", 60) == 1
        assert store.audit_rows()[0]["detail"] == {"x": 1} and store.setting("theme") == {"dark": False}
        store.engine.dispose()
    finally:
        subprocess.run([str(bin_dir / "pg_ctl"), "-D", str(data), "-m", "immediate", "stop"], capture_output=True)


class ModelsStub(BaseHTTPRequestHandler):
    def do_GET(self):
        ok = self.headers.get("Authorization") == "Bearer sk-good"
        body = json.dumps({"data": [{"id": "gpt-up"}]} if ok else {"error": "bad key"}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_testing_a_key_lists_the_apis_models_and_saves_nothing(site):
    server = ThreadingHTTPServer(("127.0.0.1", 0), ModelsStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        headers = signed_in(site)
        base = f"http://127.0.0.1:{server.server_port}/v1"
        good = site["client"].post("/api/providers/test", headers=headers,
                                   json={"type": "openai", "base_url": base, "api_key": "sk-good"}).json()
        bad = site["client"].post("/api/providers/test", headers=headers,
                                  json={"type": "openai", "base_url": base, "api_key": "sk-bad"}).json()
    finally:
        server.shutdown()
    assert good["ok"] and good["models"] == ["gpt-up"]
    assert not bad["ok"] and "401" in bad["detail"]
    assert not list((site["path"] / "secrets").glob("api_key_*"))
    types = site["client"].get("/api/provider-types").json()["types"]
    assert [t["type"] for t in types] == ["kaggle", "openai", "anthropic", "runpod"]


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
    """aiohttp-shaped stand-in for test_connection: canned answers keyed by (method, url suffix)."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def _respond(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        for (verb, suffix), response in self.routes.items():
            if verb == method and url.endswith(suffix):
                return response
        return _FakeResponse(404, {"error": "no route"})

    def get(self, url, **kwargs):
        return self._respond("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._respond("POST", url, **kwargs)


def _probe(kind, routes, **body):
    from poc.kaggle_worker.web import workers as wk

    session = _FakeSession(routes)
    body.setdefault("api_key", "sk-good")
    return asyncio.run(wk.test_connection(body, session_factory=lambda: session)), session


_LISTED = _FakeResponse(200, {"data": [{"id": "m1"}, {"id": "m2"}]})


def test_a_connection_test_now_calls_the_model_and_sees_usage():
    result, session = _probe("openai", {("GET", "/models"): _LISTED,
                                        ("POST", "/chat/completions"): _FakeResponse(
                                            200, {"usage": {"prompt_tokens": 1, "completion_tokens": 1}})},
                             type="openai", base_url="https://api.example/v1", models=["m1"])
    assert result["ok"] and result["model_tested"] == "m1" and result["model_ok"]
    assert result["usage_reported"] is True
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    post = next(call for call in session.calls if call[0] == "POST")
    assert post[2]["json"]["model"] == "m1" and post[2]["json"]["max_tokens"] == 1


def test_a_connection_test_warns_when_the_api_reports_no_usage():
    result, _ = _probe("openai", {("GET", "/models"): _LISTED,
                                  ("POST", "/chat/completions"): _FakeResponse(200, {"choices": []})},
                       type="openai", base_url="https://api.example/v1", models=["m1"])
    assert result["ok"] and result["model_ok"] and result["usage_reported"] is False


def test_a_failed_chat_call_keeps_the_successful_listing():
    result, _ = _probe("openai", {("GET", "/models"): _LISTED,
                                  ("POST", "/chat/completions"): _FakeResponse(500, {"error": "boom"})},
                       type="openai", base_url="https://api.example/v1", models=["m1"])
    assert result["ok"] and result["models"] == ["m1", "m2"]
    assert result["model_ok"] is False and "500" in result["chat_detail"]


def test_a_connection_test_uses_the_first_listed_model_and_the_apis_own_id_for_an_alias():
    routes = {("GET", "/models"): _LISTED,
              ("POST", "/chat/completions"): _FakeResponse(200, {"usage": {"total_tokens": 2}})}
    listed, _ = _probe("openai", routes, type="openai", base_url="https://api.example/v1")
    assert listed["model_tested"] == "m1"
    aliased, session = _probe("openai", routes, type="openai", base_url="https://api.example/v1",
                              models=["chat=m2"])
    assert aliased["model_tested"] == "m2"
    assert next(call for call in session.calls if call[0] == "POST")[2]["json"]["model"] == "m2"


def test_a_connection_test_probes_anthropic_with_a_messages_call():
    # Danh sách phải chứa claude-test: từ quyết 05/12/2026, model đã gõ
    # vắng mặt trong danh sách không bị cắt là unusable không probe, nên
    # _LISTED (m1/m2) không còn đưa được test này tới messages call.
    result, session = _probe("anthropic", {("GET", "/v1/models"): _FakeResponse(
                                               200, {"data": [{"id": "claude-test"}]}),
                                           ("POST", "/v1/messages"): _FakeResponse(
                                               200, {"usage": {"input_tokens": 1, "output_tokens": 1}})},
                             type="anthropic", models=["claude-test"])
    assert result["ok"] and result["model_tested"] == "claude-test" and result["model_ok"]
    assert result["usage_reported"] is True and result["latency_ms"] >= 0
    post = next(call for call in session.calls if call[0] == "POST")
    assert post[2]["json"]["max_tokens"] == 1 and post[2]["headers"]["x-api-key"] == "sk-good"


def test_the_other_tabs_answer(site):
    headers = signed_in(site)
    client = site["client"]
    journal = site["path"] / "journal"
    journal.mkdir()
    (journal / "spend.jsonl").write_text(
        json.dumps({"ts": NOW, "at": "2026-11-23T09:00:00", "worker": "openrouter", "usd": 0.25}) + "\n")
    assert client.get("/api/spend").json()["days"] == [{"day": "2026-11-23", "workers": {"openrouter": 0.25},
                                                        "usd": 0.25}]
    assert client.get("/api/repos/memory").json()["chat"]
    assert client.post("/api/repos/memory", headers=headers, json={"text": "luôn viết test"}).json()["saved"] == "chat"
    assert client.put("/api/repos/config", headers=headers,
                      json={"repo": "/home/han/app", "config": "test: pytest -q"}).status_code == 200
    assert client.get("/api/system/cleanup").json()["removed"] is False
    assert client.post("/api/system/cleanup", headers=headers, json={"days": 3}).json()["freed"] == "1 GB"
    settings = client.get("/api/settings").json()
    assert settings["gateway"]["port"] == 8787 and settings["version"]["commit"]
    assert client.post("/api/settings/ntfy/test", headers=headers).status_code == 400    # not set up
    assert "runs" in client.get("/api/bench/history").json()
    site["gateway"].down = True
    cookie = f"__Host-kite={client.cookies.get('__Host-kite')}"
    with pytest.raises(Exception):
        with client.websocket_connect("/api/browser/ws", headers={"origin": "https://testserver",
                                                                  "cookie": cookie}) as ws:
            ws.receive_text()
    assert {"memory_add", "repo_config", "cleanup"} <= {r["action"] for r in site["store"].audit_rows()}


def test_pending_lessons_can_be_approved_or_rejected_from_the_web(site):
    from poc.kaggle_worker import memory

    client = site["client"]
    repo = "/home/han/app"
    entry = memory.propose_lesson(site["path"], repo, "task-1", "luôn chạy test trước khi đẩy")
    assert client.post(f"/api/repos/memory/{entry['id']}/approve").status_code == 401
    headers = signed_in(site)
    approved = client.post(f"/api/repos/memory/{entry['id']}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["approved"] is True
    assert memory.list_pending(site["path"]) == []
    assert any("luôn chạy test trước khi đẩy" in line for line in memory.lessons(site["path"], repo))
    other = memory.propose_lesson(site["path"], repo, "task-2", "không bao giờ đẩy thẳng lên main")
    rejected = client.post(f"/api/repos/memory/{other['id']}/reject", headers=headers)
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["approved"] is False
    assert memory.list_pending(site["path"]) == []
    assert not any("không bao giờ đẩy thẳng lên main" in line
                   for line in memory.lessons(site["path"], repo))
    assert client.post("/api/repos/memory/deadbeef/approve", headers=headers).status_code == 404
    assert client.post("/api/repos/memory/not-an-id/approve", headers=headers).status_code == 400
    assert client.post("/api/repos/memory/not-an-id/reject", headers=headers).status_code == 400
    assert {"memory_approve", "memory_reject"} <= {r["action"] for r in site["store"].audit_rows()}


# ---------------------------------------------------------------- phase 6: re-auth, recovery, sealing
def test_reauth_guesses_lock_the_account_just_like_signin_guesses(site):
    headers = signed_in(site)
    client = site["client"]
    for _ in range(5):
        site["clock"]["now"] += 30
        bad = client.post("/api/auth/password", headers=headers,
                          json={"current": "sai-mat-khau", "new": "mat-khau-moi-rat-dai",
                                "code": code(site["clock"])})
        assert bad.status_code == 403
    # The account is locked now: re-auth refuses outright and even a correct sign-in is refused.
    site["clock"]["now"] += 30
    assert client.post("/api/auth/password", headers=headers,
                       json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai",
                             "code": code(site["clock"])}).status_code == 429
    assert login(site, client=TestClient(client.app, base_url="https://testserver")).status_code == 429
    assert "lockout" in [r["action"] for r in site["store"].audit_rows()]
    site["clock"]["now"] += 901
    assert login(site, client=TestClient(client.app, base_url="https://testserver")).status_code == 200


def test_a_lock_that_expires_starts_the_failure_count_from_zero(site):
    for _ in range(5):
        assert login(site, password="sai-mat-khau-roi").status_code == 401
    assert login(site).status_code == 429
    site["clock"]["now"] += 901
    assert login(site, password="sai-mat-khau-roi").status_code == 401    # one wrong try…
    assert login(site).status_code == 200                                # …does not re-lock at once


def test_a_recovery_code_signs_in_once_and_only_once(site):
    codes = sec.new_recovery_codes()
    user = site["store"].user_by_name("han")
    site["store"].replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    client = site["client"]
    ok = client.post("/api/auth/login", json={"username": "han", "password": PASSWORD, "code": codes[0]})
    assert ok.status_code == 200
    assert site["store"].recovery_codes_left(user.id) == 9
    assert "login_recovery" in [r["action"] for r in site["store"].audit_rows()]
    again = TestClient(client.app, base_url="https://testserver").post(
        "/api/auth/login", json={"username": "han", "password": PASSWORD, "code": codes[0]})
    assert again.status_code == 401                                       # spent: never a second time
    sloppy = TestClient(client.app, base_url="https://testserver").post(
        "/api/auth/login", json={"username": "han", "password": PASSWORD, "code": codes[1].lower()})
    assert sloppy.status_code == 200                                      # dashes and case do not matter
    wrong_password = TestClient(client.app, base_url="https://testserver").post(
        "/api/auth/login", json={"username": "han", "password": "sai-mat-khau", "code": codes[2]})
    assert wrong_password.status_code == 401
    assert site["store"].recovery_codes_left(user.id) == 8                # a wrong password spends nothing


def test_setting_up_2fa_again_hands_out_fresh_recovery_codes(site):
    headers = signed_in(site)
    site["clock"]["now"] += 30
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                                json={"password": PASSWORD, "code": code(site["clock"])})
    new_secret = begin.json()["secret"]
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                  json={"code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirm.status_code == 200 and len(confirm.json()["recovery_codes"]) == 10
    assert confirm.json()["ok"] is True
    fresh = TestClient(site["client"].app, base_url="https://testserver")
    ok = fresh.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                             "code": confirm.json()["recovery_codes"][0]})
    assert ok.status_code == 200


def test_recovery_regeneration_signs_other_browsers_out(site):
    """r6-review 2.2 over real HTTP: a browser signed in with a recovery
    code loses its session when the owner regenerates the set from
    another browser; the regenerating browser stays signed in, the old
    codes die, and the audit records how many sessions were closed."""
    headers = signed_in(site)
    user = site["store"].user_by_name("han")
    old_codes = sec.new_recovery_codes()
    site["store"].replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in old_codes])
    other = TestClient(site["client"].app, base_url="https://testserver")
    via_code = other.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                                   "code": old_codes[0]})
    assert via_code.status_code == 200, via_code.text
    assert other.get("/api/auth/me").status_code == 200
    site["clock"]["now"] += 30
    regenerated = site["client"].post("/api/settings/recovery-codes", headers=headers,
                                      json={"password": PASSWORD, "code": code(site["clock"])})
    assert regenerated.status_code == 200, regenerated.text
    assert regenerated.json()["other_sessions_closed"] == 1
    assert other.get("/api/auth/me").status_code == 401
    assert site["client"].get("/api/auth/me").status_code == 200
    audit = [r for r in site["store"].audit_rows() if r["action"] == "recovery_codes_regenerated"]
    assert audit and audit[0]["detail"] == {"count": 10, "other_sessions_closed": 1}
    fresh = TestClient(site["client"].app, base_url="https://testserver")
    assert fresh.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                               "code": old_codes[1]}).status_code == 401
    assert fresh.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                               "code": regenerated.json()["recovery_codes"][0]}
                      ).status_code == 200


def test_totp_confirm_signs_other_browsers_out(site):
    """Confirming a new 2FA key revokes the other browsers' sessions
    (they were opened under the retired key) and keeps the confirming
    browser signed in; the old key and its codes stop working."""
    headers = signed_in(site)
    other = TestClient(site["client"].app, base_url="https://testserver")
    site["clock"]["now"] += 30
    assert login(site, client=other).status_code == 200
    assert other.get("/api/auth/me").status_code == 200
    site["clock"]["now"] += 30
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                                json={"password": PASSWORD, "code": code(site["clock"])})
    assert begin.status_code == 200, begin.text
    new_secret = begin.json()["secret"]
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                  json={"code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["other_sessions_closed"] == 1
    assert other.get("/api/auth/me").status_code == 401
    assert site["client"].get("/api/auth/me").status_code == 200
    audit = [r for r in site["store"].audit_rows() if r["action"] == "totp_changed"]
    assert audit and audit[0]["detail"] == {"other_sessions_closed": 1}
    site["clock"]["now"] += 30
    assert login(site, client=other).status_code == 401          # the old key is retired
    ok = other.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                             "code": confirm.json()["recovery_codes"][0]})
    assert ok.status_code == 200, ok.text


def test_a_session_that_moves_browser_must_reauth_before_writing(site):
    headers = signed_in(site)
    client = site["client"]
    moved = {**headers, "User-Agent": "Mozilla/5.0 (some other browser)"}
    assert client.get("/api/auth/me", headers=moved).status_code == 200          # reads keep working
    blocked = client.post("/api/workers/kaggle-han/stop", headers=moved)
    assert blocked.status_code == 403 and "2FA" in blocked.json()["error"]
    site["clock"]["now"] += 30
    reauth = client.post("/api/auth/totp/begin", headers=moved,
                         json={"password": PASSWORD, "code": code(site["clock"])})
    assert reauth.status_code == 200                                             # re-auth adopts the browser
    assert client.post("/api/workers/kaggle-han/stop", headers=moved).status_code == 200


def test_secret_files_seal_and_legacy_files_migrate_on_read(tmp_path):
    from poc.kaggle_worker.web import workers as wk

    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    path = tmp_path / "secrets" / "api_key_x"
    wk.write_secret(path, "sk-live", sealer=sealer)
    assert path.read_text().startswith(wk.SEALED_PREFIX) and "sk-live" not in path.read_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert wk.read_secret(path, sealer) == "sk-live"
    with pytest.raises(Exception):
        wk.read_secret(path)                                                     # sealed needs its key
    legacy = tmp_path / "secrets" / "api_key_old"
    wk.write_secret(legacy, "sk-plain")                                          # the CLI's plaintext form
    assert wk.read_secret(legacy, sealer) == "sk-plain"
    assert legacy.read_text().startswith(wk.SEALED_PREFIX)                       # migrated by that read
    assert wk.read_secret(legacy, sealer) == "sk-plain"


def test_insecure_cookies_are_refused_off_loopback(tmp_path):
    from poc.kaggle_worker.config import ConfigError

    with pytest.raises(ConfigError):
        cli._refuse_insecure_cookies("0.0.0.0", True)
    cli._refuse_insecure_cookies("127.0.0.1", True)
    cli._refuse_insecure_cookies("0.0.0.0", False)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    assert cli.main(["--config", str(path), "web", "serve", "--host", "0.0.0.0",
                     "--insecure-cookies"]) != 0


def test_web_key_export_round_trips_and_a_swapped_key_is_caught(tmp_path, monkeypatch, capsys):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(raw_config(tmp_path)))
    monkeypatch.setattr(sec, "new_totp_secret", lambda: SECRET)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt="": PASSWORD)
    monkeypatch.setattr("builtins.input", lambda prompt="": sec.totp_now(SECRET))
    assert cli.main(["--config", str(path), "web", "admin", "--username", "han"]) == 0
    capsys.readouterr()
    assert cli.main(["--config", str(path), "web", "admin", "--export-key"]) == 0
    blob = capsys.readouterr().err.splitlines()[-1].strip()
    key_file_text = (tmp_path / "secrets" / "web_key").read_text().strip()
    assert sec.unseal_with_passphrase(blob, PASSWORD) == key_file_text
    with pytest.raises(ValueError):
        sec.unseal_with_passphrase(blob, "mat-khau-sai-hoan-toan")
    # The key file vanishes (a restore, a wiped folder): a fresh key is silently minted by the Sealer,
    # and the canary check is what turns that into a loud refusal instead of a dead 2FA.
    (tmp_path / "secrets" / "web_key").unlink()
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")))
    from poc.kaggle_worker.config import ConfigError

    with pytest.raises(ConfigError):
        cli._check_sealer_canary(store, sec.Sealer(tmp_path / "secrets" / "web_key"))
    assert cli.main(["--config", str(path), "web", "serve"]) != 0


# ---------------------------------------------------------------- bench import (F5)
def test_bench_import_terminal_bench_via_api_then_listed(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.get("/api/bench/tasks").json() == {"tasks": []}
    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    body = client.post("/api/bench/import", headers=headers,
                       json={"source": "terminal-bench", "src": str(src)}).json()
    assert body["ok"] and body["task_id"] == "tb-hello" and body["source"] == "terminal-bench"
    assert not body["skipped"] and body["reason"] is None
    assert body["dest"] == str(site["path"] / "bench-tasks" / "tb-hello")
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert [t["id"] for t in tasks] == ["tb-hello"]
    row = tasks[0]
    assert row["kind"] == "terminal" and row["source"] == "terminal-bench"
    assert row["axes"] == ["Coding"] and row["ok"] and row["errors"] == []
    again = client.post("/api/bench/import", headers=headers,
                        json={"source": "terminal-bench", "src": str(src)}).json()
    assert not again["ok"] and again["skipped"] and "đã tồn tại" in again["reason"]


def test_bench_import_swebench_via_api(site, tmp_path):
    from tests.poc.kaggle_worker.test_bench_importers import load_swe_instance, make_sample_checkout

    headers = signed_in(site)
    client = site["client"]
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance),
        "repo_checkout": str(repo)}).json()
    assert body["ok"], body
    assert body["task_id"] == "sample__calc-1" and body["source"] == "swe-bench"
    assert body["axis"] == "Coding" and body["axis_source"] == "default"
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert [t["id"] for t in tasks] == ["sample__calc-1"]
    row = tasks[0]
    assert row["kind"] == "repo" and row["source"] == "swe-bench" and row["ok"]
    assert row["axes"] == ["Coding"]


def test_bench_import_rejects_bad_requests(site):
    headers = signed_in(site)
    client = site["client"]
    assert client.post("/api/bench/import", headers=headers, json={"source": "nope"}).status_code == 400
    assert client.post("/api/bench/import", headers=headers,
                       json={"source": "terminal-bench"}).status_code == 400
    assert client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": "{nope",
        "repo_checkout": "/tmp"}).status_code == 400
    assert client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps({"instance_id": "x__1"}),
        "repo_checkout": "/tmp/no-such-checkout"}).status_code == 400


def test_bench_import_terminal_bench_axis_override_via_api(site, tmp_path):
    import shutil

    import yaml

    headers = signed_in(site)
    client = site["client"]
    src = tmp_path / "tb-math"
    shutil.copytree(Path(__file__).parent / "fixtures" / "bench" / "tb-hello", src)
    data = yaml.safe_load((src / "task.yaml").read_text(encoding="utf-8"))
    data.update({"category": "mathematics", "tags": []})
    (src / "task.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    body = client.post("/api/bench/import", headers=headers,
                       json={"source": "terminal-bench", "src": str(src)}).json()
    assert body["ok"], body
    assert body["axis"] == "Suy luận" and body["axis_source"] == "category_map"
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert tasks[0]["axes"] == ["Suy luận"]
    src2 = tmp_path / "tb-math-2"
    shutil.copytree(src, src2)
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "terminal-bench", "src": str(src2), "axis": "Coding"}).json()
    assert body["ok"], body
    assert body["axis"] == "Coding" and body["axis_source"] == "override"
    # The par field reaches the TB importer too: an overridden Tốc độ
    # task imports when the request supplies its par.
    src3 = tmp_path / "tb-math-3"
    shutil.copytree(src, src3)
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "terminal-bench", "src": str(src3), "axis": "Tốc độ",
        "par_seconds": 90}).json()
    assert body["ok"], body
    assert body["axis"] == "Tốc độ" and body["axis_source"] == "override"


def test_bench_import_axis_rejects_bad_axis(site):
    headers = signed_in(site)
    client = site["client"]
    src = Path(__file__).parent / "fixtures" / "bench" / "tb-hello"
    assert client.post("/api/bench/import", headers=headers, json={
        "source": "terminal-bench", "src": str(src), "axis": "Bogus"}).status_code == 400
    assert client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps({"instance_id": "x__1"}),
        "repo_checkout": "/tmp", "axis": "Bogus"}).status_code == 400
    # A valid SWE axis is accepted (no longer a 400): the incomplete
    # instance is a normal skip outcome, not a malformed request.
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps({"instance_id": "x__1"}),
        "repo_checkout": "/tmp", "axis": "Coding"})
    assert body.status_code == 200, body.text
    assert body.json()["skipped"] and "repo" in body.json()["reason"]
    assert client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps({"instance_id": "x__1"}),
        "repo_checkout": "/tmp", "axis": "Tốc độ", "par_seconds": -1}).status_code == 400


def test_bench_import_swebench_axis_override_via_api(site, tmp_path):
    from tests.poc.kaggle_worker.test_bench_importers import load_swe_instance, make_sample_checkout

    headers = signed_in(site)
    client = site["client"]
    repo, sha = make_sample_checkout(tmp_path)
    instance = load_swe_instance(tmp_path, base_commit=sha)
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance),
        "repo_checkout": str(repo), "axis": "Suy luận"}).json()
    assert body["ok"], body
    assert body["axis"] == "Suy luận" and body["axis_source"] == "override"
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert tasks[0]["axes"] == ["Suy luận"]
    # Tốc độ without a par is a skip with the reason, not a 400 and
    # not a silent Coding import.
    instance2 = dict(instance, instance_id="sample__calc-2")
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance2),
        "repo_checkout": str(repo), "axis": "Tốc độ"}).json()
    assert not body["ok"] and body["skipped"] and "par_seconds" in body["reason"]
    assert body["axis"] == "Tốc độ" and body["axis_source"] == "override"
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance2),
        "repo_checkout": str(repo), "axis": "Tốc độ", "par_seconds": 90}).json()
    assert body["ok"], body
    assert body["axis"] == "Tốc độ" and body["axis_source"] == "override"
    # Per-repo override text reaches the importer too.
    instance3 = dict(instance, instance_id="sample__calc-3")
    body = client.post("/api/bench/import", headers=headers, json={
        "source": "swe-bench", "instance_json": json.dumps(instance3),
        "repo_checkout": str(repo), "axis": "sample/calc=Ổn định"}).json()
    assert body["ok"], body
    assert body["axis"] == "Ổn định" and body["axis_source"] == "override_repo"


def test_bench_tasks_lists_invalid_folder_with_errors(site):
    signed_in(site)
    client = site["client"]
    bad = site["path"] / "bench-tasks" / "broken-one"
    bad.mkdir(parents=True)
    (bad / "task.yaml").write_text("id: broken-one\nkind: bogus\n", encoding="utf-8")
    tasks = client.get("/api/bench/tasks").json()["tasks"]
    assert len(tasks) == 1 and tasks[0]["id"] == "broken-one" and not tasks[0]["ok"]
    assert tasks[0]["errors"] and all("field" in e and "message" in e for e in tasks[0]["errors"])


# ---------------------------------------------------------------- A1: hợp đồng API Chat + Trình duyệt (app thật)
# Lane API A1 (Pha 4 vòng 3): khóa trên app đầy đủ (middleware phiên +
# CSRF + Origin thật) cho GET /api/chat/info và /api/browser/*: chưa đăng
# nhập 401, thiếu/sai CSRF 403, sai phương thức 405, không route token ở
# tầng web, response không mang token màn hình hay secret phiên.


def _a1_has_secret_key(value):
    import re

    secret = re.compile(r"password|passwd|secret|token|cookie|api[-_]?key|authorization",
                        re.IGNORECASE)
    if isinstance(value, dict):
        return any(secret.search(str(key)) or _a1_has_secret_key(item)
                   for key, item in value.items())
    if isinstance(value, list):
        return any(_a1_has_secret_key(item) for item in value)
    return False


def test_a1_browser_routes_need_session_and_csrf(site):
    """Mọi route Trình duyệt: chưa đăng nhập 401; đã đăng nhập mà thiếu
    hoặc sai CSRF, hay Origin trang khác, đều 403 và gateway không bị gọi;
    đủ điều kiện mới 200 và có audit."""
    client, gateway = site["client"], site["gateway"]
    for method, path in (("GET", "/api/browser/status"), ("GET", "/api/browser/state"),
                         ("POST", "/api/browser/open"), ("POST", "/api/browser/hide"),
                         ("POST", "/api/browser/stop"), ("POST", "/api/browser/forget")):
        denied = client.request(method, path, json={"confirm": True})
        assert denied.status_code == 401, (method, path, denied.text)
        assert denied.json() == {"error": "cần đăng nhập"}
    assert gateway.calls == []

    headers = signed_in(site)
    posts = [("/api/browser/open", {}), ("/api/browser/hide", {}),
             ("/api/browser/stop", {}), ("/api/browser/forget", {"confirm": True})]
    for path, body in posts:
        assert client.post(path, json=body).status_code == 403, path
        assert client.post(path, headers={"X-CSRF-Token": "sai-token"}, json=body).status_code == 403, path
        cross = client.post(path, headers={**headers, "Origin": "https://evil.example"}, json=body)
        assert cross.status_code == 403, (path, cross.text)
    assert gateway.calls == [], gateway.calls

    for path, body in posts:
        opened = client.post(path, headers=headers, json=body)
        assert opened.status_code == 200, (path, opened.text)
        assert opened.json()["t"] == "status"
    assert client.get("/api/browser/status").status_code == 200
    assert client.get("/api/browser/state").status_code == 200
    actions = {row["action"] for row in site["store"].audit_rows()}
    assert {"kaggle_browser_open", "kaggle_browser_hide",
            "kaggle_browser_stop", "kaggle_browser_forget"} <= actions


def test_a1_wrong_methods_and_missing_token_route(site):
    """Sai phương thức trên route có thật là 405 (kể cả GET trên route
    POST — không được rơi vào 404 của catch-all SPA); chưa đăng nhập thì
    cổng phiên trả 401 trước. Tầng web không có route token: GET
    /api/browser/token là 404, token màn hình không bao giờ ra REST."""
    client = site["client"]
    assert client.post("/api/chat/info", json={}).status_code == 401
    assert client.get("/api/browser/open").status_code == 401

    headers = signed_in(site)
    cases = [
        ("POST", "/api/chat/info", "GET"),
        ("PUT", "/api/chat/info", "GET"),
        ("DELETE", "/api/chat/info", "GET"),
        ("GET", "/api/browser/open", "POST"),
        ("GET", "/api/browser/hide", "POST"),
        ("GET", "/api/browser/stop", "POST"),
        ("GET", "/api/browser/forget", "POST"),
        ("POST", "/api/browser/status", "GET"),
        ("POST", "/api/browser/state", "GET"),
        ("DELETE", "/api/browser/status", "GET"),
    ]
    for method, path, allow in cases:
        response = client.request(method, path, headers=headers, json={})
        assert response.status_code == 405, (method, path, response.text)
        assert response.json() == {"error": "phương thức không được phép"}, (method, path)
        assert allow in response.headers.get("allow", ""), (method, path, response.headers)

    missing = client.get("/api/browser/token")
    assert missing.status_code == 404, missing.text
    assert missing.json() == {"error": "không có API này"}
    # POST vào đường API không tồn tại: 404 sạch mọi method (A10 — trước
    # đây catch-all GET khớp một phần nên Starlette trả 405 giả). Vẫn
    # chứng minh không có route token nào nhận POST, thân lỗi không mang token.
    posted = client.post("/api/browser/token", headers=headers, json={})
    assert posted.status_code == 404, posted.text
    assert posted.json() == {"error": "không có API này"}
    assert "token" not in posted.text.lower()
    unknown = client.get("/api/browser/khong-co-route-nay")
    assert unknown.status_code == 404, unknown.text


def test_a1_browser_responses_carry_no_screen_token(site):
    """Không response REST nào của Trình duyệt mang khóa token/secret:
    token màn hình của gateway chỉ đi đường WebSocket phía máy chủ."""
    client, headers = site["client"], signed_in(site)
    responses = [
        client.get("/api/browser/status"),
        client.post("/api/browser/open", headers=headers, json={}),
        client.post("/api/browser/hide", headers=headers, json={}),
        client.post("/api/browser/stop", headers=headers, json={}),
        client.post("/api/browser/forget", headers=headers, json={"confirm": True}),
        client.get("/api/browser/state"),
    ]
    for response in responses:
        assert response.status_code == 200, response.text
        assert '"token"' not in response.text
        assert not _a1_has_secret_key(response.json()), response.text


def test_a1_chat_info_real_app_contract(site):
    """GET /api/chat/info trên app thật: 401 khi chưa đăng nhập; đã đăng
    nhập trả đúng schema V1-3 và không rò secret của phiên/máy."""
    client = site["client"]
    denied = client.get("/api/chat/info")
    assert denied.status_code == 401
    assert denied.json() == {"error": "cần đăng nhập"}

    headers = signed_in(site)
    import socket

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    site["ctx"].chat_dir = site["path"] / "kite-chat"
    site["ctx"].opencode_locator = lambda: (f"http://127.0.0.1:{port}", "MARKER-OC-PASSWORD")

    response = client.get("/api/chat/info")
    assert response.status_code == 200, response.text
    report = response.json()
    assert set(report) == {"chat_dir", "ready", "reason", "has_model", "models",
                           "gateway_loaded", "setup_error", "tested_version",
                           "busy", "opencode"}, report
    assert report["ready"] is True and report["reason"] is None, report
    assert report["has_model"] is True
    assert set(report["models"]) == {"qwen3.6", "gemma4-26b"}
    assert report["gateway_loaded"] is True
    assert report["setup_error"] is None
    assert report["opencode"]["reachable"] is False
    assert isinstance(report["opencode"]["error"], str)
    assert report["busy"] == 0
    for marker in ("MARKER-OC-PASSWORD", "w" * 32, SECRET, PASSWORD, headers["X-CSRF-Token"]):
        assert marker not in response.text
