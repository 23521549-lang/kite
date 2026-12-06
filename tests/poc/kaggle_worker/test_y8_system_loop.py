"""Lane Y8 — SYSTEM: full gateway <-> worker loop with test doubles.

No real worker, no Kaggle/RunPod/CLIProxyAPI, no Meta login. The gateway is the
real ``ModelGateway`` + ``create_app`` in-process (aiohttp TestClient); the
worker is the real ``PullWorker`` in a thread; the llama-server behind it is a
fake SSE endpoint. Only the worker token's SHA-256 digest is recorded, never
the token itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import urllib.request

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from poc.kaggle_worker.gateway import create_app
from poc.kaggle_worker.pull_worker import PullWorker
from test_gateway import COMPLETION, TOKEN_A, make_gateway, sse_reply

TOKEN_A_DIGEST = hashlib.sha256(TOKEN_A.encode()).hexdigest()


def _worker_status(status: dict, worker_id: str) -> dict:
    return next(w for w in status["workers"] if w["worker_id"] == worker_id)


def test_y8_full_loop_register_heartbeat_job_result_status():
    """Register -> heartbeat -> READY -> job -> result -> status updated."""
    journal = []

    async def scenario():
        gateway = make_gateway(journal=journal.append)
        llama_app = web.Application()

        async def fake_llama(request: web.Request) -> web.StreamResponse:
            return await sse_reply(request, COMPLETION)

        llama_app.router.add_post("/v1/chat/completions", fake_llama)
        llama = TestServer(llama_app)
        await llama.start_server()
        try:
            async with TestClient(TestServer(create_app(gateway))) as client:
                base = str(client.make_url("/"))
                # 1. Before any worker: /status shows w1 not alive.
                before = await (await client.get("/status")).json()
                assert _worker_status(before, "w1")["alive"] is False
                assert _worker_status(before, "w1")["seconds_since_heartbeat"] is None
                assert before["queued_jobs"] == 0 and before["running_jobs"] == 0
                # 2. Real PullWorker registers itself (heartbeat on run()).
                loaded = {"model": "qwen3.6"}
                worker = PullWorker(base, TOKEN_A, ensure_model=lambda m: loaded.update(model=m),
                                    loaded_model=lambda: loaded["model"],
                                    llama_url=str(llama.make_url("/")),
                                    poll_wait_seconds=1, heartbeat_seconds=0.2,
                                    log=lambda _msg: None)
                started = time.monotonic()
                running = asyncio.create_task(asyncio.to_thread(worker.run))
                try:
                    # 3. READY: /status flips alive within the poll deadline.
                    deadline = time.monotonic() + 10
                    while True:
                        mid = await (await client.get("/status")).json()
                        w1 = _worker_status(mid, "w1")
                        if w1["alive"] and w1["loaded_model"] == "qwen3.6":
                            break
                        assert time.monotonic() < deadline, "worker never became READY"
                        await asyncio.sleep(0.05)
                    ready_s = time.monotonic() - started
                    assert w1["running"] == 0 and w1["busy"] is False
                    # 4. Client chat -> worker claims the job -> fake llama answers.
                    answer = await client.post("/v1/chat/completions", json={
                        "model": "qwen3.6", "messages": [{"role": "user", "content": "chào"}]})
                    assert answer.status == 200
                    body = await answer.json()
                    assert body["choices"][0]["message"]["content"] == "xin chào"
                    # 5. Gateway status after the result: worker idle again, nothing queued.
                    after = await (await client.get("/status")).json()
                    w1_after = _worker_status(after, "w1")
                    assert w1_after["alive"] is True and w1_after["running"] == 0
                    assert after["queued_jobs"] == 0 and after["running_jobs"] == 0
                    # jobs_done is bumped by the worker thread after it posts the
                    # result; the client answer may return first, so poll for it.
                    deadline = time.monotonic() + 5
                    while worker.jobs_done != 1:
                        assert time.monotonic() < deadline, "worker never counted the job"
                        await asyncio.sleep(0.05)
                    return ready_s, before, mid, after
                finally:
                    worker.stop()
                    await running
        finally:
            await llama.close()

    ready_s, before, mid, after = asyncio.run(scenario())
    # The token itself must never leak into status or journal records.
    assert TOKEN_A not in json.dumps([before, mid, after, journal])
    assert journal and journal[0]["outcome"] == "ok" and journal[0]["worker"] == "w1"
    assert ready_s < 10
    print(f"\n[Y8] worker READY after {ready_s:.2f}s; token sha256={TOKEN_A_DIGEST[:16]}…")


def test_y8_second_session_is_refused_and_stops_itself():
    """A second Kaggle session of the same worker: heartbeat stop=true, jobs 409,
    and the second PullWorker ends by itself while the first keeps serving."""
    async def scenario():
        gateway = make_gateway()
        llama_app = web.Application()

        async def fake_llama(request: web.Request) -> web.StreamResponse:
            return await sse_reply(request, COMPLETION)

        llama_app.router.add_post("/v1/chat/completions", fake_llama)
        llama = TestServer(llama_app)
        await llama.start_server()
        try:
            async with TestClient(TestServer(create_app(gateway))) as client:
                base = str(client.make_url("/"))
                auth = {"Authorization": f"Bearer {TOKEN_A}"}
                first = PullWorker(base, TOKEN_A, ensure_model=lambda m: None,
                                   loaded_model=lambda: "qwen3.6",
                                   llama_url=str(llama.make_url("/")),
                                   poll_wait_seconds=1, heartbeat_seconds=0.2,
                                   log=lambda _msg: None)
                running1 = asyncio.create_task(asyncio.to_thread(first.run))
                try:
                    deadline = time.monotonic() + 10
                    while not gateway.present("w1"):
                        assert time.monotonic() < deadline
                        await asyncio.sleep(0.05)
                    holder_session = gateway.workers["w1"].session
                    # Second session, same token, via raw HTTP first (exact contract).
                    second_beat = await client.post(
                        "/worker/heartbeat", json={"ready": True, "loaded_model": "qwen3.6"},
                        headers={**auth, "X-Kite-Session": "two"})
                    second_body = await second_beat.json()
                    assert second_body["stop"] is True and second_body["duplicate"] is True
                    jobs = await client.get("/worker/jobs?wait=0",
                                            headers={**auth, "X-Kite-Session": "two"})
                    assert jobs.status == 409
                    assert gateway.workers["w1"].session == holder_session  # holder unchanged
                    # The same refusal through a real second PullWorker: it stops itself.
                    second = PullWorker(base, TOKEN_A, ensure_model=lambda m: None,
                                        loaded_model=lambda: "qwen3.6",
                                        llama_url=str(llama.make_url("/")),
                                        poll_wait_seconds=1, heartbeat_seconds=0.2,
                                        log=lambda _msg: None)
                    running2 = asyncio.create_task(asyncio.to_thread(second.run))
                    await asyncio.wait_for(running2, timeout=10)
                    assert second.draining is True
                    assert gateway.workers["w1"].session == holder_session
                    assert gateway.present("w1")  # first worker still serving
                    # ... and still answers a chat afterwards.
                    answer = await client.post("/v1/chat/completions", json={
                        "model": "qwen3.6", "messages": [{"role": "user", "content": "chào"}]})
                    assert answer.status == 200
                    assert (await answer.json())["choices"][0]["message"]["content"] == "xin chào"
                finally:
                    first.stop()
                    await running1
        finally:
            await llama.close()

    asyncio.run(scenario())


def test_y8_heartbeat_loss_loses_ready_at_the_90s_boundary():
    """Fake clock: alive at +89s and at exactly +90s, gone at +91s (90s timeout)."""
    now = [1000.0]

    async def scenario():
        gateway = make_gateway(clock=lambda: now[0], heartbeat_timeout_seconds=90)
        async with TestClient(TestServer(create_app(gateway))) as client:
            await gateway.heartbeat("w1", {"ready": True, "loaded_model": "qwen3.6"})
            seen = {}

            async def status_at(label: str):
                body = await (await client.get("/status")).json()
                seen[label] = _worker_status(body, "w1")
                return seen[label]

            assert (await status_at("t+0"))["alive"] is True
            now[0] += 89
            assert (await status_at("t+89"))["alive"] is True
            assert seen["t+89"]["seconds_since_heartbeat"] == 89.0
            now[0] += 1  # exactly 90s: `<= timeout` still counts as alive
            assert (await status_at("t+90"))["alive"] is True
            now[0] += 1  # 91s: READY lost
            lost = await status_at("t+91")
            assert lost["alive"] is False
            assert lost["seconds_since_heartbeat"] == 91.0
            assert gateway.present("w1") is False
            return seen

    seen = asyncio.run(scenario())
    print(f"\n[Y8] READY boundary (fake clock): "
          f"t+0={seen['t+0']['alive']} t+89={seen['t+89']['alive']} "
          f"t+90={seen['t+90']['alive']} t+91={seen['t+91']['alive']}")


def test_y8_crashed_worker_loses_ready_in_wall_clock_time():
    """A worker that stops heartbeating WITHOUT a farewell (crash / network loss)
    loses READY after the timeout in real wall-clock time. Short timeout (2s)
    keeps the test fast; the 90s production threshold is covered by the
    fake-clock boundary test above."""
    async def scenario():
        gateway = make_gateway(clock=time.time, heartbeat_timeout_seconds=2)
        async with TestClient(TestServer(create_app(gateway))) as client:
            base = str(client.make_url("/"))
            stop_beating = threading.Event()
            last_beat_at = [0.0]

            def fake_worker_beats():
                headers = {"Authorization": f"Bearer {TOKEN_A}",
                           "Content-Type": "application/json",
                           "X-Kite-Session": "y8-crash"}
                while not stop_beating.is_set():
                    req = urllib.request.Request(
                        base + "worker/heartbeat",
                        data=json.dumps({"ready": True, "loaded_model": "qwen3.6"}).encode(),
                        headers=headers, method="POST")
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        assert resp.status == 200
                    last_beat_at[0] = time.monotonic()
                    stop_beating.wait(0.2)  # heartbeat interval 0.2s

            thread = threading.Thread(target=fake_worker_beats, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not gateway.present("w1"):
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.05)
                assert (await (await client.get("/status")).json())["workers"][0]["alive"] is True
                # Crash: heartbeats stop, no draining/farewell heartbeat is sent.
                # Reference = the timestamp of the last beat actually sent (recorded
                # by the beat thread), not the moment this line runs.
                stop_beating.set()
                thread.join(timeout=5)
                last_beat = last_beat_at[0]
                deadline = time.monotonic() + 10
                while True:
                    status = await (await client.get("/status")).json()
                    if _worker_status(status, "w1")["alive"] is False:
                        break
                    assert time.monotonic() < deadline, "READY never lost after crash"
                    await asyncio.sleep(0.05)
                return time.monotonic() - last_beat
            finally:
                stop_beating.set()

    lost_after_s = asyncio.run(scenario())
    # Timeout is 2s; the poll loop adds up to ~0.05s + one 0.2s beat gap.
    assert 2.0 <= lost_after_s < 4.0
    print(f"\n[Y8] crashed worker lost READY after {lost_after_s:.2f}s wall clock "
          f"(timeout=2s; production timeout=90s, boundary measured above)")
