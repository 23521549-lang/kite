"""HTTP middleware of the web back end: security headers, the session gate, body size limits, gzip.

Split out of ``app.py``; ``create_app`` installs these."""

from __future__ import annotations

import asyncio
from pathlib import Path
from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse


SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
       "object-src 'none'")


class _GZipMiddleware(GZipMiddleware):
    """GZip for JSON/text responses (Việc 8: the server sent the 1.18MB JS
    bundle and every JSON body uncompressed — 1182KB where gzip needs 332KB).

    Starlette's middleware already skips ``text/event-stream`` and
    already-compressed types (woff2, images) and any response that carries a
    Content-Encoding (the precompressed assets below). The OpenCode proxy
    (``/api/opencode/``) is excluded wholesale: it streams chat events and
    message bodies whose timing must not change for a few saved bytes."""

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path", "").startswith("/api/opencode/"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def _is_secure_transport(scope) -> bool:
    """HTTPS, directly or terminated by Caddy in front (X-Forwarded-Proto
    exactly "https" — a joined "https, http" never earns HSTS). Repeated
    headers join with ", ", the reading Headers.get would give."""
    forwarded_proto = ", ".join(
        value.decode("latin-1")
        for key, value in scope.get("headers", [])
        if key.lower() == b"x-forwarded-proto"
    )
    return scope.get("scheme") == "https" or forwarded_proto == "https"


def _security_headers(scope) -> dict[str, str]:
    """The one security-header set every HTTP response carries.

    Defined once here and shared by _SecurityHeadersMiddleware, the session
    gate's own 401 and the unhandled-500 handler, so the three can never
    drift apart. HSTS rides only on a secure transport; API answers are
    never stored."""
    headers = {
        "Content-Security-Policy": CSP,
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    }
    if _is_secure_transport(scope):
        headers["Strict-Transport-Security"] = "max-age=31536000"
    if (scope.get("root_path", "") + scope.get("path", "")).startswith("/api/"):
        headers["Cache-Control"] = "no-store"
    return headers


def _apply_security_headers(headers: MutableHeaders, scope) -> None:
    """Write _security_headers(scope) into a response already on its way
    out: a CSP or Cache-Control the response set itself (the static dist)
    stands; the rest are forced."""
    for name, value in _security_headers(scope).items():
        if name in ("Content-Security-Policy", "Cache-Control"):
            headers.setdefault(name, value)
        else:
            headers[name] = value


class _SecurityHeadersMiddleware:
    """The security headers on every HTTP response, as plain ASGI middleware.

    This used to be an ``@app.middleware("http")`` dispatch (Starlette's
    BaseHTTPMiddleware): ``response = await call_next(request)``, then set the
    headers on the returned response. Under load the web log showed
    ``RuntimeError: No response returned.`` from that ``call_next``: when a
    streaming response's client disconnects before the first chunk, the
    downstream app ends normally without ever sending ``http.response.start``
    (StreamingResponse cancels its stream task on disconnect and returns;
    GZipMiddleware likewise holds the start message back until the first body
    chunk), and BaseHTTPMiddleware treats "downstream finished, no response
    start" as an error. Writing the same headers into the
    ``http.response.start`` message as it passes through keeps every header
    byte-identical, lets disconnects and real downstream errors propagate
    exactly as raised, and cannot produce that error."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                _apply_security_headers(MutableHeaders(raw=message.setdefault("headers", [])), scope)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _RequireSessionMiddleware:
    """The session gate for every API route, as plain ASGI middleware.

    Converted from ``@app.middleware("http")`` together with
    ``_SecurityHeadersMiddleware``: as the outer BaseHTTPMiddleware layer it
    had the same exposure — a downstream that ends without a response start
    (client gone mid-stream) would have raised ``RuntimeError: No response
    returned.`` here instead. The gate itself is unchanged: same exempt
    paths, same 401 body, and the resolved session is still handed to the
    handlers (``scope["state"]["kite_session"]``, read back through
    ``request.state``).

    The gate is the outermost layer, so its own 401 never passes through
    ``_SecurityHeadersMiddleware``: it attaches the same header set itself,
    from the shared ``_security_headers`` definition — the middleware order
    stays exactly as it was."""

    def __init__(self, app, session_of):
        self.app = app
        self.session_of = session_of

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("root_path", "") + scope.get("path", "")
        # Every API route needs a session, before its body is even read: a new route is closed by default.
        if path.startswith("/api/") and path not in ("/api/auth/login", "/api/health"):
            session = await asyncio.to_thread(self.session_of, Request(scope))
            if session is None:
                response = JSONResponse({"error": "cần đăng nhập"}, status_code=401,
                                        headers=_security_headers(scope))
                await response(scope, receive, send)
                return
            # Việc 8: auth() in the handler reuses this resolution instead of
            # resolving the session (two store reads, on the event loop) again.
            scope.setdefault("state", {})["kite_session"] = session
        await self.app(scope, receive, send)


# Request-body ceilings (A10, Pha 4): without a cap Starlette buffers a
# JSON body whole in memory and the multipart parser spools an upload to
# disk without bound — an oversized body from a buggy client (or a pasted
# 500 MB "prompt") must meet a clear 413, never a memory/disk blow-up or a
# 500. Tiers sit above every legitimate payload the handlers accept: the
# default 2 MB covers every JSON route (the largest registered field caps
# are 200k-char plan content and 20k-char task fields; a chat prompt of
# 300k characters is ~0.3 MB), 55 MB covers the single-file uploads (bench
# 50 MB, knowledge 20 MB, connect skill 10 MB) plus the 20 MB knowledge
# content edit and OpenCode proxy traffic, and the multi-file knowledge
# upload gets 220 MB (its handler caps each file at 20 MB but not the
# count). Handler-level caps inside a tier keep their own messages.
BODY_LIMIT_BYTES = 2 * 1024 * 1024


BODY_LIMIT_LARGE_BYTES = 55 * 1024 * 1024


BODY_LIMIT_MULTI_UPLOAD_BYTES = 220 * 1024 * 1024


_BODY_LIMIT_LARGE_PREFIXES = ("/api/bench/sets", "/api/knowledge",
                              "/api/connect/skills/upload", "/api/opencode/")


_BODY_LIMIT_MULTI_PREFIXES = ("/api/knowledge-tree/upload",)


def _body_limit_for(path: str) -> int:
    if path.startswith(_BODY_LIMIT_MULTI_PREFIXES):
        return BODY_LIMIT_MULTI_UPLOAD_BYTES
    if path.startswith(_BODY_LIMIT_LARGE_PREFIXES):
        return BODY_LIMIT_LARGE_BYTES
    return BODY_LIMIT_BYTES


class _BodyTooLarge(Exception):
    """Raised by the counting receive below; caught by its own middleware."""


class _BodyLimitMiddleware:
    """The body ceiling as plain ASGI middleware (same style as the session
    gate): a declared Content-Length over the tier is refused before a byte
    is read, and a chunked body is counted as it streams so the refusal
    lands mid-stream instead of after the whole body was buffered/spooled.
    It runs inside the session gate (an anonymous oversized body still gets
    the gate's 401 first) and inside the security-headers middleware, so
    the 413 carries the usual header set."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") not in ("POST", "PUT", "PATCH", "DELETE"):
            await self.app(scope, receive, send)
            return
        path = scope.get("root_path", "") + scope.get("path", "")
        limit = _body_limit_for(path)

        def too_large() -> JSONResponse:
            return JSONResponse(
                {"error": f"nội dung quá lớn; tối đa {limit // (1024 * 1024)} MB"},
                status_code=413)

        for key, value in scope.get("headers", []):
            if key.lower() == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                if declared is not None and declared > limit:
                    await too_large()(scope, receive, send)
                    return
                break
        seen = 0
        started = False

        async def counting_receive():
            nonlocal seen
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body") or b"")
                if seen > limit:
                    # A response already streaming (a proxy reply that began
                    # while the upload still flows) cannot be replaced by a
                    # 413: cut the request body instead and let the app end.
                    if started:
                        return {"type": "http.disconnect"}
                    raise _BodyTooLarge
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await too_large()(scope, receive, send)


# Precompressed front-end assets: {path: (mtime_ns, size, gzip bytes)}. Vite
# asset names carry a content hash, so a cached entry can only go stale when
# the file itself changes — the (mtime_ns, size) pair is checked per request.
_GZIP_ASSET_CACHE: dict[str, tuple[int, int, bytes]] = {}


_GZIP_ASSET_SUFFIXES = {".js", ".css", ".svg", ".json", ".txt", ".html"}


_GZIP_ASSET_MIN_BYTES = 1024


def _gzipped_asset(target: Path) -> bytes | None:
    """gzip bytes for one dist asset, compressed once and cached (Việc 8).

    GZipMiddleware does not compress ``http.response.pathsend`` bodies, so
    FileResponse assets need this explicit path; compressing per request
    would pay the CPU on every cold browser instead of once per build."""
    import gzip as gzip_module

    try:
        stat = target.stat()
    except OSError:
        return None
    if stat.st_size < _GZIP_ASSET_MIN_BYTES:
        return None
    key = str(target)
    hit = _GZIP_ASSET_CACHE.get(key)
    if hit is not None and hit[0] == stat.st_mtime_ns and hit[1] == stat.st_size:
        return hit[2]
    try:
        raw = target.read_bytes()
    except OSError:
        return None
    packed = gzip_module.compress(raw, compresslevel=9)
    if len(packed) >= len(raw):
        return None
    _GZIP_ASSET_CACHE[key] = (stat.st_mtime_ns, stat.st_size, packed)
    return packed
