"""The web back end: FastAPI routes for every tab, the events WebSocket, and two proxies (the OpenCode
server for Chat, Kite's browser for the Worker tab), and the built front end (web/dist).

Security (spec 5.4): one account; argon2 password and TOTP, both needed; 5 wrong tries lock the account
for 15 minutes and 20 from one address in 15 minutes block that address — the same counting guards
re-authentication for sensitive actions, an expired lock restarts the count, and a lock is audited and
notified; 10 one-time recovery codes stand in for a lost authenticator; a session seen from a new
address or browser must re-authenticate before it can write again; the session cookie is
``__Host-`` prefixed, HttpOnly, Secure, SameSite=Strict, 12 hours idle and 7 days at most; every write
needs the session's CSRF token in ``X-CSRF-Token`` and a same-site Origin; WebSockets check Origin;
answers carry a strict Content-Security-Policy; there is no /docs. Sensitive actions go to the audit log.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError

from ..config import ConfigError, gateway_models, load_config
from ..journal import FILES, Journal, read_jsonl, summarize
from ..mcp_server import (KiteToolError, head_and_branch_from_git_files, leased_tasks,
                          stop_stale_chat_processes, sweep_stale_mcp_processes)
from ..session_copies import SessionCopyError, copy_path as _session_copy_path
from ..store import ChatSessionBusyError, SQLiteSchedulerStore, StoreError
from . import environments_store as env_store
from . import knowledge as know
from . import security as sec
from . import workers as wk
from .monitor import finite_json, register_monitor_routes
from .monitor_alerts import register_monitor_alert_routes
from .presets import PROVIDER_PRESETS
from .db import Store, User

IDLE_SECONDS = 12 * 3600
ABSOLUTE_SECONDS = 7 * 86400
LOCK_AFTER, LOCK_SECONDS = 5, 900
IP_LIMIT, IP_WINDOW = 20, 900
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
       "object-src 'none'")
GatewayCall = Callable[[str, str, dict | None], Awaitable[dict]]
OPENCODE_TESTED = "2.4.0"            # the OpenCode version the Chat tab was built and tested against
# Gói 2: soft warning when this many chat sessions are open at once (measured RSS of one
# `kite mcp serve` is ~62 MB; the limit is a warning, never a block).
MAX_OPEN_SESSIONS_SOFT = 10
_SID = r"[A-Za-z0-9_-]{1,80}"
# The OpenCode routes the Chat tab needs, and the body fields it may send: nothing else of the OpenCode
# server (its shell, terminal, file and credential routes) is reachable from the web. A new session is
# always made in the chat folder of its Kite session (Kite sets its location), and a prompt carries
# text only. Without a kite_session_id the new session falls back to the legacy single chat folder.
OPENCODE_ROUTES: tuple[tuple[frozenset, re.Pattern, frozenset | None], ...] = tuple(
    (frozenset(methods.split()), re.compile(pattern.replace("{S}", _SID)), None if keys is None else frozenset(keys))
    for methods, pattern, keys in (
        ("GET", r"api/(info|agent|model|event|permission/request)", None),
        ("GET", r"api/session", None),
        ("POST", r"api/session", ("agent", "kite_session_id")),
        ("GET DELETE", r"api/session/{S}", None),
        ("PATCH", r"api/session/{S}", ("title", "archived")),
        ("GET", r"api/session/{S}/(message|permission|form)", None),
        ("POST", r"api/session/{S}/prompt", ("text",)),
        ("POST", r"api/session/{S}/interrupt", ()),
        ("POST", r"api/session/{S}/agent", ("agent",)),
        ("POST", r"api/session/{S}/permission/{S}/reply", ("decision", "message")),
        ("POST", r"api/session/{S}/form/{S}/reply", ("answer",)),
    ))


class GatewayDown(RuntimeError):
    pass


def _ws_close_reason(text: str) -> str:
    """A WebSocket close reason travels in one control frame: at most 123
    bytes of UTF-8 (RFC 6455). Truncate on a character boundary so a long
    backend message never breaks the close handshake itself."""
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= 123:
        return text
    return encoded[:123].decode("utf-8", "ignore")


def _gateway_error_text(exc: BaseException) -> str:
    """The gateway's own error message behind a ``ctx.gateway()`` failure.

    An HTTP error body carries ``{"error": {"message": ...}}`` (gateway.py
    ``_error``), which the gateway call raises as ``ValueError(that dict)``;
    a reply with no token key is a ``KeyError``. Either way the owner sees
    the real reason the gateway gave, never a dict repr."""
    if isinstance(exc, KeyError):
        return "gateway không trả token của trình duyệt"
    raw = exc.args[0] if exc.args else str(exc)
    if isinstance(raw, dict):
        message = raw.get("message") or raw.get("error")
        if isinstance(message, dict):
            message = message.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        return "gateway trả lỗi không rõ"   # never a dict repr as the reason
    text = str(raw).strip()
    return text or "gateway trả lỗi không rõ"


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


@dataclass
class Session:
    sid: str
    user: User
    csrf: str
    ip: str
    agent: str = ""
    # The request's address or browser differs from the ones this session was opened from: reads keep
    # working, but writes wait for a fresh password + 2FA (see auth() and check_second_factor).
    needs_reauth: bool = False


class WebContext:
    """What the routes need: the config file, the web's store, Kite's operations, the gateway."""

    def __init__(self, config_path: Path, store: Store, sealer: sec.Sealer, *,
                 ops_factory: Callable[[Any], Any], gateway: GatewayCall, clock: Callable[[], float] = time.time,
                 secure_cookies: bool = True, opencode_url: str = "http://127.0.0.1:4096",
                 opencode_password: str | None = None, gateway_ws: str = "ws://127.0.0.1:8787",
                 restart: Callable[[list[str]], Awaitable[dict]] | None = None, dist: Path | None = None,
                 http_factory: Callable | None = None, ledger_factory: Callable[[], Any] | None = None,
                 quota: Callable[[], Awaitable[dict]] | None = None, events_every: float = 2.0,
                 opencode_locator: Callable[[], tuple[str, str | None]] | None = None,
                 chat_dir: Path | None = None) -> None:
        self.config_path = Path(config_path)
        self.store, self.sealer, self.gateway = store, sealer, gateway
        self.clock, self.secure_cookies = clock, secure_cookies
        self.opencode_url, self.opencode_password = opencode_url.rstrip("/"), opencode_password
        self.opencode_locator, self.chat_dir = opencode_locator, chat_dir
        self.gateway_ws, self.restart, self.dist = gateway_ws.rstrip("/"), restart, dist
        self.http_factory, self.quota, self.events_every = http_factory, quota, events_every
        self._ops_factory, self._ledger_factory = ops_factory, ledger_factory
        self._config, self._config_mtime, self._ops = None, None, None

    @property
    def state_dir(self) -> Path:
        return self.config_path.parent

    @property
    def cookie(self) -> str:
        return "__Host-kite" if self.secure_cookies else "kite_session"

    def config(self):
        try:
            mtime: int | None = self.config_path.stat().st_mtime_ns
        except OSError:
            # Missing/unreadable config file: let load_config raise its
            # sanitized ConfigError (400) instead of a bare OSError 500
            # from stat() (A8, Pha 4).
            mtime = None
        if self._config is None or mtime != self._config_mtime:
            self._config, self._config_mtime, self._ops = load_config(self.config_path), mtime, None
        return self._config

    def ops(self):
        config = self.config()
        if self._ops is None:
            self._ops = self._ops_factory(config)
        return self._ops

    def ledger(self):
        if self._ledger_factory is not None:
            return self._ledger_factory()
        from ..relay import SpendLedger

        return SpendLedger(Journal(self.state_dir / "journal").read("spend"))

    def journal(self) -> Journal:
        return Journal(self.state_dir / "journal")

    def opencode(self) -> tuple[str, str | None]:
        """Where the OpenCode server listens and its password (found again on every call: the background
        service may have restarted). Never raises: a locator that fails
        (the password file unreadable, a service.json holding a malformed
        URL) falls back to the configured address — the status routes
        then report OpenCode unreachable instead of failing the request."""
        if self.opencode_locator is not None:
            try:
                url, password = self.opencode_locator()
            except Exception as exc:  # noqa: BLE001 - định vị hỏng là trạng thái, không phải lỗi request
                log.warning("kite web: không định vị được OpenCode (%s: %s); dùng địa chỉ cấu hình",
                            type(exc).__name__, exc)
                return self.opencode_url, self.opencode_password
            if isinstance(url, str) and url:
                return url.rstrip("/"), password if isinstance(password, str) else None
            log.warning("kite web: bộ định vị OpenCode trả địa chỉ lạ (%r); dùng địa chỉ cấu hình", url)
        return self.opencode_url, self.opencode_password


def _session_busy(item: Any) -> bool:
    """An OpenCode 2 session is working when its last ``busy`` time is after its last ``idle`` time."""
    times = item.get("time") if isinstance(item, dict) else None
    if not isinstance(times, dict) or item.get("parentID") or times.get("archived"):
        return False
    busy, idle = times.get("busy"), times.get("idle")
    return isinstance(busy, (int, float)) and (not isinstance(idle, (int, float)) or busy > idle)


def env_cost_usd(journal: Any, tasks: list[dict[str, Any]], env_id: str, *,
                 month_only: bool = False, now: float | None = None) -> float | None:
    """USD spent on tasks of one environment (a lower bound, never fabricated).

    Journal spend records carry ``tag=<task_id>`` (relay.py records
    ``"tag": job.tag``); a task's environment comes from the scheduler store.
    Chat (``"chat"``), bench (``"bench-*"``), pod (``kind="pod"``, no tag) and
    pre-Gói-2 spend have no task link and are excluded. Branch retries tag
    ``"<task_id>-b<N>"``: the suffix is stripped. Unreadable journal: None
    (unknown, not zero).

    With ``month_only``, only records dated in the current UTC month count —
    the same UTC month the spend ledger uses (relay.py ``_month``: "làm mới
    ngày 1, UTC"), so the number matches the "Chi tháng này" label. A record
    without a numeric ``ts`` has no provable month and is skipped in that
    mode (every record the journal itself writes carries ``ts``).
    """
    task_env = {t.get("task_id"): t.get("environment_id") for t in tasks}
    try:
        records = journal.read("spend")
    except Exception:
        return None
    month: tuple[int, int] | None = None
    if month_only:
        current = time.gmtime(now if now is not None else time.time())
        month = (current.tm_year, current.tm_mon)
    total = 0.0
    for record in records:
        tag = record.get("tag")
        if not isinstance(tag, str) or not tag:
            continue
        base = re.sub(r"-b\d+$", "", tag)
        if task_env.get(base) != env_id:
            continue
        if month is not None:
            ts = record.get("ts")
            if not isinstance(ts, (int, float)):
                continue
            stamp = time.gmtime(float(ts))
            if (stamp.tm_year, stamp.tm_mon) != month:
                continue
        usd = record.get("usd")
        if isinstance(usd, (int, float)):
            total += float(usd)
    return round(total, 6)


def env_costs_usd(journal: Any, tasks: list[dict[str, Any]], env_ids: Any, *,
                  now: float | None = None) -> dict[str, tuple[float, float]] | None:
    """env_cost_usd for every environment at once: one journal read, one pass.

    Returns ``{env_id: (all-time USD, current-UTC-month USD)}`` — exactly what
    ``env_cost_usd(..., env_id)`` and ``env_cost_usd(..., env_id, month_only=True,
    now=now)`` return per environment (same tag/branch-suffix/month rules), or
    None when the journal is unreadable (unknown, not zero). The Environments
    page used to re-read the whole spend journal twice per card (Việc 8)."""
    task_env = {t.get("task_id"): t.get("environment_id") for t in tasks}
    try:
        records = journal.read("spend")
    except Exception:
        return None
    current = time.gmtime(now if now is not None else time.time())
    month = (current.tm_year, current.tm_mon)
    totals: dict[str, list[float]] = {str(env_id): [0.0, 0.0] for env_id in env_ids}
    for record in records:
        tag = record.get("tag")
        if not isinstance(tag, str) or not tag:
            continue
        # No str() coercion: env_cost_usd compares the store's environment_id
        # to the string env id as-is, and this helper must agree with it.
        env_id = task_env.get(re.sub(r"-b\d+$", "", tag))
        if not isinstance(env_id, str) or env_id not in totals:
            continue
        usd = record.get("usd")
        if not isinstance(usd, (int, float)):
            continue
        bucket = totals[env_id]
        bucket[0] += float(usd)
        ts = record.get("ts")
        if isinstance(ts, (int, float)):
            stamp = time.gmtime(float(ts))
            if (stamp.tm_year, stamp.tm_mon) == month:
                bucket[1] += float(usd)
    return {env_id: (round(pair[0], 6), round(pair[1], 6)) for env_id, pair in totals.items()}


def find_opencode(home: Path, fallback_url: str, fallback_password: str | None) -> tuple[str, str | None]:
    """OpenCode 2 runs one background server per user (the TUI and the web chat share it): it writes its
    address and password to ``~/.local/state/opencode/service.json``. Only a loopback address is used.
    Without that file: the address in Kite's config and the password in ``secrets/opencode_server_password``."""
    url, password = fallback_url, fallback_password
    try:
        data = json.loads((home / ".local" / "state" / "opencode" / "service.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict) and isinstance(data.get("url"), str):
        host = urlsplit(data["url"]).hostname
        if host in ("127.0.0.1", "localhost", "::1"):
            url = data["url"]
            password = data.get("password") if isinstance(data.get("password"), str) else None
            if password is None:
                try:
                    saved = json.loads((home / ".config" / "opencode" / "service.json").read_text(encoding="utf-8"))
                    password = saved.get("password") if isinstance(saved, dict) else None
                except (OSError, ValueError):
                    password = None
    return url.rstrip("/"), password


# ---------------------------------------------------------------- request bodies
class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=200)
    code: str = Field(max_length=20)        # a 6-digit TOTP code, or a one-time recovery code (XXXX-XXXX-XXXX)


class PasswordIn(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)
    code: str = Field(max_length=12)


class ReauthIn(BaseModel):
    """A fresh password + the current 2FA code (a new 2FA key, or the apply/commit codes)."""
    password: str = Field(max_length=200)
    code: str = Field(max_length=12)


class TotpConfirmIn(BaseModel):
    code: str = Field(max_length=12)


class TaskIn(BaseModel):
    repo: str = Field(max_length=500)
    goal: str = Field(max_length=20000)
    task_type: str = "coding"
    model: str | None = None
    continue_from: str = ""
    ignore_uncommitted: bool = False


class TextIn(BaseModel):
    text: str = Field(default="", max_length=20000)


class NoteIn(BaseModel):
    verdict: str
    reason: str = Field(default="", max_length=2000)


class CommitIn(BaseModel):
    message: str = Field(max_length=2000)
    # Mã một lần cho thao tác commit (khác mã áp patch); do chủ chạy
    # `kite tasks confirm <task-id>` rồi nhập vào UI. Thiếu mã thì ops vẫn
    # rớt "thiếu mã xác nhận" như cũ (fail-closed).
    confirmation_code: str = Field(default="", max_length=500)


class CodeIn(BaseModel):
    """Chỉ mang mã xác nhận một lần cho apply (body tùy chọn để POST không
    body cũ vẫn tới được ops và rớt fail-closed thay vì 422)."""

    confirmation_code: str = Field(default="", max_length=500)


class RepoIn(BaseModel):
    name: str = Field(max_length=100)
    path: str = Field(max_length=500)
    url: str = Field(default="", max_length=500)


class MemoryIn(BaseModel):
    text: str = Field(max_length=2000)
    repo: str = ""


class ExperienceIn(BaseModel):
    repo: str


class RepoConfigIn(BaseModel):
    repo: str
    config: str = Field(max_length=20000)


class StartIn(BaseModel):
    model: str | None = None
    force: bool = False


class SwitchIn(BaseModel):
    on: bool


class BenchIn(BaseModel):
    label: str = ""
    suites: str = "code"
    models: str = ""
    worker: str = ""
    # Network approval (Gói 7, bench-standard §5): the hosts the owner confirmed for this
    # run, after seeing them. The server re-validates them (format + declared in task.yaml)
    # in bench_start; a run without network_ack never gets the network.
    network_ack: bool = False
    network_hosts: list[str] = []


class BenchImportIn(BaseModel):
    """One bench import, from the web UI. The same importers the CLI calls
    (``bench_importers``), so the UI and ``kite bench import`` can never
    disagree about what an import produces. ``src`` / ``repo_checkout`` are
    paths on the Kite machine (like repo registration by path); the
    SWE-bench instance itself arrives as pasted JSON text. ``axis`` is the
    primary-axis override declared at import (chuẩn v2, before the task
    runs): one of the 8 axes, or scoped pairs. For Terminal-Bench the
    pairs are per-category (``"debugging=Coding,mathematics=Suy luận"``)
    and empty maps the TB category/tags (unmapped categories default to
    Coding and say so). For SWE-bench the pairs are per-repo
    (``"django/django=Suy luận"``) or per-instance
    (``"django__django-12345=Coding"``) and empty defaults to Coding
    (the checker is the FAIL_TO_PASS tests of a code fix). The
    ``par_seconds`` / budget fields supply the required fields of an
    overridden Tốc độ / Chi phí axis for either source;
    ``expected_files`` / ``lesson_ref`` do the same for an overridden
    Phân tích / Đúng việc / Trí nhớ axis of either source (TB carries
    neither field, so a TB override to those axes needs them here).
    An override missing its field imports as a skip with the reason,
    not a 400."""

    source: str = ""
    src: str = ""
    task_id: str = ""
    instance_json: str = ""
    instance_id: str = ""
    repo_checkout: str = ""
    agent_timeout: float = 360.0
    test_timeout: float = 60.0
    axis: str = ""
    par_seconds: float | None = None
    cost_budget_gpu_minutes: float | None = None
    cost_budget_usd: float | None = None
    expected_files: list[str] = []
    lesson_ref: str = ""


class RestartIn(BaseModel):
    services: list[str] = ["kite-gateway"]
    force: bool = False


class CleanupIn(BaseModel):
    days: float = 7


class ChatSessionIn(BaseModel):
    environment_id: str | None = None
    title: str | None = Field(default=None, max_length=200)
    kind: str = "chat"


class ChatMoveIn(BaseModel):
    to_env: str


# ---------------------------------------------------------------- the app
def client_ip(request) -> str:
    """The caller's address; behind Caddy on this machine, the one Caddy saw (last X-Forwarded-For entry)."""
    host = request.client.host if request.client else ""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and host in ("127.0.0.1", "::1"):
        return forwarded.split(",")[-1].strip()[:64]
    return host[:64]


def same_origin(request, origin: str | None) -> bool:
    """A browser's Origin must be this site: its host and port are the ones the request came to."""
    if not origin:
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    return bool(parts.netloc) and parts.netloc.lower() == (request.headers.get("host") or "").lower()


# Error-envelope contract (A10, Pha 4): every error body is JSON with a
# Vietnamese "error" message (422 also keeps its structured "detail"),
# never carries the server's absolute paths, and never a stack. The
# scrub below strips the server's own roots (home, state dir, config
# dir) from messages built out of exception text; a repo path the owner
# typed stays readable as a relative path.
def _scrub_error_text(text: str, roots: tuple[str, ...]) -> str:
    # A message carrying a lone surrogate would fail JSON encoding
    # inside the error handler itself: replace unencodable characters.
    text = text.encode("utf-8", "replace").decode("utf-8")
    roots = sorted({str(root) for root in roots} | {str(Path.home())},
                   key=len, reverse=True)
    for root in roots:
        text = text.replace(root + "/", "").replace(root, Path(root).name)
    return text

def _api_route_methods(app: FastAPI, path: str) -> set[str]:
    """Every method the real API routes matching ``path`` accept.

    Router-mounted routes are not flat in app.routes (FastAPI nests
    them in _IncludedRouter), so their effective_route_contexts() are
    scanned too (A1). The SPA catch-all is excluded: it is not an API
    route, and counting its GET is what made nonexistent API paths
    answer 405 instead of 404 (A10)."""
    def _shapes():
        for route in app.routes:
            if isinstance(route, APIRoute):
                yield route
            elif hasattr(route, "effective_route_contexts"):
                yield from route.effective_route_contexts()

    return {method for route in _shapes()
            if getattr(route, "path", None) != "/{path:path}"
            and route.path_regex.match(path)
            for method in (route.methods or set())}


def install_error_handlers(app: FastAPI, *, scrub_roots: tuple[str | Path, ...] = ()) -> None:
    """Register the A10 error-envelope handlers on ``app``.

    The one mapping every Kite web app answers errors with; create_app
    installs it with the server's own roots to scrub, and router-level
    test apps install the same handlers so a bare-router fixture can
    never drift from the real envelope (A10)."""
    roots = tuple(str(root) for root in scrub_roots)

    @app.exception_handler(ConfigError)
    async def config_error(_request, exc):
        # Config validation messages name fields in English (they are also
        # the CLI's messages); the web envelope frames them in Vietnamese
        # and keeps the field detail the owner needs to fix the file.
        return JSONResponse({"error": f"cấu hình không hợp lệ: {_scrub_error_text(str(exc), roots)}"},
                            status_code=400)

    @app.exception_handler(GatewayDown)
    async def gateway_down(_request, exc):
        return JSONResponse({"error": f"không gọi được gateway: {_scrub_error_text(str(exc), roots)}"},
                            status_code=502)

    @app.exception_handler(KiteToolError)
    async def tool_error(_request, exc):
        # Gói 2/Gói 3: an apply error carries structured fields (ApplyConflictError, defined by
        # worker (b) in mcp_server.py); an ordinary tool error stays {"error": str} as before.
        body: dict[str, Any] = {"error": _scrub_error_text(str(exc), roots)}
        # The structured fields are coerced to the shapes the front end
        # reads (str / list[str]): a malformed attribute on an error must
        # not turn this handler itself into a 500 (A7).
        code = getattr(exc, "code", None)
        if code is not None:
            body["code"] = str(code)
        task_id = getattr(exc, "task_id", None)
        if task_id is not None:
            body["task_id"] = str(task_id)
        head = getattr(exc, "head", None)
        if head is not None:
            body["head"] = str(head)
        failed_files = getattr(exc, "failed_files", None)
        if failed_files is not None:
            body["failed_files"] = ([str(f) for f in failed_files]
                                    if isinstance(failed_files, (list, tuple))
                                    else [str(failed_files)])
        return JSONResponse(body, status_code=400)

    @app.exception_handler(ValueError)
    async def value_error(_request, exc):
        # A body that is not JSON / not UTF-8 reaches here from handlers
        # that call request.json() without their own guard: answer in
        # Vietnamese instead of echoing the codec's English text (A10).
        if isinstance(exc, json.JSONDecodeError):
            message = "nội dung gửi lên không phải JSON hợp lệ"
        elif isinstance(exc, UnicodeDecodeError):
            message = "nội dung gửi lên không phải văn bản UTF-8 hợp lệ"
        elif isinstance(exc, UnicodeEncodeError):
            # A stored value carrying a lone surrogate (a "\ud800" escape in
            # the config file) cannot be encoded into a response: name the
            # problem in Vietnamese instead of echoing the codec (A9).
            message = "dữ liệu chứa ký tự không hợp lệ (không mã hóa được UTF-8)"
        else:
            message = _scrub_error_text(str(exc), roots)
        return JSONResponse({"error": message}, status_code=400)

    @app.exception_handler(RecursionError)
    async def recursion_error(_request, _exc):
        # The realistic source is a pathologically nested JSON body (the
        # C scanner recurses per level): a client error, not a 500 (A10).
        return JSONResponse({"error": "nội dung gửi lên lồng nhau quá sâu"}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc):
        # Pydantic's default 422 echoes the submitted value as "input" (for a
        # missing field, the whole body) — a password, TOTP code, confirmation
        # code or API key sent in a malformed body must never ride back in a
        # response that proxies and logs may keep. Keep type/loc/msg only.
        # The envelope also carries the Vietnamese "error" summary every
        # other error uses, so the page shows a sentence instead of raw
        # JSON; a body that is not JSON at all (json_invalid) is a 400 —
        # malformed syntax — while schema mismatches stay 422 (A10).
        detail = [{"type": error.get("type"), "loc": list(error.get("loc") or ()),
                   "msg": error.get("msg")} for error in exc.errors()]
        if any(d["type"] == "json_invalid" for d in detail):
            return JSONResponse(
                {"error": "nội dung gửi lên không phải JSON hợp lệ", "detail": detail},
                status_code=400)
        return JSONResponse(
            {"error": "dữ liệu gửi lên không hợp lệ", "detail": detail}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        detail = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        headers = dict(getattr(exc, "headers", None) or {})
        status = exc.status_code
        path = request.url.path
        if status == 405 and path.startswith("/api/"):
            # Starlette's own 405 names only the first partially matching
            # route's methods, and the SPA catch-all's GET made every
            # nonexistent API path look method-wrong. Recompute from the
            # real routes: no real route → the API does not exist (404);
            # otherwise Allow is the full union (A10).
            allowed = _api_route_methods(app, path)
            if not allowed:
                return JSONResponse({"error": "không có API này"}, status_code=404)
            headers["Allow"] = ", ".join(sorted(allowed))
        elif status == 405:
            # Outside /api/ only page paths exist, and a page serves GET
            # and HEAD alone: Starlette's own 405 (e.g. OPTIONS) would
            # advertise the catch-all's write methods, which page()
            # refuses — Allow must name only what is really served.
            headers["Allow"] = "GET, HEAD"
        if detail == "Method Not Allowed":
            detail = "phương thức không được phép"
        elif detail == "Not Found":
            detail = "không có API này" if path.startswith("/api/") else "không có trang này"
        elif detail == "There was an error parsing the body":
            detail = "nội dung gửi lên không đọc được: không phải văn bản UTF-8 hoặc JSON hợp lệ"
        return JSONResponse({"error": _scrub_error_text(detail, roots)}, status_code=status,
                            headers=headers or None)

    @app.exception_handler(Exception)
    async def unhandled_error(request, _exc):
        # A 500 is built by ServerErrorMiddleware, outside every user
        # middleware, so _SecurityHeadersMiddleware never sees it: attach the
        # same header set here, from the shared _security_headers definition.
        # The body is fixed text either way (no stack, no secret), and
        # ServerErrorMiddleware re-raises after sending, so the server log
        # keeps the traceback as before. On /api/ the fixed body is the
        # usual JSON error envelope, so the page's error reader shows a
        # Vietnamese sentence instead of raw English plain text (A10).
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "lỗi máy chủ nội bộ"}, status_code=500,
                                headers=_security_headers(request.scope))
        return PlainTextResponse("Internal Server Error", status_code=500,
                                 headers=_security_headers(request.scope))


def create_app(ctx: WebContext, *, start_scheduler: bool = False) -> FastAPI:
    """Build the web app.

    ``start_scheduler`` is True only for the real server (``cli.py`` ``_web_serve``): the
    Gói 4 scheduler engine (plan schedules + 00:00 secretary report + 5-minute
    needs-decision scan) runs as a background task of the web process. Tests and other
    callers get no engine.
    """

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        task = None
        if start_scheduler:
            try:
                from .scheduler_wiring import start_scheduler_engine

                task = start_scheduler_engine(ctx)
            except Exception as exc:
                print(f"kite web: không khởi động được động cơ hẹn giờ ({exc}); lịch sẽ không chạy",
                      file=sys.stderr, flush=True)
            # One sweep at startup (Gói 2 teardown): sessions archived/deleted while the
            # web was down left orphaned `kite mcp serve` processes behind.
            try:
                swept = await asyncio.to_thread(
                    sweep_stale_mcp_processes, ctx.state_dir, ctx.config_path)
                if swept:
                    print(f"kite web: đã dọn {len(swept)} process MCP mồ côi khi khởi động",
                          file=sys.stderr, flush=True)
            except Exception as exc:  # noqa: BLE001 - a failed sweep must not block startup
                print(f"kite web: không quét được process MCP mồ côi khi khởi động ({exc})",
                      file=sys.stderr, flush=True)
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="Kite", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
    # Việc 8: nén HTTP cho JSON/text >= 1KB (asset JS/CSS đi đường nén sẵn
    # trong handler trang bên dưới). Level 6: cân bằng CPU/tỉ lệ nén cho
    # response động; asset tĩnh nén level 9 một lần rồi cache.
    app.add_middleware(_GZipMiddleware, minimum_size=1024, compresslevel=6)

    # Added before the security-headers and session-gate middleware so the
    # execution order is session gate → security headers → body limit:
    # an anonymous oversized body still meets the gate's 401 first, and a
    # 413 carries the security header set (A10).
    app.add_middleware(_BodyLimitMiddleware)

    app.add_middleware(_SecurityHeadersMiddleware)

    # Error-envelope contract (A10): the shared handler set, scrubbing
    # this server's own roots (state dir, config dir, home) from messages
    # built out of exception text.
    install_error_handlers(app, scrub_roots=(ctx.state_dir, ctx.config_path.parent))

    # ------------------------------------------------------------------ sessions
    def session_of(request) -> Session | None:
        token = request.cookies.get(ctx.cookie)
        if not token:
            return None
        sid = sec.digest(token)
        row = ctx.store.session(sid)
        now = ctx.clock()
        if row is None:
            return None
        if now - row.last_seen > IDLE_SECONDS or now - row.created_at > ABSOLUTE_SECONDS:
            ctx.store.drop_session(sid)
            return None
        user = ctx.store.user(row.user_id)
        if user is None:
            return None
        if now - row.last_seen > 60:
            ctx.store.touch_session(sid)
        ip, agent = client_ip(request), request.headers.get("user-agent", "")
        # A stored empty half (a sign-in with no User-Agent, say) still binds:
        # the first browser/address actually seen differs from "nothing seen
        # yet", so it must re-authenticate like any other change. Only when
        # both sides are empty is there nothing to differ from.
        drift = bool(((row.ip or ip) and row.ip != ip) or ((row.agent or agent) and row.agent != agent))
        return Session(sid, user, row.csrf, ip, agent, drift)

    app.add_middleware(_RequireSessionMiddleware, session_of=session_of)

    # Writes stay open on a drifted session only where re-authentication itself happens (and signing
    # out, which must always work); a successful check_second_factor adopts the new address/browser.
    REAUTH_PATHS = ("/api/auth/password", "/api/auth/totp/begin", "/api/auth/totp/confirm",
                    "/api/auth/logout")

    def auth(request: Request) -> Session:
        session = getattr(request.state, "kite_session", None) or session_of(request)
        if session is None:
            raise HTTPException(401, "cần đăng nhập")
        if request.method not in SAFE_METHODS:
            origin = request.headers.get("origin")
            if origin is not None and not same_origin(request, origin):
                raise HTTPException(403, "yêu cầu từ trang khác")
            # Compare as bytes: a header carrying non-ASCII bytes decodes to
            # a str compare_digest rejects with TypeError — a malformed
            # token is a 403, never a 500.
            if not hmac.compare_digest(request.headers.get("x-csrf-token", "").encode("utf-8", "surrogatepass"),
                                       session.csrf.encode()):
                raise HTTPException(403, "thiếu mã CSRF")
            if session.needs_reauth and request.url.path not in REAUTH_PATHS:
                raise HTTPException(403, "phiên đăng nhập đã đổi địa chỉ IP hoặc trình duyệt; "
                                         "nhập lại mật khẩu và mã 2FA ở trang tài khoản để tiếp tục")
        return session

    def audit(session: Session | None, action: str, target: str = "", ok: bool = True,
              detail: dict | None = None, *, ip: str = "", username: str = "") -> None:
        ctx.store.audit(session.user.username if session else username, session.ip if session else ip, action,
                        target, ok, detail)

    def note_lockout(username: str, ip: str) -> None:
        """Best effort: tell the owner the account just locked (ntfy, when configured — the same
        mechanism the settings page tests). A notification problem never breaks signing in."""
        try:
            config = ctx.config()
            if not config.notify.ntfy:
                return
            from .. import notify
            from ..config import resolve_secret

            notify.send(resolve_secret(config.notify.ntfy), "Kite: tài khoản web bị khóa",
                        f"Tài khoản {username} tạm khóa {LOCK_SECONDS // 60} phút vì nhập sai nhiều lần "
                        f"(lần gần nhất từ {ip}). Nếu không phải bạn, hãy kiểm tra máy.")
        except Exception:
            pass

    def register_failure(user: User, ip: str, now: float) -> bool:
        """One more wrong try against the account (sign-in or re-authentication — both count the same).
        True when this try locks the account; the lock is audited as its own event. A lock that has
        already expired starts the count from zero, so the owner is never one typo away from a fresh
        lock for the rest of time — an attacker must spend a full set of tries on every lock. The
        count itself is the store's atomic increment: parallel guesses must not lose each other's
        failures and slip past the lock."""
        locked = ctx.store.register_failure(user.id, now=now, lock_after=LOCK_AFTER,
                                            lock_seconds=LOCK_SECONDS)
        if locked:
            ctx.store.audit(user.username, ip, "lockout", user.username, False,
                            {"minutes": LOCK_SECONDS // 60})
        return locked

    def set_cookie(response: Response, token: str) -> None:
        response.set_cookie(ctx.cookie, token, max_age=ABSOLUTE_SECONDS, httponly=True, secure=ctx.secure_cookies,
                            samesite="strict", path="/")

    # ------------------------------------------------------------------ auth
    # Sign-in attempts run one at a time: the per-address count, the account
    # lock and the TOTP spend are check-then-act sequences, and a parallel
    # burst must not slip guesses past a lock that has not landed yet (the
    # atomic store counters are the second line, for the re-auth paths that
    # run in threads). One owner signs in rarely; serializing costs nothing.
    _login_lock = asyncio.Lock()

    @app.post("/api/auth/login")
    async def login(body: LoginIn, request: Request, response: Response):
        ip = client_ip(request)
        origin = request.headers.get("origin")
        if origin is not None and not same_origin(request, origin):
            raise HTTPException(403, "yêu cầu từ trang khác")
        async with _login_lock:
            if ctx.store.failures_from(ip, IP_WINDOW) >= IP_LIMIT:
                raise HTTPException(429, "quá nhiều lần đăng nhập sai từ địa chỉ này; thử lại sau 15 phút")
            if not ctx.store.user_count():
                raise HTTPException(409, "máy này chưa có tài khoản: chạy `sudo kite-stack admin` (hoặc `kite web admin`) "
                                         "trên máy")
            now = ctx.clock()
            user = ctx.store.user_by_name(body.username.strip())
            if user is not None and user.locked_until > now:
                ctx.store.attempt(ip, body.username, False)
                raise HTTPException(429, f"tài khoản tạm khóa {round((user.locked_until - now) / 60) or 1} phút "
                                         "vì nhập sai nhiều lần")
            password_ok = await asyncio.to_thread(sec.verify_password, user.password_hash if user else None, body.password)
            counter = None
            via_recovery = False
            if user is not None and password_ok:
                counter = sec.verify_totp(ctx.sealer.unseal(user.totp_secret), body.code, now=now,
                                          last_counter=user.totp_last)
                if counter is None:
                    # A one-time recovery code stands in for the 2FA code exactly once (it is spent here,
                    # and only ever behind a correct password).
                    via_recovery = await asyncio.to_thread(ctx.store.use_recovery_code, user.id,
                                                           sec.recovery_digest(body.code))
            # The counter is claimed atomically: a code verified against a
            # snapshot is only spent when this UPDATE wins, so the same code
            # can never sign in twice, however the attempts interleave.
            claimed = counter is None or ctx.store.claim_totp_counter(user.id, counter)
            if user is None or not password_ok or (counter is None and not via_recovery) or not claimed:
                ctx.store.attempt(ip, body.username, False)
                if user is not None and register_failure(user, ip, now):
                    await asyncio.to_thread(note_lockout, user.username, ip)
                audit(None, "login", body.username[:64], False, ip=ip, username=body.username[:64])
                raise HTTPException(401, "sai tên đăng nhập, mật khẩu hoặc mã 2FA")
            ctx.store.update_user(user.id, failed=0, locked_until=0.0)
            ctx.store.attempt(ip, user.username, True)
            ctx.store.prune_sessions(idle=IDLE_SECONDS, absolute=ABSOLUTE_SECONDS)
            token, csrf = sec.new_token(), sec.new_token()
            ctx.store.add_session(sec.digest(token), user.id, csrf, ip, request.headers.get("user-agent", ""))
            if await asyncio.to_thread(_needs_rehash, user.password_hash):
                ctx.store.update_user(user.id, password_hash=await asyncio.to_thread(sec.hash_password, body.password))
            set_cookie(response, token)
            ctx.store.audit(user.username, ip, "login_recovery" if via_recovery else "login", user.username, True)
            return {"username": user.username, "csrf": csrf}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response):
        session = auth(request)
        ctx.store.drop_session(session.sid)
        response.delete_cookie(ctx.cookie, path="/", secure=ctx.secure_cookies, httponly=True, samesite="strict")
        audit(session, "logout")
        return {"ok": True}

    @app.get("/api/auth/me")
    async def me(request: Request):
        session = auth(request)
        return {"username": session.user.username, "csrf": session.csrf,
                "sessions": ctx.store.list_sessions(session.user.id)}

    @app.post("/api/auth/logout-others")
    async def logout_others(request: Request):
        session = auth(request)
        dropped = ctx.store.drop_sessions(session.user.id, keep=session.sid)
        audit(session, "logout_others", detail={"sessions": dropped})
        return {"dropped": dropped}

    def check_second_factor(session: Session, password: str, code: str) -> int:
        """Re-proving both factors for a sensitive action, with the same protections as signing in:
        the per-address limit, the account's failure counter and its lock all apply here too — a
        session on its own is not a licence to guess at the password and the 2FA code forever.
        Success clears the counter (like a sign-in) and adopts the session's current address and
        browser, which is what releases a session that drifted (see session_of)."""
        user = ctx.store.user(session.user.id)
        now, ip = ctx.clock(), session.ip
        if ctx.store.failures_from(ip, IP_WINDOW) >= IP_LIMIT:
            audit(session, "reauth", ok=False, detail={"reason": "ip_limited"})
            raise HTTPException(429, "quá nhiều lần nhập sai từ địa chỉ này; thử lại sau 15 phút")
        if user.locked_until > now:
            raise HTTPException(429, f"tài khoản tạm khóa {round((user.locked_until - now) / 60) or 1} phút "
                                     "vì nhập sai nhiều lần")
        counter = sec.verify_totp(ctx.sealer.unseal(user.totp_secret), code, now=now,
                                  last_counter=user.totp_last)
        password_ok = sec.verify_password(user.password_hash, password)
        if not password_ok or counter is None:
            ctx.store.attempt(ip, user.username, False)
            locked = register_failure(user, ip, now)
            audit(session, "reauth", ok=False)
            if locked:
                note_lockout(user.username, ip)
            raise HTTPException(403, "mật khẩu hoặc mã 2FA không đúng")
        # The snapshot above may be stale by the time the (slow) password
        # check returns: re-read the lock, then claim the counter atomically
        # so a code spent by a parallel re-authentication or sign-in cannot
        # be spent again here.
        fresh = ctx.store.user(user.id)
        if fresh is not None and fresh.locked_until > now:
            audit(session, "reauth", ok=False, detail={"reason": "locked"})
            raise HTTPException(429, f"tài khoản tạm khóa {round((fresh.locked_until - now) / 60) or 1} phút "
                                     "vì nhập sai nhiều lần")
        if not ctx.store.claim_totp_counter(user.id, counter):
            ctx.store.attempt(ip, user.username, False)
            locked = register_failure(user, ip, now)
            audit(session, "reauth", ok=False, detail={"reason": "code_replayed"})
            if locked:
                note_lockout(user.username, ip)
            raise HTTPException(403, "mật khẩu hoặc mã 2FA không đúng")
        ctx.store.attempt(ip, user.username, True)
        ctx.store.update_user(user.id, failed=0, locked_until=0.0)
        ctx.store.update_session_fingerprint(session.sid, ip, session.agent)
        return counter

    @app.post("/api/auth/password")
    async def change_password(body: PasswordIn, request: Request):
        session = auth(request)
        # The new password is judged before the 2FA code is spent: a weak
        # password must not burn the one-time code the retry needs.
        problem = sec.password_problem(body.new)
        if problem:
            raise HTTPException(400, problem)
        counter = await asyncio.to_thread(check_second_factor, session, body.current, body.code)
        hashed = await asyncio.to_thread(sec.hash_password, body.new)
        ctx.store.update_user(session.user.id, password_hash=hashed, password_changed_at=ctx.clock(),
                              totp_last=counter)
        dropped = ctx.store.drop_sessions(session.user.id, keep=session.sid)
        audit(session, "password_changed", detail={"other_sessions_closed": dropped})
        return {"ok": True, "other_sessions_closed": dropped}

    @app.post("/api/auth/totp/begin")
    async def totp_begin(body: ReauthIn, request: Request):
        session = auth(request)
        counter = await asyncio.to_thread(check_second_factor, session, body.password, body.code)
        secret = sec.new_totp_secret()
        ctx.store.update_user(session.user.id, totp_pending=ctx.sealer.seal(secret), totp_last=counter)
        audit(session, "totp_begin")
        return {"secret": secret, "uri": sec.otpauth_uri(secret, session.user.username),
                "next": "thêm mã này vào app xác thực rồi gửi mã 6 số đầu tiên tới /api/auth/totp/confirm"}

    @app.post("/api/auth/totp/confirm")
    async def totp_confirm(body: TotpConfirmIn, request: Request):
        session = auth(request)
        user = ctx.store.user(session.user.id)
        if not user.totp_pending:
            raise HTTPException(400, "chưa bắt đầu đổi 2FA")
        # A wrong confirm code counts like a wrong sign-in / re-auth code
        # (same per-address limit, failure counter and lock as
        # check_second_factor): the pending key must not be brute-forceable
        # through this endpoint while a rotation is in flight.
        now, ip = ctx.clock(), session.ip
        if ctx.store.failures_from(ip, IP_WINDOW) >= IP_LIMIT:
            audit(session, "totp_changed", ok=False, detail={"reason": "ip_limited"})
            raise HTTPException(429, "quá nhiều lần nhập sai từ địa chỉ này; thử lại sau 15 phút")
        if user.locked_until > now:
            raise HTTPException(429, f"tài khoản tạm khóa {round((user.locked_until - now) / 60) or 1} phút "
                                     "vì nhập sai nhiều lần")
        secret = ctx.sealer.unseal(user.totp_pending)
        counter = sec.verify_totp(secret, body.code, now=now)
        if counter is None:
            ctx.store.attempt(ip, user.username, False)
            locked = register_failure(user, ip, now)
            audit(session, "totp_changed", ok=False, detail={"reason": "bad_code"})
            if locked:
                note_lockout(user.username, ip)
            raise HTTPException(400, "mã chưa đúng; kiểm tra giờ trên điện thoại")
        # Generate before storing anything: a generation failure leaves the
        # pending rotation (and every session) untouched.
        try:
            codes = sec.new_recovery_codes()
        except RuntimeError:
            audit(session, "totp_changed", ok=False, detail={"reason": "generation_failed"})
            raise HTTPException(503, "không sinh được mã khôi phục; thử lại sau") from None
        # Promote by compare-and-swap on the pending value verified above: a
        # cancel (or a fresh begin) that landed while this confirmation was
        # in flight must win, so a cancelled key can never become the live
        # one. On a lost race nothing has been stored yet — the old key,
        # its recovery codes and every session stay exactly as they were.
        if not ctx.store.promote_totp_pending(user.id, user.totp_pending, counter):
            audit(session, "totp_changed", ok=False, detail={"reason": "pending_changed"})
            raise HTTPException(400, "vòng đổi 2FA đã bị hủy hoặc đã bắt đầu lại; bắt đầu lại từ đầu")
        ctx.store.attempt(ip, user.username, True)
        ctx.store.replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
        # The old key and its codes are retired: sessions opened under them
        # go too, except this one (the same rule a password change applies).
        dropped = ctx.store.drop_sessions(user.id, keep=session.sid)
        audit(session, "totp_changed", detail={"other_sessions_closed": dropped})
        return {"ok": True, "recovery_codes": codes, "other_sessions_closed": dropped,
                "next": "lưu các mã khôi phục này ở nơi an toàn (chỉ hiện lần này): mỗi mã đăng nhập "
                        "thay mã 2FA được đúng một lần khi mất điện thoại"}

    @app.post("/api/auth/totp/cancel")
    async def totp_cancel(request: Request):
        # Cancelling a pending rotation clears the pending key so the secret
        # begin just showed can no longer be confirmed; the active key was
        # never touched, so the old app keeps working. Idempotent: cancelling
        # with nothing pending is a no-op success.
        session = auth(request)
        user = ctx.store.user(session.user.id)
        cancelled = bool(user.totp_pending)
        if cancelled:
            ctx.store.update_user(user.id, totp_pending=None)
        audit(session, "totp_cancel", detail={"cancelled": cancelled})
        return {"ok": True, "cancelled": cancelled}

    # ------------------------------------------------------------------ gateway helpers
    async def gateway_status() -> dict | None:
        # A status probe never raises: a gateway HTTP error (ctx.gateway
        # raises ValueError for status >= 400) or a garbled non-dict body
        # is "gateway down" for every reader of this probe, exactly like
        # GatewayDown — letting it escape turned /api/overview and
        # /api/workers into 500s while the gateway was merely refusing
        # (U5 Pha 4; the monitor probe already treats it this way).
        try:
            status = await ctx.gateway("GET", "/status", None)
        except Exception:  # noqa: BLE001 - any gateway failure is "down" here
            return None
        return status if isinstance(status, dict) else None

    async def _gateway_status_for_chat() -> Any:
        """Probe riêng cho taxonomy chat-ready: gateway không trả lời/lỗi
        HTTP → None (gateway_down); gateway trả lời nhưng thân lạ hình
        dạng (không phải dict) → trả nguyên văn để nơi đọc xếp vào
        "không khẳng định được gateway_loaded" (không chặn chat), khác
        ``gateway_status`` của trang Worker/Overview vốn gộp thân lạ
        thành down."""
        try:
            return await ctx.gateway("GET", "/status", None)
        except Exception:  # noqa: BLE001 - gateway trả lỗi HTTP cũng là "down" ở đây
            return None

    async def _chat_not_ready() -> tuple[str, str] | None:
        """``(reason, thông điệp)`` khi một session chat mới chưa bắt đầu
        được; None khi sẵn sàng. Cùng taxonomy với ``_chat_info_report``
        (V1-3) trừ ``opencode.reachable``: OpenCode không nghe cổng thì
        đường gọi OpenCode tự trả 502 đúng nghĩa, cổng này chỉ chặn các
        trạng thái cấu hình/gateway (409 đúng lý do, V1-9b). ``gateway_loaded``
        không khẳng định được (status không có danh sách worker) thì không
        chặn, nhất quán với ``_chat_info_report``."""
        try:
            config = ctx.config()
            models = gateway_models(config)
        except Exception as exc:  # noqa: BLE001 - config hỏng là trạng thái, không phải lỗi request
            return ("config_error",
                    f"không đọc được cấu hình Kite ({type(exc).__name__}): "
                    "kiểm tra lại cấu hình worker rồi thử lại")
        if not models:
            return ("no_worker", "chưa có worker nào phục vụ model: thêm worker rồi thử lại")
        status = await _gateway_status_for_chat()
        if status is None:
            return ("gateway_down", "gateway không trả lời: khởi động lại Kite rồi thử lại")
        if isinstance(status, dict) and isinstance(status.get("workers"), list):
            loaded = {str(w["worker_id"]) for w in status["workers"]
                      if isinstance(w, dict) and w.get("worker_id")}
            gateway_loaded = any(p.effective_worker_id in loaded
                                 for p in config.providers
                                 if p.adapter in ("pull", "relay") and p.enabled
                                 and set(p.model_ids) & set(models))
            if not gateway_loaded:
                return ("gateway_pending",
                        "worker đã tạo nhưng gateway chưa nạp cấu hình: chờ gateway "
                        "nạp xong (hoặc khởi động lại gateway ở trang Worker) rồi thử lại")
        return None

    # ------------------------------------------------------------------ overview
    # Gói 8 — Giám sát: GET /api/monitor (worker (a)) + route cảnh báo (worker (c)).
    register_monitor_routes(app, ctx, auth)
    register_monitor_alert_routes(app, ctx, auth)

    @app.get("/api/overview")
    async def overview(request: Request):
        auth(request)
        # Việc 8: gateway status, the task list and the Kaggle quota are
        # independent — fetch them together; the ledger read + restart-state
        # reconcile + row building (file and journal work) run in a thread.
        async def _quota():
            if ctx.quota is None:
                return None
            try:
                return finite_json(await ctx.quota())
            except Exception:
                return None

        async def _tasks():
            # A failing task source degrades the counts to zero (the page
            # still shows workers/quota) instead of taking the overview
            # down with a 500 — same law as the /cards degradation.
            try:
                return await ctx.ops().list_tasks(limit=50)
            except Exception:
                return []

        status, tasks, quota = await asyncio.gather(
            gateway_status(), _tasks(), _quota())

        def _rows():
            config = ctx.config()
            restart = wk.observe_gateway_status(ctx.state_dir, config, status)
            rows = wk.worker_rows(config, status, ctx.ledger(), _auto_click(ctx),
                                  restart_pending=restart["pending"],
                                  gateway_reachable=restart["gateway_reachable"])
            return restart, rows

        restart, rows = await asyncio.to_thread(_rows)
        counts: dict[str, int] = {}
        for task in tasks:
            if isinstance(task, dict) and isinstance(task.get("state"), str):
                counts[task["state"]] = counts.get(task["state"], 0) + 1

        def _job_count(value: Any) -> int:
            # A garbled count from the gateway is 0, never a string the
            # page would render as a number (U5 Pha 4).
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0
            return max(0, int(value)) if math.isfinite(value) else 0

        return {"gateway_up": status is not None, "gateway_reachable": restart["gateway_reachable"],
                "restart_needed": restart["restart_needed"], "workers": rows,
                "queued_jobs": _job_count((status or {}).get("queued_jobs", 0)),
                "running_jobs": _job_count((status or {}).get("running_jobs", 0)),
                "spend": {"today_usd": round(sum(r["spend"]["today_usd"] for r in rows), 4),
                          "month_usd": round(sum(r["spend"]["month_usd"] for r in rows), 4)},
                "tasks": {"counts": counts, "recent": tasks[:10]}, "gpu_quota": quota}

    # ------------------------------------------------------------------ providers and workers
    @app.get("/api/provider-types")
    async def provider_types(request: Request):
        auth(request)
        return {"types": wk.PROVIDER_TYPES}

    @app.get("/api/provider-presets")
    async def provider_presets(request: Request):
        auth(request)
        return {"presets": PROVIDER_PRESETS}

    @app.post("/api/providers/test")
    async def provider_test(request: Request):
        auth(request)
        body = await _json(request)
        return await wk.test_connection(body, session_factory=ctx.http_factory)

    @app.get("/api/workers")
    async def workers(request: Request):
        auth(request)
        status = await gateway_status()
        # Pending restart là trạng thái bền của web (workers.observe_gateway_status):
        # reload trang hay gateway đang tắt đều không làm mất cờ; gateway không trả
        # lời thì gateway_reachable=false và từng worker mang gateway_state="unknown".
        # Việc 8: the reconcile + ledger read + row building run in a thread
        # (observe_gateway_status holds its own lock, so the state file's
        # read-modify-write stays indivisible).
        def _rows():
            config = ctx.config()
            restart = wk.observe_gateway_status(ctx.state_dir, config, status)
            return restart, wk.worker_rows(config, status, ctx.ledger(), _auto_click(ctx),
                                           restart_pending=restart["pending"],
                                           gateway_reachable=restart["gateway_reachable"])

        restart, rows = await asyncio.to_thread(_rows)
        return {"gateway_up": status is not None, "gateway_reachable": restart["gateway_reachable"],
                "restart_needed": restart["restart_needed"],
                "workers": rows}

    @app.post("/api/workers")
    async def add_worker(request: Request):
        session = auth(request)
        body = await _json(request)
        try:
            report = wk.add_worker(ctx.config_path, body, sealer=ctx.sealer)
        except ConfigError as exc:
            audit(session, "worker_add", str(body.get("id", "")), False, {"error": str(exc), "type": body.get("type")})
            # Trùng id là xung đột trạng thái (409), không phải body sai (400):
            # cùng cách PATCH/DELETE worker không tồn tại trả 404 ở dưới.
            if str(exc).endswith("đã có"):
                raise HTTPException(409, str(exc)) from exc
            raise
        wk.note_worker_config_changed(ctx.state_dir, ctx.config(), report["added"])
        audit(session, "worker_add", report["added"], True, {"type": report["type"]})
        return report

    @app.patch("/api/workers/{worker_id}")
    async def edit_worker(worker_id: str, request: Request):
        session = auth(request)
        body = await _json(request)
        try:
            report = wk.update_worker(ctx.config_path, worker_id, body, sealer=ctx.sealer)
        except ConfigError as exc:
            # Worker khong ton tai la 404, nhu start/stop (worker_kind) va nhu
            # DELETE /api/repos/{id la}; cac ConfigError khac (truong khong sua
            # duoc, ...) van 400.
            if str(exc).startswith("không có worker "):
                raise HTTPException(404, str(exc)) from exc
            raise
        wk.note_worker_config_changed(ctx.state_dir, ctx.config(), worker_id)
        audit(session, "worker_update", worker_id, True,
              {"fields": [k for k in body if k not in wk.SECRET_FIELDS],
               "keys_changed": [k for k in body if k in wk.SECRET_FIELDS]})
        return report

    @app.delete("/api/workers/{worker_id}")
    async def delete_worker(worker_id: str, request: Request):
        session = auth(request)
        try:
            report = wk.remove_worker(ctx.config_path, worker_id)
        except ConfigError as exc:
            if str(exc).startswith("không có worker "):
                raise HTTPException(404, str(exc)) from exc
            raise
        wk.note_worker_config_changed(ctx.state_dir, ctx.config(), worker_id)
        audit(session, "worker_remove", worker_id)
        return report

    def worker_kind(worker_id: str) -> str:
        provider = next((p for p in ctx.config().providers if p.effective_worker_id == worker_id), None)
        if provider is None or provider.adapter not in ("pull", "relay"):
            raise HTTPException(404, f"không có worker {worker_id}")
        return wk.kind_of(provider)

    @app.post("/api/workers/{worker_id}/start")
    async def start_worker(worker_id: str, request: Request, body: StartIn | None = None):
        session = auth(request)
        kind, body = worker_kind(worker_id), body or StartIn()
        if kind in ("openai", "anthropic"):
            report = await ctx.gateway("POST", "/kite/switch", {"worker": worker_id, "on": True})
        else:
            report = await ctx.gateway("POST", "/kite/wake", {"worker": worker_id, "model": body.model,
                                                              "reason": "web", "force": body.force})
        audit(session, "worker_start", worker_id, True, {"kind": kind, "paid": kind != "kaggle"})
        return report

    @app.post("/api/workers/{worker_id}/stop")
    async def stop_worker(worker_id: str, request: Request):
        session = auth(request)
        kind = worker_kind(worker_id)
        if kind in ("openai", "anthropic"):
            report = await ctx.gateway("POST", "/kite/switch", {"worker": worker_id, "on": False})
        else:
            report = await ctx.gateway("POST", "/kite/stop", {"worker": worker_id})
        audit(session, "worker_stop", worker_id, True, {"kind": kind})
        return report

    @app.post("/api/workers/{worker_id}/auto")
    async def auto_start(worker_id: str, body: SwitchIn, request: Request):
        session = auth(request)
        worker_kind(worker_id)
        report = await ctx.gateway("POST", "/kite/switch", {"worker": worker_id, "auto": body.on})
        audit(session, "worker_autostart", worker_id, True, {"on": body.on})
        return report

    @app.post("/api/workers/{worker_id}/auto-click")
    async def auto_click(worker_id: str, body: SwitchIn, request: Request):
        session = auth(request)
        if worker_kind(worker_id) != "kaggle":
            raise HTTPException(400, "chỉ worker Kaggle có công tắc Kite tự bấm")
        from ..browser import set_auto_click

        set_auto_click(ctx.state_dir, worker_id, body.on)
        audit(session, "kaggle_auto_click", worker_id, True, {"on": body.on})
        return {"worker": worker_id, "auto_click": body.on}

    @app.post("/api/workers/{worker_id}/browser")
    async def open_browser(worker_id: str, request: Request):
        session = auth(request)
        if worker_kind(worker_id) != "kaggle":
            raise HTTPException(400, "trình duyệt Kite chỉ dành cho worker Kaggle")
        report = await ctx.gateway("POST", "/kite/browser/open", {"worker": worker_id})
        audit(session, "kaggle_browser_open", worker_id)
        return report

    @app.get("/api/spend")
    async def spend(request: Request, days: int = 31):
        auth(request)
        since = ctx.clock() - max(1, min(days, 400)) * 86400
        by_day: dict[str, dict[str, float]] = {}
        for record in ctx.journal().read("spend", since):
            # A corrupt spend line is skipped, never summed and never a
            # 500: float() on a list usd raised TypeError, a string usd
            # 400'd the whole chart, and NaN/inf/negative amounts poisoned
            # the totals (the ledger's law: non-finite is not money and
            # spend never runs backwards). The day must be a real date —
            # a garbage ``at`` invented a garbage day bucket (A8, Pha 4).
            usd = record.get("usd")
            worker = record.get("worker")
            at = record.get("at")
            if (isinstance(usd, bool) or not isinstance(usd, (int, float))
                    or not math.isfinite(usd) or usd < 0
                    or not isinstance(worker, str) or not worker
                    or not isinstance(at, str)):
                continue
            day = at[:10]
            try:
                datetime.strptime(day, "%Y-%m-%d")
            except ValueError:
                continue
            by_day.setdefault(day, {})[worker] = round(by_day.get(day, {}).get(worker, 0.0)
                                                       + float(usd), 6)
        return {"days": [{"day": d, "workers": w, "usd": round(sum(w.values()), 6)} for d, w in sorted(by_day.items())]}

    # ------------------------------------------------------------------ tasks
    def _task_read_error(exc: Exception) -> str:
        """The detail page's embedded error for one failed sub-read: a
        KiteToolError is already written for the owner and passes through;
        anything else is named by class only, so an internal message (a
        path, a Temporal address) never rides into the page (A7)."""
        if isinstance(exc, KiteToolError):
            return str(exc)[:300]
        return f"không đọc được dữ liệu của task ({type(exc).__name__}); thử lại sau"

    @app.get("/api/tasks")
    async def tasks(request: Request, limit: int = 30):
        auth(request)
        try:
            listed = await ctx.ops().list_tasks(limit=max(1, min(limit, 50)))
        except (KiteToolError, HTTPException, GatewayDown, ConfigError, ValueError):
            raise
        except Exception as exc:                  # a corrupt scheduler store is a state conflict, not a 500
            raise HTTPException(409, f"không đọc được danh sách task ({type(exc).__name__}); "
                                     "thử lại sau") from exc
        if not isinstance(listed, list):
            raise HTTPException(409, "không đọc được danh sách task; thử lại sau")
        return {"tasks": listed}

    @app.get("/api/tasks/{task_id}")
    async def task(task_id: str, request: Request):
        auth(request)
        ops = ctx.ops()
        try:
            log = await ops.task_log(task_id, limit=80)
        except KiteToolError:
            raise                                 # "không có task" stays the 400 it always was
        except Exception as exc:                  # the status + journal below still tell the story
            log = {"error": _task_read_error(exc)}
        report: dict[str, Any] = {"log": log if isinstance(log, dict)
                                  else {"error": "không đọc được nhật ký của task; thử lại sau"}}
        try:
            status = await ops.task_status(task_id)
        except Exception as exc:                  # Temporal down: the trace above still tells the story
            status = {"error": _task_read_error(exc)}
        report["status"] = status if isinstance(status, dict) else {
            "error": "không đọc được trạng thái của task; thử lại sau"}
        if report["status"].get("workflow") == "COMPLETED":
            try:
                result = await ops.task_result(task_id)
            except Exception as exc:              # a failed result read degrades like the status read
                result = {"error": _task_read_error(exc)}
            report["result"] = result if isinstance(result, dict) else {
                "error": "không đọc được kết quả của task; thử lại sau"}
        # Trace + lỗi áp bền vững: worker (a) (Gói 3) đọc 3 cột này từ hàng task trong store
        # và trả trong task_status (nơi đã đọc hàng task cho queue_state); app.py chỉ chuyền qua,
        # null khi task cũ chưa đóng dấu / chưa từng áp lỗi. Không đoán ngược từ nguồn khác.
        report["environment_id"] = report["status"].get("environment_id")
        report["chat_session_id"] = report["status"].get("chat_session_id")
        report["last_apply_error"] = report["status"].get("last_apply_error")
        report["confirm_codes_on_web"] = ctx.config().web_confirm_codes
        from ..journal import show_task
        from ..backend import task_slug

        resolved = report["log"].get("task_id")
        if not isinstance(resolved, str) or not resolved:
            resolved = task_id
        report["journal"] = show_task(ctx.journal(), resolved,
                                      ctx.state_dir / "tasks" / task_slug(resolved) / "trace.jsonl")
        # Gói 2/Gói 3: stamp the origin on the detail, the same fields the list carries.
        # Absent while the scheduler store has no such task: the trace above still stands.
        for key in ("chat_session_id", "environment_id", "main_repo", "last_apply_error"):
            report.setdefault(key, None)
        try:
            with scheduler_store() as store:
                row = store.get_task(resolved)
            for key in ("chat_session_id", "environment_id", "main_repo", "last_apply_error"):
                report[key] = row.get(key)
        except Exception:
            pass
        # The store keeps last_apply_error as a JSON string; the front end gates on
        # `.code`, so hand it over as a dict — None when absent or corrupt, never the
        # raw text (the row overwrite above would otherwise undo task_status's parse).
        raw_error = report.get("last_apply_error")
        if isinstance(raw_error, str):
            try:
                parsed = json.loads(raw_error)
            except ValueError:
                parsed = None
            report["last_apply_error"] = parsed if isinstance(parsed, dict) else None
        return report

    @app.get("/api/tasks/{task_id}/patch")
    async def task_patch(task_id: str, request: Request):
        auth(request)
        from ..backend import task_slug

        try:
            resolved = ctx.ops().resolve(task_id)
        except (KiteToolError, HTTPException, GatewayDown, ConfigError, ValueError):
            raise
        except Exception as exc:                  # the store behind resolve is unreadable: 409, not 500
            raise HTTPException(409, f"không đọc được task ({type(exc).__name__}); thử lại sau") from exc
        path = ctx.state_dir / "tasks" / task_slug(resolved) / "result.patch"
        if not path.is_file():
            raise HTTPException(404, "task chưa có patch")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:                           # vanished or unreadable between the check and the read
            raise HTTPException(404, "không đọc được patch của task") from None
        return PlainTextResponse(text)

    def _task_action_failure(exc: Exception) -> HTTPException:
        """An unexpected ops failure on a task write: 409 named by class
        only — the operation did not happen, and the internal message
        (paths, subprocess text) stays in the server log (A7)."""
        return HTTPException(409, f"không thực hiện được thao tác lúc này ({type(exc).__name__}); "
                                  "thử lại sau")

    @app.post("/api/tasks")
    async def new_task(body: TaskIn, request: Request):
        session = auth(request)
        ops = ctx.ops()
        try:
            report = await ops.logged("start_task", ops.start_task, body.repo, body.goal, body.task_type, body.model,
                                      body.continue_from, body.ignore_uncommitted)
        except (KiteToolError, HTTPException, GatewayDown, ConfigError, ValueError):
            raise
        except Exception as exc:
            raise _task_action_failure(exc) from exc
        audit(session, "task_start", report.get("task_id", "") if isinstance(report, dict) else "",
              True, {"repo": body.repo})
        return report

    async def task_action(request: Request, task_id: str, name: str, *args, audited: bool = False):
        session = auth(request)
        ops = ctx.ops()
        try:
            report = await ops.logged(name, getattr(ops, name), task_id, *args)
        except (KiteToolError, HTTPException, GatewayDown, ConfigError, ValueError) as exc:
            if audited:
                audit(session, name, task_id, False, {"error": str(exc)[:300]})
            raise
        except Exception as exc:
            if audited:
                audit(session, name, task_id, False, {"error": type(exc).__name__})
            raise _task_action_failure(exc) from exc
        if audited:
            audit(session, name, report.get("task_id", task_id) if isinstance(report, dict) else task_id)
        return report

    @app.post("/api/tasks/{task_id}/apply")
    async def task_apply(task_id: str, request: Request, body: CodeIn | None = None):
        # Mã một lần cho thao tác apply; thiếu mã thì apply_result vẫn rớt
        # "thiếu mã xác nhận" (fail-closed) — body tùy chọn để POST không
        # body cũ không bị 422 trước khi tới được ops.
        code = body.confirmation_code if body is not None else ""
        return await task_action(request, task_id, "apply_result", code, audited=True)

    # One at a time, so the same 2FA code cannot pass twice at once. shortcut: per process, right for the
    # one `kite web serve` process; several processes would need the check-and-store in the database.
    step_up = threading.Lock()

    @app.post("/api/tasks/{task_id}/confirm-codes")
    async def task_confirm_codes(task_id: str, body: ReauthIn, request: Request):
        """The apply/commit codes of `kite tasks confirm`, on the web behind a fresh password + 2FA.
        Off until the owner runs `kite tasks web-codes on` on the machine. The audit keeps the patch
        hash, never a code."""
        from .. import confirm

        session = auth(request)

        def mint() -> dict:
            if not ctx.config().web_confirm_codes:
                raise HTTPException(403, "trang web chưa được cấp mã apply/commit: chủ máy bật bằng "
                                         "`kite tasks web-codes on`, hoặc lấy mã bằng `kite tasks confirm` trên máy")
            resolved = ctx.ops().resolve(task_id)        # the ID apply/commit will check the code against
            with step_up:
                counter = check_second_factor(session, body.password, body.code)
                ctx.store.update_user(session.user.id, totp_last=counter)
            return confirm.issue_task_codes(ctx.state_dir, resolved, clock=ctx.clock)

        try:
            report = await asyncio.to_thread(mint)
        except (HTTPException, KiteToolError, confirm.ConfirmError) as exc:
            audit(session, "confirm_codes", task_id, False, {"error": str(getattr(exc, "detail", exc))[:300]})
            if isinstance(exc, confirm.ConfirmError):
                raise HTTPException(409, str(exc)) from exc
            raise
        audit(session, "confirm_codes", report["task_id"], detail={"patch_sha256": report["patch_sha256"]})
        return report

    @app.post("/api/tasks/{task_id}/rerun")
    async def task_rerun(task_id: str, request: Request):
        # rerun_task (worker (a), mcp_server.py): tạo task mới với continue_from=task_id,
        # tự rơi về task mới từ đầu khi patch cũ không gộp được; trả về task_id mới.
        report = await task_action(request, task_id, "rerun_task", audited=True)
        new_id = report.get("task_id") if isinstance(report, dict) else None
        if not isinstance(new_id, str) or not new_id:
            raise HTTPException(400, "chạy lại task không trả về task mới; thử lại sau")
        return {"task_id": new_id}

    @app.post("/api/tasks/{task_id}/apply-error/dismiss")
    async def task_dismiss_apply_error(task_id: str, request: Request):
        # dismiss_apply_error (worker (a), mcp_server.py): xóa last_apply_error của task
        # trong store + ghi journal note "patch đã bỏ". Chỉ KiteOps chạm được store task.
        return await task_action(request, task_id, "dismiss_apply_error", audited=True)

    @app.post("/api/tasks/{task_id}/commit")
    async def task_commit(task_id: str, body: CommitIn, request: Request):
        return await task_action(request, task_id, "commit_result", body.message, body.confirmation_code,
                                audited=True)

    @app.post("/api/tasks/{task_id}/cancel")
    async def task_cancel(task_id: str, request: Request):
        return await task_action(request, task_id, "cancel_task", audited=True)

    @app.post("/api/tasks/{task_id}/pause")
    async def task_pause(task_id: str, request: Request):
        return await task_action(request, task_id, "pause_task")

    @app.post("/api/tasks/{task_id}/resume")
    async def task_resume(task_id: str, request: Request):
        return await task_action(request, task_id, "resume_task")

    @app.post("/api/tasks/{task_id}/instruct")
    async def task_instruct(task_id: str, body: TextIn, request: Request):
        return await task_action(request, task_id, "send_instruction", body.text)

    @app.post("/api/tasks/{task_id}/note")
    async def task_note(task_id: str, body: NoteIn, request: Request):
        return await task_action(request, task_id, "note_task", body.verdict, body.reason)

    # ------------------------------------------------------------------ repositories
    @app.get("/api/repos")
    async def repos(request: Request):
        auth(request)
        ops = ctx.ops()
        # URLs go through public_url: a legacy row whose URL embeds a
        # credential must never echo it back (same rule as the env cards).
        rows = [{**row, "url": env_store.public_url(row["url"])} for row in ctx.store.repo_rows()]
        return {"repos": rows, "allowed_roots": [str(r) for r in ops.allowed_roots],
                "memory": await ops.memory_show("")}

    @app.post("/api/repos")
    async def add_repo(body: RepoIn, request: Request):
        session = auth(request)
        # Same gates as POST /api/environments (environments_store): the
        # name is validated and unique case-insensitively, and a stored
        # URL may not embed a credential.
        try:
            name = env_store.validate_environment_name(body.name)
            url = env_store.validate_clone_url(body.url) if (body.url or "").strip() else ""
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            env_store.ensure_environment_name_free(ctx.store, name)
        except IntegrityError:
            raise HTTPException(409, "tên repo đã tồn tại") from None
        await ctx.ops().repo_status(body.path)          # inside the allowed folders, a Git repo with a commit
        try:
            repo_id = ctx.store.add_repo(name, str(Path(body.path).expanduser().resolve()), url)
        except IntegrityError:
            # Unique name (repos.name): a duplicate is a 409, never a 500
            # (same rule as POST /api/environments in environments_api.py).
            raise HTTPException(409, "tên repo đã tồn tại") from None
        audit(session, "repo_add", name, True, {"path": body.path})
        return {"id": repo_id}

    @app.delete("/api/repos/{repo_id}")
    async def remove_repo(repo_id: int, request: Request):
        session = auth(request)
        # Same delete as the Environments page: session/task guards first,
        # then the managed clone folder, the row, and the PAT file — a
        # bare drop_repo would orphan the clone and skip the guards.
        with scheduler_store() as sched:
            try:
                env_store.execute_environment_delete(ctx.store, repo_id, ctx.state_dir, sched)
            except env_store.EnvironmentDeleteBlocked as exc:
                raise HTTPException(409, "; ".join(exc.reasons)) from exc
            except LookupError:
                raise HTTPException(404, "không có repo này") from None
            except OSError as exc:
                raise HTTPException(409, f"không xóa được thư mục clone: {exc}") from exc
        audit(session, "repo_remove", str(repo_id))
        return {"ok": True}

    @app.get("/api/repos/status")
    async def repo_status(request: Request, repo: str):
        auth(request)
        return await ctx.ops().repo_status(repo)

    @app.get("/api/repos/memory")
    async def repo_memory(request: Request, repo: str = ""):
        auth(request)
        return await ctx.ops().memory_show(repo)

    @app.post("/api/repos/memory")
    async def repo_remember(body: MemoryIn, request: Request):
        session = auth(request)
        report = await ctx.ops().remember(body.text, body.repo)
        audit(session, "memory_add", body.repo or "chat")
        return report

    @app.delete("/api/repos/memory/{number}")
    async def repo_forget(number: int, request: Request, repo: str = ""):
        session = auth(request)
        report = await ctx.ops().memory_forget(number, repo)
        audit(session, "memory_forget", repo or "chat", True, {"number": number})
        return report

    async def _memory_pending_action(entry_id: str, action: str) -> dict:
        """Approve/reject one pending lesson through the same functions the CLI
        uses (`kite memory approve|reject`), so the web and the CLI cannot drift
        apart. A malformed id can never match a queued entry (ids are 8 hex
        chars from ``memory._propose``) → 400; a well-formed but unknown id → 404."""
        from .. import memory

        if not re.fullmatch(r"[0-9a-f]{8}", entry_id):
            raise HTTPException(400, f"id mục chờ duyệt không đúng định dạng: {entry_id}")
        act = memory.approve_pending if action == "approve" else memory.reject_pending
        try:
            return await asyncio.to_thread(act, ctx.state_dir, entry_id)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.post("/api/repos/memory/{entry_id}/approve")
    async def repo_memory_approve(entry_id: str, request: Request):
        session = auth(request)
        report = await _memory_pending_action(entry_id, "approve")
        audit(session, "memory_approve", entry_id)
        return report

    @app.post("/api/repos/memory/{entry_id}/reject")
    async def repo_memory_reject(entry_id: str, request: Request):
        session = auth(request)
        report = await _memory_pending_action(entry_id, "reject")
        audit(session, "memory_reject", entry_id)
        return report

    # ------------------------------------------------------- experience documents (Gói 10)
    @app.get("/api/repos/experience")
    async def repo_experience(request: Request, repo: str):
        auth(request)
        return await ctx.ops().experience_show(repo)

    @app.post("/api/repos/experience/distill")
    async def repo_experience_distill(body: ExperienceIn, request: Request):
        session = auth(request)
        report = await ctx.ops().experience_distill(body.repo)
        audit(session, "experience_distill", body.repo, True, {"proposal_id": report["proposal_id"]})
        return report

    @app.post("/api/repos/experience/{proposal_id}/approve")
    async def repo_experience_approve(proposal_id: str, request: Request):
        session = auth(request)
        report = await ctx.ops().experience_approve(proposal_id)
        audit(session, "experience_approve", proposal_id, True, {"version": report["version"]})
        return report

    @app.post("/api/repos/experience/{proposal_id}/reject")
    async def repo_experience_reject(proposal_id: str, request: Request):
        session = auth(request)
        report = await ctx.ops().experience_reject(proposal_id)
        audit(session, "experience_reject", proposal_id)
        return report

    @app.get("/api/repos/experience/{proposal_id}/diff")
    async def repo_experience_diff(proposal_id: str, request: Request):
        auth(request)
        return await ctx.ops().experience_diff(proposal_id)

    @app.get("/api/repos/experience/improve")
    async def repo_experience_improve(request: Request):
        auth(request)
        return await ctx.ops().improve_list()

    @app.post("/api/repos/experience/improve/{proposal_id}/approve")
    async def repo_experience_improve_approve(proposal_id: str, request: Request):
        session = auth(request)
        report = await ctx.ops().improve_approve(proposal_id)
        audit(session, "improve_approve", proposal_id)
        return report

    @app.post("/api/repos/experience/improve/{proposal_id}/reject")
    async def repo_experience_improve_reject(proposal_id: str, request: Request):
        session = auth(request)
        report = await ctx.ops().improve_reject(proposal_id)
        audit(session, "improve_reject", proposal_id)
        return report

    @app.get("/api/repos/config")
    async def repo_config(request: Request, repo: str):
        auth(request)
        return await ctx.ops().repo_config(repo)

    @app.put("/api/repos/config")
    async def save_repo_config(body: RepoConfigIn, request: Request):
        session = auth(request)
        report = await ctx.ops().repo_config(body.repo, body.config, owner_direct=True)
        audit(session, "repo_config", body.repo)
        return report

    # ------------------------------------------------------------------ chat sessions + environments (Gói 2)
    def scheduler_store():
        """The scheduler SQLite store: the chat_sessions registry lives there. KiteOps owns the
        database path; a caller without _store cannot serve these routes."""
        try:
            ops = ctx.ops()
        except Exception:  # noqa: BLE001 - config hỏng không được khóa sổ phiên (A6/D13)
            # ctx.ops() đọc config trước nên config hỏng làm cả GET
            # sessions/prompt trả 400 thay vì 200/409 đúng taxonomy. Store
            # chỉ cần đường dẫn DB: dùng ops gần nhất còn giữ được; chưa
            # từng dựng ops thì dùng đường mặc định cạnh config như
            # cli._db_path. Cổng config_error vẫn do _chat_not_ready /
            # _chat_blocked / info đảm nhiệm.
            ops = ctx._ops
        factory = getattr(ops, "_store", None) if ops is not None else None
        if factory is None:
            if ops is not None:
                raise HTTPException(501, "scheduler store chưa sẵn sàng cho session chat")
            return SQLiteSchedulerStore(ctx.state_dir / "scheduler.sqlite3")
        return factory()

    def session_dir(kite_session_id: str) -> Path:
        return ctx.state_dir / "chat-sessions" / kite_session_id

    def check_session_id(kite_session_id: str) -> str:
        if not re.fullmatch(_SID, kite_session_id or ""):
            raise HTTPException(400, "id session không hợp lệ")
        return kite_session_id

    def session_out(row: dict[str, Any], *, warning: str | None = None) -> dict[str, Any]:
        out = {**row, "directory": str(session_dir(str(row["kite_session_id"])))}
        if warning is not None:
            out["warning"] = warning
        return out

    async def _stop_session_mcp(kite_session_id: str) -> list[dict]:
        """Best-effort SIGTERM of this session's ``kite mcp serve`` processes (Gói 2 teardown).

        The status change in the DB is the real action; a failed scan must never
        break the endpoint — leftovers are caught by the startup/periodic sweeper.
        Returns what was stopped (empty when nothing was running or on error).
        """
        try:
            stopped = await asyncio.to_thread(
                stop_stale_chat_processes, ctx.config_path, session_id=kite_session_id)
        except Exception as exc:  # noqa: BLE001 - teardown must not break the endpoint
            log.warning("kite web: không dừng được MCP của session %s (%s)", kite_session_id, exc)
            return []
        if stopped:
            log.info("kite web: đã dừng %d process MCP của session %s", len(stopped), kite_session_id)
        return stopped

    def _remove_owned_dir(path: Path) -> bool:
        """Remove a directory Kite owns for one session; True when it existed
        and is gone, False when it was already absent. Raises OSError when the
        removal fails (the caller maps it to 409 and the registry row stays,
        so the delete can be retried — the environment delete's order). A
        symlink is never followed into a recursive delete."""
        if path.is_symlink():
            raise OSError(f"thư mục là symlink, không xóa theo: {path}")
        if not path.exists():
            return False
        shutil.rmtree(path)
        return True

    def _remove_session_copy_dir(environment_id: str, kite_session_id: str) -> bool:
        """Remove the session's repo copy folder
        (``<state>/envs/<env>/sessions/<id>/``, holding ``work/``). An
        environment id that is not a plain path segment has no copy to
        remove (copies only exist for repo environments)."""
        try:
            copy_dir = _session_copy_path(ctx.state_dir, environment_id,
                                          kite_session_id).parent
        except SessionCopyError:
            return False
        return _remove_owned_dir(copy_dir)

    def env_rows() -> list[dict[str, Any]]:
        rows = [{"id": "default", "name": "Default", "path": "", "url": "", "kind": "default",
                 "description": None}]
        for repo in ctx.store.repo_rows():
            rows.append({"id": str(repo["id"]), "name": repo["name"], "path": repo["path"],
                         "url": repo["url"], "kind": "github" if repo["url"] else "local",
                         "description": repo.get("description") or ""})
        return rows

    def require_env(env_id: str) -> dict[str, Any]:
        for row in env_rows():
            if row["id"] == env_id:
                return row
        raise HTTPException(404, "không có môi trường này")

    @app.get("/api/chat/sessions")
    async def chat_sessions(request: Request):
        auth(request)

        def _list() -> dict:
            with scheduler_store() as store:
                # Hard-deleted sessions have no row left; rows soft-deleted before
                # 3d (status "deleted") stay hidden here too, not just in the UI.
                rows = [row for row in store.list_chat_sessions()
                        if row["status"] != "deleted"]
                return {"sessions": [session_out(row) for row in rows]}

        # Việc 8: SQLite read off the event loop (page-load burst).
        return await asyncio.to_thread(_list)

    @app.post("/api/chat/sessions")
    async def create_chat_session(body: ChatSessionIn, request: Request):
        session = auth(request)
        kind = (body.kind or "chat").strip()
        if kind not in ("chat", "review", "secretary"):
            raise HTTPException(400, "kind phải là chat, review hoặc secretary")
        environment_id = (body.environment_id or "default").strip() or "default"
        if environment_id != "default":
            require_env(environment_id)
        # Cổng sẵn sàng (V1-9b): gọi thẳng API khi chat chưa sẵn sàng phải
        # 409 đúng lý do như khung khóa trên UI — trước đây chỉ thiếu model
        # mới bị chặn, gateway_pending/down vẫn tạo được phiên mồ côi.
        blocked = await _chat_not_ready()
        if blocked is not None:
            raise HTTPException(409, blocked[1])
        kite_session_id = uuid.uuid4().hex
        directory = session_dir(kite_session_id)
        try:
            _write_session_files(ctx, kite_session_id, directory)
            with scheduler_store() as store:
                open_count = len(store.list_chat_sessions(status="active"))
                row = store.create_chat_session(kite_session_id, None, environment_id,
                                                body.title, kind=kind)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            raise
        warning = "many_sessions" if open_count + 1 >= MAX_OPEN_SESSIONS_SOFT else None
        audit(session, "chat_session_create", kite_session_id, True,
              {"environment_id": environment_id, "kind": kind})
        return session_out(row, warning=warning)

    @app.post("/api/chat/sessions/{kite_session_id}/move")
    async def move_chat_session(kite_session_id: str, body: ChatMoveIn, request: Request):
        session = auth(request)
        check_session_id(kite_session_id)
        to_env = (body.to_env or "").strip()
        require_env(to_env)
        with scheduler_store() as store:
            row = store.get_chat_session(kite_session_id)
            if row is None:
                raise HTTPException(404, "không có session này")
            if row["status"] != "active":
                raise HTTPException(409, "session đã lưu trữ hoặc đã xóa")
            from_env = str(row["environment_id"])
            if from_env != "default":
                raise HTTPException(409, "session đã ở một repo thì không đổi môi trường nữa")
            if to_env == "default":
                raise HTTPException(409, "session đã ở Default")
            store.record_session_move(kite_session_id, from_env, to_env, "picker")
            updated = store.get_chat_session(kite_session_id)
        audit(session, "chat_session_move", kite_session_id, True, {"from": from_env, "to": to_env})
        assert updated is not None
        return session_out(updated)

    @app.post("/api/chat/sessions/{kite_session_id}/archive")
    async def archive_chat_session(kite_session_id: str, request: Request):
        session = auth(request)
        check_session_id(kite_session_id)
        with scheduler_store() as store:
            row = store.get_chat_session(kite_session_id)
            # A soft-deleted row is gone (the list hides it): archiving it
            # would resurrect a session the owner deleted.
            if row is None or row["status"] == "deleted":
                raise HTTPException(404, "không có session này")
            updated = store.set_chat_session_status(kite_session_id, "archived")
        await _stop_session_mcp(kite_session_id)
        audit(session, "chat_session_archive", kite_session_id)
        return session_out(updated)

    @app.delete("/api/chat/sessions/{kite_session_id}")
    async def delete_chat_session(kite_session_id: str, request: Request):
        """Hard-delete a chat session (3d): registry row + related rows, the
        session directory, and its repo copy all go; tasks keep their rows
        with the session link cleared. A session with QUEUED/LEASED tasks is
        refused with 409 and nothing is removed (the environment delete's
        guard). Folders go before the row, like the environment delete, so a
        failed folder removal leaves the row intact for a retry."""
        session = auth(request)
        check_session_id(kite_session_id)
        with scheduler_store() as store:
            row = store.get_chat_session(kite_session_id)
            if row is None:
                raise HTTPException(404, "không có session này")
            busy = store.session_busy_task_count(kite_session_id)
            if busy:
                raise HTTPException(
                    409, f"còn {busy} task đang chạy trong phiên này — chờ task xong rồi xóa")
            try:
                directory_removed = _remove_owned_dir(session_dir(kite_session_id))
                copy_removed = _remove_session_copy_dir(
                    str(row["environment_id"]), kite_session_id)
            except OSError as exc:
                raise HTTPException(409, f"không xóa được thư mục của phiên: {exc}") from exc
            try:
                deleted = store.delete_chat_session(kite_session_id)
            except ChatSessionBusyError as exc:
                raise HTTPException(409, str(exc)) from exc
            except StoreError as exc:
                if "does not exist" in str(exc):
                    raise HTTPException(404, "không có session này") from exc
                raise
        await _stop_session_mcp(kite_session_id)
        audit(session, "chat_session_delete", kite_session_id, True,
              {"tasks_unlinked": deleted["tasks_unlinked"],
               "directory_removed": directory_removed, "copy_removed": copy_removed})
        return {"deleted": True, "kite_session_id": kite_session_id,
                "directory_removed": directory_removed, "copy_removed": copy_removed,
                "tasks_unlinked": deleted["tasks_unlinked"]}

    @app.get("/api/chat/sessions/{kite_session_id}/moves")
    async def chat_session_moves(kite_session_id: str, request: Request):
        auth(request)
        check_session_id(kite_session_id)
        with scheduler_store() as store:
            row = store.get_chat_session(kite_session_id)
            if row is None or row["status"] == "deleted":
                raise HTTPException(404, "không có session này")
            return {"moves": store.list_session_moves(kite_session_id)}


    # ------------------------------------------------------------------ journal
    @app.get("/api/journal/summary")
    async def journal_summary(request: Request, days: float = 7):
        auth(request)
        since = ctx.clock() - days * 86400 if days > 0 else None
        return await asyncio.to_thread(summarize, ctx.journal(), since=since)

    @app.get("/api/journal/events")
    async def journal_events(request: Request, file: str = "gateway", limit: int = 100, before: float | None = None,
                             tag: str | None = None):
        auth(request)
        if file not in FILES:
            raise HTTPException(400, f"file phải là một trong: {', '.join(FILES)}")
        records = ctx.journal().read(file)
        if before is not None:
            # Only a numeric ts can be ordered against `before`; a corrupt
            # ts is left out of the paged read instead of 500-ing it (A7).
            records = [r for r in records
                       if isinstance(r.get("ts"), (int, float))
                       and not isinstance(r.get("ts"), bool)
                       and math.isfinite(r["ts"]) and r["ts"] < before]
        if tag:
            records = [r for r in records if tag in (r.get("tag"), r.get("task_id"), r.get("worker"))]
        return {"file": file, "records": records[-max(1, min(limit, 500)):][::-1]}

    @app.get("/api/journal/daily")
    async def journal_daily(request: Request, days: int = 30):
        auth(request)
        since = ctx.clock() - max(1, min(days, 400)) * 86400
        return {"days": await asyncio.to_thread(daily, ctx.journal(), since)}

    # ------------------------------------------------------------------ bench
    @app.get("/api/bench/history")
    async def bench_history(request: Request):
        auth(request)
        from .. import bench

        text, rows = await asyncio.to_thread(bench.history, [ctx.state_dir / "bench", Path.home()])
        extra, official, declared_hosts = await asyncio.to_thread(_bench_history_extra, ctx.state_dir)
        for row in rows:
            fields = extra.get((row.get("folder"), row.get("model")))
            if fields is not None:
                row.update(fields)
        return {"runs": rows, "table": text, "official": official,
                "declared_network_hosts": declared_hosts}

    @app.post("/api/bench/run")
    async def bench_run(body: BenchIn, request: Request):
        session = auth(request)
        ops = ctx.ops()
        try:
            report = await ops.logged("bench_start", ops.bench_start, True, body.label, body.suites, body.models,
                                      "", "", 0, body.worker, network_hosts=body.network_hosts,
                                      network_ack=body.network_ack)
        except KiteToolError as exc:
            # A bench_start gate refusal (a run already going, a task holding the worker,
            # no ready worker, an invalid task) is a state conflict — 409 with the reason,
            # the same code the sets router returns, not the generic 400 handler.
            raise HTTPException(409, str(exc)) from exc
        audit(session, "bench_start", body.label, True, {"suites": body.suites, "models": body.models,
                                                         "network_hosts": body.network_hosts,
                                                         "network_ack": body.network_ack})
        return report

    @app.get("/api/bench/tasks")
    async def bench_tasks(request: Request):
        auth(request)
        return await asyncio.to_thread(_bench_tasks, ctx.state_dir)

    @app.post("/api/bench/import")
    async def bench_import(body: BenchImportIn, request: Request):
        session = auth(request)
        result = await asyncio.to_thread(_bench_import, ctx.state_dir / "bench-tasks", body)
        audit(session, "bench_import", body.source, result["ok"], {"task_id": result["task_id"]})
        return result

    # ------------------------------------------------------------------ knowledge
    @app.post("/api/knowledge", status_code=201)
    async def knowledge_upload(request: Request, file: UploadFile = File(...), scope: str = Form("global"),
                               environment_id: str | None = Form(None), tags: str = Form("")):
        session = auth(request)
        if scope not in ("global", "environment"):
            raise HTTPException(400, "scope phải là 'global' hoặc 'environment'")
        if scope == "environment" and not (environment_id or "").strip():
            raise HTTPException(400, "scope 'environment' cần có environment_id")
        if scope == "environment":
            # The document must land in a real environment: a ghost id would
            # orphan it where no environment page can ever show it.
            require_env((environment_id or "").strip())
        # Read at most one byte over the limit: a bigger file is refused without loading it all.
        data = await file.read(know.MAX_FILE_BYTES + 1)
        if len(data) > know.MAX_FILE_BYTES:
            raise HTTPException(413, "file quá lớn; tối đa 20 MB")
        tag_list = [tag.strip() for tag in tags.split(",") if tag.strip()]
        doc_id = uuid.uuid4().hex
        try:
            # Conversion runs off the event loop and must finish within 120 seconds; a
            # timeout leaves no half-saved document behind (see _drop_orphan_knowledge_dir).
            meta = await asyncio.wait_for(
                asyncio.to_thread(know.ingest_document, ctx.state_dir, file.filename or "", data, scope,
                                  environment_id, tag_list, doc_id=doc_id),
                timeout=120)
        except asyncio.TimeoutError:
            _drop_orphan_knowledge_dir(ctx.state_dir, doc_id)
            audit(session, "knowledge_upload", "", False, {"error": "timeout 120s",
                                                           "filename": file.filename or ""})
            raise HTTPException(504, "chuyển đổi quá lâu (quá 120 giây); thử lại sau")
        except ValueError as exc:
            audit(session, "knowledge_upload", "", False, {"error": str(exc)[:300]})
            raise
        audit(session, "knowledge_upload", meta["doc_id"], True,
              {"filename": meta["filename"], "scope": scope, "status": meta["status"]})
        if meta["status"] == "converting":
            # MarkItDown found (near-)no text: a scan. Start the Docling job
            # in the background; a failure to start it only logs — the doc
            # stays "converting" and the owner can press reconvert by hand.
            try:
                from . import docling_job
            except ImportError:
                log.warning("knowledge upload: chưa có docling_job nên không chạy job Docling cho %s",
                            meta["doc_id"])
            else:
                try:
                    await asyncio.to_thread(docling_job.request_reconvert, ctx.state_dir,
                                            meta["doc_id"], reason="auto-scan")
                except ValueError as exc:
                    log.warning("knowledge upload: không khởi động được job Docling cho %s: %s",
                                meta["doc_id"], exc)
        return meta

    @app.get("/api/knowledge")
    async def knowledge_list(request: Request, scope: str | None = None, environment_id: str | None = None,
                             tag: str | None = None):
        auth(request)
        return {"documents": await asyncio.to_thread(know.list_documents, ctx.state_dir, scope,
                                                     environment_id, tag)}

    @app.get("/api/knowledge/{doc_id}")
    async def knowledge_get(doc_id: str, request: Request):
        auth(request)
        try:
            return await asyncio.to_thread(know.get_document, ctx.state_dir, doc_id)
        except FileNotFoundError:
            raise HTTPException(404, "không có tài liệu này")

    @app.get("/api/knowledge/{doc_id}/markdown")
    async def knowledge_markdown(doc_id: str, request: Request):
        auth(request)
        try:
            text = await asyncio.to_thread(know.read_markdown, ctx.state_dir, doc_id)
        except FileNotFoundError:
            raise HTTPException(404, "không có tài liệu này")
        return PlainTextResponse(text)

    @app.delete("/api/knowledge/{doc_id}")
    async def knowledge_delete(doc_id: str, request: Request):
        session = auth(request)
        try:
            await asyncio.to_thread(know.delete_document, ctx.state_dir, doc_id)
        except FileNotFoundError:
            raise HTTPException(404, "không có tài liệu này")
        except OSError as exc:
            # The folder could not be removed (disk/permission): say so with
            # a retryable 409, never a bare 500.
            raise HTTPException(409, f"không xóa được tài liệu: {exc}") from exc
        audit(session, "knowledge_delete", doc_id)
        return {"ok": True, "doc_id": doc_id}

    @app.post("/api/knowledge/{doc_id}/reconvert")
    async def knowledge_reconvert(doc_id: str, request: Request):
        session = auth(request)
        try:
            await asyncio.to_thread(know.get_document, ctx.state_dir, doc_id)   # 404 for an unknown id
        except FileNotFoundError:
            raise HTTPException(404, "không có tài liệu này")
        try:
            # docling_job may not exist yet in a partial tree: the route must
            # still import and answer. Without it, no job is started and the stored
            # document is left exactly as it was.
            from . import docling_job
        except ImportError:
            log.warning("knowledge reconvert: chưa có docling_job nên không chạy job Docling cho %s", doc_id)
            return {"doc_id": doc_id, "status": "converting"}
        # A live job is the only thing that blocks a reconvert: the meta status
        # alone can be "converting" with no job running (ingest found a scan
        # and the auto-trigger has not spawned yet, or a spawn failed).
        if await asyncio.to_thread(docling_job.is_converting, ctx.state_dir, doc_id):
            raise HTTPException(409, "tài liệu đang chuyển đổi; thử lại sau")
        try:
            report = await asyncio.to_thread(docling_job.request_reconvert, ctx.state_dir, doc_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        audit(session, "knowledge_reconvert", doc_id, True, {"status": report.get("status")})
        return report

    # ------------------------------------------------------------------ settings and system
    @app.get("/api/settings")
    async def settings(request: Request):
        auth(request)
        config = ctx.config()
        from .. import update

        # Việc 8: version (git, cached by HEAD SHA in _git_head) and the chat
        # preferences are independent — together, not one after another.
        # Either may fail on its own (no git binary, the memory store down):
        # the Settings page still opens, degraded, instead of a 500 — and an
        # ops error message never rides back in the response.
        version, memory = await asyncio.gather(
            asyncio.to_thread(_git_head, update.REPO), ctx.ops().memory_show(""),
            return_exceptions=True)
        for outcome in (version, memory):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                log.warning("settings: phần phụ trợ hỏng (%s), trả bản suy giảm",
                            type(outcome).__name__)
        if not isinstance(version, dict):
            version = {}
        chat = memory.get("chat") if isinstance(memory, dict) else None
        if not version.get("commit"):            # the Compose image has no .git: its revision is baked in
            from .. import stack

            version = {"commit": stack.version(), "subject": os.environ.get("KITE_VERSION_SUBJECT", ""),
                       "date": os.environ.get("KITE_VERSION_DATE", "")}
        return {"ntfy": bool(config.notify.ntfy), "gateway": {"host": config.gateway.host, "port": config.gateway.port,
                                                             "public_url": config.gateway.public_url},
                "version": version, "state_dir": str(ctx.state_dir), "confirm_codes_on_web": config.web_confirm_codes,
                "chat_preferences": chat if isinstance(chat, list) else []}

    @app.post("/api/settings/ntfy/test")
    async def ntfy_test(request: Request):
        session = auth(request)
        config = ctx.config()
        if not config.notify.ntfy:
            raise HTTPException(400, "chưa cài ntfy: kite notify setup")
        from .. import notify
        from ..config import resolve_secret

        import urllib.error

        try:
            await asyncio.to_thread(notify.send, resolve_secret(config.notify.ntfy),
                                    "Kite: thử thông báo", "Gửi từ trang web của Kite.")
        except (urllib.error.URLError, OSError) as exc:
            # The ntfy server could not be reached (network/TLS/timeout or
            # an HTTP error from it): a 502 with the reason, never a 500.
            raise HTTPException(
                502, f"không gửi được thông báo ntfy: {exc}") from exc
        audit(session, "ntfy_test")
        return {"sent": True}

    @app.get("/api/health")
    async def health():
        # Unauthenticated on purpose: the container's health check and Caddy only learn that the web answers.
        return {"ok": True}

    # Việc 8: doctor spawns ~15 probe subprocesses; the Giám sát page runs
    # it on every open, and under load those spawns starve the page's other
    # requests. The web layer caches the report (single-flight, fresh for
    # 30s, then stale-while-revalidate on page open); ?refresh=1 forces a
    # fresh run for the page's re-check button. The MCP doctor() tool is
    # untouched — the chat agent always gets fresh probes.
    DOCTOR_TTL_SECONDS = 30.0
    _doctor_state: dict[str, Any] = {"at": 0.0, "report": None, "task": None}

    # Luật UI 6 (Pha 4 vòng 3): chữ doctor của CLI chứa lệnh shell + đường
    # dẫn file (đúng cho terminal, sai cho web). Tầng web dịch các mẫu đã
    # biết sang câu hướng dẫn cho chủ máy; doctor() của MCP/CLI giữ nguyên
    # văn để agent vẫn hành động được. Mẫu lạ còn chứa lệnh/đường dẫn thì
    # rơi về câu chung + lưới quét đường dẫn tuyệt đối.
    _DOCTOR_FIX_WEB: list[tuple[re.Pattern[str], str]] = [
        (re.compile(r"playwright install|KITE_BROWSER_EXECUTABLE"),
         "Cài trình duyệt cho Kite trên máy Kite (Playwright + Chromium), "
         "hoặc trỏ Kite tới Chromium sẵn có rồi khởi động lại gateway"),
        (re.compile(r"pip install"),
         "Cài thêm gói còn thiếu trên máy Kite"),
        (re.compile(r"^kite web build$"),
         "Dựng lại giao diện web trên máy Kite"),
        (re.compile(r"^thay symlink .+ bằng file thật \(chmod 600\)$"),
         "Thay file liên kết bằng file secret thật (chỉ chủ máy đọc được)"),
        (re.compile(r"^kite worker token (\S+)$"),
         r"Tạo lại token cho worker \1 ở trang Worker"),
        (re.compile(r"^tạo file .+ \(chmod 600\)$"),
         "Tạo lại file secret còn thiếu (chỉ chủ máy đọc được)"),
        (re.compile(r"^chmod 600 .+$"),
         "Thu hẹp quyền đọc của file secret (chỉ chủ máy đọc được)"),
        (re.compile(r"^sudo systemctl status kite-gateway; journalctl .+$"),
         "Kiểm tra dịch vụ gateway trên máy Kite (nhật ký máy Kite có chi tiết)"),
        (re.compile(r"^kite worker restart (\S+) \(Kite đẩy notebook mới lên Kaggle rồi bật lại\)$"),
         r"Khởi động lại worker \1 ở trang Worker (Kite đẩy notebook mới lên Kaggle rồi bật lại)"),
        (re.compile(r"^sửa theo lỗi rồi: kite worker start (\S+) --force$"),
         r"Sửa theo lỗi rồi khởi động lại worker \1 ở trang Worker"),
        (re.compile(r"^mở notebook Kaggle và chạy tới ô Worker mode \(hoặc cấu hình tự bật: kite worker autostart (\S+) --kernel <user>/<slug>\)$"),
         r"Mở notebook Kaggle và chạy tới ô Worker mode (hoặc cấu hình tự bật cho worker \1 ở trang Worker)"),
        (re.compile(r"^kite worker autostart (\S+) --kernel \S+ --token per-launch$"),
         r"Cấu hình lại tự bật cho worker \1 ở trang Worker (token theo lần bật)"),
        (re.compile(r"^kite worker autostart (\S+) --kernel <user>/<slug>$"),
         r"Cấu hình tự bật cho worker \1 ở trang Worker"),
        (re.compile(r"^kite worker rotate-token (\S+) rồi cập nhật Kaggle Secret, hoặc đặt launch\.token: per-launch$"),
         r"Đổi token cho worker \1 ở trang Worker rồi cập nhật Kaggle Secret, hoặc chuyển sang token theo lần bật"),
        (re.compile(r"^sudo docker ps .+$"),
         "Kiểm tra Temporal trên máy Kite"),
        (re.compile(r"^sudo kite-stack status$"),
         "Kiểm tra bộ cập nhật trên máy Kite"),
        (re.compile(r"^sudo kite-stack logs; sudo kite-stack update$"),
         "Xem nhật ký cập nhật trên máy Kite rồi chạy lại cập nhật"),
        (re.compile(r"^sudo systemctl restart (\S+); journalctl .+$"),
         r"Khởi động lại dịch vụ \1 trên máy Kite (nhật ký máy Kite có chi tiết)"),
        (re.compile(r"^sudo kite-stack compose exec worker kite sandbox doctor$"),
         "Kiểm tra sandbox trên máy Kite"),
        (re.compile(r"^sudo systemctl status docker; user phải thuộc nhóm docker$"),
         "Kiểm tra dịch vụ Docker trên máy Kite; tài khoản chạy Kite phải thuộc nhóm docker"),
        (re.compile(r"^kite sandbox build$"),
         "Dựng lại sandbox trên máy Kite"),
        (re.compile(r"^sudo chown .+$"),
         "Cấp lại quyền ghi thư mục dữ liệu cho tài khoản chạy Kite trên máy Kite"),
        (re.compile(r"^cài Docker trên máy này \(chưa có lệnh docker\); hoặc bỏ sandbox khỏi config nếu không dùng sandbox$"),
         "Cài Docker trên máy Kite (chưa có Docker); hoặc tắt sandbox trong cấu hình nếu không dùng sandbox"),
        (re.compile(r"^kiểm tra biến này trong unit systemd của dịch vụ$"),
         "Kiểm tra biến này trong cấu hình dịch vụ trên máy Kite"),
        (re.compile(r"^cài OpenCode hoặc sửa opencode\.executable$"),
         "Cài OpenCode trên máy Kite hoặc sửa đường dẫn OpenCode trong cấu hình"),
        (re.compile(r"^Docker publish cổng thì ufw không chặn: bind 127\.0\.0\.1:<cổng> trong compose, và giữ security group đóng cổng này$"),
         "Docker mở cổng thì tường lửa máy không chặn được: chỉ cho cổng nghe ở 127.0.0.1 và giữ cổng này đóng ở lớp mạng ngoài"),
        (re.compile(r"^gần hoặc chạm hạn mức \((.+)\): nâng caps trong config hoặc chờ làm mới$"),
         r"gần hoặc chạm hạn mức (\1): nâng trần chi ở trang Worker hoặc chờ làm mới"),
    ]
    _DOCTOR_CMD_LIKE = re.compile(
        r"sudo |journalctl|systemctl|chmod |pip install|apt-get|"
        r"\bkite (worker|web|sandbox|stack)\b|playwright install")
    _ABS_PATH = re.compile(r"(?<![\w.-])/(?:home|Users|var|etc|opt|tmp|root|srv|mnt)/[^\s:;,)\"']+")
    _HOME_PATH = re.compile(r"~(?:/[^\s:;,)\"']*)?")

    def _doctor_web_text(text: str, *, is_fix: bool, check: str = "") -> str:
        if not text:
            return text
        if is_fix:
            for pattern, replacement in _DOCTOR_FIX_WEB:
                if pattern.search(text):
                    # Mẫu không nhóm là mẫu nhận diện (substring): thay toàn
                    # bộ câu, không để sót đuôi lệnh. Mẫu có nhóm đã neo
                    # ^...$ nên sub giữ đúng phần tên worker/dịch vụ.
                    return pattern.sub(replacement, text) if pattern.groups else replacement
            if _DOCTOR_CMD_LIKE.search(text):
                return "Sửa trên máy Kite theo kiểm tra này (chi tiết trong nhật ký máy Kite)"
            return _ABS_PATH.sub("…", _HOME_PATH.sub("…", text))
        # detail: các mẫu đã biết trước, rồi lưới quét đường dẫn.
        text = re.sub(r"^\S+?: (\d+ worker \()", r"\1", text)
        text = re.sub(r"có Playwright và Chromium ở \S+ \(cho ", "có Playwright và Chromium (cho ", text)
        text = re.sub(r"^\S+ là symlink tới \S+: secret phải là file thật 0600 trong thư mục secrets$",
                      "File secret là liên kết tới file khác: secret phải là file thật (quyền 0600)", text)
        text = re.sub(r"^thiếu file (\S+/)?([^/\s]+)$", r"thiếu file secret \2", text)
        text = re.sub(r"^(?:\S+/)?([^/\s]+) có quyền (\d+): người khác đọc được$",
                      r"File secret \1 có quyền \2: người khác đọc được", text)
        text = re.sub(r"^không gọi được \S+/status: .+$",
                      "không gọi được gateway — kiểm tra dịch vụ gateway trên máy Kite", text)
        text = re.sub(r"^không đọc được \S+: .+$", "không đọc được dung lượng đĩa dữ liệu", text)
        text = re.sub(r"^\S+: còn ([\d.]+ GiB)$", r"Đĩa dữ liệu: còn \1", text)
        text = re.sub(r"^launch\.token: kaggle-secret: token worker trong Kaggle Secret là token ",
                      "Token worker đang đặt theo Kaggle Secret là token ", text)
        text = re.sub(r"^biến môi trường (\S+) chưa có trong shell này$",
                      r"Biến môi trường \1 chưa được đặt trên máy Kite", text)
        if check == "docker" and not text.startswith("server "):
            text = "không chạy được docker trên máy Kite"
        if text.startswith("/") and " " not in text:
            text = "file nhật ký trên máy Kite"
        return _ABS_PATH.sub("…", _HOME_PATH.sub("…", text))

    def _doctor_report_web(report: dict[str, Any]) -> dict[str, Any]:
        out = json.loads(json.dumps(report))
        for problem in out.get("problems") or []:
            check = str(problem.get("check") or "")
            if problem.get("detail"):
                problem["detail"] = _doctor_web_text(str(problem["detail"]), is_fix=False, check=check)
            if problem.get("fix"):
                problem["fix"] = _doctor_web_text(str(problem["fix"]), is_fix=True, check=check)
        quota = out.get("gpu_quota")
        if isinstance(quota, dict):
            out["gpu_quota"] = {k: _doctor_web_text(str(v), is_fix=False) for k, v in quota.items()}
        return out

    @app.get("/api/system/doctor")
    async def doctor(request: Request, refresh: bool = False):
        auth(request)
        state = _doctor_state
        if (not refresh and state["report"] is not None
                and time.monotonic() - state["at"] < DOCTOR_TTL_SECONDS):
            return _doctor_report_web(state["report"])
        task = state["task"]
        if task is None or task.done():
            async def compute() -> dict[str, Any]:
                try:
                    report = await ctx.ops().doctor()
                except (ConfigError, KiteToolError, GatewayDown):
                    raise           # the app's handlers own these codes (400/502)
                except Exception as exc:  # noqa: BLE001 - a failed diagnostic is a report, not a 500
                    # Doctor is the page that explains breakage; when the
                    # diagnostic itself breaks, the owner still gets the
                    # report shape with the failure as its one problem.
                    # Only the exception type is shown — str(exc) can carry
                    # paths and probe output (A8, Pha 4).
                    report = {"status": "lỗi", "fail": 1, "warn": 0,
                              "problems": [{"check": "doctor", "status": "lỗi",
                                            "detail": f"không chạy được kiểm tra hệ thống "
                                                      f"({type(exc).__name__})",
                                            "fix": "kiểm tra nhật ký máy Kite rồi thử lại"}],
                              "ok": [], "gpu_quota": {}}
                state["report"] = report
                state["at"] = time.monotonic()
                return report

            task = asyncio.create_task(compute())
            task.add_done_callback(
                lambda t: None if t.cancelled() else t.exception())
            state["task"] = task
        if not refresh and state["report"] is not None:
            # Stale-while-revalidate on page open (Việc 8): answer with the
            # last report now; the fresh probes land in the background and
            # the next poll shows them. ?refresh=1 (the re-check button)
            # still waits for the fresh run.
            return _doctor_report_web(state["report"])
        return _doctor_report_web(await task)

    @app.get("/api/system/update")
    async def update_plan(request: Request, refresh: bool = False):
        auth(request)
        # refresh=1: nút "Kiểm tra" của trang Cài đặt ép fetch mới, bỏ qua
        # cache kế hoạch cập nhật (kể cả cache lỗi — xem update_kite).
        try:
            return await ctx.ops().update_kite(False, refresh=refresh)
        except (ConfigError, KiteToolError, GatewayDown):
            raise           # the app's handlers own these codes (400/502)
        except Exception as exc:  # noqa: BLE001 - a plan failure is an {error} plan, not a 500
            # The plan contract already reports git failures as 200
            # {"error": ...}; an unexpected failure (git binary missing,
            # spawn timeout) is the same outcome for the owner. Only the
            # exception type is shown (A8, Pha 4).
            return {"error": f"không kiểm tra được cập nhật ({type(exc).__name__})"}

    @app.post("/api/system/update")
    async def update_run(request: Request):
        session = auth(request)
        ops = ctx.ops()
        try:
            report = await ops.logged("update_kite", ops.update_kite, True)
        except KiteToolError as exc:
            audit(session, "update", ok=False, detail={"error": type(exc).__name__})
            # A running task is the same conflict restart answers 409
            # for (an update restarts the services and would cut it);
            # update_kite marks that refusal with code="task_running".
            if getattr(exc, "code", None) == "task_running":
                raise HTTPException(409, str(exc)) from exc
            raise
        except StoreError as exc:
            # Cannot prove no task is running: fail closed like the
            # restart gate, never update blind (A8, Pha 4).
            audit(session, "update", ok=False, detail={"error": type(exc).__name__})
            raise HTTPException(409, "chưa cập nhật được: không đọc được trạng thái "
                                     "task đang chạy; kiểm tra kho scheduler rồi thử lại") from exc
        except (ConfigError, GatewayDown) as exc:
            audit(session, "update", ok=False, detail={"error": type(exc).__name__})
            raise
        except Exception as exc:  # noqa: BLE001 - the update machine failed: 502, not 500
            audit(session, "update", ok=False, detail={"error": type(exc).__name__})
            raise HTTPException(502, f"không chạy được cập nhật ({type(exc).__name__}); "
                                     "kiểm tra log của web rồi thử lại") from exc
        if not isinstance(report, dict):
            audit(session, "update", ok=False, detail={"error": "invalid_report"})
            raise HTTPException(502, "máy cập nhật trả kết quả không hợp lệ")
        audit(session, "update", detail={"log": report.get("log")})
        return report

    @app.get("/api/system/cleanup")
    async def cleanup_plan(request: Request, days: float = 7):
        auth(request)
        try:
            report = await ctx.ops().cleanup(False, days)
        except (ConfigError, KiteToolError, GatewayDown):
            raise           # the app's handlers own these codes (400/502)
        except Exception as exc:  # noqa: BLE001 - the cleanup machine failed: 502, not 500
            raise HTTPException(502, f"không kiểm tra được dung lượng dọn dẹp "
                                     f"({type(exc).__name__}); kiểm tra log của web rồi thử lại") from exc
        if not isinstance(report, dict):
            raise HTTPException(502, "máy dọn dẹp trả kết quả không hợp lệ")
        return report

    @app.post("/api/system/cleanup")
    async def cleanup_run(body: CleanupIn, request: Request):
        session = auth(request)
        try:
            report = await ctx.ops().cleanup(True, body.days)
        except (ConfigError, KiteToolError, GatewayDown):
            audit(session, "cleanup", ok=False, detail={"days": body.days})
            raise
        except Exception as exc:  # noqa: BLE001 - the cleanup machine failed: 502, not 500
            audit(session, "cleanup", ok=False, detail={"days": body.days,
                                                        "error": type(exc).__name__})
            raise HTTPException(502, f"không dọn dẹp được ({type(exc).__name__}); "
                                     "kiểm tra log của web rồi thử lại") from exc
        if not isinstance(report, dict):
            audit(session, "cleanup", ok=False, detail={"days": body.days,
                                                        "error": "invalid_report"})
            raise HTTPException(502, "máy dọn dẹp trả kết quả không hợp lệ")
        audit(session, "cleanup", detail={"freed": report.get("freed"), "days": body.days})
        return report

    async def _running_task_ids(force: bool) -> list[str]:
        """Tasks holding the worker right now, for the restart 409 gate.

        Reads the scheduler store directly (``leased_tasks`` over every
        task — the bench exclusivity gate's source): ``list_tasks(limit=50)``
        only sees the 50 newest tasks, so a long-running LEASED task older
        than that would be cut without its 409. An unreadable task state
        fails closed as a 409 (never a silent pass, never a 500) — unless
        the owner forced the restart, which already means "cut whatever
        is running" (A4, Pha 4)."""
        try:
            ops = ctx.ops()
            db_path = getattr(ops, "db_path", None)
            if db_path is not None:
                if not Path(db_path).exists():
                    return []          # no scheduler store yet: no task ever ran
                with SQLiteSchedulerStore(Path(db_path)) as store:
                    return [str(t["task_id"]) for t in leased_tasks(store)]
            rows = await ops.list_tasks(limit=50)
            if not isinstance(rows, list):
                raise TypeError("list_tasks không trả danh sách task")
            return [str(row.get("task_id") or "không rõ") for row in rows
                    if isinstance(row, dict) and row.get("state") == "LEASED"]
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed below
            if force:
                log.warning("kite web: restart bất chấp dù không đọc được trạng thái "
                            "task đang chạy (%s: %s)", type(exc).__name__, exc)
                return []
            raise HTTPException(
                409, f"chưa khởi động lại được: không đọc được trạng thái task đang chạy "
                     f"({str(exc)[:200]}); kiểm tra kho scheduler rồi thử lại") from exc

    @app.post("/api/system/restart")
    async def restart(body: RestartIn, request: Request):
        session = auth(request)
        allowed = {"kite-gateway", "kite-workflow-worker"}
        services = [s for s in body.services if s in allowed]
        if not services or len(services) != len(body.services):
            raise HTTPException(400, f"chỉ khởi động lại được: {', '.join(sorted(allowed))}")
        services = list(dict.fromkeys(services))   # trùng: mỗi dịch vụ đúng một lần (A4)
        running = await _running_task_ids(body.force)
        if running and not body.force:
            raise HTTPException(409, f"đang có task chạy ({', '.join(running)}); khởi động lại sẽ cắt ngang nó")
        if ctx.restart is None:
            raise HTTPException(501, "máy này không cho web khởi động lại dịch vụ")
        try:
            report = await ctx.restart(services)
        except Exception as exc:  # noqa: BLE001 - reported as a failed restart below
            # The restart engine reports its own failures as {ok: false};
            # an unexpected raise (e.g. StackError on the Compose path when
            # the machine has no kite-stack) is the same outcome for the
            # owner — a report the UI can show, never a 500 (A4, Pha 4).
            report = {"ok": False, "services": services,
                      "error": f"không khởi động lại được: {str(exc)[:300]}"}
        if not isinstance(report, dict):
            report = {"ok": False, "services": services,
                      "error": "máy khởi động lại trả kết quả không hợp lệ"}
        # Whitelist the report the owner and the audit log see to the
        # restart engine's own shape ({ok, services, queued?, request?,
        # error, detail{...}}): foreign keys from the engine must not
        # ride into the response or the audit, while detail stays —
        # the systemd error text promises the technical detail is in
        # the audit log (A8, Pha 4).
        def _text(value: Any, limit: int = 500) -> str | None:
            return value[:limit] if isinstance(value, str) else None

        def _int_or_none(value: Any) -> int | None:
            return (int(value) if isinstance(value, (int, float))
                    and not isinstance(value, bool) and math.isfinite(value) else None)

        def _clean_detail(detail: Any) -> dict[str, Any] | None:
            if not isinstance(detail, dict):
                return None
            out: dict[str, Any] = {}
            if _text(detail.get("mode")) is not None:
                out["mode"] = _text(detail.get("mode"))
            if isinstance(detail.get("unknown"), list):
                out["unknown"] = [str(u)[:100] for u in detail["unknown"]
                                  if isinstance(u, str)]
            if _text(detail.get("request")) is not None:
                out["request"] = _text(detail.get("request"))
            units = detail.get("services")
            if isinstance(units, dict):
                clean_units: dict[str, Any] = {}
                for unit, info in units.items():
                    if not isinstance(info, dict):
                        continue
                    unit_out: dict[str, Any] = {}
                    for key in ("mode", "log", "spawn_error"):
                        if _text(info.get(key), 300) is not None:
                            unit_out[key] = _text(info.get(key), 300)
                    if _text(info.get("stderr"), 300) is not None:
                        unit_out["stderr"] = _text(info.get("stderr"), 300)
                    for key in ("returncode", "foreign_pid", "old_pid", "new_pid", "exit_code"):
                        if _int_or_none(info.get(key)) is not None:
                            unit_out[key] = _int_or_none(info.get(key))
                    for key in ("was_not_running", "forced_kill"):
                        if isinstance(info.get(key), bool):
                            unit_out[key] = info[key]
                    if isinstance(info.get("pids"), list):
                        unit_out["pids"] = [p for p in (_int_or_none(p) for p in info["pids"])
                                            if p is not None]
                    if isinstance(info.get("foreign_argv"), list):
                        unit_out["foreign_argv"] = [str(a)[:200] for a in info["foreign_argv"][:4]
                                                    if isinstance(a, str)]
                    if isinstance(info.get("argv"), list):
                        unit_out["argv"] = [str(a)[:300] for a in info["argv"]
                                            if isinstance(a, str)]
                    if isinstance(info.get("terminated"), list):
                        unit_out["terminated"] = [
                            {"pid": _int_or_none(t.get("pid")),
                             "exited": t.get("exited") is True,
                             "forced": t.get("forced") is True,
                             "error": _text(t.get("error"), 300)}
                            for t in info["terminated"] if isinstance(t, dict)]
                    clean_units[str(unit)] = unit_out
                out["services"] = clean_units
            return out

        clean_report: dict[str, Any] = {"ok": bool(report.get("ok")),
                                        "services": services,
                                        "error": _text(report.get("error"))}
        if report.get("queued") is True:
            clean_report["queued"] = True
        if _text(report.get("request")) is not None:
            clean_report["request"] = _text(report.get("request"))
        detail = _clean_detail(report.get("detail"))
        if detail is not None:
            clean_report["detail"] = detail
        report = clean_report
        if report["ok"] and "kite-gateway" in services:
            # Cờ pending chỉ xóa khi gateway trả lời với tập nạp khớp config mới
            # (observe đối chiếu loaded hash); gateway chưa lên kịp thì poll sau
            # của trang Worker sẽ xóa khi nó lên. Đối chiếu là best-effort: restart
            # đã xong thật, lỗi ở bước này không biến kết quả thành 500 (A4).
            try:
                wk.observe_gateway_status(ctx.state_dir, ctx.config(), await gateway_status())
            except Exception:  # noqa: BLE001 - the next Worker poll reconciles instead
                log.warning("kite web: không đối chiếu được trạng thái gateway sau restart",
                            exc_info=True)
        audit(session, "restart", ",".join(services), report["ok"], report)
        return report

    @app.get("/api/audit")
    async def audit_rows(request: Request, limit: int = 100, before: float | None = None):
        auth(request)
        return {"rows": ctx.store.audit_rows(limit, before)}

    # ------------------------------------------------------------------ Chat: the OpenCode server
    def opencode_headers(password: str | None) -> dict[str, str]:
        if not password:
            return {}
        import base64

        return {"Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()}

    # Việc 8: /api/chat/info is asked by both Tổng quan and Chat on every page
    # open (and polled). The two OpenCode calls run concurrently, concurrent
    # requests share one in-flight computation, and the report is cached for
    # CHAT_INFO_TTL_SECONDS — `busy` counts sessions working right now, so the
    # TTL stays short (the pages poll every 15–30s; 3s of staleness is below
    # one poll cycle and only collapses page-open bursts).
    CHAT_INFO_TTL_SECONDS = 3.0
    _chat_info_state: dict[str, Any] = {"key": None, "at": 0.0, "report": None, "task": None}

    async def _chat_info_report(url: str, password: str | None) -> dict[str, Any]:
        import aiohttp

        # "Chat sẵn sàng" (V1-3): một session chat mới bắt đầu được — config có
        # worker phục vụ model, gateway đã nạp worker đó (không còn chờ khởi
        # động lại), và thư mục chat legacy đã dựng (tự dựng tại đây khi đủ
        # model, xem _ensure_legacy_chat_files). Trước đây ready chỉ là
        # "opencode.json tồn tại", nên tạo worker đầu tiên xong chat vẫn khóa
        # mãi (file chỉ sinh khi OpenCode khởi động lại), còn xóa hết worker
        # thì ready vẫn true rồi tạo session mới 409. ``reason`` phân biệt lý
        # do chưa sẵn sàng để FE hiện đúng hướng dẫn: no_worker (tạo worker),
        # gateway_pending (gateway chưa nạp cấu hình — chờ/tự kiểm tra lại),
        # gateway_down / chat_setup_failed / config_error (lỗi khác).
        # ``opencode.reachable`` vẫn tách riêng như cũ: FE ghép ready +
        # reachable. ``gateway_loaded`` là None khi không khẳng định được
        # (gateway không trả lời hoặc trả lời không có danh sách worker) —
        # chỉ False mới chặn ready theo lý do gateway_pending.
        config = None
        models: list[str] = []
        config_error: str | None = None
        try:
            config = ctx.config()
            models = gateway_models(config)
        except Exception as exc:  # noqa: BLE001 - reported as config_error, never raises
            # Chi tiết thô (có thể chứa đường dẫn file) ở lại nhật ký máy
            # chủ; response chỉ mang tên lớp lỗi + câu hành động được.
            log.warning("kite web: không đọc được cấu hình (%s: %s)", type(exc).__name__, exc)
            config_error = f"{type(exc).__name__}: không đọc được cấu hình Kite"
        setup_error: str | None = None
        if models:
            # Cảnh báo lỗi dựng thư mục do _ensure_legacy_chat_files ghi
            # (đã tiết lưu theo lỗi) — ở đây không ghi trùng.
            setup_error = await asyncio.to_thread(_ensure_legacy_chat_files, ctx, models)
        try:
            status = await _gateway_status_for_chat()
        except Exception:  # noqa: BLE001 - a gateway HTTP error is "down" here
            status = None
        gateway_loaded: bool | None = None
        if config is not None and isinstance(status, dict) and isinstance(status.get("workers"), list):
            loaded = {str(w["worker_id"]) for w in status["workers"]
                      if isinstance(w, dict) and w.get("worker_id")}
            gateway_loaded = any(p.effective_worker_id in loaded
                                 for p in config.providers
                                 if p.adapter in ("pull", "relay") and p.enabled
                                 and set(p.model_ids) & set(models))
        if config_error:
            reason: str | None = "config_error"
        elif not models:
            reason = "no_worker"
        elif status is None:
            reason = "gateway_down"
        elif gateway_loaded is False:
            reason = "gateway_pending"
        elif setup_error:
            reason = "chat_setup_failed"
        else:
            reason = None
        report: dict[str, Any] = {"chat_dir": str(ctx.chat_dir) if ctx.chat_dir else None,
                                  "ready": reason is None, "reason": reason,
                                  "has_model": bool(models), "models": models,
                                  "gateway_loaded": gateway_loaded,
                                  "setup_error": config_error or setup_error,
                                  "tested_version": OPENCODE_TESTED, "busy": 0,
                                  "opencode": {"reachable": False, "version": None, "error": None}}
        factory = ctx.http_factory or aiohttp.ClientSession
        headers = opencode_headers(password)

        async def fetch_info(client: Any) -> tuple[Any, str | None]:
            async with client.get(f"{url}/api/info", headers=headers,
                                  timeout=aiohttp.ClientTimeout(total=5)) as response:
                if response.status != 200:
                    return None, f"HTTP {response.status}"
                return await response.json(content_type=None), None

        async def fetch_sessions(client: Any, directory: Path) -> Any:
            # How many chat sessions are working now: the lead agent's desk in the 3D office.
            async with client.get(f"{url}/api/session", headers=headers,
                                  params={"directory": str(directory), "limit": "30"},
                                  timeout=aiohttp.ClientTimeout(total=5)) as response:
                return await response.json(content_type=None) if response.status == 200 else None

        def _goi2_session_dirs() -> list[Path]:
            # Phiên Gói 2 nằm ở state/chat-sessions/<id>, ngoài thư mục
            # legacy: chỉ đếm legacy thì Tổng quan đếm thiếu phiên đang
            # chạy (Pha 2, Việc 1). Lấy thư mục của các phiên active đã
            # gắn OpenCode (mới nhất trước, trần 30 như giới hạn legacy);
            # sổ không đọc được thì bỏ qua, không chặn report.
            try:
                with scheduler_store() as store:
                    rows = store.list_chat_sessions(status="active")
            except Exception:  # noqa: BLE001 - busy is best-effort, never blocks ready
                return []
            dirs: list[Path] = []
            for row in rows:
                if row.get("opencode_session_id"):
                    dirs.append(session_dir(str(row["kite_session_id"])))
                if len(dirs) >= 30:
                    break
            return dirs

        directories: list[Path] = []
        if ctx.chat_dir is not None:
            directories.append(ctx.chat_dir)
        for extra in await asyncio.to_thread(_goi2_session_dirs):
            if extra not in directories:
                directories.append(extra)

        # Hỏi OpenCode không được làm sập endpoint trạng thái: mọi lỗi
        # (kết nối, timeout, session aiohttp đã đóng, factory không dựng
        # được) thành reachable=False kèm tên lớp lỗi — chỉ hủy tác vụ
        # (CancelledError) mới được lan ra ngoài.
        data = None
        session_pages: list[Any] = []
        results: list[Any] = []
        try:
            async with factory() as client:
                jobs = [fetch_info(client)] + [fetch_sessions(client, d) for d in directories]
                results = await asyncio.gather(*jobs, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - không hỏi được OpenCode là trạng thái
            report["opencode"]["error"] = type(exc).__name__
        if results:
            info_result = results[0]
            if isinstance(info_result, BaseException):
                if isinstance(info_result, asyncio.CancelledError):
                    raise info_result
                report["opencode"]["error"] = type(info_result).__name__
            else:
                data, http_error = info_result
                if http_error is not None:
                    report["opencode"]["error"] = http_error
                elif not isinstance(data, dict):
                    report["opencode"]["error"] = "phản hồi OpenCode không hợp lệ"
            if isinstance(data, dict):
                version = data.get("version")
                report["opencode"].update(
                    reachable=True,
                    version=version if isinstance(version, str) else None)
                for sessions_result in results[1:]:
                    if isinstance(sessions_result, BaseException):
                        if isinstance(sessions_result, asyncio.CancelledError):
                            raise sessions_result
                        report["opencode"]["error"] = type(sessions_result).__name__
                    else:
                        session_pages.append(sessions_result)
        # Đếm bận trên mọi thư mục (legacy + Gói 2), khử trùng theo id
        # phiên OpenCode để một phiên không bị đếm hai lần.
        busy_ids: set[str] = set()
        busy_anonymous = 0
        for page in session_pages:
            if not (isinstance(page, dict) and isinstance(page.get("data"), list)):
                continue
            for item in page["data"]:
                if not _session_busy(item):
                    continue
                sid = item.get("id") if isinstance(item, dict) else None
                if isinstance(sid, str) and sid:
                    busy_ids.add(sid)
                else:
                    busy_anonymous += 1
        report["busy"] = len(busy_ids) + busy_anonymous
        return report

    @app.get("/api/chat/info")
    async def chat_info(request: Request):
        auth(request)
        url, password = await asyncio.to_thread(ctx.opencode)
        key = (url, str(ctx.chat_dir) if ctx.chat_dir else None)
        state = _chat_info_state
        have_report = state["key"] == key and state["report"] is not None
        if have_report and time.monotonic() - state["at"] < CHAT_INFO_TTL_SECONDS:
            return json.loads(json.dumps(state["report"]))
        task = state["task"]
        if task is None or task.done() or state["key"] != key:
            state["key"] = key

            async def compute() -> dict[str, Any]:
                report = await _chat_info_report(url, password)
                state["report"] = report
                state["at"] = time.monotonic()
                return report

            task = asyncio.create_task(compute())
            # A background refresh that fails must not surface as an
            # unretrieved task exception; the awaiting path still raises.
            task.add_done_callback(
                lambda t: None if t.cancelled() else t.exception())
            state["task"] = task
        if have_report:
            # Stale-while-revalidate (Việc 8): the report is a status
            # indicator, so answer with the last one now and let the
            # refresh land in the background — under CPU contention the
            # OpenCode fetch hit its 5s timeout and held the whole
            # Tổng quan page open with it. Staleness stays bounded by the
            # TTL plus one fetch; the next poll sees the fresh report.
            return json.loads(json.dumps(state["report"]))
        return json.loads(json.dumps(await task))

    def opencode_route(method: str, path: str) -> frozenset | None:
        for methods, pattern, keys in OPENCODE_ROUTES:
            if method in methods and pattern.fullmatch(path):
                return keys if keys is not None else frozenset()
        raise HTTPException(403, "web không mở đường này của OpenCode")

    @app.api_route("/api/opencode/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def opencode(path: str, request: Request):
        session = auth(request)
        keys = opencode_route(request.method, path)
        import aiohttp

        body: bytes | None = None
        kite_sid: str | None = None  # set below for POST api/session with a Kite session
        if request.method not in SAFE_METHODS and request.method != "DELETE":
            data = await _json(request) if await request.body() else {}
            extra = set(data) - set(keys)
            if extra:
                raise HTTPException(400, f"OpenCode: không gửi được {', '.join(sorted(extra))} từ web")
            if path == "api/session":
                # Gói 2: route the new OpenCode session into its Kite session's folder, not the
                # single legacy chat folder. kite_session_id is Kite's own field: it is consumed
                # here and never forwarded to OpenCode.
                kite_sid = data.pop("kite_session_id", None)
                if kite_sid is not None:
                    check_session_id(kite_sid)
                    with scheduler_store() as store:
                        row = store.get_chat_session(kite_sid)
                    if row is None:
                        raise HTTPException(404, "không có session chat này")
                    chat_dir = session_dir(kite_sid)
                else:
                    chat_dir = ctx.chat_dir
                if kite_sid is not None and (chat_dir is None
                                              or not (chat_dir / "opencode.json").is_file()):
                    raise HTTPException(409, "thư mục chat của session này đã mất: tạo session mới")
                # Cổng sẵn sàng (V1-9b): thư mục legacy còn file từ lúc đã có
                # worker không được lách khóa — xóa hết worker/gateway chưa
                # nạp thì tạo session vẫn 409 đúng lý do như POST
                # /api/chat/sessions.
                blocked = await _chat_not_ready()
                if blocked is not None:
                    raise HTTPException(409, blocked[1])
                if chat_dir is None or not (chat_dir / "opencode.json").is_file():
                    # Legacy folder: dựng tại chỗ khi đã có model (cùng đường
                    # tự-chữa của /api/chat/info) thay vì bắt chạy CLI tay.
                    models = gateway_models(ctx.config())
                    setup_error = await asyncio.to_thread(_ensure_legacy_chat_files, ctx, models)
                    if chat_dir is None or not (chat_dir / "opencode.json").is_file():
                        raise HTTPException(409, "chưa dựng được thư mục chat của Kite"
                                                 + (f": {setup_error}" if setup_error else ""))
                data["location"] = {"directory": str(chat_dir)}
            if path.endswith("/reply") and "decision" in data and data["decision"] not in ("once", "reject"):
                # "Always allow" outlives the chat folder's opencode.json (it is saved for every project).
                raise HTTPException(400, "từ web chỉ cho phép một lần hoặc từ chối")
            if request.method == "POST" and path.endswith("/prompt"):
                # Gửi tin khi chat chưa sẵn sàng: 409 đúng lý do thay vì để
                # OpenCode nhận rồi chết lặng ở lượt gọi model (V1-9b).
                # Interrupt/agent không qua cổng này: dừng agent phải luôn
                # làm được.
                blocked = await _chat_not_ready()
                if blocked is not None:
                    raise HTTPException(409, blocked[1])
            body = json.dumps(data, ensure_ascii=False).encode()
        url, password = await asyncio.to_thread(ctx.opencode)
        headers = {k: v for k, v in request.headers.items() if k.lower() in ("accept", "last-event-id")}
        headers.update(opencode_headers(password))
        if body is not None:
            headers["Content-Type"] = "application/json"
        factory = ctx.http_factory or aiohttp.ClientSession
        client = factory()
        try:
            upstream = await client.request(request.method, f"{url}/{path}",
                                            params=list(request.query_params.multi_items()),
                                            data=body, headers=headers,
                                            timeout=aiohttp.ClientTimeout(total=None, sock_connect=10))
        except aiohttp.ClientError as exc:
            await client.close()
            raise HTTPException(502, f"không gọi được OpenCode ({type(exc).__name__}); "
                                     "kiểm tra dịch vụ kite-opencode") from exc
        if path.endswith("/prompt"):
            audit(session, "chat_message", path[:200])

        if request.method == "DELETE":
            # s3b-fix: deleting an OpenCode session must also drop the mapping on the
            # Kite row, or the Chat tab keeps offering "Xóa phiên OpenCode" for a
            # session that no longer exists (and the next click 404s). A 404 from
            # OpenCode means the session is already gone, so the mapping is just as
            # dangling — clear it too. Any other failure (5xx, unreachable above)
            # keeps the id: the session may still exist. Best effort like the F1
            # mapping below: a store failure never breaks the proxied reply.
            parts = path.split("/")
            if len(parts) == 3 and parts[:2] == ["api", "session"] and (
                    200 <= upstream.status < 300 or upstream.status == 404):
                try:
                    with scheduler_store() as store:
                        store.clear_chat_session_opencode_id(parts[2])
                except Exception as exc:  # noqa: BLE001 - unmapping is best effort
                    log.warning("kite web: không gỡ được opencode_session_id %s (%s)",
                                parts[2], exc)

        if kite_sid is not None:
            # F1 (lane chat-f1f2): creating the OpenCode session for a Kite session also
            # records the real ``ses_...`` id on the Kite row — otherwise the Chat tab keeps
            # calling OpenCode with the Kite uuid and gets 400 'Expected a string starting
            # with "ses"'. This one reply is a small JSON object, so buffer it (the SSE
            # stream below must stay streaming). Best effort: a mapping failure never
            # breaks the reply itself — the tab retries the mapping on its next open.
            payload = await upstream.read()
            upstream.release()
            await client.close()
            if upstream.status in (200, 201):
                try:
                    created_id = json.loads(payload.decode("utf-8")).get("data", {}).get("id")
                except (ValueError, AttributeError):
                    created_id = None
                if isinstance(created_id, str) and created_id.startswith("ses"):
                    try:
                        with scheduler_store() as store:
                            store.set_chat_session_opencode_id(kite_sid, created_id)
                    except Exception as exc:  # noqa: BLE001 - mapping is best effort
                        log.warning("kite web: không ghi được opencode_session_id cho %s (%s)",
                                    kite_sid, exc)
            kept = {k: v for k, v in upstream.headers.items()
                    if k.lower() in ("content-type", "cache-control")}
            return Response(content=payload, status_code=upstream.status, headers=kept)

        async def stream():
            try:
                async for chunk in upstream.content.iter_any():
                    yield chunk
            finally:
                upstream.release()
                await client.close()

        kept = {k: v for k, v in upstream.headers.items() if k.lower() in ("content-type", "cache-control")}
        return StreamingResponse(stream(), status_code=upstream.status, headers=kept)

    # ------------------------------------------------------------------ WebSockets
    def ws_session(websocket: WebSocket) -> Session | None:
        if not same_origin(websocket, websocket.headers.get("origin")):
            return None
        return session_of(websocket)

    @app.websocket("/api/ws")
    async def events(websocket: WebSocket):
        session = ws_session(websocket)
        if session is None:
            # Accept first, then close 4401 (as browser_screen below does):
            # closing before accept makes uvicorn answer the handshake with
            # HTTP 403, which the browser reports to the page as an abnormal
            # 1006 — store.ts keys its "session over, stop retrying" path on
            # 4401 and would instead retry forever (A10, Pha 4). This socket
            # is a read-only event stream, so a drifted session keeps it
            # (the HTTP read rule); only the write-carrying browser socket
            # answers drift with 4403.
            await websocket.accept()
            await websocket.close(code=4401, reason=_ws_close_reason(
                "cần đăng nhập Kite để xem sự kiện trực tiếp"))
            return
        await websocket.accept()
        tail = JournalTail(ctx.state_dir / "journal")
        last_status, last_tasks = None, None
        try:
            while True:
                # The stream outlives single requests: a revoked or expired
                # session (password change, sign-out) ends it, as it ends
                # every HTTP read. Drift alone does not — reads keep working
                # on a drifted session, here as everywhere.
                if session_of(websocket) is None:
                    await websocket.close(code=4401)
                    return
                status = await gateway_status()
                if status != last_status:
                    last_status = status
                    await websocket.send_json({"t": "status", "gateway_up": status is not None, "status": status})
                for name, record in tail.new_records():
                    await websocket.send_json({"t": "event", "file": name, "record": record})
                running = await asyncio.to_thread(task_activity, ctx, await ctx.ops().list_tasks(limit=20))
                if running != last_tasks:
                    last_tasks = running
                    await websocket.send_json({"t": "tasks", "tasks": running})
                try:
                    await asyncio.wait_for(websocket.receive_text(), timeout=ctx.events_every)
                except asyncio.TimeoutError:
                    pass
        except WebSocketDisconnect:
            return

    @app.websocket("/api/browser/ws")
    async def browser_screen(websocket: WebSocket):
        session = ws_session(websocket)
        if session is None:
            # Accept first, then close 4401 (as 4502/4503 below do): closing
            # before accept makes uvicorn answer the handshake with HTTP
            # 403, which the browser logs as a console error and reports to
            # the page as an abnormal 1006 — the page's 4401 handling
            # (session over, do not retry) would never see its code.
            await websocket.accept()
            await websocket.close(code=4401, reason=_ws_close_reason("cần đăng nhập Kite để xem trình duyệt"))
            return
        if session.needs_reauth:
            # The screen socket is not a read: it forwards mouse and keyboard
            # into the logged-in Kaggle browser, so it follows the write
            # rule — a session seen from a new address or browser waits for
            # a fresh password + 2FA (auth() blocks its HTTP writes the same
            # way). 4403 tells the page to send the owner to re-authenticate
            # instead of retrying.
            await websocket.accept()
            # Short enough to travel whole in one close frame (≤123 bytes):
            # the longer sentence was truncated mid-word on the wire (A4).
            await websocket.close(code=4403, reason=_ws_close_reason(
                "phiên đã đổi địa chỉ IP hoặc trình duyệt; "
                "nhập lại mật khẩu và mã 2FA để tiếp tục"))
            return
        import aiohttp

        try:
            reply = await ctx.gateway("GET", "/kite/browser/token", None)
            token = reply.get("token") if isinstance(reply, dict) else None
            if not isinstance(token, str) or not token:
                # A reply that is not a token object (wrong shape, empty
                # token): the screen is not ready — 4503 below, never a
                # TypeError death mid-handshake.
                raise ValueError("gateway không trả token của trình duyệt")
        except GatewayDown as exc:
            # The gateway never answered at all (connection refused, timeout,
            # garbled reply): 4502 means exactly that, and the page may say
            # "Gateway không trả lời" only for this code. Accept first, then
            # close: closing before accept makes uvicorn answer the handshake
            # with HTTP 403, which the browser logs as a console error.
            await websocket.accept()
            await websocket.close(code=4502, reason=_ws_close_reason(f"không gọi được gateway: {exc}"))
            return
        except (KeyError, ValueError) as exc:
            # The gateway answered but has no browser screen to show: its
            # browser was never configured, so /kite/browser/token 404s
            # (ValueError carrying the gateway's own message), or the reply
            # carried no token (KeyError). That is 4503 — gateway up, browser
            # not started — with the real reason attached, never a down
            # gateway blamed for a browser that merely has not started.
            await websocket.accept()
            await websocket.close(code=4503, reason=_ws_close_reason(_gateway_error_text(exc)))
            return
        except Exception as exc:  # noqa: BLE001 - re-raised below where it is not ours to map
            # Anything else escaping the token call (the gateway closure
            # breaking on a garbled reply, say) is still "the gateway did
            # not answer properly": close 4502 with the error's type only —
            # never die mid-handshake as an abnormal 1006, and never carry
            # internal detail in the close reason (A4, Pha 4; the REST
            # routes map the same failure to 502 in browser_api).
            if isinstance(exc, asyncio.CancelledError):
                raise
            await websocket.accept()
            await websocket.close(code=4502, reason=_ws_close_reason(
                f"không gọi được gateway: {type(exc).__name__}"))
            return
        await websocket.accept()
        port = urlsplit(ctx.gateway_ws).port
        factory = ctx.http_factory or aiohttp.ClientSession
        upstream_connected = False
        recheck_at = 0.0

        def session_close_code() -> int | None:
            """The close code when this connection's session no longer stands, else None.

            The screen outlives single requests, so the connect-time check is
            not enough: a password change or sign-out revokes the session in
            the store, and a socket that never re-checks would keep showing
            the Kaggle screen and forwarding keys to it. Re-validate at most
            once a second (frames and keystrokes arrive far more often):
            revoked or expired is 4401, a fingerprint adopted elsewhere is
            the same drift 4403 the connect-time check answers."""
            nonlocal recheck_at
            now = time.monotonic()
            if now < recheck_at:
                return None
            recheck_at = now + 1.0
            current = session_of(websocket)
            if current is None or current.sid != session.sid:
                return 4401
            return 4403 if current.needs_reauth else None

        def close_reason(code: int) -> str:
            return _ws_close_reason(
                "cần đăng nhập Kite để xem trình duyệt" if code == 4401 else
                "phiên đã đổi địa chỉ IP hoặc trình duyệt; "
                "nhập lại mật khẩu và mã 2FA để tiếp tục")
        try:
            async with factory() as client:
                async with client.ws_connect(f"{ctx.gateway_ws}/kite/browser/ws?k={token}",
                                             headers={"Origin": f"http://127.0.0.1:{port}"}, max_msg_size=8 << 20) as upstream:
                    upstream_connected = True
                    # Audit the view only once the screen actually connects:
                    # a refused upstream (4503 below) viewed nothing (A4).
                    ctx.store.audit(session.user.username, session.ip, "kaggle_browser_view", "", True)

                    async def down():
                        async for message in upstream:
                            if message.type == aiohttp.WSMsgType.TEXT:
                                code = session_close_code()
                                if code is not None:
                                    await websocket.close(code=code, reason=close_reason(code))
                                    return
                                await websocket.send_text(message.data)
                            else:
                                break

                    async def up():
                        while True:
                            text = await websocket.receive_text()
                            code = session_close_code()
                            if code is not None:
                                await websocket.close(code=code, reason=close_reason(code))
                                return
                            if len(text) <= 1 << 16:
                                await upstream.send_str(text)

                    tasks = [asyncio.ensure_future(down()), asyncio.ensure_future(up())]
                    try:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in tasks:
                            task.cancel()
        except Exception as exc:  # noqa: BLE001 - the screen socket must close cleanly, never die mid-proxy
            if not upstream_connected:
                # The gateway answered the token call but refused the screen
                # socket itself (it restarted and minted a new token between
                # the two calls, or its browser went away): the screen is
                # not ready, which is 4503's meaning. The page retries, and
                # the next attempt carries a fresh token.
                try:
                    await websocket.close(code=4503, reason=_ws_close_reason(
                        f"gateway từ chối kết nối màn hình trình duyệt: {type(exc).__name__}"))
                except RuntimeError:
                    pass
                return
            # The proxy was already running: fall through to the plain close
            # below (the page re-checks the browser status to name the cause).
        try:
            await websocket.close()
        except RuntimeError:
            pass

    @app.websocket("/{path:path}")
    async def ws_not_found(websocket: WebSocket, path: str):
        """A WebSocket handshake to a path with no socket behind it (A10):
        without this catch-all Starlette refuses the handshake before
        accept, which a browser only ever sees as 1006. Accept, then close
        with a code that says what happened — 4401 without a session (the
        HTTP gate's no-existence-leak rule), 4404 with one."""
        session = ws_session(websocket)
        await websocket.accept()
        if session is None:
            await websocket.close(code=4401, reason=_ws_close_reason("cần đăng nhập Kite"))
            return
        await websocket.close(code=4404, reason=_ws_close_reason("không có kênh WebSocket này"))

    # ------------------------------------------------------------------ Gói 4: Workspace
    # Mounted before the catch-all page route below, like every /api/* route: the page
    # handler 404s anything under api/ it does not know, so these must come first.
    from .schedules_api import create_router as create_schedules_router
    from .secretary_api import create_router as create_secretary_router
    from .workspace_api import create_router as create_workspace_router

    app.include_router(create_schedules_router(ctx, auth, audit))
    app.include_router(create_secretary_router(ctx, auth, audit))
    app.include_router(create_workspace_router(ctx, auth, audit))

    # Gói 5 — Connect: the owner's MCP/skill/platform store (routes live in
    # web/connect.py). Mounted BEFORE the /{path:path} catch-all below, or the
    # catch-all would 404 every /api/connect/... route.
    from . import connect as connect_api

    app.include_router(connect_api.build_router(ctx, auth))

    # ------------------------------------------------------------------ Wave 2: UI rebuild
    # One router per page, mounted BEFORE the /{path:path} catch-all below, or
    # the catch-all would 404 every new /api/* route. The inline
    # /api/environments* routes + EnvIn/EnvPatchIn/PatIn used to live in this
    # file; they are gone — environments_api.create_router owns them now
    # (Starlette matches routes in registration order, so the inline routes
    # would have shadowed the router).
    from .bench_api import create_router as create_bench_router
    from .browser_api import create_router as create_browser_router
    from .chat_api import create_router as create_chat_router
    from .connect_api import build_connect_api_router
    from .environments_api import create_router as create_environments_router
    from .knowledge_api import create_router as create_knowledge_router
    from .monitor_api import create_router as create_monitor_router
    from .overview_api import create_router as create_overview_router
    from .settings_api import create_router as create_settings_router
    from .workers_api import register_kaggle_token_route, register_muse_routes

    app.include_router(create_knowledge_router(ctx, auth, audit))
    app.include_router(create_environments_router(ctx, auth, audit))
    app.include_router(create_chat_router(ctx, auth, audit))
    register_kaggle_token_route(app, ctx, auth, audit)
    register_muse_routes(app, ctx, auth, audit)
    app.include_router(create_browser_router(ctx, auth, audit))
    app.include_router(create_overview_router(ctx, auth, audit))
    app.include_router(build_connect_api_router(ctx, auth))
    app.include_router(create_bench_router(ctx, auth, audit))
    app.include_router(create_monitor_router(ctx, auth, audit))
    app.include_router(create_settings_router(ctx, auth, audit))

    # ------------------------------------------------------------------ the page
    @app.get("/kite-mini.js")
    async def mini_js():
        return Response(MINI_JS, media_type="text/javascript")

    # Mọi phương thức ghi đều rơi vào catch-all này (A7): trước đây nó chỉ
    # nhận GET nên POST lên đường API không tồn tại bị router trả 405 oan
    # (khớp path của catch-all) thay vì 404 "không có API này". Handler tự
    # quyết 404/405 cho api/ như cũ; đường trang vẫn chỉ GET/HEAD.
    # HEAD is listed explicitly: an api_route with an explicit method list
    # does not gain HEAD automatically, and a page path must answer HEAD
    # like GET (headers only) instead of a 405 advertising write methods.
    # The write methods stay listed only so page() itself can refuse them
    # with a 405 whose Allow names GET/HEAD alone (A10/S6).
    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"],
                   include_in_schema=False)
    async def page(path: str, request: Request):
        if path.startswith("api/"):
            # Sai phương thức trên route API có thật là 405, không phải
            # 404 của catch-all SPA: GET/HEAD rơi xuống đây khi route chỉ
            # nhận POST/PUT/... (router đã khớp đường dẫn, chỉ sai
            # phương thức). Đường API không tồn tại vẫn 404.
            # Route của router đã include không nằm phẳng trong app.routes
            # (FastAPI lồng chúng trong _IncludedRouter): _api_route_methods
            # quét cả effective_route_contexts() của chúng, không thì GET
            # sai phương thức trên route POST-only của router trả 404 thay
            # vì 405 (A1, Pha 4). Cùng một phép quét nuôi handler 405 ở
            # trên (Allow đầy đủ + 404 cho đường không tồn tại, A10).
            allowed = sorted(_api_route_methods(app, f"/{path}") - {"HEAD"})
            if allowed and request.method not in allowed:
                raise HTTPException(405, "Method Not Allowed",
                                    headers={"Allow": ", ".join(allowed)})
            raise HTTPException(404, "không có API này")
        if request.method not in ("GET", "HEAD"):
            raise HTTPException(405, "Method Not Allowed", headers={"Allow": "GET, HEAD"})
        if ctx.dist is not None and (ctx.dist / "index.html").is_file():
            target = (ctx.dist / path).resolve()
            if path and target.is_file() and ctx.dist.resolve() in target.parents and not target.name.startswith("."):
                # Vite puts a content hash in every asset name: a new build never reuses one.
                cache = "public, max-age=31536000, immutable" if path.startswith("assets/") else "no-cache"
                # Việc 8: asset text lớn (JS/CSS) trả bản gzip nén sẵn một lần
                # rồi cache — FileResponse trần gửi 1182KB thay vì 332KB qua
                # tunnel. Chỉ GET không Range; font/ảnh giữ FileResponse như cũ.
                if (request.method == "GET" and "range" not in request.headers
                        and target.suffix.lower() in _GZIP_ASSET_SUFFIXES
                        and "gzip" in request.headers.get("accept-encoding", "")):
                    packed = await asyncio.to_thread(_gzipped_asset, target)
                    if packed is not None:
                        import mimetypes

                        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                        return Response(packed, media_type=media_type, headers={
                            "Cache-Control": cache, "Content-Encoding": "gzip",
                            "Vary": "Accept-Encoding"})
                return FileResponse(target, headers={"Cache-Control": cache})
            if path.startswith("assets/"):
                raise HTTPException(404, "không có file này")
            return FileResponse(ctx.dist / "index.html", headers={"Cache-Control": "no-cache"})
        return HTMLResponse(MINI_PAGE)

    return app


# ---------------------------------------------------------------- helpers
def _plain_clone(url: str, dest: Path) -> None:
    """``git clone`` a public repository: https, or a local file:// URL (a sample repo on this
    machine). No credentials of any kind: a URL carrying userinfo is refused, and the PAT path
    is for private repos only (see ``clone_with_pat``)."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("https", "file"):
        raise HTTPException(400, "chỉ nhận URL https (repo công khai) hoặc file:// (repo mẫu trên máy)")
    if parsed.username or parsed.password or "@" in parsed.netloc:
        raise HTTPException(400, "URL không được nhúng credential (dùng PAT riêng)")
    if parsed.scheme == "https" and (not parsed.netloc or not parsed.path.strip("/")):
        raise HTTPException(400, f"URL không hợp lệ: {url}")
    done = subprocess.run(["git", "clone", "--quiet", url, str(dest)], capture_output=True, text=True)
    if done.returncode != 0:
        from ..github_env import git_failure_message

        raise HTTPException(400, git_failure_message(done.stderr or done.stdout, "clone"))


def _write_session_files(ctx: WebContext, kite_session_id: str, directory: Path) -> None:
    """opencode.json + AGENTS.md for one chat session, then `git init` (OpenCode only reads a
    project's opencode.json inside a Git repository). The MCP command carries --session-id so
    tasks started here are stamped with this session; the only allowed root at creation is the
    session folder itself — the repo copy's root is added by worker (b)'s reload path when the
    session first runs a task on a repo."""
    from ..config import gateway_models
    from ..mcp_server import chat_files

    try:
        config = ctx.config()
        models = gateway_models(config)
    except Exception as exc:  # noqa: BLE001 - config hỏng là trạng thái chat, 409 đúng lý do
        raise HTTPException(409, f"không đọc được cấu hình Kite ({type(exc).__name__}): "
                                 "kiểm tra lại cấu hình worker rồi thử lại") from exc
    if not models:
        raise HTTPException(409, "chưa có worker nào phục vụ model: thêm worker rồi tạo session")
    lead = "qwen3.6-fast" if "qwen3.6-fast" in models else models[0]
    command = [sys.executable, "-m", "poc.kaggle_worker.cli", "--config", str(ctx.config_path.resolve()),
               "mcp", "serve", "--session-id", kite_session_id, "--chat-dir", str(directory),
               "--allow-root", str(directory)]
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in chat_files(config, lead_model=lead, kite_command=command,
                                        allowed_roots=[directory], state_dir=ctx.state_dir).items():
            (directory / name).write_text(content, encoding="utf-8")
    except OSError:
        # Thư mục chat-sessions bị chặn (file thường/mất quyền ghi):
        # cùng taxonomy chat_setup_failed như nhánh git init, 409 đúng
        # lý do thay vì 500 trần (A6/D5).
        raise HTTPException(409, "chưa dựng được thư mục chat của session: thử lại") from None
    done = subprocess.run(["git", "init", "-q", str(directory)], capture_output=True, text=True)
    if done.returncode != 0:
        # Dựng thư mục chat thất bại là chat_setup_failed (cùng taxonomy
        # với thư mục legacy): 409 đúng lý do, không 500 trần (V1-9b).
        raise HTTPException(409, "chưa dựng được thư mục chat của session: thử lại")


def _legacy_chat_models(directory: Path) -> set[str] | None:
    """Model names in an existing legacy opencode.json (None: unreadable)."""
    try:
        data = json.loads((directory / "opencode.json").read_text(encoding="utf-8"))
        models = data["provider"]["kite"]["models"]
        return set(models) if isinstance(models, dict) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


# Cảnh báo dựng thư mục chat hỏng: FE poll /api/chat/info mỗi 30s nên ghi
# warning mỗi lần thử dựng sẽ ngập log cùng một lỗi. Chỉ ghi khi lỗi đổi
# hoặc sau 10 phút; dựng được thì quên để lỗi sau ghi lại.
_chat_setup_warn_state: dict[str, Any] = {"error": None, "at": 0.0}
CHAT_SETUP_WARN_INTERVAL_SECONDS = 600.0


def _warn_chat_setup(error: str) -> None:
    now = time.monotonic()
    if (_chat_setup_warn_state["error"] != error
            or now - _chat_setup_warn_state["at"] >= CHAT_SETUP_WARN_INTERVAL_SECONDS):
        log.warning("kite web: không dựng được thư mục chat (%s)", error)
        _chat_setup_warn_state["error"] = error
        _chat_setup_warn_state["at"] = now


def _clear_chat_setup_warn() -> None:
    _chat_setup_warn_state["error"] = None


def _ensure_legacy_chat_files(ctx: WebContext, models: list[str]) -> str | None:
    """Dựng (hoặc làm mới) thư mục chat legacy ``~/kite-chat`` khi đã có model.

    Trước đây thư mục này chỉ được tạo lúc dịch vụ OpenCode khởi động
    (``stack opencode`` -> ``opencode_entry``), mà tạo worker trên web chỉ
    khởi động lại gateway — nên worker đầu tiên xong chat vẫn báo chưa sẵn
    sàng cho tới khi ai đó khởi động lại OpenCode hoặc chạy ``kite chat
    setup`` tay (khoảng chết). Hàm này khép khoảng đó ngay trên đường đọc
    trạng thái: file thiếu thì dựng như ``kite chat setup``; danh sách model
    lệch với config thì viết lại, giữ nguyên lệnh MCP đã có (allow-root
    riêng không bị mất, chỉ ``--lead-model`` được trỏ lại model còn phục
    vụ). Trả về None khi thư mục đã đúng, chuỗi lỗi ngắn khi không dựng
    được — không bao giờ raise, trạng thái chat báo lỗi đó qua ``reason``.
    """
    from ..mcp_server import chat_files

    directory = ctx.chat_dir
    if directory is None:
        _warn_chat_setup("web chưa có thư mục chat (chat_dir chưa đặt)")
        return "web chưa có thư mục chat (chat_dir chưa đặt)"
    if not models:
        # Config đổi giữa hai lần đọc (worker vừa bị xóa) ở đường proxy:
        # không có model thì không dựng được — trả lỗi, không raise.
        return "chưa có worker nào phục vụ model"
    if (_legacy_chat_models(directory) == set(models)
            and (directory / "AGENTS.md").is_file() and (directory / ".git").exists()):
        _clear_chat_setup_warn()
        return None
    lead = "qwen3.6-fast" if "qwen3.6-fast" in models else models[0]
    command: list[str] | None = None
    roots: list[Path] = [Path.home()]
    existing = directory / "opencode.json"
    if existing.is_file():
        try:
            data = json.loads(existing.read_text(encoding="utf-8"))
            saved = data["mcp"]["kite"]["command"]
            if isinstance(saved, list) and saved and all(isinstance(part, str) for part in saved):
                command = list(saved)
                roots = [Path(saved[i + 1]) for i, part in enumerate(saved[:-1])
                         if part == "--allow-root"] or roots
            saved_lead = str(data.get("model") or "").removeprefix("kite/")
            if saved_lead in models:
                lead = saved_lead
        except (OSError, ValueError, KeyError, TypeError):
            command = None
    if command is None:
        command = [sys.executable, "-m", "poc.kaggle_worker.cli", "--config",
                   str(ctx.config_path.resolve()), "mcp", "serve", "--lead-model", lead,
                   "--chat-dir", str(directory), "--allow-root", str(Path.home())]
    elif "--lead-model" in command:
        at = command.index("--lead-model")
        if at + 1 < len(command):
            command[at + 1] = lead
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for name, content in chat_files(ctx.config(), lead_model=lead, kite_command=command,
                                        allowed_roots=roots, state_dir=ctx.state_dir).items():
            (directory / name).write_text(content, encoding="utf-8")
        if not (directory / ".git").exists():
            done = subprocess.run(["git", "init", "-q", str(directory)],
                                  capture_output=True, text=True)
            if done.returncode != 0:
                # stderr thô (có thể chứa đường dẫn) ở lại nhật ký máy
                # chủ; chuỗi trả về chỉ nói việc gì hỏng.
                log.warning("kite web: git init thư mục chat lỗi: %s",
                            (done.stderr or done.stdout).strip()[-500:])
                return "không tạo được thư mục chat (git init lỗi)"
    except Exception as exc:  # noqa: BLE001 - readiness reports it, never raises
        _warn_chat_setup(f"{type(exc).__name__}: {exc}")
        return f"{type(exc).__name__}: không dựng được thư mục chat"
    _clear_chat_setup_warn()
    return None

log = logging.getLogger(__name__)


def _drop_orphan_knowledge_dir(state_dir: Path, doc_id: str) -> None:
    """Remove the folder of a timed-out upload when it never wrote meta.json — only that upload's:
    another upload converting at the same time has no meta.json yet either.

    Best effort only: the conversion thread may still be running after the 120 s timeout
    (``asyncio.wait_for`` cannot stop it), so a directory it finishes later would keep its
    own meta.json and stay visible — it is a complete document then, not a half-saved one.
    """
    path = Path(state_dir) / "knowledge" / doc_id
    if path.is_dir() and not (path / "meta.json").is_file():
        shutil.rmtree(path, ignore_errors=True)


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(400, "body phải là JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body phải là một object JSON")
    return body


def _needs_rehash(hashed: str) -> bool:
    try:
        return sec._hasher().check_needs_rehash(hashed)
    except Exception:
        return False


def _auto_click(ctx: WebContext) -> Callable[[str], bool]:
    from ..browser import auto_click_on

    return lambda worker: auto_click_on(ctx.state_dir, worker)


def _bench_import(dest_root: Path, body: BenchImportIn) -> dict:
    """One shared import path for the web UI (the CLI calls the same
    importers directly): validate the request, run the importer, return
    its result as plain data. A skip is a normal outcome (``ok: false``
    + ``reason``), not an HTTP error — the UI shows the reason. Only a
    malformed request (unknown source, missing input, bad JSON, non-positive
    timeout, repo checkout not a directory) is a 400."""
    from .. import bench_importers as bi

    source = (body.source or "").strip()
    if source not in (bi.TB_SOURCE, bi.SWE_SOURCE):
        raise HTTPException(400, "source phải là 'terminal-bench' hoặc 'swe-bench'")
    if body.agent_timeout <= 0 or body.test_timeout <= 0:
        raise HTTPException(400, "timeout phải là số giây dương")
    for name, value in (("par_seconds", body.par_seconds),
                        ("cost_budget_gpu_minutes", body.cost_budget_gpu_minutes),
                        ("cost_budget_usd", body.cost_budget_usd)):
        if value is not None and value <= 0:
            raise HTTPException(400, f"{name} phải là số dương")
    if source == bi.TB_SOURCE:
        try:
            axis, axis_by_category = bi.parse_axis_override(body.axis)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not (body.src or "").strip():
            raise HTTPException(400, "import Terminal-Bench cần đường dẫn thư mục bài (src)")
        expected_files = [p.strip() for p in (body.expected_files or []) if p and p.strip()]
        result = bi.import_terminal_bench(
            Path(body.src).expanduser(), dest_root,
            task_id=(body.task_id or "").strip() or None,
            axis=axis, axis_by_category=axis_by_category or None,
            par_seconds=body.par_seconds,
            cost_budget_gpu_minutes=body.cost_budget_gpu_minutes,
            cost_budget_usd=body.cost_budget_usd,
            expected_files=expected_files or None,
            lesson_ref=(body.lesson_ref or "").strip() or None)
    else:
        try:
            axis, axis_by_repo, axis_by_instance = bi.parse_swe_axis_override(body.axis)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        expected_files = [p.strip() for p in (body.expected_files or []) if p and p.strip()]
        if not (body.instance_json or "").strip():
            raise HTTPException(400, "import SWE-bench cần nội dung JSON của instance (instance_json)")
        if not (body.repo_checkout or "").strip():
            raise HTTPException(400, "import SWE-bench cần đường dẫn checkout của repo (repo_checkout)")
        checkout = Path(body.repo_checkout).expanduser()
        if not checkout.is_dir():
            raise HTTPException(400, f"repo_checkout {checkout} không phải thư mục")
        try:
            instance = bi.pick_swebench_instance(
                bi.parse_swebench_instances(body.instance_json),
                (body.instance_id or "").strip() or None)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        result = bi.import_swebench(
            instance, dest_root, timeouts={"agent": body.agent_timeout, "test": body.test_timeout},
            repo_checkout=checkout,
            axis=axis, axis_by_repo=axis_by_repo or None,
            axis_by_instance=axis_by_instance or None,
            par_seconds=body.par_seconds,
            cost_budget_gpu_minutes=body.cost_budget_gpu_minutes,
            cost_budget_usd=body.cost_budget_usd,
            expected_files=expected_files or None,
            lesson_ref=(body.lesson_ref or "").strip() or None)
    return {"ok": result.ok, "task_id": result.task_id,
            "dest": str(result.dest) if result.dest else None, "source": result.source,
            "skipped": result.skipped, "reason": result.reason, "warnings": list(result.warnings),
            "axis": result.axis, "axis_source": result.axis_source}


def _bench_tasks(state_dir: Path) -> dict:
    """Every task folder under ``<state>/bench-tasks``, valid or not (an
    invalid folder is listed with its errors, not hidden — the owner sees
    a broken import instead of wondering where it went)."""
    import yaml

    from .. import bench_loader

    root = Path(state_dir) / "bench-tasks"
    rows: list[dict] = []
    for loaded in bench_loader.discover_tasks(root):
        task = loaded.task
        source = "kite"
        if task is not None:
            try:
                raw = yaml.safe_load((loaded.task_dir / "task.yaml").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = None
            if isinstance(raw, dict):
                if "terminal_bench" in raw:
                    source = "terminal-bench"
                elif "swe_bench" in raw:
                    source = "swe-bench"
        rows.append({
            "id": task.id if task is not None else loaded.task_dir.name,
            "kind": task.kind if task is not None else None,
            "language": task.language if task is not None else None,
            "axes": list(task.axes) if task is not None else [],
            "difficulty": task.difficulty if task is not None else None,
            "source": source,
            "ok": loaded.ok,
            "errors": [e.to_dict() for e in loaded.errors],
        })
    return {"tasks": rows}


def _bench_history_extra(state_dir: Path) -> tuple[dict, dict, list[str]]:
    """Criteria fields for the bench history (§9.2), read from the runs' ``results.json``.

    Returns ``(by_row, official, declared_hosts)``: ``by_row`` maps ``(folder, model)``
    to the run record's criteria fields (``criteria_version``, ``gate_set``,
    ``overall``, ``level``, ``level_unstable``, ``network``, ``axes``, ``radar``,
    plus ``axes_counts``, ``axes_status``, ``overall_axes``, ``stored_overall``,
    ``stamp_error`` and ``note``); ``official`` is the official summary over
    every run under ``<state>/bench``; ``declared_hosts`` is the union of the
    network hosts declared in ``task.yaml`` (what the Bench page shows for the
    owner to confirm). Runs from before v1 have no criteria block, so they
    simply get no extra fields -- the old shape is kept.

    Every stamp faces the same gate as the main history path
    (``bench_api.validate_stamp_record`` over ``bench_api.criteria_records``):
    a fabricated or broken stamp (v2 without counts, counts contradicting
    the scores, an axis score of 150, an unknown/missing criteria version)
    yields a scoreless row -- every axis ``None``, no overall/level,
    ``stamp_error`` carrying the refusal reason -- and never joins the
    radar or the official summary (it counts as an excluded run), and one
    broken stamp never crashes the whole legacy list.
    """
    from .. import bench_criteria
    from ..mcp_server import declared_network_hosts
    from .bench_api import criteria_records, validate_stamp_record

    by_row: dict[tuple[str, str | None], dict] = {}
    official_inputs: list[dict] = []
    refused_stamps = 0
    bench_dir = Path(state_dir) / "bench"
    if bench_dir.is_dir():
        for path in sorted(bench_dir.glob("*/results.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                log.warning("bench history (legacy): %s không phải mapping JSON, bỏ qua", path)
                continue
            folder = path.parent.name
            for model, record in criteria_records(data).items():
                stamp = validate_stamp_record(record)
                network = record.get("network")
                if not stamp["ok"]:
                    refused_stamps += 1
                    log.warning(
                        "bench history (legacy): stamp bị từ chối ở %s (model %s): %s",
                        folder, model, stamp["error"])
                    empty_axes = {axis: None for axis in bench_criteria.AXES}
                    by_row[(folder, model)] = {
                        "criteria_version": stamp["criteria_version"],
                        "gate_set": stamp["gate_set"],
                        "overall": None,
                        "stored_overall": stamp["stored_overall"],
                        "overall_axes": 0,
                        "level": None,
                        "level_unstable": None,
                        "network": network,
                        "axes": empty_axes,
                        "axes_counts": None,
                        "axes_status": None,
                        "radar": bench_criteria.radar_data(empty_axes),
                        "stamp_error": stamp["error"],
                        "note": f"stamp bị từ chối: {stamp['error']}",
                    }
                    continue
                official_inputs.append(
                    {"criteria_version": stamp["criteria_version"],
                     "gate_set": stamp["gate_set"], "overall": stamp["overall"]})
                note = ""
                if stamp["overall"] is not None and stamp["stored_overall"] is not None \
                        and stamp["stored_overall"] != stamp["overall"]:
                    # The stamp's stored overall sat on a float .x5
                    # boundary (deviation <= 0.1): the exact
                    # recomputation from counts is what shows; the
                    # stored number stays visible as history.
                    note = (f"overall tính lại chính xác từ axes_counts: "
                            f"{stamp['overall']:g} (stamp lưu "
                            f"{stamp['stored_overall']:g} do làm tròn float ở biên .x5)")
                by_row[(folder, model)] = {
                    "criteria_version": stamp["criteria_version"],
                    "gate_set": stamp["gate_set"],
                    "overall": stamp["overall"],
                    "stored_overall": stamp["stored_overall"],
                    "overall_axes": stamp["overall_axes"],
                    "level": stamp["level"],
                    "level_unstable": stamp["level_unstable"],
                    "network": network,
                    "axes": stamp["axes"],
                    "axes_counts": stamp["axes_counts"],
                    "axes_status": stamp["axes_status"],
                    "radar": bench_criteria.radar_data(stamp["axes"]),
                    "stamp_error": None,
                    "note": note,
                }
    official = bench_criteria.official_overall(official_inputs, gate_set="gate-v1")
    # Refused stamps are excluded runs: counted, never averaged in
    # (the same accounting as bench_api.list_runs).
    official["excluded_runs"] += refused_stamps
    declared = declared_network_hosts(state_dir)
    hosts = sorted({h for hs in declared.values() for h in hs})
    return by_row, official, hosts


_GIT_HEAD_CACHE: dict[str, tuple[str, dict]] = {}


def _git_head_key(repo: Path) -> str | None:
    """The HEAD commit's SHA read straight from .git (no subprocess), or None
    when it cannot be read that way (no .git, unusual layout) — the cache key
    that makes _git_head exact: any new commit changes the SHA."""
    found = head_and_branch_from_git_files(repo)
    return found[0] if found is not None else None


def _git_head(repo: Path) -> dict:
    import subprocess

    # Việc 8: /api/settings asks on every Settings open; the answer only
    # changes when HEAD moves, so cache by the HEAD SHA (read from .git
    # files, no spawn) instead of spawning `git log` per request.
    key = _git_head_key(repo)
    if key is not None:
        hit = _GIT_HEAD_CACHE.get(str(repo))
        if hit is not None and hit[0] == key:
            return dict(hit[1])
    done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(repo), "log", "-1", "--format=%h%x09%s%x09%cI"],
                          capture_output=True, text=True)
    commit, _, rest = done.stdout.strip().partition("\t")
    subject, _, date = rest.partition("\t")
    result = {"commit": commit, "subject": subject[:200], "date": date}
    if key is not None and commit:
        _GIT_HEAD_CACHE[str(repo)] = (key, dict(result))
    return result


class JournalTail:
    """New lines of the journal files since the last call (starting at their current end)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.offsets = {name: self._size(name) for name in FILES}

    def _size(self, name: str) -> int:
        try:
            return (self.root / f"{name}.jsonl").stat().st_size
        except OSError:
            return 0

    def new_records(self) -> list[tuple[str, dict]]:
        out = []
        for name in FILES:
            path = self.root / f"{name}.jsonl"
            size = self._size(name)
            if size < self.offsets[name]:
                self.offsets[name] = 0                       # the file was replaced
            if size == self.offsets[name]:
                continue
            with path.open("rb") as stream:
                stream.seek(self.offsets[name])
                chunk = stream.read(min(size - self.offsets[name], 1 << 20))
            complete = chunk[:chunk.rfind(b"\n") + 1]
            self.offsets[name] += len(complete)
            for line in complete.splitlines():
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    out.append((name, record))
        return out[-200:]


def task_activity(ctx: WebContext, tasks: list[dict]) -> list[dict]:
    """What each queued or running task is doing now, from its trace (for the Overview's 3D office)."""
    from ..backend import task_slug

    out = []
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("task_id"), str):
            continue            # a garbled task row is not an activity (A8, Pha 4)
        # RUNNING is not a store state (the store only writes QUEUED -> LEASED ->
        # COMPLETED/FAILED/CANCELLED) but a seeded/demo row may carry it (workflow
        # state written by hand); the display layer already renders RUNNING as
        # running, so the activity feed must include it too.
        if task.get("state") not in ("QUEUED", "LEASED", "RUNNING"):
            continue
        goal = task.get("goal")
        entry = {"task_id": task["task_id"], "state": task["state"],
                 "goal": goal[:120] if isinstance(goal, str) else "",
                 "step": None, "action": None, "phase": None, "since": None, "worker": None}
        trace = read_jsonl(ctx.state_dir / "tasks" / task_slug(task["task_id"]) / "trace.jsonl")
        for record in trace:
            if not isinstance(record, dict):
                continue
            event = record.get("event")
            if event == "step_start":
                entry.update(step=record.get("step"), since=record.get("ts"), action=None)
            elif event == "step":
                entry.update(step=None, action=None)
            elif event == "agent_action":
                entry["action"] = record.get("action")
            elif event in ("fast_start", "review_start"):
                entry["phase"] = "fast_path" if event == "fast_start" else "review"
            elif event in ("fast_path", "review_end"):
                entry["phase"] = None
            if record.get("worker"):
                entry["worker"] = record.get("worker")
        # Trace fields are journal data: keep the entry JSON-safe (A8).
        for key in ("step", "action", "worker"):
            if not isinstance(entry[key], str):
                entry[key] = None
        since = entry["since"]
        entry["since"] = (float(since) if isinstance(since, (int, float))
                          and not isinstance(since, bool) and math.isfinite(since) else None)
        out.append(entry)
    return out


def daily(journal: Journal, since: float) -> list[dict]:
    """Per day: model requests, errors, tokens, GPU seconds (gateway), tasks and their verdicts, spend."""
    days: dict[str, dict[str, float]] = {}

    def bucket(record: dict) -> dict[str, float]:
        return days.setdefault(str(record.get("at", ""))[:10], {
            "requests": 0, "errors": 0, "prompt_tokens": 0, "completion_tokens": 0, "gpu_seconds": 0.0,
            "tasks": 0, "tasks_ok": 0, "usd": 0.0})

    def _n(value: Any) -> float:
        # A corrupt numeric field counts as 0, never a 500 (A7).
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and math.isfinite(value) else 0.0

    for record in journal.read("gateway", since):
        entry = bucket(record)
        entry["requests"] += 1
        entry["errors"] += record.get("outcome") == "error"
        entry["prompt_tokens"] += int(_n(record.get("prompt_tokens")))
        entry["completion_tokens"] += int(_n(record.get("completion_tokens")))
        entry["gpu_seconds"] += _n(record.get("run_s"))
    for record in journal.read("tasks", since):
        entry = bucket(record)
        entry["tasks"] += 1
        entry["tasks_ok"] += bool(record.get("verified") or record.get("outcome") in ("ok", "READY_FOR_REVIEW"))
    for record in journal.read("spend", since):
        bucket(record)["usd"] += _n(record.get("usd"))
    return [{"day": day, **{k: round(v, 4) if isinstance(v, float) else v for k, v in values.items()}}
            for day, values in sorted(days.items())]


MINI_PAGE = """<!doctype html>
<html lang="vi"><head><meta charset="utf-8"><title>Kite</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{font:15px system-ui,sans-serif;background:#16181d;color:#e6e6e6;margin:0;padding:24px}
main{max-width:860px;margin:auto}input,button{font:inherit;padding:8px 10px;border-radius:6px;border:1px solid #3d424d;
background:#22252c;color:#e6e6e6;margin:4px 0;width:100%;box-sizing:border-box}button{cursor:pointer;background:#2f5fd0;border:0}
pre{background:#20232a;padding:12px;border-radius:8px;overflow:auto;font-size:12px}#err{color:#f08a7a}
form{max-width:340px}.muted{color:#9aa0aa}
</style></head><body><main>
<h1>Kite</h1>
<p class="muted">Giao diện đầy đủ chưa sẵn sàng trên máy này. Trang này để đăng nhập và xem trạng thái.</p>
<form id="login"><label for="u">Tên đăng nhập <span style="color:#e03131">*</span></label>
<input id="u" placeholder="Tên đăng nhập" autocomplete="username" required>
<label for="p">Mật khẩu <span style="color:#e03131">*</span></label>
<input id="p" type="password" placeholder="Mật khẩu" autocomplete="current-password" required>
<label for="c">Mã 2FA (6 số) <span style="color:#e03131">*</span></label>
<input id="c" placeholder="Mã 2FA (6 số)" inputmode="numeric" autocomplete="one-time-code" required>
<button>Đăng nhập</button><div id="err"></div></form>
<div id="app" hidden><button id="out" style="width:auto">Đăng xuất</button><pre id="data"></pre></div>
</main><script src="/kite-mini.js"></script></body></html>
"""

MINI_JS = """
let csrf = '';
const $ = id => document.getElementById(id);
async function show() {
  const me = await fetch('/api/auth/me');
  if (!me.ok) { $('login').hidden = false; $('app').hidden = true; return; }
  csrf = (await me.json()).csrf;
  $('login').hidden = true; $('app').hidden = false;
  const data = await fetch('/api/overview');
  $('data').textContent = JSON.stringify(await data.json(), null, 2);
}
$('login').onsubmit = async e => {
  e.preventDefault();
  const r = await fetch('/api/auth/login', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username: $('u').value, password: $('p').value, code: $('c').value})});
  if (!r.ok) { $('err').textContent = (await r.json()).error || 'Không đăng nhập được'; return; }
  $('p').value = ''; $('c').value = ''; $('err').textContent = ''; show();
};
$('out').onclick = async () => { await fetch('/api/auth/logout', {method: 'POST', headers: {'X-CSRF-Token': csrf}}); show(); };
show(); setInterval(() => { if (!$('app').hidden) show(); }, 10000);
"""
