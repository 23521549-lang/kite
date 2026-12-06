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
as ``register_monitor_routes``); without ``auth`` the routes fail closed (401) rather
than serve the sidecar key or the device code open, and without ``audit`` the reads
go unrecorded, so the wave must pass both. The routes are inert until mounted: nothing in
this module runs at import time.

The brand-preset alias lives here too: ``register_worker_presets_route`` mounts
GET /api/workers/presets, which returns exactly the same ``PROVIDER_PRESETS`` catalog
as GET /api/provider-presets (app.py) — including the Meta preset (brand ``"meta"``,
models ``muse-spark-1.3`` / ``muse-wonder-1.0``, no ``-contributor`` model). The catalog
already carried Meta before this lane, so the form's brand grid could already reach
``selection === 'meta'`` through /api/provider-presets; the alias exists so the path
gap-table §4.3 names (/api/workers/presets) answers the same catalog. It rides the
``register_muse_routes`` registration (called at its end) instead of a line in app.py:
create_app already calls ``register_muse_routes`` before its ``/{path:path}`` catch-all,
so a post-hoc mount would 404 — the alias has to be registered at that same point.
The integration wave may move that one call to app.py, next to ``register_muse_routes``::

    register_worker_presets_route(app, ctx, auth)

Flow the front end drives:
0. POST /api/workers/kaggle/token → a Kaggle worker token is minted BEFORE the worker
   exists (the form's Step 1 shows it as the KITE_WORKER_TOKEN to paste into Kaggle
   Secrets); only its SHA-256 digest is kept until creation redeems it.
1. POST /api/workers/muse/login → --meta-login runs in the background. The FIRST call
   is also the first-run bootstrap: ``begin_login`` ensures the sidecar config and
   its client key when none exists yet and starts the sidecar (muse_sidecar.py),
   and this route then re-starts it best-effort aligned to the Muse workers' keys,
   so the login path never dead-ends on "create a worker first" (the worker needs
   the login). The form polls
   GET /api/workers/muse/login for the link/code, then GET /api/workers/muse/health
   until it reports logged in (health also returns the Meta account's email, read from
   the sidecar's token store, when the token store carries one).
2. GET /api/workers/muse/sidecar/key → after that first login call the key route
   returns the ensured key (``configured: true``) for the form's prefilled API-key
   field; before any login (and with no worker) it answers ``api_key: null``,
   ``configured: false`` — a usable empty state, never an error.
3. POST /api/workers {"type": "muse", ...} → worker created (it adopts the supplied
   sidecar key, or Kite generates one). POST /api/providers/test {"type": "muse",
   "api_key": <the key from step 2>, ...} probes the sidecar before creation.
4. POST /api/workers/muse/sidecar/start → Kite aligns the v8 sidecar config to the
   Muse workers' keys (read from their 0600 secret files, never from the browser)
   and starts the sidecar, restarting it when the accepted keys changed. The
   workers' secret files are the single key source: a config written before any
   worker existed (the login-ensured key) is rewritten to the workers' keys here,
   so the gateway's per-worker key is never refused with 401. With no Muse worker
   yet, start keeps the stored config keys (the pre-worker sidecar the login flow
   needs); with neither worker nor config it refuses 409 — log in first (step 1).
5. POST /api/system/restart (existing) → the gateway picks the worker up.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from . import workers as wk
from .muse_sidecar import SidecarError, SidecarManager

try:
    from .presets import PROVIDER_PRESETS
except ImportError:  # the brand catalog (presets.py) is optional: without it the alias is empty
    PROVIDER_PRESETS = []


def _muse_providers(ctx: Any) -> list[Any]:
    """Every Muse worker in the config (relay providers at the sidecar address)."""
    return [p for p in ctx.config().providers
            if p.adapter == "relay" and p.relay is not None
            and p.relay.base_url.rstrip("/") == wk.MUSE_BASE_URL]


def _worker_secret_key(ctx: Any, provider: Any) -> str:
    """A Muse worker's sidecar client key, from its own secret file only.

    The config's ``file:`` reference must name exactly
    ``secrets/api_key_<worker_id>`` beside the config — the file Kite wrote
    at creation. A hand-edited reference pointing anywhere else is refused
    (409, no path or content in the answer), so neither the key route nor
    align can be turned into a reader for an arbitrary local file.
    """
    worker_id = provider.effective_worker_id
    refusal = HTTPException(409, f"worker Muse {worker_id} không có khóa sidecar")
    reference = (provider.secrets or {}).get("api_key", "")
    config_path = getattr(ctx, "config_path", None)
    if not str(reference).startswith("file:") or config_path is None:
        raise refusal
    expected = (Path(config_path).parent / "secrets" / f"api_key_{worker_id}").resolve()
    if Path(str(reference)[5:]).resolve() != expected:
        raise refusal
    try:
        return wk.read_secret(expected, sealer=getattr(ctx, "sealer", None))
    except Exception:  # noqa: BLE001 — a missing/unreadable key file is the same 409
        raise refusal from None


def _muse_worker_key(ctx: Any, worker_id: str | None) -> tuple[str, str]:
    """(worker id, sidecar client key) for a Muse worker: the key is read from the worker's
    own 0600 secret file through the web sealer, never from the request body."""
    providers = _muse_providers(ctx)
    provider = next((p for p in providers if p.effective_worker_id == worker_id),
                    None) if worker_id else (providers[0] if providers else None)
    if provider is None:
        if worker_id and providers:
            raise HTTPException(409, f"worker Muse {worker_id} không có khóa sidecar")
        raise HTTPException(409, "chưa có worker Muse: tạo worker Muse trước khi khởi động sidecar")
    return provider.effective_worker_id, _worker_secret_key(ctx, provider)


def _muse_worker_keys(ctx: Any, worker_id: str | None = None) -> list[str]:
    """Every Muse worker's sidecar client key, in config order (the named worker
    first when ``worker_id`` is given). Empty when no Muse worker exists yet —
    the sidecar then keeps its stored config keys. A worker without a key file
    is a 409, never silently skipped: aligning without it would lock that
    worker's gateway calls out with 401."""
    providers = _muse_providers(ctx)
    if worker_id:
        providers = sorted(providers, key=lambda p: p.effective_worker_id != worker_id)
    return [_worker_secret_key(ctx, provider) for provider in providers]


async def _json_body(request: Request) -> dict:
    """The request's JSON object body, or 400. An empty body reads as {}
    (callers that send nothing keep working); a malformed or non-object
    body is refused instead of being silently treated as {} — a garbage
    body must never start a login or the sidecar by accident."""
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "body phải là JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "body phải là một object JSON")
    return body


def _require_session(auth: Callable[[Request], Any] | None, request: Request) -> Any:
    """The authenticated session, or 401. Mounted without the app's auth
    closure these routes refuse instead of answering open: the key and the
    device code are owner-only, and a bare mount must fail closed."""
    if auth is None:
        raise HTTPException(401, "cần đăng nhập")
    return auth(request)


def _redact_keys(text: str, keys: Any) -> str:
    """``text`` with every known client key replaced by ``***`` (audit details
    and error answers never carry a key value, whatever raised)."""
    redacted = str(text)
    for key in keys or ():
        if key:
            redacted = redacted.replace(str(key), "***")
    return redacted


def _manager_keys(manager: Any) -> list[str]:
    """Every client key the sidecar config currently accepts (best-effort)."""
    keys_fn = getattr(manager, "config_api_keys", None)
    if callable(keys_fn):
        try:
            return [str(k) for k in keys_fn() if k]
        except Exception:  # noqa: BLE001 — redaction must never break the route
            return []
    key_fn = getattr(manager, "config_api_key", None)
    key = key_fn() if callable(key_fn) else None
    return [str(key)] if key else []


def register_worker_presets_route(app: Any, ctx: Any,
                                  auth: Callable[[Request], Any] | None = None) -> None:
    """Mount GET /api/workers/presets (see the module docstring for the mount point).

    An alias of GET /api/provider-presets (app.py): the same ``PROVIDER_PRESETS`` catalog,
    so the Worker form's brand grid reaches ``'meta'`` under the path gap-table §4.3
    names. Read-only and secret-free — the catalog holds reference prices and model ids
    only, never keys — so there is nothing to audit; ``auth`` is enforced like the
    provider-presets endpoint (401 without a session).
    """

    def _session(request: Request) -> Any:
        return _require_session(auth, request)

    @app.get("/api/workers/presets")
    async def worker_presets(request: Request) -> dict:
        _session(request)
        return {"presets": PROVIDER_PRESETS}


def register_muse_routes(app: Any, ctx: Any, auth: Callable[[Request], Any] | None = None,
                         audit: Callable[..., None] | None = None,
                         manager_factory: Callable[[Any], SidecarManager] | None = None) -> None:
    """Mount the Muse sidecar routes on ``app`` (see the module docstring for the mount point)."""
    manager = manager_factory(ctx) if manager_factory is not None else SidecarManager(ctx.state_dir)

    def _session(request: Request) -> Any:
        return _require_session(auth, request)

    def _audit(session: Any, action: str, target: str = "", ok: bool = True,
               detail: dict | None = None) -> None:
        if audit is not None:
            audit(session, action, target, ok, detail)

    @app.get("/api/workers/muse/sidecar")
    async def muse_sidecar_status(request: Request) -> dict:
        _session(request)
        return manager.status()

    @app.get("/api/workers/muse/sidecar/key")
    async def muse_sidecar_key(request: Request) -> dict:
        """The sidecar client key for the Meta form's prefilled API-key field.

        Auth is required (``_session``) and the key returned is only ever this
        machine's own sidecar key: with ``?worker_id=`` that Muse worker's key
        (read from its 0600 secret file, the form's edit view shows it
        read-only), otherwise the key the sidecar config currently accepts,
        falling back to the first Muse worker's key. After the first
        POST .../muse/login the config holds the login-ensured key, so this
        answers ``configured: true`` before any worker exists; ``api_key`` is
        null only when no login has run yet and no Muse worker exists — the
        form then leaves the field empty until the login ensures a key. The
        read is audited without the key value; the key is never logged.
        """
        session = _session(request)
        worker_id = request.query_params.get("worker_id") or None
        try:
            if worker_id:
                _wid, key = _muse_worker_key(ctx, worker_id)
            else:
                key = manager.config_api_key()
                if key is None:
                    keys = _muse_worker_keys(ctx)
                    key = keys[0] if keys else None
        except HTTPException as exc:
            _audit(session, "muse_sidecar_key_read", str(worker_id or ""), False,
                   {"error": _redact_keys(str(exc.detail), _manager_keys(manager))})
            raise
        _audit(session, "muse_sidecar_key_read", str(worker_id or ""), True)
        return {"api_key": key, "base_url": wk.MUSE_BASE_URL, "configured": key is not None}

    @app.post("/api/workers/muse/sidecar/start")
    async def muse_sidecar_start(request: Request) -> dict:
        session = _session(request)
        body = await _json_body(request)
        worker_id = body.get("worker_id")
        # Align to the Muse workers' keys whenever workers exist — an existing
        # config must not keep an independent install-time key (the gateway
        # would present the worker's key and get 401). Before the first worker,
        # the stored config keys stand; with neither, refuse like before.
        try:
            api_keys = _muse_worker_keys(ctx, worker_id)
            if not api_keys and not manager.config_path.is_file():
                worker_id, _api_key = _muse_worker_key(ctx, worker_id)
        except HTTPException as exc:
            _audit(session, "muse_sidecar_start", str(worker_id or ""), False,
                   {"error": _redact_keys(str(exc.detail), _manager_keys(manager))})
            raise
        try:
            payload = manager.start(api_keys=api_keys or None)
        except SidecarError as exc:
            safe = _redact_keys(str(exc), [*api_keys, *_manager_keys(manager)])
            _audit(session, "muse_sidecar_start", str(worker_id or ""), False, {"error": safe})
            raise HTTPException(409, safe) from exc
        _audit(session, "muse_sidecar_start", str(worker_id or ""), True)
        return payload

    @app.post("/api/workers/muse/sidecar/stop")
    async def muse_sidecar_stop(request: Request) -> dict:
        session = _session(request)
        await _json_body(request)
        payload = manager.stop()
        _audit(session, "muse_sidecar_stop", "", True)
        return payload

    @app.post("/api/workers/muse/login")
    async def muse_login(request: Request) -> JSONResponse:
        session = _session(request)
        await _json_body(request)
        try:
            state = manager.begin_login()
        except SidecarError as exc:
            safe = _redact_keys(str(exc), _manager_keys(manager))
            _audit(session, "muse_login", "", False, {"error": safe})
            raise HTTPException(409, safe) from exc
        # First run: begin_login has just ensured the sidecar config + client
        # key and started the sidecar (muse_sidecar.py). Start it again here,
        # aligned to the Muse workers' keys when workers exist (the stored
        # config keys stand before the first worker), so a config written
        # before the workers existed never leaves the gateway presenting a
        # key the sidecar refuses. Best-effort:
        # the device-code login itself needs no server, so a start failure
        # (port held by another process, ...) never fails the login — health
        # reports unreachable and the form can retry POST .../sidecar/start.
        try:
            api_keys = _muse_worker_keys(ctx)
        except Exception:  # noqa: BLE001 — aligning is best-effort; a keyless or
            api_keys = []   # unreadable worker key must not block the login
        detail: dict[str, str] = {}
        try:
            await asyncio.to_thread(manager.start, api_keys=api_keys or None)
            detail["sidecar_start"] = "ok"
        except Exception as exc:  # noqa: BLE001 — see above: login already runs
            detail["sidecar_start_error"] = _redact_keys(
                str(exc), [*api_keys, *_manager_keys(manager)])
        _audit(session, "muse_login", "", True, detail)
        return JSONResponse(status_code=202, content=state)

    @app.get("/api/workers/muse/login")
    async def muse_login_state(request: Request) -> dict:
        _session(request)
        return manager.login_state()

    @app.get("/api/workers/muse/health")
    async def muse_health(request: Request) -> dict:
        _session(request)
        return await manager.check_login(session_factory=getattr(ctx, "http_factory", None))

    # The brand-preset alias rides this registration (see the module docstring):
    # create_app calls this function before its /{path:path} catch-all, so the
    # alias is live on the real app at the same point; a post-hoc mount would 404.
    register_worker_presets_route(app, ctx, auth)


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
        return _require_session(auth, request)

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
