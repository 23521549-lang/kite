"""The Trình duyệt page's back end: the REST side of Kite's own Chromium for kaggle.com.

The screen itself still travels over the WebSocket (``GET /api/browser/ws`` in ``app.py``,
JPEG frames down, mouse and keyboard up), and opening a worker's notebook still lives in
``app.py`` (``POST /api/workers/{worker_id}/browser`` -> gateway ``POST /kite/browser/open``),
as does the "Kite tự bấm" switch (``POST /api/workers/{worker_id}/auto-click``). This router
only adds what the page needs around them, all as thin calls to the gateway — the browser
state (Chromium, the saved Kaggle session) lives in the gateway's ``KiteBrowser``, never here:

* ``GET /api/browser/status`` — the browser's status (open, background, url, title, workers),
  from gateway ``GET /kite/browser/status`` (``poc/kaggle_worker/browser.py``).
* ``POST /api/browser/open`` — open the browser on kaggle.com with no worker involved
  (creating the first Kaggle worker needs the browser before any worker exists). The body
  is optional and takes only ``{"url": "https://…kaggle.com…"}``; no body (or no ``url``)
  opens ``https://www.kaggle.com/``. It calls the gateway's ``open_page``
  (``POST /kite/browser/open`` with ``{}`` / ``{"url": …}`` — never ``{"worker": …}``;
  a worker's notebook still opens through ``POST /api/workers/{id}/browser`` in
  ``app.py``). The call is synchronous: it answers only once Chromium is up and the page
  has loaded (or failed), so "đang khởi động" is the time the request is in flight — the
  page shows its spinner then, and ``GET /api/browser/status`` can be polled meanwhile.
  The answer is the gateway status with any secret-named key stripped at any
  depth (``_strip_secret_keys`` — the screen token never travels through REST):
  ``open: true`` + ``error: ""`` = đã mở;
  ``open: true`` + ``error: "…"`` = Chromium is up but the page did not load (the reason
  travels in ``error``; the screen still streams over the WebSocket). A real failure is
  never swallowed: a gateway refusal (a URL outside kaggle.com, Chromium failing to
  start) is a 400 ``{"error": "<lý do>"}``, and a gateway that does not answer is the
  usual 502. Only a successful open mirrors ``running`` into the store and audits
  ``kaggle_browser_open``.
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

import asyncio
import json
from pathlib import Path
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .browser_store import BrowserStore


def _gateway_browser_status(status: dict) -> str:
    """The store status matching a gateway browser status: open and watched ->
    running, open with nobody watching (``background``) -> hidden, closed ->
    stopped. The gateway's ``background`` is False as soon as a viewer is
    connected again, so it says exactly whether anyone is watching. A reply
    that is not a status object at all reads as stopped here (the state
    route tolerates a garbled gateway); the routes that answer the page
    reject it outright (``_require_report``)."""
    if not isinstance(status, dict):
        return "stopped"
    if status.get("open"):
        return "hidden" if status.get("background") else "running"
    return "stopped"


_SECRET_KEY = re.compile(r"password|passwd|secret|token|cookie|api[-_]?key|authorization",
                         re.IGNORECASE)


def _strip_secret_keys(value: Any) -> Any:
    """A copy of a gateway report with every secret-named key removed, at
    any depth: the screen token, a saved session or an API key must never
    travel through these JSON bodies even if the gateway's status shape
    grows such a field one day (the store applies the same rule to its
    own file — ``browser_store.SECRET_KEY``). Legitimate status fields
    (``t``/``open``/``url``/``workers``…) carry no such key, so the report
    the page sees is unchanged."""
    if isinstance(value, dict):
        return {key: _strip_secret_keys(item) for key, item in value.items()
                if not _SECRET_KEY.search(str(key))}
    if isinstance(value, list):
        return [_strip_secret_keys(item) for item in value]
    return value


def _require_report(report: Any) -> dict:
    """A gateway browser report, or a 502: the gateway answered with
    something that is not a status object (a garbled or wrong-shaped
    reply), which is a gateway malfunction — never a 500 here, and never
    a shape the page would have to guess at. The report that passes is
    secret-stripped (``_strip_secret_keys``) before it can reach a
    response, the store mirror or an audit row."""
    if not isinstance(report, dict):
        raise HTTPException(502, "gateway trả trạng thái trình duyệt không hợp lệ")
    return _strip_secret_keys(report)


def _refusal_text(exc: BaseException) -> str:
    """The gateway's own refusal reason behind a ``ctx.gateway()``
    ``ValueError``: the plain sentence the gateway sent (its
    ``{"error": "<lý do>"}`` body), or the ``message`` inside an
    ``{"error": {"message": …}}`` body — never a dict repr shown to the
    owner as if it were the reason."""
    raw = exc.args[0] if exc.args else str(exc)
    if isinstance(raw, dict):
        message = raw.get("message") or raw.get("error")
        if isinstance(message, dict):
            message = message.get("message")
        return message.strip() if isinstance(message, str) and message.strip() \
            else "gateway trả lỗi không rõ"
    text = str(raw).strip()
    return text or "gateway trả lỗi không rõ"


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

    async def _gateway_report(method: str, path: str, body: Any) -> dict:
        """One gateway browser call under the router's error contract, the
        same on every route: a refusal (``ValueError`` carrying the
        gateway's reason) is a 400 with that reason, a garbled reply is a
        502 (``_require_report``), and a gateway that does not answer
        raises ``GatewayDown`` for ``create_app``'s 502 handler. Callers
        mirror and audit only after this returns, so a failed call never
        claims work the gateway did not do."""
        try:
            report = await ctx.gateway(method, path, body)
        except ValueError as exc:
            raise HTTPException(400, _refusal_text(exc)) from None
        except Exception as exc:  # noqa: BLE001 - re-raised below where it is not ours to map
            # GatewayDown is create_app's 502 and a cancellation must stay
            # a cancellation; anything else escaping the gateway call (the
            # closure breaking on a garbled gateway reply, say) is still
            # "the gateway did not answer properly" — a 502 with no
            # internal detail, never a 500 (A1, Pha 4).
            from .app import GatewayDown  # noqa: PLC0415 - lazy: app imports this module

            if isinstance(exc, (GatewayDown, asyncio.CancelledError)):
                raise
            raise HTTPException(502, "gateway không trả lời đúng hợp đồng trình duyệt") from None
        return _require_report(report)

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
            if isinstance(status, dict):
                _sync_status(_gateway_browser_status(status))
        except Exception:  # noqa: BLE001 - gateway down/garbled: return the stored state
            pass
        return store.snapshot()

    @router.get("/api/browser/status")
    async def browser_status(request: Request):
        auth(request)
        return await _gateway_report("GET", "/kite/browser/status", None)

    @router.post("/api/browser/open")
    async def browser_open(request: Request):
        """Open kaggle.com in Kite's Chromium with no worker involved (the
        gateway's ``open_page`` already supports that: no ``worker`` key
        opens the ``url``, defaulting to kaggle.com). The payload is built
        here, never forwarded raw, so a stray ``{"stop": true}`` can never
        ride this route — only ``url`` is accepted, and the gateway stays
        the authority on which URLs may open."""
        session = auth(request)
        try:
            body = await request.json() if await request.body() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "body phải là JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "body phải là object JSON")
        unknown = sorted(set(body) - {"url"})
        if unknown:
            raise HTTPException(400, f"body chỉ nhận khóa 'url', không nhận: {', '.join(unknown)}")
        url = body.get("url")
        if url is not None and not isinstance(url, str):
            raise HTTPException(400, "url phải là chuỗi")
        if url is not None and len(url) > 2000:
            raise HTTPException(400, "url quá dài (tối đa 2000 ký tự)")
        # A gateway refusal (URL outside kaggle.com, Chromium failed to
        # start) surfaces its reason via _gateway_report; mirror and audit
        # happen only after a valid report comes back.
        report = await _gateway_report("POST", "/kite/browser/open", {"url": url} if url else {})
        _sync_status(_gateway_browser_status(report))
        audit(session, "kaggle_browser_open", "")
        return report

    @router.post("/api/browser/hide")
    async def browser_hide(request: Request):
        session = auth(request)
        report = await _gateway_report("POST", "/kite/browser/open", {"hide": True})
        _sync_status("hidden")
        audit(session, "kaggle_browser_hide", "")
        return report

    @router.post("/api/browser/stop")
    async def browser_stop(request: Request):
        session = auth(request)
        report = await _gateway_report("POST", "/kite/browser/open", {"stop": True})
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
        report = await _gateway_report("POST", "/kite/browser/open", {"forget": True})
        _forget_stored_login()
        audit(session, "kaggle_browser_forget", "")
        return report

    return router
