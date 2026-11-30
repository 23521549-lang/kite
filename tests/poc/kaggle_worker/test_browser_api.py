"""Trình duyệt page back end: hide-vs-stop on the gateway browser, its status route, and the
new web router (status / hide / stop / forget). No real Chromium runs here: the gateway tests
drive a closed browser, the unit tests fake the page, and the router tests fake the gateway."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient as AioClient, TestServer
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from poc.kaggle_worker.browser import KiteBrowser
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
    assert hide_status == 200 and hidden["background"] is True and hidden["open"] is False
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


def test_websocket_hide_marks_the_browser_background(tmp_path):
    async def scenario():
        app, browser = gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            ws = await client.ws_connect(f"/kite/browser/ws?k={browser.token}",
                                         headers={"Origin": f"http://127.0.0.1:{client.port}"})
            first = json.loads((await ws.receive(timeout=5)).data)
            await ws.send_str(json.dumps({"t": "hide"}))
            second = json.loads((await ws.receive(timeout=5)).data)
            await ws.close()
            return first, second, browser.background

    first, second, background = asyncio.run(scenario())
    assert first["t"] == "status" and first["background"] is False
    assert second["t"] == "status" and second["background"] is True and background is True


# ------------------------------------------------------------------ KiteBrowser unit (fake page, no Chromium)
def test_hide_sets_background_and_close_clears_it(tmp_path):
    async def scenario():
        browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"})
        assert browser.background is False and browser.status()["background"] is False
        await browser.hide()
        hidden = browser.background
        await browser.close()
        return hidden, browser.background

    hidden, cleared = asyncio.run(scenario())
    assert hidden is True and cleared is False


def test_watch_never_idle_closes_a_hidden_browser(tmp_path):
    async def scenario():
        clock = lambda: 1_000_000_000.0                     # noqa: E731 - the clock is a stub
        browser = KiteBrowser(tmp_path, idle_close_seconds=0.0, clock=clock)
        sentinel = object()
        browser.page = sentinel                            # a running browser, no real Chromium
        watcher = asyncio.ensure_future(browser.watch(every=0.01))
        await asyncio.sleep(0.05)
        still_open = browser.page is sentinel
        browser.background = True                          # the owner hid the window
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


# ------------------------------------------------------------------ web router (FastAPI, fake gateway)
class FakeGateway:
    def __init__(self):
        self.calls: list[tuple] = []
        self.down = False

    async def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.down:
            raise GatewayDown("ConnectionRefused")
        if path == "/kite/browser/status":
            return {"t": "status", "open": True, "background": True, "url": "https://www.kaggle.com/",
                    "title": "Kaggle", "blocked": "", "busy": False, "error": "",
                    "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]}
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


def test_router_gateway_down_is_a_502():
    client, gateway, _audited = _router_client()
    gateway.down = True
    response = client.get("/api/browser/status")
    assert response.status_code == 502 and "không gọi được gateway" in response.json()["error"]


# ------------------------------------------------------------------ store wiring
def test_router_state_returns_stored_snapshot_and_refreshes_status(tmp_path):
    client, _gateway, _audited = _router_client(state_dir=tmp_path)
    body = client.get("/api/browser/state").json()
    assert body["status"] == "running"  # the fake gateway reports open=True
    assert body["login"] == {"logged_in": False, "worker_id": "", "saved_at": 0.0}
    assert body["tabs"] == [] and body["active_tab_id"] is None and body["notebook"] is None
    assert body["vault_present"] is False and body["auto_click"] == {}
    # The refresh also persisted: the stored status is now running.
    assert BrowserStore(tmp_path).load()["status"] == "running"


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
