"""Trình duyệt page back end: hide-vs-stop on the gateway browser, its status route, and the
new web router (status / hide / stop / forget). No real Chromium runs here: the gateway tests
drive a closed browser, the unit tests fake the page, and the router tests fake the gateway."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient as AioClient, TestServer
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from poc.kaggle_worker.browser import (
    BROWSER_EXECUTABLE_ENV,
    LAUNCH_TIMEOUT_SECONDS,
    KiteBrowser,
    allowed_url,
    Vault,
    Viewer,
    browser_executable,
    browser_executable_ready,
    browser_proxy,
    friendly_open_error,
    launch_chromium,
    resolve_browser_executable,
)
from poc.kaggle_worker.doctor import browser_missing
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth, create_app
from poc.kaggle_worker.web.app import GatewayDown
from poc.kaggle_worker.web.browser_api import create_router
from poc.kaggle_worker.web.browser_store import BrowserStore

from tests.poc.kaggle_worker.test_launcher import TOKEN_A


# ------------------------------------------------------------------ gateway (aiohttp, no Chromium)
def gateway_app(tmp_path):
    gateway = ModelGateway([WorkerAuth("kaggle-han", TOKEN_A, ("qwen3.6",))])
    browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    return create_app(gateway, browser=browser), browser


def test_browser_status_route_reports_a_closed_browser(tmp_path):
    async def scenario():
        app, _browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.get("/kite/browser/status")
            return page.status, await page.json()

    status, body = asyncio.run(scenario())
    assert status == 200
    assert body["t"] == "status" and body["open"] is False and body["background"] is False
    assert body["workers"] == [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]


def test_hide_keeps_the_browser_alive_and_stop_clears_it(tmp_path):
    async def scenario():
        app, browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            hidden = await client.post("/kite/browser/open", json={"hide": True})
            hidden_body = await hidden.json()
            stopped = await client.post("/kite/browser/open", json={"stop": True})
            stopped_body = await stopped.json()
            return hidden.status, hidden_body, stopped.status, stopped_body, browser.background

    hide_status, hidden, stop_status, stopped, background = asyncio.run(scenario())
    # Nothing is running here, so nothing is in the background either: ``background``
    # means "Chromium up, nobody watching" — a closed browser is never background.
    assert hide_status == 200 and hidden["background"] is False and hidden["open"] is False
    assert stop_status == 200 and stopped["background"] is False and background is False


def test_forget_deletes_the_saved_kaggle_session(tmp_path):
    pytest.importorskip("cryptography")
    from poc.kaggle_worker.browser import Vault

    vault = Vault(tmp_path / "secrets" / "browser_key", tmp_path / "browser" / "kaggle.bin")
    assert vault.save({"cookies": [{"name": "KAGGLEID", "value": "saved-session"}], "origins": []})
    assert vault.data_file.exists()

    async def scenario():
        app, browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.post("/kite/browser/open", json={"forget": True})
            return page.status, await page.json(), browser.vault.data_file.exists()

    status, body, still_saved = asyncio.run(scenario())
    assert status == 200 and body["open"] is False and not still_saved


def test_forget_without_a_saved_session_is_still_ok(tmp_path):
    async def scenario():
        app, _browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.post("/kite/browser/open", json={"forget": True})
            return page.status, await page.json()

    status, body = asyncio.run(scenario())
    assert status == 200 and body["open"] is False


def test_open_still_refuses_pages_outside_kaggle(tmp_path):
    async def scenario():
        app, _browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.post("/kite/browser/open", json={"url": "https://example.com/"})
            return page.status, await page.json()

    status, body = asyncio.run(scenario())
    assert status == 400 and "kaggle.com" in body["error"]


def test_gateway_status_never_carries_the_screen_token(tmp_path):
    """The screen token lives only in the gateway's own page (``GET /kite/browser``, served to
    this machine only): the JSON status the router forwards must never carry it, or any
    other secret — a status response is not a place a token belongs."""
    async def scenario():
        app, browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.get("/kite/browser/status")
            body = await page.json()
            return page.status, body, browser.token

    status, body, token = asyncio.run(scenario())
    assert status == 200
    assert "token" not in body and token not in json.dumps(body)
    assert not any(key in body for key in ("password", "secret", "cookie"))


def test_websocket_hide_marks_the_browser_background(tmp_path):
    """``background`` = Chromium running with nobody watching. A viewer connected
    means not background; ``hide`` marks it background; the viewer coming back
    (a new socket) clears it again — it must not stay True while someone watches."""
    async def scenario():
        app, browser = gateway_app(tmp_path)
        browser.page = object()                            # a running browser, no real Chromium

        async def no_cast(_on):
            return None

        browser._cast = no_cast                            # the fake page has no CDP session

        async def next_status(ws):
            for _ in range(10):
                message = json.loads((await ws.receive(timeout=5)).data)
                if message.get("t") == "status":
                    return message
            raise AssertionError("no status from the socket")

        async with AioClient(TestServer(app)) as client:
            origin = {"Origin": f"http://127.0.0.1:{client.port}"}
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}", headers=origin)
            first = await next_status(ws)
            await ws.send_str(json.dumps({"t": "hide"}))
            second = await next_status(ws)
            await ws.close()
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}", headers=origin)
            third = await next_status(ws)
            await ws.close()
            return first, second, third, browser.background

    first, second, third, background = asyncio.run(scenario())
    assert first["t"] == "status" and first["background"] is False     # a viewer is watching
    assert second["t"] == "status" and second["background"] is True    # hidden: runs unwatched
    assert third["t"] == "status" and third["background"] is False     # viewer back: watched again
    assert background is True                                          # last viewer left: unwatched


# ------------------------------------------------------------------ KiteBrowser unit (fake page, no Chromium)
def test_hide_sets_background_and_close_clears_it(tmp_path):
    """The ``background`` semantics: running + nobody watching. Hiding a closed
    browser changes nothing (nothing runs); a viewer watching clears it; the
    last viewer leaving sets it again; ``close`` always clears it."""
    async def scenario():
        browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})

        async def no_cast(_on):
            return None

        browser._cast = no_cast                            # the fake page has no CDP session
        assert browser.background is False and browser.status()["background"] is False
        await browser.hide()
        hidden_closed = browser.background                 # closed: never background
        browser.page = object()                            # a running browser, no real Chromium
        running_unwatched = browser.background
        viewer = await browser.add_viewer(lambda _message: asyncio.sleep(0))
        watched = browser.background
        await browser.hide()
        hidden = browser.background
        await browser.remove_viewer(viewer)
        left = browser.background
        viewer = await browser.add_viewer(lambda _message: asyncio.sleep(0))
        back = browser.background
        await browser.close()
        return hidden_closed, running_unwatched, watched, hidden, left, back, browser.background

    hidden_closed, running_unwatched, watched, hidden, left, back, cleared = asyncio.run(scenario())
    assert hidden_closed is False
    assert running_unwatched is True and watched is False
    assert hidden is True and left is True and back is False
    assert cleared is False


def test_friendly_open_error_never_leaks_playwright_text():
    """The owner reads a short Vietnamese sentence, never the raw Playwright
    exception (``net::ERR_…``, ``Call log:``); the detail goes to the log."""
    net = RuntimeError("Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://www.kaggle.com/ "
                       "Call log: - navigating to \"https://www.kaggle.com/\"")
    assert friendly_open_error(net) == ("Không mở được trang — kiểm tra kết nối mạng "
                                        "của máy Kite rồi thử lại")
    timeout = TimeoutError("Page.goto: Timeout 90000ms exceeded. Call log: - waiting")
    assert "quá chậm" in friendly_open_error(timeout)
    other = friendly_open_error(ValueError("boom"))
    assert "Không mở được trang" in other and "boom" not in other


def test_close_clears_the_navigation_error(tmp_path):
    """Stopping the browser clears the page error: the sign-in card must not
    keep showing the last navigation failure after the stop."""
    async def scenario():
        browser = KiteBrowser(tmp_path)
        browser.error = "Không mở được trang — kiểm tra kết nối mạng của máy Kite rồi thử lại"
        browser.blocked = "https://example.com/"
        browser.url = "https://www.kaggle.com/"
        await browser.close()
        return browser.status()

    status = asyncio.run(scenario())
    assert status["error"] == "" and status["blocked"] == "" and status["url"] == ""
    assert status["open"] is False and status["background"] is False


def test_error_page_keeps_the_target_url(tmp_path):
    """Chromium's internal error page (``chrome-error://chromewebdata/``) never
    becomes the reported address: the status keeps the address the owner
    asked for."""
    async def scenario():
        browser = KiteBrowser(tmp_path)
        frame = SimpleNamespace(url="chrome-error://chromewebdata/")
        browser.page = SimpleNamespace(main_frame=frame)
        browser._target_url = "https://www.kaggle.com/"
        browser.url = "https://www.kaggle.com/"
        browser.title = "Kaggle"
        browser._navigated(frame)
        await asyncio.sleep(0)                             # let the broadcast task run
        return browser.status()

    status = asyncio.run(scenario())
    assert status["url"] == "https://www.kaggle.com/" and "chrome-error" not in status["url"]


def test_watch_never_idle_closes_a_hidden_browser(tmp_path):
    async def scenario():
        clock = lambda: 1_000_000_000.0                     # noqa: E731 - the clock is a stub
        browser = KiteBrowser(tmp_path, idle_close_seconds=0.0, clock=clock)
        sentinel = object()
        browser.page = sentinel                            # a running browser, no real Chromium
        watcher = asyncio.ensure_future(browser.watch(every=0.01))
        await asyncio.sleep(0.05)
        still_open = browser.page is sentinel
        await browser.hide()                               # the owner hid the window
        browser.page = sentinel
        await asyncio.sleep(0.05)
        still_open_hidden = browser.page is sentinel
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        return still_open, still_open_hidden

    closed_when_idle, kept_when_hidden = asyncio.run(scenario())
    assert closed_when_idle is False                       # idle without a viewer: closes, as before
    assert kept_when_hidden is True                        # hidden: keeps running in the background


# ------------------------------------------------------------------ gateway serve with no workers at all
async def _json_body(page):
    """The response body as JSON, or ``{"raw": text}`` when it is not JSON (a 404
    from a missing route is plain text: the assert must show it, not die parsing)."""
    text = await page.text()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"raw": text}


async def _serve_no_provider_gateway(tmp_path, monkeypatch, start, probe):
    """Serve the real gateway with an empty provider list (a fresh deploy); ``start``
    stands in for ``launch_chromium`` so no Chromium binary is needed, and
    ``probe(client, port)`` runs against the live gateway once it answers."""
    import socket as socket_module
    from argparse import Namespace

    import aiohttp

    from poc.kaggle_worker import browser as browser_module
    from poc.kaggle_worker import cli
    from poc.kaggle_worker.config import validate_config
    from tests.poc.kaggle_worker.test_launcher import raw_config

    monkeypatch.setattr(browser_module, "launch_chromium", start)
    with socket_module.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    raw = raw_config(tmp_path)
    raw["providers"] = []
    raw["gateway"] = {"host": "127.0.0.1", "port": port,
                      "public_url": "https://1-2-3-4.sslip.io:8443"}
    args = Namespace(config=tmp_path / "config.yaml", db=None)
    task = asyncio.ensure_future(cli._serve_gateway(args, validate_config(raw)))
    try:
        async with aiohttp.ClientSession() as client:
            for _ in range(100):
                if task.done():
                    task.result()                       # surface the startup failure
                try:
                    async with client.get(f"http://127.0.0.1:{port}/kite/browser/token") as page:
                        await page.read()
                    break
                except aiohttp.ClientError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("gateway never answered the browser token route")
            return await probe(client, port)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def test_gateway_serve_creates_the_browser_even_without_any_provider(tmp_path, monkeypatch):
    """A fresh deploy has no provider yet, but the owner still has to sign in to Kaggle
    (creating the first Kaggle worker needs the browser). The gateway must therefore
    always create KiteBrowser: /kite/browser/token and /kite/browser/open answer
    instead of 404ing, and opening with no worker lands on kaggle.com."""
    from tests.poc.kaggle_worker.test_browser_page import FakeChromium

    fake = FakeChromium()

    async def probe(client, port):
        async with client.get(f"http://127.0.0.1:{port}/kite/browser/token") as page:
            token_status, token_body = page.status, await _json_body(page)
        async with client.get(f"http://127.0.0.1:{port}/kite/browser/status") as page:
            status_status, status_body = page.status, await _json_body(page)
        starts_before_open = fake.starts
        async with client.ws_connect(
                f"http://127.0.0.1:{port}/kite/browser/ws?k={token_body.get('token', '')}",
                headers={"Origin": f"http://127.0.0.1:{port}"}) as ws:
            ws_first = json.loads((await ws.receive(timeout=5)).data)
        async with client.post(f"http://127.0.0.1:{port}/kite/browser/open", json={}) as page:
            open_status, open_body = page.status, await _json_body(page)
        async with client.post(f"http://127.0.0.1:{port}/kite/browser/open",
                               json={"stop": True}) as page:
            stop_status = page.status
        return (token_status, token_body, status_status, status_body,
                starts_before_open, ws_first, open_status, open_body, stop_status)

    (token_status, token_body, status_status, status_body,
     starts_before_open, ws_first, open_status, open_body, stop_status) = (
        asyncio.run(_serve_no_provider_gateway(tmp_path, monkeypatch, fake.start, probe)))
    assert token_status == 200 and token_body["token"], token_body
    assert status_status == 200 and status_body["open"] is False and status_body["workers"] == []
    assert ws_first["t"] == "status" and ws_first["open"] is False   # the screen socket exists too
    assert starts_before_open == 0              # lazy: serving + status never start Chromium
    assert open_status == 200 and open_body["open"] is True, open_body
    assert open_body["url"] == "https://www.kaggle.com/"
    assert fake.handle.context.pages[0].goto_urls == ["https://www.kaggle.com/"]
    assert stop_status == 200


def test_gateway_serve_without_chromium_reports_a_clear_browser_error(tmp_path, monkeypatch):
    """Chromium missing on the Kite machine must not break the gateway: KiteBrowser
    starts Chromium lazily, so the gateway still serves, the browser routes answer,
    and a failed open is a clear 400 whose message also lands in the status —
    never a 404, and the rest of the gateway keeps answering."""
    calls = []

    async def missing_chromium():
        calls.append(1)
        raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium/chrome")

    async def probe(client, port):
        async with client.get(f"http://127.0.0.1:{port}/kite/browser/token") as page:
            token_status, token_body = page.status, await _json_body(page)
        async with client.get(f"http://127.0.0.1:{port}/kite/browser/status") as page:
            status_status, status_body = page.status, await _json_body(page)
        calls_before_open = len(calls)
        async with client.post(f"http://127.0.0.1:{port}/kite/browser/open", json={}) as page:
            open_status, open_body = page.status, await _json_body(page)
        async with client.get(f"http://127.0.0.1:{port}/kite/browser/status") as page:
            after_status, after_body = page.status, await _json_body(page)
        async with client.get(f"http://127.0.0.1:{port}/v1/models") as page:
            models_status = page.status
        return (token_status, token_body, status_status, status_body, calls_before_open,
                open_status, open_body, after_status, after_body, models_status)

    (token_status, token_body, status_status, status_body, calls_before_open,
     open_status, open_body, after_status, after_body, models_status) = (
        asyncio.run(_serve_no_provider_gateway(tmp_path, monkeypatch, missing_chromium, probe)))
    assert token_status == 200 and token_body["token"], token_body
    assert status_status == 200 and status_body["open"] is False and status_body["error"] == ""
    assert calls_before_open == 0               # lazy: no launch attempt during gateway startup
    assert open_status == 400 and "Không bật được Chromium" in open_body["error"], open_body
    assert "Executable doesn't exist" not in open_body["error"]   # raw detail stays in the log
    assert after_status == 200 and after_body["open"] is False
    assert "Không bật được Chromium" in after_body["error"]
    assert models_status == 200                 # the gateway itself is unharmed


# ------------------------------------------------------------------ web router (FastAPI, fake gateway)
class FakeGateway:
    _UNSET = object()

    def __init__(self):
        self.calls: list[tuple] = []
        self.down = False
        self.refusal: str | None = None
        self.garbled = False
        self.payload = FakeGateway._UNSET      # A1: trả nguyên payload này khi đã đặt
        self.raise_exc: BaseException | None = None
        self.delay = 0.0          # U2 recheck: a slow gateway must not be cut by the router

    async def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.down:
            raise GatewayDown("ConnectionRefused")
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.payload is not FakeGateway._UNSET:
            return self.payload
        if self.garbled:
            return ["not", "a", "status"]      # a wrong-shaped gateway reply
        if self.refusal is not None and path == "/kite/browser/open" \
                and not (body or {}).get("hide") and not (body or {}).get("stop") \
                and not (body or {}).get("forget"):
            # The real gateway call raises ValueError with the gateway's
            # {"error": …} text on HTTP >= 400 (cli.py's gateway closure).
            raise ValueError(self.refusal)
        if path == "/kite/browser/status":
            return {"t": "status", "open": True, "background": True, "url": "https://www.kaggle.com/",
                    "title": "Kaggle", "blocked": "", "busy": False, "error": "",
                    "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]}
        if path == "/kite/browser/open" and not (body or {}).get("hide") \
                and not (body or {}).get("stop") and not (body or {}).get("forget"):
            return {"t": "status", "open": True, "background": False,
                    "url": (body or {}).get("url") or "https://www.kaggle.com/",
                    "title": "Kaggle", "blocked": "", "busy": False, "error": "", "workers": []}
        return {"t": "status", "open": False, "background": True, "url": "", "title": "",
                "blocked": "", "busy": False, "error": "", "workers": []}


def _router_client(*, signed_in: bool = True, state_dir=None):
    gateway, audited = FakeGateway(), []

    def auth(request):
        if not signed_in:
            raise HTTPException(401, "cần đăng nhập")
        return SimpleNamespace(user=SimpleNamespace(username="han"), ip="127.0.0.1")

    def audit(session, action, target="", ok=True, detail=None, **_kwargs):
        audited.append((action, target))

    ctx = SimpleNamespace(gateway=gateway)
    if state_dir is not None:
        ctx.state_dir = state_dir
    app = FastAPI()
    app.include_router(create_router(ctx, auth, audit))

    @app.exception_handler(GatewayDown)                     # the same 502 create_app returns
    async def gateway_down(_request, exc):
        return JSONResponse({"error": f"không gọi được gateway: {exc}"}, status_code=502)

    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)          # create_app's {"error": …} shape
    async def http_error(_request, exc):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code,
                            headers=getattr(exc, "headers", None))

    return TestClient(app, raise_server_exceptions=False), gateway, audited


def test_router_status_forwards_to_the_gateway():
    client, gateway, _audited = _router_client()
    response = client.get("/api/browser/status")
    assert response.status_code == 200, response.text
    assert response.json()["open"] is True and response.json()["background"] is True
    assert gateway.calls == [("GET", "/kite/browser/status", None)]


def test_router_status_needs_a_signed_in_owner():
    client, gateway, _audited = _router_client(signed_in=False)
    assert client.get("/api/browser/status").status_code == 401
    assert gateway.calls == []


def test_router_open_without_a_worker_opens_kaggle_home(tmp_path):
    """Creating the first Kaggle worker (or opening the Trình duyệt page) happens
    before any worker exists: POST /api/browser/open with no body opens kaggle.com
    through the gateway, audits it, and mirrors the running status into the store."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    response = client.post("/api/browser/open")
    assert response.status_code == 200, response.text
    assert response.json()["open"] is True and response.json()["url"] == "https://www.kaggle.com/"
    assert gateway.calls == [("POST", "/kite/browser/open", {})]
    assert audited == [("kaggle_browser_open", "")]
    assert BrowserStore(tmp_path).load()["status"] == "running"


def test_router_open_forwards_an_explicit_kaggle_url():
    client, gateway, audited = _router_client()
    response = client.post("/api/browser/open", json={"url": "https://www.kaggle.com/account/login"})
    assert response.status_code == 200, response.text
    assert gateway.calls == [("POST", "/kite/browser/open",
                              {"url": "https://www.kaggle.com/account/login"})]
    assert audited == [("kaggle_browser_open", "")]


def test_router_open_needs_a_signed_in_owner():
    client, gateway, audited = _router_client(signed_in=False)
    assert client.post("/api/browser/open").status_code == 401
    assert gateway.calls == [] and audited == []


def test_router_open_rejects_a_non_json_or_non_object_body():
    client, gateway, audited = _router_client()
    bad_json = client.post("/api/browser/open", content="not json",
                           headers={"Content-Type": "application/json"})
    assert bad_json.status_code == 400 and gateway.calls == [] and audited == []
    bad_url = client.post("/api/browser/open", json={"url": 42})
    assert bad_url.status_code == 400 and gateway.calls == [] and audited == []
    for non_object in ([1, 2], "https://www.kaggle.com/", 42):
        response = client.post("/api/browser/open", json=non_object)
        assert response.status_code == 400 and gateway.calls == [] and audited == []


def test_router_open_rejects_keys_other_than_url():
    """The open payload is built by the route, never forwarded raw: a stray
    ``{"stop": true}`` (or a ``worker`` key — notebooks open through
    ``POST /api/workers/{id}/browser``) is a 400, and nothing reaches the
    gateway."""
    client, gateway, audited = _router_client()
    for body in ({"stop": True}, {"hide": True}, {"forget": True}, {"worker": "kaggle-han"}):
        response = client.post("/api/browser/open", json=body)
        assert response.status_code == 400, body
        assert "url" in response.json()["error"]
    assert gateway.calls == [] and audited == []


def test_router_open_surfaces_a_gateway_refusal_with_its_reason(tmp_path):
    """A real failure is never swallowed: when the gateway refuses the open
    (a URL outside kaggle.com, Chromium failing to start) the route answers
    400 with the gateway's reason, and mirrors/audits nothing — the browser
    did not open."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.refusal = "trình duyệt Kite chỉ mở trang kaggle.com"
    response = client.post("/api/browser/open", json={"url": "https://example.com/"})
    assert response.status_code == 400
    assert response.json()["error"] == "trình duyệt Kite chỉ mở trang kaggle.com"
    assert gateway.calls == [("POST", "/kite/browser/open", {"url": "https://example.com/"})]
    assert audited == []
    assert BrowserStore(tmp_path).load()["status"] == "stopped"


def test_router_open_with_a_down_gateway_mirrors_nothing(tmp_path):
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.down = True
    assert client.post("/api/browser/open").status_code == 502
    assert audited == []
    assert BrowserStore(tmp_path).load()["status"] == "stopped"


def test_router_hide_and_stop_forward_and_audit():
    client, gateway, audited = _router_client()
    hidden = client.post("/api/browser/hide")
    assert hidden.status_code == 200, hidden.text
    assert hidden.json()["background"] is True
    stopped = client.post("/api/browser/stop")
    assert stopped.status_code == 200, stopped.text
    assert gateway.calls == [("POST", "/kite/browser/open", {"hide": True}),
                             ("POST", "/kite/browser/open", {"stop": True})]
    assert audited == [("kaggle_browser_hide", ""), ("kaggle_browser_stop", "")]


def test_router_forget_needs_an_explicit_confirmation():
    client, gateway, audited = _router_client()
    denied = client.post("/api/browser/forget", json={})
    assert denied.status_code == 400 and gateway.calls == [] and audited == []
    forgotten = client.post("/api/browser/forget", json={"confirm": True})
    assert forgotten.status_code == 200, forgotten.text
    assert gateway.calls == [("POST", "/kite/browser/open", {"forget": True})]
    assert audited == [("kaggle_browser_forget", "")]


def test_router_forget_rejects_a_non_json_body():
    client, gateway, _audited = _router_client()
    response = client.post("/api/browser/forget", content="not json", headers={"Content-Type": "application/json"})
    assert response.status_code == 400 and gateway.calls == []


def test_router_forget_rejects_a_string_confirmation():
    """``confirm`` must be the JSON boolean ``true``: the string ``"true"`` is not a
    confirmation, and nothing may reach the gateway on it."""
    client, gateway, _audited = _router_client()
    response = client.post("/api/browser/forget", json={"confirm": "true"})
    assert response.status_code == 400 and gateway.calls == []


def test_router_forget_with_a_down_gateway_changes_nothing(tmp_path):
    """A down gateway means Chromium was not stopped and the saved session was not deleted,
    so the stored login must stay: the router must not claim a forget it could not do."""
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.mark_logged_in("kaggle-han")
    store.open_notebook("hanle/kite-worker", "kaggle-han")
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.down = True
    response = client.post("/api/browser/forget", json={"confirm": True})
    assert response.status_code == 502 and audited == []
    state = BrowserStore(tmp_path).load()
    assert state["login"]["logged_in"] is True
    assert state["notebook"] == {
        "kernel": "hanle/kite-worker",
        "worker_id": "kaggle-han",
    }


def test_router_hide_and_stop_with_a_down_gateway_mirror_nothing(tmp_path):
    """Hide/stop mirror into the store only after the gateway call succeeds: a 502 must
    leave the stored status exactly as it was, with no audit row."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.down = True
    assert client.post("/api/browser/hide").status_code == 502
    assert client.post("/api/browser/stop").status_code == 502
    assert audited == []
    assert BrowserStore(tmp_path).load()["status"] == "stopped"


def _has_secret_key(value):
    """Any key named like a secret, anywhere in a response body (the same rule the store
    applies to its own file: ``browser_store.SECRET_KEY``)."""
    import re

    secret = re.compile(r"password|passwd|secret|token|cookie", re.IGNORECASE)
    if isinstance(value, dict):
        return any(
            secret.search(str(key)) or _has_secret_key(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_has_secret_key(item) for item in value)
    return False


def test_router_responses_never_carry_a_secret(tmp_path):
    """Probe: no router response — status, state, hide, stop, forget — may carry a key
    named like a secret. The screen token, the saved Kaggle session and the password
    never travel through these JSON bodies; the store snapshot only reports booleans
    (``vault_present``) and the auto-click switches."""
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    bodies = [
        client.get("/api/browser/status").json(),
        client.get("/api/browser/state").json(),
        client.post("/api/browser/open").json(),
        client.post("/api/browser/hide").json(),
        client.post("/api/browser/stop").json(),
        client.post("/api/browser/forget", json={"confirm": True}).json(),
    ]
    assert all(isinstance(body, dict) for body in bodies)
    for body in bodies:
        assert not _has_secret_key(body), body


def test_router_gateway_down_is_a_502():
    client, gateway, _audited = _router_client()
    gateway.down = True
    response = client.get("/api/browser/status")
    assert response.status_code == 502 and "không gọi được gateway" in response.json()["error"]


# ------------------------------------------------------------------ store wiring
def test_router_state_returns_stored_snapshot_and_refreshes_status(tmp_path):
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    body = client.get("/api/browser/state").json()
    # The fake gateway reports open=True with background=True (running, nobody
    # watching), so the store status is "hidden", not "running".
    assert body["status"] == "hidden"
    assert body["login"] == {"logged_in": False, "worker_id": "", "saved_at": 0.0}
    assert body["tabs"] == [] and body["active_tab_id"] is None and body["notebook"] is None
    assert body["vault_present"] is False and body["auto_click"] == {}
    # The refresh also persisted: the stored status is now hidden.
    assert BrowserStore(tmp_path).load()["status"] == "hidden"


def test_router_state_needs_a_signed_in_owner_and_a_state_dir(tmp_path):
    signed_out, _gateway, _audited = _router_client(signed_in=False, state_dir=tmp_path)
    assert signed_out.get("/api/browser/state").status_code == 401
    no_state, _gateway2, _audited2 = _router_client()
    assert no_state.get("/api/browser/state").status_code == 501


def test_router_hide_and_stop_mirror_status_into_the_store(tmp_path):
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    assert client.post("/api/browser/hide").status_code == 200
    assert BrowserStore(tmp_path).load()["status"] == "hidden"
    assert client.post("/api/browser/stop").status_code == 200
    assert BrowserStore(tmp_path).load()["status"] == "stopped"


def test_router_forget_clears_the_stored_login_and_notebook(tmp_path):
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.mark_logged_in("kaggle-han")
    store.open_notebook("hanle/kite-worker", "kaggle-han")
    assert store.load()["login"]["logged_in"] is True
    assert store.load()["notebook"] == {"kernel": "hanle/kite-worker",
                                         "worker_id": "kaggle-han"}
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    assert client.post("/api/browser/forget", json={"confirm": True}).status_code == 200
    state = BrowserStore(tmp_path).load()
    assert state["login"]["logged_in"] is False and state["notebook"] is None


# ------------------------------------------------------------------ Chromium executable (env, fake Playwright)
PROXY_ENV_NAMES = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                   "NO_PROXY", "no_proxy")


def _clear_proxy_env(monkeypatch):
    for name in PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _fake_playwright(monkeypatch, calls, *, fail_channel=False, fail_all=False):
    """A stand-in for ``playwright.async_api``: records launch calls, runs no Chromium."""
    class FakeChromium:
        async def launch(self, **kwargs):
            calls.append(kwargs)
            if fail_all or (fail_channel and kwargs.get("channel") == "chromium"):
                raise RuntimeError("no Chromium here")
            return "browser"

    class FakePlaywright:
        def __init__(self):
            self.chromium = FakeChromium()
            self.stopped = False

        async def stop(self):
            self.stopped = True

    playwright = FakePlaywright()

    async def start():
        return playwright

    module = ModuleType("playwright.async_api")
    module.async_playwright = lambda: SimpleNamespace(start=start)
    package = ModuleType("playwright")
    package.async_api = module
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", module)
    return playwright


def _isolate_browser_discovery(monkeypatch, tmp_path):
    """Point every Chromium discovery source at ``tmp_path`` (home, caches, PATH),
    so a real puppeteer/Playwright/PATH Chromium on the test machine never leaks
    into a fallback test. Tests then plant exactly the binaries they mean."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.delenv("PUPPETEER_CACHE_DIR", raising=False)
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))


def _fake_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-chromium")
    path.chmod(0o755)
    return path


def _fake_playwright_chromium(tmp_path, revision="9999") -> Path:
    return _fake_executable(
        tmp_path / ".cache" / "ms-playwright" / f"chromium-{revision}" / "chrome-linux" / "chrome")


def _fake_puppeteer_chrome(tmp_path, version="linux-156.0.8078.47") -> Path:
    return _fake_executable(
        tmp_path / ".cache" / "puppeteer" / "chrome" / version / "chrome-linux64" / "chrome")


def test_browser_executable_reads_and_trims_the_env(monkeypatch):
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert browser_executable() == "" and not browser_executable_ready()
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, "  /opt/chromium/chrome  ")
    assert browser_executable() == "/opt/chromium/chrome"


def test_browser_executable_ready_needs_an_executable_file(tmp_path, monkeypatch):
    binary = tmp_path / "chrome"
    binary.write_bytes(b"fake")
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(binary))
    assert not browser_executable_ready()
    binary.chmod(0o755)
    assert browser_executable_ready()
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(tmp_path / "missing"))
    assert not browser_executable_ready()


def test_launch_chromium_uses_the_env_executable(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    # Fallbacks exist too: a usable env binary still wins absolutely.
    _fake_playwright_chromium(tmp_path)
    _fake_puppeteer_chrome(tmp_path)
    env_binary = _fake_executable(tmp_path / "env-chrome")
    calls = []
    playwright = _fake_playwright(monkeypatch, calls)
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(env_binary))
    started, browser = asyncio.run(launch_chromium())
    assert (started, browser) == (playwright, "browser") and not playwright.stopped
    assert calls == [{"headless": True, "executable_path": str(env_binary),
                      "args": ["--disable-dev-shm-usage"]}]


def test_launch_chromium_without_env_keeps_the_channel_then_default_order(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    _fake_playwright_chromium(tmp_path)   # Playwright's own Chromium is installed
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium(headless=False))
    assert calls == [{"headless": False, "channel": "chromium", "args": ["--disable-dev-shm-usage"]}]

    calls = []
    _fake_playwright(monkeypatch, calls, fail_channel=True)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "channel": "chromium", "args": ["--disable-dev-shm-usage"]},
                     {"headless": True, "args": ["--disable-dev-shm-usage"]}]


def test_launch_chromium_stops_playwright_and_raises_when_launch_fails(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    # Env names a missing file and no fallback exists anywhere: the launch
    # still ends in Playwright's default attempt and fails loudly, exactly
    # the clear error the owner saw before the fallback chain existed.
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, "/khong/co/chromium")
    calls = []
    playwright = _fake_playwright(monkeypatch, calls, fail_all=True)
    with pytest.raises(RuntimeError, match="no Chromium here"):
        asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "channel": "chromium", "args": ["--disable-dev-shm-usage"]},
                     {"headless": True, "args": ["--disable-dev-shm-usage"]}]
    assert playwright.stopped


# ------------------------------------------------------------------ Chromium fallback chain (vòng 3, sự cố 04/12)
def test_resolve_browser_executable_env_wins_over_every_fallback(monkeypatch, tmp_path):
    _isolate_browser_discovery(monkeypatch, tmp_path)
    _fake_playwright_chromium(tmp_path)
    _fake_puppeteer_chrome(tmp_path)
    _fake_executable(tmp_path / "bin" / "chromium")
    env_binary = _fake_executable(tmp_path / "env-chrome")
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(env_binary))
    assert resolve_browser_executable() == (str(env_binary), "env")


def test_resolve_browser_executable_prefers_playwright_default_over_puppeteer(monkeypatch, tmp_path):
    _isolate_browser_discovery(monkeypatch, tmp_path)
    _fake_playwright_chromium(tmp_path)
    _fake_puppeteer_chrome(tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    # "" path: Playwright launches its own Chromium (channel, then default).
    assert resolve_browser_executable() == ("", "playwright")


def test_launch_chromium_without_env_or_playwright_uses_newest_puppeteer(monkeypatch, tmp_path, capsys):
    """The 04/12 incident: web started without KITE_BROWSER_EXECUTABLE and
    Playwright's chromium_headless_shell was absent, while a puppeteer Chrome
    sat on the machine unused. The launch must pick the newest executable
    puppeteer Chrome instead of dying on Playwright's missing download."""
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    _fake_puppeteer_chrome(tmp_path, "linux-140.0.7339.0")
    newest = _fake_puppeteer_chrome(tmp_path, "linux-156.0.8078.47")
    # A newer-looking but non-executable file must never be chosen.
    broken = tmp_path / ".cache" / "puppeteer" / "chrome" / "linux-999.0.0.0" / "chrome-linux64" / "chrome"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"not executable")
    broken.chmod(0o644)
    assert resolve_browser_executable() == (str(newest), "puppeteer")
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "executable_path": str(newest),
                      "args": ["--disable-dev-shm-usage"]}]
    logged = capsys.readouterr().err
    assert "puppeteer" in logged and str(newest) in logged


def test_launch_chromium_env_pointing_to_a_missing_file_falls_back(monkeypatch, tmp_path, capsys):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    puppeteer = _fake_puppeteer_chrome(tmp_path)
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(tmp_path / "da-bi-xoa" / "chrome"))
    assert resolve_browser_executable() == (str(puppeteer), "puppeteer")
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "executable_path": str(puppeteer),
                      "args": ["--disable-dev-shm-usage"]}]
    logged = capsys.readouterr().err
    assert "KITE_BROWSER_EXECUTABLE" in logged and "puppeteer" in logged


def test_launch_chromium_env_pointing_to_a_non_executable_file_falls_back(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    puppeteer = _fake_puppeteer_chrome(tmp_path)
    env_binary = tmp_path / "env-chrome"
    env_binary.write_bytes(b"not executable")
    env_binary.chmod(0o644)
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(env_binary))
    assert resolve_browser_executable() == (str(puppeteer), "puppeteer")
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "executable_path": str(puppeteer),
                      "args": ["--disable-dev-shm-usage"]}]


def test_resolve_browser_executable_falls_back_to_path_chromium(monkeypatch, tmp_path):
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    google = _fake_executable(tmp_path / "bin" / "google-chrome")
    assert resolve_browser_executable() == (str(google), "path")
    # chromium wins over google-chrome when both are on PATH (listed order).
    chromium = _fake_executable(tmp_path / "bin" / "chromium")
    assert resolve_browser_executable() == (str(chromium), "path")


def test_resolve_browser_executable_with_nothing_anywhere_is_none(monkeypatch, tmp_path):
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert resolve_browser_executable() == ("", "none")
    # A Playwright directory without an executable binary is not a Chromium:
    # a half-finished `playwright install` must not count as present.
    (tmp_path / ".cache" / "ms-playwright" / "chromium-1243").mkdir(parents=True)
    assert resolve_browser_executable() == ("", "none")


def test_resolve_browser_executable_survives_an_undeterminable_home(monkeypatch, tmp_path):
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)

    def no_home(cls):
        raise RuntimeError("Could not determine home directory")

    monkeypatch.setattr(Path, "home", classmethod(no_home))
    assert resolve_browser_executable() == ("", "none")
    chromium = _fake_executable(tmp_path / "bin" / "chromium")
    assert resolve_browser_executable() == (str(chromium), "path")


def test_launch_chromium_fallback_launch_still_gets_the_env_proxy(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    puppeteer = _fake_puppeteer_chrome(tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "executable_path": str(puppeteer),
                      "args": ["--disable-dev-shm-usage"],
                      "proxy": {"server": "http://proxy.example:3128"}}]


# ------------------------------------------------------------------ Chromium proxy (env, fake Playwright)
def test_browser_proxy_is_none_without_env(monkeypatch):
    _clear_proxy_env(monkeypatch)
    assert browser_proxy() is None
    # NO_PROXY alone never invents a proxy.
    monkeypatch.setenv("NO_PROXY", "localhost")
    assert browser_proxy() is None


def test_launch_chromium_passes_env_proxy_to_the_executable_launch(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    env_binary = _fake_executable(tmp_path / "env-chrome")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(env_binary))
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "executable_path": str(env_binary),
                      "args": ["--disable-dev-shm-usage"],
                      "proxy": {"server": "http://proxy.example:3128"}}]


def test_launch_chromium_passes_env_proxy_to_channel_and_fallback(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    _fake_playwright_chromium(tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
    calls = []
    _fake_playwright(monkeypatch, calls, fail_channel=True)
    asyncio.run(launch_chromium())
    proxy = {"server": "http://proxy.example:3128"}
    assert calls == [{"headless": True, "channel": "chromium",
                      "args": ["--disable-dev-shm-usage"], "proxy": proxy},
                     {"headless": True, "args": ["--disable-dev-shm-usage"], "proxy": proxy}]


def test_launch_chromium_without_proxy_env_passes_no_proxy(monkeypatch, tmp_path):
    _clear_proxy_env(monkeypatch)
    _isolate_browser_discovery(monkeypatch, tmp_path)
    _fake_playwright_chromium(tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    calls = []
    _fake_playwright(monkeypatch, calls)
    asyncio.run(launch_chromium())
    assert calls == [{"headless": True, "channel": "chromium",
                      "args": ["--disable-dev-shm-usage"]}]
    assert "proxy" not in calls[0]


def test_browser_proxy_prefers_https_then_http_and_skips_blank(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("http_proxy", "http://http-lower.example:8080")
    monkeypatch.setenv("HTTP_PROXY", "http://http-upper.example:8080")
    assert browser_proxy() == {"server": "http://http-upper.example:8080"}
    monkeypatch.setenv("https_proxy", "http://https-lower.example:3128")
    assert browser_proxy() == {"server": "http://https-lower.example:3128"}
    monkeypatch.setenv("HTTPS_PROXY", "http://https-upper.example:3128")
    assert browser_proxy() == {"server": "http://https-upper.example:3128"}
    # A blank value is unset: it falls through to the next name.
    monkeypatch.setenv("HTTPS_PROXY", "   ")
    assert browser_proxy() == {"server": "http://https-lower.example:3128"}


def test_browser_proxy_passes_no_proxy_as_bypass(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setenv("no_proxy", "localhost,127.0.0.1")
    assert browser_proxy() == {"server": "http://proxy.example:3128",
                               "bypass": "localhost,127.0.0.1"}
    monkeypatch.setenv("NO_PROXY", "example.com")
    assert browser_proxy() == {"server": "http://proxy.example:3128",
                               "bypass": "example.com"}


def test_browser_proxy_splits_credentials_out_of_the_server(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://user:p%40ss@proxy.example:3128")
    proxy = browser_proxy()
    assert proxy == {"server": "http://proxy.example:3128",
                     "username": "user", "password": "p@ss"}
    assert "p@ss" not in proxy["server"] and "user" not in proxy["server"]


def test_browser_proxy_accepts_a_schemeless_value(monkeypatch):
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "proxy.example:3128")
    assert browser_proxy() == {"server": "http://proxy.example:3128"}


def test_browser_error_log_never_carries_proxy_credentials(capsys):
    from poc.kaggle_worker import browser as browser_module

    browser_module._log_browser_error(
        "launch failed",
        RuntimeError("cannot reach http://user:secretpass@proxy.example:3128"))
    logged = capsys.readouterr().err
    assert "secretpass" not in logged and "user:secretpass" not in logged
    assert "proxy.example:3128" in logged


def test_launch_chromium_times_out_on_a_hanging_binary(tmp_path, monkeypatch):
    # A binary that hangs instead of starting must fail with a clear timeout,
    # not wedge the caller (the v4 review probe hung >100 s here).
    pytest.importorskip("playwright")
    import time

    hang = tmp_path / "chrome"
    hang.write_text("#!/bin/sh\nsleep 60\n")
    hang.chmod(0o755)
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(hang))
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="không khởi động trong"):
        asyncio.run(launch_chromium(timeout=10))
    assert time.monotonic() - started < 45


def test_ensure_times_out_on_a_hanging_launch_and_close_returns(tmp_path):
    # ensure() holds the browser lock while launching: the launch bound must
    # release it with a clear error so close() is never stuck behind a hang.
    import time

    async def hang():
        await asyncio.sleep(60)

    browser = KiteBrowser(tmp_path, start=hang, launch_timeout_seconds=1)

    async def scenario():
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="quá 1 giây"):
            await browser.ensure()
        assert time.monotonic() - started < 10
        assert "quá 1 giây" in browser.error
        await asyncio.wait_for(browser.close(), timeout=5)

    asyncio.run(scenario())


def test_browser_missing_accepts_the_env_executable(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    pytest.importorskip("cryptography")
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert browser_missing() == "Chromium của Playwright"

    binary = tmp_path / "chrome"
    binary.write_bytes(b"fake")
    binary.chmod(0o755)
    monkeypatch.setenv(BROWSER_EXECUTABLE_ENV, str(binary))
    assert browser_missing() == ""

    binary.chmod(0o644)
    # Env set but unusable and no fallback anywhere: doctor names the env,
    # the actionable fix. A Playwright directory without a binary (a
    # half-finished install) is not a fallback.
    assert browser_missing() == f"KITE_BROWSER_EXECUTABLE không thực thi được: {binary}"
    (tmp_path / ".cache" / "ms-playwright" / "chromium-1243").mkdir(parents=True)
    assert browser_missing() == f"KITE_BROWSER_EXECUTABLE không thực thi được: {binary}"
    # Once a real Playwright Chromium binary exists, launch falls back to it:
    # doctor must agree with launch instead of still reporting the bad env.
    _fake_playwright_chromium(tmp_path, "1243")
    assert browser_missing() == ""
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert browser_missing() == ""


def test_browser_missing_accepts_fallback_chromiums(tmp_path, monkeypatch):
    pytest.importorskip("playwright")
    pytest.importorskip("cryptography")
    _isolate_browser_discovery(monkeypatch, tmp_path)
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert browser_missing() == "Chromium của Playwright"
    # Puppeteer cache alone is enough (the 04/12 machine): doctor green,
    # because launch will use it.
    _fake_puppeteer_chrome(tmp_path)
    assert browser_missing() == ""

    _isolate_browser_discovery(monkeypatch, tmp_path / "path-only")
    monkeypatch.delenv(BROWSER_EXECUTABLE_ENV, raising=False)
    assert browser_missing() == "Chromium của Playwright"
    _fake_executable(tmp_path / "path-only" / "bin" / "chromium-browser")
    assert browser_missing() == ""


# ------------------------------------------------------------------ U2 attacks (Pha 4, Unit lane U2)
def test_browser_proxy_malformed_port_never_carries_credentials(monkeypatch):
    """A proxy whose port does not parse (non-numeric, out of range) is handed
    to Playwright so the launch fails loudly — but the ``server`` must still
    never carry the credentials, or anything built from it could leak them."""
    _clear_proxy_env(monkeypatch)
    for raw in ("http://user:secretpass@proxy.example:abc",
                "http://user:secretpass@proxy.example:99999"):
        monkeypatch.setenv("HTTPS_PROXY", raw)
        proxy = browser_proxy()
        assert proxy is not None and "secretpass" not in proxy["server"], proxy
        assert "user" not in proxy["server"] and "proxy.example" in proxy["server"]
    # Even a password carrying an unencoded @ (userinfo ends at the last @)
    # leaves no fragment behind in the server string.
    monkeypatch.setenv("HTTPS_PROXY", "http://user:p@ss@proxy.example:abc")
    assert browser_proxy() == {"server": "http://proxy.example:abc"}


def test_browser_proxy_port_zero_is_kept_not_dropped(monkeypatch):
    """Port 0 is invalid for a proxy: it must stay in the server string so the
    launch fails loudly as written, never silently become the default port."""
    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:0")
    assert browser_proxy() == {"server": "http://proxy.example:0"}


def test_router_garbled_gateway_reply_is_a_502(tmp_path):
    """A gateway that answers with the wrong shape (valid JSON, not a status
    object) is a gateway malfunction: every browser route answers 502 —
    never a 500, never the garbled shape forwarded to the page — and mirrors
    and audits nothing."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.garbled = True
    assert client.get("/api/browser/status").status_code == 502
    assert client.post("/api/browser/open").status_code == 502
    assert client.post("/api/browser/hide").status_code == 502
    assert client.post("/api/browser/stop").status_code == 502
    assert client.post("/api/browser/forget", json={"confirm": True}).status_code == 502
    assert audited == []
    assert BrowserStore(tmp_path).load()["status"] == "stopped"


def test_router_open_dict_refusal_surfaces_the_real_reason():
    """The gateway call can raise ValueError carrying the gateway's
    ``{"error": {"message": …}}`` body: the 400 must carry that message,
    never a dict repr presented as the reason."""
    client, gateway, audited = _router_client()
    gateway.refusal = {"error": {"message": "trình duyệt Kite chỉ mở trang kaggle.com"}}
    response = client.post("/api/browser/open", json={"url": "https://example.com/"})
    assert response.status_code == 400
    assert response.json()["error"] == "trình duyệt Kite chỉ mở trang kaggle.com"
    assert audited == []


def test_router_open_empty_or_null_url_opens_kaggle_home():
    """An empty or null ``url`` means "no url", exactly like an absent one —
    the payload to the gateway is ``{}`` and kaggle.com opens (the gateway's
    own open_page defaults the same way)."""
    client, gateway, _audited = _router_client()
    for body in ({"url": ""}, {"url": None}):
        response = client.post("/api/browser/open", json=body)
        assert response.status_code == 200, body
        assert gateway.calls[-1] == ("POST", "/kite/browser/open", {})


class _U2FakeCDP:
    def on(self, *args):
        pass

    async def send(self, *args):
        pass


class _U2FakePage:
    def __init__(self):
        self.url = "about:blank"
        self.main_frame = object()
        self.goto_urls: list[str] = []

    def on(self, *args):
        pass

    async def title(self):
        return "Kaggle"

    async def goto(self, url, wait_until=None, timeout=None):
        self.goto_urls.append(url)
        self.url = url


class _U2FakeContext:
    def __init__(self, page):
        self._page = page

    async def route(self, *args):
        pass

    async def new_page(self):
        return self._page

    async def storage_state(self):
        return {"cookies": []}

    async def new_cdp_session(self, page):
        return _U2FakeCDP()

    async def close(self):
        pass


class _U2FakeHandle:
    def __init__(self, page, *, fail_context=False):
        self._page = page
        self.fail_context = fail_context

    async def new_context(self, **kwargs):
        if self.fail_context:
            raise RuntimeError("context boom")
        return _U2FakeContext(self._page)

    async def close(self):
        pass


class _U2FakePlaywright:
    def __init__(self):
        self.stopped = False

    async def stop(self):
        self.stopped = True


def test_ensure_setup_failure_stops_playwright_and_retries_clean(tmp_path):
    """Chromium launches but setting the browser up fails (the process died
    at once, a saved session Playwright refuses): ensure() must stop the
    driver instead of leaking it behind half-set state, fail with the clear
    sentence, and let the next ensure() retry from a clean slate."""
    page = _U2FakePage()
    playwright = _U2FakePlaywright()
    starts = []

    async def start_bad():
        starts.append(1)
        return playwright, _U2FakeHandle(page, fail_context=True)

    browser = KiteBrowser(tmp_path, start=start_bad)

    async def scenario():
        with pytest.raises(RuntimeError, match="Không bật được Chromium"):
            await browser.ensure()
        assert playwright.stopped
        assert browser.page is None and browser._pw is None and browser._browser is None
        assert "Không bật được Chromium" in browser.error

        async def start_good():
            starts.append(1)
            return _U2FakePlaywright(), _U2FakeHandle(page)

        browser._start = start_good
        assert await browser.ensure() is page
        assert browser.error == "" and len(starts) == 2

    asyncio.run(scenario())


def test_launch_budget_covers_a_cold_start(tmp_path):
    # A cold start (Playwright driver + Chromium + fontconfig/NSS not yet in
    # the page cache) measured 31-39 s on a weak machine, past the old 30 s
    # budget: the launch budget must leave real headroom over that.
    assert LAUNCH_TIMEOUT_SECONDS >= 90.0
    assert KiteBrowser(tmp_path).launch_timeout_seconds == LAUNCH_TIMEOUT_SECONDS


def test_ensure_retries_once_after_a_slow_cold_start(tmp_path):
    # The first launch after a machine restart can exceed the budget while
    # the cache is cold; the retry (warm cache) starts. ensure() must retry
    # once on a launch timeout instead of failing the owner's first open.
    page = _U2FakePage()
    calls = []

    async def cold_then_warm():
        calls.append(1)
        if len(calls) == 1:
            await asyncio.sleep(1.0)          # 2x the 0.5 s test budget
        return _U2FakePlaywright(), _U2FakeHandle(page)

    browser = KiteBrowser(tmp_path, start=cold_then_warm, launch_timeout_seconds=0.5)

    async def scenario():
        assert await browser.ensure() is page
        assert len(calls) == 2
        assert browser.error == ""

    asyncio.run(scenario())


def test_ensure_gives_up_after_two_timed_out_launches(tmp_path):
    # A binary that truly hangs must still fail clearly after the bounded
    # retry — never hold ensure()'s lock (and close()) forever.
    import time

    calls = []

    async def hang():
        calls.append(1)
        await asyncio.sleep(60)

    browser = KiteBrowser(tmp_path, start=hang, launch_timeout_seconds=0.3)

    async def scenario():
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="quá 0.3 giây"):
            await browser.ensure()
        assert len(calls) == 2
        assert time.monotonic() - started < 5
        assert "quá 0.3 giây" in browser.error
        await asyncio.wait_for(browser.close(), timeout=5)

    asyncio.run(scenario())


def test_concurrent_opens_are_serialized_and_leave_no_error(tmp_path):
    """Two opens racing on the same page (the page mounting twice, a double
    retry) make Chromium interrupt the first navigation; the loser must not
    leave a navigation error on a page that loaded fine. Opens serialize:
    both land, the final status is clean."""
    page = _U2FakePage()
    gate = asyncio.Event()
    inflight: list[str] = []

    async def goto(url, wait_until=None, timeout=None):
        if inflight:
            raise RuntimeError("Navigation interrupted by another navigation")
        inflight.append(url)
        page.goto_urls.append(url)
        await gate.wait()
        inflight.clear()
        page.url = url

    page.goto = goto

    async def start():
        return _U2FakePlaywright(), _U2FakeHandle(page)

    browser = KiteBrowser(tmp_path, start=start)

    async def scenario():
        first = asyncio.create_task(browser.open("https://www.kaggle.com/"))
        await asyncio.sleep(0.05)
        second = asyncio.create_task(browser.open("https://www.kaggle.com/"))
        await asyncio.sleep(0.05)
        gate.set()
        one, two = await asyncio.gather(first, second)
        assert one["error"] == "" and two["error"] == "" and browser.error == ""
        assert page.goto_urls == ["https://www.kaggle.com/", "https://www.kaggle.com/"]

    asyncio.run(scenario())


def test_open_after_hide_resumes_the_screencast_for_a_viewer(tmp_path):
    """A hide that races ahead of an explicit open (the previous mount's
    delayed hide arriving after a new viewer connected) must not leave a
    watched screen frozen: open() shows the browser again and restarts
    the screencast while a viewer is present."""
    page = _U2FakePage()

    async def start():
        return _U2FakePlaywright(), _U2FakeHandle(page)

    browser = KiteBrowser(tmp_path, start=start)

    async def scenario():
        await browser.open("https://www.kaggle.com/")

        async def send(_message):
            pass

        viewer = await browser.add_viewer(send)
        await browser.hide()
        assert browser._casting is False and browser.background is True
        status = await browser.open("https://www.kaggle.com/")
        assert browser._casting is True and status["background"] is False
        await browser.remove_viewer(viewer)

    asyncio.run(scenario())


def test_vault_error_clears_after_a_clean_save_and_load(tmp_path):
    """A damaged saved session sets the vault error the status reports; once
    the owner signs in again and a clean session is saved (and read back),
    the error must clear instead of sticking in every status forever."""
    vault = Vault(tmp_path / "browser_key", tmp_path / "kaggle.bin")
    assert vault.save({"cookies": [1]})
    raw = bytearray((tmp_path / "kaggle.bin").read_bytes())
    raw[-1] ^= 1
    (tmp_path / "kaggle.bin").write_bytes(bytes(raw))
    assert vault.load() is None and vault.error
    assert vault.save({"cookies": [2]})
    assert vault.error is None
    assert vault.load() == {"cookies": [2]} and vault.error is None


def test_viewer_pump_ends_quietly_when_the_socket_is_gone():
    """A viewer whose socket died mid-send ends its pump quietly instead of
    dying with an exception nobody retrieves."""
    async def bad_send(_message):
        raise ConnectionError("socket gone")

    viewer = Viewer(bad_send)
    viewer.offer("status", "{}")
    asyncio.run(asyncio.wait_for(viewer.pump(), timeout=5))


def test_input_click_count_is_never_negative(tmp_path):
    """A crafted mouse message with a negative click count is clamped to a
    single click, never handed to Playwright as a negative count."""
    page = _U2FakePage()
    clicks: list[int] = []

    class Mouse:
        async def move(self, x, y):
            pass

        async def down(self, button=None, click_count=None):
            clicks.append(click_count)

        async def up(self, button=None, click_count=None):
            pass

        async def wheel(self, dx, dy):
            pass

    page.mouse = Mouse()

    async def start():
        return _U2FakePlaywright(), _U2FakeHandle(page)

    browser = KiteBrowser(tmp_path, start=start)

    async def scenario():
        await browser.ensure()
        await browser.command({"t": "mouse", "a": "down", "x": 10, "y": 10, "c": -2})
        assert clicks == [1]

    asyncio.run(scenario())


# ---------------------------------------------------------------- A1: hợp đồng API Trình duyệt
# Lane API A1 (Pha 4 vòng 3): khóa schema + mã trạng thái + không rò secret
# của /api/browser/{status,open,hide,stop,forget,state} ở tầng router.
# Ngưỡng đăng ký: 0 endpoint 500 cho dữ liệu hợp lệ, 0 secret rò, mã đúng
# hợp đồng (400/401/405/502). CSRF thật trên app đầy đủ khóa ở test_web.py.


def _a1_assert_browser_status_schema(body):
    """Hình dạng trạng thái gateway (KiteBrowser.status) mà FE dùng chung."""
    assert isinstance(body, dict), body
    assert set(body) == {"t", "open", "background", "url", "title", "blocked",
                         "busy", "error", "workers"}, body
    assert body["t"] == "status"
    assert isinstance(body["open"], bool)
    assert isinstance(body["background"], bool)
    assert isinstance(body["busy"], bool)
    for key in ("url", "title", "blocked", "error"):
        assert isinstance(body[key], str), (key, body)
    assert isinstance(body["workers"], list)
    for worker in body["workers"]:
        assert set(worker) == {"id", "kernel", "auto"}, worker
        assert isinstance(worker["id"], str) and isinstance(worker["kernel"], str)
        assert isinstance(worker["auto"], bool)


def _a1_assert_error_shape(response, status):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}, body
    assert isinstance(body["error"], str) and body["error"]


def test_a1_router_status_and_actions_schema_exact(tmp_path):
    """status/open/hide/stop/forget đều trả đúng schema trạng thái, đủ
    trường đúng kiểu, không thừa không thiếu khóa."""
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    _a1_assert_browser_status_schema(client.get("/api/browser/status").json())
    _a1_assert_browser_status_schema(client.post("/api/browser/open").json())
    _a1_assert_browser_status_schema(client.post("/api/browser/hide").json())
    _a1_assert_browser_status_schema(client.post("/api/browser/stop").json())
    _a1_assert_browser_status_schema(
        client.post("/api/browser/forget", json={"confirm": True}).json())


def test_a1_router_malformed_gateway_payloads_are_502(tmp_path):
    """Gateway trả JSON đúng cú pháp nhưng sai hình dạng (null/chuỗi/số/
    bool — danh sách đã khóa ở test_router_garbled_gateway_reply_is_a_502):
    mọi route 502, không audit, không mirror, quên đăng nhập không xóa
    phiên đã lưu khi gateway không xác nhận được."""
    for payload in (None, "trang thai", 42, True):
        client, gateway, audited = _router_client(state_dir=tmp_path)
        gateway.payload = payload
        _a1_assert_error_shape(client.get("/api/browser/status"), 502)
        _a1_assert_error_shape(client.post("/api/browser/open"), 502)
        _a1_assert_error_shape(client.post("/api/browser/hide"), 502)
        _a1_assert_error_shape(client.post("/api/browser/stop"), 502)
        _a1_assert_error_shape(client.post("/api/browser/forget", json={"confirm": True}), 502)
        assert audited == [], payload
        assert BrowserStore(tmp_path).load()["status"] == "stopped", payload

    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.mark_logged_in("kaggle-han")
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.payload = None
    _a1_assert_error_shape(client.post("/api/browser/forget", json={"confirm": True}), 502)
    assert audited == []
    assert BrowserStore(tmp_path).load()["login"]["logged_in"] is True


def test_a1_router_secret_keys_are_stripped_from_gateway_reports(tmp_path):
    """Trạng thái gateway mang khóa bí mật (token màn hình, api_key lồng
    trong workers, secret lồng sâu) không được lọt ra response: khóa bí
    mật bị cắt ở mọi độ sâu, trường hợp lệ giữ nguyên."""
    client, gateway, _audited = _router_client(state_dir=tmp_path)
    gateway.payload = {
        "t": "status", "open": True, "background": False,
        "url": "https://www.kaggle.com/", "title": "Kaggle", "blocked": "",
        "busy": False, "error": "", "token": "MARKER-TOKEN-123",
        "meta": {"note": "ghi chu", "password": "MARKER-PW-456",
                 "nested": {"cookie": "MARKER-COOKIE-789"}},
        "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker",
                     "auto": False, "api_key": "MARKER-KEY-321"}],
    }
    for response in (client.get("/api/browser/status"),
                     client.post("/api/browser/open"),
                     client.post("/api/browser/hide"),
                     client.post("/api/browser/stop"),
                     client.post("/api/browser/forget", json={"confirm": True})):
        assert response.status_code == 200, response.text
        for marker in ("MARKER-TOKEN-123", "MARKER-PW-456", "MARKER-COOKIE-789", "MARKER-KEY-321"):
            assert marker not in response.text
        body = response.json()
        assert not _has_secret_key(body), body
        assert body["open"] is True and body["url"] == "https://www.kaggle.com/"
        assert body["workers"] == [{"id": "kaggle-han", "kernel": "hanle/kite-worker",
                                     "auto": False}]
        assert body["meta"] == {"note": "ghi chu", "nested": {}}


def test_a1_router_gateway_refusal_is_400_on_every_route(tmp_path):
    """Gateway từ chối (ValueError mang lý do của gateway) là 400 kèm đúng
    lý do ở mọi route — kể cả status/hide/stop/forget — không audit,
    không mirror."""
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.mark_logged_in("kaggle-han")
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.raise_exc = ValueError("gateway từ chối: lý do kiểm thử")
    for response in (client.get("/api/browser/status"),
                     client.post("/api/browser/open"),
                     client.post("/api/browser/hide"),
                     client.post("/api/browser/stop"),
                     client.post("/api/browser/forget", json={"confirm": True})):
        _a1_assert_error_shape(response, 400)
        assert response.json()["error"] == "gateway từ chối: lý do kiểm thử"
    assert audited == []
    state = BrowserStore(tmp_path).load()
    assert state["status"] == "stopped"
    assert state["login"]["logged_in"] is True


def test_a1_router_open_body_matrix_more():
    """Body sai kiểu ở /open là 400 không 500 và không chạm gateway; url
    chuỗi lạ (toàn khoảng trắng) được chuyển nguyên văn — gateway là nơi
    quyết định URL nào mở được, web không nhân đôi luật allowed_url."""
    client, gateway, audited = _router_client()
    for body in ({"url": True}, {"url": ["https://www.kaggle.com/"]}, {"url": {"a": 1}}):
        _a1_assert_error_shape(client.post("/api/browser/open", json=body), 400)
    for raw in (" ", "{", "null"):
        _a1_assert_error_shape(
            client.post("/api/browser/open", content=raw,
                        headers={"Content-Type": "application/json"}), 400)
    assert gateway.calls == [] and audited == []

    response = client.post("/api/browser/open", json={"url": "   "})
    assert response.status_code == 200, response.text
    assert gateway.calls == [("POST", "/kite/browser/open", {"url": "   "})]


def test_a1_router_hide_stop_ignore_request_body(tmp_path):
    """hide/stop không nhận body: payload gửi gateway dựng tại route nên
    body rác hay cờ lạ trong body không đổi được hành vi (không lọt cờ)."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    hidden = client.post("/api/browser/hide", content="not json",
                         headers={"Content-Type": "application/json"})
    assert hidden.status_code == 200, hidden.text
    stopped = client.post("/api/browser/stop", json={"stop": False, "forget": True})
    assert stopped.status_code == 200, stopped.text
    assert gateway.calls == [("POST", "/kite/browser/open", {"hide": True}),
                             ("POST", "/kite/browser/open", {"stop": True})]
    assert audited == [("kaggle_browser_hide", ""), ("kaggle_browser_stop", "")]


def test_a1_router_state_gateway_down_returns_stored_state(tmp_path):
    """GET /state khi gateway sập hoặc trả lời lạ hình dạng: trả trạng thái
    đã lưu nguyên trạng (200), không ghi đè status đã lưu bằng suy đoán."""
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.set_status("running")
    store.mark_logged_in("kaggle-han")

    client, gateway, _audited = _router_client(state_dir=tmp_path)
    gateway.down = True
    response = client.get("/api/browser/state")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    assert response.json()["login"]["logged_in"] is True

    client, gateway, _audited = _router_client(state_dir=tmp_path)
    gateway.payload = ["garbled"]
    response = client.get("/api/browser/state")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "running"
    assert BrowserStore(tmp_path).load()["status"] == "running"


def test_a1_router_state_schema_and_no_vault_leak(tmp_path):
    """GET /state đúng schema khôi phục và không rò nội dung vault hay
    khóa bí mật trong file trạng thái (chỉ vault_present boolean)."""
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.vault.data_file.parent.mkdir(parents=True, exist_ok=True)
    store.vault.data_file.write_bytes(b"MARKER-VAULT-BYTES")
    store.file.parent.mkdir(parents=True, exist_ok=True)
    store.file.write_text(json.dumps({
        "version": 1, "status": "running", "token": "MARKER-STATE-TOKEN",
        "login": {"logged_in": True, "worker_id": "kaggle-han", "saved_at": 1.0},
        "tabs": [], "active_tab_id": None, "notebook": None,
    }), encoding="utf-8")

    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    response = client.get("/api/browser/state")
    assert response.status_code == 200, response.text
    assert "MARKER-VAULT-BYTES" not in response.text
    assert "MARKER-STATE-TOKEN" not in response.text
    body = response.json()
    assert set(body) == {"version", "status", "login", "tabs", "active_tab_id",
                         "notebook", "vault_present", "auto_click"}, body
    assert isinstance(body["version"], int)
    assert body["status"] in ("stopped", "running", "hidden")
    assert set(body["login"]) == {"logged_in", "worker_id", "saved_at"}
    assert isinstance(body["login"]["logged_in"], bool)
    assert isinstance(body["login"]["worker_id"], str)
    assert isinstance(body["login"]["saved_at"], (int, float))
    assert isinstance(body["tabs"], list)
    assert body["active_tab_id"] is None or isinstance(body["active_tab_id"], str)
    assert body["notebook"] is None or isinstance(body["notebook"], dict)
    assert body["vault_present"] is True
    assert isinstance(body["auto_click"], dict)
    assert all(isinstance(value, bool) for value in body["auto_click"].values())
    assert not _has_secret_key(body), body


def test_a1_router_wrong_methods_are_405():
    """Sai phương thức trên route có thật là 405 kèm Allow, thân lỗi đúng
    hình {"error": …}."""
    client, gateway, _audited = _router_client()
    cases = [
        ("GET", "/api/browser/open", "POST"),
        ("POST", "/api/browser/status", "GET"),
        ("DELETE", "/api/browser/status", "GET"),
        ("PUT", "/api/browser/hide", "POST"),
        ("PATCH", "/api/browser/stop", "POST"),
        ("GET", "/api/browser/forget", "POST"),
        ("POST", "/api/browser/state", "GET"),
    ]
    for method, path, allow in cases:
        response = client.request(method, path)
        _a1_assert_error_shape(response, 405)
        assert allow in response.headers.get("allow", ""), (method, path, response.headers)
    assert gateway.calls == []


def test_a1_router_error_bodies_are_error_objects():
    """Mọi lỗi của router (401/400/502) đều là {"error": "<lý do>"} đúng
    một khóa, không lộ chi tiết nội bộ."""
    signed_out, _gateway, _audited = _router_client(signed_in=False)
    _a1_assert_error_shape(signed_out.get("/api/browser/status"), 401)
    _a1_assert_error_shape(signed_out.post("/api/browser/open"), 401)

    client, gateway, _audited = _router_client()
    _a1_assert_error_shape(client.post("/api/browser/forget", json={}), 400)
    gateway.down = True
    _a1_assert_error_shape(client.get("/api/browser/status"), 502)
    _a1_assert_error_shape(client.post("/api/browser/stop"), 502)


def test_a1_router_unexpected_gateway_exception_is_502(tmp_path):
    """Lời gọi gateway ném lỗi bất ngờ (không phải GatewayDown/ValueError —
    vd closure gateway vỡ vì gateway trả thân lỗi lạ hình dạng): mọi route
    browser là 502 {"error": …}, không bao giờ 500, không audit/mirror.
    Gateway sập theo hợp đồng là 502; một exception lạ từ phía gateway vẫn
    là gateway không trả lời được, không phải lỗi của web."""
    store = BrowserStore(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
    store.mark_logged_in("kaggle-han")
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.raise_exc = RuntimeError("MARKER-INTERNAL-DETAIL")
    for response in (client.get("/api/browser/status"),
                     client.post("/api/browser/open"),
                     client.post("/api/browser/hide"),
                     client.post("/api/browser/stop"),
                     client.post("/api/browser/forget", json={"confirm": True})):
        _a1_assert_error_shape(response, 502)
        assert "MARKER-INTERNAL-DETAIL" not in response.text
    assert audited == []
    state = BrowserStore(tmp_path).load()
    assert state["status"] == "stopped"
    assert state["login"]["logged_in"] is True


# ------------------------------------------------------------------ A1: app thật (create_app, auth+CSRF thật)
class _A1AppGateway:
    """Gateway cho app thật: trạng thái browser hợp lệ, token màn hình,
    hoặc sập — đủ để khóa hợp đồng 401/403/405/502 ở tầng create_app."""

    STATUS = {"t": "status", "open": True, "background": False,
              "url": "https://www.kaggle.com/", "title": "Kaggle", "blocked": "",
              "busy": False, "error": "",
              "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]}

    def __init__(self):
        self.down = False
        self.token_reply: object = {"token": "MARKER-SCREEN-TOKEN"}
        self.calls: list[tuple] = []

    async def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.down:
            raise GatewayDown("ConnectionRefused")
        if path == "/kite/browser/token":
            return self.token_reply
        if path == "/status":
            return {"workers": [{"worker_id": "kaggle-han", "alive": True,
                                 "models": ["qwen3.6"]}]}
        return dict(self.STATUS)


def _a1_app_site(tmp_path):
    from tests.poc.kaggle_worker.test_chat_ready import make_site

    site = make_site(tmp_path, with_worker=True, gateway_mode="loaded")
    gateway = _A1AppGateway()
    site["ctx"].gateway = gateway
    site["a1_gateway"] = gateway
    return site


def test_a1_app_browser_routes_need_login(tmp_path):
    """Trên app thật: chưa đăng nhập thì mọi route browser là 401 và
    gateway không bị gọi."""
    site = _a1_app_site(tmp_path)
    client = site["client"]
    for response in (client.get("/api/browser/status"),
                     client.get("/api/browser/state"),
                     client.post("/api/browser/open"),
                     client.post("/api/browser/hide"),
                     client.post("/api/browser/stop"),
                     client.post("/api/browser/forget", json={"confirm": True})):
        assert response.status_code == 401, response.text
        assert response.json() == {"error": "cần đăng nhập"}
    assert site["a1_gateway"].calls == []


def test_a1_app_browser_posts_need_csrf(tmp_path):
    """Đã đăng nhập nhưng thiếu/sai mã CSRF: POST browser là 403 và
    gateway không bị gọi; có mã đúng thì đi qua đúng hợp đồng."""
    from tests.poc.kaggle_worker.test_chat_ready import signed_in

    site = _a1_app_site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    gateway = site["a1_gateway"]

    for path, kwargs in (("/api/browser/open", {}),
                         ("/api/browser/hide", {}),
                         ("/api/browser/stop", {}),
                         ("/api/browser/forget", {"json": {"confirm": True}})):
        denied = client.post(path, **kwargs)
        assert denied.status_code == 403, (path, denied.text)
        assert denied.json() == {"error": "thiếu mã CSRF"}
        wrong = client.post(path, headers={"X-CSRF-Token": "sai-ma"}, **kwargs)
        assert wrong.status_code == 403, (path, wrong.text)
    assert gateway.calls == []

    opened = client.post("/api/browser/open", headers=headers)
    assert opened.status_code == 200, opened.text
    _a1_assert_browser_status_schema(opened.json())
    assert "MARKER-SCREEN-TOKEN" not in opened.text
    status = client.get("/api/browser/status")     # GET an toàn: không cần CSRF
    assert status.status_code == 200, status.text
    _a1_assert_browser_status_schema(status.json())


def test_a1_app_browser_wrong_methods_and_down_gateway(tmp_path):
    """Sai phương thức trên app thật là 405; gateway sập là 502 đúng hình
    {"error": …} cho cả status lẫn open."""
    from tests.poc.kaggle_worker.test_chat_ready import signed_in

    site = _a1_app_site(tmp_path)
    client = site["client"]
    headers = signed_in(site)
    denied = client.request("DELETE", "/api/browser/status", headers=headers)
    assert denied.status_code == 405, denied.text
    assert "GET" in denied.headers.get("allow", "")
    denied = client.request("GET", "/api/browser/open")
    assert denied.status_code == 405, denied.text
    assert "POST" in denied.headers.get("allow", "")
    # Route của router đã include cũng phải 405 (không rơi xuống 404 của
    # catch-all SPA), còn đường API không tồn tại vẫn 404.
    for method, path, allow in (("GET", "/api/browser/hide", "POST"),
                                ("GET", "/api/browser/stop", "POST"),
                                ("GET", "/api/browser/forget", "POST"),
                                ("POST", "/api/browser/state", "GET")):
        denied = client.request(method, path, headers=headers)
        assert denied.status_code == 405, (method, path, denied.text)
        assert allow in denied.headers.get("allow", ""), (method, path)
    missing = client.get("/api/browser/khong-co-route-nay")
    assert missing.status_code == 404, missing.text
    assert missing.json() == {"error": "không có API này"}

    site["a1_gateway"].down = True
    for response in (client.get("/api/browser/status"),
                     client.post("/api/browser/open", headers=headers),
                     client.post("/api/browser/hide", headers=headers),
                     client.post("/api/browser/stop", headers=headers),
                     client.post("/api/browser/forget", headers=headers,
                                 json={"confirm": True})):
        _a1_assert_error_shape(response, 502)


def test_a1_app_browser_ws_close_codes_and_token_secrecy(tmp_path):
    """WS màn hình: chưa đăng nhập đóng 4401; gateway sập đóng 4502;
    gateway trả token lạ hình dạng đóng 4503. Token màn hình không bao giờ
    xuất hiện trong lý do đóng hay thân HTTP nào."""
    from starlette.websockets import WebSocketDisconnect

    from tests.poc.kaggle_worker.test_chat_ready import signed_in

    site = _a1_app_site(tmp_path)
    client = site["client"]
    gateway = site["a1_gateway"]

    def close_code(cookie=None):
        headers = {"origin": "https://testserver"}
        if cookie:
            headers["cookie"] = cookie
        try:
            with client.websocket_connect("/api/browser/ws", headers=headers) as ws:
                ws.receive_text()
        except WebSocketDisconnect as exc:
            return exc.code, exc.reason or ""
        raise AssertionError("WS không đóng như kỳ vọng")

    code, reason = close_code()
    assert code == 4401, (code, reason)

    signed_in(site)
    cookie = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
    assert cookie
    gateway.down = True
    code, reason = close_code(cookie)
    assert code == 4502, (code, reason)
    assert "MARKER-SCREEN-TOKEN" not in reason

    gateway.down = False
    gateway.token_reply = {"ok": True}          # không có token: 4503, không chết giữa handshake
    code, reason = close_code(cookie)
    assert code == 4503, (code, reason)
    assert "MARKER-SCREEN-TOKEN" not in reason


# ------------------------------------------------------------------ U2 recheck (Pha 4, lane kiểm chứng lại)
def test_router_auth_runs_before_body_parsing():
    """Auth (và CSRF ở create_app) chạy trước khi đọc body: chưa đăng nhập +
    body JSON hỏng vẫn là 401 — không phải 400 — và gateway không bị gọi,
    nên một body chế tác không bao giờ chạm được logic mở trình duyệt."""
    client, gateway, audited = _router_client(signed_in=False)
    response = client.post("/api/browser/open", content=b"{not json",
                           headers={"content-type": "application/json"})
    assert response.status_code == 401
    assert gateway.calls == [] and audited == []


def test_router_slow_gateway_open_and_status_still_answer():
    """Router không tự đặt timeout cắt ngang: gateway chậm (Chromium đang
    khởi động) thì open/status chờ tới khi gateway trả lời — hạn thật nằm
    ở closure gateway trong cli.py (status 3s, open 600s), không ở router."""
    client, gateway, _audited = _router_client()
    gateway.delay = 0.3
    assert client.post("/api/browser/open", json={}).status_code == 200
    assert client.get("/api/browser/status").status_code == 200


def test_allowed_url_hardening_matrix_u2_recheck():
    """Các dạng URL chế tác ngoài ma trận cũ: host đuôi chấm, punycode giả,
    %2e trong host, newline chèn, backslash. Dạng backslash ngược
    (``evil.com\\@kaggle.com``) urlsplit đọc host là kaggle.com, nhưng
    Chromium chuẩn hóa ``\\`` thành ``/`` trước khi _guard thấy request —
    dạng đã chuẩn hóa phải bị chặn, và đó là dạng _guard kiểm."""
    blocked = [
        "https://kaggle.com./",                       # trailing-dot host: blocked, safe side
        "https://xn--kaggle-9we.com/",                # punycode lookalike
        "https://www.kaggle.com%2e.evil.com/",
        "https://evil%2ekaggle.com/",
        "https://www.kaggle.com\n.evil.com/",         # urlsplit strips \n -> evil host
        "https://www.kaggle.com\\@evil.com/",         # urlsplit: host is evil.com
        "https://evil.com/@kaggle.com/",              # Chromium-normalized backslash form (_guard sees this)
        "https:///www.kaggle.com/",
        "https://kaggle.com:443@evil.com/",
        "https://accounts.google.com.evil.com/",
        "about:config",
    ]
    for url in blocked:
        assert allowed_url(url) is False, url
    assert allowed_url("https://www.kag\tgle.com/") is True    # tab stripped by both parsers -> kaggle
    assert allowed_url("HTTPS://WWW.KAGGLE.COM/") is True
    assert allowed_url("   ") is False                # whitespace-only url: the gateway refuses it
