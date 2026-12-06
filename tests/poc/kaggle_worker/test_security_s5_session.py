"""Security S5 (vòng 3, Pha 4): phiên web + mã D2 Áp/Commit + tiêu đề bảo mật.

Tấn công thật ở tầng app (TestClient/ASGI + ops thật trên repo git tạm):
cookie __Host-kite ở mọi đường set/xóa, bảng security headers theo từng mã trạng
thái (200/307/400/401-gate/401-login/403/404/405/409/422/429/500/502, gzip,
streaming, dist tĩnh, http/https/X-Forwarded-Proto), drift fingerprint IP/UA
(kể cả phiên tạo không có User-Agent), hết hạn phiên idle/tuyệt đối, CSRF xoay
khi đăng nhập lại, re-auth cho hành động nhạy cảm, D2 dùng lại/sai patch/hết
hạn/song song trong 1 tiến trình (HTTP + thread), và quét audit/journal tìm
mã D2/mật khẩu/TOTP rò.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import threading

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")
pytest.importorskip("httpx")

from fastapi.responses import StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from poc.kaggle_worker import confirm  # noqa: E402
from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import CSP, GatewayDown, WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402

SECURITY_HEADERS = {
    "content-security-policy": CSP,
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}
HSTS = "max-age=31536000"


class S5Ops(FakeOps):
    async def experience_show(self, repo=""):
        return {"repo": repo, "proposals": []}


def build_site(tmp_path, *, secure_cookies=True, with_user=True, dist=None, web_codes=False):
    tmp_path.mkdir(parents=True, exist_ok=True)
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    if web_codes:
        raw["web"] = {"confirm_codes": True}
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    if with_user:
        store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = S5Ops(), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops, gateway=gateway,
                     clock=lambda: clock["now"], secure_cookies=secure_cookies,
                     events_every=0.05, dist=dist)
    app = create_app(ctx)
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    return {"client": client, "app": app, "ctx": ctx, "store": store, "ops": ops,
            "gateway": gateway, "clock": clock, "path": tmp_path, "config": config_path}


@pytest.fixture
def site(tmp_path):
    return build_site(tmp_path)


def code(site, offset=0):
    return sec.totp_code(SECRET, int(site["clock"]["now"] // 30) + offset)


def login(site, *, client=None, password=None, code_value=None, headers=None):
    client = client or site["client"]
    return client.post("/api/auth/login", headers=headers or {},
                       json={"username": "han", "password": PASSWORD if password is None else password,
                             "code": code(site) if code_value is None else code_value})


def signed_in(site, *, client=None):
    response = login(site, client=client)
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}, response


def fresh_client(site, base_url="https://testserver"):
    return TestClient(site["app"], base_url=base_url, raise_server_exceptions=False)


def cookie_pair(response) -> str:
    return response.headers["set-cookie"].split(";")[0]


def cookie_token(response) -> str:
    return cookie_pair(response).split("=", 1)[1]


def header_table(response) -> dict[str, str | None]:
    """The measured security-header row for one response (None = absent)."""
    row = {name: response.headers.get(name) for name in SECURITY_HEADERS}
    row["strict-transport-security"] = response.headers.get("strict-transport-security")
    row["cache-control"] = response.headers.get("cache-control")
    return row


def assert_full_headers(response, *, hsts=True, cache="no-store"):
    row = header_table(response)
    for name, expected in SECURITY_HEADERS.items():
        assert row[name] == expected, (name, row)
    assert row["strict-transport-security"] == (HSTS if hsts else None), row
    if cache is not None:
        assert row["cache-control"] == cache, row
    return row


def add_probe_routes(app):
    """Routes that reach the exception handlers / streaming / gzip paths."""

    @app.get("/api/test-boom")
    async def test_boom():
        raise RuntimeError("boom-s5")

    @app.get("/api/test-gwdown")
    async def test_gwdown():
        raise GatewayDown("gateway sập giả lập")

    @app.get("/api/test-value")
    async def test_value():
        raise ValueError("giá trị sai giả lập")

    @app.get("/api/test-big")
    async def test_big():
        return {"x": "y" * 5000}

    @app.get("/api/test-stream")
    async def test_stream():
        async def gen():
            yield b'{"ok":'
            yield b"true}"

        return StreamingResponse(gen(), media_type="application/json")

    routes = app.router.routes
    mine = routes[-5:]
    del routes[-5:]
    routes[:0] = mine


# ---------------------------------------------------------------- cookie paths
def parse_set_cookie(response) -> dict[str, str]:
    raw = response.headers["set-cookie"]
    parts = [part.strip() for part in raw.split(";")]
    attrs = {"name": parts[0].split("=", 1)[0], "value": parts[0].split("=", 1)[1]}
    for part in parts[1:]:
        if "=" in part:
            key, value = part.split("=", 1)
            attrs[key.lower()] = value
        else:
            attrs[part.lower()] = ""
    return attrs


def test_login_cookie_carries_every_host_attribute(site):
    response = login(site)
    assert response.status_code == 200, response.text
    attrs = parse_set_cookie(response)
    assert attrs["name"] == "__Host-kite"
    assert "secure" in attrs and "httponly" in attrs
    assert attrs["samesite"].lower() == "strict"
    assert attrs["path"] == "/" and attrs["max-age"] == "604800"
    assert "domain" not in attrs                       # __Host- forbids Domain
    assert len(attrs["value"]) >= 43                   # token_urlsafe(32)
    csrf = response.json()["csrf"]
    assert csrf != attrs["value"] and len(csrf) >= 43
    # Only the token's SHA-256 digest is stored; the raw token is nowhere in the DB file.
    row = site["store"].session(sec.digest(attrs["value"]))
    assert row is not None and row.csrf == csrf
    assert attrs["value"].encode() not in (site["path"] / "web.sqlite3").read_bytes()


def test_failed_login_and_other_routes_set_no_cookie(site):
    failed = login(site, password="<redacted>")
    assert failed.status_code == 401 and "set-cookie" not in failed.headers
    headers, _ = signed_in(site)
    client = site["client"]
    for response in (
        client.get("/api/auth/me"),
        client.get("/api/health"),
        client.get("/api/tasks"),
        client.get("/api/settings/security"),
        client.get("/"),
        client.post("/api/tasks/chat-1/pause", headers=headers),
        client.get("/api/khong-co-api-nay"),
    ):
        assert "set-cookie" not in response.headers, (response.status_code, response.headers.get("set-cookie"))


def test_logout_cookie_deletion_keeps_the_attributes(site):
    headers, signed = signed_in(site)
    out = site["client"].post("/api/auth/logout", headers=headers)
    assert out.status_code == 200
    attrs = parse_set_cookie(out)
    assert attrs["name"] == "__Host-kite" and attrs["value"] in ("", '""')   # Starlette quotes the empty value
    assert "secure" in attrs and "httponly" in attrs
    assert attrs["samesite"].lower() == "strict" and attrs["path"] == "/"
    assert attrs.get("max-age") == "0" or "expires" in attrs
    # The dropped session is gone server-side too.
    assert site["store"].session(sec.digest(cookie_token(signed))) is None
    assert site["client"].get("/api/auth/me").status_code == 401


def test_recovery_login_cookie_has_the_same_attributes(site):
    codes = sec.new_recovery_codes()
    user = site["store"].user_by_name("han")
    site["store"].replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    response = login(site, code_value=codes[0])
    assert response.status_code == 200, response.text
    attrs = parse_set_cookie(response)
    assert attrs["name"] == "__Host-kite" and "secure" in attrs and "httponly" in attrs
    assert attrs["samesite"].lower() == "strict" and attrs["path"] == "/"


def test_insecure_cookie_mode_is_loopback_only(tmp_path):
    from poc.kaggle_worker.cli import _refuse_insecure_cookies
    from poc.kaggle_worker.config import ConfigError

    with pytest.raises(ConfigError):
        _refuse_insecure_cookies("0.0.0.0", True)
    _refuse_insecure_cookies("127.0.0.1", True)        # loopback dev is the one allowed case
    _refuse_insecure_cookies("0.0.0.0", False)
    dev = build_site(tmp_path / "dev", secure_cookies=False)
    response = login(dev)
    assert response.status_code == 200, response.text
    attrs = parse_set_cookie(response)
    assert attrs["name"] == "kite_session" and "secure" not in attrs   # dev mode, loopback only
    assert "httponly" in attrs and attrs["samesite"].lower() == "strict" and attrs["path"] == "/"


# ---------------------------------------------------------------- security headers, per status
def test_headers_on_success_and_redirect_paths(site):
    headers, _ = signed_in(site)
    client = site["client"]
    assert_full_headers(client.get("/api/auth/me"))                       # 200 API
    assert_full_headers(client.get("/api/health"))                        # 200 public
    assert_full_headers(login(site, client=fresh_client(site)))           # 200 login (2nd session)
    page = client.get("/")                                                # 200 SPA/mini page
    assert page.status_code == 200
    assert_full_headers(page, cache=None)
    head = client.head("/")                                               # HEAD = GET không thân (A7/A10)
    assert head.status_code == 200 and head.content == b""
    assert_full_headers(head, cache=None)
    slashed = client.get("/api/auth/me/", follow_redirects=False)         # no slash redirect in this app
    assert slashed.status_code == 404                                     # the catch-all handler answers
    assert_full_headers(slashed)


def test_headers_on_handler_error_paths(site):
    headers, _ = signed_in(site)
    client = site["client"]
    add_probe_routes(site["app"])

    bad_task = client.post("/api/tasks/missing/cancel", headers=headers)  # KiteToolError -> 400
    assert bad_task.status_code == 400
    assert_full_headers(bad_task)

    value = client.get("/api/test-value")                                 # ValueError -> 400
    assert value.status_code == 400
    assert_full_headers(value)

    wrong_login = login(site, client=fresh_client(site), password="<redacted>")   # 401 in handler
    assert wrong_login.status_code == 401
    assert_full_headers(wrong_login)

    no_csrf = client.post("/api/tasks/chat-1/pause")                      # 403 CSRF
    assert no_csrf.status_code == 403
    assert_full_headers(no_csrf)

    cross = client.post("/api/tasks/chat-1/pause",
                        headers={**headers, "Origin": "https://evil.example"})   # 403 Origin
    assert cross.status_code == 403
    assert_full_headers(cross)

    unknown_api = client.get("/api/khong-co-api-nay")                     # 404 in handler
    assert unknown_api.status_code == 404
    assert_full_headers(unknown_api)

    wrong_method = client.get("/api/auth/login")                          # 405 via catch-all
    assert wrong_method.status_code == 405 and "POST" in wrong_method.headers["allow"]
    assert_full_headers(wrong_method)

    invalid = fresh_client(site).post("/api/auth/login", json={})         # 422 validation
    assert invalid.status_code == 422
    assert_full_headers(invalid)

    gwdown = client.get("/api/test-gwdown")                               # GatewayDown -> 502
    assert gwdown.status_code == 502
    assert_full_headers(gwdown)


def test_headers_on_409_and_429(tmp_path):
    empty = build_site(tmp_path / "empty", with_user=False)
    conflict = login(empty)                                               # no account yet -> 409
    assert conflict.status_code == 409
    assert_full_headers(conflict)

    site = build_site(tmp_path / "lock")
    for _ in range(5):
        assert login(site, password="<redacted>").status_code == 401
    locked = login(site)                                                  # correct but locked -> 429
    assert locked.status_code == 429
    assert_full_headers(locked)


def test_session_gate_401_carries_the_security_headers(site):
    """401 của session-gate mang đủ bộ security header như mọi phản hồi khác.

    Cổng phiên là lớp middleware ngoài cùng nên phản hồi 401 của nó không đi
    qua _SecurityHeadersMiddleware; cổng tự gắn đủ bộ header từ cùng một nguồn
    định nghĩa với middleware và handler 500 (không đảo thứ tự middleware,
    không đổi body 401). HSTS chỉ trên transport an toàn, khớp chính xác."""
    gate = fresh_client(site).get("/api/auth/me")             # chưa đăng nhập, https
    assert gate.status_code == 401
    assert gate.json() == {"error": "cần đăng nhập"}           # body không đổi
    assert_full_headers(gate)

    plain = fresh_client(site, base_url="http://testserver")
    gate_http = plain.get("/api/auth/me")                     # chưa đăng nhập, http thuần
    assert gate_http.status_code == 401
    assert_full_headers(gate_http, hsts=False)                # HSTS chỉ trên transport an toàn
    proxied = plain.get("/api/auth/me", headers={"X-Forwarded-Proto": "https"})
    assert proxied.status_code == 401
    assert_full_headers(proxied, hsts=True)                   # Caddy terminates TLS in front
    spoofed = plain.get("/api/auth/me", headers={"X-Forwarded-Proto": "https, http"})
    assert spoofed.status_code == 401
    assert_full_headers(spoofed, hsts=False)                  # khớp chính xác mới cấp HSTS

    # The same 401 produced inside a handler (wrong password) carries everything too:
    handler = login(site, client=fresh_client(site), password="<redacted>")
    assert handler.status_code == 401
    assert_full_headers(handler)

    # Phiên hết hạn (idle quá 12 giờ) cũng qua cổng: cùng 401, cùng đủ header.
    signed_in(site)
    site["clock"]["now"] += 12 * 3600 + 60
    expired = site["client"].get("/api/auth/me")
    assert expired.status_code == 401
    assert expired.json() == {"error": "cần đăng nhập"}
    assert_full_headers(expired)


def test_unhandled_500_carries_the_security_headers(site):
    """500 chưa bắt do ServerErrorMiddleware (ngoài mọi middleware người dùng)
    sinh ra: vòng 1 đo được thiếu toàn bộ security headers. Sửa tối thiểu ở
    S5: handler Exception gắn cùng bộ header (không đổi thứ tự middleware);
    body giữ nguyên text cố định, không lộ stack."""
    signed_in(site)
    add_probe_routes(site["app"])
    boom = site["client"].get("/api/test-boom")
    assert boom.status_code == 500
    assert boom.json() == {"error": "lỗi máy chủ nội bộ"}     # fixed body, no stack, no secret (A10: envelope JSON trên /api/)
    assert "boom-s5" not in boom.text
    assert_full_headers(boom)
    site["clock"]["now"] += 30
    plain = fresh_client(site, base_url="http://testserver")
    boom_http = plain.get("/api/test-boom", headers={"Cookie": f"__Host-kite={cookie_token(login(site, client=fresh_client(site)))}"})
    assert boom_http.status_code == 500
    assert_full_headers(boom_http, hsts=False)                # HSTS vẫn chỉ trên transport an toàn


def test_headers_survive_gzip_and_streaming(site):
    signed_in(site)
    add_probe_routes(site["app"])
    big = site["client"].get("/api/test-big", headers={"Accept-Encoding": "gzip"})
    assert big.status_code == 200 and big.headers.get("content-encoding") == "gzip"
    assert_full_headers(big)
    stream = site["client"].get("/api/test-stream")
    assert stream.status_code == 200 and stream.json() == {"ok": True}
    assert_full_headers(stream)


def test_headers_on_static_dist_and_missing_asset(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><title>Kite</title>" + "x" * 200)
    (dist / "assets" / "app-abc123.js").write_text("console.log(1);" + "y" * 3000)
    site = build_site(tmp_path / "site", dist=dist)
    client = site["client"]

    index = client.get("/")
    assert index.status_code == 200 and index.headers["cache-control"] == "no-cache"
    assert_full_headers(index, cache=None)

    asset = client.get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"})
    assert asset.status_code == 200
    assert asset.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert asset.headers.get("content-encoding") == "gzip"    # precompressed path
    assert_full_headers(asset, cache=None)

    missing = client.get("/assets/khong-co.js")
    assert missing.status_code == 404
    assert_full_headers(missing, cache=None)

    spa = client.get("/tong-quan")                            # SPA fallback serves index
    assert spa.status_code == 200 and spa.headers["cache-control"] == "no-cache"
    assert_full_headers(spa, cache=None)


def test_hsts_only_on_secure_transport(site):
    _, signed = signed_in(site)
    plain = fresh_client(site, base_url="http://testserver")
    # Cookie header trực tiếp: jar của httpx không gửi cookie đặt tay qua http
    # (đo được 401) — sản phẩm không phân biệt scheme khi đọc cookie.
    cookie = {"Cookie": f"__Host-kite={cookie_token(signed)}"}
    http_row = plain.get("/api/auth/me", headers=cookie)
    assert http_row.status_code == 200
    assert_full_headers(http_row, hsts=False)                 # no HSTS over plain http
    proxied = plain.get("/api/auth/me", headers={**cookie, "X-Forwarded-Proto": "https"})
    assert_full_headers(proxied, hsts=True)                   # Caddy terminates TLS in front
    spoofed = plain.get("/api/auth/me", headers={**cookie, "X-Forwarded-Proto": "https, http"})
    assert spoofed.headers.get("strict-transport-security") is None   # exact match only


# ---------------------------------------------------------------- fingerprint drift
def _drift_site(site):
    """Login from (1.1.1.1, UA-home); return helpers to call from elsewhere."""
    home = ASGITransport(app=site["app"], client=("1.1.1.1", 1111))
    return home


def test_ua_drift_blocks_every_sensitive_write(site):
    async def run():
        async with AsyncClient(transport=_drift_site(site), base_url="https://testserver") as client:
            signed = await client.post("/api/auth/login", headers={"User-Agent": "UA-home"},
                                       json={"username": "han", "password": PASSWORD, "code": code(site)})
            assert signed.status_code == 200, signed.text
            cookie, csrf = cookie_pair(signed), signed.json()["csrf"]
        site["clock"]["now"] += 30
        async with AsyncClient(transport=_drift_site(site), base_url="https://testserver") as client:
            stolen = {"Cookie": cookie, "X-CSRF-Token": csrf, "User-Agent": "UA-stolen"}
            assert (await client.get("/api/auth/me", headers=stolen)).status_code == 200   # reads work
            for method, path, body in (
                ("POST", "/api/tasks/chat-1/apply", {"confirmation_code": "ma-nao-do"}),
                ("POST", "/api/tasks/chat-1/confirm-codes", {"password": PASSWORD, "code": code(site)}),
                ("POST", "/api/settings/recovery-codes", {"password": PASSWORD, "code": code(site)}),
                ("PUT", "/api/settings/limits", {"providers": []}),
                ("POST", "/api/workers", {"type": "openai"}),
                ("POST", "/api/browser/open", {}),
            ):
                blocked = await client.request(method, path, headers=stolen, json=body)
                assert blocked.status_code == 403, (method, path, blocked.status_code, blocked.text)
                assert "2FA" in blocked.text, (method, path, blocked.text)
            # A failed reauth from the new browser adopts nothing.
            bad = await client.post("/api/auth/password", headers=stolen,
                                    json={"current": "sai", "new": "mat-khau-moi-rat-dai", "code": code(site)})
            assert bad.status_code == 403
            row = site["store"].session(sec.digest(cookie.split("=", 1)[1]))
            assert (row.ip, row.agent) == ("1.1.1.1", "UA-home")
            still = await client.post("/api/browser/open", headers=stolen, json={})
            assert still.status_code == 403
            # A good reauth adopts the new fingerprint (both halves).
            site["clock"]["now"] += 30
            good = await client.post("/api/auth/password", headers=stolen,
                                     json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": code(site)})
            assert good.status_code == 200, good.text
            row = site["store"].session(sec.digest(cookie.split("=", 1)[1]))
            assert (row.ip, row.agent) == ("1.1.1.1", "UA-stolen")
            assert (await client.post("/api/browser/open", headers=stolen, json={})).status_code == 200

    asyncio.run(run())


def test_ip_drift_through_the_loopback_proxy(site):
    async def run():
        transport = ASGITransport(app=site["app"], client=("127.0.0.1", 9999))
        async with AsyncClient(transport=transport, base_url="https://testserver") as client:
            signed = await client.post("/api/auth/login", headers={"X-Forwarded-For": "9.9.9.9, 1.1.1.1"},
                                       json={"username": "han", "password": PASSWORD, "code": code(site)})
            assert signed.status_code == 200, signed.text
            cookie, csrf = cookie_pair(signed), signed.json()["csrf"]
            row = site["store"].session(sec.digest(cookie.split("=", 1)[1]))
            assert row.ip == "1.1.1.1"            # the last XFF entry (Caddy-appended) is the fingerprint
            moved = {"Cookie": cookie, "X-CSRF-Token": csrf, "X-Forwarded-For": "2.2.2.2"}
            assert (await client.get("/api/auth/me", headers=moved)).status_code == 200
            blocked = await client.post("/api/browser/open", headers=moved, json={})
            assert blocked.status_code == 403 and "2FA" in blocked.text

    asyncio.run(run())


def test_session_created_without_user_agent_still_binds_the_browser(site):
    """Phiên tạo từ request không có User-Agent: trình duyệt đầu tiên thấy phiên
    phải qua re-auth mới ghi được (fingerprint rỗng không phải giấy thông hành)."""
    async def run():
        transport = ASGITransport(app=site["app"], client=("1.1.1.1", 1111))
        async with AsyncClient(transport=transport, base_url="https://testserver") as client:
            signed = await client.post("/api/auth/login", headers={"User-Agent": ""},
                                       json={"username": "han", "password": PASSWORD, "code": code(site)})
            assert signed.status_code == 200, signed.text
            cookie, csrf = cookie_pair(signed), signed.json()["csrf"]
            row = site["store"].session(sec.digest(cookie.split("=", 1)[1]))
            assert row.agent == ""
            browser = {"Cookie": cookie, "X-CSRF-Token": csrf, "User-Agent": "Mozilla/5.0 (browser)"}
            assert (await client.get("/api/auth/me", headers=browser)).status_code == 200
            blocked = await client.post("/api/browser/open", headers=browser, json={})
            assert blocked.status_code == 403 and "2FA" in blocked.text, blocked.text

    asyncio.run(run())


# ---------------------------------------------------------------- session expiry
def test_idle_and_absolute_session_expiry(site):
    headers, signed = signed_in(site)
    client = site["client"]
    site["clock"]["now"] += 12 * 3600 - 60
    assert client.get("/api/auth/me").status_code == 200          # inside the idle window; touches
    site["clock"]["now"] += 12 * 3600 + 60
    assert client.get("/api/auth/me").status_code == 401          # idle too long
    assert site["store"].session(sec.digest(cookie_token(signed))) is None   # row dropped

    site["clock"]["now"] += 30
    headers, signed = signed_in(site)
    for _ in range(15):                                           # stay active: 15 x 11h < 7 days
        site["clock"]["now"] += 11 * 3600
        assert client.get("/api/auth/me").status_code == 200
    site["clock"]["now"] += 11 * 3600                             # past 7 days absolute
    assert client.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------- CSRF rotation
def test_csrf_rotates_on_every_login(site):
    client = site["client"]
    first_headers, first = signed_in(site)
    csrf1, token1 = first.json()["csrf"], cookie_token(first)
    assert client.post("/api/auth/logout", headers=first_headers).status_code == 200
    site["clock"]["now"] += 30
    second_headers, second = signed_in(site)
    csrf2, token2 = second.json()["csrf"], cookie_token(second)
    assert csrf2 != csrf1 and token2 != token1                    # both rotate
    stale = fresh_client(site)
    stale.cookies.set("__Host-kite", token1, domain="testserver")
    assert stale.get("/api/auth/me").status_code == 401           # old cookie is dead
    wrong_pair = client.post("/api/tasks/chat-1/pause", headers={"X-CSRF-Token": csrf1})
    assert wrong_pair.status_code == 403                          # old CSRF does not fit the new cookie
    assert client.post("/api/tasks/chat-1/pause", headers=second_headers).status_code == 200


def test_parallel_sessions_have_independent_csrf(site):
    headers_a, _ = signed_in(site)
    other = fresh_client(site)
    site["clock"]["now"] += 30
    headers_b, _ = signed_in(site, client=other)
    assert headers_a["X-CSRF-Token"] != headers_b["X-CSRF-Token"]
    crossed = other.post("/api/tasks/chat-1/pause", headers=headers_a)
    assert crossed.status_code == 403                             # A's token with B's cookie: refused
    assert other.post("/api/tasks/chat-1/pause", headers=headers_b).status_code == 200
    assert other.post("/api/auth/logout", headers=headers_b).status_code == 200
    assert site["client"].get("/api/auth/me").status_code == 200  # A survives B's logout


def test_password_change_drops_other_sessions_but_keeps_this_csrf(site):
    headers_a, _ = signed_in(site)
    other = fresh_client(site)
    site["clock"]["now"] += 30
    headers_b, _ = signed_in(site, client=other)
    site["clock"]["now"] += 30
    changed = site["client"].post("/api/auth/password", headers=headers_a,
                                  json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai",
                                        "code": code(site)})
    assert changed.status_code == 200 and changed.json()["other_sessions_closed"] == 1
    assert other.get("/api/auth/me").status_code == 401           # B is out
    # This session keeps its CSRF (it just re-proved both factors); documented design.
    assert site["client"].post("/api/tasks/chat-1/pause", headers=headers_a).status_code == 200


# ---------------------------------------------------------------- re-auth gates
def test_sensitive_actions_refuse_a_wrong_second_factor(site):
    headers, _ = signed_in(site)
    client = site["client"]
    site["clock"]["now"] += 30
    wrong = {"password": PASSWORD, "code": "000000"}
    assert client.post("/api/auth/totp/begin", headers=headers, json=wrong).status_code == 403
    assert site["store"].user_by_name("han").totp_pending is None
    assert client.post("/api/settings/recovery-codes", headers=headers, json=wrong).status_code == 403
    bad_pw = client.post("/api/auth/password", headers=headers,
                         json={"current": "sai-mat-khau", "new": "mat-khau-moi-rat-dai", "code": code(site)})
    assert bad_pw.status_code == 403
    site["clock"]["now"] += 30
    assert login(site, client=fresh_client(site)).status_code == 200   # old password untouched
    rows = [(r["action"], r["ok"]) for r in site["store"].audit_rows()]
    assert ("reauth", False) in rows


def test_confirm_codes_minting_is_reauth_gated_and_audited(tmp_path):
    site = build_site(tmp_path, web_codes=True)
    from poc.kaggle_worker.backend import task_slug

    root = site["path"] / "tasks" / task_slug("chat-1")
    root.mkdir(parents=True)
    (root / "result.patch").write_text("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
                                       "@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    headers, _ = signed_in(site)
    client = site["client"]
    url = "/api/tasks/chat-1/confirm-codes"
    site["clock"]["now"] += 30
    assert client.post(url, headers=headers, json={}).status_code == 422          # no factors at all
    bad = client.post(url, headers=headers, json={"password": "sai", "code": code(site)})
    assert bad.status_code == 403 and not (site["path"] / "confirmations.json").exists()
    ok = client.post(url, headers=headers, json={"password": PASSWORD, "code": code(site)})
    assert ok.status_code == 200, ok.text
    shown = ok.json()
    assert len(shown["apply_code"]) == 24 and len(shown["commit_code"]) == 24     # token_urlsafe(18)
    assert shown["apply_code"] != shown["commit_code"]
    rows = [r for r in site["store"].audit_rows() if r["action"] == "confirm_codes"]
    assert [r["ok"] for r in rows] == [True, False] or sorted(r["ok"] for r in rows) == [False, True]
    ok_row = next(r for r in rows if r["ok"])
    assert ok_row["detail"] == {"patch_sha256": shown["patch_sha256"]}
    assert ok_row["username"] == "han" and ok_row["ip"] and ok_row["ts"] == site["clock"]["now"]


# ---------------------------------------------------------------- D2 with real ops
def build_live(tmp_path):
    """Web + real KiteOps on a real git repo (the test_web end-to-end harness)."""
    import time as time_module

    from tests.poc.kaggle_worker.test_mcp_server import FakeClient, finished_task, make_ops, make_repo

    repo, head = make_repo(tmp_path)
    for key, value in (("user.name", "t"), ("user.email", "t@e.com")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    fake_client = FakeClient()
    ops = make_ops(tmp_path, fake_client)
    task_id = finished_task(tmp_path, fake_client, ops, repo, head)
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    raw["web"] = {"confirm_codes": True}
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = ops.state_dir / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": time_module.time()}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    app = create_app(ctx)
    live = {"client": TestClient(app, base_url="https://testserver", raise_server_exceptions=False),
            "app": app, "ctx": ctx, "store": store, "ops": ops, "clock": clock,
            "path": tmp_path, "repo": repo, "head": head, "task_id": task_id}
    headers, signed = signed_in(live)
    live["headers"] = headers
    live["_token"] = cookie_token(signed)
    return live


def git_out(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def confirmation_record(live, code_value):
    import hashlib

    digest = hashlib.sha256(code_value.strip().encode("utf-8")).hexdigest()
    records = json.loads((live["ops"].state_dir / "confirmations.json").read_text(encoding="utf-8"))
    return records[digest]


def test_d2_wrong_and_reused_codes_are_refused_and_audited(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    web, headers, repo, task_id = live["client"], live["headers"], live["repo"], live["task_id"]
    apply_url = f"/api/tasks/{task_id}/apply"
    sentinel = "SENTINEL-D2-S5-wrong-code"
    wrong = web.post(apply_url, headers=headers, json={"confirmation_code": sentinel})
    assert wrong.status_code == 400 and "không đúng" in wrong.json()["error"]
    assert sentinel not in wrong.text
    assert (repo / "calc.py").read_text() == "x = 1\n" and git_out(repo, "status", "--short") == ""

    apply_code = owner_code(live["ops"], "apply", task_id)
    assert len(apply_code) == 24                                   # token_urlsafe(18)
    applied = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert applied.status_code == 200 and applied.json()["applied"] is True
    assert (repo / "calc.py").read_text() == "x = 2\n"

    reused = web.post(apply_url, headers=headers, json={"confirmation_code": apply_code})
    assert reused.status_code == 400 and "đã được dùng" in reused.json()["error"]
    assert git_out(repo, "rev-parse", "HEAD") == live["head"]      # apply never commits

    rows = [r for r in live["store"].audit_rows(limit=200) if r["action"] == "apply_result"]
    assert sorted(r["ok"] for r in rows) == [False, False, True]
    failed = [r for r in rows if not r["ok"]]
    assert all(r["target"] == task_id and r["username"] == "han" and r["ip"] for r in failed)
    assert all("error" in r["detail"] for r in failed)
    audit_text = json.dumps(live["store"].audit_rows(limit=200), ensure_ascii=False)
    assert sentinel not in audit_text and apply_code not in audit_text


def test_d2_code_is_bound_to_the_patch_bytes(tmp_path):
    from poc.kaggle_worker.backend import task_slug
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    web, headers, repo, task_id = live["client"], live["headers"], live["repo"], live["task_id"]
    patch_path = live["ops"].state_dir / "tasks" / task_slug(task_id) / "result.patch"
    original = patch_path.read_bytes()
    apply_code = owner_code(live["ops"], "apply", task_id)

    patch_path.write_bytes(original.replace(b"x = 2", b"x = 3"))   # patch B under code A
    swapped = web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                       json={"confirmation_code": apply_code})
    assert swapped.status_code == 400 and "không khớp" in swapped.json()["error"]
    assert (repo / "calc.py").read_text() == "x = 1\n" and git_out(repo, "status", "--short") == ""
    assert confirmation_record(live, apply_code)["used"] is False  # mismatch does not burn the code

    patch_path.write_bytes(original)
    applied = web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                       json={"confirmation_code": apply_code})
    assert applied.status_code == 200 and (repo / "calc.py").read_text() == "x = 2\n"


def test_d2_expired_code_is_refused(tmp_path):
    import time as time_module

    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    apply_code = owner_code(live["ops"], "apply", live["task_id"])
    path = live["ops"].state_dir / "confirmations.json"
    records = json.loads(path.read_text(encoding="utf-8"))
    for record in records.values():
        record["expires_at"] = time_module.time() - 10             # 15 minutes are over
    path.write_text(json.dumps(records))
    expired = live["client"].post(f"/api/tasks/{live['task_id']}/apply", headers=live["headers"],
                                  json={"confirmation_code": apply_code})
    assert expired.status_code == 400 and "hết hạn" in expired.json()["error"]
    assert (live["repo"] / "calc.py").read_text() == "x = 1\n"
    assert confirmation_record(live, apply_code)["used"] is False


def test_d2_apply_and_commit_codes_are_not_interchangeable(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    web, headers, repo, task_id = live["client"], live["headers"], live["repo"], live["task_id"]
    apply_code = owner_code(live["ops"], "apply", task_id)
    commit_code = owner_code(live["ops"], "commit", task_id)

    wrong_action = web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                            json={"confirmation_code": commit_code})
    assert wrong_action.status_code == 400 and "không khớp" in wrong_action.json()["error"]
    assert web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                    json={"confirmation_code": apply_code}).status_code == 200

    commit_with_apply = web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                                 json={"message": "Fix", "confirmation_code": apply_code})
    assert commit_with_apply.status_code == 400
    assert git_out(repo, "rev-parse", "HEAD") == live["head"]
    committed = web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                         json={"message": "Fix calc", "confirmation_code": commit_code})
    assert committed.status_code == 200 and committed.json()["committed"] is True
    new_head = git_out(repo, "rev-parse", "HEAD")
    assert new_head != live["head"]
    again = web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                     json={"message": "Fix calc", "confirmation_code": commit_code})
    assert again.status_code == 400                                # spent code / nothing left to commit
    assert git_out(repo, "rev-parse", "HEAD") == new_head


def test_d2_parallel_http_requests_same_code_only_one_passes(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    apply_code = owner_code(live["ops"], "apply", live["task_id"])

    async def run():
        # Same peer + UA as the TestClient sign-in, so the session is not drift-blocked.
        transport = ASGITransport(app=live["app"], client=("testclient", 50000))
        async with AsyncClient(transport=transport, base_url="https://testserver") as client:
            headers = {"Cookie": f"__Host-kite={live['_token']}",
                       "X-CSRF-Token": live["headers"]["X-CSRF-Token"],
                       "User-Agent": "testclient"}   # UA của TestClient lúc đăng nhập; UA httpx mặc định → drift 403 đúng thiết kế
            url = f"/api/tasks/{live['task_id']}/apply"
            first, second = await asyncio.gather(
                client.post(url, headers=headers, json={"confirmation_code": apply_code}),
                client.post(url, headers=headers, json={"confirmation_code": apply_code}),
            )
            return sorted([first.status_code, second.status_code])

    assert asyncio.run(run()) == [200, 400]
    assert (live["repo"] / "calc.py").read_text() == "x = 2\n"
    assert git_out(live["repo"], "rev-parse", "HEAD") == live["head"]
    assert confirmation_record(live, apply_code)["used"] is True
    rows = [r for r in live["store"].audit_rows(limit=200) if r["action"] == "apply_result"]
    assert sorted(r["ok"] for r in rows) == [False, True]



def _barrier_git(ops, trigger_args, parties=2):
    """Wrap ops._git so both threads are inside the check→act window together."""
    real_git = ops._git
    barrier = threading.Barrier(parties, timeout=10)

    def wrapped(repo, *args):
        if tuple(args[: len(trigger_args)]) == trigger_args:
            try:
                barrier.wait()
            except threading.BrokenBarrierError:
                pass
        return real_git(repo, *args)

    ops._git = wrapped
    return real_git


def test_d2_parallel_threads_same_code_only_one_applies(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    ops, repo, task_id = live["ops"], live["repo"], live["task_id"]
    apply_code = owner_code(ops, "apply", task_id)
    _barrier_git(ops, ("apply", "--check"))       # both callers pass check_code before either applies

    results: list[tuple[str, str]] = []

    def use():
        try:
            report = asyncio.run(ops.apply_result(task_id, apply_code))
            results.append(("ok", str(report.get("applied"))))
        except Exception as exc:  # noqa: BLE001 - the loser's exact refusal is the measurement
            results.append(("refused", f"{type(exc).__name__}: {exc}"))

    threads = [threading.Thread(target=use) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(kind for kind, _ in results) == ["ok", "refused"], results
    assert (repo / "calc.py").read_text() == "x = 2\n"             # applied exactly once
    assert git_out(repo, "rev-parse", "HEAD") == live["head"]
    assert confirmation_record(live, apply_code)["used"] is True
    loser = next(detail for kind, detail in results if kind == "refused")
    # a clean refusal, never a bare 500-path error; ApplyConflictError (a KiteToolError) when the
    # loser's git apply runs after the winner already wrote the file
    assert loser.startswith(("KiteToolError", "ApplyConflictError")), loser



def test_d2_consume_race_refuses_cleanly_when_both_git_applies_pass(tmp_path):
    """Interleaving git cannot rule out: `git apply` validates then writes per
    file, so two parallel applies can both validate against the unpatched tree
    and both write. Simulated by letting the second apply report success on
    the already-patched tree (same bytes). Both callers then reach consume:
    exactly one burns the code, the loser must get a clean KiteToolError
    refusal ("đã được dùng"), never a bare ConfirmError escaping as a 500."""
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    ops, repo, task_id = live["ops"], live["repo"], live["task_id"]
    apply_code = owner_code(ops, "apply", task_id)
    real_git = ops._git
    both_checked = threading.Barrier(2, timeout=10)

    def racing_git(repo_path, *args):
        if tuple(args[:2]) == ("apply", "--check"):
            try:
                both_checked.wait()          # both callers passed check_code
            except threading.BrokenBarrierError:
                pass
            return real_git(repo_path, *args)
        if args and args[0] == "apply" and "--check" not in args and "-R" not in args:
            done = real_git(repo_path, *args)
            if done.returncode != 0:
                # The other caller validated first and wrote the same patch:
                # this caller's apply had already validated, so it "succeeds".
                return subprocess.CompletedProcess(done.args, 0, "", "")
            return done
        return real_git(repo_path, *args)

    ops._git = racing_git
    results: list[tuple[str, str]] = []

    def use():
        try:
            report = asyncio.run(ops.apply_result(task_id, apply_code))
            results.append(("ok", str(report.get("applied"))))
        except Exception as exc:  # noqa: BLE001
            results.append(("refused", f"{type(exc).__name__}: {exc}"))

    threads = [threading.Thread(target=use) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(kind for kind, _ in results) == ["ok", "refused"], results
    loser = next(detail for kind, detail in results if kind == "refused")
    assert loser.startswith("KiteToolError") and "đã được dùng" in loser, loser
    assert (repo / "calc.py").read_text() == "x = 2\n"             # the patch itself landed once
    assert confirmation_record(live, apply_code)["used"] is True


def test_d2_parallel_threads_same_code_only_one_commits(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    ops, repo, task_id = live["ops"], live["repo"], live["task_id"]
    asyncio.run(ops.apply_result(task_id, owner_code(ops, "apply", task_id)))
    commit_code = owner_code(ops, "commit", task_id)
    before = int(git_out(repo, "rev-list", "--count", "HEAD"))
    _barrier_git(ops, ("add",))                   # both callers pass check_code before either commits

    results: list[tuple[str, str]] = []

    def use():
        try:
            report = asyncio.run(ops.commit_result(task_id, "Fix calc", commit_code))
            results.append(("ok", str(report.get("committed"))))
        except Exception as exc:  # noqa: BLE001
            results.append(("refused", f"{type(exc).__name__}: {exc}"))

    threads = [threading.Thread(target=use) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(kind for kind, _ in results) == ["ok", "refused"], results
    assert int(git_out(repo, "rev-list", "--count", "HEAD")) == before + 1   # exactly one commit
    assert confirmation_record(live, commit_code)["used"] is True
    loser = next(detail for kind, detail in results if kind == "refused")
    assert loser.startswith("KiteToolError"), loser


# ---------------------------------------------------------------- audit / journal secret scan
def test_audit_and_journal_never_carry_secrets(tmp_path):
    from tests.poc.kaggle_worker.test_mcp_server import owner_code

    live = build_live(tmp_path)
    web, headers, task_id = live["client"], live["headers"], live["task_id"]
    pw_sentinel = "SENTINEL-PW-S5-khong-duoc-lo"
    d2_sentinel = "SENTINEL-D2-S5-khong-duoc-lo"
    assert login(live, client=fresh_client(live), password=pw_sentinel).status_code == 401
    assert web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                    json={"confirmation_code": d2_sentinel}).status_code == 400
    apply_code = owner_code(live["ops"], "apply", task_id)
    commit_code = owner_code(live["ops"], "commit", task_id)
    assert web.post(f"/api/tasks/{task_id}/apply", headers=headers,
                    json={"confirmation_code": apply_code}).status_code == 200
    assert web.post(f"/api/tasks/{task_id}/commit", headers=headers,
                    json={"message": "Fix calc", "confirmation_code": commit_code}).status_code == 200
    minted = web.post(f"/api/tasks/{task_id}/confirm-codes", headers=headers,
                      json={"password": PASSWORD, "code": code(live, offset=1)})
    assert minted.status_code == 200, minted.text
    totp_used = code(live, offset=1)

    audit_text = json.dumps(live["store"].audit_rows(limit=500), ensure_ascii=False)
    journal_text = ""
    journal_dir = live["ops"].state_dir / "journal"
    for path in sorted(journal_dir.glob("*.jsonl")):
        journal_text += path.read_text(encoding="utf-8")
    confirmations_text = (live["ops"].state_dir / "confirmations.json").read_text(encoding="utf-8")
    db_bytes = (tmp_path / "web.sqlite3").read_bytes()

    secrets = [pw_sentinel, d2_sentinel, apply_code, commit_code,
               minted.json()["apply_code"], minted.json()["commit_code"], PASSWORD]
    for secret in secrets:
        assert secret not in audit_text, secret
        assert secret not in journal_text, secret
        assert secret not in confirmations_text, secret
        assert secret.encode() not in db_bytes, secret
    assert totp_used not in audit_text
    assert "[redacted]" in journal_text                    # the D2 argument was redacted, not dropped silently
    actions = {r["action"] for r in live["store"].audit_rows(limit=500)}
    assert {"login", "apply_result", "commit_result", "confirm_codes"} <= actions
    for row in live["store"].audit_rows(limit=500):
        assert row["username"] and row["ip"] and row["ts"] and row["action"]   # who / when / what


# ---------------------------------------------------------------- vòng bổ sung S5
def test_login_never_adopts_a_planted_cookie(site):
    """Session fixation: cookie kẻ tấn công trồng trước đăng nhập không được
    phiên sau đăng nhập nhận — đăng nhập luôn cấp token mới."""
    planted = "A" * 43
    client = fresh_client(site)
    response = client.post("/api/auth/login", headers={"Cookie": f"__Host-kite={planted}"},
                           json={"username": "han", "password": PASSWORD, "code": code(site)})
    assert response.status_code == 200, response.text
    assert cookie_token(response) != planted
    attacker = fresh_client(site)
    assert attacker.get("/api/auth/me", headers={"Cookie": f"__Host-kite={planted}"}).status_code == 401


def test_login_refuses_a_cross_site_origin(site):
    response = login(site, client=fresh_client(site), headers={"Origin": "https://evil.example"})
    assert response.status_code == 403 and "set-cookie" not in response.headers
    assert_full_headers(response)


def test_web_minting_is_refused_while_web_codes_are_off(site):
    """Mặc định web không cấp mã D2: POST confirm-codes (kể cả re-auth đúng)
    phải 403 và không sinh confirmations.json."""
    from poc.kaggle_worker.backend import task_slug

    root = site["path"] / "tasks" / task_slug("chat-1")
    root.mkdir(parents=True)
    (root / "result.patch").write_text("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
                                       "@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    refused = site["client"].post("/api/tasks/chat-1/confirm-codes", headers=headers,
                                  json={"password": PASSWORD, "code": code(site)})
    assert refused.status_code == 403, refused.text
    assert not (site["path"] / "confirmations.json").exists()
    rows = [r for r in site["store"].audit_rows() if r["action"] == "confirm_codes"]
    assert rows and rows[0]["ok"] is False


def test_confirmations_file_is_owner_only(tmp_path):
    import os
    import stat

    site = build_site(tmp_path, web_codes=True)
    from poc.kaggle_worker.backend import task_slug

    root = site["path"] / "tasks" / task_slug("chat-1")
    root.mkdir(parents=True)
    (root / "result.patch").write_text("diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
                                       "@@ -1 +1 @@\n-x = 1\n+x = 2\n")
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    assert site["client"].post("/api/tasks/chat-1/confirm-codes", headers=headers,
                               json={"password": PASSWORD, "code": code(site)}).status_code == 200
    mode = stat.S_IMODE(os.stat(site["path"] / "confirmations.json").st_mode)
    assert mode == 0o600, oct(mode)


def test_d2_consume_is_atomic_across_processes(tmp_path):
    """S2 ghi check→consume xuyên tiến trình là lỗ nhẹ: đo phần consume —
    flock của joblock.updating phải cho đúng 1 tiến trình đốt mã thành công."""
    import os
    import sys
    from pathlib import Path

    state = tmp_path / "state"
    state.mkdir()
    digest = confirm.patch_sha256(b"patch-s5")
    code_value = confirm.issue_code(state, "apply", "task-s5", digest)
    go = tmp_path / "go"
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from poc.kaggle_worker import confirm\n"
        "go = Path(sys.argv[2])\n"
        "while not go.exists(): time.sleep(0.005)\n"
        "try:\n"
        "    confirm.consume_code(Path(sys.argv[3]), 'apply', 'task-s5', sys.argv[4], sys.argv[5])\n"
        "    print('CONSUMED')\n"
        "except confirm.ConfirmError as exc:\n"
        "    print('REFUSED', exc)\n"
    )
    script_path = tmp_path / "consume_once.py"
    script_path.write_text(script)
    repo_root = str(Path(confirm.__file__).resolve().parents[2])
    procs = [subprocess.Popen([sys.executable, str(script_path), repo_root, str(go),
                               str(state), digest, code_value],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env={**os.environ, "PYTHONPATH": repo_root})
             for _ in range(3)]
    go.write_text("go")
    outputs = [p.communicate(timeout=120)[0].strip() for p in procs]
    assert sorted(o.split()[0] for o in outputs) == ["CONSUMED", "REFUSED", "REFUSED"], outputs
    assert all("đã được dùng" in o for o in outputs if o.startswith("REFUSED"))
    with pytest.raises(confirm.ConfirmError):
        confirm.check_code(state, "apply", "task-s5", digest, code_value)
