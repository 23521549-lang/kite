"""V4-11: the web middleware must not raise ``RuntimeError: No response returned.``

The security-headers and session-gate middlewares used to be
``@app.middleware("http")`` dispatches (Starlette's BaseHTTPMiddleware).
When a streaming response's client disconnects before the first chunk, the
downstream app ends normally without ever sending ``http.response.start``
(StreamingResponse cancels its stream task on disconnect and returns;
GZipMiddleware holds the start message back until the first body chunk),
and BaseHTTPMiddleware's ``call_next`` raised ``RuntimeError: No response
returned.`` — seen in web.log under load. Both middlewares are plain ASGI
now; these tests drive the real app over raw ASGI (uvicorn's scope shape,
spec_version 2.3) with a client that disconnects mid-stream, and pin the
headers and the session gate so the conversion changes nothing else.
"""

from __future__ import annotations

import asyncio
import gzip
import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.responses import StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps, code  # noqa: E402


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
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    app = create_app(ctx)
    client = TestClient(app, base_url="https://testserver")
    login = client.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                                  "code": code(clock)})
    assert login.status_code == 200, login.text
    cookie = login.headers["set-cookie"].split(";")[0]
    return {"app": app, "client": client, "cookie": cookie, "csrf": login.json()["csrf"]}


def add_test_routes(app, gate: asyncio.Event, entered: asyncio.Event | None = None):
    async def stream():
        if entered is not None:
            entered.set()
        await gate.wait()          # the first chunk only leaves when the gate opens
        yield b"chunk-1"

    @app.get("/api/test-stream")
    async def test_stream():
        return StreamingResponse(stream(), media_type="application/json")

    @app.get("/api/test-boom")
    async def test_boom():
        raise RuntimeError("boom-that-must-not-be-masked")

    @app.get("/api/test-slow")
    async def test_slow():
        if entered is not None:
            entered.set()
        await asyncio.sleep(60)
        return {"ok": True}

    # create_app registers /api and SPA catch-alls; the test routes must win.
    routes = app.router.routes
    mine = routes[-3:]
    del routes[-3:]
    routes[:0] = mine


async def drive(app, path: str, *, cookie: str = "", disconnect: bool = False, scheme: str = "https",
                extra_headers: list[tuple[bytes, bytes]] | None = None) -> list[dict]:
    sent: list[dict] = []
    asked = 0

    async def receive():
        nonlocal asked
        asked += 1
        if asked == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        if disconnect:
            return {"type": "http.disconnect"}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    headers = [(b"host", b"testserver"), (b"accept-encoding", b"gzip")]
    if cookie:
        headers.append((b"cookie", cookie.encode()))
    headers.extend(extra_headers or [])
    scope = {
        "type": "http", "http_version": "1.1", "method": "GET", "scheme": scheme,
        "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 12345), "server": ("testserver", 443),
        "asgi": {"version": "3.0", "spec_version": "2.3"},
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=15)
    return sent


def start_and_body(sent: list[dict]) -> tuple[dict, dict[str, str], bytes]:
    start = next(m for m in sent if m["type"] == "http.response.start")
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    if headers.get("content-encoding") == "gzip":
        body = gzip.decompress(body)
    return start, headers, body


def test_client_disconnect_before_first_chunk_is_not_an_error(site):
    async def scenario():
        gate = asyncio.Event()
        add_test_routes(site["app"], gate)
        # The client goes away while the stream still waits for its first chunk:
        # the app must end quietly (nobody is left to answer), not raise
        # RuntimeError("No response returned.").
        sent = await drive(site["app"], "/api/test-stream", cookie=site["cookie"], disconnect=True)
        assert sent == []

    asyncio.run(scenario())


def test_streaming_response_still_carries_the_security_headers(site):
    async def scenario():
        gate = asyncio.Event()
        gate.set()
        add_test_routes(site["app"], gate)
        sent = await drive(site["app"], "/api/test-stream", cookie=site["cookie"])
        start, headers, body = start_and_body(sent)
        assert start["status"] == 200 and body == b"chunk-1"
        assert "script-src 'self'" in headers["content-security-policy"]
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
        assert headers["strict-transport-security"] == "max-age=31536000"
        assert headers["cache-control"] == "no-store"

    asyncio.run(scenario())


def test_a_real_downstream_error_is_not_masked(site):
    async def scenario():
        gate = asyncio.Event()
        add_test_routes(site["app"], gate)
        with pytest.raises(RuntimeError, match="boom-that-must-not-be-masked"):
            await drive(site["app"], "/api/test-boom", cookie=site["cookie"])

    asyncio.run(scenario())


def test_cancelling_a_slow_request_stays_a_cancellation(site):
    async def scenario():
        gate = asyncio.Event()
        entered = asyncio.Event()
        add_test_routes(site["app"], gate, entered)
        task = asyncio.ensure_future(
            drive(site["app"], "/api/test-slow", cookie=site["cookie"]))
        await asyncio.wait_for(entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())


def test_api_answers_carry_headers_and_the_session_gate_still_holds(site):
    client = site["client"]
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.headers["x-frame-options"] == "DENY"
    assert health.headers["cache-control"] == "no-store"
    assert health.headers["strict-transport-security"] == "max-age=31536000"

    anonymous = TestClient(site["app"], base_url="https://testserver")
    refused = anonymous.get("/api/workers")
    assert refused.status_code == 401 and refused.json() == {"error": "cần đăng nhập"}
    assert refused.headers["cache-control"] == "no-store"

    missing = client.get("/api/nothing")
    assert missing.status_code == 404
    assert "content-security-policy" in missing.headers


def test_hsts_follows_the_forwarded_proto(site):
    async def scenario():
        gate = asyncio.Event()
        gate.set()
        add_test_routes(site["app"], gate)
        plain = await drive(site["app"], "/api/test-stream", cookie=site["cookie"], scheme="http")
        _start, headers, _body = start_and_body(plain)
        assert "strict-transport-security" not in headers
        forwarded = await drive(site["app"], "/api/test-stream", cookie=site["cookie"], scheme="http",
                                extra_headers=[(b"x-forwarded-proto", b"https")])
        _start, headers, _body = start_and_body(forwarded)
        assert headers["strict-transport-security"] == "max-age=31536000"

    asyncio.run(scenario())
