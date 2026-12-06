"""API lane A9 (Pha 4, vòng 3): hợp đồng Auth/Settings ở app thật.

Phạm vi: ``/api/auth/*`` (login/logout/me/logout-others/password/totp
begin+confirm+cancel) và ``/api/settings*`` (settings, security,
recovery-codes, notifications + ntfy/test, backup, limits gồm system caps).
Khóa HỢP ĐỒNG: mã lỗi + hình dạng response + biên trường + ngưỡng khóa 429
đúng số + recovery dùng 1 lần + 0×500 + 0 lộ secret. Tấn công bảo mật sâu đã
ở S1/S5, logic settings ở U10, schema cơ bản ở A3 — file này khóa phần biên
hợp đồng còn trống và 5 lỗi thật B1–B5 (xem api-a9.md).

Ngưỡng đăng ký (pha4/nguong-dang-ky.md, mục API): 0 endpoint 500 cho dữ
liệu hợp lệ; 0 secret rò trong response/log; mã đúng hợp đồng.
"""

from __future__ import annotations

import json
import re

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web import settings_store as ss  # noqa: E402
from poc.kaggle_worker.web import workers as wk  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402
from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import FakeGateway, FakeOps, NOW, PASSWORD, SECRET  # noqa: E402

NEW_PASSWORD = "mat-khau-moi-a9-456"
RELAY_KEY = "sk-a9-relay-secret-0123456789abcdef"
NTFY_TOPIC = "a9-secret-topic-98765"
NTFY_URL = f"https://ntfy.sh/{NTFY_TOPIC}"
SUR = "\ud800"
RECOVERY_RE = re.compile(r"^[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}"
                         r"(-[ABCDEFGHJKMNPQRSTUVWXYZ23456789]{4}){2}$")


@pytest.fixture
def site(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    secrets = tmp_path / "secrets"
    (secrets / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    (secrets / "api_key_a9-relay").write_text(RELAY_KEY + "\n")
    raw["providers"].append({
        "id": "a9-relay", "adapter": "relay", "enabled": True, "model": "gpt-a9",
        "capabilities": ["coding"], "quota": {"gpu_seconds": 0, "concurrency": 1},
        "secrets": {"api_key": f"file:{secrets / 'api_key_a9-relay'}"},
        "relay": {"kind": "openai", "base_url": "https://api.example.test/v1",
                  "price": {"input": 1.0, "output": 2.0},
                  "caps": {"daily_usd": 5, "monthly_usd": 50}},
    })
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    store.create_user("han", sec.hash_password(PASSWORD), sealer.seal(SECRET))
    ops, gateway = FakeOps(tmp_path / "scheduler.sqlite3"), FakeGateway()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: ops,
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05)
    app = create_app(ctx)
    client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)
    return {"client": client, "app": app, "ctx": ctx, "store": store, "ops": ops,
            "gateway": gateway, "clock": clock, "path": tmp_path, "config": config_path}


def _fresh(site):
    return TestClient(site["app"], base_url="https://testserver", raise_server_exceptions=False)


def _code(site, secret: str = SECRET) -> str:
    """Mã TOTP tươi: tiến đồng hồ qua một cửa sổ 30s để mã chưa bị tiêu."""
    site["clock"]["now"] += 31
    return sec.totp_now(secret, site["clock"]["now"])


def _now_code(site, secret: str = SECRET) -> str:
    return sec.totp_now(secret, site["clock"]["now"])


def _wrong_code(site, secret: str = SECRET) -> str:
    now = site["clock"]["now"]
    window = {sec.totp_code(secret, int(now // 30) + d) for d in (-1, 0, 1)}
    for candidate in ("000000", "111111", "222222", "333333"):
        if candidate not in window:
            return candidate
    raise AssertionError("không tìm được mã sai")


def _login(site, client=None, **kw):
    body = {"username": "han", "password": PASSWORD, "code": _code(site)}
    body.update(kw)
    return (client or site["client"]).post("/api/auth/login", json=body)


def _signed_in(site):
    response = _login(site)
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _raw(client, method, path, obj, headers=None):
    """JSON thô qua ensure_ascii: gửi được cả lone surrogate (httpx json= không)."""
    body = json.dumps(obj, ensure_ascii=True).encode("ascii")
    return client.request(method, path, content=body,
                          headers={**(headers or {}), "Content-Type": "application/json"})


def _audit_text(site) -> str:
    return json.dumps(site["store"].audit_rows(500))


def _assert_error_shape(response, status):
    assert response.status_code == status, response.text
    assert "application/json" in response.headers.get("content-type", "")
    body = response.json()
    if "detail" in body:
        # 422 lệch schema + 400 JSON hỏng cú pháp (A10): tóm tắt error tiếng
        # Việt kèm detail cấu trúc type/loc/msg, không vọng input.
        assert set(body) == {"error", "detail"}
        assert isinstance(body["error"], str) and body["error"]
        for item in body["detail"]:
            assert set(item) == {"type", "loc", "msg"}, item
    else:
        assert set(body) == {"error"} and isinstance(body["error"], str) and body["error"]
    assert "Traceback" not in response.text
    return body


def _markers(site, extra=()):
    user = site["store"].user_by_name("han")
    markers = [PASSWORD, NEW_PASSWORD, SECRET, RELAY_KEY, NTFY_TOPIC,
               user.password_hash, user.totp_secret, *extra]
    return [m for m in markers if m]


# ================================================================== LOGIN
def test_a9_login_success_shape_and_cookie(site):
    response = _login(site)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"username", "csrf"}
    assert body["username"] == "han" and isinstance(body["csrf"], str) and len(body["csrf"]) >= 32
    cookie = response.headers["set-cookie"]
    token = cookie.split(";")[0].split("=", 1)[1]
    assert token and token not in response.text  # token phiên chỉ ở cookie, không ở body
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    # csrf khớp /api/auth/me và ổn định giữa các lần đọc.
    me = site["client"].get("/api/auth/me")
    assert me.json()["csrf"] == body["csrf"]
    assert site["client"].get("/api/auth/me").json()["csrf"] == body["csrf"]
    # Đăng nhập lần hai (client khác) cấp csrf khác, phiên cũ vẫn sống.
    other = _login(site, _fresh(site))
    assert other.status_code == 200 and other.json()["csrf"] != body["csrf"]
    assert site["client"].get("/api/auth/me").status_code == 200


def test_a9_login_field_boundaries(site):
    cases = [
        ({"username": "x" * 64, "password": PASSWORD, "code": "123456"}, 401),
        ({"username": "x" * 65, "password": PASSWORD, "code": "123456"}, 422),
        ({"username": "han", "password": "p" * 200, "code": "123456"}, 401),
        ({"username": "han", "password": "p" * 201, "code": "123456"}, 422),
        ({"username": "han", "password": PASSWORD, "code": "1" * 20}, 401),
        ({"username": "han", "password": PASSWORD, "code": "1" * 21}, 422),
        ({"username": "han", "password": PASSWORD, "code": 123456}, 422),
        ({"username": "han", "password": PASSWORD}, 422),
        ({"username": "", "password": PASSWORD, "code": "123456"}, 401),
        ({"username": "han", "password": "", "code": "123456"}, 401),
        ({"username": "han", "password": PASSWORD, "code": ""}, 401),
        ({"username": "HAN", "password": PASSWORD, "code": _code(site)}, 401),
    ]
    for body, expected in cases:
        response = _fresh(site).post("/api/auth/login", json=body)
        _assert_error_shape(response, expected)
    # Username được cắt khoảng trắng; trường lạ bị bỏ qua (pydantic mặc định).
    assert _login(site, _fresh(site), username=" han ").status_code == 200
    assert _login(site, _fresh(site), la=1).status_code == 200


def test_a9_login_code_variants(site):
    # Mã có khoảng trắng giữa chừng vẫn qua (verify_totp chỉ giữ chữ số).
    site["clock"]["now"] += 31
    code = _now_code(site)
    spaced = f" {code[:3]} {code[3:]} "
    assert _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": spaced}).status_code == 200
    # Chữ số fullwidth không phải mã ASCII: 401 thống nhất, không 500.
    fullwidth = "".join(chr(0xFF10 + int(d)) for d in _code(site))
    response = _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": fullwidth})
    _assert_error_shape(response, 401)
    # Surrogate ở bất kỳ trường nào: 422 sạch, không vọng giá trị đã gửi.
    for field in ("username", "password", "code"):
        body = {"username": "han", "password": "MARKER-PW-123456", "code": "123456"}
        body[field] = "x" + SUR
        response = _raw(_fresh(site), "POST", "/api/auth/login", body)
        _assert_error_shape(response, 422)
        assert "MARKER-PW-123456" not in response.text


def test_a9_login_422_never_echoes_secrets(site):
    marker = "MARKER-PW-987654"
    for body in ({"username": "han", "password": marker},
                 {"username": "han", "password": marker, "code": 123456},
                 {"username": "han", "password": marker, "code": "1" * 21}):
        response = _fresh(site).post("/api/auth/login", json=body)
        _assert_error_shape(response, 422)
        assert marker not in response.text
    bad_json = _fresh(site).post("/api/auth/login",
                                 headers={"Content-Type": "application/json"}, content=b"{hong")
    # JSON hỏng cú pháp → 400 json_invalid (hợp đồng A10); sai schema → 422.
    body = _assert_error_shape(bad_json, 400)
    assert body["detail"][0]["type"] == "json_invalid"


def test_a9_login_no_account_is_409(tmp_path):
    raw = raw_config(tmp_path, launch={"kernel": "hanle/kite-worker"})
    (tmp_path / "secrets" / "worker_token_kaggle-han").write_text("w" * 32 + "\n")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(raw))
    clock = {"now": NOW}
    store = Store(connect(sqlite_url(tmp_path / "web.sqlite3")), clock=lambda: clock["now"])
    store.migrate()
    sealer = sec.Sealer(tmp_path / "secrets" / "web_key")
    ctx = WebContext(config_path, store, sealer,
                     ops_factory=lambda _c: FakeOps(tmp_path / "scheduler.sqlite3"),
                     gateway=FakeGateway(), clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver",
                        raise_server_exceptions=False)
    response = client.post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": "123456"})
    body = _assert_error_shape(response, 409)
    assert "chưa có tài khoản" in body["error"]
    _assert_error_shape(client.get("/api/auth/me"), 401)


# ================================================================== ME / LOGOUT
def test_a9_me_sessions_shape_truncated_and_ordered(site):
    first = _login(site)
    token = first.headers["set-cookie"].split(";")[0].split("=", 1)[1]
    second_client = _fresh(site)
    assert _login(site, second_client).status_code == 200
    me = second_client.get("/api/auth/me")
    assert me.status_code == 200
    body = me.json()
    assert set(body) == {"username", "csrf", "sessions"}
    assert len(body["sessions"]) == 2
    for row in body["sessions"]:
        assert set(row) == {"id", "created_at", "last_seen", "ip", "agent"}
        assert len(row["id"]) == 12  # sid cắt ngắn, không bao giờ trả digest đầy đủ
    assert body["sessions"][0]["last_seen"] >= body["sessions"][1]["last_seen"]
    assert token not in me.text
    assert sec.digest(token) not in me.text
    for marker in _markers(site):
        assert marker not in me.text


def test_a9_logout_contract(site):
    headers = _signed_in(site)
    client = site["client"]
    _assert_error_shape(client.get("/api/auth/logout"), 405)
    _assert_error_shape(client.post("/api/auth/logout"), 403)  # thiếu CSRF
    out = client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 200 and out.json() == {"ok": True}
    deletion = out.headers["set-cookie"]
    assert "Max-Age=0" in deletion or "expires=Thu, 01 Jan 1970" in deletion.lower()
    _assert_error_shape(client.get("/api/auth/me"), 401)
    _assert_error_shape(client.post("/api/auth/logout", headers=headers), 401)
    # Body rác không được phân tích ở route không có body model: vẫn 200.
    headers2 = _signed_in(site)
    garbage = client.post("/api/auth/logout", content=b"{hong",
                          headers={**headers2, "Content-Type": "application/json"})
    assert garbage.status_code == 200 and garbage.json() == {"ok": True}


def test_a9_non_ascii_csrf_header_is_403_not_500(site):
    """B6: header CSRF mang byte non-ASCII → 403, không 500.

    TestClient/httpx không gửi được header byte lạ, nên gọi ASGI thô:
    server thật giải header theo latin-1 và compare_digest(str) sẽ ném
    TypeError nếu so chuỗi trực tiếp."""
    import asyncio

    login = _login(site)
    cookie = login.headers["set-cookie"].split(";")[0].encode()
    csrf = login.json()["csrf"].encode()

    async def call(csrf_value: bytes):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "http_version": "1.1", "method": "POST",
                 "scheme": "https", "path": "/api/auth/logout",
                 "raw_path": b"/api/auth/logout", "query_string": b"",
                 "root_path": "",
                 "headers": [(b"host", b"testserver"), (b"cookie", cookie),
                             (b"x-csrf-token", csrf_value)],
                 "client": ("testclient", 50000), "server": ("testserver", 443)}
        await site["app"](scope, receive, send)
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in messages
                        if m["type"] == "http.response.body")
        return status, body

    status, body = asyncio.run(call(b"\xff\xfe"))
    assert status == 403 and b"CSRF" in body
    # Token đúng qua cùng đường ASGI thô vẫn qua: phiên chưa bị đóng bởi lần 403.
    status, _body = asyncio.run(call(csrf))
    assert status == 200


def test_a9_logout_others_exact_counts(site):
    headers = _signed_in(site)
    others = [_fresh(site), _fresh(site)]
    for other in others:
        assert _login(site, other).status_code == 200
    response = site["client"].post("/api/auth/logout-others", headers=headers)
    assert response.status_code == 200 and response.json() == {"dropped": 2}
    for other in others:
        _assert_error_shape(other.get("/api/auth/me"), 401)
    assert site["client"].get("/api/auth/me").status_code == 200
    again = site["client"].post("/api/auth/logout-others", headers=headers)
    assert again.json() == {"dropped": 0}
    audit = [r for r in site["store"].audit_rows(500) if r["action"] == "logout_others"]
    assert audit and audit[0]["detail"] == {"sessions": 0}


# ================================================================== LOCKOUT
def test_a9_account_lock_threshold_exact(site):
    wrong = {"username": "han", "password": "sai-mat-khau", "code": "123456"}
    for _ in range(4):
        _assert_error_shape(_fresh(site).post("/api/auth/login", json=wrong), 401)
    # 4 lần sai chưa khóa; đăng nhập đúng đặt lại bộ đếm.
    assert _login(site, _fresh(site)).status_code == 200
    for _ in range(4):
        _assert_error_shape(_fresh(site).post("/api/auth/login", json=wrong), 401)
    assert _login(site, _fresh(site)).status_code == 200
    # Lần sai thứ 5 vẫn trả 401 (khóa áp từ lần kế tiếp), đúng thông tin → 429.
    for _ in range(5):
        _assert_error_shape(_fresh(site).post("/api/auth/login", json=wrong), 401)
    locked = _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": _now_code(site)})
    body = _assert_error_shape(locked, 429)
    assert "15 phút" in body["error"]
    assert "retry-after" not in locked.headers  # hợp đồng hiện tại: phút nằm trong error
    _assert_error_shape(_fresh(site).post("/api/auth/login", json=wrong), 429)
    site["clock"]["now"] += 899
    _assert_error_shape(_fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": _now_code(site)}), 429)
    site["clock"]["now"] += 2
    assert _login(site, _fresh(site)).status_code == 200


def test_a9_ip_lock_threshold_exact_and_reauth(site):
    headers = _signed_in(site)
    ghost = {"username": "khong-co", "password": "sai", "code": "123456"}
    for _ in range(19):
        _assert_error_shape(_fresh(site).post("/api/auth/login", json=ghost), 401)
    assert _login(site, _fresh(site)).status_code == 200  # 19 < 20: chưa chặn
    _assert_error_shape(_fresh(site).post("/api/auth/login", json=ghost), 401)
    blocked = _login(site, _fresh(site))
    body = _assert_error_shape(blocked, 429)
    assert "địa chỉ này" in body["error"]
    # Giới hạn IP áp cả re-auth: đổi mật khẩu đúng cũng 429.
    reauth = site["client"].post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": _code(site)})
    _assert_error_shape(reauth, 429)
    site["clock"]["now"] += 901
    assert _login(site, _fresh(site)).status_code == 200


# ================================================================== PASSWORD
def test_a9_password_policy_boundaries_via_api(site):
    headers = _signed_in(site)
    client = site["client"]
    # 11 ký tự → 400 độ dài; 12 ký tự nhưng 5 ký tự phân biệt → 400 đơn giản.
    short = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "a1b2c3d4e5f", "code": _code(site)})
    assert "ít nhất 12" in _assert_error_shape(short, 400)["error"]
    simple = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "abcdeabcdeab", "code": _code(site)})
    assert "đơn giản" in _assert_error_shape(simple, 400)["error"]
    # Đúng biên 12 ký tự / 6 phân biệt → qua; mật khẩu yếu không đốt mã 2FA.
    code = _code(site)
    weak = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "ngan", "code": code})
    _assert_error_shape(weak, 400)
    edge = client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": "abcdef123456", "code": code})
    assert edge.status_code == 200, edge.text
    assert set(edge.json()) == {"ok", "other_sessions_closed"}
    # Biên độ dài trường: new 200 qua được policy, 201 → 422; code 13 → 422.
    long_ok = client.post("/api/auth/password", headers=headers, json={
        "current": "abcdef123456", "new": "Ab3-xY9z" * 25, "code": _code(site)})
    assert long_ok.status_code == 200, long_ok.text
    _assert_error_shape(client.post("/api/auth/password", headers=headers, json={
        "current": "Ab3-xY9z" * 25, "new": "x" * 201, "code": _code(site)}), 422)
    _assert_error_shape(client.post("/api/auth/password", headers=headers, json={
        "current": "Ab3-xY9z" * 25, "new": NEW_PASSWORD, "code": "1" * 13}), 422)
    # Mã dạng recovery (14 ký tự) không dùng được ở re-auth: 422 theo max_length.
    _assert_error_shape(client.post("/api/auth/password", headers=headers, json={
        "current": "Ab3-xY9z" * 25, "new": NEW_PASSWORD, "code": "ABCD-EFGH-JKMN"}), 422)
    # 422 không đốt mã: thử lại cùng mã với body đúng phải qua.
    code2 = _code(site)
    _assert_error_shape(client.post("/api/auth/password", headers=headers, json={
        "current": "Ab3-xY9z" * 25, "new": NEW_PASSWORD, "code": 123456}), 422)
    retry = client.post("/api/auth/password", headers=headers, json={
        "current": "Ab3-xY9z" * 25, "new": NEW_PASSWORD, "code": code2})
    assert retry.status_code == 200, retry.text


def test_a9_password_change_drops_others_and_same_password_allowed(site):
    headers = _signed_in(site)
    others = [_fresh(site), _fresh(site)]
    for other in others:
        assert _login(site, other).status_code == 200
    changed = site["client"].post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": _code(site)})
    assert changed.status_code == 200
    assert changed.json() == {"ok": True, "other_sessions_closed": 2}
    for other in others:
        _assert_error_shape(other.get("/api/auth/me"), 401)
    assert site["client"].get("/api/auth/me").status_code == 200
    # Đổi sang đúng mật khẩu hiện tại: vẫn 200 (không có luật cấm trùng).
    same = site["client"].post("/api/auth/password", headers=headers, json={
        "current": NEW_PASSWORD, "new": NEW_PASSWORD, "code": _code(site)})
    assert same.status_code == 200 and same.json()["other_sessions_closed"] == 0
    # Mật khẩu cũ chết ở login; mật khẩu mới sống.
    _assert_error_shape(_login(site, _fresh(site), password=PASSWORD), 401)
    assert _login(site, _fresh(site), password=NEW_PASSWORD).status_code == 200


def test_a9_password_change_locked_account_is_429(site):
    headers = _signed_in(site)
    for _ in range(5):
        response = site["client"].post("/api/auth/password", headers=headers, json={
            "current": "sai", "new": NEW_PASSWORD, "code": _code(site)})
        _assert_error_shape(response, 403)
    locked = site["client"].post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": _now_code(site)})
    _assert_error_shape(locked, 429)
    site["clock"]["now"] += 901
    assert site["client"].post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": _code(site)}).status_code == 200


# ================================================================== TOTP ROTATION
def test_a9_totp_begin_shape_and_second_begin_replaces_pending(site):
    headers = _signed_in(site)
    client = site["client"]
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    assert begun.status_code == 200, begun.text
    body = begun.json()
    assert set(body) == {"secret", "uri", "next"}
    assert re.fullmatch(r"[A-Z2-7]{32}", body["secret"])
    assert body["uri"].startswith("otpauth://totp/Kite:han?")
    assert f"secret={body['secret']}" in body["uri"]
    assert "digits=6" in body["uri"] and "period=30" in body["uri"]
    assert body["secret"] not in _audit_text(site)
    assert body["secret"] not in client.get("/api/settings/security").text
    # Begin lần hai (mã tươi) thay pending: secret cũ không confirm được nữa.
    begun2 = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    assert begun2.status_code == 200 and begun2.json()["secret"] != body["secret"]
    _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(body["secret"], site["clock"]["now"])}), 400)
    confirmed = client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(begun2.json()["secret"], site["clock"]["now"])})
    assert confirmed.status_code == 200, confirmed.text


def test_a9_totp_confirm_lock_boundary_and_pending_survives(site):
    headers = _signed_in(site)
    client = site["client"]
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    new_secret = begun.json()["secret"]
    # 4 mã sai → 400 từng lần, mã đúng vẫn qua (chưa khóa, pending còn).
    for _ in range(4):
        _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers, json={
            "code": _wrong_code(site, new_secret)}), 400)
    confirmed = client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirmed.status_code == 200, confirmed.text
    # Vòng hai: 5 mã sai → khóa; mã đúng bị 429; hết khóa pending vẫn confirm được.
    begun2 = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site, new_secret)})
    secret2 = begun2.json()["secret"]
    for _ in range(5):
        _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers, json={
            "code": _wrong_code(site, secret2)}), 400)
    _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(secret2, site["clock"]["now"])}), 429)
    site["clock"]["now"] += 901
    assert client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(secret2, site["clock"]["now"])}).status_code == 200


def test_a9_totp_confirm_success_contract(site):
    headers = _signed_in(site)
    client = site["client"]
    # Bộ mã khôi phục cũ (trước rotation) để kiểm tra nó chết sau confirm.
    made = client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    old_codes = made.json()["recovery_codes"]
    other = _fresh(site)
    assert _login(site, other).status_code == 200
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    new_secret = begun.json()["secret"]
    confirmed = client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(new_secret, site["clock"]["now"])})
    assert confirmed.status_code == 200, confirmed.text
    body = confirmed.json()
    assert set(body) == {"ok", "recovery_codes", "other_sessions_closed", "next"}
    assert body["ok"] is True and body["other_sessions_closed"] == 1
    codes = body["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert all(RECOVERY_RE.fullmatch(c) for c in codes)
    assert new_secret not in confirmed.text and SECRET not in confirmed.text
    _assert_error_shape(other.get("/api/auth/me"), 401)
    # Khóa cũ + mã khôi phục cũ chết; khóa mới + mã mới sống.
    _assert_error_shape(_login(site, _fresh(site)), 401)
    _assert_error_shape(_fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": old_codes[0]}), 401)
    assert _login(site, _fresh(site), code=_code(site, new_secret)).status_code == 200
    assert _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": codes[0]}).status_code == 200
    assert client.get("/api/settings/security").json()["recovery_codes_left"] == 9


def test_a9_totp_confirm_generation_failure_is_503_and_pending_survives(site, monkeypatch):
    headers = _signed_in(site)
    client = site["client"]
    other = _fresh(site)
    assert _login(site, other).status_code == 200
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    new_secret = begun.json()["secret"]

    def boom(*_a, **_k):
        raise RuntimeError("degenerate rng")

    monkeypatch.setattr(sec, "new_recovery_codes", boom)
    failed = client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(new_secret, site["clock"]["now"])})
    _assert_error_shape(failed, 503)
    monkeypatch.undo()
    # Pending còn nguyên, khóa cũ còn sống, phiên khác không bị đóng.
    assert client.get("/api/settings/security").json()["totp_rotation_pending"] is True
    assert other.get("/api/auth/me").status_code == 200
    assert _login(site, _fresh(site)).status_code == 200
    assert client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(new_secret, site["clock"]["now"])}).status_code == 200


def test_a9_totp_cancel_contract(site):
    headers = _signed_in(site)
    client = site["client"]
    idle = client.post("/api/auth/totp/cancel", headers=headers)
    assert idle.json() == {"ok": True, "cancelled": False}
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    secret = begun.json()["secret"]
    cancelled = client.post("/api/auth/totp/cancel", headers=headers)
    assert cancelled.json() == {"ok": True, "cancelled": True}
    assert client.get("/api/settings/security").json()["totp_rotation_pending"] is False
    _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers, json={
        "code": sec.totp_now(secret, site["clock"]["now"])}), 400)
    # Khóa đang hoạt động không bị cancel chạm tới.
    assert _login(site, _fresh(site)).status_code == 200
    # Confirm không có pending → 400; code 13 ký tự → 422.
    _assert_error_shape(client.post("/api/auth/totp/confirm", headers=headers,
                                    json={"code": "1" * 13}), 422)


# ================================================================== RECOVERY
def test_a9_recovery_codes_endpoint_contract(site):
    headers = _signed_in(site)
    client = site["client"]
    # Trường lạ bị bỏ qua ở route body thủ công này (khác notifications/limits).
    made = client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site), "la": 1})
    assert made.status_code == 200, made.text
    body = made.json()
    assert set(body) == {"ok", "recovery_codes", "count", "other_sessions_closed", "next"}
    assert body["count"] == 10 and len(body["recovery_codes"]) == 10
    assert all(RECOVERY_RE.fullmatch(c) for c in body["recovery_codes"])
    for code_value in body["recovery_codes"]:
        assert sec.recovery_digest(code_value) not in made.text
        assert code_value not in _audit_text(site)
    # Chuỗi rỗng là re-auth sai (403), không phải thiếu trường (400).
    _assert_error_shape(client.post("/api/settings/recovery-codes", headers=headers,
                                    json={"password": "", "code": ""}), 403)
    # Body không phải object / JSON hỏng → 400.
    _assert_error_shape(client.post("/api/settings/recovery-codes", headers=headers,
                                    json=[1, 2]), 400)
    _assert_error_shape(client.post("/api/settings/recovery-codes",
                                    headers={**headers, "Content-Type": "application/json"},
                                    content=b"{hong"), 400)


def test_a9_recovery_surrogate_password_is_403_and_counts(site):
    """B1: mật khẩu surrogate là mật khẩu sai — 403 + đếm khóa, không 400 codec."""
    assert sec.verify_password(sec.hash_password(PASSWORD), "abc" + SUR) is False
    assert sec.password_problem("mat-khau-dai-123" + SUR) is not None
    headers = _signed_in(site)
    for _ in range(5):
        response = _raw(site["client"], "POST", "/api/settings/recovery-codes",
                        {"password": "abc" + SUR + "def", "code": "123456"}, headers)
        _assert_error_shape(response, 403)
    locked = site["client"].post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _now_code(site)})
    _assert_error_shape(locked, 429)


def test_a9_recovery_generation_failure_is_503_old_codes_survive(site, monkeypatch):
    headers = _signed_in(site)
    client = site["client"]
    made = client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    old_codes = made.json()["recovery_codes"]
    other = _fresh(site)
    assert _login(site, other).status_code == 200

    def boom(*_a, **_k):
        raise RuntimeError("degenerate rng")

    monkeypatch.setattr(sec, "new_recovery_codes", boom)
    code = _code(site)
    failed = client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": code})
    _assert_error_shape(failed, 503)
    monkeypatch.undo()
    # Mã 2FA đã tiêu ở re-auth (dùng lại → 403); bộ mã cũ + phiên khác nguyên vẹn.
    _assert_error_shape(client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": code}), 403)
    assert other.get("/api/auth/me").status_code == 200
    assert client.get("/api/settings/security").json()["recovery_codes_left"] == 10
    assert _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": old_codes[0]}).status_code == 200


def test_a9_recovery_login_variants_spend_once(site):
    headers = _signed_in(site)
    made = site["client"].post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    codes = made.json()["recovery_codes"]
    variants = [codes[0].lower().replace("-", ""), codes[1].replace("-", " "),
                f" {codes[2].lower()} "]
    for variant in variants:
        assert _fresh(site).post("/api/auth/login", json={
            "username": "han", "password": PASSWORD, "code": variant}).status_code == 200
    assert site["client"].get("/api/settings/security").json()["recovery_codes_left"] == 7
    # Dùng lại (kể cả viết đúng dạng gốc) → 401; sai mật khẩu không đốt mã.
    _assert_error_shape(_fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": codes[0]}), 401)
    _assert_error_shape(_fresh(site).post("/api/auth/login", json={
        "username": "han", "password": "sai", "code": codes[3]}), 401)
    assert site["client"].get("/api/settings/security").json()["recovery_codes_left"] == 7
    assert _fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": codes[3]}).status_code == 200
    # Audit ghi login_recovery, không ghi mã; TOTP vẫn đăng nhập được sau recovery.
    actions = [r["action"] for r in site["store"].audit_rows(500)]
    assert "login_recovery" in actions
    assert _login(site, _fresh(site)).status_code == 200


def test_a9_security_status_shape(site):
    headers = _signed_in(site)
    status = site["client"].get("/api/settings/security")
    assert status.json() == {"totp_enabled": True, "totp_rotation_pending": False,
                             "recovery_codes_left": 0}
    site["client"].post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    status = site["client"].get("/api/settings/security").json()
    assert status["recovery_codes_left"] == 10
    assert isinstance(status["totp_enabled"], bool)
    assert isinstance(status["totp_rotation_pending"], bool)
    assert isinstance(status["recovery_codes_left"], int)


# ================================================================== DRIFT MATRIX
def test_a9_drift_matrix_auth_settings_routes(site):
    """Phiên đổi trình duyệt: chỉ đường re-auth + logout ghi được; còn lại 403."""
    login = site["client"].post("/api/auth/login", headers={"User-Agent": "TrinhDuyetA/1.0"},
                                 json={"username": "han", "password": PASSWORD,
                                       "code": _code(site)})
    assert login.status_code == 200, login.text
    headers = {"X-CSRF-Token": login.json()["csrf"], "User-Agent": "TrinhDuyetB/2.0"}
    client = site["client"]
    # Đọc vẫn được khi drift.
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    assert client.get("/api/settings/security", headers=headers).status_code == 200
    # Ghi ngoài REAUTH_PATHS → 403 drift (kể cả cancel/logout-others/recovery).
    blocked = [
        ("post", "/api/auth/logout-others", None),
        ("post", "/api/auth/totp/cancel", None),
        ("post", "/api/settings/recovery-codes", {"password": PASSWORD, "code": _now_code(site)}),
        ("put", "/api/settings/notifications", {"enabled": False}),
        ("put", "/api/settings/limits", {"system": {"daily_usd": 1}}),
        ("post", "/api/settings/ntfy/test", None),
    ]
    for method, path, body in blocked:
        response = client.request(method, path, headers=headers, json=body)
        body_out = _assert_error_shape(response, 403)
        assert "đổi địa chỉ IP hoặc trình duyệt" in body_out["error"], (method, path)
    # Confirm được phép khi drift nhưng KHÔNG nhận fingerprint mới.
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    assert begun.status_code == 200, begun.text  # begin re-auth đúng → nhận UA mới
    # Sau begin (re-auth thành công) drift đã hết: ghi thường qua được.
    assert client.post("/api/auth/totp/cancel", headers=headers).status_code == 200
    # Logout luôn qua được kể cả khi drift (đăng nhập lại UA A rồi gọi bằng UA B).
    relogin = _fresh(site)
    login2 = relogin.post("/api/auth/login", headers={"User-Agent": "TrinhDuyetA/1.0"},
                          json={"username": "han", "password": PASSWORD, "code": _code(site)})
    out = relogin.post("/api/auth/logout", headers={
        "X-CSRF-Token": login2.json()["csrf"], "User-Agent": "TrinhDuyetB/2.0"})
    assert out.status_code == 200


# ================================================================== NOTIFICATIONS
def test_a9_notifications_contract_details(site):
    headers = _signed_in(site)
    client = site["client"]
    status = client.get("/api/settings/notifications")
    assert status.json() == {"enabled": False, "near_cap_pct": 80.0}
    assert isinstance(status.json()["near_cap_pct"], float)
    # URL có query / http / khoảng trắng quanh: split_url chấp nhận, lưu được.
    for url in (f"{NTFY_URL}?x=1", f"http://ntfy.example.test/{NTFY_TOPIC}",
                f"  {NTFY_URL}  "):
        response = client.put("/api/settings/notifications", headers=headers,
                              json={"enabled": True, "url": url})
        assert response.status_code == 200, (url, response.text)
        assert NTFY_TOPIC not in response.text
    # Biên pct: 100 qua, 100.0001 → 400, -0.0 là 0.
    assert client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "near_cap_pct": 100}).status_code == 200
    _assert_error_shape(client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "near_cap_pct": 100.0001}), 400)
    zero = client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "near_cap_pct": -0.0})
    assert zero.status_code == 200 and zero.json()["near_cap_pct"] == 0.0
    # JSON thô NaN / 1e999 → 400 "phải là số", không 500.
    for raw_body in (b'{"enabled": true, "near_cap_pct": NaN}',
                     b'{"enabled": true, "near_cap_pct": 1e999}'):
        response = client.put("/api/settings/notifications", content=raw_body,
                              headers={**headers, "Content-Type": "application/json"})
        _assert_error_shape(response, 400)
    # Tắt kèm url rác: url bị bỏ qua khi tắt (200); pct ngoài khoảng vẫn 400.
    disabled = client.put("/api/settings/notifications", headers=headers, json={
        "enabled": False, "url": "khong-phai-url"})
    assert disabled.status_code == 200 and set(disabled.json()) == {"enabled", "backup"}
    _assert_error_shape(client.put("/api/settings/notifications", headers=headers, json={
        "enabled": False, "near_cap_pct": 101}), 400)
    # Bật lại không gửi URL: dùng lại secret đã lưu; pct giữ nguyên 0.
    again = client.put("/api/settings/notifications", headers=headers, json={"enabled": True})
    assert again.status_code == 200 and again.json()["near_cap_pct"] == 0.0


def test_a9_notifications_surrogate_field_name_is_clean_400(site):
    """B1: tên trường lạ chứa surrogate → 400 rõ nghĩa, không thông điệp codec."""
    headers = _signed_in(site)
    response = _raw(site["client"], "PUT", "/api/settings/notifications",
                    {"enabled": True, "x" + SUR: 1}, headers)
    body = _assert_error_shape(response, 400)
    assert "codec" not in body["error"] and "không sửa được trường" in body["error"]
    # URL surrogate: topic ngoài bảng chữ cái ntfy → 400 rõ, config không đổi.
    before = site["config"].read_bytes()
    response = _raw(site["client"], "PUT", "/api/settings/notifications",
                    {"enabled": True, "url": "https://ntfy.sh/topic" + SUR}, headers)
    _assert_error_shape(response, 400)
    assert site["config"].read_bytes() == before


def test_a9_notifications_save_failure_keeps_old_secret(site, monkeypatch):
    """B4: lưu config hỏng → 409 và secret cũ nguyên vẹn (URL mới không lén có hiệu lực)."""
    headers = _signed_in(site)
    client = site["client"]
    assert client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": NTFY_URL, "near_cap_pct": 55}).status_code == 200
    secret_path = site["path"] / "secrets" / "ntfy_url"
    assert wk.read_secret(secret_path, site["ctx"].sealer) == NTFY_URL
    config_before = site["config"].read_bytes()

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ss, "_save_raw", boom)
    failed = client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": "https://ntfy.sh/a9-topic-moi-456"})
    _assert_error_shape(failed, 409)
    monkeypatch.undo()
    assert wk.read_secret(secret_path, site["ctx"].sealer) == NTFY_URL
    assert site["config"].read_bytes() == config_before
    assert client.get("/api/settings/notifications").json() == {
        "enabled": True, "near_cap_pct": 55.0}


def test_a9_notifications_first_enable_failure_leaves_no_secret(site, monkeypatch):
    headers = _signed_in(site)
    secret_path = site["path"] / "secrets" / "ntfy_url"
    assert not secret_path.exists()

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(ss, "_save_raw", boom)
    failed = site["client"].put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": NTFY_URL})
    _assert_error_shape(failed, 409)
    monkeypatch.undo()
    assert not secret_path.exists()
    assert site["client"].get("/api/settings/notifications").json()["enabled"] is False


def test_a9_ntfy_test_missing_secret_file_is_400(site):
    headers = _signed_in(site)
    client = site["client"]
    assert client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": NTFY_URL}).status_code == 200
    (site["path"] / "secrets" / "ntfy_url").unlink()
    response = client.post("/api/settings/ntfy/test", headers=headers)
    _assert_error_shape(response, 400)
    assert NTFY_TOPIC not in response.text


# ================================================================== LIMITS
def test_a9_limits_shapes_exact(site):
    headers = _signed_in(site)
    client = site["client"]
    listed = client.get("/api/settings/limits")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert set(body) == {"providers", "system", "progress"}
    for row in body["providers"]:
        assert set(row) == {"id", "adapter", "label", "relay", "kaggle",
                            "daily_usd", "monthly_usd", "kaggle_quota_hours"}
    assert set(body["system"]) == {"daily_usd", "monthly_usd", "kaggle_quota_hours",
                                   "warn_pct", "corrupt"}
    assert set(body["progress"]) == {"spend_month_usd", "monthly_cap_usd", "spend_month_pct",
                                     "kaggle_used_hours", "kaggle_quota_hours",
                                     "kaggle_pct_used", "warn_pct", "at_warn"}
    assert body["progress"]["spend_month_pct"] is None  # chưa có trần tháng
    assert body["progress"]["kaggle_pct_used"] is None
    updated = client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 9}], "system": {"monthly_usd": 100}})
    assert updated.status_code == 200, updated.text
    assert set(updated.json()) == {"updated", "backup", "note", "system"}
    assert updated.json()["updated"] == [{"id": "a9-relay", "daily_usd": 9.0}]
    assert "khởi động lại" in updated.json()["note"]
    assert "chưa áp dụng trần toàn hệ" in updated.json()["note"]
    from pathlib import Path
    assert Path(updated.json()["backup"]).is_file()
    progress = client.get("/api/settings/limits").json()["progress"]
    assert progress["spend_month_pct"] == 0.0 and progress["at_warn"] is False
    # Trần tháng 0: pct null (trần 0 là chốt cứng, không vẽ thanh), chưa chi → không cảnh báo.
    client.put("/api/settings/limits", headers=headers, json={"system": {"monthly_usd": 0}})
    progress = client.get("/api/settings/limits").json()["progress"]
    assert progress["spend_month_pct"] is None and progress["at_warn"] is False


def test_a9_limits_duplicate_and_id_only_entries(site):
    headers = _signed_in(site)
    client = site["client"]
    dup = client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 7}, {"id": "a9-relay", "daily_usd": 8}]})
    assert dup.status_code == 200, dup.text
    assert dup.json()["updated"] == [{"id": "a9-relay", "daily_usd": 7.0},
                                     {"id": "a9-relay", "daily_usd": 8.0}]
    rows = {r["id"]: r for r in client.get("/api/settings/limits").json()["providers"]}
    assert rows["a9-relay"]["daily_usd"] == 8.0  # lần cuối thắng
    noop = client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay"}]})
    assert noop.status_code == 200 and noop.json()["updated"] == [{"id": "a9-relay"}]
    assert noop.json()["backup"] is not None
    rows = {r["id"]: r for r in client.get("/api/settings/limits").json()["providers"]}
    assert rows["a9-relay"]["daily_usd"] == 8.0


def test_a9_limits_validation_atomicity(site):
    headers = _signed_in(site)
    client = site["client"]
    config_before = site["config"].read_bytes()
    # Worker hợp lệ + system hỏng → 400, worker không bị áp.
    _assert_error_shape(client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 42}],
        "system": {"warn_pct": 101}}), 400)
    # [hợp lệ, không hợp lệ] → 400, mục hợp lệ không bị áp.
    _assert_error_shape(client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 43},
                      {"id": "khong-co", "daily_usd": 1}]}), 400)
    assert site["config"].read_bytes() == config_before
    assert not (site["path"] / "settings-limits.json").exists()
    # JSON thô NaN/1e999 → 400; số khổng lồ hữu hạn 1e308 → lưu được.
    for raw_body in (b'{"system": {"daily_usd": NaN}}', b'{"system": {"daily_usd": 1e999}}',
                     b'{"providers": [{"id": "a9-relay", "daily_usd": Infinity}]}'):
        response = client.put("/api/settings/limits", content=raw_body,
                              headers={**headers, "Content-Type": "application/json"})
        _assert_error_shape(response, 400)
    huge = client.put("/api/settings/limits", headers=headers, json={
        "system": {"daily_usd": 1e308}})
    assert huge.status_code == 200 and huge.json()["system"]["daily_usd"] == 1e308


def test_a9_limits_apply_failure_rolls_back_everything(site, monkeypatch):
    """B3: lỗi khi áp worker thứ hai → 409, worker 1 + system đều về trạng thái cũ."""
    headers = _signed_in(site)
    client = site["client"]
    real_set_limits = ss.set_limits
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_set_limits(*args, **kwargs)

    monkeypatch.setattr(ss, "set_limits", flaky)
    failed = client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 42},
                      {"id": "kaggle-han", "kaggle_quota_hours": 45}],
        "system": {"daily_usd": 3}})
    _assert_error_shape(failed, 409)
    monkeypatch.undo()
    body = client.get("/api/settings/limits").json()
    rows = {r["id"]: r for r in body["providers"]}
    assert rows["a9-relay"]["daily_usd"] == 5.0
    assert rows["kaggle-han"]["kaggle_quota_hours"] == 30.0
    assert body["system"]["daily_usd"] is None


def test_a9_limits_system_file_is_directory(site):
    """B2: settings-limits.json là thư mục → GET corrupt=true, PUT 409, không .tmp sót."""
    headers = _signed_in(site)
    client = site["client"]
    target = site["path"] / "settings-limits.json"
    target.mkdir()
    listed = client.get("/api/settings/limits")
    assert listed.status_code == 200
    assert listed.json()["system"]["corrupt"] is True
    assert listed.json()["system"]["warn_pct"] == 80.0
    failed = client.put("/api/settings/limits", headers=headers, json={
        "system": {"daily_usd": 3}})
    _assert_error_shape(failed, 409)
    assert not (site["path"] / "settings-limits.json.tmp").exists()
    target.rmdir()
    repaired = client.put("/api/settings/limits", headers=headers, json={
        "system": {"daily_usd": 3}})
    assert repaired.status_code == 200 and repaired.json()["system"]["corrupt"] is False


def test_a9_limits_surrogate_field_names_are_clean_400(site):
    headers = _signed_in(site)
    client = site["client"]
    for payload in ({"system": {"y" + SUR: 1}}, {"z" + SUR: 1},
                    {"providers": [{"id": "a9-relay", "w" + SUR: 1}]}):
        response = _raw(client, "PUT", "/api/settings/limits", payload, headers)
        body = _assert_error_shape(response, 400)
        assert "codec" not in body["error"], body
    response = _raw(client, "PUT", "/api/settings/limits",
                    {"providers": [{"id": "a9" + SUR, "daily_usd": 1}]}, headers)
    body = _assert_error_shape(response, 400)
    assert "không có worker" in body["error"] and "codec" not in body["error"]


# ================================================================== BACKUP / SETTINGS
def test_a9_backup_contract(site):
    headers = _signed_in(site)
    client = site["client"]
    client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": NTFY_URL})
    backup = client.get("/api/settings/backup")
    assert backup.status_code == 200, backup.text
    assert "application/json" in backup.headers["content-type"]
    assert backup.headers["content-disposition"] == \
        'attachment; filename="kite-config-redacted.json"'
    payload = backup.json()
    assert payload["notify"] == {"configured": True, "near_cap_pct": 80.0}
    relay = next(p for p in payload["providers"] if p["id"] == "a9-relay")
    assert relay["secrets"] == {"api_key": "<reference-redacted>"}
    kaggle = next(p for p in payload["providers"] if p["id"] == "kaggle-han")
    assert kaggle["launch"]["token"] in ("per-launch", "kaggle-secret")  # chế độ, không phải secret
    assert "file:" not in backup.text and "env:" not in backup.text
    assert str(site["path"]) not in backup.text
    for marker in _markers(site):
        assert marker not in backup.text, marker


def test_a9_settings_shape_and_memory_degrade(site, monkeypatch):
    """B5: memory_show hỏng → GET /api/settings vẫn 200, chat_preferences=[]."""
    _signed_in(site)
    client = site["client"]
    body = client.get("/api/settings").json()
    assert set(body) == {"ntfy", "gateway", "version", "state_dir",
                         "confirm_codes_on_web", "chat_preferences"}
    assert set(body["gateway"]) == {"host", "port", "public_url"}
    assert isinstance(body["version"], dict) and "commit" in body["version"]
    assert isinstance(body["chat_preferences"], list)

    async def boom(repo=""):
        raise RuntimeError("memory boom")

    monkeypatch.setattr(site["ops"], "memory_show", boom)
    degraded = client.get("/api/settings")
    assert degraded.status_code == 200, degraded.text
    assert degraded.json()["chat_preferences"] == []
    assert degraded.json()["gateway"] == body["gateway"]

    async def vboom(repo=""):
        raise ValueError("memory value")

    monkeypatch.setattr(site["ops"], "memory_show", vboom)
    degraded = client.get("/api/settings")
    assert degraded.status_code == 200 and degraded.json()["chat_preferences"] == []
    assert "memory value" not in degraded.text

    async def weird(repo=""):
        return {"chat": "khong-phai-list"}

    monkeypatch.setattr(site["ops"], "memory_show", weird)
    assert client.get("/api/settings").json()["chat_preferences"] == []


def test_a9_settings_git_head_failure_degrades(site, monkeypatch):
    _signed_in(site)
    from poc.kaggle_worker.web import app as app_module

    def boom(_repo):
        raise OSError("git missing")

    monkeypatch.setattr(app_module, "_git_head", boom)
    response = site["client"].get("/api/settings")
    assert response.status_code == 200, response.text
    assert "commit" in response.json()["version"]


def test_a9_corrupt_config_matrix(site):
    headers = _signed_in(site)
    client = site["client"]
    site["config"].write_text("{hong json", encoding="utf-8")
    # Route cần config → 400 ConfigError; bề mặt auth vẫn sống.
    for method, path, body in (
            ("get", "/api/settings", None),
            ("get", "/api/settings/notifications", None),
            ("get", "/api/settings/backup", None),
            ("get", "/api/settings/limits", None),
            ("put", "/api/settings/notifications", {"enabled": True, "url": NTFY_URL}),
            ("put", "/api/settings/limits", {"system": {"daily_usd": 1}}),
            ("put", "/api/settings/limits", {"providers": [{"id": "a9-relay", "daily_usd": 1}]}),
            ("post", "/api/settings/ntfy/test", None)):
        _assert_error_shape(client.request(method, path, headers=headers, json=body), 400)
    assert client.get("/api/settings/security").status_code == 200
    assert client.get("/api/auth/me").status_code == 200
    assert client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)}).status_code == 200
    assert client.post("/api/auth/password", headers=headers, json={
        "current": PASSWORD, "new": NEW_PASSWORD, "code": _code(site)}).status_code == 200
    assert _login(site, _fresh(site), password=NEW_PASSWORD).status_code == 200
    # PUT hỏng không ghi gì: file system limits không xuất hiện.
    assert not (site["path"] / "settings-limits.json").exists()


def test_a9_surrogate_config_value_is_clean_400(site):
    """B7: giá trị config chứa surrogate đơn → 400 rõ nghĩa, không 500/codec."""
    _signed_in(site)
    client = site["client"]
    raw = json.loads(site["config"].read_text())
    raw["providers"][1]["label"] = "nhan" + SUR
    site["config"].write_text(json.dumps(raw, ensure_ascii=True))
    # Limits mang label ra response → 400 rõ nghĩa thay vì 500/codec.
    body = _assert_error_shape(client.get("/api/settings/limits"), 400)
    assert "codec" not in body["error"] and "ký tự không hợp lệ" in body["error"]
    # Backup redact bỏ hẳn label: 200 và giá trị surrogate không lọt ra.
    backup = client.get("/api/settings/backup")
    assert backup.status_code == 200 and "nhan" not in backup.text
    relay = next(p for p in backup.json()["providers"] if p["id"] == "a9-relay")
    assert "label" not in relay
    # Bề mặt không mang chuỗi config vẫn sống.
    assert client.get("/api/auth/me").status_code == 200
    assert client.get("/api/settings/security").status_code == 200


# ================================================================== METHODS / SHAPES / SECRETS
def test_a9_methods_unknown_paths_and_allow_header(site):
    headers = _signed_in(site)
    client = site["client"]
    for method, path, allow in (
            ("GET", "/api/auth/login", "POST"),
            ("DELETE", "/api/auth/me", "GET"),
            ("GET", "/api/auth/logout", "POST"),
            ("PUT", "/api/settings/security", "GET"),
            ("POST", "/api/settings/limits", "GET"),
            ("DELETE", "/api/settings/backup", "GET"),
            ("PATCH", "/api/settings/notifications", "GET")):
        response = client.request(method, path, headers=headers)
        _assert_error_shape(response, 405)
        assert allow in response.headers.get("allow", ""), (method, path, response.headers)
    for path in ("/api/auth/xyz", "/api/settings/xyz", "/api/auth/me/",
                 "/api/settings/limits/", "/api/auth/totp"):
        body = _assert_error_shape(client.get(path), 404)
        assert body["error"] == "không có API này"
    # Đường không tồn tại (kể cả method ghi) → 404, không 405 catch-all (A10).
    body = _assert_error_shape(client.post("/api/auth/login/", json={
        "username": "han", "password": PASSWORD, "code": _code(site)}), 404)
    assert body["error"] == "không có API này"
    # Chưa đăng nhập: mọi route auth/settings (trừ login) → 401 hình dạng {"error"}.
    anon = _fresh(site)
    for method, path in (("GET", "/api/auth/me"), ("POST", "/api/auth/logout"),
                         ("POST", "/api/auth/logout-others"), ("POST", "/api/auth/password"),
                         ("POST", "/api/auth/totp/begin"), ("POST", "/api/auth/totp/confirm"),
                         ("POST", "/api/auth/totp/cancel"), ("GET", "/api/settings"),
                         ("GET", "/api/settings/security"),
                         ("POST", "/api/settings/recovery-codes"),
                         ("GET", "/api/settings/notifications"),
                         ("PUT", "/api/settings/notifications"),
                         ("POST", "/api/settings/ntfy/test"),
                         ("GET", "/api/settings/backup"), ("GET", "/api/settings/limits"),
                         ("PUT", "/api/settings/limits")):
        _assert_error_shape(anon.request(method, path, json={}), 401)


def test_a9_no_secret_leaks_across_auth_settings(site, caplog):
    headers = _signed_in(site)
    client = site["client"]
    responses = []
    responses.append(client.get("/api/auth/me"))
    responses.append(client.get("/api/settings"))
    responses.append(client.get("/api/settings/security"))
    made = client.post("/api/settings/recovery-codes", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    codes = made.json()["recovery_codes"]
    digests = [sec.recovery_digest(c) for c in codes]
    responses.append(client.get("/api/settings/security"))
    responses.append(client.put("/api/settings/notifications", headers=headers, json={
        "enabled": True, "url": NTFY_URL}))
    responses.append(client.get("/api/settings/notifications"))
    responses.append(client.get("/api/settings/backup"))
    responses.append(client.get("/api/settings/limits"))
    responses.append(client.put("/api/settings/limits", headers=headers, json={
        "providers": [{"id": "a9-relay", "daily_usd": 9}], "system": {"daily_usd": 3}}))
    responses.append(client.post("/api/auth/password", headers=headers, json={
        "current": "sai", "new": NEW_PASSWORD, "code": _code(site)}))
    responses.append(_fresh(site).post("/api/auth/login", json={
        "username": "han", "password": PASSWORD, "code": "000000"}))
    begun = client.post("/api/auth/totp/begin", headers=headers, json={
        "password": PASSWORD, "code": _code(site)})
    pending_secret = begun.json()["secret"]
    responses.append(client.get("/api/settings/security"))
    responses.append(client.post("/api/auth/totp/cancel", headers=headers))
    responses.append(client.post("/api/auth/logout-others", headers=headers))
    markers = _markers(site, extra=[*codes, *digests, pending_secret])
    for response in responses:
        assert response.status_code < 500, response.text
        for marker in markers:
            assert marker not in response.text, (response.request.url.path, marker)
    # Secret đang chờ chỉ hiện ở response begin; mã khôi phục chỉ ở response sinh mã.
    assert pending_secret in begun.text
    assert all(c in made.text for c in codes)
    audit = _audit_text(site)
    for marker in markers:
        assert marker not in audit, marker
    for marker in markers:
        assert marker not in caplog.text, marker
    actions = {r["action"] for r in site["store"].audit_rows(500)}
    assert {"login", "reauth", "recovery_codes_regenerated", "ntfy_enabled",
            "limits_updated", "totp_begin", "totp_cancel", "logout_others"} <= actions
