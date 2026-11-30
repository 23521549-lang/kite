"""Trang Trình duyệt (Kite's own browser for kaggle.com): the gateway page and its endpoints, and the
web back end that proxies them — without a real Chromium.

What lives where (read 29/11 from main @ b488932, not assumed):

* The browser itself is ``poc/kaggle_worker/browser.py``: ``KiteBrowser`` drives a Playwright Chromium
  on the gateway machine and streams its screen; ``GET /kite/browser`` serves its page (a header bar
  with back/reload/worker/open/close, a status line, a canvas — no ``<h1>``, no address input, no
  password field). Only kaggle.com (any subdomain) and accounts.google.com open in the main frame.
* The web back end (``poc/kaggle_worker/web/app.py``) exposes it as ``POST /api/workers/{id}/browser``
  (open through the gateway) and ``WS /api/browser/ws`` (a proxy to the gateway's screen socket).
* The new page itself (landed in this worktree uncommitted, same time as this lane): the
  front end is ``web/src/pages/Browser.tsx`` — a thin wrapper around ``KaggleScreen mode="page"``,
  which now has a tab bar and an address bar whose first tab is prefilled with kaggle.com.
  Wave tích hợp đã nối nó vào ``web/src/App.tsx`` (tab Trình duyệt ngay sau Worker) và
  mount router ``web/browser_api.py`` (``GET /api/browser/status``,
  ``POST /api/browser/hide|stop|forget``) vào ``create_app``; hai test dưới từng là
  ``xfail`` cho 2 việc đó nay đã xanh.
* The gateway browser gained ``hide`` (window closed = screencast stops, Chromium and the saved
  session keep running in the background) vs ``stop``/``close`` (Chromium closes for real), plus
  ``GET /kite/browser/status``. The sibling file ``test_browser_api.py`` already covers those
  endpoints one by one (with a closed browser, no Chromium); this file covers the whole owner
  flow end to end with a fake Chromium, the web back end, and the page shape — including the
  hide-vs-stop distinction through the real server.
* There is no Playwright end-to-end test for this page: ``tests/poc/kaggle_worker/test_web_pages.py``
  drives the built page in a real browser but only walks the nav tabs (none of them is the browser),
  and it is gated on ``KITE_WEB_PAGES=1`` plus a Chromium this VM does not have. So the end-to-end
  test below walks the whole owner flow through the real gateway server (page -> open -> screen
  socket -> hide -> stop -> forget login) with a fake Chromium, and the web tests drive the FastAPI
  proxy with a fake gateway. What still needs a real Chromium is listed at the bottom of this file.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from fastapi.testclient import TestClient as FastAPIClient

from poc.kaggle_worker.browser import KiteBrowser, Vault, allowed_url
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth, create_app

from tests.poc.kaggle_worker.test_launcher import TOKEN_A, raw_config
from tests.poc.kaggle_worker.test_web import (  # noqa: E402
    NOW, PASSWORD, SECRET, FakeGateway, FakeOps, login, signed_in,
)

pytest.importorskip("cryptography")  # the saved session must really be encrypted, not skipped silent
pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

EDITOR = "https://www.kaggle.com/code/hanle/kite-worker/edit"
HOME = "https://www.kaggle.com/"
SIGN_IN = "https://accounts.google.com/o/oauth2/auth?x=1"


# ------------------------------------------------------------------ a fake Chromium
class FakeFrame:
    def __init__(self):
        self.url = ""
        self.parent_frame = None


class FakeRoute:
    """One intercepted request: the test sees whether it was fulfilled or let through."""

    def __init__(self):
        self.fulfilled: tuple[int, str] | None = None
        self.continued = False

    async def fulfill(self, *, status: int, body: str) -> None:
        self.fulfilled = (status, body)

    async def continue_(self) -> None:
        self.continued = True


class FakeRequest:
    def __init__(self, url: str, *, navigation: bool = True, top: bool = True):
        self.url = url
        self._navigation = navigation
        self.frame = SimpleNamespace(parent_frame=None if top else object())

    def is_navigation_request(self) -> bool:
        return self._navigation


class FakeCDP:
    def __init__(self):
        self.sent: list[tuple[str, dict]] = []
        self.handlers: dict[str, object] = {}

    def on(self, event: str, handler: object) -> None:
        self.handlers[event] = handler

    async def send(self, method: str, params: dict | None = None) -> None:
        self.sent.append((method, params or {}))


class FakePage:
    def __init__(self, context: FakeContext):
        self._context = context
        self.url = ""
        self.main_frame = FakeFrame()
        self._handlers: dict[str, object] = {}
        self.goto_urls: list[str] = []

    def on(self, event: str, handler: object) -> None:
        self._handlers[event] = handler

    async def title(self) -> str:
        return "Kaggle — test"

    async def goto(self, url: str, *, wait_until: str | None = None, timeout: int | None = None) -> None:
        self.goto_urls.append(url)
        self.url = url
        self.main_frame.url = url
        handler = self._handlers.get("framenavigated")
        if handler is not None:
            handler(self.main_frame)


class FakeContext:
    def __init__(self, state: dict):
        self._state = state
        self.route_handler: object | None = None
        self.pages: list[FakePage] = []
        self.closed = False
        self.cdp = FakeCDP()
        self.storage_calls = 0

    async def route(self, pattern: str, handler: object) -> None:
        self.route_handler = handler

    async def new_page(self) -> FakePage:
        page = FakePage(self)
        self.pages.append(page)
        return page

    async def storage_state(self) -> dict:
        self.storage_calls += 1
        return dict(self._state)

    async def new_cdp_session(self, page: FakePage) -> FakeCDP:
        return self.cdp

    async def close(self) -> None:
        self.closed = True


class FakeBrowserHandle:
    def __init__(self, state: dict):
        self._state = state
        self.context: FakeContext | None = None
        self.closed = False

    async def new_context(self, **kwargs: object) -> FakeContext:
        self.context = FakeContext(self._state)
        return self.context

    async def close(self) -> None:
        self.closed = True


class FakePlaywright:
    def __init__(self):
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


class FakeChromium:
    """Stands in for ``launch_chromium``: ``KiteBrowser`` never knows the difference, and no
    Chromium binary is needed. The stored session it reports holds a secret string, so the
    encryption test below can prove that string never reaches the disk in the clear."""

    SECRET = "kaggle-session-secret-xyz"

    def __init__(self):
        self.state = {"cookies": [{"name": "KAGGLEID", "value": self.SECRET}], "origins": []}
        self.playwright = FakePlaywright()
        self.handle = FakeBrowserHandle(self.state)
        self.starts = 0

    async def start(self) -> tuple[FakePlaywright, FakeBrowserHandle]:
        self.starts += 1
        return self.playwright, self.handle


def gateway_app(tmp_path, *, fake=None):
    """The real gateway app with the real ``KiteBrowser`` — only Chromium is fake."""
    gateway = ModelGateway([WorkerAuth("kaggle-han", TOKEN_A, ("qwen3.6",))])
    fake = fake or FakeChromium()
    browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"}, start=fake.start)
    return create_app(gateway, browser=browser), browser, fake


async def post_open(client, body):
    response = await client.post("/kite/browser/open", json=body)
    return response.status, await response.json()


# ------------------------------------------------------------------ opening the browser
def test_open_browser_endpoint_opens_the_workers_notebook(tmp_path):
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            status, body = await post_open(client, {"worker": "kaggle-han"})
            page = fake.handle.context.pages[0] if fake.handle.context else None
            return status, body, browser.is_open, page.goto_urls if page else [], fake.starts

    status, body, is_open, goto_urls, starts = asyncio.run(scenario())
    assert status == 200, body
    assert is_open and body["open"] is True
    assert goto_urls == [EDITOR] and body["url"] == EDITOR
    assert starts == 1                                    # one Chromium for the whole session


def test_open_browser_endpoint_defaults_to_kaggle_home(tmp_path):
    async def scenario():
        app, _browser, _fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            return await post_open(client, {})

    status, body = asyncio.run(scenario())
    assert status == 200 and body["url"] == HOME, body


def test_open_browser_endpoint_opens_google_sign_in_but_refuses_other_hosts(tmp_path):
    async def scenario():
        app, _browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            allowed = await post_open(client, {"url": SIGN_IN})
            refused = [await post_open(client, {"url": url}) for url in (
                "https://example.com/",
                "https://kaggle.com.evil.io/",
                "https://evilkaggle.com/",
                "http://www.kaggle.com/",          # http, not https
                "https://www.google.com/",         # only accounts.google.com signs in, not all of Google
                "https://google.com/",             # bare google.com too: the allow-list stays narrow
                "https://mail.google.com/",
                "file:///etc/passwd",
            )]
            return allowed, refused

    (status, body), refused = asyncio.run(scenario())
    assert status == 200 and body["url"] == SIGN_IN, body
    assert [code for code, _ in refused] == [400] * 8
    assert all("kaggle.com" in item["error"] for _, item in refused)


def test_open_browser_endpoint_rejects_an_unknown_worker(tmp_path):
    async def scenario():
        app, _browser, _fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            return await post_open(client, {"worker": "nobody"})

    status, body = asyncio.run(scenario())
    assert status == 400 and "nobody" in body["error"]


# ------------------------------------------------------------------ the route guard: what the frame may open
def test_the_route_guard_blocks_outside_navigation_but_lets_kaggle_through(tmp_path):
    async def scenario():
        _app, browser, fake = gateway_app(tmp_path)
        await browser.ensure()
        handler = fake.handle.context.route_handler
        assert handler is not None                       # ensure() registers the guard on every request
        cases = []
        for url, navigation, top in ((HOME, True, True),
                                     ("https://www.kaggle.com/code/x/edit", True, True),
                                     (SIGN_IN, True, True),
                                     ("https://example.com/", True, True),
                                     ("https://example.com/x.js", False, True),   # a subresource, not a page
                                     ("https://evil.io/", True, False)):          # an iframe inside the page
            route, request = FakeRoute(), FakeRequest(url, navigation=navigation, top=top)
            await browser._guard(route, request)
            cases.append((url, route.fulfilled, route.continued, browser.blocked))
        await browser.close()
        return cases

    cases = asyncio.run(scenario())
    by_url = {url: (fulfilled, continued) for url, fulfilled, continued, _ in cases}
    assert by_url[HOME] == (None, True)
    assert by_url["https://www.kaggle.com/code/x/edit"] == (None, True)
    assert by_url[SIGN_IN] == (None, True)
    assert by_url["https://example.com/"] == ((204, ""), False)     # 204: the shown page stays put
    assert by_url["https://example.com/x.js"] == (None, True)        # subresources are not main-frame pages
    assert by_url["https://evil.io/"] == (None, True)                # iframes are not main-frame pages
    assert cases[3][3].startswith("https://example.com/")            # the block is reported in the status


def test_allowed_url_agrees_with_the_guard(tmp_path):
    # The guard and the endpoint share one rule; a drift between them would open a hole.
    assert allowed_url(HOME) and allowed_url(EDITOR) and allowed_url(SIGN_IN)
    for bad in ("https://example.com/", "https://www.google.com/", "http://www.kaggle.com/"):
        assert not allowed_url(bad), bad


def test_allowed_url_stays_narrow_kaggle_plus_google_sign_in_only():
    """Parent decision (wave 2): the allow-list stays narrow — kaggle.com (any subdomain) plus
    accounts.google.com for sign-in, nothing else from Google. In particular google.com itself
    (bare, www, mail, drive, …) stays blocked: a keyword search in the page builds a Google
    search URL that the back end refuses, and the page shows the blocked message instead of
    pretending the search worked. If this test ever goes red because the list widened, that is a
    scope change for Thuận to decide, not a fix to make here."""
    from poc.kaggle_worker.browser import KAGGLE_HOSTS, SIGN_IN_HOSTS

    assert KAGGLE_HOSTS == ("kaggle.com",)
    assert SIGN_IN_HOSTS == ("accounts.google.com",)
    for good in (HOME, EDITOR, SIGN_IN,
                 "https://kaggle.com/",
                 "https://code.kaggle.com/code/x/edit",
                 "https://accounts.google.com/"):
        assert allowed_url(good), good
    for bad in ("https://google.com/",          # bare google.com: search stays blocked, by decision
                "https://www.google.com/",
                "https://www.google.com/search?q=site%3Akaggle.com+kaggle",
                "https://mail.google.com/",
                "https://drive.google.com/",
                "https://docs.google.com/",
                "https://example.com/",
                "https://kaggle.com.evil.io/",
                "https://evilkaggle.com/",
                "http://www.kaggle.com/",       # http, not https
                "file:///etc/passwd"):
        assert not allowed_url(bad), bad


# ------------------------------------------------------------------ stopping the browser
def test_close_stops_the_browser_and_saves_the_session(tmp_path):
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            await post_open(client, {"worker": "kaggle-han"})
            first = await post_open(client, {"close": True})
            second = await post_open(client, {"close": True})     # closing twice is harmless
            return (first, second, browser.is_open, fake.handle.closed,
                    fake.handle.context.closed if fake.handle.context else None,
                    fake.playwright.stopped, fake.handle.context.storage_calls if fake.handle.context else 0)

    (first, second, is_open, handle_closed, context_closed, stopped, saves) = asyncio.run(scenario())
    assert first[0] == 200 and first[1]["open"] is False
    assert second[0] == 200 and second[1]["open"] is False
    assert not is_open and handle_closed and context_closed and stopped
    assert saves >= 1                                             # the session was saved before closing


# ------------------------------------------------------------------ forgetting the login, and no password on disk
def test_forget_login_deletes_the_saved_session(tmp_path):
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            await post_open(client, {"worker": "kaggle-han"})
            assert (tmp_path / "browser" / "kaggle.bin").is_file()
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}")
            first = json.loads((await ws.receive(timeout=5)).data)
            await ws.send_str(json.dumps({"t": "logout"}))
            notes = []
            for _ in range(10):
                message = json.loads((await ws.receive(timeout=5)).data)
                notes.append(message)
                if message.get("t") == "note":
                    break
            await ws.close()
            return first, notes, browser.is_open

    first, notes, is_open = asyncio.run(scenario())
    assert first["t"] == "status" and first["open"] is True
    assert any(m.get("t") == "note" and "đã xóa phiên đăng nhập" in m.get("s", "") for m in notes)
    assert not is_open
    assert not (tmp_path / "browser" / "kaggle.bin").exists()
    assert Vault(tmp_path / "secrets" / "browser_key", tmp_path / "browser" / "kaggle.bin").load() is None


def test_the_saved_session_is_encrypted_and_the_page_never_asks_for_a_password(tmp_path):
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            page = await client.get("/kite/browser")
            html = await page.text()
            await post_open(client, {"worker": "kaggle-han"})
            await browser.close()
            return page.status, html

    status, html = asyncio.run(scenario())
    assert status == 200
    # The page has no password field at all: the owner types email and password into Kaggle's own
    # sign-in page, shown through the streamed screen — Kite never sees or stores the password.
    assert 'type="password"' not in html
    assert "Đăng nhập Kaggle" in html
    blob = (tmp_path / "browser" / "kaggle.bin").read_bytes()
    secret = FakeChromium.SECRET.encode()
    assert secret not in blob                                    # the session cookie is not on disk in the clear
    assert blob[:12] and secret not in b"".join(p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    assert Vault(tmp_path / "secrets" / "browser_key",
                 tmp_path / "browser" / "kaggle.bin").load() == FakeChromium().state


# ------------------------------------------------------------------ the page itself
def test_the_browser_page_has_a_tab_bar_and_a_screen_but_no_h1(tmp_path):
    """The page the owner opens: header bar (back/reload/worker/open/close), the status line that
    shows the address once the browser runs, the screen canvas — and no <h1> title.

    Note: this is the gateway's own page (``GET /kite/browser``), which has no address input: the
    address is not typed here at all — the browser opens kaggle.com by default (``POST
    /kite/browser/open`` with no url), and the address then shows in the ``#where`` status line.
    The address bar prefilled with kaggle.com lives on the new Kite page instead: ``KaggleScreen``
    opens its first tab on ``KAGGLE_HOME`` (see the tab-bar test below)."""
    async def scenario():
        app, _browser, _fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            page = await client.get("/kite/browser")
            return page.status, await page.text()

    status, html = asyncio.run(scenario())
    assert status == 200
    for element in ('id="back"', 'id="reload"', 'id="worker"', 'id="open"', 'id="close"',
                    'id="where"', 'id="screen"', 'id="note"', 'id="auto"'):
        assert element in html, element
    assert "<h1" not in html and "<h1>" not in html


# ------------------------------------------------------------------ the screen socket drives it
def test_the_browser_websocket_drives_open_and_close(tmp_path):
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}")
            seen = []

            async def next_status():
                for _ in range(10):
                    message = json.loads((await ws.receive(timeout=5)).data)
                    seen.append(message)
                    if message.get("t") == "status":
                        return message
                raise AssertionError(f"no status in {seen}")

            first = await next_status()
            await ws.send_str(json.dumps({"t": "open", "worker": "kaggle-han"}))
            opened = await next_status()
            await ws.send_str(json.dumps({"t": "close"}))
            closed = await next_status()
            await ws.close()
            return first, opened, closed, fake.handle.context.pages[0].goto_urls

    first, opened, closed, goto_urls = asyncio.run(scenario())
    assert first["open"] is False and first["workers"][0]["id"] == "kaggle-han"
    assert opened["open"] is True and opened["url"] == EDITOR and goto_urls == [EDITOR]
    assert closed["open"] is False


# ------------------------------------------------------------------ the web back end (FastAPI + TestClient)
@pytest.fixture
def site(tmp_path):
    """The web app the way test_web.py builds it, plus a fake gateway and an optional fake HTTP
    factory for the browser screen proxy. One owner, signed in with password + TOTP."""
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app
    from poc.kaggle_worker.web.db import Store, connect, sqlite_url

    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05)
    client = FastAPIClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path}


def test_web_open_browser_calls_the_gateway_for_a_kaggle_worker(site):
    headers = signed_in(site)
    response = site["client"].post("/api/workers/kaggle-han/browser", headers=headers)
    assert response.status_code == 200, response.text
    assert ("POST", "/kite/browser/open", {"worker": "kaggle-han"}) in site["gateway"].calls
    actions = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("kaggle_browser_open", True) in actions


def test_web_open_browser_needs_sign_in_and_a_kaggle_worker(site):
    client = site["client"]
    assert client.post("/api/workers/kaggle-han/browser").status_code in (401, 403)
    headers = signed_in(site)
    assert client.post("/api/workers/nobody/browser", headers=headers).status_code == 404
    added = client.post("/api/workers", headers=headers, json={
        "type": "openai", "id": "openrouter", "base_url": "https://openrouter.ai/api/v1",
        "models": ["gpt=openai/gpt-5-mini"], "api_key": "sk-very-secret", "price_in": 0.25,
        "price_out": 2, "price_cached": 0.025, "daily_cap": 1})
    assert added.status_code == 200
    refused = client.post("/api/workers/openrouter/browser", headers=headers)
    assert refused.status_code == 400 and "Kaggle" in refused.json()["error"]


def test_web_open_browser_reports_a_down_gateway(site):
    headers = signed_in(site)
    site["gateway"].down = True
    response = site["client"].post("/api/workers/kaggle-han/browser", headers=headers)
    assert response.status_code == 502 and "gateway" in response.json()["error"]


def test_web_browser_websocket_rejects_a_signed_out_session(site):
    client = site["client"]
    with pytest.raises(Exception):
        with client.websocket_connect("/api/browser/ws",
                                      headers={"origin": "https://testserver"}) as ws:
            ws.receive_text()                                    # the server closes with 4401


def test_web_browser_websocket_reports_a_down_gateway(site):
    signed_in(site)
    client = site["client"]
    cookie = f"__Host-kite={client.cookies.get('__Host-kite')}"
    site["gateway"].down = True
    with pytest.raises(Exception):
        with client.websocket_connect("/api/browser/ws", headers={"origin": "https://testserver",
                                                                  "cookie": cookie}) as ws:
            ws.receive_text()                                    # the server closes with 4502


class UnconfiguredBrowserGateway:
    """A gateway whose browser was never opened: ``GET /kite/browser/token`` answers 404, so the
    real ``ctx.gateway()`` raises ``ValueError`` — exactly what the live gateway does
    (``gateway.py:1007-1008``). Y1 found it on the real stack: the web proxy did not catch that
    error, died mid-handshake, and the Browser tab logged a console error."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, method, path, body):
        if path == "/kite/browser/token":
            raise ValueError("Kite's browser is not configured")
        return await self.inner(method, path, body)


def test_web_browser_websocket_reports_an_unconfigured_browser(site):
    """The live gateway 404s /kite/browser/token when no browser session exists; the proxy must
    still close with 4502 (like the down-gateway case), not die mid-handshake — the browser
    reports a mid-handshake death as a failed WebSocket handshake (console error on the tab)."""
    from starlette.testclient import WebSocketDenialResponse
    from starlette.websockets import WebSocketDisconnect

    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app

    ctx = WebContext(site["path"] / "config.json", site["store"],
                     sec.Sealer(site["path"] / "secrets" / "web_key"),
                     ops_factory=lambda _config: site["ops"],
                     gateway=UnconfiguredBrowserGateway(site["gateway"]),
                     clock=lambda: site["clock"]["now"], events_every=0.05)
    client = FastAPIClient(create_app(ctx), base_url="https://testserver")
    response = login({"client": client, "clock": site["clock"]})
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"].split(";")[0]
    try:
        with client.websocket_connect("/api/browser/ws", headers={"origin": "https://testserver",
                                                                  "cookie": cookie}) as ws:
            ws.receive_text()                                    # the server closes with 4502
    except WebSocketDisconnect as exc:
        # A denial is an HTTP error mid-handshake (the bug): the browser logs it as a failed
        # WebSocket handshake. A clean close carries code 4502.
        assert not isinstance(exc, WebSocketDenialResponse), \
            f"handshake denied with HTTP {exc.status_code}: {exc.text}"
        assert exc.code == 4502
    else:
        pytest.fail("expected the server to close the socket with 4502")


class FakeUpstream:
    """The gateway's screen socket, as the web proxy sees it: one status frame, then silence."""

    def __init__(self, queue):
        self.queue = queue
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.queue.get()
        if message is None:
            raise StopAsyncIteration
        return SimpleNamespace(type=WSMsgType.TEXT, data=message)

    async def send_str(self, text: str) -> None:
        self.sent.append(text)


class FakeUpstreamSession:
    def __init__(self, upstream):
        self.upstream = upstream

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeHttpFactory:
    """``ctx.http_factory``: calling it opens a session whose screen socket is the fake upstream.
    (``FakeUpstream`` is itself the async context manager ``ws_connect`` returns.)"""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.upstream = FakeUpstream(self.queue)

    def __call__(self):
        session = FakeUpstreamSession(self.upstream)
        session.ws_connect = lambda *a, **k: _UpstreamContext(self.upstream)
        return session


class _UpstreamContext:
    def __init__(self, upstream):
        self.upstream = upstream

    async def __aenter__(self):
        return self.upstream

    async def __aexit__(self, *exc):
        return False


def test_web_browser_websocket_proxies_frames_and_commands(site):
    """The proxy in both directions: a gateway status frame reaches the owner's page, and the
    owner's close command reaches the gateway. Runs on the live event loop the TestClient owns."""
    from poc.kaggle_worker.web import security as sec
    from poc.kaggle_worker.web.app import WebContext, create_app

    factory = FakeHttpFactory()
    ctx = WebContext(site["path"] / "config.json", site["store"],
                     sec.Sealer(site["path"] / "secrets" / "web_key"),
                     ops_factory=lambda _config: site["ops"], gateway=site["gateway"],
                     clock=lambda: site["clock"]["now"], events_every=0.05, http_factory=factory)
    client = FastAPIClient(create_app(ctx), base_url="https://testserver")
    response = login({"client": client, "clock": site["clock"]})
    assert response.status_code == 200, response.text
    cookie = f"__Host-kite={client.cookies.get('__Host-kite')}"
    factory.queue.put_nowait(
        json.dumps({"t": "status", "open": False, "url": "", "title": "", "blocked": "",
                    "busy": False, "error": "", "workers": []}))
    with client.websocket_connect("/api/browser/ws", headers={"origin": "https://testserver",
                                                              "cookie": cookie}) as ws:
        first = ws.receive_json()
        assert first["t"] == "status" and first["open"] is False
        ws.send_text(json.dumps({"t": "close"}))
        time.sleep(1.0)
    assert factory.upstream.sent == [json.dumps({"t": "close"})]


# ------------------------------------------------------------------ end to end through the real gateway server
def test_the_browser_page_end_to_end_without_chromium(tmp_path):
    """The whole owner flow in one run, through the real gateway HTTP + WebSocket server: the page
    loads, the notebook opens, the screen socket reports it open, close stops it, forget-login
    deletes the saved session. The only fake is Chromium itself.

    Still unverified here, needs a real Chromium (this VM has none: no ``playwright`` in the venv,
    no chrome/chromium binary on disk): the JPEG screencast frames arriving, the mouse/keyboard
    driving the real Kaggle editor, Save Version being pressed, and the FastAPI proxy talking to a
    gateway over real HTTP instead of the fakes above."""
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            page = await client.get("/kite/browser")
            html = await page.text()
            assert page.status == 200 and "<h1" not in html and 'id="screen"' in html
            status, opened = await post_open(client, {"worker": "kaggle-han"})
            assert status == 200 and opened["open"] is True and opened["url"] == EDITOR
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}")
            first = json.loads((await ws.receive(timeout=5)).data)
            assert first["t"] == "status" and first["open"] is True
            await ws.send_str(json.dumps({"t": "close"}))
            closed = None
            for _ in range(10):
                message = json.loads((await ws.receive(timeout=5)).data)
                if message.get("t") == "status" and message.get("open") is False:
                    closed = message
                    break
            assert closed is not None
            await ws.send_str(json.dumps({"t": "logout"}))
            await ws.close()
            return browser.is_open

    assert asyncio.run(scenario()) is False
    assert not (tmp_path / "browser" / "kaggle.bin").exists()


# ------------------------------------------------------------------ the new page (front end + new routes)
ROOT = Path(__file__).resolve().parents[3]


def test_the_new_page_has_a_tab_bar_and_an_address_bar_prefilled_with_kaggle():
    """The task's e2e bar, checked on the real page source (no real browser on this VM to open it
    in): the page is ``Browser.tsx`` wrapping ``KaggleScreen mode="page"``; the screen keeps a tab
    list whose first tab is Kaggle prefilled with ``KAGGLE_HOME`` (``https://www.kaggle.com/``),
    the address bar is the tab's input, and there is no ``<h1>`` title anywhere on the page."""
    browser = (ROOT / "web" / "src" / "pages" / "Browser.tsx").read_text(encoding="utf-8")
    screen = (ROOT / "web" / "src" / "components" / "KaggleScreen.tsx").read_text(encoding="utf-8")
    api = (ROOT / "web" / "src" / "pages" / "Browser.api.ts").read_text(encoding="utf-8")
    assert "KaggleScreen" in browser and 'mode="page"' in browser
    assert "<h1" not in browser and "<h1" not in screen and "<h1" not in api
    assert "KAGGLE_HOME = 'https://www.kaggle.com/'" in api
    assert "url: KAGGLE_HOME, input: KAGGLE_HOME" in screen      # the first tab is prefilled
    assert "value={active.input}" in screen                      # the address bar shows the tab's input
    assert "tabs" in screen and "IconPlus" in screen             # the tab bar, with a new-tab button


def test_the_new_page_has_a_forget_login_button_calling_the_router():
    """Wave 2: the new page has a "Quên đăng nhập" button. It lives in the "Chưa kết nối"
    overlay (not in the removed in-browser Kite control row), asks first with a confirm,
    then calls POST /api/browser/forget with {"confirm": true} — the body the router
    requires (see the router tests in test_browser_api.py). No live click is possible here
    (no real browser on this VM, and the router is not mounted in create_app yet — the
    xfail below), so this pins the wiring on the real page source instead."""
    screen = (ROOT / "web" / "src" / "components" / "KaggleScreen.tsx").read_text(encoding="utf-8")
    api = (ROOT / "web" / "src" / "pages" / "Browser.api.ts").read_text(encoding="utf-8")
    vi = (ROOT / "web" / "src" / "i18n" / "vi.ts").read_text(encoding="utf-8")
    en = (ROOT / "web" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")
    assert "export async function forgetBrowserLogin" in api
    assert "post('/api/browser/forget', { confirm: true })" in api
    assert "forgetBrowserLogin" in screen
    assert "confirm(t('workers.kaggle.forget-login-confirm'))" in screen
    assert "t('workers.kaggle.forget-login')" in screen
    assert "t('browser.forget-login-done')" in screen
    assert '"browser.forget-login-done"' in vi and '"browser.forget-login-done"' in en
    # The button is in the not-connected overlay, not in the tab bar or the address toolbar:
    # between the browserOff overlay branch and the blank-tab overlay branch.
    overlay = screen.split("{browserOff ? (", 1)[1].split(") : showNewTab ? (", 1)[0]
    assert "forgetLogin" in overlay and "workers.kaggle.forget-login" in overlay
    tabbar = screen.split('className="kite-browser__tabbar"', 1)[1].split(
        'className="kite-browser__toolbar"', 1)[0]
    assert "forgetLogin" not in tabbar


def test_the_browser_page_is_routed_in_the_app():
    app = (ROOT / "web" / "src" / "App.tsx").read_text(encoding="utf-8")
    # Wave tích hợp: App.tsx import Browser + tab { path: 'browser', page: Browser }
    # ngay sau Workers (nav dùng `/${t.path}` nên không có literal "/browser").
    assert "Browser" in app and "path: 'browser'" in app and "page: Browser" in app


def test_the_new_browser_router_answers_on_the_real_app(site):
    headers = signed_in(site)
    response = site["client"].get("/api/browser/status", headers=headers)
    assert response.status_code == 200, response.text


def test_the_new_page_flow_end_to_end_without_chromium(tmp_path):
    """The whole owner flow through the NEW routes, in one run, with a fake Chromium: status says
    closed -> the notebook opens -> hiding the window keeps Chromium running in the background ->
    the screen socket's stop closes it for real -> forget-login deletes the saved session.
    (The one-by-one endpoint tests live in the sibling ``test_browser_api.py``; this is the flow.)"""
    async def scenario():
        app, browser, fake = gateway_app(tmp_path)
        async with TestClient(TestServer(app)) as client:
            page = await client.get("/kite/browser/status")
            assert page.status == 200
            first = await page.json()
            assert first["open"] is False and first["background"] is False
            status, opened = await post_open(client, {"worker": "kaggle-han"})
            assert status == 200 and opened["open"] is True and opened["url"] == EDITOR
            hidden_status, hidden = await post_open(client, {"hide": True})
            assert hidden_status == 200 and hidden["open"] is True and hidden["background"] is True
            assert fake.handle.closed is False             # hide keeps Chromium running
            page = await client.get("/kite/browser/status")
            assert (await page.json())["background"] is True
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}")
            await ws.send_str(json.dumps({"t": "hide"}))    # hiding twice is harmless
            await ws.send_str(json.dumps({"t": "stop"}))    # explicit stop: Chromium closes for real
            stopped = None
            for _ in range(10):
                message = json.loads((await ws.receive(timeout=5)).data)
                if message.get("t") == "status" and message.get("open") is False:
                    stopped = message
                    break
            await ws.close()
            assert stopped is not None and stopped["background"] is False
            assert fake.handle.closed is True
            assert (tmp_path / "browser" / "kaggle.bin").is_file()   # the session was saved on stop
            forget_status, forgotten = await post_open(client, {"forget": True})
            assert forget_status == 200 and forgotten["open"] is False
            return browser.is_open

    assert asyncio.run(scenario()) is False
    assert not (tmp_path / "browser" / "kaggle.bin").exists()

