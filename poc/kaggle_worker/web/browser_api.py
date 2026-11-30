"""The Trình duyệt page's back end: the REST side of Kite's own Chromium for kaggle.com.

The screen itself still travels over the WebSocket (``GET /api/browser/ws`` in ``app.py``,
JPEG frames down, mouse and keyboard up), and opening a worker's notebook still lives in
``app.py`` (``POST /api/workers/{worker_id}/browser`` -> gateway ``POST /kite/browser/open``),
as does the "Kite tự bấm" switch (``POST /api/workers/{worker_id}/auto-click``). This router
only adds what the page needs around them, all as thin calls to the gateway — the browser
state (Chromium, the saved Kaggle session) lives in the gateway's ``KiteBrowser``, never here:

* ``GET /api/browser/status`` — the browser's status (open, background, url, title, workers),
  from gateway ``GET /kite/browser/status`` (``poc/kaggle_worker/browser.py``).
* ``POST /api/browser/hide`` — hide the window: the screencast stops, Chromium and the saved
  Kaggle session keep running in the background. Closing the window must call this, never stop.
* ``POST /api/browser/stop`` — stop the browser for real: Chromium closes. Only an explicit
  stop command on the page calls this.
* ``POST /api/browser/forget`` — "Quên đăng nhập": stop Chromium and delete the saved Kaggle
  session on the Kite machine. The body must carry ``{"confirm": true}`` (the page asks first);
  without it this is a 400. The Kaggle password itself was typed into the Kaggle page and is
  never stored by Kite, so there is nothing else to delete.
* ``GET /api/browser/state`` — the page's restore state from
  ``browser_store.BrowserStore`` (status, tabs, saved Kaggle login, open notebook, auto-click):
  the status is refreshed from the gateway first when it answers. Hide/stop/forget also mirror
  into the store (``set_status`` / ``forget_login``) after the gateway call succeeds, so
  reopening the page finds the browser where it was left. The store is a best-effort mirror —
  a store failure never fails the gateway request. Tabs / notebook / login have no other
  router endpoint yet (the front end opens notebooks through ``POST /api/workers/{id}/browser``
  in ``app.py``); the store functions for them (``open_tab`` / ``open_notebook`` /
  ``mark_logged_in``) stay store-only until a route needs them.

Auth, CSRF, Origin and re-authentication are the closures from ``create_app`` (``auth`` /
``audit``), exactly as for the routes in ``app.py``. A gateway that does not answer raises
``GatewayDown``; ``create_app`` turns it into a 502, as for every other gateway call.

Mounting (wave tích hợp, in ``create_app`` in ``poc/kaggle_worker/web/app.py``, next to the
other ``include_router`` calls and BEFORE the ``/{path:path}`` catch-all)::

    from .browser_api import create_router as create_browser_router

    app.include_router(create_browser_router(ctx, auth, audit))

This module owns no route registration beyond that one ``include_router`` line, and it does
not touch ``app.py``, ``db.py`` or ``store.py``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .browser_store import BrowserStore


def _gateway_browser_status(status: dict) -> str:
    """The store status matching a gateway browser status: open -> running,
    closed-but-background -> hidden, closed -> stopped. (The gateway status
    does not say whether anyone is watching, so an open browser reads as
    running.)"""
    if status.get("open"):
        return "running"
    return "hidden" if status.get("background") else "stopped"


def create_router(ctx: Any, auth: Any, audit: Any) -> APIRouter:
    """The Trình duyệt router; mounted by the wave tích hợp in ``create_app``."""
    router = APIRouter()
    _holder: dict[str, Any] = {}

    def browser_store() -> BrowserStore | None:
        """The page's restore-state store, or None when this context has no
        state dir (the router tests' bare ``SimpleNamespace(gateway=...)``):
        the gateway calls below work without it, they just do not mirror
        anything into the store."""
        if _holder.get("store") is None:
            state_dir = getattr(ctx, "state_dir", None)
            if state_dir is None:
                return None
            kernels: dict[str, str] = {}
            try:
                for provider in ctx.config().providers:
                    if getattr(provider, "launch", None) is not None:
                        kernels[provider.effective_worker_id] = provider.launch.kernel
            except Exception:  # noqa: BLE001 - no config: no kernels, still a store
                kernels = {}
            _holder["store"] = BrowserStore(Path(state_dir), kernels=kernels)
        return _holder["store"]

    def _sync_status(status: str) -> None:
        """Best-effort mirror of the browser status into the store: the
        gateway already did the real work, so a store failure must not fail
        the request."""
        store = browser_store()
        if store is None:
            return
        try:
            store.set_status(status)
        except Exception:  # noqa: BLE001 - the mirror must never fail the request
            pass

    def _forget_stored_login() -> None:
        """Best-effort mirror of a forget into the store (same rule as
        ``_sync_status``)."""
        store = browser_store()
        if store is None:
            return
        try:
            store.forget_login()
        except Exception:  # noqa: BLE001 - the mirror must never fail the request
            pass

    @router.get("/api/browser/state")
    async def browser_state(request: Request):
        """The page's restore state from the store, with its status refreshed
        from the gateway first when the gateway answers (a WS-driven
        hide/show bypasses this router, so the stored status alone can be
        stale). A gateway that does not answer does not fail this read: the
        stored state is returned as-is."""
        auth(request)
        store = browser_store()
        if store is None:
            raise HTTPException(501, "trạng thái trình duyệt chưa sẵn sàng")
        try:
            status = await ctx.gateway("GET", "/kite/browser/status", None)
            _sync_status(_gateway_browser_status(status or {}))
        except Exception:  # noqa: BLE001 - gateway down: return the stored state
            pass
        return store.snapshot()

    @router.get("/api/browser/status")
    async def browser_status(request: Request):
        auth(request)
        return await ctx.gateway("GET", "/kite/browser/status", None)

    @router.post("/api/browser/hide")
    async def browser_hide(request: Request):
        session = auth(request)
        report = await ctx.gateway("POST", "/kite/browser/open", {"hide": True})
        _sync_status("hidden")
        audit(session, "kaggle_browser_hide", "")
        return report

    @router.post("/api/browser/stop")
    async def browser_stop(request: Request):
        session = auth(request)
        report = await ctx.gateway("POST", "/kite/browser/open", {"stop": True})
        _sync_status("stopped")
        audit(session, "kaggle_browser_stop", "")
        return report

    @router.post("/api/browser/forget")
    async def browser_forget(request: Request):
        session = auth(request)
        try:
            body = await request.json() if await request.body() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "body phải là JSON") from None
        if not isinstance(body, dict) or body.get("confirm") is not True:
            raise HTTPException(400, "quên đăng nhập cần xác nhận: gửi {\"confirm\": true}")
        report = await ctx.gateway("POST", "/kite/browser/open", {"forget": True})
        _forget_stored_login()
        audit(session, "kaggle_browser_forget", "")
        return report

    return router
