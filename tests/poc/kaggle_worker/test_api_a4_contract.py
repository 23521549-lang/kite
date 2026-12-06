"""Lane API A4 (Pha 4 vòng 3): hợp đồng Browser + gateway WS + system restart.

Chuẩn: skill kiem-thu-12-loai (API: mã đúng hợp đồng, 0 endpoint 500 cho dữ
liệu hợp lệ, 0 secret rò). Ngưỡng đăng ký: pha4/nguong-dang-ky.md. Báo cáo:
fix-ui-evidence/vong3/pha4/api-a4.md.

A1/U2/S1 đã khóa phần lớn REST browser và WS 4401/4502/4503 cơ bản; file này
chỉ khóa chỗ còn thiếu của A4: thứ tự auth/CSRF trước body ở tầng app, URL
không http/ngoài kaggle ở cả hai tầng web+gateway, tải trang hỏng ở tầng web
(200 open:true + error), lý do đóng WS trên wire (≤123 byte, thông điệp thật),
WS khi gateway ném lỗi bất ngờ, audit WS chỉ khi màn hình thật sự nối được,
toàn bộ POST /api/system/restart (trùng dịch vụ, cổng 409 đọc mọi task chứ
không phải 50 task mới nhất, máy restart hỏng không thành 500), health, và
gateway /kite/browser/status + /status (local-only, schema, không rò token).

Không deploy, không gateway thật: app thật qua make_site của test_web_settings
(auth+CSRF thật) với gateway/restart/ops giả; gateway thật (aiohttp) với
Chromium giả của test_browser_page.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3

import pytest
from aiohttp.test_utils import TestClient as AioClient, TestServer

from poc.kaggle_worker.browser import KiteBrowser, allowed_url
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth, create_app as create_gateway_app
from poc.kaggle_worker.protocol import ScheduledTask
from poc.kaggle_worker.store import SQLiteSchedulerStore
from poc.kaggle_worker.web.app import GatewayDown, _ws_close_reason
from poc.kaggle_worker.web.browser_store import BrowserStore

from tests.poc.kaggle_worker.test_browser_api import _router_client
from tests.poc.kaggle_worker.test_browser_page import FakeChromium
from tests.poc.kaggle_worker.test_launcher import TOKEN_A
from tests.poc.kaggle_worker.test_web_settings import FakeRestart, make_site, signed_in

pytest.importorskip("fastapi")
pytest.importorskip("argon2")

SCREEN_TOKEN = "MARKER-SCREEN-TOKEN-A4"
GATEWAY_REFUSAL = "trình duyệt Kite chỉ mở trang kaggle.com"


def _assert_error_shape(response, status):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error"}, body
    assert isinstance(body["error"], str) and body["error"]
    return body["error"]


def _assert_no_gateway_secrets(text: str):
    assert SCREEN_TOKEN not in text
    assert TOKEN_A not in text


# ------------------------------------------------------------------ app thật: gateway giả có luật allowed_url thật
class A4Gateway:
    """Gateway giả ở tầng app: áp đúng luật của gateway thật cho browser —
    URL không qua allowed_url thì từ chối ValueError(GATEWAY_REFUSAL) như
    KiteBrowser.open; token/status cấu hình được cho từng trường hợp WS."""

    STATUS = {"t": "status", "open": True, "background": False,
              "url": "https://www.kaggle.com/", "title": "Kaggle", "blocked": "",
              "busy": False, "error": "",
              "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker", "auto": False}]}

    def __init__(self):
        self.calls: list[tuple] = []
        self.down = False
        self.token_exc: BaseException | None = None
        self.token_reply: object = {"token": SCREEN_TOKEN}
        self.status_payload: object = None       # None -> STATUS
        self.status_exc: BaseException | None = None

    async def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        if self.down:
            raise GatewayDown("ConnectionRefused")
        if path == "/kite/browser/token":
            if self.token_exc is not None:
                raise self.token_exc
            return self.token_reply
        if path == "/status":
            if self.status_exc is not None:
                raise self.status_exc
            return {"workers": [{"worker_id": "kaggle-han", "alive": True,
                                 "models": ["qwen3.6"]}],
                    "queued_jobs": 0, "running_jobs": 0}
        if path == "/kite/browser/open" and isinstance(body, dict) and body.get("url"):
            if not allowed_url(str(body["url"])):
                raise ValueError(GATEWAY_REFUSAL)
        if path in ("/kite/browser/status", "/kite/browser/open"):
            if self.status_payload is not None:
                return self.status_payload
            report = dict(self.STATUS)
            if path == "/kite/browser/open" and isinstance(body, dict) and body.get("url"):
                report["url"] = body["url"]
            return report
        return {"ok": True}


def _a4_site(tmp_path, *, restart=None):
    site = make_site(tmp_path, restart=restart if restart is not None else FakeRestart())
    gateway = A4Gateway()
    site["ctx"].gateway = gateway
    site["a4_gateway"] = gateway
    return site


def _audit_rows(site):
    return site["store"].audit_rows()


def _cookie_header(client) -> str:
    return "; ".join(f"{c.name}={c.value}" for c in client.cookies.jar)


# ================================================================== Mảnh 1: Browser REST
def test_a4_open_auth_and_csrf_run_before_body_validation(tmp_path):
    """Auth + CSRF chạy TRƯỚC khi đọc body ở tầng app thật: chưa đăng nhập +
    body hỏng/khóa lạ vẫn 401; có phiên thiếu CSRF + khóa lạ vẫn 403; chỉ khi
    đủ cả hai mới tới 400 của body. Gateway không bị gọi ở bất kỳ nhánh nào."""
    site = _a4_site(tmp_path)
    client, gateway = site["client"], site["a4_gateway"]

    bad_json = client.post("/api/browser/open", content=b"{not json",
                           headers={"Content-Type": "application/json"})
    _assert_error_shape(bad_json, 401)
    unknown = client.post("/api/browser/open", json={"stop": True})
    _assert_error_shape(unknown, 401)

    headers = signed_in(site)
    no_csrf = client.post("/api/browser/open", json={"stop": True})
    assert _assert_error_shape(no_csrf, 403) == "thiếu mã CSRF"
    wrong_csrf = client.post("/api/browser/open",
                             headers={"X-CSRF-Token": "sai",
                                      "Content-Type": "application/json"},
                             content=b"{not json")
    _assert_error_shape(wrong_csrf, 403)

    with_csrf = client.post("/api/browser/open", headers=headers, json={"stop": True})
    assert "chỉ nhận khóa 'url'" in _assert_error_shape(with_csrf, 400)
    malformed = client.post("/api/browser/open", headers={**headers,
                            "Content-Type": "application/json"}, content=b'{"url":}')
    _assert_error_shape(malformed, 400)
    assert gateway.calls == []
    _assert_no_gateway_secrets(with_csrf.text + malformed.text)


def test_a4_open_missing_url_opens_kaggle_home(tmp_path):
    """Thiếu url KHÔNG phải 400 (hợp đồng V2-2, FE gửi {}): {} và không body
    đều mở kaggle.com, payload gateway là {} — không khóa worker nào lọt."""
    site = _a4_site(tmp_path)
    headers = signed_in(site)
    client, gateway = site["client"], site["a4_gateway"]

    for kwargs in ({"json": {}}, {}, {"json": {"url": None}}, {"json": {"url": ""}}):
        response = client.post("/api/browser/open", headers=headers, **kwargs)
        assert response.status_code == 200, response.text
        assert response.json()["open"] is True
        _assert_no_gateway_secrets(response.text)
    assert gateway.calls == [("POST", "/kite/browser/open", {})] * 4


def test_a4_open_non_http_and_off_kaggle_urls_are_400_with_the_gateway_reason(tmp_path):
    """URL không http/https-kaggle (http thường, ftp, javascript:, data:,
    thiếu scheme, userinfo giả host, host ngoài, toàn khoảng trắng) bị
    gateway từ chối: web trả 400 kèm đúng lý do của gateway, không audit
    kaggle_browser_open. URL https kaggle/Google sign-in hợp lệ thì 200."""
    site = _a4_site(tmp_path)
    headers = signed_in(site)
    client, gateway = site["client"], site["a4_gateway"]

    refused = [
        "http://www.kaggle.com/",
        "ftp://www.kaggle.com/",
        "javascript:alert(1)",
        "data:text/html,<h1>x</h1>",
        "//www.kaggle.com/",
        "www.kaggle.com",
        "https://www.kaggle.com@evil.example/",
        "https://kaggle.com.evil.example/",
        "https://evil.example/",
        "   ",
    ]
    for url in refused:
        response = client.post("/api/browser/open", headers=headers, json={"url": url})
        assert _assert_error_shape(response, 400) == GATEWAY_REFUSAL, url
        _assert_no_gateway_secrets(response.text)
    assert [c for c in gateway.calls if c[1] == "/kite/browser/open"] == [
        ("POST", "/kite/browser/open", {"url": url}) for url in refused]
    assert "kaggle_browser_open" not in {r["action"] for r in _audit_rows(site)}

    for url in ("https://www.kaggle.com/account/login",
                "https://accounts.google.com/signin"):
        response = client.post("/api/browser/open", headers=headers, json={"url": url})
        assert response.status_code == 200, (url, response.text)
        assert response.json()["url"] == url


def test_a4_open_page_load_failure_is_200_open_with_error(tmp_path):
    """Chromium lên được nhưng tải trang hỏng: gateway trả open:true kèm
    error — web giữ nguyên 200 + error (không biến thành 400/502), vẫn audit
    kaggle_browser_open và mirror running (màn hình vẫn xem qua WS được)."""
    client, gateway, audited = _router_client(state_dir=tmp_path)
    gateway.payload = {
        "t": "status", "open": True, "background": False,
        "url": "https://www.kaggle.com/", "title": "", "blocked": "",
        "busy": False,
        "error": "Không mở được trang — kiểm tra kết nối mạng của máy Kite rồi thử lại",
        "workers": [],
    }
    opened = client.post("/api/browser/open", json={})
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert body["open"] is True and "Không mở được trang" in body["error"]
    assert audited == [("kaggle_browser_open", "")]
    assert BrowserStore(tmp_path).load()["status"] == "running"

    status = client.get("/api/browser/status")
    assert status.status_code == 200, status.text
    assert status.json()["open"] is True and status.json()["error"] == body["error"]


# ------------------------------------------------------------------ gateway thật (aiohttp, Chromium giả)
def _gateway_app(tmp_path):
    gateway = ModelGateway([WorkerAuth("kaggle-han", TOKEN_A, ("qwen3.6",))])
    fake = FakeChromium()
    browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"},
                          start=fake.start)
    return create_gateway_app(gateway, browser=browser), browser, fake


def test_a4_gateway_open_rejects_malformed_and_non_object_json(tmp_path):
    """Gateway /kite/browser/open: body JSON hỏng hoặc không phải object là
    400 (như mọi route gateway khác), không lặng lẽ mở kaggle.com. Không
    body thì vẫn mở trang chủ (hợp đồng {})."""
    async def scenario():
        app, _browser, fake = _gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            malformed = await client.post("/kite/browser/open", data=b"{not json",
                                          headers={"Content-Type": "application/json"})
            malformed_body = await malformed.json()
            starts_after_malformed = fake.starts
            as_list = await client.post("/kite/browser/open", json=["https://www.kaggle.com/"])
            as_list_body = await as_list.json()
            as_text = await client.post("/kite/browser/open", json="https://www.kaggle.com/")
            as_text_body = await as_text.json()
            empty = await client.post("/kite/browser/open")
            empty_body = await empty.json()
            return (malformed.status, malformed_body, starts_after_malformed,
                    as_list.status, as_list_body, as_text.status, as_text_body,
                    empty.status, empty_body, fake.starts)

    (m_status, m_body, m_starts, l_status, l_body, t_status, t_body,
     e_status, e_body, starts) = asyncio.run(scenario())
    assert m_status == 400 and m_body == {"error": "body must be JSON"}, m_body
    assert m_starts == 0
    assert l_status == 400 and l_body == {"error": "body must be a JSON object"}, l_body
    assert t_status == 400 and t_body == {"error": "body must be a JSON object"}, t_body
    assert e_status == 200 and e_body["url"] == "https://www.kaggle.com/", e_body
    assert starts == 1


def test_a4_gateway_open_url_and_worker_matrix(tmp_path):
    """Gateway là nơi quyết URL: không https-kaggle/Google → 400 kèm lý do,
    Chromium không khởi động; worker lạ/sai kiểu → 400; url sai kiểu → 400;
    https kaggle hợp lệ + about:blank (trang nội bộ Chromium) → 200."""
    async def scenario():
        app, _browser, fake = _gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            out = []
            for body in ({"url": "http://www.kaggle.com/"},
                         {"url": "javascript:alert(1)"},
                         {"url": "https://www.kaggle.com@evil.example/"},
                         {"url": 42},
                         {"worker": "nobody"},
                         {"worker": 42}):
                page = await client.post("/kite/browser/open", json=body)
                out.append((page.status, await page.json()))
            starts_refused = fake.starts
            ok = await client.post("/kite/browser/open",
                                   json={"url": "https://www.kaggle.com/account/login"})
            ok_body = await ok.json()
            blank = await client.post("/kite/browser/open", json={"url": "about:blank"})
            blank_body = await blank.json()
            return out, starts_refused, ok.status, ok_body, blank.status, blank_body

    out, starts_refused, ok_status, ok_body, blank_status, blank_body = asyncio.run(scenario())
    for status, body in out:
        assert status == 400, body
        assert set(body) == {"error"} and body["error"], body
    assert "kaggle.com" in out[0][1]["error"] and "kaggle.com" in out[2][1]["error"]
    assert starts_refused == 0
    assert ok_status == 200 and ok_body["open"] is True
    assert ok_body["url"] == "https://www.kaggle.com/account/login"
    assert blank_status == 200 and blank_body["url"] == "about:blank"


def test_a4_gateway_browser_status_is_local_only_and_carries_no_token(tmp_path):
    """GET /kite/browser/status: schema trạng thái đúng khóa, token màn hình
    không xuất hiện; Origin lạ / Host lạ → 403 local-only; sai phương thức
    → 405. Origin loopback (web proxy) thì 200."""
    async def scenario():
        app, browser, _fake = _gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            ok = await client.get("/kite/browser/status")
            ok_body = await ok.json()
            ok_text = await ok.text()
            evil_origin = await client.get(
                "/kite/browser/status", headers={"Origin": "https://evil.example"})
            evil_host = await client.get(
                "/kite/browser/status", headers={"Host": "evil.example"})
            local_origin = await client.get(
                "/kite/browser/status", headers={"Origin": "http://127.0.0.1:8787"})
            wrong_method = await client.post("/kite/browser/status", json={})
            return (ok.status, ok_body, ok_text, evil_origin.status, evil_host.status,
                    local_origin.status, wrong_method.status, browser.token)

    (status, body, text, evil_origin, evil_host, local_origin,
     wrong_method, token) = asyncio.run(scenario())
    assert status == 200
    assert set(body) == {"t", "open", "background", "url", "title", "blocked",
                         "busy", "error", "workers"}, body
    assert token not in text and "token" not in body
    assert evil_origin == 403 and evil_host == 403
    assert local_origin == 200
    assert wrong_method == 405


def test_a4_gateway_status_schema_and_no_worker_token(tmp_path):
    """GET /status (gateway): đúng schema {workers, queued_jobs,
    running_jobs}, từng worker đủ khóa không thừa, token worker không rò;
    sai phương thức → 405. (Sandbox listener 401 đã khóa ở test_gateway.py.)"""
    async def scenario():
        app, _browser, _fake = _gateway_app(tmp_path)
        async with AioClient(TestServer(app)) as client:
            page = await client.get("/status")
            body = await page.json()
            text = await page.text()
            wrong = await client.post("/status", json={})
            return page.status, body, text, wrong.status

    status, body, text, wrong = asyncio.run(scenario())
    assert status == 200
    assert set(body) == {"workers", "queued_jobs", "running_jobs"}, body
    assert isinstance(body["queued_jobs"], int) and isinstance(body["running_jobs"], int)
    assert len(body["workers"]) == 1
    worker = body["workers"][0]
    assert set(worker) == {"worker_id", "alive", "draining", "models", "loaded_model",
                           "cached_models", "busy", "running", "slots", "version",
                           "stop_requested", "seconds_since_heartbeat"}, worker
    assert worker["worker_id"] == "kaggle-han" and worker["models"] == ["qwen3.6"]
    _assert_no_gateway_secrets(text)
    assert wrong == 405


# ================================================================== Mảnh 2: WS /api/browser/ws
def _ws_close(client, headers):
    from starlette.websockets import WebSocketDisconnect

    try:
        with client.websocket_connect("/api/browser/ws", headers=headers) as ws:
            ws.receive_text()
    except WebSocketDisconnect as exc:
        return exc.code, exc.reason or ""
    raise AssertionError("WS không đóng như kỳ vọng")


def _assert_close_reason(reason: str):
    assert len(reason.encode("utf-8")) <= 123, reason
    _assert_no_gateway_secrets(reason)


def test_a4_ws_close_codes_and_reasons_on_the_wire(tmp_path):
    """Mọi mã đóng của WS màn hình mang lý do thật, vừa một frame đóng
    (≤123 byte UTF-8, cắt ở biên ký tự): 4401 không phiên/thiếu Origin,
    4403 phiên drift (lý do trọn câu, không bị cắt giữa chừng), 4502
    gateway sập, 4503 gateway trả lời nhưng màn hình chưa sẵn sàng (lý do
    là thông điệp thật của gateway, kể cả khi nó dài hơn một frame)."""
    site = _a4_site(tmp_path)
    client, gateway = site["client"], site["a4_gateway"]

    code, reason = _ws_close(client, {"origin": "https://testserver"})
    assert code == 4401 and "đăng nhập" in reason
    _assert_close_reason(reason)

    signed_in(site)
    cookie = _cookie_header(client)
    assert cookie

    code, reason = _ws_close(client, {"cookie": cookie})          # không Origin
    assert code == 4401, (code, reason)
    _assert_close_reason(reason)

    code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie,
                                      "user-agent": "Mozilla/5.0 (stolen cookie)"})
    assert code == 4403, (code, reason)
    assert "nhập lại mật khẩu và mã 2FA" in reason and reason.endswith("để tiếp tục"), reason
    _assert_close_reason(reason)
    token_calls = [c for c in gateway.calls if c[1] == "/kite/browser/token"]
    assert token_calls == []                                       # drift: không hỏi token

    gateway.down = True
    code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie})
    assert code == 4502 and reason.startswith("không gọi được gateway:"), (code, reason)
    _assert_close_reason(reason)
    gateway.down = False

    long_message = "ế" * 80 + " trình duyệt chưa sẵn sàng vì một lý do rất dài của gateway"
    gateway.token_exc = ValueError(long_message)
    code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie})
    assert code == 4503, (code, reason)
    assert reason == _ws_close_reason(long_message) and long_message.startswith(reason)
    _assert_close_reason(reason)

    gateway.token_exc = ValueError({"error": {"message": "trình duyệt chưa cấu hình"}})
    code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie})
    assert code == 4503 and reason == "trình duyệt chưa cấu hình", (code, reason)

    gateway.token_exc = None
    gateway.token_reply = {"ok": True}                             # không có token
    code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie})
    assert code == 4503 and reason == "gateway không trả token của trình duyệt", (code, reason)
    _assert_close_reason(reason)


def test_a4_ws_unexpected_gateway_exception_closes_4502(tmp_path):
    """Lời gọi token ném lỗi bất ngờ (không phải GatewayDown/ValueError/
    KeyError — vd closure gateway vỡ vì gateway trả thân lạ): socket đóng
    sạch 4502 kèm tên loại lỗi, không chết giữa handshake thành 1006 và
    không lộ chi tiết nội bộ trong lý do đóng."""
    site = _a4_site(tmp_path)
    client, gateway = site["client"], site["a4_gateway"]
    signed_in(site)
    cookie = _cookie_header(client)

    for exc in (RuntimeError("MARKER-INTERNAL-A4"), TypeError("MARKER-INTERNAL-A4")):
        gateway.token_exc = exc
        code, reason = _ws_close(client, {"origin": "https://testserver", "cookie": cookie})
        assert code == 4502, (code, reason)
        assert type(exc).__name__ in reason, reason
        assert "MARKER-INTERNAL-A4" not in reason
        _assert_close_reason(reason)


def test_a4_ws_audit_only_after_the_screen_actually_connects(tmp_path):
    """Audit kaggle_browser_view chỉ ghi khi màn hình thật sự nối được:
    gateway có token nhưng từ chối socket màn hình → đóng 4503 và không
    audit (chưa ai xem được gì); nối được và nhận khung status → có audit,
    token màn hình không xuất hiện trong khung hay audit."""
    from tests.poc.kaggle_worker.test_browser_page import FakeHttpFactory

    site = _a4_site(tmp_path)
    client, gateway = site["client"], site["a4_gateway"]
    signed_in(site)
    cookie = _cookie_header(client)
    headers = {"origin": "https://testserver", "cookie": cookie}

    # http_factory mặc định (aiohttp thật) tới gateway_ws không có ai nghe.
    code, reason = _ws_close(client, headers)
    assert code == 4503 and "từ chối kết nối màn hình" in reason, (code, reason)
    _assert_close_reason(reason)
    assert "kaggle_browser_view" not in {r["action"] for r in _audit_rows(site)}

    factory = FakeHttpFactory()
    site["ctx"].http_factory = factory
    factory.queue.put_nowait(json.dumps(
        {"t": "status", "open": True, "background": False,
         "url": "https://www.kaggle.com/", "title": "Kaggle", "blocked": "",
         "busy": False, "error": "", "workers": []}))
    with client.websocket_connect("/api/browser/ws", headers=headers) as ws:
        first = ws.receive_json()
        assert first["t"] == "status" and first["open"] is True
        _assert_no_gateway_secrets(json.dumps(first))
    views = [r for r in _audit_rows(site) if r["action"] == "kaggle_browser_view"]
    assert len(views) == 1 and views[0]["ok"]
    _assert_no_gateway_secrets(json.dumps(_audit_rows(site), default=str))
    assert gateway.calls.count(("GET", "/kite/browser/token", None)) == 2


# ================================================================== Mảnh 3: system restart + health
class RestartRecorder:
    """Máy khởi động lại giả: ghi lời gọi, trả report / ném lỗi theo cấu hình.
    ``result`` dùng sentinel riêng để None (report lạ hình dạng) khác với
    "chưa đặt" (report ok mặc định)."""

    _UNSET = object()

    def __init__(self, result=_UNSET, exc: BaseException | None = None):
        self.calls: list[list[str]] = []
        self.result = result
        self.exc = exc

    async def __call__(self, services):
        self.calls.append(list(services))
        if self.exc is not None:
            raise self.exc
        if self.result is not RestartRecorder._UNSET:
            return self.result
        return {"ok": True, "services": list(services), "error": None}


def _seed_scheduler(tmp_path: Path, *, leased: str | None, completed: int = 0,
                    queued: int = 0) -> Path:
    """Kho scheduler thật: 1 task LEASED cũ nhất + các task mới hơn đã xong/
    đang chờ. Trạng thái ghi thẳng vào file kho (enqueue + UPDATE) để cổng
    409 phải đọc đúng nguồn thật như bench đọc (leased_tasks trên store)."""
    db_path = tmp_path / "scheduler.sqlite3"
    with SQLiteSchedulerStore(db_path) as store:
        def add(task_id: str, created_at: float):
            store.enqueue(ScheduledTask(
                task_id=task_id, role="coding", model_id=None, repo_head="abc1234",
                branch="main", payload_json='{"goal": "kiểm thử A4"}',
                estimated_gpu_seconds=60, priority=1, created_at=created_at))

        if leased:
            add(leased, 1_000.0)
        for i in range(completed):
            add(f"task-xong-{i}", 2_000.0 + i)
        for i in range(queued):
            add(f"task-cho-{i}", 3_000.0 + i)
    with sqlite3.connect(db_path) as db:
        if leased:
            db.execute("UPDATE tasks SET state='LEASED' WHERE task_id=?", (leased,))
        db.execute("UPDATE tasks SET state='COMPLETED' WHERE task_id LIKE 'task-xong-%'")
    return db_path


def test_a4_restart_auth_csrf_origin_run_before_validation(tmp_path):
    """Restart là route ghi nguy hiểm: auth/CSRF/Origin chạy trước khi xét
    body — chưa đăng nhập + dịch vụ lạ vẫn 401, thiếu CSRF vẫn 403, Origin
    lạ vẫn 403; máy restart không bị gọi ở nhánh nào."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    client = site["client"]

    _assert_error_shape(client.post("/api/system/restart", json={"services": ["sshd"]}), 401)
    headers = signed_in(site)
    _assert_error_shape(client.post("/api/system/restart", json={"services": ["sshd"]}), 403)
    evil = client.post("/api/system/restart",
                       headers={**headers, "Origin": "https://evil.example"},
                       json={"services": ["kite-gateway"], "force": True})
    assert evil.status_code == 403, evil.text
    assert recorder.calls == []


def test_a4_restart_service_matrix_rejects_unknown_empty_and_near_miss(tmp_path):
    """Chỉ đúng kite-gateway + kite-workflow-worker (khớp tuyệt đối): rỗng,
    lạ, trộn lạ, sai hoa/thường, thừa khoảng trắng đều 400 kèm danh sách
    được phép; máy restart không bị gọi."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client = site["client"]

    for services in ([], ["sshd"], ["kite-gateway", "sshd"], ["kite-web"],
                     ["KITE-GATEWAY"], [" kite-gateway"], ["kite-gateway "], [""]):
        response = client.post("/api/system/restart", headers=headers,
                               json={"services": services, "force": True})
        error = _assert_error_shape(response, 400)
        assert "kite-gateway" in error and "kite-workflow-worker" in error, services
    assert recorder.calls == []


def test_a4_restart_duplicates_restart_each_service_once(tmp_path):
    """Dịch vụ trùng trong một yêu cầu: mỗi dịch vụ khởi động lại đúng một
    lần (thứ tự giữ nguyên) — restart hai lần cùng gateway là tắt gateway
    vừa mới lên."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client = site["client"]

    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-gateway", "kite-gateway"], "force": True})
    assert response.status_code == 200, response.text
    assert recorder.calls == [["kite-gateway"]]

    response = client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-workflow-worker", "kite-gateway", "kite-workflow-worker"],
        "force": True})
    assert response.status_code == 200, response.text
    assert recorder.calls[-1] == ["kite-workflow-worker", "kite-gateway"]
    assert response.json()["services"] == ["kite-workflow-worker", "kite-gateway"]


def test_a4_restart_both_services_observe_and_workflow_only_skips_observe(tmp_path):
    """Cả hai dịch vụ trong một lần gọi đều được restart; cờ pending chỉ
    đối chiếu khi gateway restart thành công (restart workflow-worker
    không hỏi /status, gateway restart hỏng cũng không đối chiếu)."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client, gateway = site["client"], site["a4_gateway"]
    status_calls = lambda: [c for c in gateway.calls if c[1] == "/status"]

    response = client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway", "kite-workflow-worker"], "force": True})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert recorder.calls == [["kite-gateway", "kite-workflow-worker"]]
    assert status_calls()                                   # gateway lên -> đối chiếu pending

    before = len(status_calls())
    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-workflow-worker"], "force": True})
    assert response.status_code == 200 and response.json()["ok"] is True
    assert len(status_calls()) == before                    # workflow-only: không đối chiếu

    recorder.result = {"ok": False, "services": ["kite-gateway"],
                       "error": "không khởi động lại được gateway"}
    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 200 and response.json()["ok"] is False
    assert len(status_calls()) == before                    # restart hỏng: không đối chiếu
    restart_audits = [r for r in _audit_rows(site) if r["action"] == "restart"]
    assert sorted(r["ok"] for r in restart_audits) == [False, True, True]
    _assert_no_gateway_secrets(response.text)


def test_a4_restart_409_gate_reads_every_task_not_the_50_newest(tmp_path):
    """Cổng 409 phải thấy task LEASED dù nó cũ hơn 50 task mới nhất (cổng
    bench đọc leased_tasks trên toàn bộ kho; list_tasks(limit=50) chỉ thấy
    50 task mới nhất nên task đang chạy lâu sẽ lọt và bị cắt ngang). Task
    QUEUED (đang chờ, chưa chạy) không chặn restart."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client = site["client"]
    db_path = _seed_scheduler(tmp_path, leased="task-cu-dang-chay", completed=55)
    site["ops"].db_path = db_path

    busy = client.post("/api/system/restart", headers=headers,
                       json={"services": ["kite-gateway"]})
    assert "task-cu-dang-chay" in _assert_error_shape(busy, 409)
    assert recorder.calls == []

    forced = client.post("/api/system/restart", headers=headers,
                         json={"services": ["kite-gateway"], "force": True})
    assert forced.status_code == 200 and forced.json()["ok"] is True

    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE tasks SET state='QUEUED' WHERE task_id='task-cu-dang-chay'")
    queued_only = client.post("/api/system/restart", headers=headers,
                              json={"services": ["kite-gateway"]})
    assert queued_only.status_code == 200, queued_only.text


def test_a4_restart_task_state_read_failure_fails_closed_409(tmp_path):
    """Không đọc được trạng thái task đang chạy thì restart bị chặn 409
    (fail-closed như cổng bench), không 500 và không lặng lẽ restart cắt
    ngang task. Kho chưa tạo (file chưa có) nghĩa là chưa có task nào.
    Đường dự phòng list_tasks cũng phải chịu được hàng lạ hình dạng."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client, ops = site["client"], site["ops"]

    ops.db_path = tmp_path                                   # thư mục, không đọc được
    blocked = client.post("/api/system/restart", headers=headers,
                          json={"services": ["kite-gateway"]})
    _assert_error_shape(blocked, 409)
    assert recorder.calls == []

    ops.db_path = tmp_path / "chua-tao.sqlite3"              # kho chưa có: chưa có task
    ok = client.post("/api/system/restart", headers=headers,
                     json={"services": ["kite-gateway"]})
    assert ok.status_code == 200, ok.text

    del ops.db_path                                          # đường dự phòng list_tasks
    async def broken_list(limit=10):
        raise RuntimeError("kho scheduler hỏng")

    ops.list_tasks = broken_list
    blocked = client.post("/api/system/restart", headers=headers,
                          json={"services": ["kite-gateway"]})
    _assert_error_shape(blocked, 409)
    assert recorder.calls == [["kite-gateway"]]              # chỉ lần 200 ở trên

    async def garbled_list(limit=10):
        return [42, {"nope": 1}, {"task_id": "x", "state": "COMPLETED"}, "rác"]

    ops.list_tasks = garbled_list
    ok = client.post("/api/system/restart", headers=headers,
                     json={"services": ["kite-gateway"]})
    assert ok.status_code == 200, ok.text

    async def leased_without_id(limit=10):
        return [{"state": "LEASED"}]

    ops.list_tasks = leased_without_id
    blocked = client.post("/api/system/restart", headers=headers,
                          json={"services": ["kite-gateway"]})
    _assert_error_shape(blocked, 409)


def test_a4_restart_engine_failure_is_a_report_not_a_500(tmp_path):
    """Máy restart ném lỗi bất ngờ (vd StackError của đường Compose khi
    máy chưa cài kite-stack) hoặc trả report lạ hình dạng: endpoint trả
    200 {ok:false, services, error} như mọi lần restart hỏng khác (FE hiện
    lỗi thật), audit ghi ok=False — không bao giờ 500."""
    recorder = RestartRecorder(exc=RuntimeError("MARKER-RESTART-ENGINE"))
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client = site["client"]

    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is False and body["services"] == ["kite-gateway"]
    assert "MARKER-RESTART-ENGINE" in body["error"]

    for result, want_ok, want_error in (
            (None, False, None), (["ok"], False, None), ("ok", False, None),
            ({"error": "hỏng rồi"}, False, "hỏng rồi"),
            ({"ok": True}, True, None)):
        recorder.exc, recorder.result = None, result
        response = client.post("/api/system/restart", headers=headers,
                               json={"services": ["kite-gateway"], "force": True})
        assert response.status_code == 200, (result, response.text)
        body = response.json()
        assert body["ok"] is want_ok and body["services"] == ["kite-gateway"], result
        if want_error:
            assert body["error"] == want_error
        elif not want_ok:
            assert isinstance(body.get("error"), str) and body["error"], result

    restart_audits = [r for r in _audit_rows(site) if r["action"] == "restart"]
    assert sorted(r["ok"] for r in restart_audits) == [False] * 5 + [True]


def test_a4_restart_observe_failure_still_reports_the_restart(tmp_path, monkeypatch):
    """Restart đã xong thật thì lỗi ở bước đối chiếu pending sau đó
    (gateway chưa lên, đối chiếu hỏng) không biến kết quả thành 500:
    report restart vẫn trả về, lần poll sau của trang Worker đối chiếu
    lại. Ngược lại config hỏng ngay từ đầu (không dựng được ops để đọc
    trạng thái task) là 409 fail-closed, không restart."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client, gateway = site["client"], site["a4_gateway"]

    gateway.status_exc = RuntimeError("gateway chưa lên")
    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 200 and response.json()["ok"] is True
    gateway.status_exc = None

    def broken_observe(*_args, **_kwargs):
        raise RuntimeError("đối chiếu pending hỏng")

    monkeypatch.setattr("poc.kaggle_worker.web.app.wk.observe_gateway_status",
                        broken_observe)
    response = client.post("/api/system/restart", headers=headers,
                           json={"services": ["kite-gateway"], "force": True})
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    monkeypatch.undo()

    def broken_config():
        raise RuntimeError("config hỏng")

    site["ctx"].config = broken_config
    calls_before = list(recorder.calls)
    blocked = client.post("/api/system/restart", headers=headers,
                          json={"services": ["kite-gateway"]})
    _assert_error_shape(blocked, 409)                        # không đọc được task: chặn
    assert recorder.calls == calls_before
    forced = client.post("/api/system/restart", headers=headers,
                         json={"services": ["kite-gateway"], "force": True})
    assert forced.status_code == 200 and forced.json()["ok"] is True   # force: chủ bất chấp


def test_a4_restart_body_schema_defaults_and_coercions(tmp_path):
    """Schema RestartIn: sai kiểu → 422 chuẩn FastAPI (không 500, máy
    restart không bị gọi); {} dùng mặc định kite-gateway (409 khi task
    chạy); khóa lạ bị bỏ qua; force theo ép kiểu bool của pydantic
    (1/"true"/"yes" là True, "false" là False — FE luôn gửi bool thật)."""
    recorder = RestartRecorder()
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client = site["client"]

    for kwargs in ({"json": {"services": "kite-gateway"}},
                   {"json": {"services": [123]}},
                   {"json": {"services": ["kite-gateway"], "force": [1]}},
                   {"json": {"services": ["kite-gateway"], "force": "maybe"}},
                   {"json": []},
                   {}):
        if "headers" not in kwargs:
            kwargs = {**kwargs, "headers": headers}
        response = client.post("/api/system/restart", **kwargs)
        assert response.status_code == 422, (kwargs, response.text)
        assert "detail" in response.json()
    # Body không phải JSON chút nào là lỗi cú pháp → 400 (hợp đồng thống
    # nhất từ A2/A10: "body phải là một object JSON"), không phải 422 của
    # sai schema. Envelope vẫn {error, detail} và không vọng input gửi lên.
    not_json = client.post(
        "/api/system/restart", content=b"not json",
        headers={**headers, "Content-Type": "application/json"})
    assert not_json.status_code == 400, not_json.text
    envelope = not_json.json()
    assert set(envelope) == {"error", "detail"}, envelope
    assert envelope["error"] == "nội dung gửi lên không phải JSON hợp lệ"
    assert envelope["detail"][0]["type"] == "json_invalid"
    assert all("input" not in item for item in envelope["detail"])
    assert "not json" not in not_json.text
    assert recorder.calls == []

    _assert_error_shape(client.post("/api/system/restart", headers=headers, json={}), 409)
    forced = client.post("/api/system/restart", headers=headers, json={"force": True})
    assert forced.status_code == 200 and recorder.calls == [["kite-gateway"]]

    extra = client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway"], "force": True, "extra": 1})
    assert extra.status_code == 200, extra.text
    assert client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway"], "force": 1}).status_code == 200
    assert client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway"], "force": "true"}).status_code == 200
    assert client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway"], "force": "yes"}).status_code == 200
    _assert_error_shape(client.post("/api/system/restart", headers=headers, json={
        "services": ["kite-gateway"], "force": "false"}), 409)


def test_a4_restart_without_restart_support_precedence(tmp_path):
    """Máy không cho web restart (ctx.restart=None): kiểm tra yêu cầu vẫn
    chạy trước — dịch vụ lạ 400, task đang chạy 409, qua hết mới 501."""
    site = _a4_site(tmp_path)
    site["ctx"].restart = None
    headers = signed_in(site)
    client = site["client"]

    _assert_error_shape(client.post("/api/system/restart", headers=headers,
                                    json={"services": ["sshd"], "force": True}), 400)
    _assert_error_shape(client.post("/api/system/restart", headers=headers,
                                    json={"services": ["kite-gateway"]}), 409)
    _assert_error_shape(client.post("/api/system/restart", headers=headers,
                                    json={"services": ["kite-gateway"], "force": True}), 501)


def test_a4_restart_engine_dedupes_services(tmp_path, monkeypatch):
    """Tầng máy (service_restart.restart_services): dịch vụ trùng bị gộp
    trước mọi đường (systemd/Compose/process) — systemctl không nhận đơn
    vị trùng, report services không trùng."""
    from poc.kaggle_worker import service_restart as sr

    units_seen: list[list[str]] = []
    monkeypatch.setattr(sr, "_in_compose", lambda: False)
    monkeypatch.setattr(sr, "_systemd_unit_exists", lambda unit: True)
    monkeypatch.setattr(sr, "_run_systemctl_restart",
                        lambda units: (units_seen.append(list(units)), (0, ""))[1])
    state = tmp_path / "state"
    state.mkdir()
    config = state / "config.yaml"
    config.write_text("gateway:\n  port: 8787\n")
    report = sr.restart_services(
        ["kite-gateway", "kite-gateway", "kite-workflow-worker"],
        config_path=config, gateway_host="127.0.0.1", gateway_port=8787,
        state_dir=state, kite_command=["kite"])
    assert units_seen == [["kite-gateway", "kite-workflow-worker"]]
    assert report["ok"] is True
    assert report["services"] == ["kite-gateway", "kite-workflow-worker"]


def test_a4_health_contract(tmp_path):
    """GET /api/health là health tối giản không cần đăng nhập: đúng
    {"ok": true}, không hơn (container/Caddy chỉ biết web còn trả lời).
    /api/system/health không phải route: chưa đăng nhập 401, đã đăng nhập
    404 đúng hình lỗi — chi tiết hệ thống nằm ở /api/system/doctor."""
    site = _a4_site(tmp_path)
    client = site["client"]

    health = client.get("/api/health")
    assert health.status_code == 200 and health.json() == {"ok": True}
    _assert_no_gateway_secrets(health.text)
    _assert_error_shape(client.get("/api/system/health"), 401)

    headers = signed_in(site)
    assert client.get("/api/health").json() == {"ok": True}
    denied = client.post("/api/health", headers=headers)
    _assert_error_shape(denied, 405)
    assert "GET" in denied.headers.get("allow", "")
    missing = client.get("/api/system/health")
    assert _assert_error_shape(missing, 404) == "không có API này"


# ================================================================== Mảnh 4: gateway sandbox + quét token toàn phạm vi
def test_a4_gateway_sandbox_bind_cannot_reach_browser_routes(tmp_path):
    """Trên listener sandbox (địa chỉ thứ hai của gateway): /status đòi
    token sandbox (thiếu/sai → 401, đúng → 200, thân vẫn không mang token
    worker); route trình duyệt /kite/* là local-only của chủ máy — token
    sandbox không mở được, kể cả status lẫn open."""
    import aiohttp
    from aiohttp import web

    from poc.kaggle_worker.gateway import sandbox_token_digest

    sandbox_host = "127.0.0.2"
    sandbox_token = "a4-sandbox-token-" + "x" * 32

    async def scenario():
        gateway = ModelGateway([WorkerAuth("kaggle-han", TOKEN_A, ("qwen3.6",))])
        fake = FakeChromium()
        browser = KiteBrowser(tmp_path, kernels={"kaggle-han": "hanle/kite-worker"},
                              start=fake.start)
        app = create_gateway_app(gateway, browser=browser, sandbox_host=sandbox_host,
                                 sandbox_token_digest=sandbox_token_digest(sandbox_token))
        runner = web.AppRunner(app)
        await runner.setup()
        first = web.TCPSite(runner, "127.0.0.1", 0)
        await first.start()
        port = first._server.sockets[0].getsockname()[1]
        await web.TCPSite(runner, sandbox_host, port).start()
        try:
            async with aiohttp.ClientSession() as session:
                local = f"http://127.0.0.1:{port}"
                sandboxed = f"http://{sandbox_host}:{port}"
                missing = await session.get(sandboxed + "/status")
                wrong = await session.get(sandboxed + "/status",
                                          headers={"X-Kite-Task-Token": "sai" * 16})
                right = await session.get(sandboxed + "/status",
                                          headers={"X-Kite-Task-Token": sandbox_token})
                right_text = await right.text()
                browser_status = await session.get(
                    sandboxed + "/kite/browser/status",
                    headers={"X-Kite-Task-Token": sandbox_token})
                browser_open = await session.post(
                    sandboxed + "/kite/browser/open", json={},
                    headers={"X-Kite-Task-Token": sandbox_token})
                owner_status = await session.get(local + "/kite/browser/status")
                return (missing.status, wrong.status, right.status, right_text,
                        browser_status.status, browser_open.status,
                        owner_status.status, fake.starts, browser.token)
        finally:
            await runner.cleanup()

    (missing, wrong, right, right_text, browser_status, browser_open,
     owner_status, starts, token) = asyncio.run(scenario())
    assert (missing, wrong, right) == (401, 401, 200)
    _assert_no_gateway_secrets(right_text)
    assert sandbox_token not in right_text
    assert browser_status == 403 and browser_open == 403
    assert owner_status == 200 and starts == 0
    assert token not in right_text


def _secret_key_paths(value, prefix=""):
    import re

    pattern = re.compile(r"password|passwd|secret|token|cookie|api[-_]?key|authorization",
                         re.IGNORECASE)
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if pattern.search(str(key)):
                found.append(f"{prefix}{key}")
            found.extend(_secret_key_paths(item, f"{prefix}{key}."))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_secret_key_paths(item, f"{prefix}{index}."))
    return found


def test_a4_no_gateway_token_in_any_response_sweep(tmp_path):
    """Quét toàn phạm vi A4: token màn hình của gateway, token worker và
    mọi khóa mang tên bí mật không xuất hiện trong bất kỳ response nào —
    kể cả khi gateway trả báo cáo chứa khóa bí mật lồng sâu (router cắt),
    khi restart trả report có detail, và trong lý do đóng WS."""
    recorder = RestartRecorder(result={
        "ok": True, "services": ["kite-gateway"], "error": None,
        "detail": {"mode": "process", "log": "logs/gateway.log"}})
    site = _a4_site(tmp_path, restart=recorder)
    headers = signed_in(site)
    client, gateway = site["client"], site["a4_gateway"]
    gateway.status_payload = {
        "t": "status", "open": True, "background": False,
        "url": "https://www.kaggle.com/", "title": "Kaggle", "blocked": "",
        "busy": False, "error": "", "token": SCREEN_TOKEN,
        "meta": {"password": "MARKER-PW-A4", "nested": {"cookie": "MARKER-COOKIE-A4"}},
        "workers": [{"id": "kaggle-han", "kernel": "hanle/kite-worker",
                     "auto": False, "api_key": "MARKER-KEY-A4"}],
    }

    responses = [
        client.get("/api/browser/status"),
        client.post("/api/browser/open", headers=headers, json={}),
        client.post("/api/system/restart", headers=headers,
                    json={"services": ["kite-gateway"], "force": True}),
        client.get("/api/health"),
        client.get("/api/browser/status"),          # sau restart vẫn sạch
    ]
    for response in responses:
        assert response.status_code == 200, response.text
        _assert_no_gateway_secrets(response.text)
        for marker in ("MARKER-PW-A4", "MARKER-COOKIE-A4", "MARKER-KEY-A4"):
            assert marker not in response.text
        assert _secret_key_paths(response.json()) == [], response.text

    gateway.status_payload = None
    gateway.down = True
    down = client.get("/api/browser/status")
    _assert_error_shape(down, 502)
    _assert_no_gateway_secrets(down.text)
    code, reason = _ws_close(client, {"origin": "https://testserver",
                                      "cookie": _cookie_header(client)})
    assert code == 4502
    _assert_close_reason(reason)
    _assert_no_gateway_secrets(json.dumps(_audit_rows(site), default=str))
