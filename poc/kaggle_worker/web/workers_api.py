"""Muse sidecar routes: the Worker tab's control surface for CLIProxyAPI.

What lives here (and only here): starting/stopping the sidecar, launching the Meta
device-code login, and polling the login/health state the form's hook reads. Creating,
editing and deleting the Muse worker itself goes through the existing routes
(POST/PATCH/DELETE /api/workers with ``type: "muse"``, see web/workers.py) — the worker
is a plain relay in config.yaml, so the gateway needs no new code path for it.

MOUNT POINT (integration wave — this lane does not touch app.py): in
``web/app.py:create_app``, next to the monitor registration::

    from .workers_api import register_kaggle_token_route, register_muse_routes
    register_kaggle_token_route(app, ctx, auth, audit)
    register_muse_routes(app, ctx, auth, audit)

``auth`` and ``audit`` are the closures already defined in ``create_app`` (same pattern
as ``register_monitor_routes``); without them the routes still answer, but unauthenticated
and unaudited, so the wave must pass both. The routes are inert until mounted: nothing in
this module runs at import time.

Flow the front end drives:
0. POST /api/workers/kaggle/token → a Kaggle worker token is minted BEFORE the worker
   exists (the form's Step 1 shows it as the KITE_WORKER_TOKEN to paste into Kaggle
   Secrets); only its SHA-256 digest is kept until creation redeems it.
1. POST /api/workers {"type": "muse", ...} → worker created, sidecar key generated.
2. POST /api/workers/muse/sidecar/start → Kite writes the v8 sidecar config with that
   worker's key (read from its 0600 secret file, never from the browser) and starts it.
3. POST /api/workers/muse/login → --meta-login runs in the background; the form polls
   GET /api/workers/muse/login for the link/code, then GET /api/workers/muse/health
   until it reports logged in (health also returns the Meta account's email, read from
   the sidecar's token store, when the token store carries one).
4. POST /api/system/restart (existing) → the gateway picks the worker up.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import workers as wk
from .muse_sidecar import SidecarError, SidecarManager


def _muse_worker_key(ctx: Any, worker_id: str | None) -> tuple[str, str]:
    """(worker id, sidecar client key) for a Muse worker: the key is read from the worker's
    own 0600 secret file through the web sealer, never from the request body."""
    providers = [p for p in ctx.config().providers
                 if p.adapter == "relay" and p.relay is not None
                 and p.relay.base_url.rstrip("/") == wk.MUSE_BASE_URL]
    provider = next((p for p in providers if p.effective_worker_id == worker_id),
                    None) if worker_id else (providers[0] if providers else None)
    if provider is None:
        raise HTTPException(409, "chưa có worker Muse: tạo worker Muse trước khi khởi động sidecar")
    reference = (provider.secrets or {}).get("api_key", "")
    if not str(reference).startswith("file:"):
        raise HTTPException(409, f"worker Muse {provider.effective_worker_id} không có khóa sidecar")
    return provider.effective_worker_id, wk.read_secret(Path(str(reference)[5:]),
                                                        sealer=getattr(ctx, "sealer", None))


def register_muse_routes(app: Any, ctx: Any, auth: Callable[[Request], Any] | None = None,
                         audit: Callable[..., None] | None = None,
                         manager_factory: Callable[[Any], SidecarManager] | None = None) -> None:
    """Mount the Muse sidecar routes on ``app`` (see the module docstring for the mount point)."""
    manager = manager_factory(ctx) if manager_factory is not None else SidecarManager(ctx.state_dir)

    def _session(request: Request) -> Any:
        return auth(request) if auth is not None else None

    def _audit(session: Any, action: str, target: str = "", ok: bool = True,
               detail: dict | None = None) -> None:
        if audit is not None:
            audit(session, action, target, ok, detail)

    @app.get("/api/workers/muse/sidecar")
    async def muse_sidecar_status(request: Request) -> dict:
        _session(request)
        return manager.status()

    @app.post("/api/workers/muse/sidecar/start")
    async def muse_sidecar_start(request: Request) -> dict:
        session = _session(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        worker_id = body.get("worker_id") if isinstance(body, dict) else None
        api_key = None
        if not manager.config_path.is_file():
            worker_id, api_key = _muse_worker_key(ctx, worker_id)
        try:
            payload = manager.start(api_key)
        except SidecarError as exc:
            _audit(session, "muse_sidecar_start", str(worker_id or ""), False, {"error": str(exc)})
            raise HTTPException(409, str(exc)) from exc
        _audit(session, "muse_sidecar_start", str(worker_id or ""), True)
        return payload

    @app.post("/api/workers/muse/sidecar/stop")
    async def muse_sidecar_stop(request: Request) -> dict:
        session = _session(request)
        payload = manager.stop()
        _audit(session, "muse_sidecar_stop", "", True)
        return payload

    @app.post("/api/workers/muse/login")
    async def muse_login(request: Request) -> JSONResponse:
        session = _session(request)
        try:
            state = manager.begin_login()
        except SidecarError as exc:
            _audit(session, "muse_login", "", False, {"error": str(exc)})
            raise HTTPException(409, str(exc)) from exc
        _audit(session, "muse_login", "", True)
        return JSONResponse(status_code=202, content=state)

    @app.get("/api/workers/muse/login")
    async def muse_login_state(request: Request) -> dict:
        _session(request)
        return manager.login_state()

    @app.get("/api/workers/muse/health")
    async def muse_health(request: Request) -> dict:
        _session(request)
        return await manager.check_login(session_factory=getattr(ctx, "http_factory", None))


def register_kaggle_token_route(app: Any, ctx: Any, auth: Callable[[Request], Any] | None = None,
                                audit: Callable[..., None] | None = None) -> None:
    """Mount POST /api/workers/kaggle/token (see the module docstring for the mount point).

    Mints the Kaggle worker token BEFORE the worker exists, so the form's Step 1 can show the
    KITE_WORKER_TOKEN the owner has to paste into Kaggle Secrets. The token is returned exactly
    once and only its SHA-256 digest is kept (web/workers.py ``mint_kaggle_token`` — the
    plaintext never touches disk); creating the worker with it
    (POST /api/workers {"type": "kaggle", "worker_token": ...}) redeems the mint, and an
    unminted or already-used token is refused there. A mint not used within 24 hours lapses.
    """

    def _session(request: Request) -> Any:
        return auth(request) if auth is not None else None

    def _audit(session: Any, action: str, target: str = "", ok: bool = True,
               detail: dict | None = None) -> None:
        if audit is not None:
            audit(session, action, target, ok, detail)

    @app.post("/api/workers/kaggle/token")
    async def kaggle_token(request: Request) -> dict:
        session = _session(request)
        token = wk.mint_kaggle_token(ctx.state_dir)
        _audit(session, "kaggle_token_mint", "", True)
        return {"worker_token": token,
                "next": ("Dán token này vào Kaggle (Add-ons → Secrets) tên KITE_WORKER_TOKEN; "
                         "token chỉ hiện một lần và hết hiệu lực sau 24 giờ nếu chưa dùng để tạo worker.")}
