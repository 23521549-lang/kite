"""Security S8 (vòng 3, Pha 4): bề mặt trình duyệt Kaggle + gateway token.

Đòn tấn công ở tầng app (aiohttp TestClient + FastAPI TestClient, không Chromium
thật, không Kaggle thật):

- DNS rebinding / Origin lạ vào API client của gateway (``/v1/*``, ``/status``):
  API này không có xác thực client nên Host/Origin phải là của máy này (cùng mô
  hình đe dọa mà sandbox token và ``local_only`` của ``/kite/*`` đã chặn).
- Token trình duyệt của gateway không rò ra log (access-log mang query ``?k=``)
  hay ra FE (khung WS xuôi + lý do đóng socket).
- SSRF qua ``POST /api/browser/open`` và gateway ``open_page``: scheme lạ, địa
  chỉ nội bộ, userinfo trong URL, URL quá dài — từ chối trước khi bật Chromium.
- Token worker: mọi token sai đều nhận đúng một 401 không phân biệt được; token
  <24 ký tự / trùng bị từ chối; file mint chỉ giữ digest và redeem một lần.
- Cô lập chéo worker: job ghim, complete/chunks giả mạo, session trùng,
  ``/worker/code`` không mang token hay hint của worker khác.
- Thu hồi phiên giữa WebSocket đang mở: đổi mật khẩu/đăng xuất phải giết cả
  socket màn hình (chuột/phím vào Kaggle đã đăng nhập) lẫn socket sự kiện.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from poc.kaggle_worker.browser import PAGE, KiteBrowser, Viewer, allowed_url
from poc.kaggle_worker.gateway import ModelGateway, WorkerAuth, create_app

TOKEN_A = "a" * 32
TOKEN_B = "b" * 32
COMPLETION = {"id": "chatcmpl-s8", "object": "chat.completion", "created": 1, "model": "qwen3.6",
              "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                           "finish_reason": "stop"}]}


def make_gateway(**kwargs) -> ModelGateway:
    return ModelGateway(
        [WorkerAuth("w1", TOKEN_A, ("qwen3.6", "devstral")), WorkerAuth("w2", TOKEN_B, ("qwen3.6",))],
        **kwargs)


def auth(token: str, session: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {token}"}
    if session is not None:
        headers["X-Kite-Session"] = session
    return headers


# ------------------------------------------------------------------ rebinding: /v1 + /status
def test_status_and_models_refuse_foreign_hosts():
    async def scenario():
        async with TestClient(TestServer(create_app(make_gateway()))) as client:
            out = []
            for path in ("/status", "/v1/models"):
                for host in ("evil.example", "127.0.0.1.evil.example", "localhost.evil.example",
                             "evil@127.0.0.1", "127.0.0.1@evil.example"):
                    response = await client.get(path, headers={"Host": host})
                    out.append((path, host, response.status))
            return out

    for path, host, status in asyncio.run(scenario()):
        assert status == 403, (path, host, status)


def test_chat_refuses_foreign_host_or_origin_and_queues_nothing():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            body = json.dumps({"model": "qwen3.6", "messages": [{"role": "user", "content": "hi"}]})
            attempts = [
                {"Host": "evil.example", "Origin": "https://evil.example", "Content-Type": "text/plain"},
                {"Origin": "https://evil.example", "Content-Type": "text/plain"},
                {"Host": "evil.example", "Content-Type": "application/json"},
                {"Origin": "null", "Content-Type": "text/plain"},
            ]
            statuses = []
            for headers in attempts:
                task = asyncio.create_task(
                    client.post("/v1/chat/completions", data=body, headers=headers))
                await asyncio.sleep(0.4)
                if task.done():
                    statuses.append((await task).status)
                else:                       # processed: it is waiting for a worker
                    statuses.append("queued")
                    task.cancel()
            return statuses, len(gateway.jobs)

    statuses, queued = asyncio.run(scenario())
    assert statuses == [403, 403, 403, 403], statuses
    assert queued == 0


def test_client_routes_still_accept_this_machines_hosts():
    async def scenario():
        async with TestClient(TestServer(create_app(make_gateway()))) as client:
            port = client.port
            out = {}
            out["default"] = (await client.get("/status")).status
            out["localhost"] = (await client.get("/status", headers={"Host": f"localhost:{port}"})).status
            out["ipv6"] = (await client.get("/status", headers={"Host": f"[::1]:{port}"})).status
            out["origin_local"] = (await client.get(
                "/v1/models", headers={"Origin": f"http://127.0.0.1:{port}"})).status
            return out

    assert asyncio.run(scenario()) == {"default": 200, "localhost": 200, "ipv6": 200,
                                       "origin_local": 200}


def test_sandbox_listener_keeps_its_token_rule_behind_the_host_gate():
    SANDBOX_HOST, SANDBOX_TOKEN = "127.0.0.2", "s" * 40

    async def scenario():
        import aiohttp

        from poc.kaggle_worker.gateway import sandbox_token_digest

        app = create_app(make_gateway(), sandbox_host=SANDBOX_HOST,
                         sandbox_token_digest=sandbox_token_digest(SANDBOX_TOKEN))
        runner = web.AppRunner(app)
        await runner.setup()
        first = web.TCPSite(runner, "127.0.0.1", 0)
        await first.start()
        port = first._server.sockets[0].getsockname()[1]
        await web.TCPSite(runner, SANDBOX_HOST, port).start()
        try:
            async with aiohttp.ClientSession() as session:
                sandboxed = f"http://{SANDBOX_HOST}:{port}"
                no_token = await session.get(sandboxed + "/status")
                with_token = await session.get(sandboxed + "/status",
                                               headers={"X-Kite-Task-Token": SANDBOX_TOKEN})
                rebound = await session.get(sandboxed + "/status",
                                            headers={"Host": "evil.example",
                                                     "X-Kite-Task-Token": SANDBOX_TOKEN})
                return no_token.status, with_token.status, rebound.status
        finally:
            await runner.cleanup()

    assert asyncio.run(scenario()) == (401, 200, 403)


def test_browser_routes_refuse_rebinding_hosts_and_origins(tmp_path):
    async def scenario():
        browser = KiteBrowser(tmp_path, kernels={"w1": "hanle/kite-worker"})
        app = create_app(make_gateway(), browser=browser)
        async with TestClient(TestServer(app)) as client:
            out = {}
            out["token_host"] = (await client.get("/kite/browser/token",
                                                  headers={"Host": "evil.example"})).status
            out["token_origin"] = (await client.get(
                "/kite/browser/token", headers={"Origin": "http://127.0.0.1@evil.example"})).status
            out["open_host_trick"] = (await client.post(
                "/kite/browser/open", json={"url": "https://www.kaggle.com/"},
                headers={"Host": "evil@127.0.0.1"})).status
            out["open_origin_null"] = (await client.post(
                "/kite/browser/open", json={"url": "https://www.kaggle.com/"},
                headers={"Origin": "null"})).status
            try:
                await client.ws_connect(f"/kite/browser/ws?k={browser.token}",
                                        headers={"Host": "evil.example"})
                out["ws_host"] = 101
            except Exception as exc:
                out["ws_host"] = getattr(exc, "status", None)
            return out

    assert asyncio.run(scenario()) == {"token_host": 403, "token_origin": 403,
                                       "open_host_trick": 403, "open_origin_null": 403,
                                       "ws_host": 403}


# ------------------------------------------------------------------ token không rò ra log
def test_gateway_access_log_never_carries_the_browser_token(tmp_path):
    cli_source = (Path(__file__).parents[3] / "poc" / "kaggle_worker" / "cli.py").read_text(
        encoding="utf-8")
    runner_at = cli_source.index("web.AppRunner(create_app(gateway")
    assert "access_log=None" in cli_source[runner_at:runner_at + 400], \
        "gateway AppRunner phải tắt access-log: request line của WS mang ?k=<token>"

    async def scenario():
        import aiohttp

        browser = KiteBrowser(tmp_path, kernels={"w1": "hanle/kite-worker"})
        records: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        access = logging.getLogger("aiohttp.access")
        access.addHandler(Capture())
        access.setLevel(logging.INFO)
        runner = web.AppRunner(create_app(make_gateway(), browser=browser), access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            async with aiohttp.ClientSession() as session:
                async with session.ws_connect(
                        f"http://127.0.0.1:{port}/kite/browser/ws?k={browser.token}") as ws:
                    await ws.receive()
        finally:
            await runner.cleanup()
        return records, browser.token

    records, token = asyncio.run(scenario())
    assert records == [] and all(token not in record for record in records)


# ------------------------------------------------------------------ SSRF / userinfo / độ dài
SSRF_URLS = [
    "file:///etc/passwd", "chrome://settings", "chrome-extension://abc/", "about:config",
    "http://127.0.0.1:8797/", "https://127.0.0.1/", "https://127.1/", "https://[::1]/",
    "https://169.254.169.254/latest/meta-data/", "https://2130706433/", "https://0x7f.1/",
    "https://0.0.0.0/", "https://10.0.0.5/", "https://192.168.1.1/", "https://172.19.0.1/",
    "data:text/html,<script>1</script>", "javascript:alert(1)", "blob:https://www.kaggle.com/x",
    "ws://127.0.0.1/", "wss://127.0.0.1/", "gopher://127.0.0.1/", "ftp://www.kaggle.com/",
    "https://www.kaggle.com@127.0.0.1/", "https://accounts.google.com@127.0.0.1/",
    "https://kaggle.com.127.0.0.1.nip.io/", "https://user:secretpass@www.kaggle.com/",
    "https://user@accounts.google.com/", "https://:pass@www.kaggle.com/",
]


def test_allowed_url_rejects_userinfo():
    for url in ("https://user:pass@www.kaggle.com/", "https://user@accounts.google.com/",
                "https://:pass@www.kaggle.com/", "https://@www.kaggle.com/"):
        assert not allowed_url(url), url
    assert allowed_url("https://www.kaggle.com/code/hanle/kite-worker/edit")


def test_gateway_open_ssrf_matrix_never_launches_chromium(tmp_path):
    async def scenario():
        starts = []

        async def fake_start():
            starts.append(1)
            raise RuntimeError("no chromium in test")

        browser = KiteBrowser(tmp_path, kernels={"w1": "hanle/kite-worker"}, start=fake_start)
        async with TestClient(TestServer(create_app(make_gateway(), browser=browser))) as client:
            refused = []
            for url in SSRF_URLS:
                response = await client.post("/kite/browser/open", json={"url": url})
                refused.append((url, response.status))
            return refused, starts

    refused, starts = asyncio.run(scenario())
    assert all(status == 400 for _url, status in refused), refused
    assert starts == [], "URL bị từ chối không được bật Chromium"


def test_gateway_open_rejects_overlong_url_without_launching(tmp_path):
    async def scenario():
        starts = []

        async def fake_start():
            starts.append(1)
            raise RuntimeError("no chromium in test")

        browser = KiteBrowser(tmp_path, kernels={"w1": "hanle/kite-worker"}, start=fake_start)
        async with TestClient(TestServer(create_app(make_gateway(), browser=browser))) as client:
            base = "https://www.kaggle.com/"
            at_cap = base + "x" * (2000 - len(base))
            over_cap = at_cap + "x"
            over = await client.post("/kite/browser/open", json={"url": over_cap})
            starts_after_over = len(starts)
            at = await client.post("/kite/browser/open", json={"url": at_cap})
            return over.status, starts_after_over, at.status, len(starts)

    over_status, starts_after_over, at_status, starts_total = asyncio.run(scenario())
    assert over_status == 400 and starts_after_over == 0
    assert at_status == 400 and starts_total == 1      # at cap: reaches launch (fails: no Chromium)


def test_open_page_flag_types_must_be_bool(tmp_path):
    async def scenario():
        browser = KiteBrowser(tmp_path, kernels={"w1": "hanle/kite-worker"})
        async with TestClient(TestServer(create_app(make_gateway(), browser=browser))) as client:
            out = {}
            for name, body in (("hide_str", {"hide": "false"}), ("stop_int", {"stop": 1}),
                               ("forget_str", {"forget": "true"}), ("close_list", {"close": []})):
                out[name] = (await client.post("/kite/browser/open", json=body)).status
            out["hide_true"] = (await client.post("/kite/browser/open",
                                                  json={"hide": True})).status
            return out

    assert asyncio.run(scenario()) == {"hide_str": 400, "stop_int": 400, "forget_str": 400,
                                       "close_list": 400, "hide_true": 200}


# ------------------------------------------------------------------ frame injection
def test_gateway_page_builds_worker_options_without_innerhtml():
    assert "innerHTML" not in PAGE
    assert "textContent" in PAGE and "__TOKEN__" in PAGE


def test_status_frames_carry_evil_title_and_url_as_data(tmp_path):
    async def scenario():
        browser = KiteBrowser(tmp_path)
        browser.url = 'https://www.kaggle.com/x?q="><script>alert(1)</script>'
        browser.title = '</script><img src=x onerror=alert(1)>\n{"t":"frame","d":"evil"}'
        browser.blocked = 'https://evil.example/"\n{"t":"note","s":"pwn"}'
        sent: list[str] = []

        async def send(message: str) -> None:
            sent.append(message)

        viewer = Viewer(send)
        browser.viewers.add(viewer)
        await browser._broadcast_status()
        message = viewer.pending["status"]
        parsed = json.loads(message)
        return message, parsed, browser

    message, parsed, browser = asyncio.run(scenario())
    assert "\n" not in message and message.count('"t": "status"') == 1
    assert parsed["title"] == browser.title and parsed["url"] == browser.url
    assert parsed["blocked"] == browser.blocked


# ------------------------------------------------------------------ token worker: 401 không phân biệt
def test_bad_worker_tokens_are_indistinguishable():
    async def scenario():
        gateway = make_gateway()
        gateway.set_launch_token("w1", gateway._digest("L" * 40), time.time() - 10)
        async with TestClient(TestServer(create_app(gateway))) as client:
            variants = [
                ("missing", {}),
                ("bare", {"Authorization": "Bearer"}),
                ("empty", {"Authorization": "Bearer "}),
                ("wrong", auth("x" * 32)),
                ("expired_launch", auth("L" * 40)),
                ("lowercase_scheme", {"Authorization": f"bearer {TOKEN_A}"}),
                ("basic_scheme", {"Authorization": f"Basic {TOKEN_A}"}),
                ("suffix_junk", auth(TOKEN_B + "x")),
                ("short", auth("x" * 10)),
            ]
            seen = {}
            for name, headers in variants:
                response = await client.post("/worker/heartbeat", json={"ready": True},
                                             headers=headers)
                seen[name] = (response.status, await response.text())
            for name, headers in variants[:4]:
                for path, call in (("/worker/jobs?wait=0", client.get),
                                   ("/worker/code", client.get)):
                    response = await call(path, headers=headers)
                    seen[f"{name}:{path}"] = (response.status, await response.text())
                for path in ("/worker/jobs/abc123/result", "/worker/jobs/abc123/chunks"):
                    response = await client.post(path, json={}, headers=headers)
                    seen[f"{name}:{path}"] = (response.status, await response.text())
            return seen

    seen = asyncio.run(scenario())
    assert set(seen.values()) == {(401, "invalid worker token")}, seen


def test_live_launch_token_auths_and_replaced_one_dies():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            gateway.set_launch_token("w1", gateway._digest("L" * 40), time.time() + 600)
            live = await client.post("/worker/heartbeat", json={"ready": True}, headers=auth("L" * 40))
            live_body = await live.json()
            gateway.set_launch_token("w1", gateway._digest("M" * 40), time.time() + 600)
            replaced = await client.post("/worker/heartbeat", json={"ready": True},
                                         headers=auth("L" * 40))
            return live.status, live_body.get("worker_id"), replaced.status

    assert asyncio.run(scenario()) == (200, "w1", 401)


def test_gateway_rejects_short_duplicate_and_shared_worker_tokens():
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", "x" * 23, ("m",))])
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", TOKEN_A, ("m",)), WorkerAuth("w2", TOKEN_A, ("m",))])
    with pytest.raises(ValueError):
        ModelGateway([WorkerAuth("w1", TOKEN_A, ("m",)), WorkerAuth("w1", TOKEN_B, ("m",))])
    gateway = make_gateway()
    assert TOKEN_A not in gateway._tokens and TOKEN_B not in gateway._tokens
    assert all(len(digest) == 64 for digest in gateway._tokens)


def test_mint_pending_file_holds_digests_only_and_redeems_once(tmp_path):
    from poc.kaggle_worker.web.workers import (consume_pending_kaggle_token,
                                               has_pending_kaggle_token, mint_kaggle_token)

    token = mint_kaggle_token(tmp_path)
    assert len(token) >= 24
    stored = (tmp_path / "kaggle_pending_tokens.json").read_text(encoding="utf-8")
    assert token not in stored
    assert has_pending_kaggle_token(tmp_path, token)
    assert not has_pending_kaggle_token(tmp_path, "x" * 40)
    assert consume_pending_kaggle_token(tmp_path, token)
    assert not consume_pending_kaggle_token(tmp_path, token)
    assert not has_pending_kaggle_token(tmp_path, token)


# ------------------------------------------------------------------ cô lập chéo worker
async def _two_ready_workers(client):
    await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                      headers=auth(TOKEN_A, "sess-a"))
    await client.post("/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                      headers=auth(TOKEN_B, "sess-b"))


def test_pinned_job_never_leaks_to_another_worker():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await _two_ready_workers(client)
            job = await gateway.submit(
                {"model": "qwen3.6", "messages": [{"role": "user", "content": "secret task"}]},
                pin="w1")
            other = await client.get("/worker/jobs?wait=0", headers=auth(TOKEN_B, "sess-b"))
            mine = await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "sess-a"))
            return other.status, mine.status, (await mine.json())["job_id"] == job.job_id

    assert asyncio.run(scenario()) == (204, 200, True)


def test_other_worker_cannot_complete_or_stream_anothers_job():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await _two_ready_workers(client)
            job = await gateway.submit({"model": "qwen3.6", "messages": []}, pin="w1", stream=True)
            await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "sess-a"))
            forged_result = await client.post(
                f"/worker/jobs/{job.job_id}/result",
                json={"status": "ok", "response": COMPLETION}, headers=auth(TOKEN_B, "sess-b"))
            forged_chunks = await client.post(
                f"/worker/jobs/{job.job_id}/chunks",
                json={"start": 0, "chunks": [{"choices": []}]}, headers=auth(TOKEN_B, "sess-b"))
            untouched = job.job_id in gateway.jobs and not job.future.done() and job.sent == 0
            rightful = await client.post(
                f"/worker/jobs/{job.job_id}/result",
                json={"status": "ok", "response": COMPLETION}, headers=auth(TOKEN_A, "sess-a"))
            return forged_result.status, forged_chunks.status, untouched, rightful.status

    assert asyncio.run(scenario()) == (409, 409, True, 200)


def test_duplicate_session_cannot_forge_or_take_jobs():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await _two_ready_workers(client)
            job = await gateway.submit({"model": "qwen3.6", "messages": []}, pin="w1")
            await client.get("/worker/jobs?wait=5", headers=auth(TOKEN_A, "sess-a"))
            forged = auth(TOKEN_A, "sess-forged")
            heartbeat = await client.post("/worker/heartbeat", json={"ready": True}, headers=forged)
            heartbeat_body = await heartbeat.json()
            jobs = await client.get("/worker/jobs?wait=0", headers=forged)
            result = await client.post(f"/worker/jobs/{job.job_id}/result",
                                       json={"status": "ok", "response": COMPLETION},
                                       headers=forged)
            chunks = await client.post(f"/worker/jobs/{job.job_id}/chunks",
                                       json={"start": 0, "chunks": []}, headers=forged)
            return (heartbeat_body.get("stop"), heartbeat_body.get("duplicate"),
                    jobs.status, result.status, chunks.status, not job.future.done())

    assert asyncio.run(scenario()) == (True, True, 409, 409, 409, True)


def test_worker_code_bundle_is_the_callers_own_and_token_free():
    async def scenario():
        gateway = make_gateway()

        def worker_code(worker_id, headers):
            from poc.kaggle_worker.stub import launch_for, worker_bundle

            return worker_bundle(launch_for(
                worker_id, now=time.time(), model=gateway.first_queued_model(worker_id),
                gateway_url="https://gw.example"))

        async with TestClient(TestServer(create_app(gateway, worker_code=worker_code))) as client:
            await _two_ready_workers(client)
            await gateway.submit({"model": "devstral", "messages": []}, pin="w1")
            response = await client.get("/worker/code", headers=auth(TOKEN_B, "sess-b"))
            bundle = await response.json()
            blob = json.dumps(bundle)
            return (response.status, TOKEN_A in blob, TOKEN_B in blob,
                    bundle["launch"]["worker_id"], bundle["launch"].get("model"))

    assert asyncio.run(scenario()) == (200, False, False, "w2", None)


def test_jobs_wait_parameter_is_clamped():
    async def scenario():
        async with TestClient(TestServer(create_app(make_gateway()))) as client:
            await _two_ready_workers(client)
            out = {}
            for wait in ("nan", "-5", "abc"):
                response = await client.get(f"/worker/jobs?wait={wait}",
                                            headers=auth(TOKEN_B, "sess-b"))
                out[wait] = response.status
            task = asyncio.create_task(
                client.get("/worker/jobs?wait=inf", headers=auth(TOKEN_B, "sess-b")))
            try:
                out["inf"] = (await asyncio.wait_for(task, 1.5)).status
            except asyncio.TimeoutError:
                out["inf"] = "clamped-long-poll"
            return out

    assert asyncio.run(scenario()) == {"nan": 204, "-5": 204, "abc": 400,
                                       "inf": "clamped-long-poll"}


def test_heartbeat_cannot_touch_another_worker():
    async def scenario():
        gateway = make_gateway()
        async with TestClient(TestServer(create_app(gateway))) as client:
            await _two_ready_workers(client)
            await client.post("/worker/heartbeat",
                              json={"ready": False, "draining": True, "slots": 100,
                                    "loaded_model": "x" * 500},
                              headers=auth(TOKEN_B, "sess-b"))
            w1, w2 = gateway.workers["w1"], gateway.workers["w2"]
            return (w1.ready, w1.draining, w1.loaded_model, w2.slots, len(w2.loaded_model or ""))

    assert asyncio.run(scenario()) == (True, False, "qwen3.6", 8, 200)


# ------------------------------------------------------------------ web layer: open SSRF + WS revocation
pytest.importorskip("fastapi")
pytest.importorskip("argon2")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient as FastAPIClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from poc.kaggle_worker.web import security as sec  # noqa: E402
from poc.kaggle_worker.web.app import WebContext, create_app as create_web_app  # noqa: E402
from poc.kaggle_worker.web.db import Store, connect, sqlite_url  # noqa: E402

from tests.poc.kaggle_worker.test_launcher import raw_config  # noqa: E402
from tests.poc.kaggle_worker.test_web import NOW, PASSWORD, SECRET, FakeGateway, FakeOps  # noqa: E402

GW_TOKEN = "s8-gateway-browser-token-value"


class S8Gateway(FakeGateway):
    def browser_call(self, path, body):
        if path == "/kite/browser/token":
            return {"token": GW_TOKEN}
        return super().browser_call(path, body)


class FakeUpstream:
    def __init__(self, queue):
        self.queue, self.sent = queue, []

    def __aiter__(self):
        return self

    async def __anext__(self):
        message = await self.queue.get()
        if message is None:
            raise StopAsyncIteration
        return SimpleNamespace(type=WSMsgType.TEXT, data=message)

    async def send_str(self, text: str) -> None:
        self.sent.append(text)


class _UpstreamContext:
    def __init__(self, upstream):
        self.upstream = upstream

    async def __aenter__(self):
        return self.upstream

    async def __aexit__(self, *exc):
        return False


class FakeHttpFactory:
    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue()
        self.upstream = FakeUpstream(self.queue)
        self.connect_args: list = []

    def __call__(self):
        factory = self

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def ws_connect(self, *args, **kwargs):
                factory.connect_args.append((args, kwargs))
                return _UpstreamContext(factory.upstream)

        return Session()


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
    gateway, factory = S8Gateway(), FakeHttpFactory()
    ctx = WebContext(config_path, store, sealer, ops_factory=lambda _config: FakeOps(),
                     gateway=gateway, clock=lambda: clock["now"], events_every=0.05,
                     http_factory=factory)
    client = FastAPIClient(create_web_app(ctx), base_url="https://testserver")
    return {"client": client, "ctx": ctx, "store": store, "gateway": gateway,
            "factory": factory, "clock": clock, "path": tmp_path}


def _login(site):
    code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
    response = site["client"].post(
        "/api/auth/login", json={"username": "han", "password": PASSWORD, "code": code})
    if response.status_code != 200:            # code spent by an earlier login in this test
        site["clock"]["now"] += 31
        code = sec.totp_code(SECRET, int(site["clock"]["now"] // 30))
        response = site["client"].post(
            "/api/auth/login", json={"username": "han", "password": PASSWORD, "code": code})
    assert response.status_code == 200, response.text
    return {"X-CSRF-Token": response.json()["csrf"]}


def _cookie(site) -> str:
    return f"__Host-kite={site['client'].cookies.get('__Host-kite')}"


def _recv(ws, timeout=10.0):
    """One WS message, or ('closed', code), or ('timeout', None) — never blocks forever.

    The pool is shut down without waiting: on timeout the worker thread is
    still blocked in ``receive_json`` and only the socket closing (context
    exit) releases it; ``shutdown(wait=True)`` would deadlock the test."""
    def run():
        try:
            return ("frame", ws.receive_json())
        except WebSocketDisconnect as exc:
            return ("closed", exc.code)

    pool = concurrent.futures.ThreadPoolExecutor(1)
    try:
        return pool.submit(run).result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        return ("timeout", None)
    finally:
        pool.shutdown(wait=False)


def test_web_open_refuses_ssrf_userinfo_and_overlong_urls(site):
    csrf = _login(site)
    client = site["client"]
    for url in ("file:///etc/passwd", "chrome://settings", "https://127.0.0.1/",
                "https://169.254.169.254/latest/meta-data/",
                "https://user:secretpass@www.kaggle.com/"):
        response = client.post("/api/browser/open", json={"url": url}, headers=csrf)
        assert response.status_code == 400, (url, response.text)
    calls_before = len(site["gateway"].calls)
    overlong = "https://www.kaggle.com/" + "x" * 3000
    response = client.post("/api/browser/open", json={"url": overlong}, headers=csrf)
    assert response.status_code == 400, response.text
    assert len(site["gateway"].calls) == calls_before, "URL quá dài phải bị chặn ở tầng web"
    ok = client.post("/api/browser/open", json={"url": "https://www.kaggle.com/"}, headers=csrf)
    assert ok.status_code == 200, ok.text


def test_browser_websocket_frames_never_carry_the_gateway_token(site):
    _login(site)
    factory = site["factory"]
    factory.queue.put_nowait(json.dumps(
        {"t": "status", "open": True, "url": "https://www.kaggle.com/", "title": "Kaggle",
         "blocked": "", "busy": False, "error": "", "workers": []}))
    factory.queue.put_nowait(json.dumps({"t": "frame", "d": "aGVsbG8=", "w": 1280, "h": 800}))
    frames = []
    with site["client"].websocket_connect(
            "/api/browser/ws", headers={"origin": "https://testserver",
                                        "cookie": _cookie(site)}) as ws:
        for _ in range(2):
            kind, value = _recv(ws)
            assert kind == "frame", (kind, value)
            frames.append(json.dumps(value))
        ws.send_text(json.dumps({"t": "mouse", "a": "move", "x": 1, "y": 2}))
        time.sleep(0.5)
    assert all(GW_TOKEN not in frame for frame in frames)
    upstream_url = factory.connect_args[0][0][0]
    assert GW_TOKEN in upstream_url, "token chỉ đi ở kết nối server-side tới gateway"
    assert factory.upstream.sent, "lệnh của chủ vẫn tới gateway khi phiên còn hiệu lực"


def test_browser_websocket_dies_when_the_session_is_revoked(site):
    _login(site)
    factory = site["factory"]
    factory.queue.put_nowait(json.dumps(
        {"t": "status", "open": True, "url": "https://www.kaggle.com/", "title": "Kaggle",
         "blocked": "", "busy": False, "error": "", "workers": []}))
    with site["client"].websocket_connect(
            "/api/browser/ws", headers={"origin": "https://testserver",
                                        "cookie": _cookie(site)}) as ws:
        kind, _value = _recv(ws)
        assert kind == "frame"
        site["store"].drop_session(sec.digest(site["client"].cookies.get("__Host-kite")))
        time.sleep(1.3)                        # past the re-validation interval
        try:
            ws.send_text(json.dumps({"t": "text", "s": "pwned"}))
        except Exception:
            pass
        factory.queue.put_nowait(json.dumps({"t": "note", "s": "after-revoke"}))
        kind, code = _recv(ws)
        assert (kind, code) == ("closed", 4401), (kind, code)
    assert factory.upstream.sent == [], "phím gõ sau thu hồi không được tới trình duyệt Kaggle"


def test_browser_websocket_survives_while_the_session_is_valid(site):
    _login(site)
    factory = site["factory"]
    factory.queue.put_nowait(json.dumps(
        {"t": "status", "open": True, "url": "https://www.kaggle.com/", "title": "Kaggle",
         "blocked": "", "busy": False, "error": "", "workers": []}))
    with site["client"].websocket_connect(
            "/api/browser/ws", headers={"origin": "https://testserver",
                                        "cookie": _cookie(site)}) as ws:
        assert _recv(ws)[0] == "frame"
        time.sleep(1.3)                        # re-validation runs and passes
        ws.send_text(json.dumps({"t": "text", "s": "hello"}))
        factory.queue.put_nowait(json.dumps({"t": "note", "s": "still-here"}))
        kind, value = _recv(ws)
        assert kind == "frame" and value.get("s") == "still-here", (kind, value)
    assert factory.upstream.sent == [json.dumps({"t": "text", "s": "hello"})]


def test_events_websocket_dies_when_the_session_is_revoked(site):
    _login(site)
    with site["client"].websocket_connect(
            "/api/ws", headers={"origin": "https://testserver", "cookie": _cookie(site)}) as ws:
        assert _recv(ws)[0] == "frame"
        site["store"].drop_session(sec.digest(site["client"].cookies.get("__Host-kite")))
        deadline = time.time() + 10
        outcome = ("timeout", None)
        while time.time() < deadline:
            outcome = _recv(ws, timeout=3)
            if outcome[0] == "closed":
                break
        assert outcome == ("closed", 4401), outcome
