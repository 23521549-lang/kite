"""Security S1 (vòng 3, Pha 4): tấn công thật vào xác thực — đăng nhập/TOTP/lockout/CSRF/phiên.

Mỗi test là một đòn tấn công ở tầng app (TestClient/ASGI, đồng hồ giả): dùng lại mã TOTP
qua các bề mặt (login ↔ reauth), cửa sổ mã cũ/tương lai, khóa tài khoản + khóa IP và mở lại
sau hạn, giả mạo X-Forwarded-For, quét CSRF trên TOÀN BỘ route ghi, cookie giả/sửa/drift,
WebSocket trình duyệt khi phiên drift, và các đòn song song (replay TOTP đồng thời, đoán
mật khẩu song song lách khóa). Route mới vòng 3 (browser/open, muse/*) được kiểm độc lập
ở đây, không dựa vào kết luận của lane trước.
"""

from __future__ import annotations

import asyncio
import json
import typing

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")
pytest.importorskip("httpx")

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class S1Ops(FakeOps):
    """FakeOps plus the experience routes the CSRF control pass walks into
    (the shared double never grew them; a 500 there would mask the CSRF
    verdict this file exists to prove)."""

    async def experience_distill(self, repo=""):
        return {"repo": repo, "proposal_id": "p-1"}

    async def experience_approve(self, proposal_id=""):
        return {"approved": proposal_id, "version": 1}

    async def experience_reject(self, proposal_id=""):
        return {"rejected": proposal_id}

    async def experience_show(self, repo=""):
        return {"repo": repo, "proposals": []}

    async def experience_diff(self, proposal_id=""):
        return {"diff": ""}

    async def improve_list(self, repo=""):
        return {"improvements": []}

    async def improve_approve(self, proposal_id=""):
        return {"approved": proposal_id}

    async def improve_reject(self, proposal_id=""):
        return {"rejected": proposal_id}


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
                     clock=lambda: clock["now"], events_every=0.05)
    client = TestClient(create_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "ops": ops, "gateway": gateway,
            "clock": clock, "path": tmp_path}


def code(site, offset=0, secret=SECRET):
    return sec.totp_code(secret, int(site["clock"]["now"] // 30) + offset)


def login(site, *, client=None, password=PASSWORD, offset=0, username="han", code_value=None, headers=None):
    client = client or site["client"]
    return client.post("/api/auth/login", headers=headers or {},
                       json={"username": username, "password": password,
                             "code": code(site, offset) if code_value is None else code_value})


def signed_in(site, *, client=None):
    response = login(site, client=client)
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}, response


def fresh_client(site):
    return TestClient(site["client"].app, base_url="https://testserver")


def cookie_pair(response) -> str:
    return response.headers["set-cookie"].split(";")[0]


# ---------------------------------------------------------------- TOTP windows & replay
def test_future_window_code_spends_the_current_one_too(site):
    assert login(site, offset=1).status_code == 200          # +1 drift window accepted once
    assert login(site, client=fresh_client(site), offset=0).status_code == 401   # current is now spent
    assert login(site, client=fresh_client(site), offset=1).status_code == 401   # and +1 cannot replay
    site["clock"]["now"] += 60
    assert login(site, client=fresh_client(site), offset=0).status_code == 200   # next counter works


def test_code_older_than_the_drift_window_is_refused(site):
    assert login(site, offset=-2).status_code == 401
    assert login(site, offset=-1).status_code == 200          # one step of drift still counts
    assert login(site, client=fresh_client(site), offset=-1).status_code == 401


def test_code_spent_at_login_cannot_be_replayed_for_reauth(site):
    headers, _ = signed_in(site)
    spent = code(site)
    change = site["client"].post("/api/auth/password", headers=headers,
                                 json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": spent})
    assert change.status_code == 403                          # same counter: refused at reauth too
    site["clock"]["now"] += 30
    change = site["client"].post("/api/auth/password", headers=headers,
                                 json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai",
                                       "code": code(site)})
    assert change.status_code == 200


def test_code_spent_in_reauth_cannot_sign_in(site):
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    reauth_code = code(site)
    change = site["client"].post("/api/auth/password", headers=headers,
                                 json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": reauth_code})
    assert change.status_code == 200
    replay = login(site, client=fresh_client(site), password="mat-khau-moi-rat-dai", code_value=reauth_code)
    assert replay.status_code == 401
    site["clock"]["now"] += 30
    assert login(site, client=fresh_client(site), password="mat-khau-moi-rat-dai").status_code == 200


def test_recovery_code_is_not_burned_by_a_wrong_password(site):
    codes = sec.new_recovery_codes()
    user = site["store"].user_by_name("han")
    site["store"].replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    assert login(site, password="sai-mat-khau", code_value=codes[0]).status_code == 401
    assert site["store"].recovery_codes_left(user.id) == 10   # wrong password spends nothing
    assert login(site, code_value=codes[0]).status_code == 200
    assert login(site, client=fresh_client(site), code_value=codes[0]).status_code == 401
    assert login(site, client=fresh_client(site), code_value=codes[0].lower().replace("-", "")).status_code == 401
    assert login(site, client=fresh_client(site), code_value=codes[1].lower()).status_code == 200


def test_recovery_regeneration_spends_the_reauth_code(site):
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    body = {"password": PASSWORD, "code": code(site)}
    first = site["client"].post("/api/settings/recovery-codes", headers=headers, json=body)
    assert first.status_code == 200 and len(first.json()["recovery_codes"]) == 10
    replay = site["client"].post("/api/settings/recovery-codes", headers=headers, json=body)
    assert replay.status_code == 403                          # the reauth code was spent by the first call
    site["clock"]["now"] += 30
    again = site["client"].post("/api/settings/recovery-codes", headers=headers,
                                json={"password": PASSWORD, "code": code(site)})
    assert again.status_code == 200


# ---------------------------------------------------------------- lockout & IP throttle
def test_lock_reopens_after_15_minutes_and_the_count_restarts(site):
    for _ in range(4):
        assert login(site, password="sai").status_code == 401
    assert login(site).status_code == 200                     # success clears the count
    site["clock"]["now"] += 30
    for _ in range(5):
        assert login(site, password="sai").status_code == 401
    assert login(site).status_code == 429                     # correct credentials still locked out
    site["clock"]["now"] += 899
    assert login(site).status_code == 429
    site["clock"]["now"] += 2
    assert login(site).status_code == 200                     # lock expired: back in
    site["clock"]["now"] += 30
    for _ in range(4):
        assert login(site, password="sai").status_code == 401
    assert login(site).status_code == 200                     # not one typo away from a fresh lock


def test_ip_limit_window_reopens(site):
    for _ in range(20):
        login(site, username="ai-do", password="x", code_value="1")
    assert login(site).status_code == 429                     # the address is blocked, account untouched
    site["clock"]["now"] += 901
    assert login(site).status_code == 200


def test_login_failures_do_not_say_which_factor_failed(site):
    wrong_user = login(site, username="nobody", password=PASSWORD, code_value="000000")
    wrong_password = login(site, password="sai-mat-khau", code_value=code(site))
    wrong_code = login(site, password=PASSWORD, code_value="000000")
    assert {wrong_user.status_code, wrong_password.status_code, wrong_code.status_code} == {401}
    assert wrong_user.json() == wrong_password.json() == wrong_code.json()
    assert "set-cookie" not in wrong_password.headers


def test_xff_spoofing_does_not_reset_the_ip_counter(site):
    # The TestClient peer is not loopback, so X-Forwarded-For must be ignored:
    # rotating the header cannot mint a fresh 20-try budget.
    for i in range(20):
        login(site, username="ai-do", password="x", code_value="1",
              headers={"X-Forwarded-For": f"10.0.0.{i}"})
    blocked = login(site, headers={"X-Forwarded-For": "10.9.9.9"})
    assert blocked.status_code == 429


def test_xff_last_entry_is_the_bucket_behind_a_loopback_proxy(site):
    async def run():
        transport = ASGITransport(app=site["client"].app, client=("127.0.0.1", 1234))
        async with AsyncClient(transport=transport, base_url="https://testserver") as client:
            for i in range(20):
                await client.post("/api/auth/login",
                                  headers={"X-Forwarded-For": f"1.1.1.{i}, 2.2.2.2"},
                                  json={"username": "ai-do", "password": "x", "code": "1"})
            same_bucket = await client.post(
                "/api/auth/login", headers={"X-Forwarded-For": "9.9.9.9, 2.2.2.2"},
                json={"username": "han", "password": PASSWORD, "code": code(site)})
            other_bucket = await client.post(
                "/api/auth/login", headers={"X-Forwarded-For": "3.3.3.3"},
                json={"username": "han", "password": PASSWORD, "code": code(site)})
            return same_bucket.status_code, other_bucket.status_code

    same, other = asyncio.run(run())
    assert same == 429      # attacker-prepended entries do not move the bucket (last entry wins)
    assert other == 200     # a different real client behind the same proxy is not blocked


def test_failures_count_across_login_and_reauth_surfaces(site):
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    for _ in range(3):
        assert login(site, client=fresh_client(site), password="sai").status_code == 401
    for _ in range(2):
        bad = site["client"].post("/api/auth/password", headers=headers,
                                  json={"current": "sai", "new": "mat-khau-moi-rat-dai", "code": code(site)})
        assert bad.status_code == 403
    assert login(site, client=fresh_client(site)).status_code == 429   # 3 + 2 = locked, one counter


def test_totp_confirm_guesses_lock_the_account(site):
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    begin = site["client"].post("/api/auth/totp/begin", headers=headers,
                                json={"password": PASSWORD, "code": code(site)})
    assert begin.status_code == 200
    new_secret = begin.json()["secret"]
    for _ in range(5):
        assert site["client"].post("/api/auth/totp/confirm", headers=headers,
                                   json={"code": "000000"}).status_code == 400
    locked = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                 json={"code": code(site, secret=new_secret)})
    assert locked.status_code == 429                          # even the right pending code waits out the lock
    site["clock"]["now"] += 901
    confirm = site["client"].post("/api/auth/totp/confirm", headers=headers,
                                  json={"code": code(site, secret=new_secret)})
    assert confirm.status_code == 200 and len(confirm.json()["recovery_codes"]) == 10
    site["clock"]["now"] += 30
    assert login(site, client=fresh_client(site)).status_code == 401    # old key is dead
    assert login(site, client=fresh_client(site), code_value=code(site, secret=new_secret)).status_code == 200


def test_password_change_guesses_lock_and_the_old_password_survives(site):
    headers, _ = signed_in(site)
    site["clock"]["now"] += 30
    for _ in range(5):
        bad = site["client"].post("/api/auth/password", headers=headers,
                                  json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": "000000"})
        assert bad.status_code == 403
    locked = site["client"].post("/api/auth/password", headers=headers,
                                 json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": code(site)})
    assert locked.status_code == 429
    site["clock"]["now"] += 901
    assert login(site, client=fresh_client(site)).status_code == 200    # password never changed


# ---------------------------------------------------------------- CSRF: every write route
def _dummy(annotation, depth=0):
    if depth > 4:
        return None
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)
    if origin is typing.Union or str(origin) == "types.UnionType":
        non_none = [a for a in args if a is not type(None)]
        return _dummy(non_none[0], depth + 1) if non_none else None
    if origin in (list, set, tuple):
        return []
    if origin is dict:
        return {}
    if isinstance(annotation, type):
        if issubclass(annotation, bool):
            return True
        if issubclass(annotation, int):
            return 1
        if issubclass(annotation, float):
            return 1.0
        if issubclass(annotation, str):
            return "xxxxxxxx"
        if hasattr(annotation, "model_fields"):
            return {name: _dummy(f.annotation, depth + 1)
                    for name, f in annotation.model_fields.items() if f.is_required()}
    if args and origin is not None:      # Literal[...] and friends
        return args[0]
    return "xxxxxxxx"


# Routes whose handler spends re-authentication tries: their with-CSRF control call
# would burn the account's failure budget mid-scan. They are covered by dedicated
# tests above; the no-CSRF pass still covers them (403 lands before re-auth).
REAUTH_CONTROL_SKIP = {"/api/auth/password", "/api/auth/totp/begin",
                       "/api/settings/recovery-codes", "/api/tasks/{task_id}/confirm-codes",
                       "/api/auth/logout", "/api/auth/logout-others"}


def _route_request(route: APIRoute, method: str):
    path = route.path
    for param in route.dependant.path_params:
        name = param.name
        annotation = param.field_info.annotation
        value = "session" if name == "path" else ("1" if annotation is int else "x")
        path = path.replace("{" + name + ":path}", value).replace("{" + name + "}", value)
    kwargs: dict = {}
    query = {p.name: "x" for p in route.dependant.query_params if p.field_info.is_required()}
    if query:
        kwargs["params"] = query
    json_body: dict = {}
    files: list = []
    for param in route.dependant.body_params:
        annotation = param.field_info.annotation
        if annotation is not None and getattr(annotation, "__name__", "") == "UploadFile":
            files.append((param.name, ("x.txt", b"x")))
        elif annotation is not None and typing.get_origin(annotation) is list and \
                getattr(typing.get_args(annotation)[0], "__name__", "") == "UploadFile":
            files.append((param.name, ("x.txt", b"x")))
        elif annotation is not None and hasattr(annotation, "model_fields"):
            json_body = _dummy(annotation)
        elif param.field_info.is_required():
            json_body[param.name] = _dummy(annotation)
    if files:
        kwargs["files"] = files
        if json_body:
            kwargs["data"] = json_body
    elif method in WRITE_METHODS:
        kwargs["json"] = json_body
    return path, kwargs


def _all_api_routes(app):
    """Every APIRoute the app serves, flattening included routers (this FastAPI
    keeps them as _IncludedRouter entries in app.routes — a plain isinstance
    scan silently misses every router-mounted route)."""
    found = []

    def walk(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                found.append(route)
            elif getattr(route, "original_router", None) is not None:
                walk(route.original_router.routes)

    walk(app.routes)
    return found


def test_every_write_route_refuses_missing_and_wrong_csrf(site):
    headers, _ = signed_in(site)
    client = site["client"]
    # No session at all: every API route (router-mounted ones included) is 401.
    stranger = fresh_client(site)
    for route in _all_api_routes(client.app):
        if not route.path.startswith("/api/") or route.path in ("/api/auth/login", "/api/health"):
            continue
        path, kwargs = _route_request(route, "GET")
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            response = stranger.request(method, path, **kwargs)
            assert response.status_code == 401, (method, path, response.status_code)
    # Only API routes carry the CSRF contract. The SPA catch-all
    # ("/{path:path}", an api_route since A7) also accepts write methods so
    # it can answer them itself — with 405, locked separately below — and
    # must not be swept here expecting a CSRF 403 (A10).
    routes = [(route, method) for route in _all_api_routes(client.app)
              for method in sorted(route.methods & WRITE_METHODS)
              if route.path.startswith("/api/") and route.path != "/api/auth/login"]
    assert len(routes) > 100, len(routes)
    ops_before, gateway_before = len(site["ops"].calls), len(site["gateway"].calls)
    failures = []
    for route, method in routes:
        path, kwargs = _route_request(route, method)
        for label, extra in (("missing", {}), ("wrong", {"X-CSRF-Token": "x" * 43})):
            response = client.request(method, path, headers=extra, **kwargs)
            if response.status_code != 403:
                failures.append((label, method, path, response.status_code, response.text[:120]))
    assert failures == [], failures
    assert len(site["ops"].calls) == ops_before and len(site["gateway"].calls) == gateway_before
    # Control: the same requests WITH the token get past the CSRF gate (they may
    # 400/404/409 on dummy data — but never die at the CSRF check itself).
    control_failures = []
    for route, method in routes:
        if route.path in REAUTH_CONTROL_SKIP:
            continue
        path, kwargs = _route_request(route, method)
        response = client.request(method, path, headers=headers, **kwargs)
        if response.status_code == 403 and "CSRF" in response.text:
            control_failures.append((method, path, response.text[:120]))
        if response.status_code == 401:
            control_failures.append((method, path, "session lost mid-scan"))
    assert control_failures == [], control_failures


def test_page_paths_refuse_writes_with_405(site):
    """Đường trang (SPA) không phải API ghi: mọi method ghi lên đường trang
    → 405 kèm Allow: GET, HEAD và envelope lỗi tiếng Việt — có phiên hay
    không, có CSRF hay không cũng vậy (handler trang không gọi auth/CSRF).
    GET/HEAD vẫn trả vỏ trang 200: trang tồn tại nhưng chỉ đọc, và Allow
    không quảng cáo method ghi mà handler từ chối (A10/S6)."""
    headers, _ = signed_in(site)
    client = site["client"]
    stranger = fresh_client(site)
    for path in ("/", "/session", "/chat", "/assets/khong-co.js"):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for label, actor, extra in (("auth+csrf", client, headers),
                                        ("auth", client, {}),
                                        ("anon", stranger, {})):
                response = actor.request(method, path, headers=extra, json={})
                assert response.status_code == 405, (label, method, path, response.text)
                assert response.headers.get("allow") == "GET, HEAD", (label, method, path, response.headers)
                assert response.json() == {"error": "phương thức không được phép"}, (label, method, path)
        assert client.get(path).status_code == 200, path
        head = client.head(path)
        assert head.status_code == 200 and head.content == b"", path


def test_csrf_token_from_another_session_is_refused(site):
    headers_a, _ = signed_in(site)
    site["clock"]["now"] += 30
    other = fresh_client(site)
    headers_b, _ = signed_in(site, client=other)
    crossed = other.post("/api/browser/open", headers=headers_a, json={})
    assert crossed.status_code == 403
    assert site["gateway"].calls == []
    assert other.post("/api/browser/open", headers=headers_b, json={}).status_code == 200


def test_login_and_writes_refuse_a_cross_site_origin(site):
    evil = login(site, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    assert login(site, headers={"Origin": "https://testserver"}).status_code == 200
    me = site["client"].get("/api/auth/me")
    assert me.status_code == 200
    headers = {"X-CSRF-Token": me.json()["csrf"]}
    site["clock"]["now"] += 30
    blocked = site["client"].post("/api/browser/open", headers={**headers, "Origin": "https://evil.example"},
                                  json={})
    assert blocked.status_code == 403 and site["gateway"].calls == []
    blocked = site["client"].put("/api/settings/limits", headers={**headers, "Origin": "https://evil.example"},
                                 json={})
    assert blocked.status_code == 403


# ---------------------------------------------------------------- cookies & sessions
def test_cookie_carries_the_host_prefix_rules(site):
    response = login(site)
    assert response.status_code == 200
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-kite=")
    for fragment in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=604800"):
        assert fragment in cookie, cookie
    assert "Domain" not in cookie


def test_forged_tampered_and_fixated_cookies_are_refused(site):
    preset = fresh_client(site)
    preset.cookies.set("__Host-kite", "attacker-chosen-value", domain="testserver")
    response = login(site, client=preset)
    assert response.status_code == 200
    issued = cookie_pair(response)
    assert "attacker-chosen-value" not in issued             # the server mints its own token
    token = issued.split("=", 1)[1]
    variants = ["garbage", token[:-1] + ("A" if token[-1] != "A" else "B"), token[:12], ""]
    for variant in variants:
        attacker = fresh_client(site)
        attacker.cookies.set("__Host-kite", variant, domain="testserver")
        assert attacker.get("/api/auth/me").status_code == 401, variant
    fixated = fresh_client(site)
    fixated.cookies.set("__Host-kite", "attacker-chosen-value", domain="testserver")
    assert fixated.get("/api/auth/me").status_code == 401


def test_ip_drift_blocks_writes_until_reauth_adopts_the_address(site):
    async def run():
        app = site["client"].app
        home = ASGITransport(app=app, client=("1.1.1.1", 1111))
        away = ASGITransport(app=app, client=("2.2.2.2", 2222))
        async with AsyncClient(transport=home, base_url="https://testserver") as client:
            signed = await client.post("/api/auth/login", json={"username": "han", "password": PASSWORD,
                                                                "code": code(site)})
            assert signed.status_code == 200, signed.text
            cookie, csrf = cookie_pair(signed), signed.json()["csrf"]
        site["clock"]["now"] += 30
        async with AsyncClient(transport=away, base_url="https://testserver") as client:
            headers = {"Cookie": cookie, "X-CSRF-Token": csrf}
            assert (await client.get("/api/auth/me", headers=headers)).status_code == 200   # reads keep working
            blocked = await client.post("/api/browser/open", headers=headers, json={})
            assert blocked.status_code == 403 and "2FA" in blocked.text
            reauth = await client.post("/api/auth/password", headers=headers,
                                       json={"current": PASSWORD, "new": "mat-khau-moi-rat-dai",
                                             "code": code(site)})
            assert reauth.status_code == 200, reauth.text
            adopted = await client.post("/api/browser/open", headers=headers, json={})
            assert adopted.status_code == 200, adopted.text

    asyncio.run(run())


def _ws_close_code(client, path, headers):
    try:
        with client.websocket_connect(path, headers=headers) as ws:
            ws.receive_text()
    except WebSocketDisconnect as exc:
        return exc.code
    raise AssertionError(f"{path} stayed open")


def test_browser_websocket_refuses_a_drifted_session(site):
    _, signed = signed_in(site)
    client = site["client"]
    # The test client opens ws:// and leaves the Secure cookie out; pass it by hand.
    cookie = cookie_pair(signed)
    token_calls = lambda: [c for c in site["gateway"].calls if c[1] == "/kite/browser/token"]
    assert _ws_close_code(client, "/api/browser/ws",
                          {"origin": "https://evil.example", "cookie": cookie}) == 4401
    assert _ws_close_code(fresh_client(site), "/api/browser/ws", {"origin": "https://testserver"}) == 4401
    # Same browser: the socket gets past the session gate (the fake gateway has no
    # screen upstream, so it closes 4503 — proof it reached the gateway token call).
    assert _ws_close_code(client, "/api/browser/ws",
                          {"origin": "https://testserver", "cookie": cookie}) == 4503
    assert token_calls()
    before = len(token_calls())
    drifted = _ws_close_code(client, "/api/browser/ws",
                             {"origin": "https://testserver", "cookie": cookie,
                              "user-agent": "Mozilla/5.0 (stolen cookie)"})
    assert drifted == 4403, drifted                            # drifted: no screen, no keyboard, no token
    assert len(token_calls()) == before


def test_path_tricks_do_not_reach_api_handlers(site):
    client = site["client"]
    for path in ("//api/auth/me", "/api//auth/me", "/api/auth/me/", "/API/AUTH/ME"):
        response = client.get(path)
        assert response.status_code != 200 or "han" not in response.text, (path, response.status_code)
    headers, _ = signed_in(site)
    for path in ("//api/browser/open", "/api//browser/open", "/api/browser/open/"):
        response = client.post(path, headers=headers, json={})
        assert response.status_code != 200, (path, response.status_code)
    assert site["gateway"].calls == []


# ---------------------------------------------------------------- vòng 3 routes, độc lập
def test_muse_and_browser_routes_need_session_and_csrf(site):
    client = site["client"]
    writes = [("/api/browser/open", {}), ("/api/browser/hide", None), ("/api/browser/stop", None),
              ("/api/browser/forget", {"confirm": True}), ("/api/workers/muse/login", None),
              ("/api/workers/muse/sidecar/start", {}), ("/api/workers/muse/sidecar/stop", None),
              ("/api/workers/kaggle/token", None)]
    for path, body in writes:
        assert client.post(path, json=body).status_code == 401, path
    for path in ("/api/browser/status", "/api/browser/state", "/api/workers/muse/login",
                 "/api/workers/muse/health", "/api/workers/muse/sidecar", "/api/workers/muse/sidecar/key"):
        assert client.get(path).status_code == 401, path
    headers, _ = signed_in(site)
    for path, body in writes:
        assert client.post(path, json=body).status_code == 403, path
    assert site["gateway"].calls == []
    actions = [r["action"] for r in site["store"].audit_rows()]
    assert not any(a.startswith(("muse_", "kaggle_browser")) for a in actions)
    assert client.post("/api/browser/forget", headers=headers, json={}).status_code == 400
    assert client.post("/api/browser/forget", headers=headers, json={"confirm": True}).status_code == 200
    assert client.post("/api/workers/muse/sidecar/stop", headers=headers).status_code == 200
    assert client.post("/api/workers/muse/login", headers=headers).status_code in (202, 409)


def test_bare_muse_mount_fails_closed(site):
    from fastapi import FastAPI

    from poc.kaggle_worker.web import workers_api

    bare = FastAPI()
    workers_api.register_muse_routes(bare, site["ctx"], auth=None)
    workers_api.register_kaggle_token_route(bare, site["ctx"], auth=None)
    client = TestClient(bare, base_url="https://testserver", raise_server_exceptions=False)
    for path in ("/api/workers/muse/sidecar", "/api/workers/muse/sidecar/key",
                 "/api/workers/muse/login", "/api/workers/muse/health"):
        assert client.get(path).status_code == 401, path
    for path in ("/api/workers/muse/login", "/api/workers/muse/sidecar/start",
                 "/api/workers/muse/sidecar/stop", "/api/workers/kaggle/token"):
        assert client.post(path, json={}).status_code == 401, path


# ---------------------------------------------------------------- parallel attacks
async def _alogin(app, payload, addr=("testclient", 50000)):
    transport = ASGITransport(app=app, client=addr)
    async with AsyncClient(transport=transport, base_url="https://testserver") as client:
        return await client.post("/api/auth/login", json=payload)


def test_concurrent_logins_cannot_replay_one_totp_code(site):
    payload = {"username": "han", "password": PASSWORD, "code": code(site)}
    app = site["client"].app

    async def run():
        return await asyncio.gather(_alogin(app, payload), _alogin(app, payload))

    statuses = sorted(r.status_code for r in asyncio.run(run()))
    assert statuses == [200, 401], statuses


def test_parallel_wrong_passwords_still_lock_the_account(site):
    app = site["client"].app
    payload = {"username": "han", "password": "sai", "code": "000000"}

    async def run():
        return await asyncio.gather(*[_alogin(app, payload) for _ in range(12)])

    asyncio.run(run())
    user = site["store"].user_by_name("han")
    assert user.failed >= 5 and user.locked_until > site["clock"]["now"], (user.failed, user.locked_until)
    assert login(site).status_code == 429


def test_parallel_burst_cannot_succeed_past_the_lock(site):
    app = site["client"].app
    wrong = {"username": "han", "password": "sai", "code": "000000"}
    right = {"username": "han", "password": PASSWORD, "code": code(site)}

    async def run():
        return await asyncio.gather(*[_alogin(app, wrong) for _ in range(11)], _alogin(app, right))

    responses = asyncio.run(run())
    assert all(r.status_code != 200 for r in responses), [r.status_code for r in responses]
    assert responses[-1].status_code == 429


def test_concurrent_recovery_spends_succeed_once(site):
    codes = sec.new_recovery_codes()
    user = site["store"].user_by_name("han")
    site["store"].replace_recovery_codes(user.id, [sec.recovery_digest(c) for c in codes])
    payload = {"username": "han", "password": PASSWORD, "code": codes[0]}
    app = site["client"].app

    async def run():
        return await asyncio.gather(_alogin(app, payload), _alogin(app, payload))

    statuses = sorted(r.status_code for r in asyncio.run(run()))
    assert statuses == [200, 401], statuses


def test_concurrent_reauth_cannot_replay_one_totp_code(site):
    _, signed = signed_in(site)
    cookie, csrf = cookie_pair(signed), signed.json()["csrf"]
    site["clock"]["now"] += 30
    payload = {"current": PASSWORD, "new": "mat-khau-moi-rat-dai", "code": code(site)}
    app = site["client"].app

    async def change():
        transport = ASGITransport(app=app, client=("testclient", 50000))
        async with AsyncClient(transport=transport, base_url="https://testserver") as client:
            return await client.post("/api/auth/password",
                                     headers={"Cookie": cookie, "X-CSRF-Token": csrf}, json=payload)

    async def run():
        return await asyncio.gather(change(), change())

    statuses = sorted(r.status_code for r in asyncio.run(run()))
    assert statuses == [200, 403], statuses
