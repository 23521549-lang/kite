"""API lane A10 (Pha 4, vòng 3): hợp đồng xuyên suốt toàn bộ API web.

Khóa ở tầng app thật (TestClient/ASGI trên ``create_app``), xây trên nền A1
(405 catch-all) + S1 (quét CSRF, L5 GET có tác dụng phụ nhẹ đã biết):

- method sai → 405 kèm ``Allow`` ĐẦY ĐỦ (hợp mọi route-method cùng đường)
  trên mọi route; route không tồn tại → 404 sạch mọi method (không 405 giả
  do catch-all GET khớp một phần); HTTP lên đường WebSocket → 404.
- JSON hỏng → 400 (cả route thủ công lẫn route pydantic ``json_invalid``),
  không lộ stack/chữ codec; JSON hợp lệ sai hình → 400/422 theo họ route;
  lồng sâu không 500. Content-Type: route thủ công đọc body theo nội dung
  (CT chỉ là gợi ý), route pydantic đòi CT JSON (422 khi sai) — không 500.
- Body quá lớn → 413 theo tầng giới hạn đăng ký (JSON thường 2 MB; upload
  một file + sửa nội dung kiến thức + proxy OpenCode 55 MB; upload nhiều
  file cây kiến thức 220 MB), handler không bị gọi, không đọc vô hạn.
- Envelope lỗi nhất quán: JSON khóa ``error`` tiếng Việt (422 kèm ``detail``
  cấu trúc), không đường dẫn tuyệt đối của máy chủ, không stack; 500 trên
  /api/ cũng là envelope JSON cố định.
- WS: 4401 chưa đăng nhập (accept rồi đóng, trình duyệt thật thấy mã),
  4403 phiên drift ở socket ghi (browser), 4502 gateway không trả lời,
  4503 gateway trả lời nhưng màn hình chưa sẵn sàng, 4404 đường WS không
  tồn tại (phiên hợp lệ); socket sự kiện là kênh đọc nên drift vẫn xem được.
- Quét toàn bộ route GET: không ghi dữ liệu ngoài danh sách ngoại lệ đã
  biết (gương trình duyệt L5, dựng file chat legacy L5, audit khi lộ khóa
  sidecar, ghi mẫu sức khỏe monitor có cắt tỉa, file khóa/khởi tạo lần đầu).

Ngưỡng đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò; mã đúng hợp đồng.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import socket
import sqlite3
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")
pytest.importorskip("httpx")

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from poc.kaggle_worker.web import bench_store as bs  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_security_s1_auth import S1Ops  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, signed_in  # noqa: E402

ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _dead_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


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
    ops, gateway = S1Ops(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], events_every=0.05,
                     chat_dir=tmp_path / "kite-chat")
    ctx.opencode_locator = lambda: (f"http://127.0.0.1:{_dead_port()}", None)
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path, "config": config_path}


def _walk(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif getattr(route, "original_router", None) is not None:
            yield from _walk(route.original_router.routes)


def _api_routes(app):
    return [r for r in _walk(app.routes) if r.path.startswith("/api/") and r.path != "/{path:path}"]


def _fill(route, fills: dict | None = None) -> str:
    path = route.path
    for param in route.dependant.path_params:
        name = param.name
        if fills and name in fills:
            value = fills[name]
        elif name == "path" or param.field_info.annotation is not None and str(
                param.field_info.annotation) == "<class 'int'>":
            value = "session" if name == "path" else "1"
        else:
            annotation = param.field_info.annotation
            value = "1" if annotation is int else "x"
        path = path.replace("{" + name + ":path}", value).replace("{" + name + "}", value)
    return path


def _union_methods(app, filled_path: str) -> set[str]:
    union: set[str] = set()
    for route in _api_routes(app):
        if route.path_regex.match(filled_path):
            union |= set(route.methods)
    return union


async def _async_login(ac: AsyncClient) -> dict:
    code = sec.totp_code(SECRET, int(NOW // 30))
    response = await ac.post("/api/auth/login",
                             json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _assert_error_envelope(response, *, tmp: Path | None = None):
    assert response.headers.get("content-type", "").startswith("application/json"), response.headers
    body = response.json()
    assert isinstance(body.get("error"), str) and body["error"].strip(), body
    assert "Traceback" not in response.text
    if tmp is not None:
        assert str(tmp) not in response.text, response.text[:300]
    return body


# ============================================================ method / 404
def test_a10_wrong_method_every_route_405_with_full_allow(site):
    """Mọi đường API thật × mọi method sai → 405, Allow = hợp đầy đủ các
    method của mọi route khớp đường đó, thân lỗi tiếng Việt một khóa."""
    app = site["client"].app
    filled: dict[str, set[str]] = {}
    for route in _api_routes(app):
        path = _fill(route)
        filled[path] = _union_methods(app, path)
    cases = [(path, method, union) for path, union in sorted(filled.items())
             for method in ALL_METHODS if method not in union]
    assert len(filled) > 150, len(filled)
    assert len(cases) > 400, len(cases)

    async def run():
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="https://testserver",
                               follow_redirects=False, timeout=60.0) as ac:
            headers = await _async_login(ac)
            semaphore = asyncio.Semaphore(24)

            async def one(path, method, union):
                async with semaphore:
                    response = await ac.request(
                        method, path, headers=headers,
                        json={} if method in ("POST", "PUT", "PATCH") else None)
                    return path, method, union, response

            results = await asyncio.gather(*(one(p, m, u) for p, m, u in cases))
            failures = []
            for path, method, union, response in results:
                allow = {a.strip() for a in response.headers.get("allow", "").split(",") if a.strip()}
                if response.status_code != 405 or allow != union:
                    failures.append((method, path, response.status_code,
                                     sorted(allow), sorted(union), response.text[:100]))
                    continue
                if method != "HEAD":
                    body = response.json()
                    if body != {"error": "phương thức không được phép"}:
                        failures.append((method, path, "body", body))
            return failures

    failures = asyncio.run(run())
    assert failures == [], failures[:20]


def test_a10_nonexistent_api_route_404_every_method(site):
    headers = signed_in(site)
    client = site["client"]
    for path in ("/api/khong-co-route-nay-xyz", "/api/workers/khong-co/sub",
                 "/api/chat/sessions/x/khong-co"):
        for method in ALL_METHODS:
            response = client.request(method, path, headers=headers,
                                      json={} if method in ("POST", "PUT", "PATCH") else None)
            assert response.status_code == 404, (method, path, response.text)
            if method != "HEAD":
                assert response.json() == {"error": "không có API này"}, (method, path)
    # Chưa đăng nhập: cổng phiên trả 401 trước, không lộ đường có tồn tại hay không.
    stranger = TestClient(client.app, base_url="https://testserver", raise_server_exceptions=False)
    for method in ALL_METHODS:
        response = stranger.request(method, "/api/khong-co-route-nay-xyz",
                                    json={} if method in ("POST", "PUT", "PATCH") else None)
        assert response.status_code == 401, (method, response.text)
    # Đường miễn cổng phiên vẫn 405 đúng khi sai method.
    assert stranger.get("/api/auth/login").status_code == 405
    assert stranger.post("/api/health", json={}).status_code == 405


def test_a10_http_on_websocket_paths_is_404(site):
    headers = signed_in(site)
    client = site["client"]
    for path in ("/api/ws", "/api/browser/ws"):
        for method in ("GET", "POST", "DELETE"):
            response = client.request(method, path, headers=headers,
                                      json={} if method == "POST" else None)
            assert response.status_code == 404, (method, path, response.text)
            assert response.json() == {"error": "không có API này"}


def test_a10_trailing_slash_and_case_are_clean(site):
    headers = signed_in(site)
    client = site["client"]
    for method, path in (("GET", "/api/workers/"), ("POST", "/api/workers/"),
                         ("GET", "/api/health/"), ("GET", "/api//workers")):
        response = client.request(method, path, headers=headers,
                                  json={} if method == "POST" else None)
        assert response.status_code == 404, (method, path, response.text)
        assert response.json() == {"error": "không có API này"}
    # Hoa/thường: không tới handler API (trả vỏ SPA), không lộ dữ liệu API.
    response = client.get("/API/workers", headers=headers)
    assert response.status_code == 200
    assert "kaggle-han" not in response.text


# ============================================================ JSON / CT
MANUAL_JSON_ROUTES = [
    ("POST", "/api/workers"), ("POST", "/api/browser/open"),
    ("PATCH", "/api/workers/kaggle-han"), ("POST", "/api/chat/plans"),
    ("POST", "/api/schedules"), ("POST", "/api/providers/test"),
    ("PUT", "/api/knowledge-tree/files/x.md"), ("PUT", "/api/settings/limits"),
]


def test_a10_broken_json_manual_routes_400_vietnamese(site):
    headers = signed_in(site)
    client = site["client"]
    for method, path in MANUAL_JSON_ROUTES:
        for label, content in (("broken", b"{khong phai json"), ("empty", b""),
                               ("badutf8", b'{"a": "\xff\xfe"}'), ("trailing", b'{"a": 1} rac')):
            if path == "/api/browser/open" and label == "empty":
                continue  # body rỗng = mở kaggle.com (hợp đồng A1, kiểm riêng dưới)
            response = client.request(method, path,
                                      headers={**headers, "Content-Type": "application/json"},
                                      content=content)
            assert response.status_code == 400, (method, path, label, response.text)
            body = _assert_error_envelope(response, tmp=site["path"])
            assert "Expecting" not in body["error"] and "codec" not in body["error"]
        for label, content in (("array", b"[1,2]"), ("string", b'"hello"'),
                               ("null", b"null"), ("number", b"42")):
            response = client.request(method, path,
                                      headers={**headers, "Content-Type": "application/json"},
                                      content=content)
            assert response.status_code == 400, (method, path, label, response.text)
            _assert_error_envelope(response, tmp=site["path"])
    # browser/open body rỗng là hợp đồng A1 (mở kaggle.com), không phải lỗi.
    opened = client.post("/api/browser/open",
                         headers={**headers, "Content-Type": "application/json"}, content=b"")
    assert opened.status_code == 200, opened.text


def test_a10_broken_json_pydantic_routes_400_with_detail(site):
    headers = signed_in(site)
    client = site["client"]
    for method, path in (("POST", "/api/tasks"), ("POST", "/api/chat/sessions"),
                         ("POST", "/api/bench/sets/kite/run"), ("POST", "/api/environments")):
        broken = client.request(method, path,
                                headers={**headers, "Content-Type": "application/json"},
                                content=b"{hong")
        assert broken.status_code == 400, (method, path, broken.text)
        body = _assert_error_envelope(broken, tmp=site["path"])
        assert body["error"] == "nội dung gửi lên không phải JSON hợp lệ"
        assert any(d.get("type") == "json_invalid" for d in body["detail"]), body
        assert "{hong" not in broken.text  # không vọng lại input
        badutf8 = client.request(method, path,
                                 headers={**headers, "Content-Type": "application/json"},
                                 content=b'{"a": "\xff\xfe"}')
        assert badutf8.status_code == 400, (method, path, badutf8.text)
        assert "There was an error parsing" not in badutf8.text
        _assert_error_envelope(badutf8, tmp=site["path"])
        # JSON hợp lệ nhưng sai hình/sai trường: vẫn 422, có tóm tắt tiếng Việt + detail.
        wrong_shape = client.request(method, path, headers=headers, json=[1, 2])
        assert wrong_shape.status_code == 422, (method, path, wrong_shape.text)
        body = _assert_error_envelope(wrong_shape, tmp=site["path"])
        assert body["error"] == "dữ liệu gửi lên không hợp lệ"
        assert isinstance(body["detail"], list) and body["detail"]
    # Login (chưa phiên) cũng theo cùng hợp đồng.
    stranger = TestClient(client.app, base_url="https://testserver", raise_server_exceptions=False)
    broken = stranger.post("/api/auth/login", headers={"Content-Type": "application/json"},
                           content=b"{hong")
    assert broken.status_code == 400, broken.text
    assert broken.json()["error"] == "nội dung gửi lên không phải JSON hợp lệ"


def test_a10_deep_nested_json_never_500(site):
    headers = signed_in(site)
    client = site["client"]
    deep = b'{"a":' * 20000 + b"1" + b"}" * 20000
    for method, path in (("POST", "/api/workers"), ("POST", "/api/tasks"),
                         ("POST", "/api/browser/open")):
        response = client.request(method, path,
                                  headers={**headers, "Content-Type": "application/json"},
                                  content=deep)
        assert response.status_code in (400, 422), (method, path, response.status_code, response.text[:200])
        _assert_error_envelope(response, tmp=site["path"])


def test_a10_content_type_contract(site):
    headers = signed_in(site)
    client = site["client"]
    # Route thủ công: body JSON hợp lệ được đọc theo nội dung, CT lạ/thiếu
    # không làm hỏng (cổng CSRF bằng header riêng vẫn giữ nguyên).
    for label, ct in (("text", "text/plain"), ("octet", "application/octet-stream"),
                      ("form", "application/x-www-form-urlencoded"),
                      ("vnd", "application/vnd.kite+json"), ("empty", "")):
        response = client.post("/api/browser/open", headers={**headers, "Content-Type": ct},
                               content=b'{"url": ""}')
        assert response.status_code == 200, (label, response.text)
    no_ct = client.post("/api/browser/open", headers=headers, content=b'{"url": ""}')
    assert no_ct.status_code == 200, no_ct.text
    # CT lạ + JSON hỏng: vẫn 400 sạch.
    bad = client.post("/api/browser/open", headers={**headers, "Content-Type": "text/plain"},
                      content=b"{hong")
    assert bad.status_code == 400, bad.text
    # Route pydantic: CT không phải JSON → 422 (không parse nhầm), charset lạ
    # nhưng byte UTF-8 hợp lệ → vẫn parse được.
    text_ct = client.post("/api/tasks", headers={**headers, "Content-Type": "text/plain"},
                          content=b'{"repo": "x", "goal": "y"}')
    assert text_ct.status_code == 422, text_ct.text
    latin = client.post("/api/tasks",
                        headers={**headers, "Content-Type": "application/json; charset=iso-8859-1"},
                        content='{"repo": "x", "goal": "sửa lỗi"}'.encode("utf-8"))
    assert latin.status_code != 422 or "json_invalid" not in latin.text, latin.text
    assert latin.status_code < 500, latin.text
    # Route multipart nhận CT JSON → 422 thiếu file, không 500.
    upload = client.post("/api/knowledge", headers={**headers, "Content-Type": "application/json"},
                         content=b'{"x": 1}')
    assert upload.status_code == 422, upload.text
    _assert_error_envelope(upload, tmp=site["path"])


# ============================================================ body lớn
def test_a10_body_too_large_default_tier_413(site):
    headers = signed_in(site)
    client = site["client"]
    gateway_before = len(site["gateway"].calls)
    big = json.dumps({"url": "https://www.kaggle.com/" + "a" * (3 * 1024 * 1024)}).encode()
    response = client.post("/api/browser/open",
                           headers={**headers, "Content-Type": "application/json"}, content=big)
    assert response.status_code == 413, response.text[:200]
    body = _assert_error_envelope(response, tmp=site["path"])
    assert "2 MB" in body["error"]
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("cache-control") == "no-store"
    assert len(site["gateway"].calls) == gateway_before  # handler không bị gọi
    # Body dưới trần vẫn qua cổng tới handler (handler tự trả 400 url quá
    # dài — bằng chứng body tới nơi, không bị 413 chặn).
    small = client.post("/api/browser/open", headers=headers,
                        json={"url": "https://www.kaggle.com/" + "a" * (1024 * 1024)})
    assert small.status_code == 400 and "url quá dài" in small.text, small.text[:200]
    # Chưa đăng nhập: 401 của cổng phiên đứng trước giới hạn body.
    stranger = TestClient(client.app, base_url="https://testserver", raise_server_exceptions=False)
    anon = stranger.post("/api/browser/open", headers={"Content-Type": "application/json"},
                         content=big)
    assert anon.status_code == 401, anon.text


def test_a10_body_limit_chunked_streaming_413(site):
    """Không có Content-Length (chunked): bộ đếm luồng vẫn chặn ở trần."""
    app = site["client"].app

    async def run():
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="https://testserver",
                               timeout=60.0) as ac:
            headers = await _async_login(ac)

            async def chunks():
                yield b'{"url": "https://www.kaggle.com/'
                for _ in range(40):
                    yield b"a" * (100 * 1024)
                yield b'"}'

            response = await ac.post("/api/browser/open",
                                     headers={**headers, "Content-Type": "application/json"},
                                     content=chunks())
            return response

    response = asyncio.run(run())
    assert response.status_code == 413, response.text[:200]
    assert "2 MB" in response.json()["error"]


def test_a10_body_limit_upload_tiers(site):
    headers = signed_in(site)
    client = site["client"]
    # Trong tầng 55 MB: trần handler 20 MB của knowledge tự trả 413 đúng chữ của nó.
    knowledge = client.post("/api/knowledge", headers=headers,
                            files={"file": ("big.md", b"a" * (25 * 1024 * 1024))})
    assert knowledge.status_code == 413, knowledge.text[:200]
    assert "20 MB" in knowledge.json()["error"]
    # Bench: 51 MB → trần handler 50 MB; 56 MB → trần middleware 55 MB chặn trước.
    bench51 = client.post("/api/bench/sets", headers=headers,
                          files={"file": ("b.zip", b"a" * (51 * 1024 * 1024))})
    assert bench51.status_code == 413 and "50 MB" in bench51.json()["error"], bench51.text[:200]
    bench56 = client.post("/api/bench/sets", headers=headers,
                          files={"file": ("b.zip", b"a" * (56 * 1024 * 1024))})
    assert bench56.status_code == 413 and "55 MB" in bench56.json()["error"], bench56.text[:200]
    # Sửa nội dung kiến thức (tầng lớn): 3 MB không bị 413 của tầng mặc định.
    put = client.put("/api/knowledge-tree/files/x.md", headers=headers,
                     json={"content": "a" * (3 * 1024 * 1024)})
    assert put.status_code != 413 and put.status_code < 500, put.text[:200]
    # Proxy OpenCode (tầng lớn): 3 MB tới được handler proxy (502 OpenCode sập, không 413).
    proxy = client.post("/api/opencode/api/session/ses_a10test123/prompt", headers=headers,
                        json={"text": "a" * (3 * 1024 * 1024)})
    assert proxy.status_code == 502, proxy.text[:200]


# ============================================================ envelope
def test_a10_error_envelope_consistency(site):
    headers = signed_in(site)
    client = site["client"]
    tmp = site["path"]
    cases = [
        (client.get("/api/tasks/missing"), 400),
        (client.get("/api/chat/sessions/khong-co/messages"), 404),
        (client.get("/api/khong-co"), 404),
        (client.post("/api/browser/open", json={}), 403),          # thiếu CSRF
        (client.post("/api/workers", headers=headers,
                     json={"type": "openai", "id": "kaggle-han", "models": ["m"]}), 409),
        (client.post("/api/tasks", headers=headers, json={"goal": 1}), 422),
    ]
    site["gateway"].down = True
    cases.append((client.get("/api/browser/status"), 502))
    site["gateway"].down = False
    for response, expected in cases:
        assert response.status_code == expected, (expected, response.text[:200])
        _assert_error_envelope(response, tmp=tmp)
    stranger = TestClient(client.app, base_url="https://testserver", raise_server_exceptions=False)
    _assert_error_envelope(stranger.get("/api/workers"), tmp=tmp)


def test_a10_unhandled_500_is_json_envelope_without_leak(site):
    headers = signed_in(site)
    app = site["client"].app

    @app.get("/api/a10-boom")
    async def boom():
        raise RuntimeError(f"boom-a10 {site['path']}/secrets/web_key sk-a10-secret")

    routes = app.router.routes
    mine = routes[-1:]
    del routes[-1:]
    routes[:0] = mine  # trước catch-all SPA, như add_probe_routes của S5

    response = site["client"].get("/api/a10-boom", headers=headers)
    assert response.status_code == 500, response.text
    assert response.json() == {"error": "lỗi máy chủ nội bộ"}
    assert "boom-a10" not in response.text and "sk-a10-secret" not in response.text
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("cache-control") == "no-store"


def test_a10_config_error_vietnamese_prefix_and_scrub(site):
    headers = signed_in(site)
    client = site["client"]
    response = client.post("/api/workers", headers=headers,
                           json={"type": "openai", "id": "a10-cfg", "models": ["x" * 5000],
                                 "base_url": "https://api.example.test/v1"})
    assert response.status_code == 400, response.text
    body = _assert_error_envelope(response, tmp=site["path"])
    assert body["error"].startswith("cấu hình không hợp lệ"), body
    assert "malformed" in body["error"]  # chi tiết trường vẫn giữ để sửa


# ============================================================ WebSocket
def _cookie_header(site) -> dict:
    token = site["client"].cookies.get("__Host-kite")
    assert token
    return {"origin": "https://testserver", "cookie": f"__Host-kite={token}"}


def test_a10_ws_events_close_codes(site):
    client = site["client"]
    # Chưa đăng nhập: accept rồi đóng 4401 (vào được context = đã accept;
    # đóng trước accept sẽ ném ngay ở websocket_connect như 1006 phía trình duyệt).
    with client.websocket_connect("/api/ws", headers={"origin": "https://testserver"}) as ws:
        with pytest.raises(WebSocketDisconnect) as caught:
            ws.receive_text()
    assert caught.value.code == 4401
    # Origin lạ: cùng 4401.
    signed_in(site)
    bad_origin = {**_cookie_header(site), "origin": "https://evil.example"}
    with client.websocket_connect("/api/ws", headers=bad_origin) as ws:
        with pytest.raises(WebSocketDisconnect) as caught:
            ws.receive_text()
    assert caught.value.code == 4401
    # Đăng nhập đúng: nhận khung trạng thái (thư mục journal chưa có vẫn sống).
    with client.websocket_connect("/api/ws", headers=_cookie_header(site)) as ws:
        first = ws.receive_json()
        assert first["t"] == "status" and first["gateway_up"] is True
    # Phiên drift (UA khác): socket sự kiện là kênh đọc → vẫn xem được như GET.
    drift = {**_cookie_header(site), "user-agent": "TrinhDuyetKhac/9.9"}
    with client.websocket_connect("/api/ws", headers=drift) as ws:
        assert ws.receive_json()["t"] == "status"


def test_a10_ws_unknown_path_and_browser_codes(site):
    client = site["client"]
    # Đường WS không tồn tại: chưa phiên → 4401; có phiên → 4404 (accept rồi đóng).
    with client.websocket_connect("/api/ws-khong-co", headers={"origin": "https://testserver"}) as ws:
        with pytest.raises(WebSocketDisconnect) as caught:
            ws.receive_text()
    assert caught.value.code == 4401
    signed_in(site)
    for path in ("/api/ws-khong-co", "/api/workers", "/khong-co"):
        with client.websocket_connect(path, headers=_cookie_header(site)) as ws:
            with pytest.raises(WebSocketDisconnect) as caught:
                ws.receive_text()
        assert caught.value.code == 4404, path
    # Socket màn hình: drift → 4403; gateway sập → 4502; token lạ → 4503.
    drift = {**_cookie_header(site), "user-agent": "TrinhDuyetKhac/9.9"}
    with client.websocket_connect("/api/browser/ws", headers=drift) as ws:
        with pytest.raises(WebSocketDisconnect) as caught:
            ws.receive_text()
    assert caught.value.code == 4403
    site["gateway"].down = True
    with client.websocket_connect("/api/browser/ws", headers=_cookie_header(site)) as ws:
        with pytest.raises(WebSocketDisconnect) as caught:
            ws.receive_text()
    assert caught.value.code == 4502
    site["gateway"].down = False
    original = site["gateway"].__call__

    async def garbled(method, path, body):
        if path == "/kite/browser/token":
            return {"khong-phai-token": True}
        return await original(method, path, body)

    site["gateway"].__call__ = garbled  # type: ignore[method-assign]
    try:
        with client.websocket_connect("/api/browser/ws", headers=_cookie_header(site)) as ws:
            with pytest.raises(WebSocketDisconnect) as caught:
                ws.receive_text()
        assert caught.value.code == 4503
    finally:
        site["gateway"].__call__ = original  # type: ignore[method-assign]


# ============================================================ GET sweep
def _snapshot(site):
    tmp = site["path"]
    files = {}
    for path in sorted(tmp.rglob("*")):
        if path.is_file():
            rel = str(path.relative_to(tmp))
            if rel.endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", "-wal", "-shm")):
                continue
            files[rel] = (hashlib.sha256(path.read_bytes()).hexdigest()[:12],
                          path.stat().st_mtime_ns)
    dbs = {}
    for db_path in sorted(tmp.rglob("*.sqlite3")):
        rel = str(db_path.relative_to(tmp))
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            tables = {}
            for (tname,) in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"):
                rows = con.execute(f'SELECT * FROM "{tname}"').fetchall()
                tables[tname] = sorted(repr(r) for r in rows)
            dbs[rel] = tables
        finally:
            con.close()
    return {"files": files, "dbs": dbs, "ops": list(site["ops"].calls),
            "gw": list(site["gateway"].calls), "audit": site["store"].audit_rows()}


def _diff(before, after) -> list[str]:
    out = []
    bf, af = before["files"], after["files"]
    for rel in sorted(set(bf) | set(af)):
        if rel not in bf:
            out.append(f"file+ {rel}")
        elif rel not in af:
            out.append(f"file- {rel}")
        elif bf[rel][0] != af[rel][0]:
            out.append(f"file~ {rel}")
        elif bf[rel][1] != af[rel][1]:
            out.append(f"file-mtime {rel}")
    for db in sorted(set(before["dbs"]) | set(after["dbs"])):
        bt, at = before["dbs"].get(db, {}), after["dbs"].get(db, {})
        for table in sorted(set(bt) | set(at)):
            if bt.get(table) != at.get(table):
                out.append(f"db {db}:{table} {len(bt.get(table, []))}->{len(at.get(table, []))}")
    if len(after["ops"]) > len(before["ops"]):
        out.append(f"ops {after['ops'][len(before['ops']):]}")
    if len(after["gw"]) > len(before["gw"]):
        out.append(f"gw {after['gw'][len(before['gw']):]}")
    if len(after["audit"]) > len(before["audit"]):
        out.append(f"audit+ {len(after['audit']) - len(before['audit'])}")
    return out


def _unexpected_diffs(route_path: str, round_no: int, diffs: list[str]) -> list[str]:
    """Lọc diff theo danh sách ngoại lệ đã biết; trả phần KHÔNG giải thích được."""
    unexpected = []
    for diff in diffs:
        if diff.startswith("gw ["):
            # Lời gọi gateway đọc (GET) là đọc dữ liệu, không phải ghi.
            if "'GET'" in diff and "'POST'" not in diff and "'PUT'" not in diff \
                    and "'PATCH'" not in diff and "'DELETE'" not in diff:
                continue
        if route_path in ("/api/monitor-page", "/api/monitor/services") \
                and diff.startswith("db monitor/monitor.sqlite3:"):
            continue  # ghi mẫu sức khỏe có cắt tỉa (thiết kế monitor)
        if route_path == "/api/monitor" and round_no == 1 \
                and diff == "file+ monitor/alerts.json.lock":
            continue  # file khóa tạo lần đầu
        if route_path in ("/api/overview", "/api/workers") \
                and diff in ("file+ gateway_restart.json", "file~ gateway_restart.json"):
            continue  # quan sát trạng thái gateway → ghi file restart khi chuyển trạng thái/khởi tạo
        if route_path == "/api/workers/muse/sidecar/key" and diff.startswith("audit+ 1") \
                or route_path == "/api/workers/muse/sidecar/key" \
                and diff.startswith("db web.sqlite3:audit_log"):
            continue  # audit khi lộ khóa sidecar (đọc nhạy cảm có ghi vết)
        if route_path == "/api/chat/info" and round_no == 1 \
                and diff.startswith(("file+ kite-chat/", "file~ kite-chat/")):
            continue  # L5: dựng file chat legacy khi thiếu
        if route_path in ("/api/browser/status", "/api/browser/state") \
                and ("browser" in diff and diff.startswith(("file+", "file~", "file-mtime"))):
            continue  # L5: đồng bộ gương trạng thái trình duyệt
        unexpected.append(diff)
    return unexpected


def test_a10_get_sweep_no_side_effects_beyond_known(site):
    app = site["client"].app

    async def run():
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="https://testserver",
                               follow_redirects=False, timeout=60.0) as ac:
            headers = await _async_login(ac)
            # ---- gieo thực thể để GET chạm đường thành công ----
            created = await ac.post("/api/workers", headers=headers,
                                    json={"type": "openai", "id": "a10-seed", "models": ["m1"],
                                          "base_url": "https://api.example.test/v1",
                                          "api_key": "sk-a10-seed"})
            assert created.status_code == 200, created.text
            plan = await ac.post("/api/chat/plans", headers=headers,
                                 json={"name": "seed-plan.md", "content": "# Ke hoach\n"})
            assert plan.status_code == 201, plan.text
            schedule = await ac.post("/api/schedules", headers=headers,
                                     json={"plan_path": "seed-plan.md", "kind": "daily",
                                           "run_at": "09:00"})
            assert schedule.status_code in (200, 201), schedule.text
            sched_id = str(schedule.json().get("id", "x"))
            upload = await ac.post("/api/knowledge-tree/upload", headers=headers,
                                   files=[("files", ("seed-doc.md", b"# Tai lieu\n\nNoi dung.\n"))])
            assert upload.status_code == 201, upload.text
            tree_files = upload.json()["results"][0].get("files") or []
            rel = tree_files[0] if tree_files else "x.md"
            session = await ac.post("/api/chat/sessions", headers=headers,
                                    json={"kind": "chat"})
            assert session.status_code in (200, 201), session.text
            sess_id = session.json().get("id", "x")
            # bench set gieo qua store như A2.
            state = site["ctx"].state_dir
            task_dir = state / "bench-tasks" / "a10-task-1"
            (task_dir / "files").mkdir(parents=True, exist_ok=True)
            (task_dir / "files" / "note.txt").write_text("du kien\n", encoding="utf-8")
            (task_dir / "task.yaml").write_text(yaml.safe_dump(
                {"id": "a10-task-1", "goal": "Tra loi.", "kind": "scenario", "language": "vi",
                 "difficulty": "easy", "timeouts": {"agent": 600, "test": 300}, "environment": {},
                 "scenario": {"prompt": "?", "expect": []}, "bench_set": "a10-set",
                 "axis": "Coding"}, allow_unicode=True), encoding="utf-8")
            bstore = bs.BenchStore(state / "bench-store.sqlite3")
            try:
                bstore.add_set("Bo A10", "external", 1, source="", added_at="2026-12-03",
                               set_id="a10-set")
                bstore.set_set_detail("a10-set", format="json", origin_type="file", origin_url="",
                                      origin_filename="bo.json", status="ready", note="",
                                      task_ids=["a10-task-1"], skipped=[],
                                      created_at="2026-12-03 10:00")
            finally:
                bstore.close()

            fills = {"task_id": "chat-1", "worker_id": "kaggle-han", "set_id": "a10-set",
                     "env_id": "default", "environment_id": "default",
                     "kite_session_id": sess_id, "session_id": sess_id,
                     "name": "seed-plan.md", "date": "2026-12-03", "rel": rel,
                     "schedule_id": sched_id, "path": "session", "id": "x"}

            get_routes = [r for r in _api_routes(app) if "GET" in r.methods]
            assert len(get_routes) >= 90, len(get_routes)
            failures = []
            for route in get_routes:
                path = _fill(route, fills)
                query = {p.name: "x" for p in route.dependant.query_params
                         if p.field_info.is_required()}
                for round_no in (1, 2):
                    before = _snapshot(site)
                    try:
                        async with ac.stream("GET", path, params=query) as response:
                            status = response.status_code
                            try:
                                async with asyncio.timeout(4):
                                    async for _chunk in response.aiter_bytes():
                                        break
                            except (TimeoutError, asyncio.TimeoutError):
                                status = f"{status}+stream"
                    except Exception as exc:  # noqa: BLE001
                        status = f"EXC {type(exc).__name__}: {str(exc)[:80]}"
                    diffs = _diff(before, _snapshot(site))
                    unexpected = _unexpected_diffs(route.path, round_no, diffs)
                    if unexpected:
                        failures.append((route.path, path, round_no, status, unexpected))
                    if isinstance(status, int) and status >= 500:
                        failures.append((route.path, path, round_no, status, ["500"]))
            return failures

    failures = asyncio.run(run())
    assert failures == [], failures[:20]


def test_a10_browser_state_mirror_is_the_known_l5_write(site):
    headers = signed_in(site)
    client = site["client"]
    # GET /api/browser/status là passthrough thuần: không ghi gương.
    site["gateway"]._browser_open_page("https://www.kaggle.com/code/hanle/kite-worker/edit")
    before = _snapshot(site)
    response = client.get("/api/browser/status", headers=headers)
    assert response.status_code == 200 and response.json()["open"] is True, response.text
    diffs = [d for d in _diff(before, _snapshot(site)) if not d.startswith("gw [")]
    assert diffs == [], diffs
    # GET /api/browser/state đồng bộ trạng thái gateway vào gương (L5):
    # gateway đổi phía nó → file gương đổi theo đúng một lần nội dung.
    before = _snapshot(site)
    state = client.get("/api/browser/state", headers=headers)
    assert state.status_code == 200, state.text
    assert state.json()["status"] != "stopped", state.text
    diffs = [d for d in _diff(before, _snapshot(site)) if not d.startswith("gw [")]
    assert diffs and all("browser/browser_state" in d for d in diffs), diffs
    # Lần hai (trạng thái không đổi): nội dung gương đứng yên (chỉ mtime xoay .bak).
    before = _snapshot(site)
    assert client.get("/api/browser/state", headers=headers).status_code == 200
    diffs = [d for d in _diff(before, _snapshot(site))
             if not d.startswith("gw [") and not d.startswith("file-mtime")]
    assert diffs == [], diffs
